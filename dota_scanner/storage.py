from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from dotenv import load_dotenv

from dota_scanner.constants import (
    DEFAULT_CACHE_TTL_SEC,
    DEFAULT_LOLZ_COOLDOWN_SEC,
    DEFAULT_LOLZ_WORKERS_PER_KEY,
    DOTA_APP_ID,
)
from dota_scanner.models import (
    AppConfig,
    InventoryValuation,
    OpponentStrategyType,
)


class InventoryCacheRepository:
    """Потокобезопасный SQLite-кэш оценок инвентаря по SteamID64."""

    def __init__(self, db_path: str | Path = "data/inventory_cache.db") -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            cursor = self._conn.cursor()
            if self._db_path != ":memory:":
                cursor.execute("PRAGMA journal_mode=WAL;")
                cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("BEGIN IMMEDIATE")
            columns = cursor.execute("PRAGMA table_info(inventory_cache)").fetchall()
            if columns and not any(column["name"] == "app_id" for column in columns):
                # Старые записи не содержат режима оценки. Сохраняем их отдельно.
                cursor.execute("ALTER TABLE inventory_cache RENAME TO inventory_cache_legacy")
                cursor.execute("DROP INDEX IF EXISTS idx_inventory_checked_at")
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS inventory_cache (
                    steam_id64 TEXT NOT NULL,
                    app_id INTEGER NOT NULL,
                    total_value_usd REAL NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'usd',
                    is_private INTEGER NOT NULL DEFAULT 0,
                    checked_at REAL NOT NULL,
                    PRIMARY KEY (steam_id64, app_id, currency)
                )
                """
            )
            cursor.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_inventory_checked_at
                ON inventory_cache (checked_at)
                """
            )

    @staticmethod
    def _scope(app_id: int | None) -> int:
        # SQLite допускает несколько NULL в составном ключе. 0 означает все игры.
        if app_id is None:
            return 0
        if app_id <= 0:
            raise ValueError("app_id должен быть положительным")
        return app_id

    def get_valid(
        self,
        steam_id64: str,
        ttl_seconds: int,
        now: float | None = None,
        *,
        app_id: int | None = DOTA_APP_ID,
        currency: str = "usd",
    ) -> InventoryValuation | None:
        current_ts = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                """
                SELECT steam_id64, total_value_usd, currency, is_private, checked_at
                FROM inventory_cache
                WHERE steam_id64 = ? AND app_id = ? AND currency = ?
                """,
                (steam_id64, self._scope(app_id), currency.lower()),
            ).fetchone()

        if row is None:
            return None

        checked_at = float(row["checked_at"])
        if ttl_seconds > 0 and (current_ts - checked_at) > ttl_seconds:
            return None

        return InventoryValuation(
            steam_id64=str(row["steam_id64"]),
            total_value_usd=float(row["total_value_usd"]),
            currency=str(row["currency"]),
            is_private=bool(row["is_private"]),
            checked_at=checked_at,
            from_cache=True,
        )

    def upsert(
        self, valuation: InventoryValuation, *, app_id: int | None = DOTA_APP_ID
    ) -> None:
        checked_at = valuation.checked_at or time.time()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO inventory_cache (
                    steam_id64, app_id, total_value_usd, currency, is_private, checked_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(steam_id64, app_id, currency) DO UPDATE SET
                    total_value_usd = excluded.total_value_usd,
                    is_private = excluded.is_private,
                    checked_at = excluded.checked_at
                WHERE excluded.checked_at >= inventory_cache.checked_at
                """,
                (
                    valuation.steam_id64,
                    self._scope(app_id),
                    float(valuation.total_value_usd),
                    valuation.currency.lower(),
                    1 if valuation.is_private else 0,
                    checked_at,
                ),
            )

    def count_entries(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM inventory_cache"
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def clear_expired(self, ttl_seconds: int, now: float | None = None) -> int:
        if ttl_seconds <= 0:
            return 0
        cutoff = (time.time() if now is None else now) - ttl_seconds
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM inventory_cache WHERE checked_at < ?",
                (cutoff,),
            )
            self._conn.commit()
            return cursor.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class ConfigStorage:
    """Загрузка и сохранение настроек приложения (JSON + .env по умолчанию)."""

    def __init__(self, config_path: str | Path = "data/config.json") -> None:
        self._config_path = Path(config_path)
        self.last_load_error: str | None = None

    @property
    def data_directory(self) -> Path:
        return self._config_path.parent

    @staticmethod
    def _parse_tokens_env(raw: str) -> list[str]:
        tokens: list[str] = []
        for chunk in raw.replace("\n", ",").split(","):
            cleaned = chunk.strip()
            if cleaned and cleaned not in tokens:
                tokens.append(cleaned)
        return tokens

    def load(self) -> AppConfig:
        self.last_load_error = None
        load_dotenv()
        env_steam_key = os.getenv("STEAM_API_KEY", "").strip()
        env_lolz_tokens = self._parse_tokens_env(os.getenv("LOLZ_API_TOKENS", ""))

        if not self._config_path.exists():
            return AppConfig(
                steam_api_key=env_steam_key,
                lolz_tokens=env_lolz_tokens,
            )

        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.last_load_error = f"Не удалось прочитать {self._config_path}: {exc}"
            return AppConfig(
                steam_api_key=env_steam_key,
                lolz_tokens=env_lolz_tokens,
            )

        strategy_raw = raw.get("opponent_strategy", OpponentStrategyType.MAX_KILLS.value)
        try:
            strategy = OpponentStrategyType(strategy_raw)
        except ValueError:
            strategy = OpponentStrategyType.MAX_KILLS

        saved_tokens = [
            str(t).strip() for t in raw.get("lolz_tokens", []) if str(t).strip()
        ]
        steam_key = str(raw.get("steam_api_key", "")).strip() or env_steam_key
        tokens = saved_tokens or env_lolz_tokens

        return AppConfig(
            steam_api_key=steam_key,
            lolz_tokens=tokens,
            min_value_usd=float(raw.get("min_value_usd", 100.0)),
            only_ranked=bool(raw.get("only_ranked", True)),
            require_open_opponent=bool(raw.get("require_open_opponent", True)),
            dota_only_inventory=bool(raw.get("dota_only_inventory", True)),
            opponent_strategy=strategy,
            cache_ttl_seconds=int(raw.get("cache_ttl_seconds", DEFAULT_CACHE_TTL_SEC)),
            lolz_cooldown_seconds=float(
                raw.get("lolz_cooldown_seconds", DEFAULT_LOLZ_COOLDOWN_SEC)
            ),
            lolz_workers_per_key=max(
                1,
                int(raw.get("lolz_workers_per_key", DEFAULT_LOLZ_WORKERS_PER_KEY)),
            ),
            app_id=int(raw.get("app_id", DOTA_APP_ID)),
        )

    def save(self, config: AppConfig) -> None:
        self._config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "steam_api_key": config.steam_api_key.strip(),
            "lolz_tokens": [t.strip() for t in config.lolz_tokens if t.strip()],
            "min_value_usd": float(config.min_value_usd),
            "only_ranked": bool(config.only_ranked),
            "require_open_opponent": bool(config.require_open_opponent),
            "dota_only_inventory": bool(config.dota_only_inventory),
            "opponent_strategy": config.opponent_strategy.value,
            "cache_ttl_seconds": int(config.cache_ttl_seconds),
            "lolz_cooldown_seconds": float(config.lolz_cooldown_seconds),
            "lolz_workers_per_key": max(1, int(config.lolz_workers_per_key)),
            "app_id": int(config.app_id),
        }
        self._config_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
