import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from realtime_audio_translator.smoke import run_smoke_test


class SmokeTests(unittest.TestCase):
    def test_packaged_entrypoint_uses_absolute_import(self):
        entrypoint = (Path(__file__).parents[1] / "realtime_audio_translator" / "__main__.py").read_text(encoding="utf-8")

        self.assertIn("from realtime_audio_translator.gui import main", entrypoint)
        self.assertIn("--smoke-test", entrypoint)

    def test_runtime_modules_import(self):
        from realtime_audio_translator import asr, audio, engine, gui, paths, runtime, tts

        self.assertTrue(hasattr(asr, "AudioTranscriber"))
        self.assertTrue(hasattr(audio, "list_audio_devices"))
        self.assertTrue(hasattr(engine, "RealtimeEngine"))
        self.assertTrue(hasattr(gui, "TranslatorApp"))
        self.assertTrue(hasattr(paths, "resource_root"))
        self.assertTrue(hasattr(runtime, "runtime_status"))
        self.assertTrue(hasattr(tts, "play_linear16"))

    def test_smoke_test_returns_machine_readable_success(self):
        with TemporaryDirectory() as tmp:
            result = run_smoke_test(Path(tmp), require_frozen=False)

        self.assertEqual(result["status"], "ok", result.get("error"))
        self.assertEqual(result["checks"], ["imports", "portaudio", "tk", "resources", "config", "bundle"])

    def _transcribe_smoke(self, model_class) -> dict:
        with TemporaryDirectory() as tmp, patch("realtime_audio_translator.asr.whisper_model_class", return_value=model_class), patch("os.environ", dict(os.environ)):
            return run_smoke_test(Path(tmp), require_frozen=False, model_dir=Path(tmp) / "faster-whisper-tiny")

    def test_speech_check_transcribes_with_the_resident_model(self):
        calls = []

        class Model:
            def __init__(self, *args, **kwargs):
                pass

            def transcribe(self, audio, **kwargs):
                calls.append(len(audio))
                return [], types.SimpleNamespace(language="en", language_probability=1.0)

        result = self._transcribe_smoke(Model)

        self.assertEqual(result["status"], "ok", result.get("error"))
        self.assertIn("transcribe", result["checks"])
        self.assertEqual(calls, [16000, 16000])

    def test_speech_check_fails_without_the_resident_model(self):
        def broken(*args, **kwargs):
            raise ValueError("cannot load")

        result = self._transcribe_smoke(broken)

        self.assertEqual(result["status"], "error")
        self.assertIn("cannot load", result["error"]["message"])

    def test_speech_check_fails_when_the_runtime_reaches_sys_path(self):
        class Model:
            def __init__(self, *args, **kwargs):
                sys.path.insert(0, str(Path(kwargs["download_root"]).parent / "_xxl_data"))

            def transcribe(self, audio, **kwargs):
                return [], types.SimpleNamespace(language="en", language_probability=1.0)

        with patch.object(sys, "path", list(sys.path)):
            result = self._transcribe_smoke(Model)

        self.assertEqual(result["status"], "error")
        self.assertIn("outside the bundle", result["error"]["message"])

    @unittest.skipUnless(importlib.util.find_spec("faster_whisper"), "faster_whisper is not installed")
    def test_bundled_speech_recognition_loads_without_pyav(self):
        from realtime_audio_translator.asr import whisper_model_class

        def swapped():
            return [name for name in sys.modules if name == "av" or name.split(".")[0] == "faster_whisper"]

        saved = {name: sys.modules.pop(name) for name in swapped()}
        sys.modules["av"] = None
        try:
            self.assertEqual(whisper_model_class().__name__, "WhisperModel")
        finally:
            for name in swapped():
                del sys.modules[name]
            sys.modules.update(saved)


if __name__ == "__main__":
    unittest.main()
