from __future__ import annotations

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

from dota_scanner.evaluation import HitEvaluationService
from dota_scanner.models import InventoryValuation, SteamProfileSummary
from dota_scanner.storage import InventoryCacheRepository


class ProfileCacheTests(unittest.TestCase):
    def test_expiry_and_eviction(self) -> None:
        service = HitEvaluationService(MagicMock(), MagicMock(), profile_ttl=100)
        profile = SteamProfileSummary("1", "player", "", "")
        with patch("dota_scanner.evaluation.time.monotonic", return_value=10):
            service.cache_profiles({"1": profile})
        with patch("dota_scanner.evaluation.time.monotonic", return_value=30):
            self.assertEqual(service.get_cached_profile("1"), profile)
            service.set_profile_ttl(10)
            self.assertIsNone(service.get_cached_profile("1"))

        service.set_profile_ttl(0)
        service.cache_profiles({str(index): profile for index in range(5000)})
        self.assertEqual(service.get_cached_profile("0"), profile)
        service.cache_profiles({"another": profile})
        self.assertIsNone(service.get_cached_profile("1"))
        self.assertEqual(service.get_cached_profile("0"), profile)


class InventoryCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "cache.db"

    def test_scope_and_currency_survive_reopen_and_expire_independently(self) -> None:
        with closing(InventoryCacheRepository(self.path)) as repo:
            repo.upsert(InventoryValuation("1", 10, checked_at=100))
            repo.upsert(InventoryValuation("1", 20, checked_at=120), app_id=None)
            repo.upsert(InventoryValuation("1", 30, "EUR", checked_at=130))
            repo.upsert(InventoryValuation("1", 0, is_private=True, checked_at=140), app_id=730)
            with self.assertRaises(ValueError):
                repo.upsert(InventoryValuation("1", 40), app_id=0)

        with closing(InventoryCacheRepository(self.path)) as repo:
            self.assertEqual(repo.count_entries(), 4)
            self.assertEqual(repo.get_valid("1", 50, now=150).total_value_usd, 10)
            self.assertIsNone(repo.get_valid("1", 50, now=151))
            self.assertEqual(repo.get_valid("1", 0, app_id=None).total_value_usd, 20)
            self.assertEqual(repo.get_valid("1", 0, currency="eur").total_value_usd, 30)
            self.assertTrue(repo.get_valid("1", 0, app_id=730).is_private)
            self.assertEqual(repo.clear_expired(50, now=151), 1)
            self.assertEqual(repo.count_entries(), 3)

    def test_concurrent_writes_keep_newest_per_scope(self) -> None:
        with closing(InventoryCacheRepository(self.path)) as repo:
            def write(timestamp: int) -> None:
                app_id = None if timestamp % 2 else 570
                repo.upsert(InventoryValuation("1", timestamp, checked_at=timestamp), app_id=app_id)

            with ThreadPoolExecutor(max_workers=4) as executor:
                list(executor.map(write, range(40, 0, -1)))
            self.assertEqual(repo.get_valid("1", 0).total_value_usd, 40)
            self.assertEqual(repo.get_valid("1", 0, app_id=None).total_value_usd, 39)

    def test_migration_preserves_unscoped_data_without_serving_it(self) -> None:
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE inventory_cache (
                    steam_id64 TEXT PRIMARY KEY, total_value_usd REAL NOT NULL,
                    currency TEXT, is_private INTEGER, checked_at REAL
                );
                CREATE INDEX idx_inventory_checked_at ON inventory_cache (checked_at);
                INSERT INTO inventory_cache VALUES ('1', 42, 'usd', 0, 100);
            """)
        with closing(InventoryCacheRepository(self.path)) as repo:
            self.assertIsNone(repo.get_valid("1", 0))
            self.assertIsNone(repo.get_valid("1", 0, app_id=None))
            repo.upsert(InventoryValuation("1", 8))
        with closing(InventoryCacheRepository(self.path)) as repo:
            self.assertEqual(repo.get_valid("1", 0).total_value_usd, 8)
        with closing(sqlite3.connect(self.path)) as db:
            old = db.execute("SELECT total_value_usd FROM inventory_cache_legacy").fetchone()
            self.assertEqual(old, (42,))
            self.assertIn("idx_inventory_checked_at", {
                row[1] for row in db.execute("PRAGMA index_list(inventory_cache)")
            })
