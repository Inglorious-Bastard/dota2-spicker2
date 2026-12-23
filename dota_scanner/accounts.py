from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


def _protect_password(password: str) -> bytes:
    try:
        import pywintypes
        import win32crypt
    except ImportError as exc:
        raise RuntimeError("Для сохранения пароля нужен pywin32 в Windows.") from exc
    try:
        return win32crypt.CryptProtectData(
            password.encode("utf-8"), "Dota Scanner", None, None, None, 1
        )
    except pywintypes.error as exc:
        raise RuntimeError("Windows не удалось защитить пароль.") from exc


@dataclass(frozen=True, slots=True, eq=False)
class AccountLease:
    """Вернуть аккаунт можно только с тем же экземпляром, который выдал пул."""

    login: str
    owner: str


@dataclass(frozen=True, slots=True)
class AccountStatus:
    login: str
    mafile: Path
    owner: str | None
    available: bool


class AccountPool:
    """Общий пул потоков одного процесса. В БД сохраняются только данные аккаунтов."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._leases: dict[str, AccountLease] = {}
        self._db = sqlite3.connect(directory / "accounts.db", check_same_thread=False)
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                login TEXT PRIMARY KEY COLLATE NOCASE,
                mafile TEXT UNIQUE COLLATE NOCASE NOT NULL,
                password_dpapi BLOB NOT NULL
            )
        """)
        self._accounts = {
            login: Path(path)
            for login, path in self._db.execute("SELECT login, mafile FROM accounts ORDER BY rowid")
        }

    def save(self, login: str, mafile: Path, password: str, *, edit: bool = False) -> None:
        login = login.strip().lower()
        if not login or any(c.isspace() for c in login):
            raise ValueError("Введите логин Steam без пробелов.")
        if not edit and not password:
            raise ValueError("Введите пароль.")
        path = mafile.resolve()
        if path.suffix.lower() != ".mafile" or not path.is_file():
            raise ValueError("Выберите существующий файл .maFile.")
        protected = _protect_password(password) if password else None
        with self._lock:
            if login in self._leases:
                raise ValueError("Занятый аккаунт нельзя изменить.")
            if edit and login not in self._accounts:
                raise ValueError("Аккаунт уже удалён.")
            if not edit and login in self._accounts:
                raise ValueError("Этот логин уже есть в пуле.")
            if any(p == path and name != login for name, p in self._accounts.items()):
                raise ValueError("Этот maFile уже привязан к другому аккаунту.")
            with self._db:
                if edit:
                    self._db.execute(
                        "UPDATE accounts SET mafile=?, password_dpapi=COALESCE(?, password_dpapi) "
                        "WHERE login=?", (str(path), protected, login),
                    )
                else:
                    self._db.execute(
                        "INSERT INTO accounts VALUES (?, ?, ?)", (login, str(path), protected)
                    )
            self._accounts[login] = path

    def remove(self, login: str) -> None:
        login = login.strip().lower()
        with self._lock:
            if login in self._leases:
                raise ValueError("Занятый аккаунт нельзя удалить.")
            with self._db:
                self._db.execute("DELETE FROM accounts WHERE login=?", (login,))
            self._accounts.pop(login, None)

    def snapshot(self) -> list[AccountStatus]:
        with self._lock:
            accounts = self._accounts.copy()
            leases = self._leases.copy()
        rows = []
        for name, path in accounts.items():
            lease = leases.get(name)
            rows.append(AccountStatus(
                name, path, lease.owner if lease else None, lease is None and path.is_file()
            ))
        return rows

    def acquire(self, owner: str, *, login: str | None = None) -> AccountLease | None:
        """Без ожидания. Если свободных аккаунтов нет, возвращает None."""
        if not owner.strip():
            raise ValueError("Укажите название задачи.")
        if login is not None:
            login = login.strip().lower()
        with self._lock:
            for name, path in self._accounts.items():
                if login is not None and name != login:
                    continue
                if name not in self._leases and path.is_file():
                    lease = AccountLease(name, owner.strip())
                    self._leases[name] = lease
                    return lease
            return None

    def credentials(self, lease: AccountLease) -> tuple[str, Path]:
        with self._lock:
            if self._leases.get(lease.login) is not lease:
                raise ValueError("Нужна действующая бронь аккаунта.")
            protected, = self._db.execute(
                "SELECT password_dpapi FROM accounts WHERE login=?", (lease.login,)
            ).fetchone()
            path = self._accounts[lease.login]
        import win32crypt

        _, password = win32crypt.CryptUnprotectData(protected, None, None, None, 1)
        return password.decode("utf-8"), path

    def release(self, lease: AccountLease) -> None:
        with self._lock:
            if self._leases.get(lease.login) is not lease:
                raise ValueError("Аккаунт уже возвращён или занят другой задачей.")
            del self._leases[lease.login]

    @contextmanager
    def borrow(self, owner: str) -> Iterator[AccountLease | None]:
        lease = self.acquire(owner)
        try:
            yield lease
        finally:
            if lease is not None:
                self.release(lease)

    def close(self) -> None:
        with self._lock:
            self._db.close()
            self._accounts.clear()
