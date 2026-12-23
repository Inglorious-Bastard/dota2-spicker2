from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from dota_scanner.exceptions import SteamApiError
from dota_scanner.pipeline import ScanState
from dota_scanner.models import (
    AppConfig,
    InventoryValuation,
    KeySlotSnapshot,
    MatchHit,
    MatchInfo,
    MatchPlayer,
    OpponentStrategyType,
    ScannerStats,
    SteamProfileSummary,
)
from dota_scanner.storage import ConfigStorage, InventoryCacheRepository
from dota_scanner.ui.accounts_tab import AccountDialog
from dota_scanner.ui.coordinator import ScanCoordinator
from dota_scanner.ui.key_manager_dialog import KeyManagerDialog
from dota_scanner.ui.main_window import MainWindow


def make_avatar(color_hex: str, letter: str) -> QPixmap:
    pix = QPixmap(32, 32)
    pix.fill(QColor(color_hex))
    p = QPainter(pix)
    p.setPen(QColor("#FFFFFF"))
    p.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, letter)
    p.end()
    return pix


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def wait_for(self, condition) -> None:
        deadline = time.monotonic() + 3
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(condition())

    def test_startup_error_retry_and_nonblocking_close(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def slow_poll(**kwargs):
            entered.set()
            release.wait(5)
            return []

        with tempfile.TemporaryDirectory() as tmp:
            storage = ConfigStorage(Path(tmp) / "config.json")
            storage.save(AppConfig(steam_api_key="test", lolz_tokens=["token"], lolz_workers_per_key=1))
            coordinator = ScanCoordinator(storage, InventoryCacheRepository(":memory:"), Path(tmp) / "test.log")
            window = MainWindow(coordinator)
            window.show()
            try:
                with (
                    patch(
                        "dota_scanner.clients.SteamDotaClient.get_tip_sequence",
                        side_effect=[SteamApiError("offline"), 1],
                    ),
                    patch(
                        "dota_scanner.clients.SteamDotaClient.get_matches_by_sequence",
                        side_effect=slow_poll,
                    ),
                    patch.object(coordinator.file_logger, "log"),
                ):
                    window.start_stop_btn.click()
                    self.wait_for(lambda: window.status_state_lbl.text() == "Статус: Ошибка")
                    self.assertEqual(window.start_stop_btn.text(), "Старт")
                    window.start_stop_btn.click()
                    self.wait_for(entered.is_set)
                    self.wait_for(lambda: window.status_state_lbl.text() == "Статус: Сканирует")
                    window.start_stop_btn.click()
                    self.assertEqual(coordinator.engine.state, ScanState.STOPPING)
                    self.assertFalse(window.start_stop_btn.isEnabled())
                    self.assertFalse(window.close())
                    self.assertTrue(window.isVisible())
                    self.assertEqual(coordinator.cache_repo.count_entries(), 0)
                    release.set()
                    self.wait_for(lambda: not window.isVisible())
                    self.assertEqual(coordinator.engine.state, ScanState.CLOSED)
            finally:
                release.set()
                coordinator.engine.stop()
                if window.isVisible():
                    window.close()
                self.app.processEvents()

    def test_accounts_tab_only_adds_and_displays_pool_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            path = directory / "fixture.maFile"
            path.touch()
            window = MainWindow(ScanCoordinator(
                ConfigStorage(directory / "config.json"),
                InventoryCacheRepository(":memory:"),
                directory / "test.log",
            ))
            try:
                window.show()
                tab = window.accounts_tab
                window.tabs.setCurrentWidget(tab)
                self.assertEqual(window.tabs.tabText(window.tabs.currentIndex()), "Аккаунты")
                self.assertEqual(tab.findChildren(QPushButton), [tab.add])
                dialog = AccountDialog(tab, tab.pool)
                dialog.login.setText("test")
                dialog.password.setText("example")
                dialog.path.setText(str(path))
                with patch("dota_scanner.accounts._protect_password", return_value=b"protected"):
                    dialog._save()
                tab.refresh()
                with tab.pool.borrow("task") as lease:
                    self.assertEqual(lease.login, "test")
                    tab.refresh()
                    self.assertEqual(tab.table.item(0, 2).text(), "task")
                tab.refresh()
                self.assertEqual(tab.table.item(0, 1).text(), "Свободен")
            finally:
                window.close()

    def test_steam_invite_acceptance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            window = MainWindow(ScanCoordinator(
                ConfigStorage(directory / "config.json"),
                InventoryCacheRepository(":memory:"),
                directory / "steam.log",
            ))
            try:
                processing = window.coordinator.steam_processing
                target = "76561198000000000"
                pending = window.demo.steam_pending
                accepted = window.demo.steam_accepted
                for status in ("pending", "accepted", "accepted"):
                    thread = threading.Thread(target=processing.status_changed.emit,
                                              args=("sender", target, status))
                    thread.start()
                    thread.join()
                    QApplication.processEvents()
                    self.assertEqual(pending.count(), int(status == "pending"))
                self.assertEqual(accepted.count(), 1)
                self.assertIn(target, accepted.item(0).text())
                self.assertTrue(window.tabs.widget(2).isAncestorOf(accepted))
                processing.status_changed.emit("other", target, "pending")
                processing.status_changed.emit("other", target, "timeout")
                self.assertEqual(pending.count(), 0)
                self.assertEqual(accepted.count(), 1)
            finally:
                window.close()

    def test_demo_tabs_persist_history_and_drafts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)

            def open_window():
                return MainWindow(ScanCoordinator(
                    ConfigStorage(directory / "config.json"),
                    InventoryCacheRepository(":memory:"),
                    directory / "demo.log",
                ))

            window = open_window()
            try:
                self.assertEqual([window.tabs.tabText(i) for i in range(3)],
                                 ["Сканер", "Отписал", "Чаты"])
                window.tabs.setCurrentIndex(1)
                demo = window.demo
                demo.accept.click()
                self.assertEqual(window.tabs.currentIndex(), 2)
                self.assertEqual(demo.pending.count(), 1)
                self.assertEqual(demo.current, "Ника")
                demo.editor.setText("Привет <тест>")
                demo.editor.returnPressed.emit()
                demo.editor.setText("Черновик")
            finally:
                window.close()

            window = open_window()
            try:
                demo = window.demo
                self.assertEqual(demo.pending.count(), 1)
                demo.search.setText("ника")
                self.assertTrue(demo.contacts.item(0).isHidden())
                demo.contacts.setCurrentRow(2)
                self.assertIn("Привет <тест>", demo.history.toPlainText())
                self.assertEqual(demo.editor.text(), "Черновик")
            finally:
                window.close()

    def test_main_window_dynamic_filtering_and_visual_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_storage = ConfigStorage(tmp_path / "config.json")
            cfg_storage.save(
                AppConfig(
                    steam_api_key="demo_steam_key",
                    lolz_tokens=["lzt_demo_1111aaaa", "lzt_demo_2222bbbb", "lzt_demo_3333cccc"],
                    min_value_usd=100.0,
                    opponent_strategy=OpponentStrategyType.MAX_KILLS,
                )
            )
            cache_repo = InventoryCacheRepository(tmp_path / "cache.db")
            coordinator = ScanCoordinator(
                config_storage=cfg_storage,
                cache_repo=cache_repo,
                log_path=tmp_path / "scanner.log",
            )
            window = MainWindow(coordinator=coordinator)

            try:
                match1 = MatchInfo(
                    match_id=9130538216,
                    match_seq_num=7665404431,
                    start_time=int(time.time()) - 2100,
                    duration=1920,
                    radiant_win=False,
                    lobby_type=7,
                    game_mode=22,
                    players=(),
                )
                hit1 = MatchHit(
                    match=match1,
                    target_player=MatchPlayer(154283108, "76561198114548836", 0, "RADIANT", 54, 8, 2, 11),
                    valuation=InventoryValuation("76561198114548836", 1480.50, checked_at=time.time()),
                    opponent=MatchPlayer(753357154, "76561198713622882", 129, "DIRE", 53, 14, 3, 10),
                    opponent_profile=SteamProfileSummary(
                        "76561198713622882",
                        "ShadowBlade",
                        "",
                        "https://steamcommunity.com/profiles/76561198713622882",
                    ),
                    found_at=time.time(),
                )
                hit2 = MatchHit(
                    match=match1,
                    target_player=MatchPlayer(914327227, "76561198874592955", 1, "RADIANT", 44, 12, 5, 8),
                    valuation=InventoryValuation("76561198874592955", 165.00, checked_at=time.time(), from_cache=True),
                    opponent=MatchPlayer(117970633, "76561198078236361", 128, "DIRE", 102, 6, 4, 14),
                    opponent_profile=SteamProfileSummary(
                        "76561198078236361",
                        "MiracleFan",
                        "",
                        "https://steamcommunity.com/profiles/76561198078236361",
                    ),
                    found_at=time.time() - 45,
                )

                coordinator.avatar_loader.set_pixmap_for_test(
                    "76561198713622882", make_avatar("#2563EB", "S")
                )
                coordinator.avatar_loader.set_pixmap_for_test(
                    "76561198078236361", make_avatar("#7C3AED", "M")
                )

                window._on_hit_received(hit2)
                window._on_hit_received(hit1)
                self.assertEqual(window.table_model.rowCount(), 2)

                window._on_hit_received(replace(hit1, app_id=None))
                self.assertEqual(window.table_model.rowCount(), 2)
                coordinator.save_config(replace(coordinator.config, dota_only_inventory=False))
                window._sync_ui_from_config()
                self.assertEqual(window.table_model.rowCount(), 1)
                self.assertIsNone(window.table_model.get_hit_at(0).app_id)
                coordinator.save_config(replace(coordinator.config, dota_only_inventory=True))
                window._sync_ui_from_config()
                self.assertEqual(window.table_model.rowCount(), 2)

                # Порог 200 должен оставить только hit1 ($1480.50)
                window.threshold_spin.setValue(200.0)
                self.assertEqual(window.table_model.rowCount(), 1)

                # Возвращаем порог 100 -> снова 2 строки
                window.threshold_spin.setValue(100.0)
                self.assertEqual(window.table_model.rowCount(), 2)

                window._update_stats(
                    ScannerStats(
                        current_seq=7665404431,
                        matches_processed=42,
                        queue_size=18,
                        checked_total=124,
                        cache_hits=31,
                        hits_found=2,
                        active_keys=3,
                        total_keys=3,
                    )
                )
                window._append_log("INFO", "Старт мониторинга матчей с sequence 7665404400")
                window._append_log("INFO", "Найден игрок 76561198114548836 ($1,480.50) -> соперник ShadowBlade (14 kills)")

                window.hits_table.selectRow(0)
                window.show()
                self.app.processEvents()

                # Снимаем скриншот главного окна и диалога настроек для визуальной проверки
                out_dir = tmp_path / "shots"
                out_dir.mkdir(parents=True, exist_ok=True)
                window.grab().save(str(out_dir / "main_window.png"))

                dlg = KeyManagerDialog(
                    config=coordinator.config,
                    snapshots=[
                        KeySlotSnapshot("lzt_...aaaa", True, 0.0, 44, 0, ""),
                        KeySlotSnapshot("lzt_...bbbb", True, 2.4, 41, 1, "HTTP 429 cooldown"),
                        KeySlotSnapshot("lzt_...cccc", False, 0.0, 3, 1, "HTTP 401"),
                    ],
                    parent=window,
                )
                dlg.show()
                self.app.processEvents()
                dlg.grab().save(str(out_dir / "key_dialog.png"))
                dlg.close()

                self.assertTrue((out_dir / "main_window.png").exists())
                self.assertTrue((out_dir / "key_dialog.png").exists())
            finally:
                window.close()


if __name__ == "__main__":
    unittest.main()
