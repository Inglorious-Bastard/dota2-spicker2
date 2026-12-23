from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

from dota_scanner.constants import (
    ACCOUNT_ID_OFFSET,
    ANON_ACCOUNT_ID,
    DEFAULT_CACHE_TTL_SEC,
    DEFAULT_LOLZ_COOLDOWN_SEC,
    DEFAULT_LOLZ_WORKERS_PER_KEY,
    DOTA_APP_ID,
)

TeamSide = Literal["RADIANT", "DIRE"]


class OpponentStrategyType(str, Enum):
    MAX_KILLS = "max_kills"
    FIRST_OPEN = "first_open"

    @property
    def label(self) -> str:
        if self is OpponentStrategyType.MAX_KILLS:
            return "Максимум киллов"
        return "Первый открытый"


def account_id_to_steam64(account_id: int | str | None) -> str | None:
    if account_id is None:
        return None
    try:
        numeric_id = int(account_id)
    except (TypeError, ValueError):
        return None
    if numeric_id <= 0 or numeric_id == ANON_ACCOUNT_ID:
        return None
    return str(ACCOUNT_ID_OFFSET + numeric_id)


@dataclass(frozen=True)
class MatchPlayer:
    account_id: int
    steam_id64: str | None
    player_slot: int
    team: TeamSide
    hero_id: int
    kills: int
    deaths: int
    assists: int

    @property
    def is_open(self) -> bool:
        return self.steam_id64 is not None

    @property
    def profile_url(self) -> str | None:
        if not self.steam_id64:
            return None
        return f"https://steamcommunity.com/profiles/{self.steam_id64}"

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> MatchPlayer:
        slot = int(raw.get("player_slot") or 0)
        raw_acc = raw.get("account_id")
        account_id = int(raw_acc) if raw_acc is not None else ANON_ACCOUNT_ID
        team: TeamSide = "DIRE" if (slot & 128) else "RADIANT"
        return cls(
            account_id=account_id,
            steam_id64=account_id_to_steam64(account_id),
            player_slot=slot,
            team=team,
            hero_id=int(raw.get("hero_id") or 0),
            kills=int(raw.get("kills") or 0),
            deaths=int(raw.get("deaths") or 0),
            assists=int(raw.get("assists") or 0),
        )


@dataclass(frozen=True)
class MatchInfo:
    match_id: int
    match_seq_num: int
    start_time: int
    duration: int
    radiant_win: bool
    lobby_type: int
    game_mode: int
    players: tuple[MatchPlayer, ...]

    @property
    def finished_at(self) -> int:
        return self.start_time + self.duration

    def open_players(self) -> list[MatchPlayer]:
        return [player for player in self.players if player.is_open]

    def opponents_for(self, target: MatchPlayer) -> list[MatchPlayer]:
        return [player for player in self.players if player.team != target.team]

    def open_opponents_for(self, target: MatchPlayer) -> list[MatchPlayer]:
        return [
            player
            for player in self.players
            if player.team != target.team and player.is_open
        ]

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> MatchInfo:
        players_raw = raw.get("players") or []
        players = tuple(
            MatchPlayer.from_raw(p)
            for p in players_raw
            if p.get("player_slot") is not None
        )
        return cls(
            match_id=int(raw.get("match_id") or 0),
            match_seq_num=int(raw.get("match_seq_num") or 0),
            start_time=int(raw.get("start_time") or 0),
            duration=int(raw.get("duration") or 0),
            radiant_win=bool(raw.get("radiant_win")),
            lobby_type=int(raw.get("lobby_type") or 0),
            game_mode=int(raw.get("game_mode") or 0),
            players=players,
        )


@dataclass(frozen=True)
class InventoryValuation:
    steam_id64: str
    total_value_usd: float
    currency: str = "usd"
    is_private: bool = False
    checked_at: float = 0.0
    from_cache: bool = False


@dataclass(frozen=True)
class SteamProfileSummary:
    steam_id64: str
    persona_name: str
    avatar_url: str
    profile_url: str
    community_visibility: int = 3


@dataclass(frozen=True)
class MatchHit:
    match: MatchInfo
    target_player: MatchPlayer
    valuation: InventoryValuation
    opponent: MatchPlayer | None = None
    opponent_profile: SteamProfileSummary | None = None
    found_at: float = 0.0
    app_id: int | None = DOTA_APP_ID


@dataclass(frozen=True)
class KeySlotSnapshot:
    masked_token: str
    is_active: bool
    cooldown_remaining: float
    requests_made: int
    errors_count: int
    last_error: str = ""


@dataclass(frozen=True)
class ScannerStats:
    current_seq: int = 0
    matches_processed: int = 0
    queue_size: int = 0
    checked_total: int = 0
    cache_hits: int = 0
    hits_found: int = 0
    errors_count: int = 0
    active_keys: int = 0
    total_keys: int = 0


@dataclass
class AppConfig:
    steam_api_key: str = ""
    lolz_tokens: list[str] = field(default_factory=list)
    min_value_usd: float = 100.0
    only_ranked: bool = True
    require_open_opponent: bool = True
    dota_only_inventory: bool = True
    opponent_strategy: OpponentStrategyType = OpponentStrategyType.MAX_KILLS
    cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SEC
    lolz_cooldown_seconds: float = DEFAULT_LOLZ_COOLDOWN_SEC
    lolz_workers_per_key: int = DEFAULT_LOLZ_WORKERS_PER_KEY
    app_id: int = DOTA_APP_ID

    @property
    def inventory_app_id(self) -> int | None:
        return self.app_id if self.dota_only_inventory else None
