from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from dota_scanner.clients import LolzClient, SteamDotaClient
from dota_scanner.constants import ANON_ACCOUNT_ID
from dota_scanner.exceptions import (
    LolzAuthError,
    LolzPrivateInventoryError,
    LolzRateLimitError,
    SteamApiError,
)
from dota_scanner.models import InventoryValuation, MatchInfo, account_id_to_steam64
from dota_scanner.storage import ConfigStorage, InventoryCacheRepository
from dota_scanner.strategies import (
    FirstOpenOpponentSelector,
    MaxKillsOpponentSelector,
)


def make_sample_match_raw() -> dict:
    return {
        "match_id": 9130538216,
        "match_seq_num": 7665404431,
        "start_time": 1700000000,
        "duration": 1920,
        "radiant_win": False,
        "lobby_type": 7,
        "game_mode": 22,
        "players": [
            {
                "account_id": 1067312214,
                "player_slot": 0,
                "hero_id": 105,
                "kills": 4,
                "deaths": 7,
                "assists": 10,
            },
            {
                "account_id": 914327227,
                "player_slot": 1,
                "hero_id": 44,
                "kills": 12,
                "deaths": 5,
                "assists": 8,
            },
            {
                "account_id": ANON_ACCOUNT_ID,
                "player_slot": 3,
                "hero_id": 123,
                "kills": 3,
                "deaths": 9,
                "assists": 6,
            },
            {
                "account_id": 117970633,
                "player_slot": 128,
                "hero_id": 102,
                "kills": 6,
                "deaths": 4,
                "assists": 14,
            },
            {
                "account_id": 227887182,
                "player_slot": 129,
                "hero_id": 88,
                "kills": 15,
                "deaths": 2,
                "assists": 11,
            },
            {
                "account_id": ANON_ACCOUNT_ID,
                "player_slot": 132,
                "hero_id": 39,
                "kills": 20,
                "deaths": 1,
                "assists": 5,
            },
        ],
    }


class CoreLogicTests(unittest.TestCase):
    def test_account_id_conversion_and_match_parsing(self) -> None:
        self.assertIsNone(account_id_to_steam64(ANON_ACCOUNT_ID))
        self.assertEqual(account_id_to_steam64(117970633), "76561198078236361")

        match = MatchInfo.from_raw(make_sample_match_raw())
        self.assertEqual(match.match_id, 9130538216)
        self.assertEqual(len(match.open_players()), 4)

        radiant_rich = match.open_players()[0]
        self.assertEqual(radiant_rich.team, "RADIANT")

        opponents = match.open_opponents_for(radiant_rich)
        self.assertEqual(len(opponents), 2)
        self.assertTrue(all(p.team == "DIRE" for p in opponents))

    def test_opponent_selectors(self) -> None:
        match = MatchInfo.from_raw(make_sample_match_raw())
        target = match.open_players()[0]  # Radiant

        first_sel = FirstOpenOpponentSelector()
        first_opp = first_sel.select(match, target)
        self.assertIsNotNone(first_opp)
        self.assertEqual(first_opp.account_id, 117970633)

        # На Dire есть аноним с 20 киллами, но он должен игнорироваться,
        # выбирается открытый игрок с 15 киллами (account_id 227887182).
        max_kills_sel = MaxKillsOpponentSelector()
        best_opp = max_kills_sel.select(match, target)
        self.assertIsNotNone(best_opp)
        self.assertEqual(best_opp.account_id, 227887182)
        self.assertEqual(best_opp.kills, 15)

    def test_sqlite_cache_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cache.db"
            repo = InventoryCacheRepository(db_path)
            try:
                now = 1_700_000_000.0
                val = InventoryValuation(
                    steam_id64="76561198078236361",
                    total_value_usd=342.5,
                    checked_at=now,
                )
                repo.upsert(val)
                self.assertEqual(repo.count_entries(), 1)

                hit = repo.get_valid("76561198078236361", ttl_seconds=3600, now=now + 100)
                self.assertIsNotNone(hit)
                self.assertTrue(hit.from_cache)
                self.assertAlmostEqual(hit.total_value_usd, 342.5)

                expired = repo.get_valid("76561198078236361", ttl_seconds=3600, now=now + 4000)
                self.assertIsNone(expired)
            finally:
                repo.close()

    def test_lolz_client_typed_errors_and_success(self) -> None:
        mock_session = MagicMock()
        mock_session.headers = {}

        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"data": {"totalValue": 512.75, "currencyIcon": "$"}}
        mock_session.get.return_value = ok_resp

        client = LolzClient(token="tok_123", session=mock_session)
        val = client.get_steam_value("76561198078236361", currency="usd", app_id=570)
        self.assertAlmostEqual(val.total_value_usd, 512.75)

        rate_resp = MagicMock(status_code=429)
        mock_session.get.return_value = rate_resp
        with self.assertRaises(LolzRateLimitError):
            client.get_steam_value("76561198078236361")

        auth_resp = MagicMock(status_code=401)
        mock_session.get.return_value = auth_resp
        with self.assertRaises(LolzAuthError):
            client.get_steam_value("76561198078236361")

        priv_resp = MagicMock(status_code=200)
        priv_resp.json.return_value = {"data": {"totalValue": None}}
        mock_session.get.return_value = priv_resp
        with self.assertRaises(LolzPrivateInventoryError):
            client.get_steam_value("76561198078236361")

        # 403 от Lolz JSON (приватный инвентарь) -> LolzPrivateInventoryError
        json_403 = MagicMock(status_code=403, text='{"errors":["Inventory is private"]}')
        json_403.json.return_value = {"errors": ["Inventory is private"]}
        json_403.headers = {"content-type": "application/json"}
        mock_session.get.return_value = json_403
        with self.assertRaises(LolzPrivateInventoryError):
            client.get_steam_value("76561198078236361")

        # 403 от Cloudflare WAF (HTML) -> LolzAuthError (ключ остаётся активным и ретраит)
        cf_403 = MagicMock(status_code=403, text="<html><title>Just a moment...</title></html>")
        cf_403.headers = {"content-type": "text/html"}
        mock_session.get.return_value = cf_403
        with self.assertRaises(LolzAuthError):
            client.get_steam_value("76561198078236361")

    def test_steam_player_summaries_and_config_storage(self) -> None:
        mock_session = MagicMock()
        resp = MagicMock(status_code=200)
        resp.json.return_value = {
            "response": {
                "players": [
                    {
                        "steamid": "76561198188152910",
                        "personaname": "DendiTest",
                        "avatarmedium": "https://example.com/a_med.jpg",
                        "profileurl": "https://steamcommunity.com/profiles/76561198188152910/",
                    }
                ]
            }
        }
        mock_session.get.return_value = resp

        steam = SteamDotaClient(api_key="steam_secret", session=mock_session)
        profiles = steam.get_player_summaries(["76561198188152910"])
        self.assertIn("76561198188152910", profiles)
        self.assertEqual(profiles["76561198188152910"].persona_name, "DendiTest")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            storage = ConfigStorage(cfg_path)
            cfg = storage.load()
            cfg.steam_api_key = "k_steam"
            cfg.lolz_tokens = ["t1", "t2"]
            cfg.min_value_usd = 250.0
            cfg.lolz_cooldown_seconds = 1.4
            cfg.lolz_workers_per_key = 6
            storage.save(cfg)

            loaded = storage.load()
            self.assertEqual(loaded.steam_api_key, "k_steam")
            self.assertEqual(loaded.lolz_tokens, ["t1", "t2"])
            self.assertAlmostEqual(loaded.min_value_usd, 250.0)
            self.assertAlmostEqual(loaded.lolz_cooldown_seconds, 1.4)
            self.assertEqual(loaded.lolz_workers_per_key, 6)


if __name__ == "__main__":
    unittest.main()
