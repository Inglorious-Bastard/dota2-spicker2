from __future__ import annotations

import queue
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import replace

from dota_scanner.clients import LolzClient, SteamDotaClient, create_lolz_session
from dota_scanner.constants import DEFAULT_MATCH_BATCH, DEFAULT_POLL_DELAY_SEC
from dota_scanner.evaluation import HitEvaluationService, PlayerTask
from dota_scanner.exceptions import (
    LolzAuthError,
    LolzNetworkError,
    LolzPrivateInventoryError,
    LolzRateLimitError,
    SteamApiError,
)
from dota_scanner.models import (
    AppConfig,
    InventoryValuation,
    KeySlotSnapshot,
    MatchHit,
    MatchInfo,
    ScannerStats,
    SteamProfileSummary,
)
from dota_scanner.pool import LolzKeyPool
from dota_scanner.storage import InventoryCacheRepository
from dota_scanner.strategies import OpponentSelectorFactory

HitCallback = Callable[[MatchHit], None]
StatsCallback = Callable[[ScannerStats], None]
LogCallback = Callable[[str, str], None]
KeysCallback = Callable[[list[KeySlotSnapshot]], None]


class ScanRun:
    """Очередь, статистика и обработчики одного запуска сканера."""

    def __init__(
        self,
        config: AppConfig,
        cache_repo: InventoryCacheRepository,
        key_pool: LolzKeyPool,
        steam_client: SteamDotaClient,
        lolz_client_factory: Callable[[], LolzClient] | None,
        on_hit: HitCallback,
        on_stats: StatsCallback,
        on_log: LogCallback,
        on_keys: KeysCallback,
        max_task_retries: int,
    ) -> None:
        self._config_lock = threading.Lock()
        self._config = config
        self._cache_repo = cache_repo
        self._steam_client = steam_client
        self._lolz_client_factory = lolz_client_factory
        self._on_hit = on_hit
        self._on_stats = on_stats
        self._on_log = on_log
        self._on_keys = on_keys
        self._max_task_retries = max_task_retries
        self._key_pool = key_pool
        self._evaluator = HitEvaluationService(
            steam_client=self._steam_client,
            selector=OpponentSelectorFactory.create(config.opponent_strategy),
            log_fn=self._on_log,
            profile_ttl=config.cache_ttl_seconds,
        )

        self._task_queue: queue.Queue[PlayerTask] = queue.Queue(maxsize=5000)
        self._in_flight_lock = threading.Lock()
        self._in_flight_ids: set[str] = set()

        self._stats_lock = threading.Lock()
        self._current_seq = 0
        self._matches_processed = 0
        self._checked_total = 0
        self._cache_hits = 0
        self._hits_found = 0
        self._errors_count = 0

        self._stop_event = threading.Event()
        self.failed = False

    def cancel(self) -> None:
        self._stop_event.set()
        self._key_pool.wake_all()

    @property
    def cancelled(self) -> bool:
        return self._stop_event.is_set()

    def finish(self) -> None:
        # Все потоки завершены. Не удерживаем объекты матчей из очереди.
        self._task_queue = queue.Queue()
        self._in_flight_ids.clear()
        self._emit_stats()

    def update_config(self, config: AppConfig) -> None:
        with self._config_lock:
            self._config = config
            self._evaluator.set_profile_ttl(config.cache_ttl_seconds)
            self._evaluator.set_selector(
                OpponentSelectorFactory.create(config.opponent_strategy)
            )

    def get_stats(self) -> ScannerStats:
        with self._stats_lock:
            return ScannerStats(
                current_seq=self._current_seq,
                matches_processed=self._matches_processed,
                queue_size=self._task_queue.qsize(),
                checked_total=self._checked_total,
                cache_hits=self._cache_hits,
                hits_found=self._hits_found,
                errors_count=self._errors_count,
                active_keys=self._key_pool.active_count,
                total_keys=self._key_pool.total_count,
            )

    def _emit_stats(self) -> None:
        self._on_stats(self.get_stats())
        self._on_keys(self._key_pool.get_snapshots())

    def _record_valuation(
        self,
        task: PlayerTask,
        valuation: InventoryValuation,
        app_id: int | None,
        extra: str = "",
    ) -> None:
        with self._config_lock:
            config = self._config
        if self.cancelled or config.inventory_app_id != app_id:
            return

        with self._stats_lock:
            self._checked_total += 1
            if valuation.from_cache:
                self._cache_hits += 1
        hit = self._evaluator.evaluate(
            task,
            valuation,
            min_value_usd=config.min_value_usd,
            require_open_opponent=config.require_open_opponent,
            app_id=app_id,
            stop_event=self._stop_event,
        )
        self._evaluator.log_result(
            source="КЭШ" if valuation.from_cache else "LOLZ OK",
            steam_id64=valuation.steam_id64,
            match_id=task.match.match_id,
            valuation=valuation,
            min_value_usd=config.min_value_usd,
            hit=hit,
            extra=extra,
        )
        with self._config_lock:
            current_app_id = self._config.inventory_app_id
        if hit is not None and not self.cancelled and current_app_id == app_id:
            with self._stats_lock:
                self._hits_found += 1
            self._on_hit(hit)

    def _prefetch_profiles(
        self,
        matches: list[MatchInfo],
    ) -> dict[str, SteamProfileSummary]:
        if not matches:
            return {}

        missing_ids: list[str] = []
        result: dict[str, SteamProfileSummary] = {}
        seen: set[str] = set()

        for match in matches:
            for player in match.open_players():
                sid = player.steam_id64
                if not sid or sid in seen:
                    continue
                seen.add(sid)
                cached_profile = self._evaluator.get_cached_profile(sid)
                if cached_profile is not None:
                    result[sid] = cached_profile
                else:
                    missing_ids.append(sid)

        if missing_ids and not self._stop_event.is_set():
            try:
                fetched = self._steam_client.get_player_summaries(
                    missing_ids,
                    stop_event=self._stop_event,
                )
                if fetched:
                    self._evaluator.cache_profiles(fetched)
                    result.update(fetched)
            except SteamApiError as exc:
                self._on_log(
                    "WARN",
                    f"[STEAM] Ошибка предзагрузки профилей ({len(missing_ids)} шт.): {exc}",
                )
            except Exception as exc:
                with self._stats_lock:
                    self._errors_count += 1
                tb = traceback.format_exc().rstrip()
                self._on_log(
                    "ERROR",
                    f"[STEAM] Неожиданная ошибка предзагрузки профилей: {exc}\n{tb}",
                )

        return result

    def _enqueue_or_use_cache(
        self,
        match: MatchInfo,
        profiles_map: dict[str, SteamProfileSummary] | None = None,
    ) -> None:
        with self._config_lock:
            app_id = self._config.inventory_app_id
            require_open_opponent = self._config.require_open_opponent
            cache_ttl = self._config.cache_ttl_seconds

        profiles = profiles_map or {}

        for player in match.open_players():
            if self._stop_event.is_set():
                return

            steam_id64 = player.steam_id64
            if not steam_id64:
                continue

            if require_open_opponent and not match.open_opponents_for(player):
                self._on_log(
                    "INFO",
                    f"[ПРОПУСК] {steam_id64} (матч {match.match_id}): нет открытых соперников в противоположной команде",
                )
                continue

            task = PlayerTask(match=match, player=player)
            profile = profiles.get(steam_id64)
            private_profile = profile is not None and profile.community_visibility != 3
            cached = self._cache_repo.get_valid(steam_id64, cache_ttl, app_id=app_id)
            if cached is not None and (cached.is_private or not private_profile):
                self._record_valuation(task, cached, app_id)
                continue

            # Если профиль Steam приватный (communityvisibilitystate != 3),
            # не тратим 3-секундный слот Lolz — сразу кэшируем как закрытый.
            if private_profile:
                self._cache_repo.upsert(
                    InventoryValuation(
                        steam_id64=steam_id64,
                        total_value_usd=0.0,
                        currency="usd",
                        is_private=True,
                        checked_at=time.time(),
                        from_cache=False,
                    ),
                    app_id=app_id,
                )
                with self._stats_lock:
                    self._checked_total += 1
                self._on_log(
                    "INFO",
                    f"[ПРОПУСК] {steam_id64} (матч {match.match_id}): "
                    f"закрытый профиль Steam (visibility={profile.community_visibility}), записан в кэш",
                )
                continue

            with self._in_flight_lock:
                if steam_id64 in self._in_flight_ids:
                    self._on_log(
                        "INFO",
                        f"[ОЧЕРЕДЬ] {steam_id64} (матч {match.match_id}): уже в очереди проверки",
                    )
                    continue
                self._in_flight_ids.add(steam_id64)

            while not self._stop_event.is_set():
                try:
                    self._task_queue.put(task, timeout=0.3)
                    break
                except queue.Full:
                    continue
            else:
                with self._in_flight_lock:
                    self._in_flight_ids.discard(steam_id64)

    def _wait_queue_backpressure(self) -> None:
        max_pending = max(25, self._key_pool.active_count * 25)
        while not self._stop_event.is_set() and self._task_queue.qsize() >= max_pending:
            if self._stop_event.wait(timeout=0.4):
                return

    def initial_sequence(self) -> int:
        return self._steam_client.get_tip_sequence(stop_event=self._stop_event)

    def poll(self, seq: int) -> None:
        with self._stats_lock:
            self._current_seq = seq
        self._on_log("INFO", f"Старт мониторинга матчей с sequence {seq}")
        self._emit_stats()

        while not self._stop_event.is_set():
            try:
                self._wait_queue_backpressure()
                if self._stop_event.is_set():
                    break

                try:
                    matches = self._steam_client.get_matches_by_sequence(
                        start_seq=seq,
                        batch=DEFAULT_MATCH_BATCH,
                        stop_event=self._stop_event,
                    )
                except SteamApiError as exc:
                    if self._stop_event.is_set():
                        break
                    with self._stats_lock:
                        self._errors_count += 1
                    self._on_log("WARN", f"Ошибка Steam API при чтении матчей (SEQ {seq}): {exc}")
                    self._emit_stats()
                    if self._stop_event.wait(timeout=5.0):
                        break
                    continue

                if not matches:
                    if self._stop_event.wait(timeout=DEFAULT_POLL_DELAY_SEC):
                        break
                    continue

                with self._config_lock:
                    only_ranked = self._config.only_ranked

                wanted_matches: list[MatchInfo] = []
                for match in matches:
                    if self._stop_event.is_set():
                        break
                    if self._steam_client.is_wanted_match(match, only_ranked=only_ranked):
                        wanted_matches.append(match)

                profiles_map = self._prefetch_profiles(wanted_matches)

                for match in wanted_matches:
                    if self._stop_event.is_set():
                        break
                    with self._stats_lock:
                        self._matches_processed += 1
                    self._enqueue_or_use_cache(match, profiles_map)

                seq = max(m.match_seq_num for m in matches) + 1
                with self._stats_lock:
                    self._current_seq = seq
                self._on_log(
                    "INFO",
                    f"[STEAM] Батч SEQ -> {seq}: всего матчей={len(matches)}, "
                    f"подходящих={len(wanted_matches)}, очередь={self._task_queue.qsize()}",
                )
                self._emit_stats()

                if len(matches) < DEFAULT_MATCH_BATCH:
                    if self._stop_event.wait(timeout=DEFAULT_POLL_DELAY_SEC):
                        break
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                with self._stats_lock:
                    self._errors_count += 1
                tb = traceback.format_exc().rstrip()
                self._on_log(
                    "ERROR",
                    f"Неожиданная ошибка в потоке поллера Steam: {exc}\n{tb}",
                )
                self._emit_stats()
                if self._stop_event.wait(timeout=5.0):
                    break

    def _create_lolz_client(self, slot_session, token: str) -> LolzClient:
        if self._lolz_client_factory is not None:
            return self._lolz_client_factory()
        return LolzClient(token=token, session=slot_session)

    def fail(self, message: str) -> None:
        with self._stats_lock:
            if self.failed:
                return
            self.failed = True
            self._errors_count += 1
        self.cancel()
        self._on_log("ERROR", message)

    def _requeue_task(self, task: PlayerTask) -> bool:
        if self.cancelled:
            return False
        next_task = replace(task, retry_count=task.retry_count + 1)
        try:
            self._task_queue.put_nowait(next_task)
            return True
        except queue.Full:
            return False

    def run_worker(self, worker_id: int) -> None:
        worker_session = (
            create_lolz_session() if self._lolz_client_factory is None else None
        )
        try:
            while not self._stop_event.is_set():
                try:
                    task = self._task_queue.get(timeout=0.3)
                except queue.Empty:
                    continue

                steam_id64 = task.player.steam_id64
                if not steam_id64:
                    self._task_queue.task_done()
                    continue

                requeued = False
                try:
                    requeued = self._process_task(
                        worker_id,
                        task,
                        steam_id64,
                        worker_session=worker_session,
                    )
                except Exception as exc:
                    with self._stats_lock:
                        self._errors_count += 1
                    tb = traceback.format_exc().rstrip()
                    self._on_log(
                        "ERROR",
                        f"Воркер #{worker_id}: необработанная ошибка для {steam_id64} (матч {task.match.match_id}): {exc}\n{tb}",
                    )
                finally:
                    if not requeued:
                        with self._in_flight_lock:
                            self._in_flight_ids.discard(steam_id64)
                    self._task_queue.task_done()
                    self._emit_stats()
        finally:
            if worker_session is not None:
                try:
                    worker_session.close()
                except Exception:
                    pass

    def _process_task(
        self,
        worker_id: int,
        task: PlayerTask,
        steam_id64: str,
        *,
        worker_session: object | None = None,
    ) -> bool:
        with self._config_lock:
            app_id = self._config.inventory_app_id
            cache_ttl = self._config.cache_ttl_seconds

        cached = self._cache_repo.get_valid(steam_id64, cache_ttl, app_id=app_id)
        if cached is not None:
            self._record_valuation(task, cached, app_id, f"воркер #{worker_id}")
            return False

        if self._stop_event.is_set():
            return False

        slot = self._key_pool.acquire_slot(stop_event=self._stop_event)
        if slot is None:
            if not self._stop_event.is_set():
                self.fail(f"Воркер #{worker_id}: не осталось активных ключей Lolz API")
            return False

        started_at = time.monotonic()
        try:
            client = self._create_lolz_client(worker_session or slot.session, slot.token)
            self._on_log(
                "INFO",
                f"[LOLZ ->] Воркер #{worker_id} | ключ {slot.masked_token} | "
                f"чек {steam_id64} (матч {task.match.match_id}, попытка {task.retry_count + 1}/{self._max_task_retries + 1})",
            )
            valuation = client.get_steam_value(
                steam_id=steam_id64,
                currency="usd",
                app_id=app_id,
                token_override=slot.token,
            )
        except LolzPrivateInventoryError as exc:
            elapsed = time.monotonic() - started_at
            self._key_pool.release_slot(slot)
            private_val = InventoryValuation(
                steam_id64=steam_id64,
                total_value_usd=0.0,
                currency="usd",
                is_private=True,
                checked_at=time.time(),
                from_cache=False,
            )
            self._cache_repo.upsert(private_val, app_id=app_id)
            with self._stats_lock:
                self._checked_total += 1
            self._on_log(
                "INFO",
                f"[LOLZ ПРИВАТ] {steam_id64} (матч {task.match.match_id}, "
                f"воркер #{worker_id}, ключ {slot.masked_token}, {elapsed:.2f}с): {exc}",
            )
            return False

        except LolzRateLimitError as exc:
            elapsed = time.monotonic() - started_at
            self._key_pool.release_slot(slot, rate_limited=True)
            with self._stats_lock:
                self._errors_count += 1
            if task.retry_count < self._max_task_retries and self._requeue_task(task):
                self._on_log(
                    "WARN",
                    f"Воркер #{worker_id} | ключ {slot.masked_token} получил 429 ({elapsed:.2f}с), "
                    f"уходит в паузу. {steam_id64} (матч {task.match.match_id}) возвращён в очередь "
                    f"(повтор {task.retry_count + 1}/{self._max_task_retries}): {exc}",
                )
                return True
            self._on_log(
                "ERROR",
                f"Воркер #{worker_id} | ключ {slot.masked_token} получил 429 ({elapsed:.2f}с), "
                f"превышены повторы для {steam_id64} (матч {task.match.match_id}): {exc}",
            )
            return False

        except LolzAuthError as exc:
            # Ключ никогда не отключается: ставим паузу и повторяем запрос
            elapsed = time.monotonic() - started_at
            retry_delay = max(0.0, self._config.lolz_cooldown_seconds * 2.0)
            self._key_pool.release_slot(
                slot,
                delay_seconds=retry_delay,
                error_message=str(exc),
            )
            with self._stats_lock:
                self._errors_count += 1
            if task.retry_count < self._max_task_retries and self._requeue_task(task):
                self._on_log(
                    "WARN",
                    f"Воркер #{worker_id} | ключ {slot.masked_token}: ошибка авторизации ({exc}, {elapsed:.2f}с). "
                    f"Ключ остаётся активным, {steam_id64} (матч {task.match.match_id}) возвращён в очередь "
                    f"(повтор {task.retry_count + 1}/{self._max_task_retries})",
                )
                return True
            self._on_log(
                "ERROR",
                f"Воркер #{worker_id} | ключ {slot.masked_token}: ошибка авторизации ({exc}, {elapsed:.2f}с) "
                f"для {steam_id64} (матч {task.match.match_id}), исчерпаны повторы",
            )
            return False

        except LolzNetworkError as exc:
            elapsed = time.monotonic() - started_at
            self._key_pool.release_slot(slot)
            with self._stats_lock:
                self._errors_count += 1
            if task.retry_count < self._max_task_retries and self._requeue_task(task):
                self._on_log(
                    "WARN",
                    f"Воркер #{worker_id} | ключ {slot.masked_token}: сетевая ошибка Lolz ({elapsed:.2f}с) "
                    f"для {steam_id64} (матч {task.match.match_id}, повтор {task.retry_count + 1}/{self._max_task_retries}): {exc}",
                )
                return True
            self._on_log(
                "ERROR",
                f"Воркер #{worker_id} | ключ {slot.masked_token}: сетевая ошибка Lolz ({elapsed:.2f}с) "
                f"для {steam_id64} (матч {task.match.match_id}), исчерпаны повторы: {exc}",
            )
            return False

        except Exception as exc:
            elapsed = time.monotonic() - started_at
            self._key_pool.release_slot(slot, error_message=str(exc))
            with self._stats_lock:
                self._errors_count += 1
            tb = traceback.format_exc().rstrip()
            self._on_log(
                "ERROR",
                f"Воркер #{worker_id} | ключ {slot.masked_token}: неожиданная ошибка при проверке "
                f"{steam_id64} (матч {task.match.match_id}, {elapsed:.2f}с): {exc}\n{tb}",
            )
            return False

        self._key_pool.release_slot(slot)
        elapsed = time.monotonic() - started_at
        self._cache_repo.upsert(valuation, app_id=app_id)
        self._record_valuation(
            task, valuation, app_id,
            f"воркер #{worker_id}, ключ {slot.masked_token}, {elapsed:.2f}с",
        )
        return False
