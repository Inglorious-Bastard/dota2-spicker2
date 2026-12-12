from __future__ import annotations

import threading
import time
from typing import Any

import requests

try:
    from curl_cffi import requests as _curl_requests

    _HAS_CURL_CFFI = True
    _NETWORK_EXCEPTIONS: tuple[type[Exception], ...] = (
        requests.RequestException,
        _curl_requests.RequestsError,
    )
except ImportError:
    _curl_requests = None
    _HAS_CURL_CFFI = False
    _NETWORK_EXCEPTIONS = (requests.RequestException,)

from dota_scanner.constants import (
    DEFAULT_MATCH_BATCH,
    DOTA_APP_ID,
    LOLZ_MARKET_BASE_URL,
    RANKED_LOBBY_TYPES,
    STEAM_DOTA_BASE_URL,
    STEAM_USER_BASE_URL,
)
from dota_scanner.exceptions import (
    LolzAuthError,
    LolzNetworkError,
    LolzPrivateInventoryError,
    LolzRateLimitError,
    SteamApiError,
)
from dota_scanner.models import (
    InventoryValuation,
    MatchInfo,
    SteamProfileSummary,
)


def _interruptible_sleep(
    seconds: float,
    stop_event: threading.Event | None = None,
) -> bool:
    """Спит указанное время; возвращает True, если получен сигнал остановки."""
    if seconds <= 0:
        return bool(stop_event and stop_event.is_set())
    if stop_event is not None:
        return stop_event.wait(timeout=seconds)
    time.sleep(seconds)
    return False


def _response_snippet(response: Any, max_len: int = 220) -> str:
    """Возвращает короткую однострочную выдержку тела ответа для диагностики в логах."""
    raw = getattr(response, "text", None)
    if not isinstance(raw, str) or not raw.strip():
        return ""
    cleaned = " ".join(raw.split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


class BaseApiClient:
    """Базовый HTTP-клиент с управлением сессией и контекстным менеджером."""

    def __init__(
        self,
        timeout: float = 20.0,
        session: requests.Session | None = None,
    ) -> None:
        self._owns_session = session is None
        self.session = session or requests.Session()
        self.timeout = timeout

    def close(self) -> None:
        if self._owns_session:
            self.session.close()

    def __enter__(self) -> BaseApiClient:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


class SteamDotaClient(BaseApiClient):
    """Клиент Steam Web API для получения матчей Dota 2 и профилей игроков."""

    def __init__(
        self,
        api_key: str,
        timeout: float = 30.0,
        session: requests.Session | None = None,
        max_retries: int = 5,
    ) -> None:
        super().__init__(timeout=timeout, session=session)
        self.api_key = api_key.strip()
        self.max_retries = max_retries

    def _dota_get(
        self,
        method: str,
        params: dict[str, Any],
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if not self.api_key:
            raise SteamApiError("STEAM_API_KEY не задан")

        url = f"{STEAM_DOTA_BASE_URL}/{method}/v1/"
        query = {"key": self.api_key, **params}
        last_error: Exception | None = None

        for attempt in range(self.max_retries):
            if stop_event and stop_event.is_set():
                raise SteamApiError("Запрос к Steam API прерван остановкой")
            try:
                response = self.session.get(url, params=query, timeout=self.timeout)
                if response.status_code == 429:
                    if _interruptible_sleep(5.0 * (attempt + 1), stop_event):
                        raise SteamApiError("Прервано при ожидании лимита Steam API")
                    continue
                if response.status_code in (401, 403):
                    snippet = _response_snippet(response)
                    detail = f": {snippet}" if snippet else ""
                    raise SteamApiError(
                        f"Некорректный или запрещённый STEAM_API_KEY (HTTP {response.status_code}){detail}"
                    )
                response.raise_for_status()
                payload = response.json()
                result = payload.get("result", {})
                if result.get("status") == 1:
                    return result
                last_error = SteamApiError(
                    f"{method}: неожиданный status={result.get('status')} ({result.get('statusDetail', '')})"
                )
            except requests.RequestException as exc:
                last_error = exc
            except ValueError as exc:
                last_error = exc

            if _interruptible_sleep(2.0 * (attempt + 1), stop_event):
                raise SteamApiError("Прервано при повторной попытке Steam API")

        raise SteamApiError(f"{method}: не удалось получить ответ ({last_error})")

    def get_tip_sequence(
        self,
        stop_event: threading.Event | None = None,
    ) -> int:
        result = self._dota_get(
            "GetMatchHistory",
            {"matches_requested": 25, "min_players": 10},
            stop_event=stop_event,
        )
        seqs = [
            int(match["match_seq_num"])
            for match in result.get("matches", [])
            if match.get("match_seq_num") is not None
        ]
        if not seqs:
            raise SteamApiError("GetMatchHistory не вернул match_seq_num")
        return max(seqs)

    def get_matches_by_sequence(
        self,
        start_seq: int,
        batch: int = DEFAULT_MATCH_BATCH,
        stop_event: threading.Event | None = None,
    ) -> list[MatchInfo]:
        result = self._dota_get(
            "GetMatchHistoryBySequenceNum",
            {"start_at_match_seq_num": start_seq, "matches_requested": batch},
            stop_event=stop_event,
        )
        return [MatchInfo.from_raw(m) for m in result.get("matches", [])]

    @staticmethod
    def is_wanted_match(
        match: MatchInfo,
        only_ranked: bool = True,
        watchlist: set[int] | None = None,
    ) -> bool:
        if match.duration <= 0:
            return False
        if only_ranked and match.lobby_type not in RANKED_LOBBY_TYPES:
            return False
        if watchlist:
            account_ids = {p.account_id for p in match.players}
            if not (account_ids & watchlist):
                return False
        return True

    def get_player_summaries(
        self,
        steam_ids: list[str],
        stop_event: threading.Event | None = None,
    ) -> dict[str, SteamProfileSummary]:
        unique_ids = list(dict.fromkeys(sid for sid in steam_ids if sid))
        if not unique_ids:
            return {}
        if not self.api_key:
            raise SteamApiError("STEAM_API_KEY не задан")

        summaries: dict[str, SteamProfileSummary] = {}
        url = f"{STEAM_USER_BASE_URL}/GetPlayerSummaries/v2/"

        for idx in range(0, len(unique_ids), 100):
            if stop_event and stop_event.is_set():
                break
            chunk = unique_ids[idx : idx + 100]
            try:
                response = self.session.get(
                    url,
                    params={"key": self.api_key, "steamids": ",".join(chunk)},
                    timeout=self.timeout,
                )
                response.raise_for_status()
                players = response.json().get("response", {}).get("players", [])
                for player in players:
                    sid = str(player.get("steamid") or "")
                    if not sid:
                        continue
                    summaries[sid] = SteamProfileSummary(
                        steam_id64=sid,
                        persona_name=str(player.get("personaname") or sid),
                        avatar_url=str(
                            player.get("avatarmedium")
                            or player.get("avatar")
                            or player.get("avatarfull")
                            or ""
                        ),
                        profile_url=str(
                            player.get("profileurl")
                            or f"https://steamcommunity.com/profiles/{sid}"
                        ),
                        community_visibility=int(
                            player.get("communityvisibilitystate") or 3
                        ),
                    )
            except (requests.RequestException, ValueError) as exc:
                raise SteamApiError(
                    f"GetPlayerSummaries ошибка: {exc}"
                ) from exc

        return summaries


DEFAULT_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def create_lolz_session() -> Any:
    """Создаёт HTTP-сессию для Lolz API (curl_cffi для обхода Cloudflare 403 или requests)."""
    if _HAS_CURL_CFFI and _curl_requests is not None:
        return _curl_requests.Session(impersonate="chrome")
    session = requests.Session()
    session.headers.update({"User-Agent": DEFAULT_BROWSER_USER_AGENT})
    return session


class LolzClient(BaseApiClient):
    """Клиент Lolzteam Market API для оценки стоимости инвентаря Steam."""

    BASE_URL = LOLZ_MARKET_BASE_URL

    def __init__(
        self,
        token: str = "",
        timeout: float | tuple[float, float] = (10.0, 25.0),
        session: Any = None,
    ) -> None:
        owns_created = session is None
        super().__init__(timeout=timeout, session=session or create_lolz_session())
        self._owns_session = owns_created
        self.token = token.strip()
        self.session.headers.update({"accept": "application/json"})
        if self.token:
            self.session.headers.update({"authorization": f"Bearer {self.token}"})

    @staticmethod
    def _is_private_inventory_403(response: Any) -> bool:
        body_text = str(getattr(response, "text", "") or "").lower()
        if any(
            marker in body_text
            for marker in ("<html", "cloudflare", "just a moment", "attention required")
        ):
            return False

        try:
            payload = response.json()
        except Exception:
            payload = None

        if isinstance(payload, dict) and ("errors" in payload or "error" in payload):
            err_text = str(
                payload.get("errors") or payload.get("error") or ""
            ).lower()
            if any(
                auth_word in err_text
                for auth_word in ("token", "unauthorized", "bearer", "scope")
            ):
                return False
            return True

        headers = getattr(response, "headers", None)
        if isinstance(headers, dict):
            content_type = str(
                headers.get("content-type") or headers.get("Content-Type") or ""
            ).lower()
            if "application/json" in content_type:
                return True

        return False

    def get_steam_value(
        self,
        steam_id: str,
        currency: str = "usd",
        app_id: int | None = DOTA_APP_ID,
        token_override: str | None = None,
    ) -> InventoryValuation:
        active_token = (token_override or self.token).strip()
        if not active_token:
            raise LolzAuthError("Отсутствует токен Lolz API")

        url = f"{self.BASE_URL}/steam-value"
        params: dict[str, Any] = {
            "link": str(steam_id),
            "currency": currency,
        }
        if app_id is not None:
            params["app_id"] = int(app_id)

        headers = {
            "accept": "application/json",
            "authorization": f"Bearer {active_token}",
        }

        try:
            response = self.session.get(
                url,
                params=params,
                headers=headers,
                timeout=self.timeout,
            )
        except _NETWORK_EXCEPTIONS as exc:
            raise LolzNetworkError(f"Сетевая ошибка Lolz API: {exc}") from exc

        snippet = _response_snippet(response)
        detail = f" [{snippet}]" if snippet else ""

        if response.status_code == 429:
            raise LolzRateLimitError(f"Lolz API вернул 429 Too Many Requests{detail}")
        if response.status_code == 401:
            raise LolzAuthError(f"Ошибка авторизации Lolz API (HTTP 401){detail}")
        if response.status_code == 403:
            if self._is_private_inventory_403(response):
                raise LolzPrivateInventoryError(
                    f"Инвентарь или профиль Steam закрыт (Lolz HTTP 403){detail}"
                )
            raise LolzAuthError(f"Ошибка доступа Lolz API / WAF (HTTP 403){detail}")
        if response.status_code in (400, 404):
            raise LolzPrivateInventoryError(
                f"Инвентарь недоступен или скрыт (HTTP {response.status_code}){detail}"
            )

        try:
            response.raise_for_status()
        except _NETWORK_EXCEPTIONS as exc:
            raise LolzNetworkError(
                f"Ошибка HTTP Lolz API ({response.status_code}): {exc}{detail}"
            ) from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise LolzNetworkError(
                f"Некорректный JSON от Lolz API (HTTP {response.status_code}): {exc}{detail}"
            ) from exc

        if "errors" in payload and not payload.get("data"):
            err_text = str(payload.get("errors"))
            if "429" in err_text or "limit" in err_text.lower():
                raise LolzRateLimitError(f"Лимит Lolz API: {err_text}")
            raise LolzPrivateInventoryError(f"Lolz API не вернул данные: {err_text}")

        data = payload.get("data")
        if not isinstance(data, dict) or data.get("totalValue") is None:
            raise LolzPrivateInventoryError(
                f"Инвентарь скрыт или стоимость не определена{detail}"
            )

        try:
            total_value = float(data["totalValue"])
        except (TypeError, ValueError) as exc:
            raise LolzPrivateInventoryError(
                f"Не удалось разобрать totalValue: {data.get('totalValue')}"
            ) from exc

        return InventoryValuation(
            steam_id64=str(steam_id),
            total_value_usd=total_value,
            currency=currency,
            is_private=False,
            checked_at=time.time(),
            from_cache=False,
        )
