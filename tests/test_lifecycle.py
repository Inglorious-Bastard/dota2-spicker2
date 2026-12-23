from __future__ import annotations

import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

from dota_scanner.exceptions import LolzAuthError, LolzPrivateInventoryError, SteamApiError
from dota_scanner.models import AppConfig, InventoryValuation, MatchInfo, SteamProfileSummary
from dota_scanner.pipeline import ScanEngine, ScanState
from dota_scanner.storage import InventoryCacheRepository


class LifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InventoryCacheRepository(":memory:")
        self.addCleanup(self.repo.close)
        self.config = AppConfig(
            steam_api_key="test",
            lolz_tokens=["token"],
            lolz_workers_per_key=1,
            lolz_cooldown_seconds=0,
            require_open_opponent=False,
        )
        self.match = MatchInfo.from_raw({
            "match_id": 1,
            "match_seq_num": 11,
            "players": [{"account_id": 1, "player_slot": 0}],
        })
        self.sid = self.match.players[0].steam_id64
        self.steam = MagicMock()
        self.steam.get_tip_sequence.return_value = 10
        self.steam.get_matches_by_sequence.return_value = []
        self.steam.get_player_summaries.return_value = {}
        self.steam.is_wanted_match.return_value = True
        self.client = MagicMock()
        self.client.get_steam_value.return_value = InventoryValuation(self.sid, 200)
        self.states = []
        self.active = []
        self.hits = []
        self.running = threading.Event()
        self.finished = threading.Event()
        self.checked = threading.Event()
        self.request_finished = threading.Event()
        self.hit = threading.Event()
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.engine = ScanEngine(
            self.config, self.repo, steam_client=self.steam,
            lolz_client_factory=lambda: self.client,
            on_transition=self.transition,
            on_state_changed=self.active.append,
            on_hit=self.record_hit,
            on_keys=self.record_requests,
            on_stats=lambda stats: self.checked.set() if stats.checked_total else None,
        )
        self.addCleanup(self.engine.close)
        self.addCleanup(self.gate.set)

    def transition(self, state: ScanState) -> None:
        self.states.append(state)
        if state == ScanState.RUNNING:
            self.running.set()
        if not state.active:
            self.finished.set()

    def record_requests(self, snapshots) -> None:
        if any(slot.requests_made for slot in snapshots):
            self.request_finished.set()

    def record_hit(self, hit) -> None:
        self.hits.append(hit)
        self.hit.set()

    def slow_request(self, **kwargs) -> InventoryValuation:
        self.entered.set()
        self.gate.wait(5)
        return InventoryValuation(self.sid, 200)

    def test_validation_close_and_external_client_ownership(self) -> None:
        with self.assertRaises(SteamApiError):
            self.engine.start(AppConfig())
        with self.assertRaises(LolzAuthError):
            self.engine.start(AppConfig(steam_api_key="test", lolz_tokens=[" "]))
        self.assertEqual(self.engine.state, ScanState.IDLE)
        self.engine.close()
        self.engine.close()
        self.steam.close.assert_not_called()
        self.assertEqual(self.states, [ScanState.CLOSED])
        with self.assertRaises(RuntimeError):
            self.engine.start(self.config)

    def test_startup_error_recovery_and_fresh_statistics(self) -> None:
        self.steam.get_tip_sequence.side_effect = [SteamApiError("offline"), ValueError("bad"), 10]
        for _ in range(2):
            self.finished.clear()
            self.engine.start()
            self.assertTrue(self.finished.wait(2))
            self.assertEqual(self.engine.state, ScanState.ERROR)
            self.assertFalse(self.engine.is_running)
            self.assertEqual(self.engine.get_stats().errors_count, 1)
            self.steam.get_matches_by_sequence.assert_not_called()
        self.engine.start()
        self.assertTrue(self.running.wait(2))
        self.engine.stop()
        self.assertEqual(self.engine.get_stats().errors_count, 0)
        self.assertEqual(self.active, [True, False] * 3)
        self.assertEqual(self.states, [ScanState.STARTING, ScanState.ERROR] * 2 + [
            ScanState.STARTING, ScanState.RUNNING, ScanState.STOPPING, ScanState.IDLE
        ])

    def test_stop_during_startup_blocks_restart_until_drained(self) -> None:
        def slow_start(**kwargs):
            self.entered.set()
            self.gate.wait(5)
            raise SteamApiError("cancelled")

        self.steam.get_tip_sequence.side_effect = slow_start
        self.engine.start()
        self.assertTrue(self.entered.wait(2))
        self.engine.stop(timeout=0)
        self.engine.start()
        self.assertEqual(self.engine.state, ScanState.STOPPING)
        self.assertEqual(self.steam.get_tip_sequence.call_count, 1)
        self.gate.set()
        self.engine.stop()
        self.assertEqual(self.engine.state, ScanState.IDLE)
        self.assertEqual(self.engine.get_stats().errors_count, 0)
        self.assertNotIn(ScanState.RUNNING, self.states)

    def test_concurrent_start_and_stop_are_idempotent(self) -> None:
        with ThreadPoolExecutor(max_workers=6) as pool:
            starts = [pool.submit(self.engine.start) for _ in range(12)]
            for start in starts:
                start.result(timeout=2)
            self.assertTrue(self.running.wait(2))
            stops = [pool.submit(self.engine.stop) for _ in range(12)]
            for stop in stops:
                stop.result(timeout=2)
        self.steam.get_tip_sequence.assert_called_once()
        self.assertEqual(self.active, [True, False])
        self.assertEqual(self.states.count(ScanState.STOPPING), 1)
        self.assertEqual(self.engine.state, ScanState.IDLE)

    def test_request_stop_from_starting_handler(self) -> None:
        def stop_on_start(state):
            if state == ScanState.STARTING:
                engine.stop()
            self.transition(state)

        engine = ScanEngine(self.config, self.repo, steam_client=self.steam,
                            on_transition=stop_on_start)
        self.addCleanup(engine.close)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(engine.start).result(timeout=2)
        self.assertTrue(self.finished.wait(2))
        self.assertEqual(engine.state, ScanState.IDLE)
        self.steam.get_tip_sequence.assert_not_called()

    def test_close_from_worker_releases_resources_after_request(self) -> None:
        self.steam.get_matches_by_sequence.return_value = [self.match]
        with patch("dota_scanner.pipeline.SteamDotaClient", return_value=self.steam):
            engine = ScanEngine(
                self.config, self.repo, lolz_client_factory=lambda: self.client,
                on_hit=lambda hit: engine.close(), on_transition=self.transition,
            )
        self.addCleanup(engine.close)
        engine.start()
        self.assertTrue(self.finished.wait(2))
        self.assertEqual(engine.state, ScanState.CLOSED)
        engine.close()
        self.steam.close.assert_called_once()

    def test_partial_worker_start_failure_can_restart(self) -> None:
        original = threading.Thread.start

        def start_thread(thread):
            if thread.name == "LolzCheckWorker-2":
                raise RuntimeError("thread unavailable")
            original(thread)

        self.config.lolz_workers_per_key = 2
        with patch.object(threading.Thread, "start", start_thread):
            self.engine.start(self.config)
            self.assertTrue(self.finished.wait(2))
        self.assertEqual(self.engine.state, ScanState.ERROR)
        self.engine.start()
        self.assertTrue(self.running.wait(2))
        self.engine.stop()
        self.assertEqual(self.engine.state, ScanState.IDLE)

    def test_stop_and_restart_discard_queued_work_and_late_hits(self) -> None:
        match = MatchInfo.from_raw({
            "players": [{"account_id": i + 1, "player_slot": i} for i in range(3)]
        })
        self.steam.get_matches_by_sequence.side_effect = [[match], []]
        self.client.get_steam_value.side_effect = self.slow_request
        self.engine.start()
        self.assertTrue(self.entered.wait(2))
        self.engine.stop(timeout=0)
        self.assertEqual(self.engine.state, ScanState.STOPPING)
        self.assertFalse(self.finished.is_set())
        self.gate.set()
        self.engine.stop()
        self.assertEqual(self.engine.get_stats().queue_size, 0)
        self.assertEqual(self.hits, [])
        self.running.clear()
        self.engine.start()
        self.assertTrue(self.running.wait(2))
        self.engine.stop()
        self.assertEqual(self.client.get_steam_value.call_count, 1)
        self.assertEqual(self.engine.get_stats().matches_processed, 0)

    def test_switch_while_request_in_flight_then_reuse_correct_cache(self) -> None:
        self.steam.get_matches_by_sequence.return_value = [self.match]
        self.client.get_steam_value.side_effect = self.slow_request
        self.engine.start()
        self.assertTrue(self.entered.wait(2))
        self.engine.update_runtime_options(dota_only_inventory=False)
        self.gate.set()
        self.assertTrue(self.request_finished.wait(2))
        self.engine.stop()
        self.assertEqual(self.repo.get_valid(self.sid, 0).total_value_usd, 200)
        self.assertIsNone(self.repo.get_valid(self.sid, 0, app_id=None))
        self.assertEqual(self.hits, [])

        self.client.get_steam_value.side_effect = None
        self.client.get_steam_value.return_value = InventoryValuation(self.sid, 500)
        for dota_only, expected, cached in [(False, 500, False), (True, 200, True), (False, 500, True)]:
            self.hit.clear()
            self.engine.update_runtime_options(dota_only_inventory=dota_only)
            self.engine.start()
            self.assertTrue(self.hit.wait(2))
            self.engine.stop()
            latest = self.hits[-1]
            self.assertEqual(latest.valuation.total_value_usd, expected)
            self.assertEqual(latest.app_id, 570 if dota_only else None)
            self.assertEqual(latest.valuation.from_cache, cached)
            self.assertEqual(self.engine.get_stats().cache_hits, int(cached))
        requests = self.client.get_steam_value.call_args_list
        self.assertEqual([call.kwargs["app_id"] for call in requests], [570, None])

    def test_both_private_paths_respect_scope(self) -> None:
        self.steam.get_matches_by_sequence.return_value = [self.match]
        self.repo.upsert(InventoryValuation(self.sid, 350), app_id=None)
        self.steam.get_player_summaries.return_value = {
            self.sid: SteamProfileSummary(self.sid, "test", "", "", community_visibility=1)
        }
        self.engine.update_runtime_options(dota_only_inventory=False)
        self.engine.start()
        self.assertTrue(self.checked.wait(2))
        self.engine.stop()
        self.client.get_steam_value.assert_not_called()
        self.assertEqual(self.hits, [])
        self.assertTrue(self.repo.get_valid(self.sid, 0, app_id=None).is_private)
        self.assertIsNone(self.repo.get_valid(self.sid, 0))

        self.checked.clear()
        self.steam.get_player_summaries.return_value = {}
        self.engine.update_runtime_options(dota_only_inventory=True)
        self.client.get_steam_value.side_effect = LolzPrivateInventoryError("private")
        self.engine.start()
        self.assertTrue(self.checked.wait(2))
        self.engine.stop()
        self.assertTrue(self.repo.get_valid(self.sid, 0).is_private)
        self.assertEqual(self.repo.count_entries(), 2)
