from __future__ import annotations

from datetime import datetime
from typing import Any

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QColor, QFont

from dota_scanner.constants import DOTA_APP_ID, get_hero_name
from dota_scanner.models import MatchHit
from dota_scanner.ui.coordinator import AvatarLoader


class HitsTableModel(QAbstractTableModel):
    """MVC-модель таблицы найденных пар (игрок с инвентарём >= N + соперник)."""

    COLUMNS = (
        "Время",
        "Игрок (≥ N)",
        "Инвентарь",
        "Герой / Команда",
        "Соперник",
        "Киллы (K/D/A)",
        "SteamID соперника",
        "Match ID",
    )

    def __init__(
        self,
        avatar_loader: AvatarLoader,
        min_value_usd: float = 100.0,
        require_open_opponent: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._avatar_loader = avatar_loader
        self._min_value_usd = float(min_value_usd)
        self._require_open_opponent = bool(require_open_opponent)
        self._app_id: int | None = DOTA_APP_ID
        self._all_hits: list[MatchHit] = []
        self._visible_hits: list[MatchHit] = []
        self._mono_font = QFont("Consolas", 10)
        self._mono_font.setStyleHint(QFont.StyleHint.Monospace)
        self._bold_mono_font = QFont("Consolas", 10, QFont.Weight.Bold)
        self._bold_mono_font.setStyleHint(QFont.StyleHint.Monospace)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._visible_hits)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self.COLUMNS)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
            and 0 <= section < len(self.COLUMNS)
        ):
            return self.COLUMNS[section]
        return None

    def _matches_filter(self, hit: MatchHit) -> bool:
        if hit.app_id != self._app_id:
            return False
        if hit.valuation.total_value_usd < self._min_value_usd:
            return False
        if self._require_open_opponent and hit.opponent is None:
            return False
        return True

    def add_hit(self, hit: MatchHit) -> None:
        self._all_hits.insert(0, hit)
        if self._matches_filter(hit):
            self.beginInsertRows(QModelIndex(), 0, 0)
            self._visible_hits.insert(0, hit)
            self.endInsertRows()

    def set_inventory_scope(self, app_id: int | None) -> None:
        if app_id != self._app_id:
            self._app_id = app_id
            self._rebuild_visible()

    def set_min_threshold(self, min_value_usd: float) -> None:
        self._min_value_usd = float(min_value_usd)
        self._rebuild_visible()

    def set_require_open_opponent(self, require_open: bool) -> None:
        self._require_open_opponent = bool(require_open)
        self._rebuild_visible()

    def _rebuild_visible(self) -> None:
        self.beginResetModel()
        self._visible_hits = [h for h in self._all_hits if self._matches_filter(h)]
        self.endResetModel()

    def clear(self) -> None:
        self.beginResetModel()
        self._all_hits.clear()
        self._visible_hits.clear()
        self.endResetModel()

    def get_hit_at(self, row: int) -> MatchHit | None:
        if 0 <= row < len(self._visible_hits):
            return self._visible_hits[row]
        return None

    def refresh_avatar(self, steam_id64: str) -> None:
        for row_idx, hit in enumerate(self._visible_hits):
            if hit.opponent and hit.opponent.steam_id64 == steam_id64:
                idx = self.index(row_idx, 4)
                self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None

        row = index.row()
        col = index.column()
        if not (0 <= row < len(self._visible_hits)):
            return None

        hit = self._visible_hits[row]
        target = hit.target_player
        opponent = hit.opponent
        profile = hit.opponent_profile

        if role == Qt.ItemDataRole.DecorationRole and col == 4:
            if opponent and opponent.steam_id64:
                name = profile.persona_name if profile else opponent.steam_id64
                avatar_url = profile.avatar_url if profile else ""
                return self._avatar_loader.get_pixmap(
                    opponent.steam_id64,
                    avatar_url,
                    label=name,
                )
            return None

        if role == Qt.ItemDataRole.FontRole:
            if col in (1, 6, 7):
                return self._mono_font
            if col == 2:
                return self._bold_mono_font

        if role == Qt.ItemDataRole.ForegroundRole:
            if col == 2:
                return QColor("#22C55E")
            if col == 4 and opponent is None:
                return QColor("#8B949E")
            if col == 5 and opponent is not None:
                return QColor("#93C5FD")

        if role == Qt.ItemDataRole.TextAlignmentRole:
            if col == 2:
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if col in (0, 5):
                return int(Qt.AlignmentFlag.AlignCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        if role == Qt.ItemDataRole.ToolTipRole:
            if col == 2 and hit.valuation.from_cache:
                return "Значение получено из локального SQLite-кэша"
            if col == 4 and opponent:
                hero = get_hero_name(opponent.hero_id)
                return f"Команда: {opponent.team} | Герой: {hero}"

        if role != Qt.ItemDataRole.DisplayRole:
            return None

        if col == 0:
            ts = hit.found_at or hit.match.finished_at
            return datetime.fromtimestamp(ts).strftime("%H:%M:%S")
        if col == 1:
            return target.steam_id64 or str(target.account_id)
        if col == 2:
            suffix = " (кэш)" if hit.valuation.from_cache else ""
            return f"${hit.valuation.total_value_usd:,.2f}{suffix}"
        if col == 3:
            return f"{get_hero_name(target.hero_id)} · {target.team}"
        if col == 4:
            if opponent is None:
                return "Нет открытых профилей"
            name = profile.persona_name if profile else "Загрузка..."
            return f"{name} ({get_hero_name(opponent.hero_id)})"
        if col == 5:
            if opponent is None:
                return "—"
            return f"{opponent.kills} / {opponent.deaths} / {opponent.assists}"
        if col == 6:
            return opponent.steam_id64 if opponent and opponent.steam_id64 else "—"
        if col == 7:
            return str(hit.match.match_id)

        return None
