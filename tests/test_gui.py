from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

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
