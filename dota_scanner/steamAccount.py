from __future__ import annotations

import base64
import inspect
import json
import logging
from collections.abc import Callable
from time import monotonic
from pathlib import Path
from urllib.parse import unquote

from requests import Session
from steam.client import SteamClient
from steam.client.user import SteamUser
from steam.enums import EFriendRelationship, EPersonaState, EResult
from steam.guard import generate_twofactor_code
from steam.steamid import SteamID
from steam.webauth import WebAuth


logger = logging.getLogger(__name__)


class SteamAccount:
    """Авторизация и действия от имени одного аккаунта Steam."""

    def __init__(
        self, username: str, password: str, mafile_path: str | Path | None = None
    ) -> None:
        self.username = username
        self._password = password
        self._shared_secret = self._read_shared_secret(mafile_path)
        self._last_guard_code: str | None = None

        self.web_auth: WebAuth | None = None
        self.session: Session | None = None
        self.client = SteamClient(protocol=SteamClient.PROTOCOL_WEBSOCKET)
        self._welcome_messages: dict[SteamID, str] = {}
        self._target: SteamID | None = None
        self._outcome: str | None = None

        self.client.friends.on("friend_add_result", self.on_add_result)
        self.client.friends.on("friend_new", self.on_friend_accepted)
        self.client.friends.on("friend_removed", self.on_friend_removed)
        self.client.on("chat_message", self.on_chat_message)

    @staticmethod
    def _read_shared_secret(mafile_path: str | Path | None) -> bytes | None:
        if mafile_path is None:
            return None

        with Path(mafile_path).open(encoding="utf-8") as file:
            data = json.load(file)
        secret = data.get("shared_secret")
        if not secret:
            raise ValueError(f"В maFile отсутствует shared_secret: {mafile_path}")
        return base64.b64decode(secret, validate=True)

    def get_fresh_2fa_code(self) -> str:
        if self._shared_secret is None:
            raise RuntimeError("Для генерации кода Steam Guard нужен maFile.")

        while True:
            code = generate_twofactor_code(self._shared_secret)
            if code != self._last_guard_code:
                self._last_guard_code = code
                return code
            self.client.sleep(1)

    @staticmethod
    def _get_cookie(session: Session, name: str) -> str | None:
        return (
            session.cookies.get(name, domain="steamcommunity.com")
            or session.cookies.get(name)
        )

    def login_web(self) -> Session:
        """Авторизуется через WebAuth и сохраняет веб-сессию для действий с профилем."""
        if self.session is not None:
            return self.session

        auth = WebAuth(self.username, self._password)
        try:
            if self._shared_secret is not None:
                code = self.get_fresh_2fa_code()
                login_params = inspect.signature(auth.login).parameters
                kwargs = {}
                if "password" in login_params:
                    kwargs["password"] = self._password
                for param_name in ("code", "twofactor_code", "guard_code", "auth_code"):
                    if param_name in login_params:
                        kwargs[param_name] = code
                        break
                session = auth.login(**kwargs)
            else:
                cli_params = inspect.signature(auth.cli_login).parameters
                kwargs = {"password": self._password} if "password" in cli_params else {}
                session = auth.cli_login(**kwargs)
        except Exception:
            auth.session.close()
            raise

        self.web_auth = auth
        self.session = session
        return session

    def _extract_access_token(self, session: Session) -> str | None:
        cookie = self._get_cookie(session, "steamLoginSecure")
        if not cookie:
            return None
        decoded = unquote(cookie)
        return decoded.split("||", 1)[1] if "||" in decoded else None

    def login(self) -> None:
        """Входит в SteamClient с токеном уже авторизованной веб-сессии."""
        if self.client.logged_on:
            return

        session = self.login_web()
        client_params = inspect.signature(self.client.login).parameters
        refresh_token = getattr(self.web_auth, "refresh_token", None)
        access_token = (
            getattr(self.web_auth, "access_token", None) or self._extract_access_token(session)
        )

        try:
            if "refresh_token" in client_params and refresh_token:
                result = self.client.login(username=self.username, refresh_token=refresh_token)
            elif "access_token" in client_params and (refresh_token or access_token):
                result = self.client.login(
                    username=self.username, access_token=refresh_token or access_token
                )
                if result != EResult.OK and refresh_token and access_token and refresh_token != access_token:
                    result = self.client.login(username=self.username, access_token=access_token)
            elif "code" in client_params and self._shared_secret is not None:
                result = self.client.login(
                    username=self.username, password=self._password, code=self.get_fresh_2fa_code()
                )
            elif hasattr(self.client, "cli_login"):
                result = self.client.cli_login(username=self.username)
            else:
                result = self.client.login(username=self.username, password=self._password)

            if result != EResult.OK:
                raise RuntimeError(f"Ошибка входа в SteamClient: {result.name}")
        except Exception:
            if self.client.connected:
                self.client.disconnect()
            raise

        logger.info("[%s] Успешный вход в Steam", self.username)

    def set_avatar(self, image_path: str | Path) -> None:
        image_path = Path(image_path)
        if not image_path.is_file():
            raise FileNotFoundError(f"Файл аватарки не найден: {image_path}")

        session = self.login_web()
        session_id = self._get_cookie(session, "sessionid")
        if not session_id:
            session.get("https://steamcommunity.com/", timeout=30).raise_for_status()
            session_id = self._get_cookie(session, "sessionid")
        if not session_id:
            raise RuntimeError("Не удалось получить sessionid Steam Community.")

        with image_path.open("rb") as image:
            response = session.post(
                "https://steamcommunity.com/actions/FileUploader",
                data={
                    "MAX_FILE_SIZE": "1048576",
                    "type": "player_avatar_image",
                    "sId": str(self.web_auth.steam_id.as_64),
                    "sessionid": session_id,
                    "doSub": "1",
                },
                files={"avatar": ("avatar.jpg", image, "image/jpeg")},
                timeout=30,
            )
        response.raise_for_status()
        logger.info("[%s] Аватарка успешно установлена", self.username)

    def _require_login(self) -> None:
        if not self.client.logged_on:
            raise RuntimeError("Сначала выполните login().")

    def set_online(self) -> None:
        self._require_login()
        self.client.change_status(persona_state=EPersonaState.Online)
        self.client.sleep(1)

    def set_nickname(self, nickname: str) -> None:
        self._require_login()
        self.client.change_status(player_name=nickname)
        self.client.sleep(1)
        logger.info("[%s] Никнейм изменён на %s", self.username, nickname)

    def _wait_for_friends(self) -> None:
        self._require_login()
        if not self.client.friends.ready:
            self.client.friends.wait_event("ready", timeout=10)
        if not self.client.friends.ready:
            raise RuntimeError("Не удалось загрузить список друзей Steam.")

    def is_friend(self, steam_id: str | int) -> bool:
        self._wait_for_friends()
        target = SteamID(steam_id)
        friends = self.client.friends
        return target in friends and friends[target].relationship == EFriendRelationship.Friend

    def send_friend_request(self, steam_id: str | int) -> None:
        self._require_login()
        self.client.friends.add(SteamID(steam_id))
        self.client.sleep(1)

    def invite_and_wait(
        self, steam_id: str, stopped: Callable[[], bool], pending: Callable[[], None],
        timeout: float,
    ) -> str:
        target = SteamID(steam_id)
        self._wait_for_friends()
        friends = self.client.friends
        relation = friends[target].relationship if target in friends else EFriendRelationship.NONE
        if relation == EFriendRelationship.Friend:
            return "already_friends"
        if relation == EFriendRelationship.RequestRecipient:
            return "incoming"
        if relation not in (EFriendRelationship.NONE, EFriendRelationship.RequestInitiator):
            return "unavailable"
        self._target, self._outcome = target, None
        try:
            if stopped():
                return "stopped"
            if relation == EFriendRelationship.NONE:
                self.send_friend_request(target)
            if self._outcome is None:
                pending()
            deadline = monotonic() + timeout
            while self._outcome is None:
                if stopped():
                    return "stopped"
                if not self.client.logged_on:
                    return "disconnected"
                if target in friends and friends[target].relationship == EFriendRelationship.Friend:
                    return "accepted"
                if monotonic() >= deadline:
                    return "timeout"
                self.client.sleep(0.5)
            return self._outcome
        finally:
            self._target = None

    def send_message(self, steam_id: str | int, message: str) -> None:
        self._require_login()
        user = self.client.get_user(SteamID(steam_id), fetch_persona_state=False)
        user.send_message(message)
        self.client.sleep(1)

    def invite_and_greet(self, steam_id: str | int, message: str) -> None:
        """Пишет другу сразу или отправляет сообщение после принятия заявки."""
        target = SteamID(steam_id)
        if self.is_friend(target):
            self.send_message(target, message)
            return

        self._welcome_messages[target] = message
        friends = self.client.friends
        if (
            target in friends
            and friends[target].relationship == EFriendRelationship.RequestInitiator
        ):
            return

        try:
            self.send_friend_request(target)
        except Exception:
            self._welcome_messages.pop(target, None)
            raise

    def on_add_result(self, result: EResult, steam_id: SteamID) -> None:
        logger.info("[%s] Результат заявки (%s): %s", self.username, steam_id, result.name)
        if result != EResult.OK:
            if self._target is not None and (not steam_id or steam_id == self._target):
                self._outcome = "failed"
            self._welcome_messages.pop(steam_id, None)

    def on_friend_accepted(self, user: SteamUser) -> None:
        if user.steam_id == self._target:
            self._outcome = "accepted"
        logger.info("[%s] Новый друг: %s (%s)", self.username, user.name, user.steam_id)
        message = self._welcome_messages.pop(user.steam_id, None)
        if message is not None:
            self.send_message(user.steam_id, message)

    def on_friend_removed(self, user: SteamUser) -> None:
        if user.steam_id == self._target:
            self._outcome = "removed"
        self._welcome_messages.pop(user.steam_id, None)
        logger.info(
            "[%s] Пользователь %s отклонил заявку или удалил из друзей", self.username, user.steam_id
        )

    def on_chat_message(self, user: SteamUser, message: str) -> None:
        logger.info("[%s] [%s]: %s", self.username, user.name, message)

    def run_forever(self) -> None:
        """Поддерживает обработку событий Steam до выхода или разрыва соединения."""
        self._require_login()
        try:
            while self.client.logged_on:
                self.client.sleep(1)
        finally:
            self.logout()

    def logout(self) -> None:
        try:
            self.client.logout()
            if self.client.connected:
                self.client.disconnect()
        finally:
            if self.session is not None:
                self.session.close()
            self.session = None
            self.web_auth = None
            self._welcome_messages.clear()
