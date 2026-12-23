from __future__ import annotations

import sqlite3
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QFormLayout, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from dota_scanner.accounts import AccountPool, AccountStatus
from dota_scanner.steam_processing import SteamProcessing


STEAM_STATUS = {
    "login": "Вход", "avatar": "Установка аватара", "nickname": "Смена ника",
    "request": "Проверка дружбы и отправка", "pending": "Ожидание принятия",
    "accepted": "Заявка принята", "already_friends": "Уже друзья",
    "incoming": "Есть входящая заявка", "removed": "Заявка исчезла или дружба прекращена",
    "failed": "Steam не принял заявку", "timeout": "Время ожидания истекло",
    "stopped": "Задача остановлена", "disconnected": "Соединение потеряно",
    "self": "Указан свой SteamID", "unavailable": "Заявка недоступна",
    "login_error": "Ошибка входа", "avatar_error": "Ошибка загрузки аватара",
    "nickname_error": "Ошибка смены ника", "request_error": "Ошибка обработки заявки",
}


class AccountDialog(QDialog):
    def __init__(self, parent: QWidget, pool: AccountPool) -> None:
        super().__init__(parent)
        self.pool = pool
        self.setWindowTitle("Добавить аккаунт Steam")
        self.setMinimumWidth(510)
        form = QFormLayout(self)
        form.setContentsMargins(20, 20, 20, 20)
        form.setSpacing(12)
        self.login = QLineEdit()
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.path = QLineEdit()
        self.path.setPlaceholderText("Путь к файлу .maFile")
        browse = QPushButton("Выбрать…")
        browse.clicked.connect(self._browse)
        file_row = QHBoxLayout()
        file_row.addWidget(self.path)
        file_row.addWidget(browse)
        form.addRow("Логин Steam", self.login)
        form.addRow("Пароль", self.password)
        form.addRow("maFile", file_row)
        note = QLabel("Пароль защищён Windows DPAPI. Сохраняется только путь к maFile.\n"
                      "Вход в Steam и проверка данных не выполняются.")
        note.setObjectName("MutedLabel")
        form.addRow(note)
        actions = QHBoxLayout()
        actions.addStretch()
        cancel = QPushButton("Отмена")
        cancel.clicked.connect(self.reject)
        save = QPushButton("Добавить в пул")
        save.setObjectName("PrimaryButton")
        save.setDefault(True)
        save.clicked.connect(self._save)
        actions.addWidget(cancel)
        actions.addWidget(save)
        form.addRow(actions)

    def _browse(self) -> None:
        filename, _ = QFileDialog.getOpenFileName(self, "Выберите maFile", "", "maFile (*.maFile)")
        if filename:
            self.path.setText(filename)

    def _save(self) -> None:
        try:
            self.pool.save(self.login.text(), Path(self.path.text().strip()),
                           self.password.text())
        except (ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "Аккаунт", str(exc))
            return
        except (sqlite3.Error, OSError):
            QMessageBox.warning(self, "Аккаунт", "Не удалось прочитать файл или сохранить запись.")
            return
        self.accept()


class AccountsTab(QWidget):
    def __init__(self, pool: AccountPool, processing: SteamProcessing) -> None:
        super().__init__()
        self.setObjectName("AccountsTab")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setStyleSheet("QWidget#AccountsTab { background-color: #0F1115; }")
        self.pool = pool
        self.processing = processing
        self.results: dict[str, str] = {}
        processing.status_changed.connect(self._status)
        self.rows: list[AccountStatus] = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)
        panel = QFrame()
        panel.setObjectName("ControlPanel")
        bar = QHBoxLayout(panel)
        bar.addWidget(QLabel("<b>Аккаунты Steam</b>"))
        self.summary = QLabel()
        self.summary.setObjectName("BadgeLabel")
        bar.addWidget(self.summary)
        bar.addStretch()
        self.add = QPushButton("+ Добавить аккаунт")
        self.add.setObjectName("PrimaryButton")
        self.add.clicked.connect(self._dialog)
        bar.addWidget(self.add)
        layout.addWidget(panel)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Логин Steam", "Статус", "Задача", "maFile"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(42)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        layout.addWidget(self.table)
        self.hint = QLabel()
        self.hint.setObjectName("MutedLabel")
        layout.addWidget(self.hint)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)

    def _status(self, login: str, target: str, status: str) -> None:
        self.results[login] = f"{STEAM_STATUS.get(status, status)} · {target}"
        self.refresh()
        for i, row in enumerate(self.rows):
            if row.login == login:
                self.table.item(i, 2).setText(self.results[login])

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()
        self.timer.start(500)

    def hideEvent(self, event) -> None:
        self.timer.stop()
        super().hideEvent(event)

    def refresh(self) -> None:
        rows = self.pool.snapshot()
        if rows == self.rows and self.summary.text():
            return
        free = sum(row.available for row in rows)
        busy = sum(row.owner is not None for row in rows)
        self.summary.setText(f"Всего {len(rows)}   ·   Свободно {free}   ·   Занято {busy}")
        self.hint.setText("Добавьте первый аккаунт Steam, указав логин, пароль и файл .maFile.")
        self.hint.setVisible(not rows)
        self.rows = rows
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            if row.owner:
                status, color = "Занят", "#F5BC61"
            elif row.available:
                status, color = "Свободен", "#57D7A5"
            else:
                status, color = "Нет maFile", "#FF8383"
            task = row.owner or self.results.get(row.login, "—")
            if self.processing.is_active(row.login):
                task = self.results.get(row.login, task)
            for j, text in enumerate((row.login, status, task, row.mafile.name)):
                item = QTableWidgetItem(text)
                if j == 1:
                    item.setForeground(QColor(color))
                self.table.setItem(i, j, item)

    def _dialog(self) -> None:
        dialog = AccountDialog(self, self.pool)
        dialog.exec()
        dialog.password.clear()
        dialog.deleteLater()
        self.refresh()
