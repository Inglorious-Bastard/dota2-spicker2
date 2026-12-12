from __future__ import annotations

import queue
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass

from dota_scanner.clients import LolzClient, SteamDotaClient, create_lolz_session
from dota_scanner.constants import DEFAULT_MATCH_BATCH, DEFAULT_POLL_DELAY_SEC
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
    MatchPlayer,
    OpponentStrategyType,
    ScannerStats,
    SteamProfileSummary,
)
from dota_scanner.pool import LolzKeyPool
from dota_scanner.storage import InventoryCacheRepository
from dota_scanner.strategies import BaseOpponentSelector, OpponentSelectorFactory

HitCallback = Callable[[MatchHit], None]
StatsCallback = Callable[[ScannerStats], None]
LogCallback = Callable[[str, str], None]
KeysCallback = Callable[[list[KeySlotSnapshot]], None]
StateCallback = Callable[[bool], None]


@dataclass(frozen=True)
class PlayerTask:
    match: MatchInfo
    player: MatchPlayer
    retry_count: int = 0


class HitEvaluationService:
    """Проверяет порог N, подбирает соперника по стратегии и подтягивает профиль Steam."""

    def __init__(
        self,
        steam_client: SteamDotaClient,
        selector: BaseOpponentSelector,
        log_fn: LogCallback | None = None,
    ) -> None:
        self._steam_client = steam_client
        self._selector_lock = threading.Lock()
        self._selector = selector
        self._profile_lock = threading.Lock()
        self._profile_cache: dict[str, SteamProfileSummary] = {}
        self._log = log_fn or (lambda _lvl, _msg: None)

    def set_selector(self, selector: BaseOpponentSelector) -> None:
        with self._selector_lock:
            self._selector = selector

    def _get_selector(self) -> BaseOpponentSelector:
        with self._selector_lock:
            return self._selector

    def cache_profiles(self, summaries: dict[str, SteamProfileSummary]) -> None:
        if not summaries:
            return
        with self._profile_lock:
            self._profile_cache.update(summaries)

    def get_cached_profile(self, steam_id64: str) -> SteamProfileSummary | None:
        with self._profile_lock:
            return self._profile_cache.get(steam_id64)

    def _fetch_profile(
        self,
        steam_id64: str,
        stop_event: threading.Event | None = None,
    ) -> SteamProfileSummary | None:
        cached = self.get_cached_profile(steam_id64)
        if cached is not None:
            return cached

        try:
            summaries = self._steam_client.get_player_summaries(
                [steam_id64],
                stop_event=stop_event,
            )
            profile = summaries.get(steam_id64)
            if profile is not None:
                self.cache_profiles({steam_id64: profile})
            return profile
        except SteamApiError as exc:
            self._log("WARN", f"Не удалось получить профиль соперника {steam_id64}: {exc}")
            return None
        except Exception as exc:
            tb = traceback.format_exc().rstrip()
            self._log(
                "ERROR",
                f"Неожиданная ошибка при загрузке профиля {steam_id64}: {exc}\n{tb}",
            )
            return None

    def evaluate(
        self,
        task: PlayerTask,
        valuation: InventoryValuation,
        min_value_usd: float,
        require_open_opponent: bool,
        stop_event: threading.Event | None = None,
    ) -> MatchHit | None:
        if valuation.is_private or valuation.total_value_usd < min_value_usd:
            return None

        selector = self._get_selector()
        opponent = selector.select(task.match, task.player)
        if require_open_opponent and opponent is None:
            return None

        opponent_profile: SteamProfileSummary | None = None
        if opponent is not None and opponent.steam_id64:
            opponent_profile = self._fetch_profile(
                opponent.steam_id64,
                stop_event=stop_event,
            )

        return MatchHit(
            match=task.match,
            target_player=task.player,
            valuation=valuation,
            opponent=opponent,
            opponent_profile=opponent_profile,
            found_at=time.time(),
        )


class ScanEngine:
    """Многопоточный движок: SteamMatchPoller + очередь задач + пул LolzCheckWorker."""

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
        on_state_changed: StateCallback | None = None,
        max_task_retries: int = 4,
    ) -> None:
        self._config_lock = threading.Lock()
        self._config = config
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
        self._evaluator = HitEvaluationService(
            steam_client=self._steam_client,
            selector=OpponentSelectorFactory.create(config.opponent_strategy),
            log_fn=self._on_log,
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
        self._no_keys_lock = threading.Lock()
        self._no_keys_notified = False
        self._poller_thread: threading.Thread | None = None
        self._worker_threads: list[threading.Thread] = []
        self._is_running = False

    @property
    def is_running(self) -> bool:
        return self._is_running

    def update_runtime_options(
        self,
        *,
        min_value_usd: float | None = None,
        only_ranked: bool | None = None,
        require_open_opponent: bool | None = None,
        dota_only_inventory: bool | None = None,
        strategy: OpponentStrategyType | None = None,
    ) -> None:
        with self._config_lock:
            if min_value_usd is not None:
                self._config.min_value_usd = float(min_value_usd)
            if only_ranked is not None:
                self._config.only_ranked = bool(only_ranked)
            if require_open_opponent is not None:
                self._config.require_open_opponent = bool(require_open_opponent)
            if dota_only_inventory is not None:
                self._config.dota_only_inventory = bool(dota_only_inventory)
            if strategy is not None:
                self._config.opponent_strategy = strategy
                self._evaluator.set_selector(OpponentSelectorFactory.create(strategy))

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

    def get_key_snapshots(self) -> list[KeySlotSnapshot]:
        return self._key_pool.get_snapshots()

    def _emit_stats(self) -> None:
        self._on_stats(self.get_stats())
        self._on_keys(self._key_pool.get_snapshots())

    def sync_config_when_stopped(self, config: AppConfig) -> None:
        with self._config_lock:
            self._config = config
        self._steam_client.api_key = config.steam_api_key.strip()
        self._evaluator.set_selector(
            OpponentSelectorFactory.create(config.opponent_strategy)
        )
        self._key_pool.update_settings(
            cooldown_seconds=config.lolz_cooldown_seconds,
            max_concurrent_per_key=config.lolz_workers_per_key,
        )
        if not self._is_running:
            self._key_pool.update_tokens(config.lolz_tokens)
            self._emit_stats()

    def start(self, config: AppConfig | None = None) -> None:
        if self._is_running:
            return

        if config is not None:
            with self._config_lock:
                self._config = config
            self._steam_client.api_key = config.steam_api_key.strip()
            self._key_pool.update_tokens(config.lolz_tokens)
            self._evaluator.set_selector(
                OpponentSelectorFactory.create(config.opponent_strategy)
            )

        with self._config_lock:
            active_cfg = self._config

        self._key_pool.update_settings(
            cooldown_seconds=active_cfg.lolz_cooldown_seconds,
            max_concurrent_per_key=active_cfg.lolz_workers_per_key,
        )

        if not active_cfg.steam_api_key.strip():
            raise SteamApiError("Укажите STEAM_API_KEY в настройках перед запуском")
        if self._key_pool.active_count == 0:
            raise LolzAuthError("Добавьте хотя бы один токен Lolz API перед запуском")

        self._stop_event.clear()
        with self._no_keys_lock:
            self._no_keys_notified = False
        self._is_running = True

        self._poller_thread = threading.Thread(
            target=self._run_poller,
            name="SteamMatchPoller",
            daemon=True,
        )
        self._poller_thread.start()

        active_keys = max(1, self._key_pool.active_count)
        workers_per_key = max(1, int(active_cfg.lolz_workers_per_key))
        worker_count = active_keys * workers_per_key
        self._worker_threads = []
        for idx in range(worker_count):
            worker = threading.Thread(
                target=self._run_worker,
                args=(idx + 1,),
                name=f"LolzCheckWorker-{idx + 1}",
                daemon=True,
            )
            worker.start()
            self._worker_threads.append(worker)

        self._on_log(
            "INFO",
            f"Сканер запущен: ключей Lolz = {active_keys}, воркеров = {worker_count} "
            f"(по {workers_per_key}/ключ, интервал {active_cfg.lolz_cooldown_seconds:.1f}с), "
            f"порог = ${active_cfg.min_value_usd:.2f}",
        )
        self._on_state_changed(True)
        self._emit_stats()

    def stop(self, timeout: float = 5.0) -> None:
        if not self._is_running:
            return

        self._stop_event.set()
        self._key_pool.wake_all()

        current = threading.current_thread()
        if self._poller_thread is not None and self._poller_thread is not current:
            self._poller_thread.join(timeout=timeout)
            self._poller_thread = None

        for worker in self._worker_threads:
            if worker is not current:
                worker.join(timeout=timeout)
        self._worker_threads.clear()

        self._is_running = False
        self._on_log("INFO", "Сканер остановлен")
        self._on_state_changed(False)
        self._emit_stats()

    def close(self) -> None:
        self.stop()
        self._key_pool.close()
        if self._owns_steam_client:
            self._steam_client.close()

    def _log_valuation_result(
        self,
        *,
        source: str,
        steam_id64: str,
        match_id: int,
        valuation: InventoryValuation,
        min_value_usd: float,
        hit: MatchHit | None,
        extra: str = "",
    ) -> None:
        meta = f"матч {match_id}" + (f", {extra}" if extra else "")
        if valuation.is_private:
            self._on_log(
                "INFO",
                f"[{source}] {steam_id64} ({meta}): приватный профиль/инвентарь (пропуск)",
            )
            return

        if hit is not None:
            opp_desc = (
                f"соперник: {hit.opponent.steam_id64}"
                if hit.opponent and hit.opponent.steam_id64
                else "без открытого соперника"
            )
            self._on_log(
                "INFO",
                f"[{source}] {steam_id64} ({meta}): "
                f"${valuation.total_value_usd:.2f} >= ${min_value_usd:.2f} -> НАЙДЕН ({opp_desc})",
            )
        elif valuation.total_value_usd >= min_value_usd:
            self._on_log(
                "INFO",
                f"[{source}] {steam_id64} ({meta}): "
                f"${valuation.total_value_usd:.2f} >= ${min_value_usd:.2f} -> пропуск (нет открытого соперника)",
            )
        else:
            self._on_log(
                "INFO",
                f"[{source}] {steam_id64} ({meta}): "
                f"${valuation.total_value_usd:.2f} < ${min_value_usd:.2f} (ниже порога)",
            )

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
            min_value_usd = self._config.min_value_usd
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

            cached = self._cache_repo.get_valid(steam_id64, ttl_seconds=cache_ttl)
            if cached is not None:
                with self._stats_lock:
                    self._cache_hits += 1
                    self._checked_total += 1
                hit = self._evaluator.evaluate(
                    PlayerTask(match=match, player=player),
                    cached,
                    min_value_usd=min_value_usd,
                    require_open_opponent=require_open_opponent,
                    stop_event=self._stop_event,
                )
                self._log_valuation_result(
                    source="КЭШ",
                    steam_id64=steam_id64,
                    match_id=match.match_id,
                    valuation=cached,
                    min_value_usd=min_value_usd,
                    hit=hit,
                )
                if hit is not None:
                    with self._stats_lock:
                        self._hits_found += 1
                    self._on_hit(hit)
                continue

            # Если профиль Steam приватный (communityvisibilitystate != 3),
            # не тратим 3-секундный слот Lolz — сразу кэшируем как закрытый.
            profile = profiles.get(steam_id64)
            if profile is not None and profile.community_visibility != 3:
                self._cache_repo.upsert(
                    InventoryValuation(
                        steam_id64=steam_id64,
                        total_value_usd=0.0,
                        currency="usd",
                        is_private=True,
                        checked_at=time.time(),
                        from_cache=False,
                    )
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
                    self._task_queue.put(
                        PlayerTask(match=match, player=player),
                        timeout=0.3,
                    )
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

    def _run_poller(self) -> None:
        try:
            seq = self._steam_client.get_tip_sequence(stop_event=self._stop_event)
            with self._stats_lock:
                self._current_seq = seq
            self._on_log("INFO", f"Старт мониторинга матчей с sequence {seq}")
            self._emit_stats()
        except SteamApiError as exc:
            with self._stats_lock:
                self._errors_count += 1
            self._on_log("ERROR", f"Не удалось получить стартовый sequence: {exc}")
            self._emit_stats()
            return
        except Exception as exc:
            with self._stats_lock:
                self._errors_count += 1
            tb = traceback.format_exc().rstrip()
            self._on_log(
                "ERROR",
                f"Критическая ошибка старта поллера Steam: {exc}\n{tb}",
            )
            self._emit_stats()
            return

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

    def _handle_no_active_keys(self, worker_id: int) -> None:
        should_notify = False
        with self._no_keys_lock:
            if not self._no_keys_notified and not self._stop_event.is_set():
                self._no_keys_notified = True
                should_notify = True

        if should_notify:
            self._stop_event.set()
            self._key_pool.wake_all()
            self._is_running = False
            self._on_log(
                "ERROR",
                f"Воркер #{worker_id}: не осталось активных ключей Lolz API — сканер остановлен",
            )
            self._on_state_changed(False)
            self._emit_stats()

    def _requeue_task(self, task: PlayerTask) -> bool:
        if self._stop_event.is_set():
            return False
        next_task = PlayerTask(
            match=task.match,
            player=task.player,
            retry_count=task.retry_count + 1,
        )
        try:
            self._task_queue.put_nowait(next_task)
            return True
        except queue.Full:
            return False

    def _run_worker(self, worker_id: int) -> None:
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
            min_value_usd = self._config.min_value_usd
            require_open_opponent = self._config.require_open_opponent
            app_id = self._config.app_id if self._config.dota_only_inventory else None
            cache_ttl = self._config.cache_ttl_seconds

        # Повторная проверка кэша: другой поток мог успеть проверить этого же игрока
        cached = self._cache_repo.get_valid(steam_id64, ttl_seconds=cache_ttl)
        if cached is not None:
            with self._stats_lock:
                self._cache_hits += 1
                self._checked_total += 1
            hit = self._evaluator.evaluate(
                task,
                cached,
                min_value_usd=min_value_usd,
                require_open_opponent=require_open_opponent,
                stop_event=self._stop_event,
            )
            self._log_valuation_result(
                source="КЭШ",
                steam_id64=steam_id64,
                match_id=task.match.match_id,
                valuation=cached,
                min_value_usd=min_value_usd,
                hit=hit,
                extra=f"воркер #{worker_id}",
            )
            if hit is not None:
                with self._stats_lock:
                    self._hits_found += 1
                self._on_hit(hit)
            return False

        if self._stop_event.is_set():
            return False

        slot = self._key_pool.acquire_slot(stop_event=self._stop_event)
        if slot is None:
            if not self._stop_event.is_set():
                self._handle_no_active_keys(worker_id)
            return False

        client = self._create_lolz_client(worker_session or slot.session, slot.token)
        self._on_log(
            "INFO",
            f"[LOLZ ->] Воркер #{worker_id} | ключ {slot.masked_token} | "
            f"чек {steam_id64} (матч {task.match.match_id}, попытка {task.retry_count + 1}/{self._max_task_retries + 1})",
        )
        started_at = time.monotonic()
        try:
            valuation = client.get_steam_value(
                steam_id=steam_id64,
                currency="usd",
                app_id=app_id,
                token_override=slot.token,
            )
            elapsed = time.monotonic() - started_at
            self._key_pool.release_slot(slot)
            self._cache_repo.upsert(valuation)
            with self._stats_lock:
                self._checked_total += 1

            hit = self._evaluator.evaluate(
                task,
                valuation,
                min_value_usd=min_value_usd,
                require_open_opponent=require_open_opponent,
                stop_event=self._stop_event,
            )
            self._log_valuation_result(
                source="LOLZ OK",
                steam_id64=steam_id64,
                match_id=task.match.match_id,
                valuation=valuation,
                min_value_usd=min_value_usd,
                hit=hit,
                extra=f"воркер #{worker_id}, ключ {slot.masked_token}, {elapsed:.2f}с",
            )
            if hit is not None:
                with self._stats_lock:
                    self._hits_found += 1
                self._on_hit(hit)
            return False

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
            self._cache_repo.upsert(private_val)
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
