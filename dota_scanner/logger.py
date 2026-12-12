from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading
import traceback
from typing import Any


class ScannerLogger:
    """Потокобезопасный логгер с записью в файл (с ротацией) и выводом в консоль."""

    def __init__(
        self,
        log_path: str | Path = "logs/scanner.log",
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 5,
        console_output: bool = True,
    ) -> None:
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

        logger_name = f"dota_scanner.{id(self)}"
        self._logger = logging.getLogger(logger_name)
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False

        formatter = logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        self._file_handler = RotatingFileHandler(
            filename=self.log_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        self._file_handler.setFormatter(formatter)
        self._logger.addHandler(self._file_handler)

        self._stream_handler: logging.Handler | None = None
        if console_output:
            self._stream_handler = logging.StreamHandler()
            self._stream_handler.setFormatter(formatter)
            self._logger.addHandler(self._stream_handler)

        self._hooks_installed = False

    def log(self, level: str, message: str) -> None:
        normalized = level.strip().upper()
        if normalized == "ERROR":
            self._logger.error(message)
        elif normalized in ("WARN", "WARNING"):
            self._logger.warning(message)
        else:
            self._logger.info(message)
        for handler in self._logger.handlers:
            try:
                handler.flush()
            except Exception:
                pass

    def log_exception(self, context: str, exc: BaseException | None = None) -> None:
        if exc is not None:
            tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            self.log("ERROR", f"{context}: {exc}\n{tb_text.rstrip()}")
        else:
            tb_text = traceback.format_exc()
            self.log("ERROR", f"{context}\n{tb_text.rstrip()}")

    def install_exception_hooks(self) -> None:
        if self._hooks_installed:
            return
        self._hooks_installed = True

        prev_sys_hook = sys.excepthook
        prev_thread_hook = getattr(threading, "excepthook", None)

        def _sys_hook(exc_type: type[BaseException], exc_val: BaseException, exc_tb: Any) -> None:
            if issubclass(exc_type, KeyboardInterrupt):
                prev_sys_hook(exc_type, exc_val, exc_tb)
                return
            tb_text = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
            self.log("ERROR", f"Неперехваченное исключение (main): {exc_val}\n{tb_text.rstrip()}")
            prev_sys_hook(exc_type, exc_val, exc_tb)

        def _thread_hook(args: Any) -> None:
            thread_name = getattr(getattr(args, "thread", None), "name", "unknown")
            tb_text = "".join(
                traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
            )
            self.log(
                "ERROR",
                f"Неперехваченное исключение в потоке '{thread_name}': {args.exc_value}\n{tb_text.rstrip()}",
            )
            if prev_thread_hook is not None:
                prev_thread_hook(args)

        sys.excepthook = _sys_hook
        if hasattr(threading, "excepthook"):
            threading.excepthook = _thread_hook

    def close(self) -> None:
        for handler in list(self._logger.handlers):
            handler.flush()
            handler.close()
            self._logger.removeHandler(handler)

