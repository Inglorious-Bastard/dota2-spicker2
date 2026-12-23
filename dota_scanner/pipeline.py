from __future__ import annotations

import logging
import threading
import traceback
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from enum import Enum

from dota_scanner.clients import LolzClient, SteamDotaClient
from dota_scanner.exceptions import LolzAuthError, SteamApiError
from dota_scanner.models import AppConfig, KeySlotSnapshot, OpponentStrategyType, ScannerStats
from dota_scanner.pool import LolzKeyPool
from dota_scanner.scan_run import HitCallback, KeysCallback, LogCallback, ScanRun, StatsCallback
from dota_scanner.storage import InventoryCacheRepository


class ScanState(Enum):
    IDLE = "Остановлен"
    STARTING = "Запуск"
    RUNNING = "Сканирует"
    STOPPING = "Остановка"
    ERROR = "Ошибка"
    CLOSED = "Закрыт"

    @property
    def active(self) -> bool:
        return self in (ScanState.STARTING, ScanState.RUNNING, ScanState.STOPPING)


class ScanEngine:
    """Управляет запусками и ресурсами, общими для всех запусков."""

    def __init__(
        self,
        config: AppConfig,
        cache_repo: InventoryCacheRepository,
        *,
        steam_client: SteamDotaClient | None = None,
        lolz_client_factory: Callable[[], LolzClient] | None = None,
        on_hit: HitCallback | None = None,
        on_stats: StatsCallback | None = None,
        on_log: LogCallback | None = None,
        on_keys: KeysCallback | None = None,
        on_state_changed: Callable[[bool], None] | None = None,
        on_transition: Callable[[ScanState], None] | None = None,
        max_task_retries: int = 4,
    ) -> None:
        self._lock = threading.RLock()
        self._config = deepcopy(config)
        self._cache_repo = cache_repo
        self._steam_client = steam_client or SteamDotaClient(config.steam_api_key)
        self._owns_steam_client = steam_client is None
        self._lolz_client_factory = lolz_client_factory

        self._on_hit = on_hit or (lambda _hit: None)
        self._on_stats = on_stats or (lambda _stats: None)
        self._on_log = on_log or (lambda _lvl, _msg: None)
        self._on_keys = on_keys or (lambda _keys: None)
        self._on_state_changed = on_state_changed or (lambda _running: None)
        self._max_task_retries = max(0, int(max_task_retries))

        self._key_pool = LolzKeyPool(
            tokens=config.lolz_tokens,
            cooldown_seconds=config.lolz_cooldown_seconds,
            max_concurrent_per_key=config.lolz_workers_per_key,
        )

        self._on_transition = on_transition or (lambda _state: None)
        self._state = ScanState.IDLE
        self._closing = False
        self._notifying = False
        self._run: ScanRun | None = None
        self._poller_thread: threading.Thread | None = None
        self._workers: list[threading.Thread] = []
        self._last_stats = ScannerStats()

    @property
    def state(self) -> ScanState:
        with self._lock:
            return self._state

    @property
    def is_running(self) -> bool:
        return self.state.active

    def _transition(self, state: ScanState) -> None:
        previous = self._state
        if previous == state:
            return
        self._state = state
        # Обработчик может синхронно запросить остановку из STARTING.
        notifying = self._notifying
        self._notifying = True
        try:
            self._on_transition(state)
            if previous.active != state.active:
                self._on_state_changed(state.active)
        except Exception:
            logging.exception("Ошибка обработчика состояния сканера")
        finally:
            self._notifying = notifying

    def update_runtime_options(
        self,
        *,
        min_value_usd: float | None = None,
        only_ranked: bool | None = None,
        require_open_opponent: bool | None = None,
        dota_only_inventory: bool | None = None,
        strategy: OpponentStrategyType | None = None,
    ) -> None:
        with self._lock:
            config = replace(self._config)
            if min_value_usd is not None:
                config.min_value_usd = float(min_value_usd)
            if only_ranked is not None:
                config.only_ranked = bool(only_ranked)
            if require_open_opponent is not None:
                config.require_open_opponent = bool(require_open_opponent)
            if dota_only_inventory is not None:
                config.dota_only_inventory = bool(dota_only_inventory)
            if strategy is not None:
                config.opponent_strategy = strategy
            self._config = config
            if self._run is not None:
                self._run.update_config(config)

    def get_stats(self) -> ScannerStats:
        with self._lock:
            if self._run is not None:
                return self._run.get_stats()
            return replace(
                self._last_stats,
                active_keys=self._key_pool.active_count,
                total_keys=self._key_pool.total_count,
            )

    def get_key_snapshots(self) -> list[KeySlotSnapshot]:
        return self._key_pool.get_snapshots()

    def sync_config_when_stopped(self, config: AppConfig) -> None:
        with self._lock:
            if self._closing:
                return
            self._config = deepcopy(config)
            self._update_client_settings()
            if self._run is not None:
                self._run.update_config(self._config)
                return
            self._key_pool.update_tokens(self._config.lolz_tokens)
            self._on_stats(self.get_stats())
            self._on_keys(self.get_key_snapshots())

    def _update_client_settings(self) -> None:
        self._steam_client.api_key = self._config.steam_api_key.strip()
        self._key_pool.update_settings(
            cooldown_seconds=self._config.lolz_cooldown_seconds,
            max_concurrent_per_key=self._config.lolz_workers_per_key,
        )

    def start(self, config: AppConfig | None = None) -> None:
        with self._lock:
            if self._closing:
                raise RuntimeError("Сканер закрыт")
            if self._state.active:
                return
            if config is not None:
                self._config = deepcopy(config)
            if not self._config.steam_api_key.strip():
                raise SteamApiError("Укажите STEAM_API_KEY в настройках перед запуском")
            if not any(token.strip() for token in self._config.lolz_tokens):
                raise LolzAuthError("Добавьте хотя бы один токен Lolz API перед запуском")

            self._update_client_settings()
            self._key_pool.update_tokens(self._config.lolz_tokens)
            run = ScanRun(
                config=self._config,
                cache_repo=self._cache_repo,
                key_pool=self._key_pool,
                steam_client=self._steam_client,
                lolz_client_factory=self._lolz_client_factory,
                on_hit=self._on_hit,
                on_stats=self._on_stats,
                on_log=self._on_log,
                on_keys=self._on_keys,
                max_task_retries=self._max_task_retries,
            )
            workers_per_key = max(1, int(self._config.lolz_workers_per_key))
            worker_count = self._key_pool.active_count * workers_per_key
            thread = threading.Thread(
                target=self._supervise,
                args=(run, worker_count),
                name="SteamMatchPoller",
                daemon=True,
            )
            self._run = run
            self._poller_thread = thread
            try:
                thread.start()
            except Exception:
                self._run = None
                self._poller_thread = None
                self._transition(ScanState.ERROR)
                raise
            self._transition(ScanState.STARTING)

    @staticmethod
    def _worker(run: ScanRun, worker_id: int) -> None:
        try:
            run.run_worker(worker_id)
        except Exception:
            run.fail(f"Сбой воркера #{worker_id}: {traceback.format_exc()}")

    def _supervise(self, run: ScanRun, worker_count: int) -> None:
        try:
            # start() публикует STARTING под той же блокировкой.
            with self._lock:
                if run.cancelled:
                    return
            seq = run.initial_sequence()
            for worker_id in range(1, worker_count + 1):
                with self._lock:
                    if run.cancelled:
                        return
                    worker = threading.Thread(
                        target=self._worker,
                        args=(run, worker_id),
                        name=f"LolzCheckWorker-{worker_id}",
                        daemon=True,
                    )
                    worker.start()
                    self._workers.append(worker)
            with self._lock:
                if run.cancelled:
                    return
                self._transition(ScanState.RUNNING)
            self._on_log("INFO", f"Сканер запущен, воркеров: {worker_count}")
            run.poll(seq)
        except SteamApiError as exc:
            if not run.cancelled:
                run.fail(f"Не удалось получить стартовый sequence: {exc}")
        except Exception:
            if not run.cancelled:
                run.fail(f"Сбой сканера: {traceback.format_exc()}")
        finally:
            run.cancel()
            for worker in self._workers:
                worker.join()
            try:
                run.finish()
                self._on_log("INFO", "Сканер остановлен")
            except Exception:
                logging.exception("Ошибка уведомления об остановке сканера")
            with self._lock:
                self._last_stats = run.get_stats()
                self._workers.clear()
                self._run = None
                self._poller_thread = None
                if self._closing:
                    self._close_resources()
                else:
                    self._transition(ScanState.ERROR if run.failed else ScanState.IDLE)

    def stop(self, timeout: float | None = 5.0) -> None:
        """Запросить остановку. При таймауте запуск остаётся в STOPPING до завершения."""
        with self._lock:
            thread = self._poller_thread
            if thread is None or self._run is None:
                return
            self._run.cancel()
            self._transition(ScanState.STOPPING)
            current = threading.current_thread()
            if self._notifying or current is thread or current in self._workers:
                return
        thread.join(timeout=timeout)

    def _close_resources(self) -> None:
        self._key_pool.close()
        if self._owns_steam_client:
            self._steam_client.close()
        self._transition(ScanState.CLOSED)

    def close(self) -> None:
        with self._lock:
            if self._state == ScanState.CLOSED:
                return
            self._closing = True
            if self._run is None:
                self._close_resources()
                return
        self.stop(timeout=None)
