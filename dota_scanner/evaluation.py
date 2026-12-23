from __future__ import annotations

import threading
import time
import traceback
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

from dota_scanner.clients import SteamDotaClient
from dota_scanner.constants import DEFAULT_CACHE_TTL_SEC, DOTA_APP_ID
from dota_scanner.exceptions import SteamApiError
from dota_scanner.models import (
    InventoryValuation,
    MatchHit,
    MatchInfo,
    MatchPlayer,
    SteamProfileSummary,
)
from dota_scanner.strategies import BaseOpponentSelector

LogCallback = Callable[[str, str], None]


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
        profile_ttl: int = DEFAULT_CACHE_TTL_SEC,
    ) -> None:
        self._steam_client = steam_client
        self._selector_lock = threading.Lock()
        self._selector = selector
        self._profile_lock = threading.Lock()
        self._profile_ttl = profile_ttl
        self._profile_cache: OrderedDict[str, tuple[float, SteamProfileSummary]] = OrderedDict()
        self._log = log_fn or (lambda _lvl, _msg: None)

    def set_profile_ttl(self, seconds: int) -> None:
        with self._profile_lock:
            self._profile_ttl = seconds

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
            now = time.monotonic()
            for sid, profile in summaries.items():
                self._profile_cache[sid] = (now, profile)
                self._profile_cache.move_to_end(sid)
            while len(self._profile_cache) > 5000:
                self._profile_cache.popitem(last=False)

    def get_cached_profile(self, steam_id64: str) -> SteamProfileSummary | None:
        with self._profile_lock:
            entry = self._profile_cache.get(steam_id64)
            if entry is None:
                return None
            saved_at, profile = entry
            if self._profile_ttl > 0 and time.monotonic() - saved_at > self._profile_ttl:
                del self._profile_cache[steam_id64]
                return None
            self._profile_cache.move_to_end(steam_id64)
            return profile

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
        *,
        app_id: int | None = DOTA_APP_ID,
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
            app_id=app_id,
        )


    def log_result(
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
            self._log(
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
            self._log(
                "INFO",
                f"[{source}] {steam_id64} ({meta}): "
                f"${valuation.total_value_usd:.2f} >= ${min_value_usd:.2f} -> НАЙДЕН ({opp_desc})",
            )
        elif valuation.total_value_usd >= min_value_usd:
            self._log(
                "INFO",
                f"[{source}] {steam_id64} ({meta}): "
                f"${valuation.total_value_usd:.2f} >= ${min_value_usd:.2f} -> пропуск (нет открытого соперника)",
            )
        else:
            self._log(
                "INFO",
                f"[{source}] {steam_id64} ({meta}): "
                f"${valuation.total_value_usd:.2f} < ${min_value_usd:.2f} (ниже порога)",
            )
