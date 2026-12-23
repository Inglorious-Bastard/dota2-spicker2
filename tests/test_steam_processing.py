import tempfile
import unittest
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from steam.enums import EFriendRelationship, EResult
from steam.steamid import SteamID

from dota_scanner.accounts import AccountPool
from dota_scanner.steamAccount import SteamAccount
from dota_scanner.steam_processing import SteamProcessing


TARGET = "76561198000000000"


class InviteTests(unittest.TestCase):
    def setUp(self):
        with patch("dota_scanner.steamAccount.SteamClient") as client:
            self.account = SteamAccount("test", "test")
            self.client = client.return_value
        self.client.logged_on = True
        self.client.friends = {}
        self.account._wait_for_friends = Mock()
        self.account.send_friend_request = Mock()
        self.pending = Mock()
        self.user = SimpleNamespace(steam_id=SteamID(TARGET), name="target")

    def wait(self, timeout=1):
        return self.account.invite_and_wait(TARGET, lambda: False, self.pending, timeout)

    def test_only_target_acceptance_finishes(self):
        users = iter([SimpleNamespace(steam_id=SteamID(int(TARGET) + 1), name="other"), self.user])
        self.client.sleep.side_effect = lambda _: self.account.on_friend_accepted(next(users))
        self.assertEqual(self.wait(), "accepted")
        self.assertEqual(self.client.sleep.call_count, 2)
        self.pending.assert_called_once()
        self.account.send_friend_request.assert_called_once_with(SteamID(TARGET))

    def test_existing_relationships(self):
        self.client.friends[self.user.steam_id] = self.user
        for relation, expected in [
            (EFriendRelationship.Friend, "already_friends"),
            (EFriendRelationship.RequestRecipient, "incoming"),
            (EFriendRelationship.RequestInitiator, "timeout"),
        ]:
            self.user.relationship = relation
            self.assertEqual(self.wait(0), expected)
        self.account.send_friend_request.assert_not_called()

    def test_failure_during_send(self):
        self.account.send_friend_request.side_effect = lambda target: self.account.on_add_result(
            EResult.Fail, target
        )
        self.assertEqual(self.wait(), "failed")
        self.pending.assert_not_called()

    def test_removal(self):
        self.client.sleep.side_effect = lambda _: self.account.on_friend_removed(self.user)
        self.assertEqual(self.wait(), "removed")


class ProcessingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.pool = AccountPool(root)
        self.addCleanup(self.pool.close)
        self.path = root / "test.maFile"
        self.path.touch()
        self.image = root / "avatar.jpg"
        self.image.touch()
        with patch("dota_scanner.accounts._protect_password", return_value=b"protected"):
            self.pool.save("sender", self.path, "password")
        self.pool.credentials = Mock(return_value=("password", self.path))
        self.processing = SteamProcessing(self.pool)
        self.addCleanup(self.processing.shutdown)
        factory = patch("dota_scanner.steam_processing.SteamAccount")
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        self.account = self.factory.return_value
        self.account.client.steam_id = int(TARGET) + 1

    def start_task(self):
        return self.processing.process("sender", TARGET, self.image, "name")

    def test_order_and_release(self):
        self.account.invite_and_wait.return_value = "accepted"
        self.assertEqual(self.start_task().result(3), "accepted")
        self.factory.assert_called_once_with("sender", "password", self.path)
        self.assertEqual(self.account.method_calls[:4], [
            call.login(), call.set_avatar(self.image), call.set_online(), call.set_nickname("name")
        ])
        self.account.logout.assert_called_once()
        self.assertTrue(self.pool.snapshot()[0].available)
        self.assertEqual(self.processing.statuses["sender", TARGET], "accepted")

    def test_stop_and_exclusive_lease(self):
        entered = Event()
        resume = Event()

        def wait(target, stopped, pending, timeout):
            pending()
            entered.set()
            resume.wait(3)
            return "stopped" if stopped() else "timeout"

        self.account.invite_and_wait.side_effect = wait
        future = self.start_task()
        self.assertTrue(entered.wait(2))
        self.assertEqual(self.processing.statuses["sender", TARGET], "pending")
        with self.assertRaises(ValueError):
            self.start_task()
        self.processing.stop("sender")
        resume.set()
        self.assertEqual(future.result(3), "stopped")
        self.assertTrue(self.pool.snapshot()[0].available)

    def test_profile_failure_releases_account(self):
        self.account.set_avatar.side_effect = RuntimeError("private")
        self.assertEqual(self.start_task().result(3), "avatar_error")
        self.account.invite_and_wait.assert_not_called()
        self.account.logout.assert_called_once()
        self.assertTrue(self.pool.snapshot()[0].available)
