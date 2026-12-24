import json
import logging
import os
import re
import sys
import threading
import traceback
from datetime import datetime, timezone
from pathlib import Path


APP_LOG_MAX_BYTES = 1_000_000
APP_LOG_BACKUPS = 2
APP_LOG_NAMES = ("app.log", *(f"app.log.{index}" for index in range(1, APP_LOG_BACKUPS + 1)))
APP_LOG_LOCK = threading.RLock()
_PACKAGE = __name__.partition(".")[0]
_REDACTIONS = tuple(
    (re.compile(pattern, re.IGNORECASE), replacement)
    for pattern, replacement in (
        (r"\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", r"\1 [redacted]"),
        (r"\bsk-[A-Za-z0-9_*-]{8,}|\bAIza[0-9A-Za-z_*-]{20,}|\bya29\.[0-9A-Za-z._-]+", "[redacted]"),
        (r"""((?:api[_-]?key|token|secret|password|authorization)["']?\s*[:=]\s*["']?)(?!bearer |basic |\[redacted)[^\s"',&}]+""", r"\1[redacted]"),
        (r"""(://)[^/\s"'?#]+@""", r"\1[redacted]@"),
        (r"""(https?://[^\s"'<>?]+)\?[^\s"'<>]+""", r"\1?[redacted]"),
        (r"(\[[\d:.]+\s*-->\s*[\d:.]+\]).*", r"\1 [redacted]"),
    )
)


def log_path(root: Path) -> Path:
    return root / "logs" / "app.log"


def _write_row(path: Path, row: dict) -> None:
    data = (json.dumps(row, ensure_ascii=False, default=str) + "\n").encode("utf-8", errors="replace")
    with APP_LOG_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size and path.stat().st_size + len(data) > APP_LOG_MAX_BYTES:
                for index in range(APP_LOG_BACKUPS, 0, -1):
                    source = path.with_name(f"{path.name}.{index - 1}") if index > 1 else path
                    if source.exists():
                        os.replace(source, path.with_name(f"{path.name}.{index}"))
        except OSError:
            pass
        with path.open("ab") as handle:
            handle.write(data)


def append_app_log(root: Path, event: str, **fields: object) -> Path:
    path = log_path(root)
    try:
        _write_row(path, {"timestamp": datetime.now(timezone.utc).isoformat(), "event": event, **fields})
    except (OSError, TypeError, ValueError):
        pass
    return path


def _redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


class _AppLogHandler(logging.Handler):
    def __init__(self, path: Path):
        super().__init__(logging.WARNING)
        self.path = path

    def emit(self, record: logging.LogRecord) -> None:
        try:
            own = record.name == _PACKAGE or record.name.startswith(f"{_PACKAGE}.")
            if not own and record.levelno < logging.ERROR:
                return
            row = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": "log",
                "level": record.levelname,
                "logger": record.name,
                "message": _redact(record.getMessage()),
                "traceback": _redact("".join(traceback.format_exception(*record.exc_info))) if record.exc_info else "",
            }
            _write_row(self.path, row)
        except Exception:
            pass


def _log_uncaught(message: str, exc_info: tuple) -> None:
    if not issubclass(exc_info[0], (KeyboardInterrupt, SystemExit)):
        logging.getLogger(__name__).critical(message, exc_info=exc_info)


def configure_logging(root: Path) -> None:
    """Write warnings, errors and uncaught exceptions to the app log under root."""
    logger = logging.getLogger()
    path = log_path(root)
    for handler in logger.handlers:
        if isinstance(handler, _AppLogHandler):
            handler.path = path
            break
    else:
        logger.addHandler(_AppLogHandler(path))

    if not getattr(sys.excepthook, "_app_log_hook", False):
        previous_hook = sys.excepthook

        def excepthook(exc_type, exc_value, exc_traceback):
            _log_uncaught("Uncaught exception", (exc_type, exc_value, exc_traceback))
            previous_hook(exc_type, exc_value, exc_traceback)

        excepthook._app_log_hook = True
        sys.excepthook = excepthook

    if not getattr(threading.excepthook, "_app_log_hook", False):
        previous_thread_hook = threading.excepthook

        def thread_excepthook(args):
            name = args.thread.name if args.thread else "unknown"
            _log_uncaught(f"Uncaught exception in thread {name}", (args.exc_type, args.exc_value, args.exc_traceback))
            previous_thread_hook(args)

        thread_excepthook._app_log_hook = True
        threading.excepthook = thread_excepthook


def acquire_single_instance(name: str = "RealtimeAudioTranslator") -> object | None:
    """Hold a named Windows mutex for the life of the process; None when another instance holds it."""
    if sys.platform != "win32":
        return object()
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.CreateMutexW(None, False, name)
    error = ctypes.get_last_error()
    if handle and error != 183:  # ERROR_ALREADY_EXISTS
        return handle
    if handle:
        kernel32.CloseHandle(handle)
        return None
    # ERROR_ACCESS_DENIED means an elevated instance owns the mutex.
    return None if error == 5 else object()
