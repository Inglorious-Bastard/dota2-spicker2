from __future__ import annotations

import sqlite3
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import Qt, Slot
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton,
    QSplitter, QTabWidget, QTextBrowser, QVBoxLayout, QWidget,
)


def avatar(name: str, color: str) -> QIcon:
    image = QPixmap(40, 40)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    painter.drawEllipse(1, 1, 38, 38)
    painter.setPen(QColor("white"))
    painter.drawText(image.rect(), Qt.AlignmentFlag.AlignCenter, name[:2].upper())
    painter.end()
    return QIcon(image)


class SteamInvites(QListWidget):
    """Заявки текущего сеанса, отдельно от локальной переписки."""

    def __init__(self, status: str) -> None:
        super().__init__()
        self.status = status
        self.entries: dict[tuple[str, str], QListWidgetItem] = {}
        self.setMaximumHeight(120)
        self.hide()

    @Slot(str, str, str)
    def update_status(self, login: str, target: str, status: str) -> None:
        key = (login, target)
        if status == self.status:
            if key in self.entries:
                return
            label = "Заявка принята" if status == "accepted" else "Ожидание принятия"
            stamp = datetime.now().strftime("%H:%M:%S")
            item = QListWidgetItem(f"Steam  ·  {label}  ·  {login} → {target}  ·  {stamp}")
            self.insertItem(0, item)
            self.entries[key] = item
            self.show()
        elif self.status == "pending" and key in self.entries:
            self.takeItem(self.row(self.entries.pop(key)))
            self.setVisible(bool(self.entries))


class DemoChats:
    """Локальный тренажёр с вымышленными диалогами."""

    def __init__(self, tabs: QTabWidget, directory: Path) -> None:
        self.tabs = tabs
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "demo_chats.db")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS characters (
                name TEXT PRIMARY KEY, color TEXT, active INTEGER, draft TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS messages (
                name TEXT, body TEXT, outgoing INTEGER, stamp TEXT
            );
        """)
        with self.db:
            for name, color, greeting in [
                ("Мира", "#6553bd", "Привет! Это учебный чат."),
                ("Леон", "#237b82", "Добрый день!"),
                ("Ника", "#b56140", ""),
                ("Артур", "#3868ae", ""),
            ]:
                cursor = self.db.execute(
                    "INSERT OR IGNORE INTO characters(name, color, active) VALUES (?, ?, ?)",
                    (name, color, bool(greeting)),
                )
                if cursor.rowcount and greeting:
                    self._append(name, greeting, False)

        waiting = QWidget()
        layout = QVBoxLayout(waiting)
        self.steam_pending = SteamInvites("pending")
        layout.addWidget(self.steam_pending)
        layout.addWidget(self._banner())
        layout.addWidget(QLabel("Ожидают подтверждения"))
        self.pending = QListWidget()
        layout.addWidget(self.pending)
        self.accept = QPushButton("Смоделировать принятие заявки")
        layout.addWidget(self.accept, alignment=Qt.AlignmentFlag.AlignRight)
        tabs.addTab(waiting, "Отписал")

        self.chats = QWidget()
        layout = QVBoxLayout(self.chats)
        self.steam_accepted = SteamInvites("accepted")
        layout.addWidget(self.steam_accepted)
        layout.addWidget(self._banner())
        split = QSplitter()
        layout.addWidget(split)
        left = QWidget()
        sidebar = QVBoxLayout(left)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Поиск по имени")
        sidebar.addWidget(self.search)
        self.contacts = QListWidget()
        sidebar.addWidget(self.contacts)
        split.addWidget(left)
        right = QWidget()
        panel = QVBoxLayout(right)
        self.title = QLabel()
        self.title.setStyleSheet("font-size: 17px; font-weight: 600;")
        panel.addWidget(self.title)
        self.history = QTextBrowser()
        panel.addWidget(self.history)
        row = QHBoxLayout()
        self.editor = QLineEdit()
        self.editor.setPlaceholderText("Сообщение в локальном чате…")
        row.addWidget(self.editor)
        send = QPushButton("Отправить в демо")
        row.addWidget(send)
        panel.addLayout(row)
        split.addWidget(right)
        split.setSizes([310, 850])
        tabs.addTab(self.chats, "Чаты")
        self.current = None
        self.accept.clicked.connect(self._activate)
        self.contacts.currentItemChanged.connect(self._select)
        self.search.textChanged.connect(self._filter)
        self.editor.returnPressed.connect(self._send)
        send.clicked.connect(self._send)
        self._refresh()

    @staticmethod
    def _banner() -> QLabel:
        label = QLabel("ДЕМО    •    Вымышленные контакты и сообщения хранятся на этом компьютере")
        label.setObjectName("BadgeLabel")
        return label

    def _refresh(self, selected: str | None = None) -> None:
        self.pending.clear()
        self.contacts.clear()
        selected_row = 0
        for name, color, active in self.db.execute("SELECT name, color, active FROM characters"):
            label = name if active else f"{name}     ·     Ожидание"
            item = QListWidgetItem(avatar(name, color), label)
            item.setData(Qt.ItemDataRole.UserRole, name)
            if active:
                if name == selected:
                    selected_row = self.contacts.count()
                self.contacts.addItem(item)
            else:
                self.pending.addItem(item)
        self.pending.setCurrentRow(0)
        self.accept.setEnabled(bool(self.pending.count()))
        self.accept.setText("Смоделировать принятие заявки" if self.pending.count() else "Ожидающих нет")
        self.contacts.setCurrentRow(selected_row)

    def _filter(self, text: str) -> None:
        for index in range(self.contacts.count()):
            item = self.contacts.item(index)
            item.setHidden(text.casefold() not in item.text().casefold())

    def _activate(self) -> None:
        item = self.pending.currentItem()
        if item is None:
            return
        name = item.data(Qt.ItemDataRole.UserRole)
        with self.db:
            self.db.execute("UPDATE characters SET active=1 WHERE name=?", (name,))
        self.search.clear()
        self._refresh(name)
        self.tabs.setCurrentWidget(self.chats)

    def _save_draft(self) -> None:
        if self.current:
            with self.db:
                self.db.execute("UPDATE characters SET draft=? WHERE name=?",
                                (self.editor.text(), self.current))

    def _select(self, item, previous) -> None:
        self._save_draft()
        self.current = item.text() if item else None
        if not self.current:
            return
        self.title.setText(self.current)
        draft = self.db.execute("SELECT draft FROM characters WHERE name=?", (self.current,)).fetchone()
        self.editor.setText(draft[0])
        self._render()

    def _render(self) -> None:
        self.history.clear()
        for body, outgoing, stamp in self.db.execute(
            "SELECT body, outgoing, stamp FROM messages WHERE name=? ORDER BY rowid", (self.current,)
        ):
            align = "right" if outgoing else "left"
            color = "#8abaff" if outgoing else "#60d6c3"
            author = "Вы" if outgoing else self.current
            self.history.append(
                f'<p align="{align}"><font color="{color}"><b>{author}</b></font>'
                f' &nbsp; <small>{stamp}</small><br>{escape(body)}</p>'
            )
        bar = self.history.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _append(self, name: str, body: str, outgoing: bool) -> None:
        self.db.execute("INSERT INTO messages VALUES (?, ?, ?, ?)",
                        (name, body, outgoing, datetime.now().strftime("%d.%m.%Y %H:%M")))

    def _send(self) -> None:
        body = self.editor.text().strip()
        if self.current and body:
            with self.db:
                self._append(self.current, body, True)
                self.db.execute("UPDATE characters SET draft='' WHERE name=?", (self.current,))
            self.editor.clear()
            self._render()

    def shutdown(self) -> None:
        self._save_draft()
        self.current = None
        self.db.close()
