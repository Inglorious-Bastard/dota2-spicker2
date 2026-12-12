from __future__ import annotations


class ScannerError(Exception):
    """Базовое исключение приложения."""


class SteamApiError(ScannerError):
    """Ошибка при обращении к Steam Web API."""


class LolzApiError(ScannerError):
    """Базовое исключение для ошибок Lolz Market API."""


class LolzRateLimitError(LolzApiError):
    """Превышен лимит запросов (HTTP 429) — токен требует паузы."""


class LolzAuthError(LolzApiError):
    """Недействительный или заблокированный токен (HTTP 401/403)."""


class LolzPrivateInventoryError(LolzApiError):
    """Профиль или инвентарь закрыт, либо данные о стоимости отсутствуют."""


class LolzNetworkError(LolzApiError):
    """Сетевая ошибка или таймаут при обращении к Lolz API."""
