from __future__ import annotations

from abc import ABC, abstractmethod

from dota_scanner.models import MatchInfo, MatchPlayer, OpponentStrategyType


class BaseOpponentSelector(ABC):
    """Абстрактная стратегия выбора игрока из противоположной команды."""

    @abstractmethod
    def select(self, match: MatchInfo, target: MatchPlayer) -> MatchPlayer | None:
        """Возвращает подходящего открытого игрока команды соперника или None."""


class FirstOpenOpponentSelector(BaseOpponentSelector):
    """Выбирает первого игрока противоположной команды с открытым SteamID64."""

    def select(self, match: MatchInfo, target: MatchPlayer) -> MatchPlayer | None:
        opponents = match.open_opponents_for(target)
        return opponents[0] if opponents else None


class MaxKillsOpponentSelector(BaseOpponentSelector):
    """Выбирает открытого соперника с наибольшим числом убийств (kills)."""

    def select(self, match: MatchInfo, target: MatchPlayer) -> MatchPlayer | None:
        opponents = match.open_opponents_for(target)
        if not opponents:
            return None
        return min(
            opponents,
            key=lambda p: (-p.kills, -p.assists, p.deaths, p.player_slot),
        )


class OpponentSelectorFactory:
    """Фабрика стратегий выбора соперника по типу перечисления."""

    @staticmethod
    def create(strategy: OpponentStrategyType) -> BaseOpponentSelector:
        if strategy is OpponentStrategyType.MAX_KILLS:
            return MaxKillsOpponentSelector()
        return FirstOpenOpponentSelector()
