from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPixmap

from dota_scanner.steam_processing import SteamProcessing
from dota_scanner.accounts import AccountPool
from dota_scanner.logger import ScannerLogger
from dota_scanner.models import (
    AppConfig,
    MatchHit,
    OpponentStrategyType,
    ScannerStats,
)
from dota_scanner.pipeline import ScanEngine
from dota_scanner.storage import ConfigStorage, InventoryCacheRepository


class AvatarLoader(QObject):
    """Асинхронный загрузчик и кэш аватарок Steam в QPixmap."""

    avatar_ready = Signal(str)

    def __init__(
        self,
        parent: QObject | None = None,
        on_log: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="Avatar")
        self._cache: dict[str, QPixmap] = {}
        self._pending: set[str] = set()
        self._on_log = on_log or (lambda _lvl, _msg: None)
        self._image_loaded.connect(self._on_image_loaded)

    _image_loaded = Signal(str, QImage)

    def get_pixmap(self, steam_id64: str, avatar_url: str, label: str = "?") -> QPixmap:
        if steam_id64 in self._cache:
            return self._cache[steam_id64]

        if avatar_url and steam_id64 not in self._pending:
            self._pending.add(steam_id64)
            self._executor.submit(self._download_image, steam_id64, avatar_url)

        return self._make_placeholder(label)

    def set_pixmap_for_test(self, steam_id64: str, pixmap: QPixmap) -> None:
        self._cache[steam_id64] = pixmap

    def _download_image(self, steam_id64: str, url: str) -> None:
        try:
            response = requests.get(url, timeout=8.0)
            response.raise_for_status()
            image = QImage()
            if image.loadFromData(response.content):
                self._image_loaded.emit(steam_id64, image)
            else:
                self._pending.discard(steam_id64)
                self._on_log("WARN", f"Не удалось декодировать аватарку для {steam_id64}")
        except requests.RequestException as exc:
            self._pending.discard(steam_id64)
            self._on_log("WARN", f"Ошибка загрузки аватарки {steam_id64}: {exc}")
        except Exception as exc:
            self._pending.discard(steam_id64)
            self._on_log("ERROR", f"Неожиданная ошибка загрузки аватарки {steam_id64}: {exc}")

    def _on_image_loaded(self, steam_id64: str, image: QImage) -> None:
        self._pending.discard(steam_id64)
        scaled = QPixmap.fromImage(image).scaled(
            32,
            32,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        self._cache[steam_id64] = scaled
        self.avatar_ready.emit(steam_id64)

    @staticmethod
    def _make_placeholder(label: str) -> QPixmap:
        pix = QPixmap(32, 32)
        pix.fill(QColor("#252A34"))
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QColor("#8B949E"))
        font = QFont("Segoe UI", 10, QFont.Weight.Bold)
        painter.setFont(font)
        initial = (label.strip()[:1] or "?").upper()
        painter.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, initial)
        painter.end()
        return pix

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)


class ScanCoordinator(QObject):
    """Qt-мост между фоновыми потоками ScanEngine и главным потоком интерфейса."""

    hit_received = Signal(object)
    stats_received = Signal(object)
    log_received = Signal(str, str)
    keys_received = Signal(list)
    running_changed = Signal(bool)
    state_changed = Signal(object)

    def __init__(
        self,
        config_storage: ConfigStorage | None = None,
        cache_repo: InventoryCacheRepository | None = None,
        log_path: str | Path = "logs/scanner.log",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.config_storage = config_storage or ConfigStorage()
        self.config = self.config_storage.load()
        self.account_pool = AccountPool(self.config_storage.data_directory)
        self.steam_processing = SteamProcessing(self.account_pool)
        self.cache_repo = cache_repo or InventoryCacheRepository()
        self.file_logger = ScannerLogger(log_path=log_path)
        self.avatar_loader = AvatarLoader(self, on_log=self.log_event)

        if self.config_storage.last_load_error:
            self.file_logger.log("WARN", self.config_storage.last_load_error)

        self.engine = ScanEngine(
            config=self.config,
            cache_repo=self.cache_repo,
            on_hit=lambda hit: self.hit_received.emit(hit),
            on_stats=lambda stats: self.stats_received.emit(stats),
            on_log=self.log_event,
            on_keys=lambda snapshots: self.keys_received.emit(snapshots),
            on_state_changed=self.running_changed.emit,
            on_transition=self.state_changed.emit,
        )

    def log_event(self, level: str, message: str) -> None:
        self.file_logger.log(level, message)
        self.log_received.emit(level, message)

    def log_exception(self, context: str, exc: BaseException | None = None) -> None:
        self.file_logger.log_exception(context, exc)
        msg = f"{context}: {exc}" if exc is not None else context
        self.log_received.emit("ERROR", msg)

    @property
    def is_running(self) -> bool:
        return self.engine.is_running

    def start(self) -> None:
        self.config_storage.save(self.config)
        self.engine.start(self.config)

    def stop(self) -> None:
        self.engine.stop(timeout=0)

    def save_config(self, config: AppConfig) -> None:
        self.config = config
        self.config_storage.save(config)
        self.engine.sync_config_when_stopped(config)

    def update_threshold(self, min_value_usd: float) -> None:
        self.config.min_value_usd = float(min_value_usd)
        self.config_storage.save(self.config)
        self.engine.update_runtime_options(min_value_usd=min_value_usd)

    def update_only_ranked(self, only_ranked: bool) -> None:
        self.config.only_ranked = bool(only_ranked)
        self.config_storage.save(self.config)
        self.engine.update_runtime_options(only_ranked=only_ranked)

    def update_require_open_opponent(self, require_open: bool) -> None:
        self.config.require_open_opponent = bool(require_open)
        self.config_storage.save(self.config)
        self.engine.update_runtime_options(require_open_opponent=require_open)

    def update_strategy(self, strategy: OpponentStrategyType) -> None:
        self.config.opponent_strategy = strategy
        self.config_storage.save(self.config)
        self.engine.update_runtime_options(strategy=strategy)

    def current_stats(self) -> ScannerStats:
        return self.engine.get_stats()

    def shutdown(self) -> None:
        self.engine.close()
        self.steam_processing.shutdown()
        self.account_pool.close()
        self.avatar_loader.shutdown()
        self.cache_repo.close()
        self.file_logger.close()
