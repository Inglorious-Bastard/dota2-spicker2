from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from dota_scanner.logger import ScannerLogger
from dota_scanner.ui.main_window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Dota2InventoryScanner")
    try:
        window = MainWindow()
        window.coordinator.file_logger.install_exception_hooks()
        window.coordinator.log_event(
            "INFO",
            f"Приложение запущено (лог-файл: {window.coordinator.file_logger.log_path})",
        )
        window.show()
        return app.exec()
    except Exception as exc:
        fallback_logger = ScannerLogger()
        fallback_logger.log_exception("Критическая ошибка запуска приложения", exc)
        fallback_logger.close()
        raise


if __name__ == "__main__":
    raise SystemExit(main())
