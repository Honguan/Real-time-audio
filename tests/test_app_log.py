import json
import logging
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from realtime_audio_translator.app_log import acquire_single_instance, append_app_log, configure_logging, log_path
from realtime_audio_translator.config import clear_logs, log_files_to_clear


class AppLogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        root_logger = logging.getLogger()
        handlers = root_logger.handlers[:]
        hooks = sys.excepthook, threading.excepthook

        def restore():
            for handler in root_logger.handlers[:]:
                if handler not in handlers:
                    root_logger.removeHandler(handler)
                    handler.close()
            sys.excepthook, threading.excepthook = hooks

        self.addCleanup(restore)
        sys.excepthook = lambda *args: None
        threading.excepthook = lambda args: None
        configure_logging(self.root)

    def rows(self):
        path = log_path(self.root)
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_levels_depend_on_the_logger_owner(self):
        configure_logging(self.root)
        own = logging.getLogger("realtime_audio_translator.sample")
        other = logging.getLogger("thirdparty.sample")

        own.info("own info")
        own.warning("own warning")
        other.warning("other warning")
        other.error("other error")
        other.error("bad arguments %d", "x")

        self.assertEqual([row["message"] for row in self.rows()], ["own warning", "other error"])
        self.assertEqual(set(self.rows()[0]), {"timestamp", "event", "level", "logger", "message", "traceback"})
        self.assertEqual(self.rows()[0]["event"], "log")

    def test_uncaught_exceptions_are_logged_with_secrets_redacted(self):
        secret = "Authorization: Bearer abcdefgh12345678 api_key=hunter22 sk-proj-abcdefgh1234 https://example.test/v1?key=zzz999"
        try:
            raise RuntimeError(secret)
        except RuntimeError:
            sys.excepthook(*sys.exc_info())

        def fail():
            raise ValueError("thread failure")

        thread = threading.Thread(target=fail, name="worker")
        thread.start()
        thread.join()

        first, second = self.rows()
        self.assertIn("RuntimeError", first["traceback"])
        for leaked in ("abcdefgh12345678", "hunter22", "sk-proj-abcdefgh1234", "zzz999"):
            self.assertNotIn(leaked, json.dumps(first))
        self.assertIn("worker", second["message"])
        self.assertIn("thread failure", second["traceback"])

    def test_rotation_keeps_two_backups_and_clear_logs_removes_them(self):
        with patch("realtime_audio_translator.app_log.APP_LOG_MAX_BYTES", 200):
            for index in range(8):
                append_app_log(self.root, "start", index=index, padding="x" * 100)
                logging.getLogger("realtime_audio_translator.sample").warning("w%d", index)

        names = ["app.log", "app.log.1", "app.log.2"]
        self.assertEqual(sorted(path.name for path in (self.root / "logs").iterdir()), names)
        self.assertEqual([path.name for path in log_files_to_clear(self.root)], names)
        clear_logs(self.root)
        self.assertEqual(sorted(path.name for path in (self.root / "logs").iterdir()), ["app.log", "conversations"])

    def test_logging_never_raises_when_the_file_cannot_be_written(self):
        log_path(self.root).mkdir(parents=True)

        append_app_log(self.root, "start")
        logging.getLogger("realtime_audio_translator.sample").warning("lost")

    @unittest.skipUnless(sys.platform == "win32", "Windows named mutex")
    def test_second_instance_is_refused_until_the_first_releases(self):
        import ctypes
        from ctypes import wintypes

        close = ctypes.WinDLL("kernel32").CloseHandle
        close.argtypes = (wintypes.HANDLE,)
        name = f"RealtimeAudioTranslatorTest-{uuid.uuid4()}"

        first = acquire_single_instance(name)
        self.assertTrue(first)
        self.assertIsNone(acquire_single_instance(name))
        close(first)
        again = acquire_single_instance(name)
        self.assertTrue(again)
        close(again)


if __name__ == "__main__":
    unittest.main()
