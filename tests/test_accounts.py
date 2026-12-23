from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from dota_scanner.accounts import AccountLease, AccountPool


class AccountPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / "fixture.maFile"
        self.path.touch()
        self.pool = AccountPool(self.directory)
        self.addCleanup(self.pool.close)
        self.protect = self.enterContext(
            patch("dota_scanner.accounts._protect_password", return_value=b"protected")
        )
        self.pool.save("Test", self.path, "example-password")

    def test_only_one_winner_and_no_stale_release(self) -> None:
        barrier = threading.Barrier(12)

        def claim(i: int) -> AccountLease | None:
            barrier.wait(timeout=5)
            return self.pool.acquire(f"worker-{i}")

        with ThreadPoolExecutor(max_workers=12) as executor:
            winners = [lease for lease in executor.map(claim, range(12)) if lease]
        self.assertEqual(len(winners), 1)
        first = winners[0]
        with self.assertRaises(ValueError):
            self.pool.remove("TEST")
        with self.assertRaises(ValueError):
            self.pool.save("test", self.path, "", edit=True)
        self.pool.release(first)
        second = self.pool.acquire(first.owner)
        with self.assertRaises(ValueError):
            self.pool.release(first)
        self.assertIsNone(self.pool.acquire("other"))
        self.pool.release(second)
        self.assertTrue(self.pool.snapshot()[0].available)

    def test_borrow_releases_on_error_and_skips_missing_files(self) -> None:
        other = self.directory / "other.maFile"
        other.touch()
        self.pool.save("other", other, "example")
        with self.assertRaisesRegex(RuntimeError, "task"):
            with self.pool.borrow("one") as first, self.pool.borrow("two") as second:
                self.assertNotEqual(first.login, second.login)
                self.assertIsNone(self.pool.acquire("three"))
                raise RuntimeError("task")
        self.assertTrue(all(row.available for row in self.pool.snapshot()))
        self.pool.remove("other")
        self.assertTrue(other.exists())
        self.path.unlink()
        self.assertIsNone(self.pool.acquire("task"))
        self.assertFalse(self.pool.snapshot()[0].available)

    def test_edit_and_restart(self) -> None:
        other = self.directory / "replacement.maFile"
        other.touch()
        with self.assertRaises(ValueError):
            self.pool.save("TEST", other, "example")
        with self.assertRaises(ValueError):
            self.pool.save("other", self.path, "example")
        self.protect.reset_mock()
        self.pool.save("test", other, "", edit=True)
        self.protect.assert_not_called()
        self.pool.acquire("one")
        self.pool.close()
        reopened = AccountPool(self.directory)
        self.addCleanup(reopened.close)
        row, = reopened.snapshot()
        self.assertTrue(row.available)
        self.assertEqual(row.mafile, other.resolve())
        db = sqlite3.connect(self.directory / "accounts.db")
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT password_dpapi FROM accounts").fetchone(), (b"protected",))

    def test_protection_failure_does_not_save_plaintext(self) -> None:
        self.protect.side_effect = RuntimeError("DPAPI")
        with self.assertRaises(RuntimeError):
            self.pool.save("test", self.path, "changed", edit=True)
        self.assertNotIn(b"changed", (self.directory / "accounts.db").read_bytes())
