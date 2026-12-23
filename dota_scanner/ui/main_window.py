from __future__ import annotations

from PySide6.QtCore import QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStatusBar,
    QTableView,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from dota_scanner.models import (
    KeySlotSnapshot,
    MatchHit,
    OpponentStrategyType,
    ScannerStats,
)
from dota_scanner.pipeline import ScanState
from dota_scanner.ui.accounts_tab import AccountsTab
from dota_scanner.ui.coordinator import ScanCoordinator
from dota_scanner.ui.key_manager_dialog import KeyManagerDialog
from dota_scanner.ui.demo_chats import DemoChats
from dota_scanner.ui.styles import DARK_STYLESHEET
from dota_scanner.ui.table_model import HitsTableModel


class MainWindow(QMainWindow):
    """Главное окно Dota 2 Inventory Scanner на PySide6."""

    def __init__(self, coordinator: ScanCoordinator | None = None) -> None:
        super().__init__()
        self._close_pending = False
        self.coordinator = coordinator or ScanCoordinator(parent=self)
        self.setWindowTitle("Dota 2 Inventory Scanner · Steam + Lolz Pool")
        self.resize(1280, 780)
        self.setStyleSheet(DARK_STYLESHEET)

        self.table_model = HitsTableModel(
            avatar_loader=self.coordinator.avatar_loader,
            min_value_usd=self.coordinator.config.min_value_usd,
            require_open_opponent=self.coordinator.config.require_open_opponent,
            parent=self,
        )

        self._build_ui()
        self._connect_signals()
        self._sync_ui_from_config()
        self._update_stats(self.coordinator.current_stats())

    def _build_ui(self) -> None:
        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)
        central = QWidget()
        self.tabs.addTab(central, "Сканер")
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(14, 14, 14, 10)
        main_layout.setSpacing(10)

        # Верхняя панель управления
        control_frame = QFrame()
        control_frame.setObjectName("ControlPanel")
        ctrl_layout = QHBoxLayout(control_frame)
        ctrl_layout.setContentsMargins(12, 10, 12, 10)
        ctrl_layout.setSpacing(12)

        threshold_lbl = QLabel("Порог N ($):")
        self.threshold_spin = QDoubleSpinBox()
        self.threshold_spin.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        self.threshold_spin.setRange(0.0, 500000.0)
        self.threshold_spin.setDecimals(2)
        self.threshold_spin.setSingleStep(25.0)
        self.threshold_spin.setPrefix("$")
        self.threshold_spin.setMinimumWidth(105)

        strategy_lbl = QLabel("Выбор соперника:")
        self.strategy_combo = QComboBox()
        for strategy in OpponentStrategyType:
            self.strategy_combo.addItem(strategy.label, strategy)
        self.strategy_combo.setMinimumWidth(165)

        self.only_ranked_cb = QCheckBox("Только Ranked (7)")
        self.require_open_opp_cb = QCheckBox("Требовать открытого соперника")

        self.keys_btn = QPushButton("Ключи и настройки (0)")
        self.start_stop_btn = QPushButton("Старт")
        self.start_stop_btn.setObjectName("PrimaryButton")
        self.start_stop_btn.setMinimumWidth(105)

        self.clear_btn = QPushButton("Очистить")

        ctrl_layout.addWidget(threshold_lbl)
        ctrl_layout.addWidget(self.threshold_spin)
        ctrl_layout.addWidget(strategy_lbl)
        ctrl_layout.addWidget(self.strategy_combo)
        ctrl_layout.addWidget(self.only_ranked_cb)
        ctrl_layout.addWidget(self.require_open_opp_cb)
        ctrl_layout.addStretch()
        ctrl_layout.addWidget(self.keys_btn)
        ctrl_layout.addWidget(self.start_stop_btn)
        ctrl_layout.addWidget(self.clear_btn)
        main_layout.addWidget(control_frame)

        # Сплиттер: Таблица + Лог
        splitter = QSplitter(Qt.Orientation.Vertical)

        table_container = QWidget()
        table_layout = QVBoxLayout(table_container)
        table_layout.setContentsMargins(0, 0, 0, 0)
        table_layout.setSpacing(8)

        self.hits_table = QTableView()
        self.hits_table.setModel(self.table_model)
        self.hits_table.setAlternatingRowColors(True)
        self.hits_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.hits_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.hits_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.hits_table.verticalHeader().setVisible(False)
        self.hits_table.verticalHeader().setDefaultSectionSize(44)
        self.hits_table.setIconSize(QSize(32, 32))

        header = self.hits_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(7, QHeaderView.ResizeMode.ResizeToContents)
        table_layout.addWidget(self.hits_table)

        # Панель быстрых действий с выбранной строкой
        action_bar = QFrame()
        action_bar.setObjectName("ActionBar")
        action_layout = QHBoxLayout(action_bar)
        action_layout.setContentsMargins(10, 6, 10, 6)
        action_layout.setSpacing(8)

        self.selection_hint_lbl = QLabel("Выберите строку для действий с найденной парой")
        self.selection_hint_lbl.setObjectName("MutedLabel")

        self.copy_opp_id_btn = QPushButton("Копировать SteamID соперника")
        self.open_opp_btn = QPushButton("Открыть профиль соперника")
        self.copy_rich_id_btn = QPushButton("Копировать SteamID богатого")
        self.toggle_log_btn = QPushButton("Скрыть лог")
        self.toggle_log_btn.setCheckable(True)

        for btn in (
            self.copy_opp_id_btn,
            self.open_opp_btn,
            self.copy_rich_id_btn,
        ):
            btn.setEnabled(False)

        action_layout.addWidget(self.selection_hint_lbl)
        action_layout.addStretch()
        action_layout.addWidget(self.copy_opp_id_btn)
        action_layout.addWidget(self.open_opp_btn)
        action_layout.addWidget(self.copy_rich_id_btn)
        action_layout.addWidget(self.toggle_log_btn)
        table_layout.addWidget(action_bar)

        splitter.addWidget(table_container)

        # Нижняя консоль событий
        self.log_frame = QFrame()
        self.log_frame.setObjectName("LogContainer")
        log_layout = QVBoxLayout(self.log_frame)
        log_layout.setContentsMargins(8, 8, 8, 8)
        self.log_output = QPlainTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setMaximumBlockCount(1000)
        self.log_output.setPlaceholderText("Журнал работы парсера и пула ключей...")
        log_layout.addWidget(self.log_output)
        splitter.addWidget(self.log_frame)

        splitter.setSizes([540, 140])
        main_layout.addWidget(splitter, stretch=1)

        # Статус-бар
        status_bar = QStatusBar(self)
        self.setStatusBar(status_bar)
        self.status_state_lbl = QLabel("Статус: Остановлен")
        self.status_seq_lbl = QLabel("SEQ: —")
        self.status_queue_lbl = QLabel("Очередь: 0")
        self.status_checked_lbl = QLabel("Проверено: 0 (кэш: 0)")
        self.status_hits_lbl = QLabel("Найдено пар: 0")
        self.status_keys_lbl = QLabel("Ключи Lolz: 0/0")

        for idx, lbl in enumerate(
            (
                self.status_state_lbl,
                self.status_seq_lbl,
                self.status_queue_lbl,
                self.status_checked_lbl,
                self.status_hits_lbl,
                self.status_keys_lbl,
            )
        ):
            lbl.setObjectName("BadgeLabel")
            if idx == 0:
                status_bar.addWidget(lbl)
            else:
                status_bar.addPermanentWidget(lbl)

        self.demo = DemoChats(self.tabs, self.coordinator.config_storage.data_directory)
        steam_status = self.coordinator.steam_processing.status_changed
        steam_status.connect(self.demo.steam_pending.update_status)
        steam_status.connect(self.demo.steam_accepted.update_status)
        self.accounts_tab = AccountsTab(self.coordinator.account_pool, self.coordinator.steam_processing)
        self.tabs.addTab(self.accounts_tab, "Аккаунты")
        self.tabs.currentChanged.connect(lambda index: status_bar.setVisible(index == 0))

    def _connect_signals(self) -> None:
        self.threshold_spin.valueChanged.connect(self._on_threshold_changed)
        self.strategy_combo.currentIndexChanged.connect(self._on_strategy_changed)
        self.only_ranked_cb.toggled.connect(self.coordinator.update_only_ranked)
        self.require_open_opp_cb.toggled.connect(self._on_require_open_changed)

        self.keys_btn.clicked.connect(self._open_key_manager)
        self.start_stop_btn.clicked.connect(self._toggle_running)
        self.clear_btn.clicked.connect(self.table_model.clear)

        self.hits_table.selectionModel().selectionChanged.connect(
            self._on_selection_changed
        )
        self.hits_table.customContextMenuRequested.connect(self._open_context_menu)
        self.copy_opp_id_btn.clicked.connect(self._copy_opponent_id)
        self.open_opp_btn.clicked.connect(self._open_opponent_profile)
        self.copy_rich_id_btn.clicked.connect(self._copy_rich_id)
        self.toggle_log_btn.toggled.connect(self._on_toggle_log)

        self.coordinator.hit_received.connect(self._on_hit_received)
        self.coordinator.stats_received.connect(self._update_stats)
        self.coordinator.log_received.connect(self._append_log)
        self.coordinator.keys_received.connect(self._on_keys_updated)
        self.coordinator.state_changed.connect(self._on_state_changed)
        self.coordinator.avatar_loader.avatar_ready.connect(
            self.table_model.refresh_avatar
        )

    def _sync_ui_from_config(self) -> None:
        cfg = self.coordinator.config
        self.table_model.set_inventory_scope(cfg.inventory_app_id)
        self.threshold_spin.blockSignals(True)
        self.threshold_spin.setValue(cfg.min_value_usd)
        self.threshold_spin.blockSignals(False)

        idx = self.strategy_combo.findData(cfg.opponent_strategy)
        if idx >= 0:
            self.strategy_combo.blockSignals(True)
            self.strategy_combo.setCurrentIndex(idx)
            self.strategy_combo.blockSignals(False)

        self.only_ranked_cb.blockSignals(True)
        self.only_ranked_cb.setChecked(cfg.only_ranked)
        self.only_ranked_cb.blockSignals(False)

        self.require_open_opp_cb.blockSignals(True)
        self.require_open_opp_cb.setChecked(cfg.require_open_opponent)
        self.require_open_opp_cb.blockSignals(False)

        self.keys_btn.setText(f"Ключи и настройки ({len(cfg.lolz_tokens)})")

    def _on_threshold_changed(self, value: float) -> None:
        self.table_model.set_min_threshold(value)
        self.coordinator.update_threshold(value)

    def _on_require_open_changed(self, checked: bool) -> None:
        self.table_model.set_require_open_opponent(checked)
        self.coordinator.update_require_open_opponent(checked)

    def _on_strategy_changed(self) -> None:
        strategy = self.strategy_combo.currentData()
        if isinstance(strategy, OpponentStrategyType):
            self.coordinator.update_strategy(strategy)

    def _open_key_manager(self) -> None:
        snapshots = self.coordinator.engine.get_key_snapshots()
        dialog = KeyManagerDialog(
            config=self.coordinator.config,
            snapshots=snapshots,
            parent=self,
        )
        if dialog.exec():
            new_config = dialog.build_config()
            self.coordinator.save_config(new_config)
            self._sync_ui_from_config()
            self.coordinator.log_event(
                "INFO",
                f"Настройки сохранены (ключей Lolz: {len(new_config.lolz_tokens)})",
            )
            if self.coordinator.is_running:
                self.coordinator.log_event(
                    "WARN",
                    "Чтобы применить новый список токенов к числу потоков, перезапустите сканирование",
                )

    def _toggle_running(self) -> None:
        if self.coordinator.is_running:
            self.coordinator.stop()
            return

        try:
            self.coordinator.start()
        except Exception as exc:
            self.coordinator.log_exception("Ошибка запуска сканера", exc)
            QMessageBox.warning(self, "Не удалось запустить сканер", str(exc))

    def _on_state_changed(self, state: ScanState) -> None:
        if state != self.coordinator.engine.state:
            return
        self.status_state_lbl.setText(f"Статус: {state.value}")
        self.start_stop_btn.setEnabled(
            state not in (ScanState.STOPPING, ScanState.CLOSED) and not self._close_pending
        )
        self.start_stop_btn.setText("Стоп" if state.active else "Старт")
        self.start_stop_btn.setObjectName("DangerButton" if state.active else "PrimaryButton")
        self.start_stop_btn.style().unpolish(self.start_stop_btn)
        self.start_stop_btn.style().polish(self.start_stop_btn)
        if self._close_pending and not state.active:
            QTimer.singleShot(0, self.close)

    def _on_hit_received(self, hit: MatchHit) -> None:
        self.table_model.add_hit(hit)

    def _update_stats(self, stats: ScannerStats) -> None:
        self.status_seq_lbl.setText(f"SEQ: {stats.current_seq or '—'}")
        self.status_queue_lbl.setText(f"Очередь: {stats.queue_size}")
        self.status_checked_lbl.setText(
            f"Проверено: {stats.checked_total} (кэш: {stats.cache_hits})"
        )
        self.status_hits_lbl.setText(f"Найдено пар: {stats.hits_found}")
        self.status_keys_lbl.setText(
            f"Ключи Lolz: {stats.active_keys}/{stats.total_keys}"
        )

    def _on_keys_updated(self, snapshots: list[KeySlotSnapshot]) -> None:
        active = sum(1 for s in snapshots if s.is_active)
        self.keys_btn.setText(f"Ключи и настройки ({active}/{len(snapshots)})")

    def _append_log(self, level: str, message: str) -> None:
        self.log_output.appendPlainText(f"[{level}] {message}")

    def _on_toggle_log(self, hidden: bool) -> None:
        self.log_frame.setVisible(not hidden)
        self.toggle_log_btn.setText("Показать лог" if hidden else "Скрыть лог")

    def _selected_hit(self) -> MatchHit | None:
        indexes = self.hits_table.selectionModel().selectedRows()
        if not indexes:
            return None
        return self.table_model.get_hit_at(indexes[0].row())

    def _on_selection_changed(self) -> None:
        hit = self._selected_hit()
        has_hit = hit is not None
        has_opp = bool(hit and hit.opponent and hit.opponent.steam_id64)
        self.copy_rich_id_btn.setEnabled(has_hit)
        self.copy_opp_id_btn.setEnabled(has_opp)
        self.open_opp_btn.setEnabled(has_opp)
        if hit is None:
            self.selection_hint_lbl.setText(
                "Выберите строку для действий с найденной парой"
            )
        else:
            opp_name = (
                hit.opponent_profile.persona_name
                if hit.opponent_profile
                else (hit.opponent.steam_id64 if hit.opponent else "нет открытых")
            )
            self.selection_hint_lbl.setText(
                f"Матч {hit.match.match_id} · ${hit.valuation.total_value_usd:,.2f} · Соперник: {opp_name}"
            )

    def _copy_opponent_id(self) -> None:
        hit = self._selected_hit()
        if hit and hit.opponent and hit.opponent.steam_id64:
            QGuiApplication.clipboard().setText(hit.opponent.steam_id64)
            self.coordinator.log_event("INFO", f"Скопирован SteamID соперника: {hit.opponent.steam_id64}")

    def _copy_rich_id(self) -> None:
        hit = self._selected_hit()
        if hit and hit.target_player.steam_id64:
            QGuiApplication.clipboard().setText(hit.target_player.steam_id64)
            self.coordinator.log_event("INFO", f"Скопирован SteamID игрока: {hit.target_player.steam_id64}")

    def _open_opponent_profile(self) -> None:
        hit = self._selected_hit()
        if hit and hit.opponent and hit.opponent.profile_url:
            QDesktopServices.openUrl(QUrl(hit.opponent.profile_url))

    def _open_context_menu(self, pos) -> None:
        index = self.hits_table.indexAt(pos)
        if not index.isValid():
            return
        hit = self.table_model.get_hit_at(index.row())
        if hit is None:
            return

        menu = QMenu(self)
        copy_rich = QAction("Копировать SteamID игрока (≥ N)", self)
        copy_rich.triggered.connect(self._copy_rich_id)
        menu.addAction(copy_rich)

        if hit.opponent and hit.opponent.steam_id64:
            copy_opp = QAction("Копировать SteamID соперника", self)
            copy_opp.triggered.connect(self._copy_opponent_id)
            menu.addAction(copy_opp)

            open_opp = QAction("Открыть профиль соперника в браузере", self)
            open_opp.triggered.connect(self._open_opponent_profile)
            menu.addAction(open_opp)

        menu.exec(self.hits_table.viewport().mapToGlobal(pos))

    def closeEvent(self, event) -> None:
        if self.coordinator.is_running:
            self._close_pending = True
            event.ignore()
            self.coordinator.stop()
            return
        self._close_pending = False
        self.demo.shutdown()
        self.coordinator.shutdown()
        super().closeEvent(event)
