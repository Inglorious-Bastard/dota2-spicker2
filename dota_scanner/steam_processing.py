from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

from PySide6.QtCore import QObject, Signal

from dota_scanner.accounts import AccountLease, AccountPool
from dota_scanner.steamAccount import SteamAccount


class SteamProcessing(QObject):
    status_changed = Signal(str, str, str)  # login, SteamID64, status

    def __init__(self, account_pool: AccountPool) -> None:
        super().__init__()
        self._pool = account_pool
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="steam")
        self._lock = Lock()
        self._active: dict[str, Event] = {}
        self._closed = False
        self.statuses: dict[tuple[str, str], str] = {}

    def _update(self, login: str, target: str, status: str) -> None:
        with self._lock:
            self.statuses[login, target] = status
        self.status_changed.emit(login, target, status)

    def process(
        self, login: str, steam_id: str, avatar_path: str | Path, nickname: str,
        *, timeout: float = 20 * 60,
    ) -> Future[str]:
        """Резервирует выбранный аккаунт и запускает задачу без блокировки Qt."""

        target = str(steam_id).strip()
        base = 76561197960265728

        if not (len(target) == 17 and target.isascii() and target.isdigit()
                and base < int(target) < base + 2**32):
            raise ValueError("Укажите SteamID64 пользователя.")

        avatar = Path(avatar_path)
        if not avatar.is_file() or avatar.stat().st_size > 1048576:
            raise ValueError("Выберите файл аватара до 1 МБ.")

        if not nickname.strip() or timeout <= 0:
            raise ValueError("Укажите никнейм и положительное время ожидания.")

        with self._lock:
            if self._closed:
                raise RuntimeError("Обработка Steam остановлена.")

            lease = self._pool.acquire(f"Steam → {target}", login=login)
            if lease is None:
                raise ValueError("Аккаунт занят или недоступен.")

            stop = Event()
            self._active[lease.login] = stop
            try:
                future = self._executor.submit(
                    self._run, lease, target, avatar, nickname.strip(), stop, timeout
                )
            except Exception:
                del self._active[lease.login]
                self._pool.release(lease)
                raise
        def release_cancelled(task: Future[str]) -> None:
            if task.cancelled():
                self._finish(lease, target, "stopped")

        future.add_done_callback(release_cancelled)
        return future

    def _finish(self, lease: AccountLease, target: str, status: str) -> None:
        with self._lock:
            del self._active[lease.login]
            self._pool.release(lease)
            self.statuses[lease.login, target] = status
        self.status_changed.emit(lease.login, target, status)

    def is_active(self, login: str) -> bool:
        with self._lock:
            return login in self._active

    def _run(
        self, lease: AccountLease, target: str, avatar: Path, nickname: str,
        stop: Event, timeout: float,
    ) -> str:
        status = "failed"
        try:
            status = self._process(lease, target, avatar, nickname, stop, timeout)
            return status
        finally:
            self._finish(lease, target, status)

    def _process(
        self, lease: AccountLease, target: str, avatar: Path, nickname: str,
        stop: Event, timeout: float,
    ) -> str:
        def update(status: str) -> None:
            self._update(lease.login, target, status)

        stage = "login"
        try:
            if stop.is_set():
                return "stopped"
            update(stage)
            password, path = self._pool.credentials(lease)
            account = SteamAccount(lease.login, password, path)
            try:
                account.login()
                if int(account.client.steam_id) == int(target):
                    return "self"
                if stop.is_set():
                    return "stopped"
                stage = "avatar"
                update(stage)
                account.set_avatar(avatar)
                if stop.is_set():
                    return "stopped"
                stage = "nickname"
                update(stage)
                account.set_online()
                if stop.is_set():
                    return "stopped"
                account.set_nickname(nickname)
                if stop.is_set():
                    return "stopped"
                stage = "request"
                update(stage)
                return account.invite_and_wait(
                    target, stop.is_set, lambda: update("pending"), timeout
                )
            finally:
                account.logout()
        except Exception:
            # Ответы авторизации могут содержать секреты.
            return stage + "_error"

    def stop(self, login: str) -> None:
        with self._lock:
            if login in self._active:
                self._active[login].set()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            for stop in self._active.values():
                stop.set()
        self._executor.shutdown(wait=True, cancel_futures=True)