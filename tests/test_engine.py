import gc
import queue
import subprocess
import tempfile
import threading
import time
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch
from realtime_audio_translator.asr import TranscriptionResult
from realtime_audio_translator.config import DEFAULT_CONFIG, _has_reparse_point, clear_cache, clear_logs, ensure_app_dirs, ensure_glossary_file, load_config, log_files_to_clear, save_audio_devices, save_config
from realtime_audio_translator.audio import DeviceResolutionError, WorkerHealth, device_identity
from realtime_audio_translator.engine import RealtimeEngine, audio_devices_overlap, direction_label, drain_queue, overlay_text_from_config, safe_target_language, same_physical_output, trim_transcript_overlap
from realtime_audio_translator.providers import TextToSpeech, TranslationResult, Translator, build_google_translate_request, build_openai_translation_request, google_access_token
from tests.helpers import QueuedWorker, StaticTranscriber, StoppingTranslator, write_wav


class EngineTests(unittest.TestCase):
    def test_engine_rebinds_offline_registry_after_provider_and_model_path_changes(self):
        initial = DEFAULT_CONFIG.copy()
        initial["provider"] = "google"
        engine = RealtimeEngine(Path("."), initial, lambda speaker, mine: None, lambda status: None)
        pipeline = engine._pipeline("speaker")
        registries = []

        class Registry:
            def __init__(self, config):
                self.config = config
                registries.append(self)

        local = initial.copy()
        local.update({"provider": "local", "local_translate_url": "", "models_path": "models-a"})
        with patch("realtime_audio_translator.engine.OfflineTranslationRegistry", Registry):
            engine.update_config(local)
            registry = engine.offline_translation_registry
            moved = local.copy()
            moved["models_path"] = "models-b"
            engine.update_config(moved)

        self.assertIsNot(registries[1], registry)
        self.assertIs(pipeline.translator.offline_registry, registries[1])
        self.assertEqual(registries[1].config["models_path"], "models-b")

    def test_engine_preserves_running_config_when_offline_registry_update_fails(self):
        initial = DEFAULT_CONFIG.copy()
        initial["provider"] = "google"
        engine = RealtimeEngine(Path("."), initial, lambda speaker, mine: None, lambda status: None)
        pipeline = engine._pipeline("speaker")
        local = initial.copy()
        local.update({"provider": "local", "local_translate_url": "", "models_path": "broken"})

        with patch("realtime_audio_translator.engine.OfflineTranslationRegistry", side_effect=OSError("denied")):
            with self.assertRaisesRegex(OSError, "denied"):
                engine.update_config(local)

        self.assertIs(engine.config, initial)
        self.assertEqual(pipeline.config["provider"], "google")
        self.assertIsNone(engine.offline_translation_registry)

    def test_log_update_failure_preserves_config_pipeline_and_active_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG | {"provider": "google", "record_logs": True, "log_dir": tmp}
            engine = RealtimeEngine(Path("."), config, lambda *_args: None, lambda *_args: None)
            pipeline = engine._pipeline("speaker")
            old_log = engine.log
            candidate = config | {"log_dir": str(Path(tmp) / "denied"), "tts_rate": 5}
            try:
                with patch.object(engine, "_new_conversation_log", side_effect=OSError("denied")):
                    with self.assertRaisesRegex(OSError, "denied"):
                        engine.update_config(candidate)

                self.assertIs(engine.config, config)
                self.assertIs(engine.log, old_log)
                self.assertEqual(pipeline.config["tts_rate"], config["tts_rate"])
                self.assertFalse(old_log._closed)
                self.assertTrue(old_log._thread.is_alive())
                old_log.append("me", "zh", "en", "hello", "world", "google")
                self.assertTrue(old_log.close())
                self.assertIn("hello", old_log.jsonl_path.read_text(encoding="utf-8"))
            finally:
                old_log.close()

    def test_engine_updates_existing_pipeline_translation_cache_inputs(self):
        engine = RealtimeEngine(Path("."), DEFAULT_CONFIG.copy(), lambda speaker, mine: None, lambda status: None)
        pipeline = engine._pipeline("speaker")
        original = pipeline.translator._request_fingerprint("hello", "en", "zh")
        config = DEFAULT_CONFIG.copy()
        config.update({"translation_style": "formal", "speaker_tts_volume": 65})

        engine.update_config(config)

        self.assertNotEqual(pipeline.translator._request_fingerprint("hello", "en", "zh"), original)
        self.assertEqual(pipeline.config["tts_volume"], 65)

    def test_existing_provider_clients_follow_current_session_cancellation(self):
        engine = RealtimeEngine(Path("."), DEFAULT_CONFIG.copy(), lambda speaker, mine: None, lambda status: None)
        pipeline = engine._pipeline("me")
        current_cancel = threading.Event()
        current_output_cancel = threading.Event()
        engine._cancel = current_cancel
        engine._virtual_mic_cancel = current_output_cancel

        engine._pipeline("me")

        self.assertIs(pipeline.translator.http.cancel_event, current_cancel)
        self.assertIs(pipeline.tts.http.cancel_event, current_output_cancel)

    def test_tts_pipelines_use_independent_output_volumes(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"tts_volume": 35, "speaker_tts_volume": 70})
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        self.assertEqual(engine._pipeline("me").tts.config["tts_volume"], 35)
        self.assertEqual(engine._pipeline("speaker").tts.config["tts_volume"], 70)

    def test_transcript_overlap_removes_only_shared_boundary(self):
        self.assertEqual(trim_transcript_overlap("we cross the boundary", "the boundary without loss"), "without loss")
        self.assertEqual(trim_transcript_overlap("跨越邊界", "邊界不漏字"), "不漏字")
        self.assertEqual(trim_transcript_overlap("hello world", "new words"), "new words")

    def test_transcript_overlap_keeps_chance_repeats(self):
        for previous, current in (("我覺得很好", "好像下雨了"), ("what is it", "it was late"), ("Yes", "estimate")):
            with self.subTest(current=current):
                self.assertEqual(trim_transcript_overlap(previous, current), current)
        self.assertEqual(trim_transcript_overlap("cross the boundary", "boundary without loss"), "without loss")

    def test_engine_stops_running_when_its_only_capture_direction_fails(self):
        statuses = []
        engine = RealtimeEngine(Path("."), DEFAULT_CONFIG.copy(), lambda speaker, mine: None, statuses.append)
        engine.running = True
        engine._session = "health"
        engine._active_directions = {"me"}
        error = OSError("device removed")
        health = WorkerHealth("me", "failed", "audio_io_error", str(error), time.time(), 4, error)

        engine._capture_health_changed(health, "health")

        self.assertFalse(engine.running)
        self.assertTrue(engine._cancel.is_set())
        self.assertIs(engine.capture_health["me"].error, error)
        self.assertIn("麥克風擷取失敗 [audio_io_error]：device removed；請停止後重新啟動", statuses)

    def test_capture_thread_failure_is_wired_to_engine_health(self):
        import realtime_audio_translator.audio as audio_module
        import realtime_audio_translator.engine as engine_module

        statuses = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)
        engine.running = True
        engine._session = "health-thread"
        engine.transcriber = StaticTranscriber("hello")

        with patch.object(engine_module, "find_device", return_value=1), patch.object(audio_module, "audio_frame_stream", side_effect=RuntimeError("device removed")):
            self.assertTrue(engine._start_direction("me", "Microphone", False))
            for thread in engine.threads:
                thread.join(1)

        self.assertFalse(any(thread.is_alive() for thread in engine.threads))
        self.assertFalse(engine.running)
        self.assertEqual(engine.capture_health["me"].state, "failed")
        self.assertTrue(any("麥克風擷取失敗 [capture_fatal]：device removed" in status for status in statuses))

    def test_engine_keeps_healthy_direction_running_when_other_capture_fails(self):
        statuses = []
        engine = RealtimeEngine(Path("."), DEFAULT_CONFIG.copy(), lambda speaker, mine: None, statuses.append)
        engine.running = True
        engine._session = "health"
        engine._active_directions = {"speaker", "me"}
        engine.capture_health["speaker"] = WorkerHealth("speaker", "capturing")
        health = WorkerHealth("me", "failed", "portaudio_-9985", "device unavailable", time.time(), 4, OSError("device unavailable"))

        engine._capture_health_changed(health, "health")

        self.assertTrue(engine.running)
        self.assertFalse(engine._cancel.is_set())
        self.assertIn("麥克風擷取失敗 [portaudio_-9985]：device unavailable；請停止後重新啟動", statuses)

        engine.set_paused(False)
        engine.set_virtual_mic_muted(False)

        self.assertEqual(statuses[-2:], ["部分可用；麥克風擷取失敗；請停止後重新啟動"] * 2)

    def test_start_status_rechecks_capture_health_after_waiting_for_callback_lock(self):
        statuses = []
        engine = RealtimeEngine(Path("."), DEFAULT_CONFIG.copy(), lambda speaker, mine: None, statuses.append)
        engine.running = True
        engine._session = "health-race"
        engine._callback_lock.acquire()
        publish = threading.Thread(target=engine._publish_capture_status, args=("health-race",))
        try:
            publish.start()
            engine.capture_health["me"] = WorkerHealth("me", "failed")
        finally:
            engine._callback_lock.release()
        publish.join(1)

        self.assertFalse(publish.is_alive())
        self.assertEqual(statuses, ["部分可用；麥克風擷取失敗；請停止後重新啟動"])

    def test_engine_rejects_identical_fixed_languages_before_start(self):
        statuses = []
        config = DEFAULT_CONFIG.copy()
        config["source_language"] = "en"
        config["target_language"] = "en"
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)

        engine.start()

        self.assertFalse(engine.running)
        self.assertEqual(statuses, ["來源與目標語言不可相同"])

    def test_engine_uses_configured_log_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp) / "custom-logs"
            config = DEFAULT_CONFIG.copy()
            config["record_logs"] = True
            config["log_dir"] = str(log_dir)

            engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

            self.assertEqual(engine.log.jsonl_path.parent, log_dir)
            self.assertEqual(engine.log.content_mode, "both")
            self.assertTrue(engine.log.close())

    def test_engine_updates_async_log_policy_without_restarting(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG | {"provider": "google", "record_logs": False, "log_dir": tmp}
            engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
            enabled = config | {"record_logs": True, "conversation_log_content": "original", "conversation_log_retention_days": 3, "conversation_log_max_mb": 12}

            engine.update_config(enabled)

            log = engine.log
            self.assertIsNotNone(log)
            self.assertEqual(log.content_mode, "original")
            self.assertEqual(log.retention_days, 3)
            self.assertEqual(log.max_bytes, 12 * 1024 * 1024)

            engine.update_config(enabled | {"record_logs": False})

            self.assertIsNone(engine.log)
            self.assertEqual(engine.stop(join_timeout=1), "已停止")
            self.assertFalse(log._thread.is_alive())

    def test_stop_reports_log_write_failure_even_without_another_segment(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG | {"record_logs": True, "log_dir": tmp}
            statuses = []
            engine = RealtimeEngine(Path("."), config, lambda *args: None, statuses.append)
            try:
                with patch.object(engine.log, "_write", side_effect=OSError("disk full")):
                    engine.log.append("me", "zh", "en", "hello", "hello", "local")
                    message = engine.stop()
                self.assertFalse(engine.stop_pending)
                self.assertIn("對話紀錄寫入或清理失敗：disk full", message)
                self.assertEqual(statuses[-1], message)
                self.assertEqual(engine.stop(report_status=False), message)
            finally:
                engine.stop(report_status=False)

    def test_log_drops_survive_policy_change_and_stop_retries(self):
        from realtime_audio_translator.logbook import ConversationLog

        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG | {"provider": "google", "record_logs": True, "log_dir": tmp, "app_language": "en"}
            log = ConversationLog(Path(tmp), queue_size=1)
            entered, release = threading.Event(), threading.Event()
            with patch.object(RealtimeEngine, "_new_conversation_log", return_value=log):
                engine = RealtimeEngine(Path("."), config, lambda *args: None, lambda status: None)
            original_write = log._write

            def blocked_write(row):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test writer was not released")
                original_write(row)

            try:
                with patch.object(log, "_write", side_effect=blocked_write):
                    log.append("me", "zh", "en", "first", "one", "local")
                    self.assertTrue(entered.wait(2))
                    for text in ("second", "third", "fourth"):
                        log.append("me", "zh", "en", text, text, "local")
                    self.assertEqual(log.dropped_records, 2)
                    self.assertIn("2 records lost in total", engine._log_warning())
                    engine.update_config(config | {"record_logs": False})
                    self.assertIn("2 records lost in total", engine.stop(join_timeout=0))
                    self.assertTrue(engine.stop_pending)
                    release.set()
                    message = engine.stop()
                self.assertFalse(engine.stop_pending)
                self.assertEqual(engine._retired_logs, [])
                self.assertEqual(message, "Stopped; Conversation log queue full; 2 records lost in total")
                self.assertEqual(engine.stop(), message)
                self.assertEqual(len(log.jsonl_path.read_text(encoding="utf-8").splitlines()), 2)
            finally:
                release.set()
                engine.stop(report_status=False)

    def test_retired_log_error_survives_successful_policy_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG | {"provider": "google", "record_logs": True, "log_dir": tmp}
            engine = RealtimeEngine(Path("."), config, lambda *args: None, lambda status: None)
            try:
                with patch.object(engine.log, "_write", side_effect=OSError("read only")):
                    engine.log.append("me", "zh", "en", "hello", "hello", "local")
                    self.assertTrue(engine.log.close())
                engine.update_config(config | {"conversation_log_content": "original"})
                self.assertEqual(engine._retired_logs, [])
                self.assertIn("read only", engine._log_warning())
                self.assertIn("read only", engine.stop())
            finally:
                engine.stop(report_status=False)

    def test_stop_retries_retired_log_when_blocked_writer_prevents_close(self):
        from realtime_audio_translator.logbook import ConversationLog

        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG | {"provider": "google", "record_logs": True, "log_dir": tmp}
            old_log = ConversationLog(Path(tmp), queue_size=1)
            with patch.object(RealtimeEngine, "_new_conversation_log", return_value=old_log):
                engine = RealtimeEngine(Path("."), config, lambda *_args: None, lambda *_args: None)
            entered = threading.Event()
            release = threading.Event()
            original_write = old_log._write

            def blocked_write(row):
                entered.set()
                release.wait(10)
                original_write(row)

            try:
                with patch.object(old_log, "_write", side_effect=blocked_write):
                    old_log.append("me", "zh", "en", "first", "one", "google")
                    self.assertTrue(entered.wait(1))
                    old_log.append("me", "zh", "en", "second", "two", "google")
                    started = time.monotonic()
                    engine.update_config(config | {"record_logs": False})
                    update_seconds = time.monotonic() - started

                    self.assertEqual(engine.stop(join_timeout=0.01), "停止逾時：仍有 1 個背景工作")
                    self.assertTrue(engine.stop_pending)
                    self.assertLess(update_seconds, 0.2)
                    self.assertTrue(old_log._thread.is_alive())
                    self.assertIn(old_log, engine._retired_logs)
                    release.set()
                    self.assertEqual(engine.stop(join_timeout=1), "已停止")
                    self.assertFalse(engine.stop_pending)

                self.assertFalse(old_log._thread.is_alive())
                self.assertEqual(engine._retired_logs, [])
                records = old_log.jsonl_path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(records), 2)
                self.assertIn("first", records[0])
                self.assertIn("second", records[1])
            finally:
                release.set()
                old_log.close()

    def test_config_update_after_stop_does_not_create_untracked_writer(self):
        config = DEFAULT_CONFIG | {"provider": "google", "record_logs": False}
        engine = RealtimeEngine(Path("."), config, lambda *_args: None, lambda *_args: None)
        engine.stop()

        with patch.object(engine, "_new_conversation_log") as create_log:
            engine.update_config(config | {"record_logs": True})

        create_log.assert_not_called()
        self.assertIsNone(engine.log)

    def test_engine_reports_segment_latency(self):
        statuses = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False

        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append, state_root)
            wav = state_root / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = StaticTranscriber("hello")
            engine._pipeline("speaker").translator = StoppingTranslator(engine, "你好")
            worker = QueuedWorker(wav)
            now = time.perf_counter()
            worker.take_timing = lambda _wav: {
                "capture_started_at": time.time() - 2.0,
                "capture_completed_at": time.time() - 1.0,
                "enqueued_at": time.time() - 0.5,
                "_capture_started_perf": now - 2.0,
                "_capture_completed_perf": now - 1.0,
                "_enqueued_perf": now - 0.5,
            }
            engine._process_segments("speaker", worker)
            saved = load_config(state_root)
            for key in ("last_latency_seconds", "last_vad_seconds", "last_asr_latency_seconds", "last_translation_latency_seconds", "last_end_to_end_p50_seconds", "last_end_to_end_p95_seconds", "last_end_to_end_p99_seconds", "last_first_subtitle_p50_seconds", "last_first_subtitle_p95_seconds", "last_first_subtitle_p99_seconds", "last_real_time_factor", "last_cpu_percent"):
                self.assertIsInstance(saved[key], float)
            self.assertAlmostEqual(saved["last_capture_seconds"], 1.0, places=3)
            self.assertGreaterEqual(saved["last_queue_wait_seconds"], 0.5)
            self.assertGreaterEqual(saved["last_end_to_end_latency_seconds"], 2.0)
            self.assertLessEqual(saved["last_first_subtitle_p95_seconds"], 3.0)
            self.assertFalse(wav.exists())

        self.assertTrue(any(status.startswith("喇叭延遲 ") for status in statuses))

    def test_engine_logs_audio_ranges_relative_to_shared_session_timeline(self):
        recorded = []
        config = DEFAULT_CONFIG | {"record_logs": False, "tts_enabled": False}
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class Log:
            def append(self, *args, **kwargs):
                recorded.append(kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            worker = QueuedWorker(wav)
            worker.take_timing = lambda _wav: {
                "_capture_started_perf": 130.0,
                "_capture_completed_perf": 131.25,
            }
            engine.running = True
            engine._audio_timeline_started_perf = 100.0
            engine.transcriber = StaticTranscriber("hello")
            engine._pipeline("speaker").translator = StoppingTranslator(engine, "你好")
            engine.log = Log()

            engine._process_segments("speaker", worker)

        self.assertEqual(recorded[0]["audio_start_seconds"], 30.0)
        self.assertEqual(recorded[0]["audio_end_seconds"], 31.25)

    def test_engine_reports_bounded_queue_overload_metrics(self):
        statuses = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wavs = [root / f"clip-{index}.wav" for index in range(3)]
            for wav in wavs:
                write_wav(wav, 12000)
            worker = QueuedWorker(wavs[0])
            worker.queue = queue.Queue(maxsize=3)
            for wav in wavs:
                worker.queue.put_nowait(wav)
            worker.dropped_segments = 4
            worker.max_queue_depth = 3
            engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)
            engine.running = True
            engine.transcriber = StaticTranscriber("hello")
            engine._pipeline("speaker").translator = StoppingTranslator(engine, "你好")

            engine._process_segments("speaker", worker)

            self.assertEqual(engine.pipelines["speaker"].metrics["last_queue_depth"], 2)
            self.assertEqual(engine.pipelines["speaker"].metrics["last_dropped_segments"], 4)
            self.assertEqual(engine.config["last_max_queue_depth"], 3)
            self.assertTrue(any("處理落後，已略過 4 段；佇列 2/3" in status for status in statuses))
            self.assertFalse(wavs[0].exists())
            drain_queue(worker.queue)

    def test_engine_counts_provider_errors_and_rate_limits(self):
        config = DEFAULT_CONFIG.copy()
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class RateLimitError(RuntimeError):
            status_code = 429

        class Translator:
            def translate(self, *_args):
                engine.running = False
                raise RateLimitError("limited")

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = StaticTranscriber("hello")
            engine._pipeline("speaker").translator = Translator()
            engine._process_segments("speaker", QueuedWorker(wav))

        self.assertEqual(engine.config["last_provider_error_count"], 1)
        self.assertEqual(engine.config["last_rate_limit_count"], 1)

    def test_engine_aggregates_session_queue_metrics_across_directions(self):
        engine = RealtimeEngine(Path("."), DEFAULT_CONFIG.copy(), lambda speaker, mine: None, lambda status: None)

        engine._record_metrics("speaker", {"last_dropped_segments": 2, "last_max_queue_depth": 3}, {"last_dropped_segments", "last_max_queue_depth"})
        engine._record_metrics("me", {"last_dropped_segments": 4, "last_max_queue_depth": 2}, {"last_dropped_segments", "last_max_queue_depth"})

        self.assertEqual(engine.config["last_dropped_segments"], 6)
        self.assertEqual(engine.config["last_max_queue_depth"], 3)

    def test_engine_can_overlay_original_and_translation(self):
        overlays = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["show_original_text"] = True
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: overlays.append((speaker, mine)), lambda status: None)

        class Transcriber:
            def transcribe(self, wav, source_language):
                return TranscriptionResult("hello", "en")

        class Translator:
            def translate(self, text, source_language, target_language):
                engine.running = False
                return TranslationResult("你好")

        class Worker:
            maxsize = 3

            def __init__(self, wav):
                self.queue = self
                self.wav = wav

            def get(self, timeout):
                engine.running = False
                return self.wav

            def qsize(self):
                return 0

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = Transcriber()
            engine._pipeline("speaker").translator = Translator()
            engine._process_segments("speaker", Worker(wav))

        self.assertEqual(overlays[0][0], "en: hello\nzh: 你好")

    def test_engine_speaker_capture_uses_auto_language(self):
        languages = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class Transcriber:
            def transcribe(self, wav, source_language):
                languages.append(source_language)
                return TranscriptionResult("hello", source_language)

        class Translator:
            def translate(self, text, source_language, target_language):
                engine.running = False
                return TranslationResult("hi")

        class Worker:
            def __init__(self, wav):
                self.queue = queue.Queue()
                self.queue.put(wav)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = Transcriber()
            engine._pipeline("speaker").translator = Translator()
            engine._process_segments("speaker", Worker(wav))

        self.assertEqual(languages, ["auto"])

    def test_engine_uses_detected_language_when_source_is_auto(self):
        overlays = []
        calls = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["target_language"] = "auto"
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: overlays.append((speaker, mine)), lambda status: None)

        class Transcriber:
            last_language = "ja"

            def transcribe(self, wav, source_language):
                return TranscriptionResult("konnichiwa", "ja", 0.9)

        class Translator:
            def translate(self, text, source_language, target_language):
                calls.append((text, source_language, target_language))
                engine.running = False
                return TranslationResult("你好")

        class Worker:
            def __init__(self, wav):
                self.queue = queue.Queue()
                self.queue.put(wav)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = Transcriber()
            engine._pipeline("speaker").translator = Translator()
            engine._process_segments("speaker", Worker(wav))

        self.assertEqual(calls, [("konnichiwa", "ja", "zh")])
        self.assertEqual(overlays[0][0], "ja: konnichiwa\nzh: 你好")

    def test_overlay_text_can_toggle_original_and_translation(self):
        config = DEFAULT_CONFIG.copy()
        config["show_original_text"] = True
        config["show_translated_text"] = True
        self.assertEqual(overlay_text_from_config("source", "translated", "en", "zh", config), "en: source\nzh: translated")

        config["show_original_text"] = False
        self.assertEqual(overlay_text_from_config("source", "translated", "en", "zh", config), "zh: translated")

        config["show_original_text"] = True
        config["show_translated_text"] = False
        self.assertEqual(overlay_text_from_config("source", "translated", "en", "zh", config), "en: source")

        config["show_language_labels"] = False
        self.assertEqual(overlay_text_from_config("source", "translated", "en", "zh", config), "source")

    def test_engine_shows_original_when_translation_fails(self):
        overlays = []
        statuses = []
        spoken = []
        logged = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["source_language"] = "en"
        config["target_language"] = "zh"
        config["virtual_mic_enabled"] = True
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: overlays.append((speaker, mine)), statuses.append)

        class Transcriber:
            def transcribe(self, wav, source_language):
                return TranscriptionResult("hello", source_language)

        class Translator:
            def translate(self, text, source_language, target_language):
                engine.running = False
                raise RuntimeError("找不到 en→zh 的本機翻譯模型")

        class TTS:
            def speak_local(self, text, device, target_language=""):
                spoken.append((text, device))

        class Log:
            def append(self, *args, **kwargs):
                logged.append((args, kwargs))

        class Worker:
            def __init__(self, wav):
                self.queue = queue.Queue()
                self.queue.put(wav)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = Transcriber()
            engine._pipeline("me").translator = Translator()
            engine._pipeline("me").tts = TTS()
            engine.log = Log()
            engine._process_segments("me", Worker(wav))

        self.assertEqual(overlays[0][1], "en: hello")
        self.assertIn("麥克風：翻譯失敗：找不到 en→zh 的本機翻譯模型", statuses)
        self.assertEqual(spoken, [])
        self.assertEqual(logged, [])

    def test_engine_records_empty_translation_for_diagnostics(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = StaticTranscriber("hello")
            engine._pipeline("speaker").translator = StoppingTranslator(engine, "")
            engine._process_segments("speaker", QueuedWorker(wav))

        self.assertTrue(engine.config["last_translation_empty"])

    def test_engine_remembers_last_translation_for_glossary_fix(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = StaticTranscriber("push mid")
            engine._pipeline("me").translator = StoppingTranslator(engine, "推中")
            engine._process_segments("me", QueuedWorker(wav))

        self.assertEqual(engine.config["last_source_text"], "push mid")
        self.assertEqual(engine.config["last_translated_text"], "推中")

    def test_engine_reports_quality_status_after_successful_segment(self):
        statuses = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = StaticTranscriber("hello", last_language="en", last_language_probability=0.92)
            engine._pipeline("speaker").translator = StoppingTranslator(engine, "你好")
            engine._process_segments("speaker", QueuedWorker(wav))

        self.assertIn("喇叭延遲", statuses[-1])
        self.assertIn("本機免費模式", statuses[-1])
        self.assertIn("翻譯服務 本機", statuses[-1])
        self.assertIn("延遲", statuses[-1])

    def test_engine_records_translation_quality_signal_and_heuristic_for_diagnostics(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = StaticTranscriber("hello")
            engine._pipeline("me").translator = StoppingTranslator(
                engine,
                "你好",
                last_quality_signal=0.3,
                last_heuristic_warning="供應商測試訊號",
            )
            engine._process_segments("me", QueuedWorker(wav))

        self.assertEqual(engine.config["last_provider_quality_signal"], 0.3)
        self.assertEqual(engine.config["last_translation_heuristic_warning"], "供應商測試訊號")

    def test_engine_records_asr_model_score_for_diagnostics(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = StaticTranscriber("hello", last_model_score=-0.4)
            engine._pipeline("me").translator = StoppingTranslator(engine, "你好")
            engine._process_segments("me", QueuedWorker(wav))

        self.assertEqual(engine.config["last_asr_model_score"], -0.4)

    def test_engine_clears_stale_quality_state_after_empty_asr_result(self):
        config = DEFAULT_CONFIG.copy()
        config.update({
            "last_asr_model_score": -0.4,
            "last_provider_quality_signal": 0.8,
            "last_translation_heuristic_warning": "舊提示",
        })
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class EmptyTranscriber:
            def transcribe(self, wav, source_language):
                engine.running = False
                return TranscriptionResult("", source_language)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = EmptyTranscriber()
            engine._process_segments("me", QueuedWorker(wav))

        self.assertIsNone(engine.config["last_asr_model_score"])
        self.assertIsNone(engine.config["last_provider_quality_signal"])
        self.assertIsNone(engine.config["last_translation_heuristic_warning"])

    def test_engine_records_language_model_score_for_diagnostics(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["source_language"] = "auto"
        config["target_language"] = "zh"
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = StaticTranscriber("hello", last_language="en", last_language_probability=0.42)
            engine._pipeline("me").translator = StoppingTranslator(engine, "你好")
            engine._process_segments("me", QueuedWorker(wav))

        self.assertEqual(engine.config["last_detected_language"], "en")
        self.assertEqual(engine.config["last_language_model_score"], 0.42)

    def test_engine_records_speech_speed_for_auto_tuning(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["segment_seconds"] = 2.0
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = StaticTranscriber("push mid now")
            engine._pipeline("me").translator = StoppingTranslator(engine, "推中")
            engine._process_segments("me", QueuedWorker(wav))

        self.assertEqual(engine.config["last_speech_units_per_second"], 1.5)

    def test_engine_uses_openai_tts_provider_for_mic_output(self):
        import realtime_audio_translator.engine as engine_module

        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["tts_provider"] = "openai"
        config["virtual_mic_enabled"] = True
        played = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class Transcriber:
            def transcribe(self, wav, source_language):
                return TranscriptionResult("hello", source_language)

        class Translator:
            def translate(self, text, source_language, target_language):
                engine.running = False
                return TranslationResult("hi")

        class TTS:
            def synthesize_google_linear16(self, text, language_code):
                raise AssertionError("google tts should not be used")

            def synthesize_openai_linear16(self, text):
                return b"\0\0"

        class Worker:
            def __init__(self, wav):
                self.queue = queue.Queue()
                self.queue.put(wav)

        original_play = engine_module.play_linear16
        engine_module.play_linear16 = lambda audio, device, **kwargs: played.append((audio, device))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                wav = Path(tmp) / "clip.wav"
                write_wav(wav, 12000)
                engine.running = True
                engine.transcriber = Transcriber()
                engine._pipeline("me").translator = Translator()
                engine._pipeline("me").tts = TTS()
                engine._process_segments("me", Worker(wav))
        finally:
            engine_module.play_linear16 = original_play

        self.assertEqual(played, [(b"\0\0", "")])
        self.assertIsInstance(engine.config["last_tts_synthesis_seconds"], float)
        self.assertIsInstance(engine.config["last_tts_playback_seconds"], float)

    def test_engine_uses_local_tts_provider_for_mic_output(self):
        import realtime_audio_translator.engine as engine_module

        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["tts_provider"] = "local"
        config["virtual_mic_enabled"] = True
        spoken = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class Transcriber:
            def transcribe(self, wav, source_language):
                return TranscriptionResult("hello", source_language)

        class Translator:
            def translate(self, text, source_language, target_language):
                engine.running = False
                return TranslationResult("hi")

        class TTS:
            def speak_local(self, text, device, target_language=""):
                spoken.append((text, device))

            def synthesize_google_linear16(self, text, language_code):
                raise AssertionError("cloud tts should not be used")

            def synthesize_openai_linear16(self, text):
                raise AssertionError("cloud tts should not be used")

        class Worker:
            def __init__(self, wav):
                self.queue = queue.Queue()
                self.queue.put(wav)

        original_play = engine_module.play_linear16
        engine_module.play_linear16 = lambda audio, device, **kwargs: (_ for _ in ()).throw(AssertionError("pcm playback should not be used"))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                wav = Path(tmp) / "clip.wav"
                write_wav(wav, 12000)
                engine.running = True
                engine.transcriber = Transcriber()
                engine._pipeline("me").translator = Translator()
                engine._pipeline("me").tts = TTS()
                engine._process_segments("me", Worker(wav))
        finally:
            engine_module.play_linear16 = original_play

        self.assertEqual(spoken, [("hi", "")])
        self.assertEqual(engine.config["last_tts_synthesis_seconds"], 0.0)
        self.assertIsInstance(engine.config["last_tts_playback_seconds"], float)

    def test_engine_can_speak_speaker_translation_to_listener_output(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["tts_provider"] = "local"
        config["speaker_tts_enabled"] = True
        config["speaker_tts_output_device"] = ""
        spoken = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class Transcriber:
            last_language = "en"

            def transcribe(self, wav, source_language):
                return TranscriptionResult("hello", source_language)

        class Translator:
            def translate(self, text, source_language, target_language):
                engine.running = False
                return TranslationResult("你好")

        class TTS:
            def speak_local(self, text, device, target_language=""):
                spoken.append((text, device))

        class Worker:
            def __init__(self, wav):
                self.queue = queue.Queue()
                self.queue.put(wav)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = Transcriber()
            engine._pipeline("speaker").translator = Translator()
            engine._pipeline("speaker").tts = TTS()
            engine._process_segments("speaker", Worker(wav))

        self.assertEqual(spoken, [("你好", "")])

    def test_engine_requires_virtual_mic_enabled_for_tts_output(self):
        import realtime_audio_translator.engine as engine_module

        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["tts_enabled"] = True
        config["tts_provider"] = "openai"
        config["virtual_mic_enabled"] = False
        played = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class Transcriber:
            def transcribe(self, wav, source_language):
                return TranscriptionResult("hello", source_language)

        class Translator:
            def translate(self, text, source_language, target_language):
                engine.running = False
                return TranslationResult("hi")

        class TTS:
            def synthesize_google_linear16(self, text, language_code):
                return b"\0\0"

            def synthesize_openai_linear16(self, text):
                return b"\0\0"

        class Worker:
            def __init__(self, wav):
                self.queue = queue.Queue()
                self.queue.put(wav)

        original_play = engine_module.play_linear16
        engine_module.play_linear16 = lambda audio, device, **kwargs: played.append((audio, device))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                wav = Path(tmp) / "clip.wav"
                write_wav(wav, 12000)
                engine.running = True
                engine.transcriber = Transcriber()
                engine._pipeline("me").translator = Translator()
                engine._pipeline("me").tts = TTS()
                engine._process_segments("me", Worker(wav))
        finally:
            engine_module.play_linear16 = original_play

        self.assertEqual(played, [])

    def test_engine_can_start_virtual_mic_muted_for_push_to_talk_mode(self):
        config = DEFAULT_CONFIG.copy()
        config["start_virtual_mic_muted"] = True

        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        self.assertTrue(engine.virtual_mic_muted)
        self.assertFalse(engine.speaker_translation_muted)

    def test_engine_records_tts_failure_for_diagnostics(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["tts_provider"] = "local"
        config["virtual_mic_enabled"] = True
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class Transcriber:
            def transcribe(self, wav, source_language):
                return TranscriptionResult("hello", source_language)

        class Translator:
            def translate(self, text, source_language, target_language):
                engine.running = False
                return TranslationResult("hi")

        class TTS:
            def speak_local(self, text, device, target_language=""):
                raise RuntimeError("no audio")

        class Worker:
            def __init__(self, wav):
                self.queue = queue.Queue()
                self.queue.put(wav)

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = Transcriber()
            engine._pipeline("me").translator = Translator()
            engine._pipeline("me").tts = TTS()
            engine._process_segments("me", Worker(wav))

        self.assertTrue(engine.config["last_tts_failed"])

    def test_engine_records_tts_latency_for_diagnostics(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["tts_provider"] = "local"
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class TTS:
            def speak_local(self, text, device, target_language=""):
                pass

        engine._pipeline("me").tts = TTS()
        with patch("realtime_audio_translator.engine.time.perf_counter", side_effect=[1.0, 1.0, 1.01, 1.01, 1.01]):
            engine._speak_translation("me", "hi", "en", "", None, {}, threading.Event())

        self.assertAlmostEqual(engine.config["last_tts_latency_seconds"], 0.01)

    def test_tts_playback_does_not_block_subsequent_subtitles(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"record_logs": False, "tts_provider": "local", "speaker_tts_enabled": True})
        second_subtitle = threading.Event()
        tts_started = threading.Event()
        overlays = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: (overlays.append(speaker), second_subtitle.set() if len(overlays) == 2 else None), lambda status: None)

        class TTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                tts_started.set()
                cancel_event.wait(2)
                return {}

        class Translator:
            def __init__(self, worker):
                self.worker = worker
                self.count = 0

            def translate(self, text, source_language, target_language):
                self.count += 1
                if self.count == 2:
                    self.worker._stopped = True
                return TranslationResult(f"translated-{self.count}")

        class Worker:
            def __init__(self, wavs):
                self.queue = queue.Queue()
                for wav in wavs:
                    self.queue.put(wav)
                self._stopped = False

        with tempfile.TemporaryDirectory() as tmp:
            wavs = [Path(tmp) / f"clip-{index}.wav" for index in range(2)]
            for wav in wavs:
                write_wav(wav, 12000)
            worker = Worker(wavs)
            engine.running = True
            engine._session = "tts-session"
            engine.transcriber = StaticTranscriber("hello")
            engine._pipeline("speaker").translator = Translator(worker)
            engine._pipeline("speaker").tts = TTS()
            process = threading.Thread(target=engine._process_segments, args=("speaker", worker, "tts-session"))
            process.start()

            self.assertTrue(tts_started.wait(1))
            self.assertTrue(second_subtitle.wait(1))
            engine.stop()
            process.join(1)

        self.assertEqual(len(overlays), 2)
        self.assertFalse(process.is_alive())

    def test_tts_uses_independent_workers_for_different_outputs(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"record_logs": False, "tts_provider": "local"})
        started = {"speaker": threading.Event(), "me": threading.Event()}
        release = threading.Event()
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        engine.running = True
        engine._session = "tts-session"

        class TTS:
            def __init__(self, direction):
                self.direction = direction

            def speak_local(self, text, device, cancel_event, target_language=""):
                started[self.direction].set()
                release.wait(2)
                return {}

        engine._pipeline("speaker").tts = TTS("speaker")
        engine._pipeline("me").tts = TTS("me")
        engine._enqueue_tts("speaker", "one", "zh", "output-a", "tts-session", {})
        engine._enqueue_tts("me", "two", "en", "output-b", "tts-session", {})

        self.assertTrue(started["speaker"].wait(1))
        self.assertTrue(started["me"].wait(1))
        release.set()
        engine.stop()

    def test_tts_queue_keeps_three_waiting_translations_and_reports_dropped_ones(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"record_logs": False, "tts_provider": "local"})
        started = threading.Event()
        release = threading.Event()
        spoken = []
        statuses = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)
        engine.running = True
        engine._session = "tts-session"

        class TTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                spoken.append(text)
                if text == "active":
                    started.set()
                    release.wait(2)
                return {"last_tts_synthesis_seconds": 0.1, "last_tts_playback_seconds": 0.2}

        engine._pipeline("me").tts = engine._pipeline("speaker").tts = TTS()
        engine._enqueue_tts("me", "active", "en", "output", "tts-session", {})
        self.assertTrue(started.wait(1))
        engine._enqueue_tts("me", "stale", "en", "output", "tts-session", {})
        for text in ("one", "two", "three"):
            engine._enqueue_tts("speaker", text, "zh", "output", "tts-session", {})
        self.assertEqual(engine.config["last_tts_queue_depth"], 3)
        self.assertEqual(statuses, ["麥克風：語音播放落後，已略過 1 句"])
        release.set()
        deadline = time.monotonic() + 1
        while spoken != ["active", "one", "two", "three"] and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertEqual(spoken, ["active", "one", "two", "three"])
        self.assertEqual(engine.config["last_tts_synthesis_seconds"], 0.1)
        self.assertEqual(engine.config["last_tts_playback_seconds"], 0.2)
        engine.stop()

    def test_mute_cancels_active_and_queued_tts(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"record_logs": False, "tts_provider": "local"})
        started = threading.Event()
        cancelled = threading.Event()
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        engine.running = True
        engine._session = "tts-session"

        class TTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                started.set()
                cancel_event.wait(2)
                if cancel_event.is_set():
                    cancelled.set()
                return {}

        engine._pipeline("me").tts = TTS()
        engine._enqueue_tts("me", "active", "en", "output", "tts-session", {})
        self.assertTrue(started.wait(1))
        engine._enqueue_tts("me", "queued", "en", "output", "tts-session", {})

        engine.set_virtual_mic_muted(True)

        self.assertTrue(cancelled.wait(1))
        self.assertEqual(engine.config["last_tts_queue_depth"], 0)
        engine.stop()

    def test_virtual_mic_mute_does_not_cancel_speaker_translation(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"record_logs": False, "tts_provider": "local"})
        started = threading.Event()
        release = threading.Event()
        cancelled = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        engine.running = True
        engine._session = "tts-session"

        class TTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                started.set()
                while not release.wait(0.01):
                    if cancel_event.is_set():
                        cancelled.append(True)
                        return {}
                return {}

        engine._pipeline("speaker").tts = TTS()
        engine._enqueue_tts("speaker", "local", "zh", "speaker-output", "tts-session", {})
        self.assertTrue(started.wait(1))

        engine.set_virtual_mic_muted(True)

        self.assertTrue(engine.virtual_mic_muted)
        self.assertFalse(engine.speaker_translation_muted)
        self.assertFalse(engine._speaker_translation_cancel.is_set())
        self.assertEqual(cancelled, [])
        release.set()
        engine.stop()

    def test_speaker_translation_mute_does_not_mute_virtual_mic(self):
        engine = RealtimeEngine(Path("."), DEFAULT_CONFIG.copy(), lambda speaker, mine: None, lambda status: None)

        engine.set_speaker_translation_muted(True)

        self.assertTrue(engine.speaker_translation_muted)
        self.assertFalse(engine.virtual_mic_muted)
        self.assertTrue(engine._speaker_translation_cancel.is_set())
        self.assertFalse(engine._virtual_mic_cancel.is_set())

    def test_muting_virtual_mic_preserves_speaker_task_on_shared_output(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"record_logs": False, "tts_provider": "local"})
        mic_started = threading.Event()
        speaker_spoken = threading.Event()
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        engine.running = True
        engine._session = "tts-session"

        class MicTTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                mic_started.set()
                cancel_event.wait(2)
                return {}

        class SpeakerTTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                speaker_spoken.set()
                return {}

        engine._pipeline("me").tts = MicTTS()
        engine._pipeline("speaker").tts = SpeakerTTS()
        engine._enqueue_tts("me", "external", "en", "shared-output", "tts-session", {})
        self.assertTrue(mic_started.wait(1))
        engine._enqueue_tts("speaker", "local", "zh", "shared-output", "tts-session", {})

        engine.set_virtual_mic_muted(True)

        self.assertTrue(speaker_spoken.wait(1))
        self.assertEqual(engine.config["last_tts_queue_depth"], 0)
        engine.stop()

    def test_muting_speaker_preserves_virtual_mic_task_on_shared_output(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"record_logs": False, "tts_provider": "local"})
        speaker_started = threading.Event()
        mic_spoken = threading.Event()
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        engine.running = True
        engine._session = "tts-session"

        class SpeakerTTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                speaker_started.set()
                cancel_event.wait(2)
                return {}

        class MicTTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                mic_spoken.set()
                return {}

        engine._pipeline("speaker").tts = SpeakerTTS()
        engine._pipeline("me").tts = MicTTS()
        engine._enqueue_tts("speaker", "local", "zh", "shared-output", "tts-session", {})
        self.assertTrue(speaker_started.wait(1))
        engine._enqueue_tts("me", "external", "en", "shared-output", "tts-session", {})

        engine.set_speaker_translation_muted(True)

        self.assertTrue(mic_spoken.wait(1))
        self.assertEqual(engine.config["last_tts_queue_depth"], 0)
        engine.stop()

    def test_muted_channel_rejects_direct_tts_call(self):
        engine = RealtimeEngine(Path("."), DEFAULT_CONFIG.copy(), lambda speaker, mine: None, lambda status: None)
        spoken = []

        class TTS:
            def speak_local(self, text, device, target_language=""):
                spoken.append(text)

        engine._pipeline("me").tts = TTS()
        engine.set_virtual_mic_muted(True)

        engine._enqueue_tts("me", "blocked", "en", "", None, {})

        self.assertEqual(spoken, [])

    def test_repeated_virtual_mic_unmute_keeps_active_tts_cancellable(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"record_logs": False, "tts_provider": "local"})
        started = threading.Event()
        cancelled = threading.Event()
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        engine.running = True
        engine._session = "tts-session"

        class TTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                started.set()
                cancel_event.wait(2)
                if cancel_event.is_set():
                    cancelled.set()
                return {}

        engine._pipeline("me").tts = TTS()
        engine._enqueue_tts("me", "active", "en", "output", "tts-session", {})
        self.assertTrue(started.wait(1))

        engine.set_virtual_mic_muted(False)
        message = engine.stop(join_timeout=1)

        self.assertTrue(cancelled.wait(1))
        self.assertEqual(message, "已停止")

    def test_stop_does_not_wait_for_blocked_cloud_synthesis(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"record_logs": False, "tts_provider": "openai"})
        started = threading.Event()
        release = threading.Event()
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        engine.running = True
        engine._session = "tts-session"

        class TTS:
            def synthesize_openai_linear16(self, text):
                started.set()
                release.wait(2)
                return b"\0\0"

        engine._pipeline("me").tts = TTS()
        engine._enqueue_tts("me", "active", "en", "output", "tts-session", {})
        self.assertTrue(started.wait(1))
        before = time.monotonic()

        message = engine.stop(join_timeout=1)
        elapsed = time.monotonic() - before
        release.set()

        self.assertEqual(message, "已停止")
        self.assertLess(elapsed, 0.5)

    def test_cancelled_cloud_synthesis_does_not_start_request(self):
        cancel = threading.Event()
        cancel.set()
        called = []

        result = RealtimeEngine._cancellable_tts_synthesis(lambda: called.append(True) or b"audio", cancel)

        self.assertIsNone(result)
        self.assertEqual(called, [])

    def test_tts_queue_groups_aliases_of_the_same_output_device(self):
        import realtime_audio_translator.engine as engine_module

        config = DEFAULT_CONFIG.copy()
        config.update({"record_logs": False, "tts_provider": "local"})
        started = threading.Event()
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        engine.running = True
        engine._session = "tts-session"

        class TTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                started.set()
                cancel_event.wait(2)
                return {}

        engine._pipeline("me").tts = TTS()
        with patch.object(engine_module, "find_device", return_value=7):
            engine._enqueue_tts("me", "default", "en", "", "tts-session", {})
            self.assertTrue(started.wait(1))
            engine._enqueue_tts("me", "named", "en", "saved-device", "tts-session", {})

        self.assertEqual(list(engine._tts_queues), ["device:7"])
        engine.stop()

    def test_engine_can_disable_tts_output(self):
        import realtime_audio_translator.engine as engine_module

        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["tts_enabled"] = False
        played = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class Transcriber:
            def transcribe(self, wav, source_language):
                return TranscriptionResult("hello", source_language)

        class Translator:
            def translate(self, text, source_language, target_language):
                engine.running = False
                return TranslationResult("hi")

        class TTS:
            def synthesize_google_linear16(self, text, language_code):
                return b"\0\0"

            def synthesize_openai_linear16(self, text):
                return b"\0\0"

        class Worker:
            def __init__(self, wav):
                self.queue = queue.Queue()
                self.queue.put(wav)

        original_play = engine_module.play_linear16
        engine_module.play_linear16 = lambda audio, device, **kwargs: played.append((audio, device))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                wav = Path(tmp) / "clip.wav"
                write_wav(wav, 12000)
                engine.running = True
                engine.transcriber = Transcriber()
                engine._pipeline("me").translator = Translator()
                engine._pipeline("me").tts = TTS()
                engine._process_segments("me", Worker(wav))
        finally:
            engine_module.play_linear16 = original_play

        self.assertEqual(played, [])

    def test_engine_skips_disabled_audio_source(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["speaker_enabled"] = False
        transcribed = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        class Transcriber:
            def transcribe(self, wav, source_language):
                transcribed.append(wav)
                engine.running = False
                return TranscriptionResult("hello", source_language)

        class Worker:
            def __init__(self, wav):
                self.queue = self
                self.wav = wav

            def get(self, timeout):
                engine.running = False
                return self.wav

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.running = True
            engine.transcriber = Transcriber()
            engine._process_segments("speaker", Worker(wav))

        self.assertEqual(transcribed, [])

    def test_engine_start_ignores_disabled_capture_sources(self):
        import realtime_audio_translator.engine as engine_module

        statuses = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["speaker_enabled"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)
        started = []

        original_transcriber = engine_module.AudioTranscriber
        engine_module.AudioTranscriber = lambda *args, **kwargs: object()
        engine._start_direction = lambda direction, device_hint, loopback: started.append(direction) or True
        try:
            engine.start()
        finally:
            engine_module.AudioTranscriber = original_transcriber

        self.assertEqual(started, ["me"])

    def test_engine_start_skips_speaker_capture_matching_tts_output(self):
        import realtime_audio_translator.engine as engine_module

        statuses = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        identity = device_identity({
            "index": 1,
            "name": "CABLE Input",
            "hostapi": "Windows WASAPI",
            "input_channels": 0,
            "output_channels": 2,
            "default_samplerate": 48000,
        })
        config["speaker_device"] = identity
        config["tts_output_device"] = identity
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)
        started = []

        original_transcriber = engine_module.AudioTranscriber
        engine_module.AudioTranscriber = lambda *args, **kwargs: object()
        engine._start_direction = lambda direction, device_hint, loopback: started.append(direction) or True
        try:
            engine.start()
        finally:
            engine_module.AudioTranscriber = original_transcriber

        self.assertEqual(started, ["me"])
        self.assertEqual(statuses[-1], "執行中；喇叭擷取已略過：和 TTS 輸出相同")

    def test_engine_start_skips_microphone_capture_matching_virtual_mic_output(self):
        import realtime_audio_translator.engine as engine_module

        statuses = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["speaker_enabled"] = False
        identity = device_identity({
            "index": 2,
            "name": "CABLE Output",
            "hostapi": "Windows WASAPI",
            "input_channels": 2,
            "output_channels": 0,
            "default_samplerate": 48000,
        })
        config["microphone_device"] = identity
        config["virtual_mic_input_device"] = identity
        config["virtual_mic_enabled"] = True
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)
        started = []

        original_transcriber = engine_module.AudioTranscriber
        engine_module.AudioTranscriber = lambda *args, **kwargs: object()
        engine._start_direction = lambda direction, device_hint, loopback: started.append((direction, device_hint, loopback)) or True
        try:
            engine.start()
        finally:
            engine_module.AudioTranscriber = original_transcriber

        self.assertEqual(started, [])
        self.assertEqual(statuses[-1], "沒有可用音訊裝置；麥克風擷取已略過：和虛擬麥克風輸出相同")

    def test_engine_start_stops_when_no_audio_devices_start(self):
        import realtime_audio_translator.engine as engine_module

        statuses = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)

        class Transcriber:
            def __init__(self, *args, **kwargs):
                self.cancel_event = kwargs["cancel_event"]

        original_transcriber = engine_module.AudioTranscriber
        original_find_device = engine_module.find_device
        engine_module.AudioTranscriber = Transcriber
        def unavailable_device(*args, **kwargs):
            raise DeviceResolutionError("找不到音訊裝置")

        engine_module.find_device = unavailable_device
        try:
            engine.start()
        finally:
            engine_module.AudioTranscriber = original_transcriber
            engine_module.find_device = original_find_device

        self.assertFalse(engine.running)
        self.assertEqual(statuses[-1], "沒有可用音訊裝置")
        transcriber = engine.transcriber
        self.assertIs(transcriber.cancel_event, engine._cancel)
        engine.stop()
        self.assertTrue(transcriber.cancel_event.is_set())
        self.assertIsNone(engine.transcriber)

    def test_engine_default_microphone_capture_uses_microphone_not_cable_output(self):
        import realtime_audio_translator.engine as engine_module

        calls = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)

        original_find_device = engine_module.find_device
        def unavailable_device(name, want_output):
            calls.append((name, want_output))
            raise DeviceResolutionError("找不到音訊裝置")

        engine_module.find_device = unavailable_device
        try:
            engine._start_direction("me", "", False)
        finally:
            engine_module.find_device = original_find_device

        self.assertEqual(calls, [("", False)])

    def test_engine_start_reports_transcriber_failure(self):
        import realtime_audio_translator.engine as engine_module

        statuses = []
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append, state_root)

            class BrokenTranscriber:
                def __init__(self, *args, **kwargs):
                    raise RuntimeError("Runtime missing: faster-whisper-xxl.exe")

            original_transcriber = engine_module.AudioTranscriber
            engine_module.AudioTranscriber = BrokenTranscriber
            try:
                engine.start()
            finally:
                engine_module.AudioTranscriber = original_transcriber

            self.assertTrue(load_config(state_root)["last_asr_failed"])

        self.assertFalse(engine.running)
        self.assertEqual(statuses[-1], "找不到 runtime：faster-whisper-xxl.exe")
        self.assertTrue(engine.config["last_asr_failed"])

    def test_engine_stop_stops_workers(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        statuses = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)

        class Worker:
            def __init__(self):
                self.stopped = False
                self.queue = queue.Queue()

            def stop(self):
                self.stopped = True

        worker = Worker()
        engine.running = True
        engine.workers = [worker]
        class Thread:
            def __init__(self):
                self.joined = False

            def join(self, timeout=None):
                self.joined = True

            def is_alive(self):
                return False

        thread = Thread()
        engine.threads = [thread]

        engine.stop()

        self.assertFalse(engine.running)
        self.assertTrue(worker.stopped)
        self.assertTrue(thread.joined)
        self.assertEqual(engine.workers, [])
        self.assertEqual(engine.threads, [])
        self.assertEqual(statuses[-1], "已停止")

    def test_stop_before_start_prevents_delayed_start(self):
        import realtime_audio_translator.engine as engine_module

        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        transcribers = []
        original_transcriber = engine_module.AudioTranscriber
        engine_module.AudioTranscriber = lambda *args, **kwargs: transcribers.append(object())
        try:
            engine.stop()
            engine.start()
        finally:
            engine_module.AudioTranscriber = original_transcriber

        self.assertFalse(engine.running)
        self.assertEqual(transcribers, [])

    def test_stop_timeout_is_honored_when_callback_is_blocked(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        statuses = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, statuses.append)
        engine.running = True
        engine._callback_lock.acquire()
        started = time.perf_counter()
        try:
            engine.stop(join_timeout=0.01)
        finally:
            engine._callback_lock.release()

        self.assertLess(time.perf_counter() - started, 0.2)
        self.assertEqual(statuses[-1], "停止逾時：仍有 1 個背景工作")

    def test_stopped_sessions_cannot_publish_after_blocked_calls_return(self):
        for blocked_stage in ("asr", "translation", "tts"):
            with self.subTest(blocked_stage=blocked_stage), tempfile.TemporaryDirectory() as tmp:
                config = DEFAULT_CONFIG.copy()
                config["record_logs"] = False
                config["speaker_tts_enabled"] = blocked_stage == "tts"
                config["tts_provider"] = "local"
                overlays = []
                statuses = []
                entered = threading.Event()
                release = threading.Event()
                engine = RealtimeEngine(Path("."), config, lambda speaker, mine: overlays.append((speaker, mine)), statuses.append)

                def block(stage):
                    if blocked_stage == stage:
                        entered.set()
                        release.wait()

                class Transcriber:
                    def transcribe(self, wav, source_language):
                        block("asr")
                        return TranscriptionResult("stale", source_language)

                class Translator:
                    def translate(self, text, source_language, target_language):
                        block("translation")
                        return TranslationResult("過期")

                class Tts:
                    def speak_local(self, text, device, cancel_event=None, target_language=""):
                        if blocked_stage == "tts":
                            entered.set()
                            (cancel_event or release).wait()

                wav = Path(tmp) / "clip.wav"
                write_wav(wav, 12000)
                engine.running = True
                engine._session = 1
                engine.transcriber = Transcriber()
                engine._pipeline("speaker").translator = Translator()
                engine._pipeline("speaker").tts = Tts()
                worker = QueuedWorker(wav)
                worker.stop = lambda: None
                thread = threading.Thread(target=engine._process_segments, args=("speaker", worker, 1))
                engine.workers = [worker]
                engine.threads = [thread]
                thread.start()
                self.assertTrue(entered.wait(1))

                engine.stop(join_timeout=0.01)
                callbacks_after_stop = (len(overlays), len(statuses))
                engine.running = True
                engine._session = 2
                engine._cancel = threading.Event()
                release.set()
                thread.join(1)

                self.assertFalse(thread.is_alive())
                self.assertEqual((len(overlays), len(statuses)), callbacks_after_stop)

    def test_one_hundred_start_stop_cycles_leave_no_worker_threads(self):
        import realtime_audio_translator.engine as engine_module

        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["speaker_enabled"] = True
        config["microphone_enabled"] = False
        config["tts_enabled"] = False
        class Worker:
            def __init__(self):
                self.queue = queue.Queue()

            def stop(self):
                return None

        created_threads = []

        def start_direction(direction, device_hint, loopback):
            worker = Worker()
            thread = threading.Thread(target=engine._cancel.wait)
            created_threads.append(thread)
            engine.workers.append(worker)
            engine.threads.append(thread)
            thread.start()
            return True

        original_transcriber = engine_module.AudioTranscriber
        engine_module.AudioTranscriber = lambda *args, **kwargs: object()
        sessions = set()
        try:
            for _ in range(100):
                engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
                engine._start_direction = start_direction
                engine.start()
                sessions.add(engine._session)
                engine.stop(join_timeout=1)
                self.assertEqual(engine.threads, [])
        finally:
            engine_module.AudioTranscriber = original_transcriber

        self.assertEqual(len(sessions), 100)
        self.assertFalse(any(thread.is_alive() for thread in created_threads))

    def test_realtime_worker_does_not_receive_an_audio_cache_path(self):
        import realtime_audio_translator.engine as engine_module

        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        worker_args = []
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        engine.running = True
        engine._session = "unique"

        class Worker:
            def __init__(self, *args):
                worker_args.append(args)

            def run(self, direction):
                return None

        class Thread:
            def __init__(self, **kwargs):
                return None

            def start(self):
                return None

        original_find_device = engine_module.find_device
        original_worker = engine_module.SegmentWorker
        original_thread = engine_module.threading.Thread
        engine_module.find_device = lambda *args, **kwargs: 1
        engine_module.SegmentWorker = Worker
        engine_module.threading.Thread = Thread
        try:
            self.assertTrue(engine._start_direction("speaker", "Speakers", True))
        finally:
            engine_module.find_device = original_find_device
            engine_module.SegmentWorker = original_worker
            engine_module.threading.Thread = original_thread

        self.assertEqual(worker_args[0][:3], (1, True, float(config["speech_threshold"])))

    def test_speaker_and_microphone_use_independent_pipeline_state(self):
        import realtime_audio_translator.engine as engine_module

        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda status: None)
        engine.running = True
        engine._session = "pipeline"

        class Worker:
            def __init__(self, *args):
                return None

            def run(self, direction):
                return None

        class Thread:
            def __init__(self, **kwargs):
                return None

            def start(self):
                return None

        original_find_device = engine_module.find_device
        original_worker = engine_module.SegmentWorker
        original_thread = engine_module.threading.Thread
        engine_module.find_device = lambda *args, **kwargs: 1
        engine_module.SegmentWorker = Worker
        engine_module.threading.Thread = Thread
        try:
            engine._start_direction("speaker", "Speakers", True)
            engine._start_direction("me", "Microphone", False)
        finally:
            engine_module.find_device = original_find_device
            engine_module.SegmentWorker = original_worker
            engine_module.threading.Thread = original_thread

        self.assertIsNot(engine.pipelines["speaker"].translator, engine.pipelines["me"].translator)
        self.assertIsNot(engine.pipelines["speaker"].tts, engine.pipelines["me"].tts)
        self.assertIsNot(engine.pipelines["speaker"].metrics, engine.pipelines["me"].metrics)
        self.assertNotIn("last_source_text", engine.pipelines["speaker"].config)
        self.assertNotIn("last_source_text", engine.pipelines["me"].config)

        speaker = engine.pipelines["speaker"].translator
        microphone = engine.pipelines["me"].translator
        for translator, prefix in ((speaker, "speaker"), (microphone, "microphone")):
            translator.config["provider"] = "local"
            translator.config["translation_cache_enabled"] = False
            translator._local_translate = lambda text, source, target, prefix=prefix: f"{prefix}:{text}"
        threads = [
            threading.Thread(target=translator.translate, args=(f"{prefix}-{index}", "en", "zh"))
            for translator, prefix in ((speaker, "speaker"), (microphone, "microphone"))
            for index in range(20)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertTrue(all(source.startswith("speaker-") for source, _ in speaker.context))
        self.assertTrue(all(source.startswith("microphone-") for source, _ in microphone.context))

    def test_parallel_direction_processing_keeps_results_and_metrics_isolated(self):
        config = DEFAULT_CONFIG.copy()
        config["record_logs"] = False
        config["tts_enabled"] = False
        overlays = []
        overlay_lock = threading.Lock()
        complete = threading.Event()
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: record_overlay(speaker, mine), lambda status: None)

        def record_overlay(speaker, mine):
            with overlay_lock:
                overlays.append((speaker, mine))
                if len(overlays) == 2:
                    complete.set()

        class Transcriber:
            def transcribe(self, wav, source_language):
                if wav.stem == "speaker":
                    return TranscriptionResult("speaker text", "ja", language_probability=0.91, model_score=0.81)
                return TranscriptionResult("microphone text", "en", language_probability=0.92, model_score=0.82)

        barrier = threading.Barrier(2)

        class Translator:
            def __init__(self, direction):
                self.direction = direction

            def translate(self, text, source_language, target_language):
                barrier.wait()
                return TranslationResult(
                    f"{self.direction} translation",
                    provider_quality_signal=0.7 if self.direction == "speaker" else 0.6,
                )

        with tempfile.TemporaryDirectory() as tmp:
            speaker_wav = Path(tmp) / "speaker.wav"
            microphone_wav = Path(tmp) / "microphone.wav"
            write_wav(speaker_wav, 12000)
            write_wav(microphone_wav, 12000)
            engine.running = True
            engine.transcriber = Transcriber()
            engine._pipeline("speaker").translator = Translator("speaker")
            engine._pipeline("me").translator = Translator("microphone")
            threads = [
                threading.Thread(target=engine._process_segments, args=("speaker", QueuedWorker(speaker_wav))),
                threading.Thread(target=engine._process_segments, args=("me", QueuedWorker(microphone_wav))),
            ]
            for thread in threads:
                thread.start()
            self.assertTrue(complete.wait(1))
            engine.running = False
            for thread in threads:
                thread.join(1)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertIn(("ja: speaker text\nzh: speaker translation", ""), overlays)
        self.assertIn(("", "zh: microphone text\nen: microphone translation"), overlays)
        self.assertEqual(engine.pipelines["speaker"].metrics["last_language_model_score"], 0.91)
        self.assertEqual(engine.pipelines["me"].metrics["last_language_model_score"], 0.92)
        self.assertEqual(engine.pipelines["speaker"].metrics["last_provider_quality_signal"], 0.7)
        self.assertEqual(engine.pipelines["me"].metrics["last_provider_quality_signal"], 0.6)


class EngineStateWriteTests(unittest.TestCase):
    def test_metrics_are_written_once_per_flush_and_spoken_text_stays_in_memory(self):
        config = DEFAULT_CONFIG.copy()
        engine = RealtimeEngine(Path("."), config, lambda speaker, mine: None, lambda message: None, Path("unused"))
        with patch("realtime_audio_translator.engine.save_config_state") as save:
            engine._record_metrics("me", {"last_latency_seconds": 1.0}, {"last_latency_seconds"})
            engine._record_metrics("me", {"last_source_text": "secret", "last_translated_text": "秘密"}, {"last_source_text", "last_translated_text"})
            self.assertEqual(save.call_count, 0)
            engine._flush_state()
        self.assertEqual(save.call_count, 1)
        self.assertEqual(save.call_args.args[2], {"last_latency_seconds"})
        self.assertEqual(engine.config["last_source_text"], "secret")

    def test_failed_state_writes_are_retried_and_never_raised(self):
        engine = RealtimeEngine(Path("."), DEFAULT_CONFIG.copy(), lambda speaker, mine: None, lambda message: None, Path("unused"))
        engine._record_metrics("me", {"last_latency_seconds": 1.0}, {"last_latency_seconds"})
        with patch("realtime_audio_translator.engine.save_config_state", side_effect=OSError("locked")), self.assertLogs("realtime_audio_translator.engine", "WARNING"):
            engine._flush_state()
            engine._save_state({"last_asr_failed"})
        with patch("realtime_audio_translator.engine.save_config_state") as save:
            engine._flush_state()
        self.assertEqual(save.call_args.args[2], {"last_latency_seconds"})


class SpeechOutputTests(unittest.TestCase):
    def engine(self, **config):
        self.statuses, self.overlays, self.spoken = [], [], []
        values = DEFAULT_CONFIG | {"record_logs": False, "tts_provider": "local", "virtual_mic_enabled": True, "speaker_tts_enabled": True} | config
        engine = RealtimeEngine(Path("."), values, lambda speaker, mine: self.overlays.append((speaker, mine)), self.statuses.append)
        engine.running = True
        engine._session = "speech"

        class TTS:
            def speak_local(self, text, device, cancel_event=None, target_language=""):
                return {}

        for direction in ("speaker", "me"):
            engine._pipeline(direction).tts = TTS()
        engine._enqueue_tts = lambda direction, text, *args: self.spoken.append((direction, text))
        return engine

    def process(self, engine, direction, transcribe, translate, timing=None):
        class Transcriber:
            def transcribe(self, wav, source_language):
                return transcribe(source_language)

        class Translator:
            def translate(self, text, source_language, target_language):
                return translate(text)

        class Worker:
            def __init__(self, wav):
                self.queue = queue.Queue()
                self.queue.put(wav)

            def take_timing(self, wav):
                return dict(timing or {})

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "clip.wav"
            write_wav(wav, 12000)
            engine.transcriber = Transcriber()
            engine._pipeline(direction).translator = Translator()
            thread = threading.Thread(target=engine._process_segments, args=(direction, Worker(wav), "speech"))
            thread.start()
            deadline = time.monotonic() + 3
            while wav.exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            engine.running = False
            thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_pause_during_translation_drops_the_segment_even_after_resume(self):
        for resume in (False, True):
            with self.subTest(resume=resume):
                engine = self.engine()

                def translate(text):
                    engine.set_paused(True)
                    if resume:
                        engine.set_paused(False)
                    return TranslationResult("hi")

                self.process(engine, "me", lambda language: TranscriptionResult("你好", language), translate)

                self.assertEqual(self.overlays, [])
                self.assertEqual(self.spoken, [])

    def test_pause_cancels_playback_and_resume_speaks_only_new_text(self):
        engine = self.engine()
        del engine._enqueue_tts
        started, cancelled = threading.Event(), threading.Event()
        spoken = []

        class TTS:
            def speak_local(self, text, device, cancel_event, target_language=""):
                spoken.append(text)
                started.set()
                if text == "active" and cancel_event.wait(2):
                    cancelled.set()
                return {}

        engine._pipeline("me").tts = TTS()
        engine._enqueue_tts("me", "active", "en", "output", "speech", {})
        self.assertTrue(started.wait(1))
        engine._enqueue_tts("me", "queued", "en", "output", "speech", {})
        engine.set_paused(True)
        self.assertTrue(cancelled.wait(1))
        engine._enqueue_tts("me", "while paused", "en", "output", "speech", {})
        engine.set_paused(False)
        engine._enqueue_tts("me", "old", "en", "output", "speech", {"_capture_started_perf": engine._resumed_perf - 0.1})
        engine._enqueue_tts("me", "new", "en", "output", "speech", {})
        deadline = time.monotonic() + 1
        while "new" not in spoken and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertEqual(spoken, ["active", "new"])
        engine.set_virtual_mic_muted(True)
        engine.set_paused(True)
        engine.set_paused(False)
        self.assertTrue(engine._virtual_mic_cancel.is_set())
        self.assertFalse(engine._speaker_translation_cancel.is_set())
        engine.stop()

    def test_same_physical_output_matches_across_host_apis(self):
        devices = [
            {"index": index, "name": name, "hostapi": hostapi, "input_channels": 0, "output_channels": 2, "default_samplerate": 48000.0}
            for index, name, hostapi in (
                (1, "Sound Mapper", "MME"), (2, "Speakers", "MME"), (3, "CABLE In 16ch (VB-Audio Virtual", "MME"),
                (4, "Speakers", "Windows WASAPI"), (5, "CABLE In 16ch (VB-Audio Virtual Cable)", "Windows WASAPI"), (6, "Speakers", "Windows WASAPI"),
            )
        ]
        with patch("realtime_audio_translator.engine.list_audio_devices", return_value=devices), patch("realtime_audio_translator.engine.find_device", return_value=2):
            for left, right, expected in ((2, 2, True), (2, 4, True), (1, 4, True), (3, 5, True), (2, 5, False), (4, 6, False)):
                with self.subTest(left=left, right=right):
                    self.assertEqual(same_physical_output(left, right), expected)

    def test_speaker_audio_overlapping_own_playback_is_not_translated(self):
        for tts_direction, capture_device, dropped in (("speaker", 7, True), ("me", 7, True), ("speaker", 8, False)):
            with self.subTest(tts_direction=tts_direction, capture_device=capture_device):
                engine = self.engine()
                engine._speaker_capture_device = capture_device
                began = time.perf_counter()
                with patch("realtime_audio_translator.engine.find_device", return_value=7), patch("realtime_audio_translator.engine.list_audio_devices", return_value=[]):
                    engine._speak_translation(tts_direction, "你好", "zh", "", "speech", {}, threading.Event())
                ended = time.perf_counter()
                self.assertFalse(engine._overlaps_playback({"_capture_started_perf": began - 2, "_capture_completed_perf": began - 1}))
                self.assertFalse(engine._overlaps_playback({"_capture_started_perf": ended + 0.4, "_capture_completed_perf": ended + 1}))
                heard = []
                self.process(
                    engine, "speaker", lambda language: heard.append(language) or TranscriptionResult("hello", "en"), lambda text: TranslationResult("你好"),
                    {"_capture_started_perf": began + 0.1, "_capture_completed_perf": began + 1},
                )

                self.assertEqual(heard, [] if dropped else ["auto"])
                self.assertEqual(any("使用同一個輸出" in status for status in self.statuses), dropped)

    def test_speaker_audio_during_active_playback_is_dropped(self):
        engine = self.engine()
        engine._echo_windows.append([10.0, None])
        self.assertTrue(engine._overlaps_playback({"_capture_started_perf": 50.0, "_capture_completed_perf": 51.0}))

    def test_speech_already_in_target_language_skips_provider_and_speech(self):
        engine = self.engine()
        translated = []
        with patch("realtime_audio_translator.engine.to_traditional", return_value="軟體"):
            self.process(engine, "speaker", lambda language: TranscriptionResult("软件", "zh"), translated.append)

        self.assertEqual(translated, [])
        self.assertEqual(self.spoken, [])
        self.assertEqual(self.overlays, [("zh: 軟體", "")])
        self.assertFalse(engine.config["last_translation_empty"])
        self.assertEqual(engine.config.get("last_provider_error_count", 0), 0)

    def test_missing_windows_voice_is_reported_once_per_language(self):
        from realtime_audio_translator.tts import LocalVoiceUnavailable

        engine = self.engine()
        calls = []

        class TTS:
            def speak_local(self, text, device, cancel_event=None, target_language=""):
                calls.append(target_language)
                raise LocalVoiceUnavailable(target_language)

        engine._pipeline("me").tts = TTS()
        for target in ("ko", "ko", "ja"):
            engine._speak_translation("me", "text", target, "", "speech", {}, threading.Event())

        self.assertEqual(calls, ["ko", "ja"])
        self.assertEqual(sum("未安裝 ko 的 Windows 語音" in status for status in self.statuses), 1)
        self.assertEqual(len(self.statuses), 2)

    def test_windows_voice_follows_target_language(self):
        import realtime_audio_translator.tts as tts_module

        environments = []
        missing = subprocess.CalledProcessError(tts_module.MISSING_VOICE_EXIT_CODE, "powershell")
        with patch.object(tts_module.subprocess, "run", side_effect=lambda *args, **kwargs: environments.append(kwargs["env"])), patch.object(tts_module, "_play_wav"):
            for target in ("zh", "en", "ja", "ko", ""):
                tts_module.speak_windows_sapi("text", "device", target_language=target)
        self.assertEqual([environment["RAT_TTS_LANGUAGES"] for environment in environments], ["404;804", "409", "411", "412", ""])
        with patch.object(tts_module.subprocess, "run", side_effect=missing):
            with self.assertRaises(tts_module.LocalVoiceUnavailable):
                tts_module.speak_windows_sapi("text", target_language="ko")
            with self.assertRaises(subprocess.CalledProcessError):
                tts_module.speak_windows_sapi("text")

    def test_stop_releases_the_transcriber_once_workers_end(self):
        engine = self.engine()
        engine.transcriber = StaticTranscriber("hello")
        released = weakref.ref(engine.transcriber)
        finish = threading.Event()
        thread = threading.Thread(target=finish.wait)
        engine.threads = [thread]
        thread.start()

        engine.stop(join_timeout=0.01)
        self.assertIsNotNone(engine.transcriber)
        finish.set()
        engine.stop(join_timeout=1)
        gc.collect()

        self.assertIsNone(engine.transcriber)
        self.assertIsNone(released())
        engine._process_segments("me", None, "speech")

    def test_transcriber_loaded_after_stop_is_not_kept(self):
        engine = RealtimeEngine(Path("."), DEFAULT_CONFIG | {"record_logs": False}, lambda speaker, mine: None, lambda status: None)

        def load(*args, **kwargs):
            engine.stop()
            return StaticTranscriber("hello")

        with patch("realtime_audio_translator.engine.AudioTranscriber", side_effect=load):
            engine.start()

        self.assertIsNone(engine.transcriber)

    def test_running_status_reports_slow_recognition(self):
        for device, active, warned in (("cuda", "cuda", True), ("auto", "", True), ("auto", "cpu", False)):
            with self.subTest(device=device, active=active):
                statuses = []
                engine = RealtimeEngine(Path("."), DEFAULT_CONFIG | {"record_logs": False, "device": device}, lambda speaker, mine: None, statuses.append)
                engine._start_direction = lambda *args: True
                transcriber = StaticTranscriber("", fallback_reason="cublas64_12.dll", active_device=active)
                with patch("realtime_audio_translator.engine.AudioTranscriber", return_value=transcriber):
                    if warned:
                        with self.assertLogs("realtime_audio_translator.engine", "WARNING"):
                            engine.start()
                    else:
                        engine.start()

                self.assertEqual(statuses[-1], "執行中" + ("；辨識以相容模式執行，速度較慢：cublas64_12.dll" if warned else ""))


if __name__ == "__main__":
    unittest.main()
