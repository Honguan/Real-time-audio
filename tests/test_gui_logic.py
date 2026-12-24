import queue
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from realtime_audio_translator.config import DEFAULT_CONFIG, _has_reparse_point, clear_cache, clear_logs, ensure_app_dirs, ensure_glossary_file, load_config, log_files_to_clear, save_audio_devices, save_config
from realtime_audio_translator.diagnostics import DiagnosticIssue, collect_diagnostics
from realtime_audio_translator.engine import RealtimeEngine, audio_devices_overlap, direction_label, drain_queue, overlay_text_from_config, safe_target_language
from realtime_audio_translator.gui import LANGUAGE_CHOICES, PERFORMANCE_CHOICES, PROVIDER_CHOICES, TARGET_LANGUAGE_CHOICES, TTS_PROVIDER_CHOICES, TranslatorApp, _geometry_offset, clamp_window_position, conversation_log_notice, diagnostic_action_label, diagnostic_actions, first_run_setup_action, first_run_wizard_needed, language_lock_value, language_value, latency_seconds_value, main_status_summary, mode_notice, overlay_clipboard_text, overlay_font_size_value, overlay_hold_seconds_value, overlay_opacity_value, overlay_visibility_action, performance_segment_seconds, responsive_button_columns, setup_guide_actions, setup_guide_message, status_message_is_error, subtitle_updates_allowed, swap_language_values, troubleshooting_action, visible_button_texts, visible_setting_keys
from realtime_audio_translator.localization import translate


class GuiLogicTests(unittest.TestCase):
    def test_overlay_keeps_position_before_mapping_and_after_font_change(self):
        import tkinter as tk
        from realtime_audio_translator.gui import Overlay

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        root.withdraw()
        try:
            with patch("realtime_audio_translator.gui._work_area", return_value=(-1536, 209, 0, 1025)):
                overlay = Overlay(root, False, 1, 18, x=-1491, y=314)
                overlay.ensure_visible()
                root.update()
                self.assertEqual((overlay.winfo_x(), overlay.winfo_y()), (-1491, 314))
                overlay.withdraw()
                overlay.set_font_size(24)
                overlay.ensure_visible()
                overlay.deiconify()
                root.update()
                self.assertEqual((overlay.winfo_x(), overlay.winfo_y()), (-1491, 314))
                self.assertLessEqual(overlay.winfo_y() + overlay.winfo_height(), 1025)
        finally:
            root.destroy()

    def test_closing_without_engine_waits_for_cancelled_background_task(self):
        from realtime_audio_translator.app_controller import AppController

        release = threading.Event()
        posted = threading.Event()
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app._closing = False
        app._engine_events = queue.Queue()
        app.status = Mock()
        app.after = Mock()
        app.destroy = Mock()
        app.report_callback_exception = Mock()
        app._engine_stopped = Mock()

        def post(kind, callback, result):
            app._post_ui(kind, callback, result)
            posted.set()

        app.controller = AppController(post)
        done = Mock()
        try:
            self.assertTrue(app.controller.submit(release.wait, done, name="api"))
            app._quit()
            self.assertTrue(app._closing)
            self.assertEqual(app.controller.cancel("api"), 0)
            app._destroy_when_stopped()
            app.destroy.assert_not_called()
            app.after.reset_mock()
            app._drain_ui_events()
            app.after.assert_called_once_with(50, app._drain_ui_events)
            posted.clear()

            release.set()
            self.assertTrue(posted.wait(1))
            self.assertTrue(app.controller.busy)
            app._destroy_when_stopped()
            app.destroy.assert_not_called()
            app._drain_ui_events()
            done.assert_not_called()
            app.report_callback_exception.assert_not_called()
            self.assertFalse(app.controller.busy)
            app._destroy_when_stopped()
            app.destroy.assert_called_once()
        finally:
            release.set()

    def test_cancel_background_tasks_reports_request_in_both_languages(self):
        for language, expected in (("zh-TW", "正在取消 2 個背景工作"), ("en", "Cancelling 2 background tasks")):
            with self.subTest(language=language):
                app = TranslatorApp.__new__(TranslatorApp)
                app.config = DEFAULT_CONFIG | {"app_language": language}
                app.controller = SimpleNamespace(cancel=Mock(return_value=2))
                app.status = Mock()
                app._cancel_background_tasks()
                app.status.set.assert_called_once_with(expected)

    def test_pending_shutdown_keeps_window_and_delivers_completion(self):
        from realtime_audio_translator.app_controller import TaskResult
        for result, status_error in ((TaskResult(value="停止逾時"), None), (TaskResult(error=OSError("writer failed")), None), (TaskResult(error=OSError("writer failed")), OSError("state disk full"))):
            with self.subTest(result=result):
                app = TranslatorApp.__new__(TranslatorApp)
                app.config = DEFAULT_CONFIG.copy()
                app._closing = True
                app._engine_events = queue.Queue()
                app.engine = object()
                app.status = Mock()
                app._engine_status = Mock(side_effect=status_error)
                app.report_callback_exception = Mock()
                app.after = Mock()
                app.destroy = Mock()
                app._post_ui("callback", app._engine_stopped, result)
                with patch("realtime_audio_translator.gui.append_app_log"):
                    app._drain_ui_events()
                self.assertFalse(app._closing)
                self.assertIn("已取消關閉", app.status.set.call_args.args[0])
                app._destroy_when_stopped()
                app.destroy.assert_not_called()
                app.after.assert_called_once()

    def test_restart_notice_tracks_capture_changes_and_clears_on_revert(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app._session_config = DEFAULT_CONFIG.copy()
        app.config = DEFAULT_CONFIG | {"microphone_device": "another mic", "tts_volume": 30}
        app.restart_notice = Mock()
        app.engine = SimpleNamespace(running=True)
        app._update_restart_notice()
        self.assertIn("麥克風來源", app.restart_notice.set.call_args.args[0])
        self.assertNotIn("音量", app.restart_notice.set.call_args.args[0])
        app.config["microphone_device"] = DEFAULT_CONFIG["microphone_device"]
        app._update_restart_notice()
        app.restart_notice.set.assert_called_with("")
        app.config["model"] = "tiny"
        app.engine.running = False
        app._update_restart_notice()
        app.restart_notice.set.assert_called_with("")

    def test_enabling_previously_absent_capture_requires_restart(self):
        from realtime_audio_translator.gui import restart_required_settings
        started = DEFAULT_CONFIG | {"microphone_enabled": False}
        self.assertEqual(restart_required_settings(started, DEFAULT_CONFIG), {"microphone_enabled"})
        self.assertEqual(restart_required_settings(DEFAULT_CONFIG, DEFAULT_CONFIG | {"microphone_enabled": False}), set())

    def test_config_conversion_preserves_hidden_types_and_independent_numbers(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG | {"translation_cache_enabled": False, "ai_auto_optimize": False}
        app._device_id_by_label = {}
        app.vars = {key: Mock(get=Mock(return_value=str(value))) for key, value in app.config.items()}
        for key, value in app.config.items():
            if isinstance(value, bool):
                setattr(app, key, Mock(get=Mock(return_value=value)))
        app.vars["tts_volume"].get.return_value = "25"
        app.vars["speaker_tts_volume"].get.return_value = "invalid"
        app.vars["segment_seconds"].get.return_value = "100"

        config = app._config_from_vars()

        self.assertIs(config["translation_cache_enabled"], False)
        self.assertIs(config["ai_auto_optimize"], False)
        self.assertEqual(config["tts_volume"], 25)
        self.assertEqual(config["speaker_tts_volume"], 100)
        self.assertEqual(config["segment_seconds"], 3.0)

    def test_save_failure_does_not_apply_unpersisted_settings(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app._config_from_vars = lambda: DEFAULT_CONFIG | {"model": "tiny"}
        app._log_consent_granted = False
        app.status = Mock()
        app.mode_text = Mock()
        app.engine = Mock()
        with patch("realtime_audio_translator.gui.save_config", side_effect=OSError("disk full")):
            self.assertFalse(app._save())
        self.assertEqual(app.config, DEFAULT_CONFIG)
        app.engine.update_config.assert_not_called()
        self.assertIn("disk full", app.status.set.call_args.args[0])

    def test_engine_config_failure_restores_persisted_settings(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        candidate = DEFAULT_CONFIG | {"model": "tiny"}
        app._config_from_vars = lambda: candidate
        app._log_consent_granted = False
        app.status = Mock()
        app.mode_text = Mock()
        app.engine = Mock(update_config=Mock(side_effect=OSError("log unavailable")))
        with patch("realtime_audio_translator.gui.save_config") as save:
            self.assertFalse(app._save())
        self.assertEqual(save.call_args_list[0].args[1]["model"], "tiny")
        self.assertEqual(save.call_args_list[1].args[1], DEFAULT_CONFIG)
        self.assertEqual(app.config, DEFAULT_CONFIG)

    def test_callback_failure_does_not_stop_future_ui_updates(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app._engine_events = queue.Queue()
        app._closing = False
        app.engine = None
        app.after = Mock()
        app.report_callback_exception = Mock()
        completed = Mock()
        app._post_ui("callback", Mock(side_effect=ValueError("bad result")))
        app._post_ui("callback", completed)

        app._drain_ui_events()

        app.report_callback_exception.assert_called_once()
        completed.assert_called_once()
        app.after.assert_called_once()

    def test_push_to_talk_repeat_and_extra_release_preserve_mute(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.engine = SimpleNamespace(virtual_mic_muted=True)
        app.engine.set_virtual_mic_muted = lambda value: setattr(app.engine, "virtual_mic_muted", value)
        app._push_to_talk(True)
        app._push_to_talk(True)
        self.assertFalse(app.engine.virtual_mic_muted)
        app._push_to_talk(False)
        app._push_to_talk(False)
        self.assertTrue(app.engine.virtual_mic_muted)

    def test_device_choices_match_route_direction(self):
        from realtime_audio_translator.app_controller import TaskResult
        from realtime_audio_translator.audio import device_identity, format_device_label
        from realtime_audio_translator.gui import AUDIO_DEVICE_KEYS

        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app._list_generation = 1
        app.vars = {key: Mock() for key in AUDIO_DEVICE_KEYS}
        for variable in app.vars.values():
            variable.get.return_value = "系統預設"
        app.comboboxes = {key: Mock() for key in AUDIO_DEVICE_KEYS}
        app.status = Mock()
        app._refresh_runtime_status = Mock()
        common = {"hostapi": "WASAPI", "default_samplerate": 48000}
        mic = common | {"index": 0, "name": "Mic", "input_channels": 1, "output_channels": 0}
        speaker = common | {"index": 1, "name": "Speaker", "input_channels": 0, "output_channels": 2}

        app._lists_ready(1, TaskResult(value=([mic, speaker], [], [], [])))

        app.config["app_language"] = "en"
        app.config["microphone_device"] = "broken"
        app.comboboxes["device"] = Mock()
        with patch("realtime_audio_translator.gui.save_config"):
            app._lists_ready(1, TaskResult(value=([mic, speaker], [], ["cpu", "cuda", "mps"], [])))
        app.vars["microphone_device"].set.assert_called_with("Unknown device (unavailable; select again)")
        self.assertEqual(app.comboboxes["device"].configure.call_args.kwargs["values"], ["auto", "cpu", "cuda"])
        app.config = DEFAULT_CONFIG.copy()
        app._lists_ready(1, TaskResult(value=([mic, speaker], [], [], [])))

        self.assertEqual(app.comboboxes["microphone_device"].configure.call_args.kwargs["values"], ["系統預設", format_device_label(mic)])
        self.assertEqual(app.comboboxes["tts_output_device"].configure.call_args.kwargs["values"], ["系統預設", format_device_label(speaker)])
        self.assertEqual(app._device_id_by_label[format_device_label(mic)], device_identity(mic))

    def test_stop_cancels_pending_start_check(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app.status = Mock()
        app.controller = SimpleNamespace(engine=None, cancel=Mock(return_value=1), stop_engine=Mock())
        app._stop()
        app.controller.cancel.assert_called_once_with("start_check")
        app.controller.stop_engine.assert_called_once()
        app.status.set.assert_called_once_with("已停止")

    def test_export_aborts_when_settings_are_invalid(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app._save = Mock(return_value=False)
        with patch("realtime_audio_translator.gui.export_subtitles") as export:
            app._export_subtitles()
        export.assert_not_called()

    def test_export_uses_selected_log_in_background(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app._save = Mock(return_value=True)
        app.status = Mock()
        app._submit = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            source = directory / "older-session.jsonl"
            app.config = DEFAULT_CONFIG | {"log_dir": tmp}
            with patch("realtime_audio_translator.gui.APP_DIR", directory), patch("realtime_audio_translator.gui.filedialog.askopenfilename", return_value=str(source)), patch("realtime_audio_translator.gui.export_subtitles", return_value=(directory / "out.srt", directory / "out.txt")) as export, patch("realtime_audio_translator.gui.append_app_log"):
                app._export_subtitles()
                export.assert_not_called()
                args, kwargs = app._submit.call_args
                self.assertEqual(kwargs["task_name"], "subtitle_export")
                paths = args[1]()
                args[2](paths)
                export.assert_called_once_with(source, directory / "exports" / "subtitles")
                self.assertIn("out.srt", app.status.set.call_args.args[0])

    def test_export_cancel_does_not_start_work(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app._save = Mock(return_value=True)
        app._submit = Mock()
        with patch("realtime_audio_translator.gui.filedialog.askopenfilename", return_value=""):
            app._export_subtitles()
        app._submit.assert_not_called()

    def test_window_position_is_clamped_to_visible_work_area(self):
        area = (0, 0, 1366, 728)

        self.assertEqual(clamp_window_position(2000, 900, 900, 96, area), (466, 632))
        self.assertEqual(clamp_window_position(-200, -100, 900, 96, area), (0, 0))
        self.assertEqual(_geometry_offset(-200, -100), "+-200+-100")

    def test_button_columns_respond_to_available_width(self):
        self.assertEqual(responsive_button_columns(350), 1)
        self.assertEqual(responsive_button_columns(720), 4)
        self.assertEqual(responsive_button_columns(1920), 5)

    def test_advanced_layout_uses_scrollable_canvas_and_button_grid(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertIn("canvas = tk.Canvas(container", gui_source)
        self.assertIn('ttk.Scrollbar(container, orient="vertical", command=canvas.yview)', gui_source)
        self.assertIn("button.grid(row=counts[group] // columns", gui_source)
        self.assertIn("self.overlay.ensure_visible()", gui_source)

    def test_app_log_cleanup_always_asks_before_deleting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            logs = root / "logs"
            logs.mkdir()
            (logs / "session.jsonl").write_text("{}\n", encoding="utf-8")
            app = TranslatorApp.__new__(TranslatorApp)
            app.config = {"log_dir": str(logs)}
            app._save = lambda: True
            app.status = Mock()

            with patch("realtime_audio_translator.gui.APP_DIR", root), patch("realtime_audio_translator.gui.log_files_to_clear", return_value=[logs / "session.jsonl"]), patch("realtime_audio_translator.gui.messagebox.askyesno", return_value=False) as confirm:
                self.assertIsNone(app._confirm_log_cleanup())
                self.assertIn("無法復原", confirm.call_args.args[1])
                self.assertIn("已匯出的字幕會保留", confirm.call_args.args[1])
                self.assertIsNone(app._confirm_log_cleanup(include_cache=True))
                self.assertIn("快取", confirm.call_args.args[1])
                confirm.return_value = True
                self.assertEqual(app._confirm_log_cleanup(), logs)

            with patch("realtime_audio_translator.gui.APP_DIR", root), patch("realtime_audio_translator.gui.log_files_to_clear", return_value=[]), patch("realtime_audio_translator.gui.messagebox.askyesno") as confirm:
                self.assertIsNone(app._confirm_log_cleanup())
                confirm.assert_not_called()
                app.status.set.assert_called_with("沒有可清除的紀錄")

    def test_internal_list_refresh_keeps_the_callers_status(self):
        from realtime_audio_translator.app_controller import TaskResult

        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app.status = Mock()
        app._model_download_cancel = object()
        app._refresh_lists = Mock()

        app._model_downloaded(TaskResult(error=RuntimeError("network down")))

        app.status.set.assert_called_once_with("network down")
        app._refresh_lists.assert_called_once_with(announce=False)
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        self.assertIn('        if announce:\n            self.status.set(self._t("裝置與模型已更新"))', gui_source)

    def test_gui_import_does_not_load_requests(self):
        import subprocess
        import sys

        code = "import sys, realtime_audio_translator.gui; print('requests' in sys.modules)"
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(__file__).parents[1], check=True)
        self.assertEqual(result.stdout.strip(), "False")

    def test_check_indicator_draws_mark_only_when_selected(self):
        import tkinter as tk
        from realtime_audio_translator.gui import check_indicator_image

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        try:
            on = check_indicator_image(21, "#5e6ad2", "#5e6ad2", "#ffffff")
            off = check_indicator_image(21, "#23252a", "#34343a", None)
            self.assertEqual((on.width(), on.height()), (21, 21))
            # (9, 15) lies on the check mark stroke; (16, 16) is plain fill.
            self.assertEqual(on.get(9, 15), (255, 255, 255))
            self.assertEqual(on.get(16, 16), (94, 106, 210))
            self.assertEqual(off.get(9, 15), (35, 37, 42))
            self.assertEqual(off.get(0, 0), (52, 52, 58))
        finally:
            root.destroy()

    def test_main_window_configure_events_check_overlay_once_per_idle_pass(self):
        app = TranslatorApp.__new__(TranslatorApp)
        idle = []
        app.after_idle = idle.append
        app.overlay = Mock()
        app._overlay_check_pending = False

        for _ in range(20):
            app._schedule_overlay_check()
        self.assertEqual(len(idle), 1)
        idle.pop()()
        app.overlay.ensure_visible.assert_called_once_with()
        app._schedule_overlay_check()
        self.assertEqual(len(idle), 1)

    def test_async_audio_result_does_not_restore_stale_settings(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = {"provider": "openai"}
        app.status = Mock()

        with patch("realtime_audio_translator.gui.save_config_state"):
            app._microphone_tested({"provider": "local", "speech_threshold": "0.1"}, 0.2)

        self.assertEqual(app.config["provider"], "openai")
        self.assertFalse(app.config["last_mic_quiet"])

    def test_background_ui_events_run_only_when_main_thread_drains_them(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app._engine_events = queue.Queue()
        app._closing = False
        app.engine = None
        app.after = lambda *args: None
        calls = []

        thread = threading.Thread(target=app._post_ui, args=("callback", calls.append, "done"))
        thread.start()
        thread.join()

        self.assertEqual(calls, [])
        app._drain_ui_events()
        self.assertEqual(calls, ["done"])

    def test_ui_event_pump_rejects_worker_thread_execution(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app._engine_events = queue.Queue()
        app._closing = False
        errors = []

        def drain():
            try:
                app._drain_ui_events()
            except AssertionError as exc:
                errors.append(exc)

        thread = threading.Thread(target=drain)
        thread.start()
        thread.join()

        self.assertEqual(len(errors), 1)

    def test_ui_event_pump_handles_subtitle_stress_and_drops_events_after_close(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app._engine_events = queue.Queue()
        app._closing = False
        app.after = lambda *args: None
        engine = object()
        app.engine = engine
        overlays = []
        app._overlay_update = lambda speaker, mine: overlays.append((speaker, mine))

        threads = [threading.Thread(target=app._post_ui, args=("overlay", str(index), ""), kwargs={"engine": engine}) for index in range(1000)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        while not app._engine_events.empty():
            app._drain_ui_events()
        self.assertEqual(len(overlays), 1000)

        app._closing = True
        app._post_ui("overlay", "stale", "", engine=engine)
        app._drain_ui_events()
        self.assertEqual(len(overlays), 1000)

    def test_ui_event_pump_yields_between_slow_callbacks_without_reordering(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app._engine_events = queue.Queue()
        app._closing = False
        app.engine = None
        app.after = Mock()
        calls = []
        clock = [0.0]

        def slow_callback(index):
            calls.append(index)
            clock[0] += 0.005

        for index in range(5):
            app._post_ui("callback", slow_callback, index)
        with patch("realtime_audio_translator.gui.time.perf_counter", side_effect=lambda: clock[0]):
            app._drain_ui_events()
            self.assertEqual(calls, [0, 1])
            app.after.assert_called_with(1, app._drain_ui_events)
            calls.append("Tk timer")
            app._drain_ui_events()
            app._drain_ui_events()
        self.assertEqual(calls, [0, 1, "Tk timer", 2, 3, 4])
        app.after.assert_called_with(50, app._drain_ui_events)

    def test_ui_event_pump_yields_when_callbacks_keep_posting_events(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app._engine_events = queue.Queue()
        app._closing = False
        app.engine = None
        app.after = Mock()
        calls = []

        def callback():
            calls.append(True)
            if len(calls) < 1000:
                app._post_ui("callback", callback)

        app._post_ui("callback", callback)
        with patch("realtime_audio_translator.gui.time.perf_counter", return_value=0):
            app._drain_ui_events()
        self.assertEqual(len(calls), 100)
        self.assertEqual(app._engine_events.qsize(), 1)
        app.after.assert_called_with(1, app._drain_ui_events)

    def test_config_from_vars_preserves_runtime_state_and_overlay_position(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app.config["last_error"] = "new runtime error"
        app.config.update({"overlay_x": 420, "overlay_y": 315})
        app.config["microphone_device"] = "saved-device-identity"
        app._device_id_by_label = {"系統預設": ""}
        stale = Mock()
        stale.get.return_value = "old widget error"
        app.vars = {"last_error": stale, "overlay_x": stale, "overlay_y": stale}
        pending_device = Mock()
        pending_device.get.return_value = "saved-device-identity"
        app.vars["microphone_device"] = pending_device
        for name in (
            "overlay_visible", "overlay_topmost", "show_language_labels", "show_original_text",
            "show_translated_text", "tts_enabled", "speaker_tts_enabled", "start_virtual_mic_muted",
            "virtual_mic_enabled", "speaker_enabled", "microphone_enabled", "record_logs", "advanced_mode",
        ):
            variable = Mock()
            variable.get.return_value = app.config[name]
            setattr(app, name, variable)

        config = app._config_from_vars()

        self.assertEqual(config["last_error"], "new runtime error")
        self.assertEqual((config["overlay_x"], config["overlay_y"]), (420, 315))
        self.assertEqual(config["microphone_device"], "saved-device-identity")

    def test_conversation_logs_are_off_by_default(self):
        self.assertFalse(DEFAULT_CONFIG["record_logs"])
        self.assertEqual(DEFAULT_CONFIG["log_dir"], str(Path.home() / ".realtime-audio" / "logs" / "conversations"))
        self.assertEqual(DEFAULT_CONFIG["conversation_log_retention_days"], 7)
        self.assertEqual(DEFAULT_CONFIG["conversation_log_max_mb"], 100)
        self.assertEqual(DEFAULT_CONFIG["conversation_log_content"], "both")
        self.assertEqual(DEFAULT_CONFIG["tts_rate"], 0)
        self.assertEqual(DEFAULT_CONFIG["tts_volume"], 100)
        self.assertEqual(DEFAULT_CONFIG["speaker_tts_volume"], 100)
        self.assertEqual(DEFAULT_CONFIG["tts_voice_name"], "")
        self.assertTrue(DEFAULT_CONFIG["show_original_text"])
        self.assertTrue(DEFAULT_CONFIG["show_translated_text"])
        self.assertIsNone(DEFAULT_CONFIG["last_asr_model_score"])
        self.assertIsNone(DEFAULT_CONFIG["last_provider_quality_signal"])

    def test_advanced_settings_expose_openai_tts_options(self):
        settings = visible_setting_keys(True)

        self.assertIn("openai_model", settings)
        self.assertIn("openai_tts_model", settings)
        self.assertIn("openai_tts_voice", settings)

    def test_record_logs_toggle_saves_immediately(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertIn('record_logs_widget = ttk.Checkbutton(frame, text=self._t("儲存對話紀錄"), variable=self.record_logs, command=self._save)', gui_source)
        self.assertIn('speaker_tts_widget = ttk.Checkbutton(frame, text=self._t("播放對方翻譯"), variable=self.speaker_tts_enabled, command=self._save)', gui_source)
        self.assertIn('start_virtual_mic_muted_widget = ttk.Checkbutton(frame, text=self._t("虛擬麥克風啟動時靜音"), variable=self.start_virtual_mic_muted, command=self._save)', gui_source)
        self.assertIn('overlay_topmost_widget = ttk.Checkbutton(frame, text=self._t("字幕最上層"), variable=self.overlay_topmost, command=self._apply_overlay)', gui_source)
        self.assertIn('language_labels_widget = ttk.Checkbutton(frame, text=self._t("顯示語言"), variable=self.show_language_labels, command=self._save)', gui_source)
        self.assertIn('speaker_capture_widget = ttk.Checkbutton(frame, text=self._t("擷取喇叭"), variable=self.speaker_enabled, command=self._save)', gui_source)
        self.assertIn("self.advanced_mode_widgets = [overlay_topmost_widget, language_labels_widget, original_text_widget, translated_text_widget, speaker_capture_widget, microphone_capture_widget, record_logs_widget, speaker_tts_widget, start_virtual_mic_muted_widget]", gui_source)
        self.assertIn("for widget in self.advanced_mode_widgets:", gui_source)
        self.assertIn('translated_text_widget = ttk.Checkbutton(frame, text=self._t("顯示譯文"), variable=self.show_translated_text, command=self._save)', gui_source)

    def test_open_logs_button_opens_configured_log_dir(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertIn('("開啟紀錄", self._open_logs)', gui_source)
        self.assertIn('("匯出字幕", self._export_subtitles)', gui_source)
        self.assertIn('def _open_logs(self) -> None:', gui_source)
        self.assertIn('def _export_subtitles(self) -> None:', gui_source)
        self.assertIn("export_subtitles", gui_source)
        self.assertIn("append_app_log", gui_source)
        self.assertIn("save_audio_devices", gui_source)
        self.assertIn('subprocess.Popen(["explorer", str(path)])', gui_source)

    def test_open_app_folder_button_opens_app_dir(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertIn('("開啟程式資料夾", self._open_app_dir)', gui_source)
        self.assertIn('def _open_app_dir(self) -> None:', gui_source)
        self.assertIn('path = APP_DIR', gui_source)

    def test_google_json_picker_saves_immediately(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertIn('self.vars["google_service_account_json"].set(path)\n            self._save()', gui_source)

    def test_device_model_voice_choices_save_immediately(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertIn('elif key in AUDIO_DEVICE_KEYS or key in ("model", "device", "compute_type", "tts_voice_name"):', gui_source)
        self.assertIn('asr_devices = command_choices(commands, "device") or sorted(SETTING_CHOICES["device"])', gui_source)
        self.assertIn('compute_types = command_choices(commands, "compute_type") or sorted(SETTING_CHOICES["compute_type"])', gui_source)

    def test_push_to_talk_button_holds_unmute(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertIn('self.start_virtual_mic_muted = tk.BooleanVar(value=bool(self.config.get("start_virtual_mic_muted", False)))', gui_source)
        self.assertIn('ttk.Checkbutton(frame, text=self._t("虛擬麥克風啟動時靜音"), variable=self.start_virtual_mic_muted, command=self._save)', gui_source)
        self.assertIn('config["start_virtual_mic_muted"] = self.start_virtual_mic_muted.get()', gui_source)
        self.assertIn('ptt_button = ttk.Button(self._session_frame, text=self._t("按住說話"))', gui_source)
        self.assertIn('ptt_button.bind("<ButtonPress-1>", lambda _event: self._push_to_talk(True))', gui_source)
        self.assertIn('ptt_button.bind("<ButtonRelease-1>", lambda _event: self._push_to_talk(False))', gui_source)
        self.assertIn('self.engine.set_virtual_mic_muted(False)', gui_source)

    def test_subtitle_test_button_updates_overlay(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertIn('("測試字幕", self._test_subtitles)', gui_source)
        self.assertIn('def _test_subtitles(self) -> None:', gui_source)
        self.assertIn('self.overlay.update_lines("字幕測試", "字幕測試")', gui_source)

    def test_output_and_capture_switches_are_checkboxes_without_duplicate_toggle_buttons(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertTrue(DEFAULT_CONFIG["speaker_enabled"])
        self.assertTrue(DEFAULT_CONFIG["microphone_enabled"])
        for duplicate in ("切換字幕", "切換語音", "切換喇叭", "切換麥克風"):
            self.assertNotIn(duplicate, gui_source)
        self.assertIn('ttk.Checkbutton(frame, text=self._t("顯示字幕"), variable=self.overlay_visible, command=self._apply_overlay)', gui_source)
        self.assertIn('ttk.Checkbutton(frame, text=self._t("播放翻譯語音"), variable=self.tts_enabled, command=self._save)', gui_source)
        self.assertIn('microphone_capture_widget = ttk.Checkbutton(frame, text=self._t("擷取麥克風"), variable=self.microphone_enabled, command=self._save)', gui_source)
        self.assertIn("輸出到虛擬麥克風", gui_source)
        self.assertIn('config["virtual_mic_enabled"] = self.virtual_mic_enabled.get()', gui_source)
        self.assertIn('self.virtual_mic_enabled.set(bool(updated.get("virtual_mic_enabled", self.virtual_mic_enabled.get())))', gui_source)

    def test_mic_test_button_reports_input_level(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        service_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "app_services.py").read_text(encoding="utf-8")

        self.assertIn('("測試麥克風", self._test_mic)', gui_source)
        self.assertIn('def _test_mic(self) -> None:', gui_source)
        self.assertIn('self.status.set(self._t("麥克風音量 {level:.4f}", level=level))', gui_source)
        self.assertIn('config["last_mic_quiet"] = level < float(config["speech_threshold"])', gui_source)
        self.assertIn("def test_microphone(self, config: dict) -> float:", service_source)

    def test_speaker_test_button_uses_loopback_capture(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        service_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "app_services.py").read_text(encoding="utf-8")

        self.assertIn('("測試喇叭", self._test_speaker)', gui_source)
        self.assertIn('def _test_speaker(self) -> None:', gui_source)
        self.assertIn('capture_wav(path, device, 0.5, loopback=True)', service_source)
        self.assertIn('self.status.set(self._t("喇叭已偵測到聲音" if active else "喇叭目前沒有偵測到聲音"))', gui_source)
        self.assertIn('config["last_speaker_quiet"] = not active', gui_source)

    def test_tts_test_button_uses_configured_output(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        service_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "app_services.py").read_text(encoding="utf-8")

        self.assertIn('("測試 TTS", self._test_tts)', gui_source)
        self.assertIn('("測試虛擬麥克風", self._test_virtual_mic)', gui_source)
        self.assertIn('def _test_tts(self) -> None:', gui_source)
        self.assertIn('def _test_virtual_mic(self) -> None:', gui_source)
        self.assertIn('config["last_virtual_mic_failed"] = not active', gui_source)
        self.assertIn('provider = config.get("tts_provider", "local")', service_source)
        self.assertIn('tts.speak_local("翻譯語音輸出測試", device)', service_source)
        self.assertIn('tts.synthesize_openai_linear16("翻譯語音輸出測試")', service_source)
        self.assertIn('tts.synthesize_google_linear16("翻譯語音輸出測試", config["target_language"])', service_source)
        self.assertIn('device = find_device(config["virtual_mic_input_device"], want_output=False)', service_source)
        self.assertIn('return audio_segment_active(path, float(config["speech_threshold"]))', service_source)

    def test_setup_guide_button_shows_first_run_steps(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        guide = setup_guide_message()

        self.assertIn('("設定精靈", self._show_setup_guide)', gui_source)
        self.assertIn('def _show_setup_guide(self) -> None:', gui_source)
        self.assertIn("一鍵診斷", gui_source)
        self.assertIn("匯入已解壓 runtime", guide)
        self.assertIn("下載模型", gui_source)
        self.assertIn("套用場景", gui_source)
        self.assertIn("自動優化", gui_source)
        self.assertIn("喇叭來源", guide)
        self.assertIn("麥克風來源", guide)
        self.assertIn("TTS 輸出", guide)
        self.assertIn("虛擬音訊線輸出", guide)
        self.assertIn("選場景會自動套用", guide)
        self.assertIn("自動優化", gui_source)
        self.assertIn("測試麥克風", gui_source)
        self.assertIn("測試虛擬麥克風", gui_source)

    def test_first_run_wizard_opens_for_audio_setup_issues(self):
        issues = [DiagnosticIssue("microphone_device_missing", "warning", "找不到麥克風", "", "", "audio_settings")]
        virtual_mic = [DiagnosticIssue("virtual_mic_input_missing", "warning", "找不到 VB-CABLE 麥克風", "", "", "audio_settings")]
        info_only = [DiagnosticIssue("local_translate_url_missing", "info", "本機翻譯 URL 未設定", "", "", "local_translation")]

        self.assertTrue(first_run_wizard_needed(issues))
        self.assertTrue(first_run_wizard_needed(virtual_mic))
        self.assertFalse(first_run_wizard_needed(info_only))

    def test_first_run_setup_action_shows_guide_once_when_no_blocking_issues(self):
        info_only = [DiagnosticIssue("local_translate_url_missing", "info", "本機翻譯 URL 未設定", "", "", "local_translation")]
        blocking = [DiagnosticIssue("runtime_missing", "error", "找不到 runtime", "", "", "open_runtime")]

        self.assertEqual(first_run_setup_action(blocking, False), "diagnostics")
        self.assertEqual(first_run_setup_action(info_only, False), "guide")
        self.assertEqual(first_run_setup_action(info_only, True), "")

    def test_diagnostic_actions_prefer_runtime_then_model_then_audio(self):
        issues = [
            DiagnosticIssue("microphone_device_missing", "warning", "找不到麥克風", "", "", "audio_settings"),
            DiagnosticIssue("model_missing", "error", "找不到模型", "", "", "download_model"),
            DiagnosticIssue("runtime_missing", "error", "找不到 runtime", "", "", "open_runtime"),
        ]

        self.assertEqual(diagnostic_actions(issues)[0], "open_runtime")
        self.assertEqual(diagnostic_actions(issues[:2])[0], "download_model")
        self.assertEqual(diagnostic_actions([]), [])

    def test_diagnostic_actions_keep_priority_and_skip_duplicates(self):
        issues = [
            DiagnosticIssue("custom_problem", "warning", "自訂問題", "", "", "custom_fix"),
            DiagnosticIssue("model_missing", "error", "找不到模型", "", "", "download_model"),
            DiagnosticIssue("runtime_missing", "error", "找不到 runtime", "", "", "open_runtime"),
            DiagnosticIssue("runtime_missing_2", "error", "找不到 runtime 2", "", "", "open_runtime"),
        ]

        self.assertEqual(diagnostic_actions(issues), ["open_runtime", "download_model", "custom_fix"])

    def test_setup_guide_actions_cover_first_run_flow(self):
        self.assertEqual(
            setup_guide_actions(),
            ("一鍵診斷", "套用場景", "自動優化", "測試喇叭", "測試麥克風", "測試虛擬麥克風", "測試 TTS"),
        )

    def test_push_to_talk_restores_previous_mute_state(self):
        app = TranslatorApp.__new__(TranslatorApp)

        class Engine:
            def __init__(self):
                self.virtual_mic_muted = False
                self.speaker_translation_muted = True
                self.calls = []

            def set_virtual_mic_muted(self, muted):
                self.virtual_mic_muted = muted
                self.calls.append(muted)

        app.engine = Engine()

        app._push_to_talk(True)
        app._push_to_talk(False)

        self.assertEqual(app.engine.calls, [False, False])
        self.assertTrue(app.engine.speaker_translation_muted)

    def test_output_mute_buttons_control_channels_independently(self):
        app = TranslatorApp.__new__(TranslatorApp)

        class Engine:
            virtual_mic_muted = False
            speaker_translation_muted = True

            def set_virtual_mic_muted(self, muted):
                self.virtual_mic_muted = muted

            def set_speaker_translation_muted(self, muted):
                self.speaker_translation_muted = muted

        app.engine = Engine()

        app._toggle_virtual_mic_mute()
        self.assertTrue(app.engine.virtual_mic_muted)
        self.assertTrue(app.engine.speaker_translation_muted)

        app._toggle_speaker_translation_mute()
        self.assertTrue(app.engine.virtual_mic_muted)
        self.assertFalse(app.engine.speaker_translation_muted)

    def test_button_states_follow_session_and_blocking_tasks(self):
        from realtime_audio_translator.app_controller import AppController, TaskState

        class Button:
            def __init__(self):
                self.options = {}

            def configure(self, **options):
                self.options.update(options)

        texts = ("開始", "停止", "暫停/繼續", "虛擬麥克風靜音/取消", "本機翻譯靜音/取消", "測試麥克風", "取消模型下載")
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app.button_widgets = [(text, Button()) for text in texts]
        app.controller = AppController(Mock())
        buttons = dict(app.button_widgets)
        release = threading.Event()
        try:
            app._task_state_changed(TaskState("ui", "completed"))
            self.assertEqual({text: button.options["state"] for text, button in buttons.items()}, {"開始": "normal", "停止": "disabled", "暫停/繼續": "disabled", "虛擬麥克風靜音/取消": "disabled", "本機翻譯靜音/取消": "disabled", "測試麥克風": "normal", "取消模型下載": "normal"})
            self.assertEqual(buttons["虛擬麥克風靜音/取消"].options["text"], "虛擬麥克風靜音")

            app.controller.submit(release.wait, Mock(), name="model_download")
            app._task_state_changed(TaskState("model_download", "started"))
            self.assertEqual(buttons["開始"].options["state"], "normal")
            self.assertEqual(buttons["測試麥克風"].options["state"], "normal")

            app.controller.submit(release.wait, Mock(), name="start_check")
            app._task_state_changed(TaskState("start_check", "started"))
            self.assertEqual(buttons["開始"].options["state"], "disabled")
            self.assertEqual(buttons["測試麥克風"].options["state"], "disabled")
            self.assertEqual(buttons["停止"].options["state"], "normal")
            self.assertEqual(buttons["取消模型下載"].options["state"], "normal")
        finally:
            release.set()

        app.controller = AppController(Mock())
        app.controller.engine = SimpleNamespace(running=True, paused=True, virtual_mic_muted=True, speaker_translation_muted=False)
        app._task_state_changed(TaskState("engine_start", "completed"))
        self.assertEqual(buttons["開始"].options["state"], "disabled")
        self.assertEqual(buttons["停止"].options["state"], "normal")
        self.assertEqual(buttons["虛擬麥克風靜音/取消"].options, {"text": "取消虛擬麥克風靜音", "state": "normal"})
        self.assertEqual(buttons["本機翻譯靜音/取消"].options["text"], "本機翻譯靜音")
        self.assertEqual(buttons["暫停/繼續"].options["text"], "繼續")

    def test_start_failures_offer_repair_actions(self):
        from realtime_audio_translator.models import MODEL_READY

        repair = ["匯入已解壓 runtime", "下載上游 runtime", "一鍵診斷"]
        absent = {"ready": False, "corrupt": False, "device": "cuda", "path": "runtime"}
        for resident, state, model_status, translation_ready, expected in (
            (False, absent | {"device": "auto"}, MODEL_READY, True, repair),
            (True, absent, MODEL_READY, True, ["改用 CPU", *repair]),
            (True, absent | {"device": "auto", "corrupt": True}, MODEL_READY, True, repair),
            (True, absent | {"device": "auto"}, "missing", True, ["下載模型", "一鍵診斷"]),
            (True, absent | {"device": "cpu"}, MODEL_READY, False, ["下載離線翻譯模型", "仍要開始（只有原文）", "一鍵診斷"]),
        ):
            with self.subTest(expected=expected, state=state):
                app = TranslatorApp.__new__(TranslatorApp)
                app.config = DEFAULT_CONFIG.copy()
                config = app.config.copy()
                app._config_from_vars = Mock(return_value=config)
                app._show_text_dialog = Mock()
                app._set_last_error = Mock()
                app.status = Mock()
                check = SimpleNamespace(status=state | {"missing": ["faster-whisper-xxl.exe"], "cuda_probe_output": "", "cuda_ready": False})
                with patch("realtime_audio_translator.gui.append_app_log"), patch("realtime_audio_translator.gui.RealtimeEngine") as engine, patch("realtime_audio_translator.gui.resident_model_available", return_value=resident):
                    app._start_checked(config, Path("models"), (check, model_status, translation_ready))
                engine.assert_not_called()
                labels = [label for label, _callback in app._show_text_dialog.call_args.args[2]]
                self.assertEqual(labels, expected)
                app._set_last_error.assert_called_once()

    def test_cpu_start_needs_no_runtime_and_cpu_button_restarts(self):
        from realtime_audio_translator.models import MODEL_READY

        for device in ("cpu", "auto"):
            app = TranslatorApp.__new__(TranslatorApp)
            app.config = DEFAULT_CONFIG | {"device": device}
            app.repo_root = Path()
            app._config_from_vars = lambda: app.config.copy()
            app._show_text_dialog = Mock()
            app._set_last_error = Mock()
            app.status = Mock()
            app.controller = Mock()
            status = {"ready": False, "corrupt": False, "device": device, "missing": ["ffmpeg.exe"], "cuda_ready": False}
            with patch("realtime_audio_translator.gui.append_app_log"), patch("realtime_audio_translator.gui.save_config_state"), patch("realtime_audio_translator.gui.RealtimeEngine") as engine, patch("realtime_audio_translator.gui.resident_model_available", return_value=True):
                app._start_checked(app.config.copy(), Path("models"), (SimpleNamespace(status=status), MODEL_READY, True))
            engine.assert_called_once()
            app._show_text_dialog.assert_not_called()

        app.vars = {"device": Mock(), "compute_type": Mock(get=Mock(return_value="int8_float16"))}
        app._start = Mock()
        app._start_on_cpu()
        app.vars["device"].set.assert_called_once_with("cpu")
        app.vars["compute_type"].set.assert_called_once_with("auto")
        app._start.assert_called_once()

    def test_starting_without_translation_model_is_not_seen_as_changed_settings(self):
        from realtime_audio_translator.models import MODEL_READY

        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app.repo_root = Path()
        app.vars = {}
        app.mode_text = Mock()
        app._config_from_vars = lambda: app.config.copy()
        app._show_text_dialog = Mock()
        app.status = Mock()
        app.controller = Mock()
        check = SimpleNamespace(status={"ready": True, "cuda_ready": False})
        with patch("realtime_audio_translator.gui.append_app_log"), patch("realtime_audio_translator.gui.save_config_state"), patch("realtime_audio_translator.gui.RealtimeEngine") as engine:
            app._start_checked(app.config.copy(), Path("models"), (check, MODEL_READY, False))
            engine.assert_not_called()
            dict(app._show_text_dialog.call_args.args[2])["仍要開始（只有原文）"]()
            engine.assert_called_once()

    def test_speech_recognition_failure_shows_the_cause(self):
        from realtime_audio_translator.app_controller import TaskResult

        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app.engine = None
        app.vars = {}
        app.mode_text = Mock()
        app.status = Mock(get=Mock(return_value="runtime 未通過完整性驗證：C:/runtime"))
        app._last_engine = SimpleNamespace(running=False, config={"last_asr_failed": True, "last_error": "old"})
        with patch("realtime_audio_translator.gui.save_config_state"):
            app._engine_started(TaskResult())
        issue = next(item for item in collect_diagnostics(app._with_session_state(app.config.copy()), Path()) if item.code == "asr_runtime_failed")
        self.assertIn("未通過完整性驗證", issue.detail)

    def test_unwritable_state_file_is_reported_without_raising(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app.vars = {}
        app.mode_text = Mock()
        app.status = Mock()
        with patch("realtime_audio_translator.gui.save_config_state", side_effect=OSError("locked")), self.assertLogs("realtime_audio_translator.gui", "WARNING"):
            app._set_last_error("x")
        self.assertIn("locked", app.status.set.call_args.args[0])

    def test_logs_open_and_are_named_at_the_real_app_log(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        issue = DiagnosticIssue("recent_error", "warning", "t", "d", "f", "open_logs")
        with tempfile.TemporaryDirectory() as tmp, patch("realtime_audio_translator.gui.APP_DIR", Path(tmp)), patch("realtime_audio_translator.gui.subprocess.Popen") as popen:
            app._open_logs()
            self.assertIn(str(Path(tmp) / "logs" / "app.log"), app._diagnostic_message([issue]))
            popen.assert_called_once_with(["explorer", str(Path(tmp) / "logs")])

    def test_diagnostics_dialog_stays_open_except_for_actions_with_their_own_dialog(self):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app._show_text_dialog = Mock()
        issues = [DiagnosticIssue(action, "error", "", "", "", action) for action in ("download_model", "audio_settings")]
        app._show_diagnostics("x", issues)
        keep = {label: any(rest) for label, _callback, *rest in app._show_text_dialog.call_args.args[2]}
        self.assertEqual(keep, {"下載模型": True, diagnostic_action_label("audio_settings"): False, "設定指南": False})

    def test_dialog_actions_and_status_fit_the_window(self):
        import tkinter as tk

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        root.withdraw()
        try:
            root.config = DEFAULT_CONFIG.copy()
            root.status = tk.StringVar(root, "ready")
            root._px = lambda value: round(value)
            root._t = lambda message: message
            root._run_dialog_action = lambda window, callback: TranslatorApp._run_dialog_action(root, window, callback)
            called = []
            with patch.object(tk.Toplevel, "transient"), patch.object(tk.Toplevel, "grab_set"):
                TranslatorApp._show_text_dialog(root, "t", "m", [("keep", lambda: called.append("keep"), True), ("close", lambda: called.append("close"))])
            window = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
            window.geometry("+-9000+-9000")
            window.update()

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            for child in widgets(window):
                self.assertLessEqual(child.winfo_rooty() + child.winfo_height(), window.winfo_rooty() + window.winfo_height())
            buttons = {child.cget("text"): child for child in widgets(window) if child.winfo_class() == "TButton"}
            buttons["keep"].invoke()
            self.assertTrue(window.winfo_exists())
            buttons["close"].invoke()
            self.assertFalse(window.winfo_exists())
            self.assertEqual(called, ["keep", "close"])
        finally:
            root.destroy()

    def test_overlay_wraps_long_text_and_grows_upward_without_drift(self):
        import tkinter as tk
        from realtime_audio_translator.gui import Overlay

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        root.withdraw()
        moved = Mock()
        try:
            with patch("realtime_audio_translator.gui._work_area", return_value=(-9000, -9000, -7000, -8000)):
                overlay = Overlay(root, False, 1, 18, x=-8900, y=-8300, moved=moved)
                root.update()

                def box():
                    return overlay.winfo_x(), overlay.winfo_y(), overlay.winfo_width(), overlay.winfo_height()

                rest = box()
                bottom = rest[1] + rest[3]
                long_text = "這是一段很長的字幕內容" * 20
                for _ in range(3):
                    overlay.update_lines(long_text, long_text)
                    root.update()
                    tall = box()
                    self.assertGreater(tall[3], rest[3])
                    self.assertEqual((tall[0], tall[2], tall[1] + tall[3]), (rest[0], rest[2], bottom))
                    self.assertLessEqual(overlay.labels[0].winfo_reqwidth(), rest[2])
                    self.assertGreaterEqual(overlay.labels[1].winfo_height(), overlay.labels[1].winfo_reqheight())
                    with patch.object(overlay, "geometry", wraps=overlay.geometry) as geometry:
                        overlay.update_lines(long_text, long_text)
                        geometry.assert_not_called()
                    overlay.clear_lines()
                    root.update()
                    self.assertEqual(box(), rest)

                overlay.update_lines(long_text, long_text)
                root.update()
                tall = box()
                overlay._start_drag(SimpleNamespace(x_root=100, y_root=100))
                overlay._drag_to(SimpleNamespace(x_root=150, y_root=70))
                overlay._finish_drag()
                root.update()
                self.assertEqual(box(), (tall[0] + 50, tall[1] - 30, tall[2], tall[3]))
                overlay.clear_lines()
                root.update()
                self.assertEqual(box(), (rest[0] + 50, rest[1] - 30, rest[2], rest[3]))
                moved.assert_called_once_with(rest[0] + 50, rest[1] - 30)

                overlay.update_lines("字" * 9000)
                root.update()
                self.assertEqual((overlay.winfo_y(), overlay.winfo_height()), (-9000, 1000))
        finally:
            root.destroy()

    def test_main_reports_second_instance_and_unreadable_settings(self):
        from realtime_audio_translator import gui

        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "config" / "settings.json"
            settings.parent.mkdir()
            settings.write_text('{"settings": {"app_language": "en"}}', encoding="utf-8")
            with patch.object(gui, "APP_DIR", Path(tmp)), patch("ctypes.windll", create=True), patch.object(gui, "configure_logging") as configure, patch.object(gui.tk, "Tk") as window, patch.object(gui, "messagebox") as box, patch.object(gui, "acquire_single_instance", return_value=None) as acquire:
                gui.main()
                self.assertIn("already running", box.showinfo.call_args.args[1])
                configure.assert_not_called()

                acquire.return_value = object()
                for error in (OSError("locked"), ValueError("damaged")):
                    with patch.object(gui, "load_config", side_effect=error), self.assertLogs("realtime_audio_translator.gui", "ERROR"):
                        gui.main()
                    self.assertIn(str(error), box.showerror.call_args.args[1])
                    self.assertIn("settings.json", box.showerror.call_args.args[1])
                configure.assert_called_with(Path(tmp))
                self.assertEqual(window.call_count, 3)

    def test_tk_callback_errors_go_to_the_log(self):
        app = TranslatorApp.__new__(TranslatorApp)
        with self.assertLogs("realtime_audio_translator.gui", "ERROR") as logs:
            app.report_callback_exception(ValueError, ValueError("bad callback"), None)
        self.assertIn("bad callback", logs.output[0])

    def test_every_tool_button_belongs_to_exactly_one_group(self):
        import re
        from realtime_audio_translator.gui import SESSION_BUTTON_TEXTS, TOOL_GROUP_BY_TEXT, TOOL_GROUPS

        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        build_source = gui_source[gui_source.index("        for text, command in ("):gui_source.index("            parent = self._session_frame")]
        texts = re.findall(r'^\s+\("([^"]+)",', build_source, re.M)
        grouped = [text for _title, group in TOOL_GROUPS for text in group]

        self.assertEqual(len(grouped), len(set(grouped)))
        self.assertEqual(set(grouped), set(texts) - SESSION_BUTTON_TEXTS)
        self.assertTrue(all(text in TOOL_GROUP_BY_TEXT for text in grouped))

    def test_quit_button_stops_engine_and_closes_window(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        self.assertIn('("離開", self._quit)', gui_source)
        self.assertIn('self.protocol("WM_DELETE_WINDOW", self._quit)', gui_source)

        app = TranslatorApp.__new__(TranslatorApp)
        calls = []

        class Engine:
            def stop(self):
                calls.append("stop")
                return "已停止"

        class Controller:
            engine = Engine()
            busy = False

            def cancel(self, name=None):
                return 0

            def stop_engine(self, done):
                value = self.engine.stop()
                self.engine = None
                done(SimpleNamespace(value=value, error=None))

        app.controller = Controller()
        app.status = Mock()
        app._engine_events = queue.Queue()
        app.destroy = lambda: calls.append("destroy")
        app.after = lambda _delay, callback: callback()

        app._quit()

        self.assertEqual(calls, ["stop", "destroy"])

    def test_stop_discards_queued_engine_callbacks(self):
        app = TranslatorApp.__new__(TranslatorApp)
        engine = type("Engine", (), {"stop": lambda self: "已停止"})()
        app.controller = SimpleNamespace(
            engine=engine,
            cancel=Mock(),
            stop_engine=lambda done: done(SimpleNamespace(value=engine.stop(), error=None)),
        )
        app._engine_events = queue.Queue()
        app._post_ui("overlay", "stale", "", engine=app.engine)
        app._closing = False
        statuses = []
        app._engine_status = statuses.append
        app.after = lambda *_args: None

        app._stop()
        app.controller.engine = None
        app._drain_ui_events()

        self.assertTrue(app._engine_events.empty())
        self.assertEqual(statuses, ["已停止"])

    def test_gui_exposes_scenarios_and_diagnostics(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        service_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "app_services.py").read_text(encoding="utf-8")

        self.assertIn('("場景", "scenario")', gui_source)
        self.assertIn("SCENARIO_CHOICES", gui_source)
        self.assertIn("tuple(self._t(scenario_label(key)) for key in SCENARIO_CHOICES)", gui_source)
        self.assertIn('config["scenario"] = next(', gui_source)
        self.assertIn('("套用場景", self._apply_scenario)', gui_source)
        self.assertIn('("自動優化", self._optimize_settings)', gui_source)
        self.assertIn('("一鍵診斷", self._run_diagnostics)', gui_source)
        self.assertIn('("下載離線翻譯模型", self._download_translation_models)', gui_source)
        self.assertIn("download_translation_models", gui_source)
        self.assertIn("def _show_first_run_wizard", gui_source)
        self.assertIn("first_run_setup_action", gui_source)
        self.assertIn("self._optimize_settings()", gui_source)
        self.assertIn('name == "scenario" else self._save()', gui_source)
        self.assertIn('self.vars["setup_guide_shown"].set("True")', gui_source)
        self.assertIn("def _show_diagnostics", gui_source)
        self.assertIn("def _show_text_dialog", gui_source)
        self.assertIn("ttk.Scrollbar", gui_source)
        self.assertIn('text=self._t("關閉視窗")', gui_source)
        self.assertIn("def _run_diagnostic_action", gui_source)
        self.assertIn("webbrowser.open(UPSTREAM_RUNTIME_RELEASE_URL)", gui_source)
        self.assertIn("collect_diagnostics", service_source)

        self.assertIn("問題名稱", gui_source)
        self.assertIn("可能原因", gui_source)
        self.assertIn("自動檢查結果", gui_source)
        self.assertIn("建議修復步驟", gui_source)
        self.assertIn("一鍵修復按鈕", gui_source)
        self.assertIn("進階日誌", gui_source)
        self.assertIn("SEVERITY_LABELS", gui_source)
        self.assertIn("錯誤", gui_source)
        self.assertIn("path=log_path(APP_DIR)", gui_source)
        self.assertIn("plan_session", gui_source)
        self.assertIn('config["last_cuda_devices"] = devices', gui_source)
        self.assertIn('config["last_vram_gb"] = vram_gb', gui_source)
        self.assertIn("def _start_checked", gui_source)
        self.assertIn('("檢查更新", self._check_updates)', gui_source)
        self.assertIn("latest_release_tag", service_source)

    def test_gui_links_to_upstream_runtime_and_can_import_it(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        service_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "app_services.py").read_text(encoding="utf-8")

        self.assertIn('("下載上游 runtime", lambda: webbrowser.open(UPSTREAM_RUNTIME_RELEASE_URL))', gui_source)
        self.assertIn("UPSTREAM_RUNTIME_RELEASE_URL", gui_source)
        self.assertIn("install_runtime_from", service_source)
        self.assertNotIn("download_runtime", gui_source)

    def test_auto_optimize_before_start_only_reports_recommendations(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        start_source = gui_source[gui_source.index("    def _start(self)"):gui_source.index("    def _start_checked")]

        self.assertIn("self._submit(", start_source)
        self.assertNotIn("runtime_status(", start_source)

    @patch("realtime_audio_translator.gui.messagebox.askyesno", return_value=False)
    def test_optimize_settings_keeps_preferences_when_preview_is_rejected(self, askyesno):
        app = TranslatorApp.__new__(TranslatorApp)
        before = DEFAULT_CONFIG.copy()
        before["performance_mode"] = "quality"
        after = before.copy()
        after["performance_mode"] = "low_latency"
        recommendation = SimpleNamespace(code="reduce_latency", title="降低字幕延遲", detail="延遲偏高", changes={"performance_mode": "low_latency"})
        calls = []
        app.status = type("Status", (), {"set": lambda _self, value: calls.append(("status", value))})()
        app.config = before.copy()
        app._load_config_into_widgets = lambda config: calls.append(("load", config))
        app._save = lambda: calls.append(("save", None))

        decision = SimpleNamespace(config=after, issues=[], recommendations=[recommendation], summary="建議 1 項")
        with patch("realtime_audio_translator.gui.save_config_state"):
            app._optimization_ready(before, (decision, 0, 0))

        askyesno.assert_called_once()
        self.assertNotIn("load", [call[0] for call in calls])
        self.assertNotIn("save", [call[0] for call in calls])
        self.assertIn(("status", "已保留原設定"), calls)

    @patch("realtime_audio_translator.gui.messagebox.askyesno", return_value=True)
    def test_optimize_settings_persists_only_after_preview_is_accepted(self, askyesno):
        app = TranslatorApp.__new__(TranslatorApp)
        before = DEFAULT_CONFIG.copy()
        after = before | {"performance_mode": "low_latency"}
        recommendation = SimpleNamespace(title="降低字幕延遲", detail="延遲偏高")
        calls = []
        app.status = type("Status", (), {"set": lambda _self, value: calls.append(("status", value))})()
        app.config = before.copy()
        app._load_config_into_widgets = lambda config: calls.append(("load", config))
        app._save = lambda: calls.append(("save", None))

        decision = SimpleNamespace(config=after, recommendations=[recommendation], summary="建議 1 項")
        with patch("realtime_audio_translator.gui.save_config_state"):
            app._optimization_ready(before, (decision, 0, 0))

        askyesno.assert_called_once()
        self.assertEqual(calls[0], ("load", after))
        self.assertEqual(calls[1], ("save", None))

    def test_latency_seconds_value_accepts_bad_values(self):
        self.assertEqual(latency_seconds_value("4.2"), 4.2)
        self.assertIsNone(latency_seconds_value(""))

    def test_status_message_error_detection(self):
        self.assertTrue(status_message_is_error("找不到 runtime：faster-whisper-xxl.exe"))
        self.assertTrue(status_message_is_error("對方：翻譯失敗：timeout"))
        self.assertTrue(status_message_is_error("沒有可用音訊裝置"))
        self.assertTrue(status_message_is_error("Speaker: translation failed: timeout"))
        self.assertFalse(status_message_is_error("執行中"))
        for language in ("zh-TW", "en"):
            reason = translate(language, "辨識以相容模式執行，速度較慢：{reason}", reason="Library cublas64_12.dll is not found")
            self.assertFalse(status_message_is_error(translate(language, "執行中") + "；" + reason))
            self.assertTrue(status_message_is_error(translate(language, "部分可用；{sources}擷取失敗；請停止後重新啟動", sources="x") + "；" + reason))

    def test_diagnostic_action_label_shows_user_button_names(self):
        self.assertEqual(diagnostic_action_label("open_runtime"), "開啟 runtime 資料夾 / 下載 runtime")
        self.assertEqual(diagnostic_action_label("download_model"), "下載模型")
        self.assertEqual(diagnostic_action_label("open_logs"), "開啟紀錄")
        self.assertEqual(diagnostic_action_label("unknown"), "unknown")

    def test_performance_mode_controls_segment_seconds(self):
        self.assertEqual(PERFORMANCE_CHOICES, ("low_latency", "balanced", "quality", "offline_light"))
        self.assertLess(performance_segment_seconds("low_latency"), performance_segment_seconds("quality"))
        self.assertEqual(performance_segment_seconds("offline_light"), 2.5)
        self.assertEqual(performance_segment_seconds("bad"), performance_segment_seconds("balanced"))

    def test_simple_mode_hides_advanced_settings(self):
        simple = visible_setting_keys(False)
        advanced = visible_setting_keys(True)
        self.assertIn("source_language", simple)
        self.assertIn("scenario", simple)
        self.assertIn("speaker_device", simple)
        self.assertIn("microphone_device", simple)
        self.assertIn("tts_output_device", simple)
        self.assertIn("virtual_mic_input_device", simple)
        self.assertNotIn("performance_mode", simple)
        self.assertNotIn("local_translate_url", simple)
        self.assertNotIn("model", simple)
        self.assertNotIn("speaker_tts_output_device", simple)
        self.assertNotIn("runtime_dir", simple)
        self.assertNotIn("provider", simple)
        self.assertNotIn("tts_provider", simple)
        self.assertNotIn("translation_style", simple)
        self.assertIn("performance_mode", advanced)
        self.assertIn("model", advanced)
        self.assertIn("runtime_dir", advanced)
        self.assertIn("provider", advanced)
        self.assertIn("tts_provider", advanced)
        self.assertIn("translation_style", advanced)
        self.assertNotIn("google_service_account_json", simple)
        self.assertIn("google_service_account_json", advanced)

    def test_simple_mode_hides_advanced_buttons(self):
        buttons = [
            "設定精靈",
            "重新整理",
            "套用場景",
            "自動優化",
            "下載模型",
            "一鍵診斷",
            "測試 API",
            "開啟程式資料夾",
            "測試虛擬麥克風",
            "測試喇叭",
            "測試 TTS",
            "測試麥克風",
            "測試字幕",
            "開始",
            "停止",
            "修復本機翻譯",
            "清除快取",
            "開啟紀錄",
            "清除紀錄",
            "清除本機資料",
            "按住說話",
        ]

        simple = visible_button_texts(buttons, False)
        advanced = visible_button_texts(buttons, True)

        self.assertEqual(simple, ["設定精靈", "重新整理", "一鍵診斷", "測試虛擬麥克風", "測試麥克風", "開始", "停止", "開啟紀錄"])
        self.assertIn("重新整理", simple)
        self.assertNotIn("套用場景", simple)
        self.assertNotIn("自動優化", simple)
        self.assertNotIn("下載模型", simple)
        self.assertNotIn("測試 API", simple)
        self.assertNotIn("測試喇叭", simple)
        self.assertNotIn("測試 TTS", simple)
        self.assertNotIn("測試字幕", simple)
        self.assertNotIn("開啟程式資料夾", simple)
        self.assertNotIn("修復本機翻譯", simple)
        self.assertNotIn("清除快取", simple)
        self.assertIn("開啟紀錄", simple)
        self.assertNotIn("清除紀錄", simple)
        self.assertNotIn("清除本機資料", simple)
        self.assertNotIn("按住說話", simple)
        self.assertEqual(advanced, buttons)

    def test_gui_can_add_glossary_term(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertIn('("新增術語", self._add_glossary_term)', gui_source)
        self.assertIn('("修正上次翻譯", self._fix_last_translation)', gui_source)
        self.assertIn("last_source_text", gui_source)
        self.assertIn("simpledialog.askstring", gui_source)
        self.assertIn("是否將這個修正加入術語表？", gui_source)
        self.assertIn("add_glossary_term", gui_source)

    def test_overlay_clipboard_text_joins_visible_lines(self):
        self.assertEqual(overlay_clipboard_text("speaker", "mine"), "speaker\nmine")
        self.assertEqual(overlay_clipboard_text("", "mine"), "mine")
        self.assertEqual(overlay_clipboard_text("speaker", ""), "speaker")

    def test_overlay_opacity_value_is_bounded(self):
        self.assertEqual(overlay_opacity_value("0.7"), 0.7)
        self.assertEqual(overlay_opacity_value("bad"), 0.86)
        self.assertEqual(overlay_opacity_value("0.1"), 0.2)
        self.assertEqual(overlay_opacity_value("2"), 1.0)

    def test_overlay_font_size_value_is_bounded(self):
        self.assertEqual(overlay_font_size_value("24"), 24)
        self.assertEqual(overlay_font_size_value("bad"), 18)
        self.assertEqual(overlay_font_size_value("8"), 12)
        self.assertEqual(overlay_font_size_value("80"), 48)

    def test_overlay_hold_seconds_value_is_bounded(self):
        self.assertEqual(overlay_hold_seconds_value("5"), 5.0)
        self.assertEqual(overlay_hold_seconds_value("bad"), 8.0)
        self.assertEqual(overlay_hold_seconds_value("0"), 1.0)
        self.assertEqual(overlay_hold_seconds_value("99"), 60.0)

    def test_overlay_visibility_action(self):
        self.assertEqual(overlay_visibility_action(True), "show")
        self.assertEqual(overlay_visibility_action(False), "hide")

    def test_subtitle_updates_allowed_respects_pause(self):
        self.assertTrue(subtitle_updates_allowed(False))
        self.assertFalse(subtitle_updates_allowed(True))

    def test_swap_language_values(self):
        self.assertEqual(swap_language_values("zh", "en"), ("en", "zh"))
        self.assertEqual(swap_language_values("auto", "zh"), ("auto", "zh"))

        app = TranslatorApp.__new__(TranslatorApp)
        source = Mock()
        source.get.return_value = "auto"
        app.vars = {"source_language": source, "target_language": Mock()}
        app.config = DEFAULT_CONFIG.copy()
        app.status = Mock()
        app._save = Mock()

        app._swap_languages()

        app.status.set.assert_called_once_with("自動偵測來源語言時無法交換；請先選擇固定來源語言")
        app._save.assert_not_called()

    def test_safe_target_language_rejects_auto(self):
        self.assertEqual(safe_target_language("ja", "zh"), "ja")
        self.assertEqual(safe_target_language("auto", "zh"), "zh")

    def test_language_lock_uses_last_detected_language_only_from_auto(self):
        self.assertEqual(language_lock_value("auto", "en"), "en")
        self.assertEqual(language_lock_value("auto", "en", "en"), "auto")
        self.assertEqual(language_lock_value("zh", "en"), "zh")
        self.assertEqual(language_lock_value("auto", ""), "auto")
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        self.assertIn('("鎖定語言", self._lock_language)', gui_source)

    def test_language_choices_cover_mvp_languages(self):
        self.assertEqual(LANGUAGE_CHOICES, ("auto", "zh", "en", "ja", "ko"))
        self.assertEqual(TARGET_LANGUAGE_CHOICES, ("zh", "en", "ja", "ko"))
        app = TranslatorApp.__new__(TranslatorApp)
        for language, auto_label in (("zh-TW", "自動偵測 (auto)"), ("en", "Auto detect (auto)")):
            app.config = {"app_language": language}
            self.assertEqual(app._language_label("auto"), auto_label)
            self.assertEqual(app._language_label("ja"), "日本語 (ja)")
        self.assertEqual(app._language_label("xx"), "xx")
        for code in (*LANGUAGE_CHOICES, "zh-TW", "xx"):
            self.assertEqual(language_value(app._language_label(code)), code)
        self.assertEqual(language_value(" zh "), "zh")
        from realtime_audio_translator.config import SETTING_CHOICES
        from realtime_audio_translator.gui import CHOICE_NAMES

        app.config = {"app_language": "en"}
        self.assertEqual(app._choice_label("performance_mode", "low_latency"), "Low latency (low_latency)")
        for key, names in CHOICE_NAMES.items():
            self.assertEqual(set(names), SETTING_CHOICES[key])
            for code in names:
                self.assertEqual(language_value(app._choice_label(key, code)), code)


    def test_language_settings_show_names_but_store_codes(self):
        import tkinter as tk

        app = TranslatorApp.__new__(TranslatorApp)
        app.config = dict(DEFAULT_CONFIG, app_language="en", source_language="ja", target_language="zh")
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        try:
            app._build_variables()
            self.assertEqual(app.vars["source_language"].get(), "日本語 (ja)")
            self.assertEqual(app.vars["app_language"].get(), "English (en)")
            app._device_id_by_label = {}
            config = app._config_from_vars()
            self.assertEqual((config["app_language"], config["source_language"], config["target_language"]), ("en", "ja", "zh"))
            app.status = Mock()
            app._save = Mock(return_value=True)
            app._swap_languages()
            self.assertEqual((app.vars["source_language"].get(), app.vars["target_language"].get()), ("中文 (zh)", "日本語 (ja)"))
        finally:
            root.destroy()


    def test_troubleshooting_actions_cover_common_setup_issues(self):
        self.assertEqual(troubleshooting_action("speaker_audio"), ("open", "ms-settings:sound"))
        self.assertEqual(troubleshooting_action("mic_output"), ("open", "https://vb-audio.com/Cable/"))
        self.assertEqual(troubleshooting_action("subtitles"), ("overlay", "show"))
        self.assertEqual(troubleshooting_action("local_translation"), ("open", "https://github.com/LibreTranslate/LibreTranslate"))

    def test_provider_choices_are_fixed(self):
        self.assertEqual(PROVIDER_CHOICES, ("local", "google", "openai"))
        self.assertEqual(TTS_PROVIDER_CHOICES, ("local", "google", "openai"))

    def test_mode_notice_discloses_cloud_api_cost_risk(self):
        import realtime_audio_translator.gui as gui_module

        self.assertTrue(gui_module.cloud_activation_requires_confirmation("local", "local", "google", "local"))
        self.assertTrue(gui_module.cloud_activation_requires_confirmation("local", "google", "local", "openai"))
        self.assertFalse(gui_module.cloud_activation_requires_confirmation("local", "local", "local", "local"))
        self.assertFalse(gui_module.cloud_activation_requires_confirmation("google", "local", "local", "local"))

        cloud_notice = mode_notice("google", "openai")
        self.assertIn("目前模式：雲端 API 模式", cloud_notice)
        self.assertIn("目前供應商：Google, OpenAI", cloud_notice)
        self.assertIn("可能傳送到第三方服務", cloud_notice)
        self.assertIn("可能依 API 供應商產生費用", cloud_notice)

        local_notice = mode_notice("local", "local", False, "")
        self.assertIn("目前模式：本機免費模式", local_notice)
        self.assertIn("語音是否上傳：否", local_notice)
        self.assertIn("是否可能產生 API 費用：否", local_notice)
        self.assertIn("對話紀錄：關閉", local_notice)
        self.assertIn("本機翻譯 URL 未設定", local_notice)
        self.assertIn("對話紀錄：開啟", mode_notice("local", "local", True))

    def test_conversation_log_notice_shows_content_location_usage_and_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG | {
                "record_logs": True,
                "log_dir": tmp,
                "conversation_log_content": "translation",
                "conversation_log_retention_days": 14,
                "conversation_log_max_mb": 50,
            }

            notice = conversation_log_notice(config)

            self.assertIn("僅譯文", notice)
            self.assertIn(tmp, notice)
            self.assertIn("目前用量：0.0 MB", notice)
            self.assertIn("保留：14 天", notice)
            self.assertIn("容量上限：50 MB", notice)

    @patch("realtime_audio_translator.gui.save_config")
    @patch("realtime_audio_translator.gui.messagebox.askyesno", return_value=False)
    def test_save_keeps_logging_off_when_session_consent_is_rejected(self, askyesno, save):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app._log_consent_granted = False
        candidate = DEFAULT_CONFIG | {"record_logs": True}
        app._config_from_vars = lambda: candidate
        app.record_logs = Mock()
        app.status = Mock()
        app.mode_text = Mock()
        app.engine = None
        app._mode_text = lambda: "mode"

        self.assertTrue(app._save())

        askyesno.assert_called_once()
        self.assertIn("本次執行", askyesno.call_args.args[1])
        app.record_logs.set.assert_called_once_with(False)
        self.assertFalse(app.config["record_logs"])
        save.assert_called_once()

    @patch("realtime_audio_translator.gui.save_config")
    @patch("realtime_audio_translator.gui.messagebox.askyesno", return_value=True)
    def test_save_persists_logging_only_after_session_consent(self, askyesno, save):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app._log_consent_granted = False
        candidate = DEFAULT_CONFIG | {"record_logs": True}
        app._config_from_vars = lambda: candidate
        app.record_logs = Mock()
        app.status = Mock()
        app.mode_text = Mock()
        app.engine = None
        app._mode_text = lambda: "mode"

        self.assertTrue(app._save())

        askyesno.assert_called_once()
        self.assertTrue(app._log_consent_granted)
        save.assert_called_once()

        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")
        self.assertIn("messagebox.askyesno", gui_source)
        self.assertIn("cloud_activation_requires_confirmation", gui_source)
        self.assertIn('config["cloud_api_enabled"] = cloud_enabled', gui_source)
        self.assertIn("啟用本次對話紀錄？", gui_source)

    @patch("realtime_audio_translator.gui.save_config")
    def test_language_change_is_persisted_and_requires_restart(self, save):
        app = TranslatorApp.__new__(TranslatorApp)
        app.config = DEFAULT_CONFIG.copy()
        app._config_from_vars = lambda: DEFAULT_CONFIG | {"app_language": "en"}
        app._log_consent_granted = False
        app.status = Mock()
        app.mode_text = Mock()
        app.engine = None
        app._mode_text = lambda: "mode"

        self.assertTrue(app._save())

        self.assertEqual(app.config["app_language"], "en")
        app.status.set.assert_called_with("Interface language changed; restart the app to apply it completely")
        save.assert_called_once()

    def test_main_status_summary_shows_required_main_screen_state(self):
        config = DEFAULT_CONFIG.copy()
        config["scenario"] = "discord_chat"
        config["source_language"] = "en"
        config["target_language"] = "zh"
        config["speaker_device"] = "Speakers"
        config["microphone_device"] = "Microphone"
        config["tts_output_device"] = "CABLE Input"
        config["overlay_visible"] = True
        config["tts_enabled"] = True
        config["virtual_mic_enabled"] = False
        config["last_latency_seconds"] = "1.75"
        config["last_error"] = "找不到模型"

        summary = main_status_summary(config)

        for text in ("目前場景：Discord 聊天", "輸入音源：Speakers / Microphone", "輸出音源：CABLE Input", "來源語言：en", "目標語言：zh", "字幕：開啟", "TTS：開啟", "虛擬麥克風：關閉", "延遲：1.75s", "錯誤提示：找不到模型"):
            self.assertIn(text, summary)

    def test_readme_and_release_notes_mention_cloud_api_confirmation(self):
        readme = Path("README.md").read_text(encoding="utf-8")
        notes = Path("docs/RELEASE_NOTES.md").read_text(encoding="utf-8")

        for text in (readme, notes):
            self.assertIn("Google 或 OpenAI", text)
            self.assertIn("可能產生費用", text)


if __name__ == "__main__":
    unittest.main()
