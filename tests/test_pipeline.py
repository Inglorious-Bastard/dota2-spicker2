from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from dota_scanner.exceptions import (
    LolzAuthError,
    LolzNetworkError,
    LolzPrivateInventoryError,
    LolzRateLimitError,
)
from dota_scanner.logger import ScannerLogger
from dota_scanner.models import (
    AppConfig,
    InventoryValuation,
    MatchHit,
    MatchInfo,
    OpponentStrategyType,
    SteamProfileSummary,
)
from dota_scanner.pipeline import ScanEngine
from dota_scanner.pool import LolzKeyPool
from dota_scanner.storage import InventoryCacheRepository


class PipelineAndPoolTests(unittest.TestCase):
    def test_key_pool_enforces_cooldown_and_scales_with_multiple_keys(self) -> None:
        pool = LolzKeyPool(tokens=["token_alpha", "token_beta"], cooldown_seconds=0.25)
        try:
            stop = threading.Event()
            used_order: list[tuple[str, float]] = []
            lock = threading.Lock()

            def worker() -> None:
                for _ in range(2):
                    slot = pool.acquire_slot(stop)
                    if slot is None:
                        return
                    with lock:
                        used_order.append((slot.token, time.monotonic()))
                    time.sleep(0.02)
                    pool.release_slot(slot)

            t0 = time.monotonic()
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=3.0)
            elapsed = time.monotonic() - t0

            # 4 запроса на 2 ключах с кд 0.25с должны занять ~0.27с, а не 0.75с
            self.assertEqual(len(used_order), 4)
            self.assertLess(elapsed, 0.55)

            by_token: dict[str, list[float]] = {}
            for tok, ts in used_order:
                by_token.setdefault(tok, []).append(ts)

            for tok, timestamps in by_token.items():
                if len(timestamps) >= 2:
                    timestamps.sort()
                    self.assertGreaterEqual(timestamps[1] - timestamps[0], 0.23)
        finally:
            pool.close()

    def test_scan_engine_end_to_end_pipeline(self) -> None:
        repo = InventoryCacheRepository(":memory:")
        stop_after_hit = threading.Event()
        hits: list[MatchHit] = []

        mock_steam = MagicMock()
        mock_steam.get_tip_sequence.return_value = 1000
        sample_match = MatchInfo.from_raw(
            {
                "match_id": 999001,
                "match_seq_num": 1001,
                "start_time": 1700000100,
                "duration": 2100,
                "radiant_win": True,
                "lobby_type": 7,
                "game_mode": 22,
                "players": [
                    {
                        "account_id": 154283108,
                        "player_slot": 0,
                        "hero_id": 54,
                        "kills": 8,
                        "deaths": 2,
                        "assists": 9,
                    },
                    {
                        "account_id": 841152019,
                        "player_slot": 128,
                        "hero_id": 67,
                        "kills": 5,
                        "deaths": 6,
                        "assists": 4,
                    },
                    {
                        "account_id": 753357154,
                        "player_slot": 129,
                        "hero_id": 53,
                        "kills": 14,
                        "deaths": 3,
                        "assists": 10,
                    },
                ],
            }
        )
        # Первый вызов отдаёт матч, последующие — пустой список
        mock_steam.get_matches_by_sequence.side_effect = [
            [sample_match],
            [],
            [],
            [],
        ]
        mock_steam.is_wanted_match.return_value = True
        mock_steam.get_player_summaries.return_value = {
            "76561198713622882": SteamProfileSummary(
                steam_id64="76561198713622882",
                persona_name="ProOpponent",
                avatar_url="https://example.com/avatar.jpg",
                profile_url="https://steamcommunity.com/profiles/76561198713622882",
            )
        }

        def fake_lolz_factory():
            client = MagicMock()

            def fake_get_value(steam_id: str, **_kwargs) -> InventoryValuation:
                # Богатый игрок на Radiant (account_id 154283108 -> 76561198114548836)
                if steam_id == "76561198114548836":
                    return InventoryValuation(
                        steam_id64=steam_id,
                        total_value_usd=420.0,
                        checked_at=time.time(),
                    )
                return InventoryValuation(
                    steam_id64=steam_id,
                    total_value_usd=12.5,
                    checked_at=time.time(),
                )

            client.get_steam_value.side_effect = fake_get_value
            return client

        cfg = AppConfig(
            steam_api_key="test_steam",
            lolz_tokens=["tok_a", "tok_b"],
            min_value_usd=100.0,
            opponent_strategy=OpponentStrategyType.MAX_KILLS,
            lolz_cooldown_seconds=0.02,
        )

        def on_hit(hit: MatchHit) -> None:
            hits.append(hit)
            stop_after_hit.set()

        engine = ScanEngine(
            config=cfg,
            cache_repo=repo,
            steam_client=mock_steam,
            lolz_client_factory=fake_lolz_factory,
            on_hit=on_hit,
        )
        try:
            engine.start()
            self.assertTrue(stop_after_hit.wait(timeout=4.0))
            engine.stop()

            self.assertEqual(len(hits), 1)
            hit = hits[0]
            self.assertEqual(hit.target_player.steam_id64, "76561198114548836")
            self.assertAlmostEqual(hit.valuation.total_value_usd, 420.0)
            # Должен выбраться соперник с 14 киллами (753357154 -> 76561198713622882)
            self.assertIsNotNone(hit.opponent)
            self.assertEqual(hit.opponent.steam_id64, "76561198713622882")
            self.assertIsNotNone(hit.opponent_profile)
            self.assertEqual(hit.opponent_profile.persona_name, "ProOpponent")
        finally:
            engine.close()
            repo.close()

    def test_lolz_timeout_requeues_task_and_recovers(self) -> None:
        repo = InventoryCacheRepository(":memory:")
        stop_after_hit = threading.Event()
        hits: list[MatchHit] = []
        logs: list[tuple[str, str]] = []
        attempts_by_id: dict[str, int] = {}

        mock_steam = MagicMock()
        mock_steam.get_tip_sequence.return_value = 500
        match = MatchInfo.from_raw(
            {
                "match_id": 777001,
                "match_seq_num": 501,
                "start_time": 1700000100,
                "duration": 1800,
                "radiant_win": True,
                "lobby_type": 7,
                "game_mode": 22,
                "players": [
                    {
                        "account_id": 154283108,
                        "player_slot": 0,
                        "hero_id": 54,
                        "kills": 7,
                        "deaths": 2,
                        "assists": 8,
                    },
                    {
                        "account_id": 753357154,
                        "player_slot": 128,
                        "hero_id": 53,
                        "kills": 11,
                        "deaths": 3,
                        "assists": 9,
                    },
                ],
            }
        )
        mock_steam.get_matches_by_sequence.side_effect = [[match], [], []]
        mock_steam.is_wanted_match.return_value = True
        mock_steam.get_player_summaries.return_value = {}

        def fake_lolz_factory():
            client = MagicMock()

            def fake_get_value(steam_id: str, **_kwargs) -> InventoryValuation:
                attempts_by_id[steam_id] = attempts_by_id.get(steam_id, 0) + 1
                if steam_id == "76561198114548836" and attempts_by_id[steam_id] <= 2:
                    raise LolzNetworkError("Read timed out. (read timeout=25.0)")
                if steam_id == "76561198114548836":
                    return InventoryValuation(
                        steam_id64=steam_id,
                        total_value_usd=350.0,
                        checked_at=time.time(),
                    )
                return InventoryValuation(
                    steam_id64=steam_id,
                    total_value_usd=5.0,
                    checked_at=time.time(),
                )

            client.get_steam_value.side_effect = fake_get_value
            return client

        cfg = AppConfig(
            steam_api_key="test_steam",
            lolz_tokens=["tok_retry"],
            min_value_usd=100.0,
            lolz_cooldown_seconds=0.02,
        )

        def on_hit(hit: MatchHit) -> None:
            hits.append(hit)
            stop_after_hit.set()

        engine = ScanEngine(
            config=cfg,
            cache_repo=repo,
            steam_client=mock_steam,
            lolz_client_factory=fake_lolz_factory,
            on_hit=on_hit,
            on_log=lambda lvl, msg: logs.append((lvl, msg)),
            max_task_retries=4,
        )
        try:
            engine.start()
            self.assertTrue(stop_after_hit.wait(timeout=4.0))
            engine.stop()

            self.assertEqual(len(hits), 1)
            self.assertEqual(attempts_by_id["76561198114548836"], 3)
            self.assertTrue(
                any("возвращён" in msg or "повтор" in msg for _lvl, msg in logs)
            )
        finally:
            engine.close()
            repo.close()

    def test_lolz_auth_error_keeps_key_active_and_retries(self) -> None:
        repo = InventoryCacheRepository(":memory:")
        stop_after_hit = threading.Event()
        hits: list[MatchHit] = []
        logs: list[tuple[str, str]] = []
        attempts_by_id: dict[str, int] = {}

        mock_steam = MagicMock()
        mock_steam.get_tip_sequence.return_value = 200
        match = MatchInfo.from_raw(
            {
                "match_id": 888001,
                "match_seq_num": 201,
                "start_time": 1700000100,
                "duration": 1800,
                "radiant_win": True,
                "lobby_type": 7,
                "game_mode": 22,
                "players": [
                    {
                        "account_id": 154283108,
                        "player_slot": 0,
                        "hero_id": 54,
                        "kills": 9,
                        "deaths": 2,
                        "assists": 7,
                    },
                    {
                        "account_id": 753357154,
                        "player_slot": 128,
                        "hero_id": 53,
                        "kills": 12,
                        "deaths": 4,
                        "assists": 6,
                    },
                ],
            }
        )
        mock_steam.get_matches_by_sequence.side_effect = [[match], [], []]
        mock_steam.is_wanted_match.return_value = True
        mock_steam.get_player_summaries.return_value = {}

        def flaky_auth_lolz_factory():
            client = MagicMock()

            def fake_get_value(steam_id: str, **_kwargs) -> InventoryValuation:
                attempts_by_id[steam_id] = attempts_by_id.get(steam_id, 0) + 1
                # Первые 2 раза эмулируем временный HTTP 403 (Cloudflare/WAF)
                if steam_id == "76561198114548836" and attempts_by_id[steam_id] <= 2:
                    raise LolzAuthError("Ошибка авторизации Lolz API (HTTP 403)")
                if steam_id == "76561198114548836":
                    return InventoryValuation(
                        steam_id64=steam_id,
                        total_value_usd=500.0,
                        checked_at=time.time(),
                    )
                return InventoryValuation(
                    steam_id64=steam_id,
                    total_value_usd=10.0,
                    checked_at=time.time(),
                )

            client.get_steam_value.side_effect = fake_get_value
            return client

        cfg = AppConfig(
            steam_api_key="test_steam",
            lolz_tokens=["single_tok"],
            min_value_usd=100.0,
            lolz_cooldown_seconds=0.02,
        )

        def on_hit(hit: MatchHit) -> None:
            hits.append(hit)
            stop_after_hit.set()

        engine = ScanEngine(
            config=cfg,
            cache_repo=repo,
            steam_client=mock_steam,
            lolz_client_factory=flaky_auth_lolz_factory,
            on_hit=on_hit,
            on_log=lambda lvl, msg: logs.append((lvl, msg)),
            max_task_retries=4,
        )
        try:
            engine.start()
            self.assertTrue(stop_after_hit.wait(timeout=4.0))
            snapshots = engine.get_key_snapshots()
            self.assertEqual(len(snapshots), 1)
            self.assertTrue(snapshots[0].is_active)
            self.assertEqual(engine.get_stats().active_keys, 1)

            engine.stop()
            self.assertEqual(len(hits), 1)
            self.assertEqual(attempts_by_id["76561198114548836"], 3)
            self.assertTrue(
                any("Ключ остаётся активным" in msg for _lvl, msg in logs)
            )
        finally:
            engine.close()
            repo.close()

    def test_scanner_logger_writes_to_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "logs" / "scanner.log"
            logger = ScannerLogger(log_path=log_file, console_output=False)
            try:
                logger.log("INFO", "Тест запуска")
                logger.log("WARN", "Тест таймаута")
                logger.log("ERROR", "Тест ошибки")
            finally:
                logger.close()

            content = log_file.read_text(encoding="utf-8")
            self.assertIn("[INFO] Тест запуска", content)
            self.assertIn("[WARNING] Тест таймаута", content)
            self.assertIn("[ERROR] Тест ошибки", content)

    def test_private_steam_profiles_skipped_before_lolz(self) -> None:
        repo = InventoryCacheRepository(":memory:")
        stop_after_hit = threading.Event()
        hits: list[MatchHit] = []
        lolz_called_ids: list[str] = []

        mock_steam = MagicMock()
        mock_steam.get_tip_sequence.return_value = 300
        match = MatchInfo.from_raw(
            {
                "match_id": 777999,
                "match_seq_num": 301,
                "start_time": 1700000100,
                "duration": 1800,
                "radiant_win": True,
                "lobby_type": 7,
                "game_mode": 22,
                "players": [
                    # Приватный профиль (community_visibility = 1) -> не должен идти в Lolz
                    {"account_id": 111111, "player_slot": 0, "hero_id": 1, "kills": 2, "deaths": 1, "assists": 1},
                    # Публичный богатый (154283108 -> 76561198114548836)
                    {"account_id": 154283108, "player_slot": 1, "hero_id": 54, "kills": 8, "deaths": 2, "assists": 5},
                    # Соперник на Dire
                    {"account_id": 753357154, "player_slot": 128, "hero_id": 53, "kills": 10, "deaths": 3, "assists": 4},
                ],
            }
        )
        mock_steam.get_matches_by_sequence.side_effect = [[match], [], []]
        mock_steam.is_wanted_match.return_value = True
        mock_steam.get_player_summaries.return_value = {
            "76561197960376839": SteamProfileSummary(
                "76561197960376839", "PrivateGuy", "", "", community_visibility=1
            ),
            "76561198114548836": SteamProfileSummary(
                "76561198114548836", "RichGuy", "", "", community_visibility=3
            ),
            "76561198713622882": SteamProfileSummary(
                "76561198713622882", "EnemyGuy", "", "", community_visibility=3
            ),
        }

        def fake_lolz_factory():
            client = MagicMock()

            def fake_get(steam_id: str, **_kw) -> InventoryValuation:
                lolz_called_ids.append(steam_id)
                val = 300.0 if steam_id == "76561198114548836" else 15.0
                return InventoryValuation(steam_id64=steam_id, total_value_usd=val, checked_at=time.time())

            client.get_steam_value.side_effect = fake_get
            return client

        cfg = AppConfig(
            steam_api_key="test_steam",
            lolz_tokens=["tok_1"],
            min_value_usd=100.0,
            lolz_cooldown_seconds=0.02,
        )
        engine = ScanEngine(
            config=cfg,
            cache_repo=repo,
            steam_client=mock_steam,
            lolz_client_factory=fake_lolz_factory,
            on_hit=lambda hit: (hits.append(hit), stop_after_hit.set()),
        )
        try:
            engine.start()
            self.assertTrue(stop_after_hit.wait(timeout=3.0))
            engine.stop()

            self.assertNotIn("76561197960376839", lolz_called_ids)
            self.assertIn("76561198114548836", lolz_called_ids)
            cached_priv = repo.get_valid("76561197960376839", ttl_seconds=3600)
            self.assertIsNotNone(cached_priv)
            self.assertTrue(cached_priv.is_private)
        finally:
            engine.close()
            repo.close()

    def test_pool_paces_from_request_start(self) -> None:
        pool = LolzKeyPool(tokens=["tok_pacer"], cooldown_seconds=0.30)
        try:
            stop = threading.Event()
            t0 = time.monotonic()
            slot1 = pool.acquire_slot(stop)
            self.assertIsNotNone(slot1)
            # Эмулируем запрос длительностью 0.15с (половина от 0.30с)
            time.sleep(0.15)
            pool.release_slot(slot1)

            slot2 = pool.acquire_slot(stop)
            elapsed = time.monotonic() - t0
            self.assertIsNotNone(slot2)
            pool.release_slot(slot2)

            # Второй запрос должен стартовать около ~0.30с от старта первого, а не ~0.45с
            self.assertGreaterEqual(elapsed, 0.28)
            self.assertLess(elapsed, 0.38)
        finally:
            pool.close()

    def test_detailed_inventory_check_and_unexpected_error_logging(self) -> None:
        repo = InventoryCacheRepository(":memory:")
        # Заранее положим одного игрока в кэш, чтобы проверить [КЭШ]
        repo.upsert(
            InventoryValuation(
                steam_id64="76561198078236361",  # account_id 117970633
                total_value_usd=25.0,
                checked_at=time.time(),
            )
        )

        logs: list[tuple[str, str]] = []
        hits: list[MatchHit] = []
        done_event = threading.Event()

        mock_steam = MagicMock()
        mock_steam.get_tip_sequence.return_value = 900
        match = MatchInfo.from_raw(
            {
                "match_id": 555777,
                "match_seq_num": 901,
                "start_time": 1700000100,
                "duration": 1800,
                "radiant_win": True,
                "lobby_type": 7,
                "game_mode": 22,
                "players": [
                    # Кэшированный (117970633 -> 76561198078236361)
                    {"account_id": 117970633, "player_slot": 0, "hero_id": 5, "kills": 1, "deaths": 2, "assists": 3},
                    # Богатый (154283108 -> 76561198114548836)
                    {"account_id": 154283108, "player_slot": 1, "hero_id": 54, "kills": 9, "deaths": 1, "assists": 4},
                    # Неожиданное исключение (227887182 -> 76561198188152910)
                    {"account_id": 227887182, "player_slot": 128, "hero_id": 88, "kills": 7, "deaths": 3, "assists": 5},
                    # Приватный ответ от Lolz (753357154 -> 76561198713622882)
                    {"account_id": 753357154, "player_slot": 129, "hero_id": 53, "kills": 12, "deaths": 2, "assists": 6},
                ],
            }
        )
        mock_steam.get_matches_by_sequence.side_effect = [[match], [], []]
        mock_steam.is_wanted_match.return_value = True
        mock_steam.get_player_summaries.return_value = {}

        checked_count = {"n": 0}
        checked_lock = threading.Lock()

        def fake_lolz_factory():
            client = MagicMock()

            def fake_get_value(steam_id: str, **_kw) -> InventoryValuation:
                with checked_lock:
                    checked_count["n"] += 1
                    if checked_count["n"] >= 3:
                        done_event.set()
                if steam_id == "76561198114548836":
                    return InventoryValuation(
                        steam_id64=steam_id,
                        total_value_usd=215.5,
                        checked_at=time.time(),
                    )
                if steam_id == "76561198713622882":
                    raise LolzPrivateInventoryError("Инвентарь или профиль Steam закрыт (Lolz HTTP 403)")
                raise RuntimeError("Неожиданный сбой парсинга")

            client.get_steam_value.side_effect = fake_get_value
            return client

        cfg = AppConfig(
            steam_api_key="test_steam",
            lolz_tokens=["tok_log_test"],
            min_value_usd=100.0,
            lolz_cooldown_seconds=0.01,
        )

        engine = ScanEngine(
            config=cfg,
            cache_repo=repo,
            steam_client=mock_steam,
            lolz_client_factory=fake_lolz_factory,
            on_hit=lambda hit: hits.append(hit),
            on_log=lambda lvl, msg: logs.append((lvl, msg)),
        )
        try:
            engine.start()
            self.assertTrue(done_event.wait(timeout=3.0))
            time.sleep(0.15)
            engine.stop()

            messages = [msg for _lvl, msg in logs]
            self.assertTrue(any("[КЭШ] 76561198078236361" in m and "$25.00 < $100.00" in m for m in messages))
            self.assertTrue(any("[LOLZ ->]" in m and "76561198114548836" in m for m in messages))
            self.assertTrue(any("[LOLZ OK] 76561198114548836" in m and "$215.50 >= $100.00 -> НАЙДЕН" in m for m in messages))
            self.assertTrue(any("[LOLZ ПРИВАТ] 76561198713622882" in m for m in messages))
            self.assertTrue(
                any(
                    lvl == "ERROR" and "Неожиданный сбой парсинга" in msg and "Traceback" in msg
                    for lvl, msg in logs
                )
            )
            self.assertGreaterEqual(engine.get_stats().errors_count, 1)
            self.assertEqual(len(hits), 1)
        finally:
            engine.close()
            repo.close()

    def test_scanner_logger_writes_exception_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "logs" / "scanner.log"
            logger = ScannerLogger(log_path=log_file, console_output=False)
            try:
                try:
                    raise ValueError("тестовое исключение")
                except ValueError as exc:
                    logger.log_exception("Контекст сбоя", exc)
            finally:
                logger.close()

            content = log_file.read_text(encoding="utf-8")
            self.assertIn("[ERROR] Контекст сбоя: тестовое исключение", content)
            self.assertIn("ValueError: тестовое исключение", content)

    def test_pool_overlaps_slow_requests_on_single_key(self) -> None:
        pool = LolzKeyPool(
            tokens=["single_slow_tok"],
            cooldown_seconds=0.08,
            max_concurrent_per_key=4,
        )
        try:
            stop = threading.Event()
            starts: list[float] = []
            lock = threading.Lock()

            def worker() -> None:
                slot = pool.acquire_slot(stop)
                self.assertIsNotNone(slot)
                with lock:
                    starts.append(time.monotonic())
                time.sleep(0.25)
                pool.release_slot(slot)

            t0 = time.monotonic()
            threads = [threading.Thread(target=worker) for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=3.0)
            elapsed = time.monotonic() - t0

            # Последовательно 3 * 0.25с = 0.75с+; параллельно должно уложиться < 0.55с
            self.assertEqual(len(starts), 3)
            self.assertLess(elapsed, 0.55)
            starts.sort()
            self.assertGreaterEqual(starts[1] - starts[0], 0.07)
            self.assertGreaterEqual(starts[2] - starts[1], 0.07)
        finally:
            pool.close()

    def test_scan_engine_concurrent_workers_per_key(self) -> None:
        repo = InventoryCacheRepository(":memory:")
        done_event = threading.Event()
        checked = {"n": 0}
        checked_lock = threading.Lock()

        mock_steam = MagicMock()
        mock_steam.get_tip_sequence.return_value = 700
        match = MatchInfo.from_raw(
            {
                "match_id": 888555,
                "match_seq_num": 701,
                "start_time": 1700000100,
                "duration": 1800,
                "radiant_win": True,
                "lobby_type": 7,
                "game_mode": 22,
                "players": [
                    {"account_id": 117970633, "player_slot": 0, "hero_id": 5, "kills": 1, "deaths": 2, "assists": 3},
                    {"account_id": 154283108, "player_slot": 1, "hero_id": 54, "kills": 9, "deaths": 1, "assists": 4},
                    {"account_id": 227887182, "player_slot": 128, "hero_id": 88, "kills": 7, "deaths": 3, "assists": 5},
                ],
            }
        )
        mock_steam.get_matches_by_sequence.side_effect = [[match], [], []]
        mock_steam.is_wanted_match.return_value = True
        mock_steam.get_player_summaries.return_value = {}

        def slow_lolz_factory():
            client = MagicMock()

            def fake_get(steam_id: str, **_kw) -> InventoryValuation:
                time.sleep(0.25)
                with checked_lock:
                    checked["n"] += 1
                    if checked["n"] >= 3:
                        done_event.set()
                return InventoryValuation(
                    steam_id64=steam_id,
                    total_value_usd=10.0,
                    checked_at=time.time(),
                )

            client.get_steam_value.side_effect = fake_get
            return client

        cfg = AppConfig(
            steam_api_key="test_steam",
            lolz_tokens=["single_key"],
            min_value_usd=100.0,
            lolz_cooldown_seconds=0.05,
            lolz_workers_per_key=3,
        )
        engine = ScanEngine(
            config=cfg,
            cache_repo=repo,
            steam_client=mock_steam,
            lolz_client_factory=slow_lolz_factory,
        )
        try:
            t0 = time.monotonic()
            engine.start()
            self.assertTrue(done_event.wait(timeout=3.0))
            elapsed = time.monotonic() - t0
            engine.stop()
            self.assertLess(elapsed, 0.55)
        finally:
            engine.close()
            repo.close()


if __name__ == "__main__":
    unittest.main()
