import logging
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .asr import AudioTranscriber
from .audio import AudioSegment, DeviceResolutionError, SegmentWorker, WorkerHealth, discard_audio_segment, find_device, list_audio_devices, same_device_identity, segmentation_policy, virtual_mic_recaptures_tts
from .ai_confidence import build_quality_snapshot, format_quality_status
from .chinese import to_traditional
from .config import APP_DIR, DEFAULT_CONFIG, STATE_KEYS, TARGET_LANGUAGE_CHOICES, save_config_state, validate_language_pair
from .logbook import ConversationLog
from .localization import translate, translate_known
from .models import models_dir
from .offline_translation import OfflineTranslationRegistry, language_code
from .performance import FIRST_SUBTITLE_P50, FIRST_SUBTITLE_P95, FIRST_SUBTITLE_P99, LatencyWindow
from .providers import HttpClient, TextToSpeech, TranslationResult, Translator
from .tts import LocalVoiceUnavailable, play_linear16


# Spoken text stays in memory for "fix last translation"; it is never written to state.json.
MEMORY_ONLY_STATE_KEYS = frozenset({"last_source_text", "last_translated_text"})

TTS_QUEUE_SIZE = 3
# Captured sound this long after translated speech still counts as its echo.
ECHO_TAIL_SECONDS = 0.3

OverlayCallback = Callable[[str, str], None]
StatusCallback = Callable[[str], None]


@dataclass
class PipelineContext:
    config: dict
    translator: Translator
    tts: TextToSpeech
    metrics: dict = field(default_factory=dict)


@dataclass
class TtsTask:
    direction: str
    translated: str
    target: str
    device: str
    session: str | None
    timing: dict
    cancel: threading.Event


def direction_label(direction: str, language: str = "zh-TW") -> str:
    return translate(language, "喇叭" if direction == "speaker" else "麥克風")


def drain_queue(items) -> int:
    removed = 0
    while True:
        try:
            item = items.get_nowait()
            if isinstance(item, Path):
                discard_audio_segment(item)
            removed += 1
        except queue.Empty:
            return removed


def overlay_text_from_config(original: str, translated: str, source_language: str, target_language: str, config: dict) -> str:
    lines = []
    if config.get("show_original_text"):
        lines.append(f"{source_language}: {original}" if config.get("show_language_labels") else original)
    if config.get("show_translated_text", True):
        lines.append(f"{target_language}: {translated}" if config.get("show_language_labels") else translated)
    return "\n".join(line for line in lines if line)


def audio_devices_overlap(left: str, right: str) -> bool:
    return same_device_identity(left, right)


def same_physical_output(left: int, right: int) -> bool:
    """Compare two output indexes, also across host APIs, which list the same endpoint separately."""
    outputs = [device for device in list_audio_devices() if device["output_channels"] > 0]

    def endpoint(index: int) -> dict | None:
        device = next((item for item in outputs if item["index"] == index), None)
        if device and device["hostapi"] in {"MME", "Windows DirectSound"}:
            # The first entry of these host APIs is an alias of the system default output.
            if device is next(item for item in outputs if item["hostapi"] == device["hostapi"]):
                default = find_device("", want_output=True)
                return next((item for item in outputs if item["index"] == default), None)
        return device

    first, second = endpoint(left), endpoint(right)
    if first is None or second is None:
        return left == right
    if first["hostapi"] == second["hostapi"]:
        return first["index"] == second["index"]
    # MME cuts names to 31 characters.
    return first["name"].startswith(second["name"]) or second["name"].startswith(first["name"])


def safe_target_language(language: str, fallback: str) -> str:
    return language if language in TARGET_LANGUAGE_CHOICES else fallback


def trim_transcript_overlap(previous: str, current: str) -> str:
    if not previous or not current:
        return current
    use_words = " " in previous or " " in current or (previous + current).isascii()
    left = previous.split() if use_words else list(previous)
    right = current.split() if use_words else list(current)
    for count in range(min(len(left), len(right)), 0, -1):
        if [part.casefold() for part in left[-count:]] == [part.casefold() for part in right[:count]]:
            # One CJK character or one short word can repeat by chance.
            if count < 2 and not (use_words and len(right[0]) >= 5):
                return current
            remainder = right[count:]
            return " ".join(remainder) if use_words else "".join(remainder)
    return current


class RealtimeEngine:
    def __init__(self, repo_root: Path, config: dict, overlay: OverlayCallback, status: StatusCallback, state_root: Path | None = None):
        self.repo_root = repo_root
        self.config = config
        self.overlay = overlay
        self.status = status
        self.state_root = state_root
        self.running = False
        self.stop_pending = False
        self._closed = False
        self.paused = False
        self._resumed_perf = 0.0
        self.virtual_mic_muted = bool(config.get("start_virtual_mic_muted", False))
        self.speaker_translation_muted = False
        self._session: str | None = None
        self._audio_timeline_started_perf: float | None = None
        self._cancel = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._callback_lock = threading.Lock()
        self._metrics_lock = threading.Lock()
        self._health_lock = threading.Lock()
        self._tts_queue_lock = threading.Lock()
        self._state_write_lock = threading.Lock()
        self._dirty_state_keys: set[str] = set()
        self._virtual_mic_cancel = threading.Event()
        self._speaker_translation_cancel = threading.Event()
        if self.virtual_mic_muted:
            self._virtual_mic_cancel.set()
        self._tts_queues: dict[str, queue.Queue] = {}
        self._dropped_tts: dict[str, int] = {}
        self._missing_voice_languages: set[str] = set()
        self._speaker_capture_device: int | None = None
        # [start, end] perf_counter spans of speech played into the captured output; end is None while playing.
        self._echo_windows: deque[list] = deque(maxlen=32)
        self._echo_reported = False
        self._latencies = LatencyWindow()
        self._subtitle_latencies = LatencyWindow()
        self.threads: list[threading.Thread] = []
        self.workers: list[SegmentWorker] = []
        self.capture_health: dict[str, WorkerHealth] = {}
        self._active_directions: set[str] = set()
        self._starting_directions = False
        self.log = self._new_conversation_log(config)
        self._retired_logs: list[ConversationLog] = []
        self._retired_log_drops = 0
        self._retired_log_error: str | None = None
        self.pipelines: dict[str, PipelineContext] = {}
        self.offline_translation_registry: OfflineTranslationRegistry | None = None
        self.transcriber: AudioTranscriber | None = None

    def _t(self, message: str, **values) -> str:
        return translate(self.config.get("app_language"), message, **values)

    def start(self) -> None:
        with self._lifecycle_lock:
            if self.running or self._closed:
                return
            self._session = uuid.uuid4().hex
            session = self._session
            self._cancel = threading.Event()
            self._virtual_mic_cancel = threading.Event()
            self._speaker_translation_cancel = threading.Event()
            if self.virtual_mic_muted:
                self._virtual_mic_cancel.set()
            if self.speaker_translation_muted:
                self._speaker_translation_cancel.set()
            with self._tts_queue_lock:
                self._tts_queues = {}
                self._dropped_tts = {}
            self._missing_voice_languages = set()
            self._speaker_capture_device = None
            self._echo_windows.clear()
            self._echo_reported = False
            self.running = True
        try:
            validate_language_pair(self.config)
        except ValueError as exc:
            self.running = False
            if self._session == session:
                self.status(translate_known(self.config.get("app_language"), str(exc)))
            return
        if self.config.get("provider") == "local" and not self.config.get("local_translate_url", "").strip():
            try:
                self.offline_translation_registry = OfflineTranslationRegistry(self.config)
            except Exception as exc:
                self.running = False
                if self._session == session:
                    self.status(self._t("離線翻譯模型載入失敗：{error}", error=exc))
                return
        session_counters = {"last_provider_error_count": 0, "last_rate_limit_count": 0, "last_max_queue_depth": 0, "last_dropped_segments": 0, "last_source_text": "", "last_translated_text": ""}
        self.config.update(session_counters)
        # Writing the cleared text keys also removes spoken text that older versions stored.
        self._save_state(set(session_counters), include_memory_only=True)
        model_load_started = time.perf_counter()
        try:
            transcriber = AudioTranscriber(
                self.repo_root,
                self.config["model"],
                models_dir(self.config),
                self.config["device"],
                self.config["compute_type"],
                self.config,
                cancel_event=self._cancel,
            )
        except Exception as exc:
            if not self._session_active(session):
                return
            self.running = False
            self.config["last_asr_failed"] = True
            self._save_state({"last_asr_failed"})
            message = str(exc)
            if message.startswith("Runtime missing: "):
                message = self._t("找不到 runtime：{missing}", missing=message.removeprefix("Runtime missing: "))
            self.status(message)
            return
        with self._lifecycle_lock:
            if not self._session_active(session):
                return
            self.transcriber = transcriber
        fallback_reason = getattr(transcriber, "fallback_reason", "")
        if self.config["device"] == "auto" and getattr(transcriber, "active_device", "") == "cpu":
            fallback_reason = ""
        if fallback_reason:
            logging.getLogger(__name__).warning("Speech recognition runs in slow compatibility mode: %s", fallback_reason)
        self.config["last_model_load_seconds"] = time.perf_counter() - model_load_started
        self.config["last_asr_failed"] = False
        self._save_state({"last_asr_failed", "last_model_load_seconds"})
        started = []
        self._audio_timeline_started_perf = time.perf_counter()
        self._starting_directions = True
        skipped_feedback = False
        skipped_mic_feedback = False
        if self.config.get("speaker_enabled", True):
            if self.config.get("tts_enabled", True) and audio_devices_overlap(self.config.get("speaker_device", ""), self.config.get("tts_output_device", "")):
                skipped_feedback = True
            else:
                started.append(self._start_direction("speaker", self.config.get("speaker_device", ""), True))
        if self.config.get("microphone_enabled", True):
            if self.config.get("tts_enabled", True) and self.config.get("virtual_mic_enabled", False) and virtual_mic_recaptures_tts(self.config.get("microphone_device", ""), self.config.get("virtual_mic_input_device", "")):
                skipped_mic_feedback = True
            else:
                started.append(self._start_direction("me", self.config.get("microphone_device", ""), False))
        self._starting_directions = False
        if self._all_captures_failed():
            self.running = False
            self._cancel.set()
            self._virtual_mic_cancel.set()
            self._speaker_translation_cancel.set()
            self._discard_tts_queue()
        skips = []
        if skipped_feedback:
            skips.append(self._t("喇叭擷取已略過：和 TTS 輸出相同"))
        if skipped_mic_feedback:
            skips.append(self._t("麥克風擷取已略過：和虛擬麥克風輸出相同"))
        if any(started) and self.running:
            if self._session_active(session):
                separator = "; " if self.config.get("app_language") == "en" else "；"
                notices = skips + ([self._t("辨識以相容模式執行，速度較慢：{reason}", reason=fallback_reason)] if fallback_reason else [])
                self._publish_capture_status(session, "".join(separator + notice for notice in notices))
        elif self._session == session:
            self.running = False
            if not self._cancel.is_set():
                self.status(self._t("沒有可用音訊裝置") + (f"；{'；'.join(skips)}" if skips and self.config.get("app_language") != "en" else ""))

    def stop(self, join_timeout: float = 5.0, *, report_status: bool = True) -> str:
        deadline = time.monotonic() + max(0.0, join_timeout)
        with self._lifecycle_lock:
            self.running = False
            self._closed = True
            self._cancel.set()
            self._virtual_mic_cancel.set()
            self._speaker_translation_cancel.set()
            workers = list(self.workers)
            threads = list(self.threads)
            logs = self._retired_logs + ([self.log] if self.log else [])
        self._discard_tts_queue()
        callback_stopped = self._callback_lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
        if callback_stopped:
            self._callback_lock.release()
        for worker in workers:
            worker.stop()
            drain_queue(worker.queue)
        current = threading.current_thread()
        for thread in threads:
            if thread is not current:
                thread.join(max(0.0, deadline - time.monotonic()))
        alive = [thread for thread in threads if thread.is_alive()]
        pending_logs = [log for log in logs if not log.close(max(0.0, deadline - time.monotonic()))]
        self._flush_state()
        with self._lifecycle_lock:
            self._retain_pending_logs(pending_logs)
            self.threads = [thread for thread in self.threads if thread not in threads or thread in alive]
            if not alive:
                self.transcriber = None
                self.workers = [worker for worker in self.workers if worker not in workers]
        pending = len(alive) + (not callback_stopped) + len(pending_logs)
        self.stop_pending = bool(pending)
        message = self._t("停止逾時：仍有 {count} 個背景工作", count=pending) if pending else self._t("已停止")
        message += self._log_warning()
        if report_status:
            self.status(message)
        return message

    def set_paused(self, paused: bool) -> None:
        with self._lifecycle_lock:
            if self.paused and not paused:
                self._resumed_perf = time.perf_counter()
            self.paused = paused
            self._virtual_mic_cancel = self._set_output_muted("me", paused or self.virtual_mic_muted, self._virtual_mic_cancel)
            self._speaker_translation_cancel = self._set_output_muted("speaker", paused or self.speaker_translation_muted, self._speaker_translation_cancel)
        self.status(self._t("已暫停") if paused else self._capture_status(self._t("執行中")))

    def set_virtual_mic_muted(self, muted: bool) -> None:
        with self._lifecycle_lock:
            self.virtual_mic_muted = muted
            self._virtual_mic_cancel = self._set_output_muted("me", muted, self._virtual_mic_cancel)
        self.status(self._t("虛擬麥克風已靜音") if muted else self._capture_status(self._t("虛擬麥克風已取消靜音")))

    def set_speaker_translation_muted(self, muted: bool) -> None:
        with self._lifecycle_lock:
            self.speaker_translation_muted = muted
            self._speaker_translation_cancel = self._set_output_muted("speaker", muted, self._speaker_translation_cancel)
        self.status(self._t("本機翻譯播放已靜音") if muted else self._capture_status(self._t("本機翻譯播放已取消靜音")))

    def _set_output_muted(self, direction: str, muted: bool, cancel_event: threading.Event) -> threading.Event:
        if muted:
            cancel_event.set()
            self._discard_tts_queue(direction)
            return cancel_event
        return threading.Event() if cancel_event.is_set() else cancel_event

    def _capture_status(self, healthy: str) -> str:
        with self._health_lock:
            language = self.config.get("app_language", "zh-TW")
            failed = [direction_label(direction, language) for direction, health in self.capture_health.items() if health.state == "failed"]
            recovering = [direction_label(direction, language) for direction, health in self.capture_health.items() if health.state in {"degraded", "recovering"}]
        separator = "、" if language == "zh-TW" else ", "
        if failed:
            return self._t("部分可用；{sources}擷取失敗；請停止後重新啟動", sources=separator.join(failed))
        if recovering:
            return self._t("音訊降級；{sources}擷取恢復中", sources=separator.join(recovering))
        return healthy

    def _publish_capture_status(self, session: str | None, suffix: str = "") -> None:
        with self._callback_lock:
            if self._session_active(session):
                self.status(self._capture_status(self._t("執行中")) + suffix)

    def _start_direction(self, direction: str, device_hint: str, loopback: bool) -> bool:
        try:
            device = find_device(device_hint, want_output=loopback)
        except (DeviceResolutionError, OSError) as exc:
            self.status(self._t("{source}：{error}", source=direction_label(direction, self.config.get("app_language", "zh-TW")), error=exc))
            return False
        session = self._session
        worker = SegmentWorker(
            device,
            loopback,
            float(self.config.get("speech_threshold", 0.01)),
            segmentation_policy(self.config.get("performance_mode", "balanced"), self.config.get("segment_seconds")),
            self._cancel,
            lambda event: self._capture_health_changed(event, session),
        )
        self._pipeline(direction)
        capture_thread = threading.Thread(target=worker.run, args=(direction,), daemon=True)
        process_thread = threading.Thread(target=self._process_segments, args=(direction, worker, session), daemon=True)
        with self._lifecycle_lock:
            if not self._session_active(session):
                return False
            self.workers.append(worker)
            if direction == "speaker":
                self._speaker_capture_device = device
            with self._health_lock:
                self._active_directions.add(direction)
            self.threads.extend([capture_thread, process_thread])
            capture_thread.start()
            process_thread.start()
        return True

    def _all_captures_failed(self) -> bool:
        with self._health_lock:
            return bool(self._active_directions) and all(
                self.capture_health.get(direction, WorkerHealth(direction, "capturing")).state == "failed"
                for direction in self._active_directions
            )

    def _capture_health_changed(self, health: WorkerHealth, session: str | None) -> None:
        if not self._session_active(session):
            return
        with self._health_lock:
            previous = self.capture_health.get(health.direction)
            self.capture_health[health.direction] = health
        label = direction_label(health.direction, self.config.get("app_language", "zh-TW"))
        if health.state == "degraded":
            self._publish(session, self.status, self._t("{source}擷取暫時失敗 [{code}]：{error}；第 {attempt} 次重試", source=label, code=health.error_code, error=health.message, attempt=health.attempt))
        elif health.state == "recovering":
            self._publish(session, self.status, self._t("{source}擷取恢復中；第 {attempt} 次重試", source=label, attempt=health.attempt))
        elif health.state == "capturing" and previous and previous.state != "capturing":
            self._publish(session, self.status, self._t("{source}擷取已恢復", source=label))
        elif health.state == "failed":
            self._publish(session, self.status, self._t("{source}擷取失敗 [{code}]：{error}；請停止後重新啟動", source=label, code=health.error_code, error=health.message))
            if not self._starting_directions and self._all_captures_failed():
                self.running = False
                self._cancel.set()
                self._virtual_mic_cancel.set()
                self._speaker_translation_cancel.set()
                self._discard_tts_queue()

    def _session_active(self, session: str | None) -> bool:
        return session is None or (self.running and session == self._session and not self._cancel.is_set())

    def _segment_stale(self, timing: dict) -> bool:
        """Whether a segment falls in a pause or began before the last resume."""
        began = timing.get("_capture_started_perf", timing.get("_dequeued_perf", float("inf")))
        return self.paused or began < self._resumed_perf

    def _open_echo_window(self, tts_device: str) -> list | None:
        """Record playback start when the output is the one speaker capture records."""
        if self._speaker_capture_device is None:
            return None
        try:
            if not same_physical_output(find_device(tts_device, want_output=True), self._speaker_capture_device):
                return None
        except (DeviceResolutionError, OSError):
            return None
        window = [time.perf_counter(), None]
        self._echo_windows.append(window)
        return window

    def _overlaps_playback(self, timing: dict) -> bool:
        started, completed = timing.get("_capture_started_perf"), timing.get("_capture_completed_perf")
        if started is None or completed is None:
            return False
        return any(begin < completed and (end is None or started < end + ECHO_TAIL_SECONDS) for begin, end in list(self._echo_windows))

    def _pipeline(self, direction: str) -> PipelineContext:
        if direction not in self.pipelines:
            config = {key: value for key, value in self.config.items() if key not in STATE_KEYS}
            if direction == "speaker":
                config["tts_volume"] = config["speaker_tts_volume"]
            self.pipelines[direction] = PipelineContext(
                config,
                Translator(config, self.offline_translation_registry, http=HttpClient(cancel_event=self._cancel)),
                TextToSpeech(config, http=HttpClient(cancel_event=self._cancel)),
            )
        pipeline = self.pipelines[direction]
        if hasattr(pipeline.translator, "http"):
            pipeline.translator.http.cancel_event = self._cancel
        if hasattr(pipeline.tts, "http"):
            pipeline.tts.http.cancel_event = self._speaker_translation_cancel if direction == "speaker" else self._virtual_mic_cancel
        return pipeline

    def update_config(self, config: dict) -> None:
        old_log = None
        with self._lifecycle_lock:
            if self._closed:
                return
            previous_models_path = self.config.get("models_path")
            use_offline_registry = config.get("provider") == "local" and not config.get("local_translate_url", "").strip()
            if use_offline_registry and (
                self.offline_translation_registry is None or previous_models_path != config.get("models_path")
            ):
                registry = OfflineTranslationRegistry(config)
            elif use_offline_registry:
                registry = self.offline_translation_registry
            else:
                registry = None
            desired_policy = self._log_policy(config)
            log = self.log
            if log and (not config.get("record_logs") or log.policy != desired_policy):
                old_log, log = log, None
            if config.get("record_logs") and log is None:
                log = self._new_conversation_log(config)
            self.config = config
            self.log = log
            self.offline_translation_registry = registry
            if registry is not None:
                registry.config = config
            for direction, pipeline in self.pipelines.items():
                values = {key: value for key, value in config.items() if key not in STATE_KEYS}
                if direction == "speaker":
                    values["tts_volume"] = values["speaker_tts_volume"]
                pipeline.config.update(values)
                if hasattr(pipeline.translator, "offline_registry"):
                    pipeline.translator.offline_registry = registry
            if old_log:
                self._retired_logs.append(old_log)
            self._retain_pending_logs([log for log in self._retired_logs if not log.close(0)])

    def _retain_pending_logs(self, pending: list[ConversationLog]) -> None:
        # Called with the lifecycle lock held; keep diagnostics after releasing writers.
        for log in self._retired_logs:
            if log not in pending:
                self._retired_log_drops += log.dropped_records
                if log.error is not None:
                    self._retired_log_error = str(log.error)
        self._retired_logs = [log for log in self._retired_logs if log in pending]

    def _log_warning(self) -> str:
        with self._lifecycle_lock:
            logs = self._retired_logs + ([self.log] if self.log else [])
            dropped = self._retired_log_drops + sum(getattr(log, "dropped_records", 0) for log in logs)
            error = self._retired_log_error
            for log in logs:
                error = getattr(log, "error", None) or error
        warnings = []
        if dropped:
            warnings.append(self._t("對話紀錄佇列已滿，累計遺失 {count} 筆紀錄", count=dropped))
        if error is not None:
            warnings.append(self._t("對話紀錄寫入或清理失敗：{error}", error=error))
        separator = "; " if self.config.get("app_language") == "en" else "；"
        return separator + separator.join(warnings) if warnings else ""

    @staticmethod
    def _log_policy(config: dict) -> tuple:
        return (
            Path(config.get("log_dir") or APP_DIR / "logs" / "conversations"),
            int(config.get("conversation_log_retention_days", 7)),
            int(config.get("conversation_log_max_mb", 100)) * 1024 * 1024,
            str(config.get("conversation_log_content", "both")),
        )

    @classmethod
    def _new_conversation_log(cls, config: dict) -> ConversationLog | None:
        if not config.get("record_logs"):
            return None
        log_dir, retention_days, max_bytes, content_mode = cls._log_policy(config)
        return ConversationLog(log_dir, retention_days=retention_days, max_mb=max_bytes // (1024 * 1024), content_mode=content_mode)

    def _publish(self, session: str | None, callback: Callable, *args) -> None:
        with self._callback_lock:
            if self._session_active(session):
                callback(*args)

    def _process_segments(self, direction: str, worker: SegmentWorker, session: str | None = None) -> None:
        transcriber = self.transcriber
        if transcriber is None:
            return
        pipeline = self._pipeline(direction)
        config = pipeline.config
        translator = pipeline.translator
        metrics = pipeline.metrics
        while self.running and self._session_active(session) and not getattr(worker, "_stopped", False):
            if self.paused:
                worker.discard_pending() if hasattr(worker, "discard_pending") else drain_queue(worker.queue)
                time.sleep(0.1)
                continue
            try:
                wav = worker.queue.get(timeout=0.5)
            except Exception:
                continue
            try:
                if not config.get("speaker_enabled" if direction == "speaker" else "microphone_enabled", True):
                    continue
                source = "auto" if direction == "speaker" else config["source_language"]
                fallback_source = safe_target_language(config["target_language"], DEFAULT_CONFIG["target_language"]) if direction == "speaker" else source
                target = safe_target_language(
                    config["source_language"] if direction == "speaker" else config["target_language"],
                    DEFAULT_CONFIG["source_language"] if direction == "speaker" else DEFAULT_CONFIG["target_language"],
                )
                dequeued_perf = time.perf_counter()
                timing = worker.take_timing(wav) if hasattr(worker, "take_timing") else {}
                timing["dequeued_at"] = time.time()
                timing["_dequeued_perf"] = dequeued_perf
                if self._segment_stale(timing):
                    metrics["_last_asr_text"] = ""
                    continue
                if direction == "speaker" and self._overlaps_playback(timing):
                    metrics["_last_asr_text"] = ""
                    if not self._echo_reported:
                        self._echo_reported = True
                        self._publish(session, self.status, self._t("翻譯語音和喇叭擷取使用同一個輸出；播放期間的喇叭聲音會略過，建議改用不同的輸出裝置"))
                    continue
                previous_dropped = metrics.get("last_dropped_segments", 0)
                queue_depth = worker.queue.qsize()
                dropped_segments = getattr(worker, "dropped_segments", 0)
                if "_capture_completed_perf" in timing:
                    processing_lag = max(0.0, dequeued_perf - timing["_capture_completed_perf"])
                else:
                    try:
                        processing_lag = max(0.0, time.time() - wav.stat().st_mtime)
                    except (AttributeError, OSError):
                        processing_lag = 0.0
                backlog_metrics = {
                    "last_queue_depth": queue_depth,
                    "last_max_queue_depth": max(int(metrics.get("last_max_queue_depth", 0)), int(getattr(worker, "max_queue_depth", queue_depth))),
                    "last_dropped_segments": dropped_segments,
                    "last_processing_lag_seconds": processing_lag,
                    "last_capture_seconds": max(0.0, timing.get("_capture_completed_perf", dequeued_perf) - timing.get("_capture_started_perf", dequeued_perf)),
                    "last_queue_wait_seconds": max(0.0, dequeued_perf - timing.get("_enqueued_perf", dequeued_perf - processing_lag)),
                }
                self._record_metrics(direction, backlog_metrics, set(backlog_metrics))
                if dropped_segments > previous_dropped or queue_depth >= max(1, worker.queue.maxsize - 1):
                    self._publish(session, self.status, self._t("{source}：處理落後，已略過 {dropped} 段；佇列 {depth}/{maximum}", source=direction_label(direction, self.config.get("app_language", "zh-TW")), dropped=dropped_segments, depth=queue_depth, maximum=worker.queue.maxsize))
                started = time.perf_counter()
                cpu_started = time.thread_time()
                vad_latency = timing.get("_vad_seconds", 0.0)
                asr_started = time.perf_counter()
                timing["asr_started_at"] = time.time()
                transcription = transcriber.transcribe(wav, source)
                timing["asr_completed_at"] = time.time()
                if not self._session_active(session):
                    return
                if self._segment_stale(timing):
                    metrics["_last_asr_text"] = ""
                    continue
                raw_text = transcription.text
                text = trim_transcript_overlap(metrics.get("_last_asr_text", ""), raw_text) if timing.get("overlap_seconds", 0) else raw_text
                metrics["_last_asr_text"] = raw_text
                asr_latency = time.perf_counter() - asr_started
                state_keys = {"last_language_model_score", "last_asr_model_score", "last_provider_quality_signal", "last_translation_heuristic_warning"}
                detected_source = transcription.language if source == "auto" else None
                source_for_output = detected_source or fallback_source
                language_model_score = transcription.language_probability
                if detected_source:
                    metrics["last_detected_language"] = detected_source
                    state_keys.add("last_detected_language")
                metrics["last_language_model_score"] = language_model_score
                asr_model_score = transcription.model_score
                metrics["last_asr_model_score"] = asr_model_score
                provider_quality_signal = None
                translation_heuristic_warning = None
                metrics["last_provider_quality_signal"] = None
                metrics["last_translation_heuristic_warning"] = None
                if not text:
                    self._record_metrics(direction, metrics, state_keys)
                    continue
                try:
                    segment_seconds = max(wav.duration_seconds if isinstance(wav, AudioSegment) else float(config.get("segment_seconds", 2.0)), 0.1)
                except Exception:
                    segment_seconds = 2.0
                clean_text = text.strip()
                speech_units = len(clean_text.split()) if " " in clean_text else len(clean_text)
                metrics["last_speech_units_per_second"] = speech_units / segment_seconds
                state_keys.add("last_speech_units_per_second")
                translation_latency = None
                tts_latency = None
                translation_failed = False
                spoken_language = detected_source or (source if source != "auto" else "")
                same_language = bool(spoken_language) and language_code(spoken_language) == language_code(target)
                try:
                    translation_started = time.perf_counter()
                    timing["translation_started_at"] = time.time()
                    if same_language:
                        translation = TranslationResult(to_traditional(text) if language_code(target) == "zh" else text)
                    else:
                        translation = translator.translate(text, source_for_output, target)
                    timing["translation_completed_at"] = time.time()
                    if not self._session_active(session):
                        return
                    translated = translation.text
                    translation_latency = time.perf_counter() - translation_started
                    provider_quality_signal = translation.provider_quality_signal
                    translation_heuristic_warning = translation.heuristic_warning
                    metrics["last_provider_quality_signal"] = provider_quality_signal
                    metrics["last_translation_heuristic_warning"] = translation_heuristic_warning
                    state_keys.update({"last_provider_quality_signal", "last_translation_heuristic_warning"})
                except Exception as exc:
                    timing["translation_completed_at"] = time.time()
                    translation_latency = time.perf_counter() - translation_started
                    if not self._session_active(session):
                        return
                    self._record_provider_error(direction, exc)
                    translated = ""
                    translation_failed = True
                    self._publish(session, self.status, self._t("{source}：翻譯失敗：{error}", source=direction_label(direction, self.config.get("app_language", "zh-TW")), error=exc))
                if self._segment_stale(timing):
                    metrics["_last_asr_text"] = ""
                    continue
                metrics["last_translation_empty"] = not translation_failed and not bool(str(translated).strip())
                state_keys.add("last_translation_empty")
                if not translation_failed:
                    metrics["last_source_text"] = text
                    metrics["last_translated_text"] = translated
                    state_keys.update({"last_source_text", "last_translated_text"})
                if translation_failed:
                    overlay_text = f"{source_for_output}: {text}" if config.get("show_language_labels") else text
                elif same_language:
                    show_text = config.get("show_original_text") or config.get("show_translated_text", True)
                    overlay_text = overlay_text_from_config("", translated, source_for_output, target, {**config, "show_original_text": False, "show_translated_text": show_text})
                else:
                    overlay_text = overlay_text_from_config(text, translated, source_for_output, target, config)
                if direction == "speaker":
                    if not self._session_active(session):
                        return
                    self._publish(session, self.overlay, overlay_text, "")
                else:
                    if not self._session_active(session):
                        return
                    self._publish(session, self.overlay, "", overlay_text)
                timing["subtitle_published_at"] = time.time()
                subtitle_latency = max(0.0, time.perf_counter() - timing.get("_capture_started_perf", started))
                with self._metrics_lock:
                    self._subtitle_latencies.add(subtitle_latency)
                    subtitle_percentiles = self._subtitle_latencies.snapshot((FIRST_SUBTITLE_P50, FIRST_SUBTITLE_P95, FIRST_SUBTITLE_P99))
                subtitle_metrics = {"last_first_subtitle_latency_seconds": subtitle_latency, **subtitle_percentiles}
                metrics.update(subtitle_metrics)
                state_keys.update(subtitle_metrics)
                if direction == "speaker" and config.get("tts_enabled", True) and config.get("speaker_tts_enabled", False) and not self.speaker_translation_muted and translated and not translation_failed and not same_language:
                    self._enqueue_tts(direction, translated, target, config.get("speaker_tts_output_device", ""), session, timing)
                elif direction != "speaker" and config.get("tts_enabled", True) and config.get("virtual_mic_enabled", False) and not self.virtual_mic_muted and translated and not translation_failed and not same_language:
                    self._enqueue_tts(direction, translated, target, config.get("tts_output_device", ""), session, timing)
                if not self._session_active(session):
                    return
                latency = time.perf_counter() - started
                end_to_end = max(latency, time.perf_counter() - timing.get("_capture_started_perf", started))
                with self._metrics_lock:
                    self._latencies.add(end_to_end)
                    latency_percentiles = self._latencies.snapshot()
                stage_metrics = {
                    "last_vad_seconds": vad_latency,
                    "last_asr_latency_seconds": asr_latency,
                    "last_translation_latency_seconds": translation_latency or 0.0,
                    "last_end_to_end_latency_seconds": end_to_end,
                    "last_real_time_factor": latency / segment_seconds,
                    "last_cpu_percent": 100.0 * (time.thread_time() - cpu_started) / max(latency, 0.001),
                    **latency_percentiles,
                }
                metrics.update(stage_metrics)
                state_keys.update(stage_metrics)
                metrics["last_latency_seconds"] = latency
                state_keys.add("last_latency_seconds")
                if not self._session_active(session):
                    return
                self._record_metrics(direction, metrics, state_keys)
                if not self._session_active(session):
                    return
                log = self.log
                if log and not translation_failed:
                    public_timing = {key: value for key, value in timing.items() if not key.startswith("_")}
                    timeline_start = self._audio_timeline_started_perf
                    audio_start = timing.get("_capture_started_perf")
                    audio_end = timing.get("_capture_completed_perf")
                    performance_keys = set(backlog_metrics) | set(subtitle_metrics) | set(stage_metrics) | {"last_provider_error_count", "last_rate_limit_count"}
                    performance = {key: metrics[key] for key in performance_keys if key in metrics}
                    performance.update({key: self.config[key] for key in ("last_cuda_devices", "last_vram_gb", "last_model_load_seconds") if self.config.get(key) not in (None, "")})
                    log.append(
                        direction,
                        source_for_output,
                        target,
                        text,
                        translated,
                        config["provider"],
                        latency_seconds=latency,
                        performance=performance,
                        timestamps=public_timing,
                        audio_start_seconds=audio_start - timeline_start if audio_start is not None and timeline_start is not None else None,
                        audio_end_seconds=audio_end - timeline_start if audio_end is not None and timeline_start is not None else None,
                    )
                    if not self._session_active(session):
                        return
                if not translation_failed:
                    snapshot = build_quality_snapshot(
                        {**config, **metrics},
                        source_for_output,
                        target,
                        asr_latency_seconds=asr_latency,
                        translation_latency_seconds=translation_latency,
                        tts_latency_seconds=tts_latency,
                        language_model_score=language_model_score,
                        asr_model_score=asr_model_score,
                        provider_quality_signal=provider_quality_signal,
                        translation_heuristic_warning=translation_heuristic_warning,
                    )
                    separator = "; " if config.get("app_language") == "en" else "；"
                    quality = separator + format_quality_status(snapshot, bool(config.get("advanced_mode")), config.get("app_language", "zh-TW"))
                    self._publish(session, self.status, self._t("{source}延遲 {latency:.2f} 秒", source=direction_label(direction, config.get("app_language", "zh-TW")), latency=latency) + quality + self._log_warning())
                self._flush_state()
            except Exception as exc:
                self._publish(session, self.status, self._t("{source}：{error}", source=direction_label(direction, config.get("app_language", "zh-TW")), error=exc))
            finally:
                discard_audio_segment(wav)

    def _enqueue_tts(self, direction: str, translated: str, target: str, tts_device: str, session: str | None, timing: dict) -> None:
        if session is None:
            if self._output_muted(direction) or self._segment_stale(timing):
                return
            cancel_event = self._speaker_translation_cancel if direction == "speaker" else self._virtual_mic_cancel
            self._speak_translation(direction, translated, target, tts_device, session, timing, cancel_event)
            return
        try:
            key = f"device:{find_device(tts_device, want_output=True)}"
        except (DeviceResolutionError, OSError):
            key = f"unresolved:{tts_device}"
        evicted = None
        with self._lifecycle_lock:
            if not self._session_active(session) or self._output_muted(direction) or self._segment_stale(timing):
                return
            cancel_event = self._speaker_translation_cancel if direction == "speaker" else self._virtual_mic_cancel
            task = TtsTask(direction, translated, target, tts_device, session, dict(timing), cancel_event)
            with self._tts_queue_lock:
                tasks = self._tts_queues.get(key)
                if tasks is None:
                    tasks = queue.Queue(maxsize=TTS_QUEUE_SIZE)
                    self._tts_queues[key] = tasks
                    thread = threading.Thread(target=self._run_tts_queue, args=(tasks, session), daemon=True)
                    self.threads.append(thread)
                    thread.start()
                if tasks.full():
                    try:
                        evicted = tasks.get_nowait().direction
                        tasks.task_done()
                        dropped = self._dropped_tts[evicted] = self._dropped_tts.get(evicted, 0) + 1
                    except queue.Empty:
                        pass
                tasks.put_nowait(task)
                depth = sum(items.qsize() for items in self._tts_queues.values())
        self._record_metrics(direction, {"last_tts_queue_depth": depth}, {"last_tts_queue_depth"})
        if evicted is not None:
            self._publish(session, self.status, self._t("{source}：語音播放落後，已略過 {dropped} 句", source=direction_label(evicted, self.config.get("app_language", "zh-TW")), dropped=dropped))

    def _run_tts_queue(self, tasks: queue.Queue, session: str) -> None:
        while self._session_active(session):
            try:
                task = tasks.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                depth = self._tts_queue_depth()
                self._record_metrics(task.direction, {"last_tts_queue_depth": depth}, {"last_tts_queue_depth"})
                if not task.cancel.is_set() and not self._output_muted(task.direction) and self._session_active(task.session):
                    self._speak_translation(task.direction, task.translated, task.target, task.device, task.session, task.timing, task.cancel)
            finally:
                tasks.task_done()

    def _tts_queue_depth(self) -> int:
        with self._tts_queue_lock:
            return sum(items.qsize() for items in self._tts_queues.values())

    def _output_muted(self, direction: str) -> bool:
        return self.speaker_translation_muted if direction == "speaker" else self.virtual_mic_muted

    def _discard_tts_queue(self, direction: str | None = None) -> None:
        with self._tts_queue_lock:
            for tasks in self._tts_queues.values():
                retained = []
                while True:
                    try:
                        task = tasks.get_nowait()
                        tasks.task_done()
                        if direction is not None and task.direction != direction:
                            retained.append(task)
                    except queue.Empty:
                        break
                for task in retained:
                    tasks.put_nowait(task)
            depth = sum(tasks.qsize() for tasks in self._tts_queues.values())
        with self._metrics_lock:
            for pipeline in self.pipelines.values():
                pipeline.metrics["last_tts_queue_depth"] = depth
            self.config["last_tts_queue_depth"] = depth
            self._dirty_state_keys.add("last_tts_queue_depth")

    def _speak_translation(self, direction: str, translated: str, target: str, tts_device: str, session: str | None, timing: dict, cancel_event: threading.Event) -> float | None:
        if target in self._missing_voice_languages and self._pipeline(direction).config.get("tts_provider") == "local":
            return None
        tts_started = time.perf_counter()
        synthesis_seconds = 0.0
        playback_seconds = 0.0
        pipeline = self._pipeline(direction)
        config = pipeline.config
        tts = pipeline.tts
        if hasattr(tts, "http"):
            tts.http.cancel_event = cancel_event
        echo_window = None
        try:
            if config.get("tts_provider") == "local":
                local_started = time.perf_counter()
                local_started_at = time.time()
                echo_window = self._open_echo_window(tts_device)
                if session is None:
                    local_timing = tts.speak_local(translated, tts_device, target_language=target)
                else:
                    local_timing = tts.speak_local(translated, tts_device, cancel_event, target_language=target)
                if isinstance(local_timing, dict):
                    timing.update({key: value for key, value in local_timing.items() if key.endswith("_at")})
                    synthesis_seconds = float(local_timing.get("last_tts_synthesis_seconds", 0.0))
                    playback_seconds = float(local_timing.get("last_tts_playback_seconds", 0.0))
                    if echo_window and playback_seconds:
                        echo_window[0] = max(echo_window[0], time.perf_counter() - playback_seconds)
                else:
                    timing.update({"tts_synthesis_started_at": local_started_at, "tts_synthesis_completed_at": local_started_at, "tts_playback_started_at": local_started_at, "tts_playback_completed_at": time.time()})
                    playback_seconds = time.perf_counter() - local_started
            elif config.get("tts_provider") == "openai":
                synthesis_started = time.perf_counter()
                timing["tts_synthesis_started_at"] = time.time()
                audio = self._cancellable_tts_synthesis(lambda: tts.synthesize_openai_linear16(translated), cancel_event)
                if audio is None:
                    return None
                synthesis_seconds = time.perf_counter() - synthesis_started
                timing["tts_synthesis_completed_at"] = time.time()
                if not self._session_active(session):
                    return None
                echo_window = self._open_echo_window(tts_device)
                playback_started = time.perf_counter()
                timing["tts_playback_started_at"] = time.time()
                play_linear16(audio, tts_device, volume=config["tts_volume"]) if session is None else play_linear16(audio, tts_device, cancel_event=cancel_event, volume=config["tts_volume"])
                playback_seconds = time.perf_counter() - playback_started
                timing["tts_playback_completed_at"] = time.time()
            else:
                synthesis_started = time.perf_counter()
                timing["tts_synthesis_started_at"] = time.time()
                audio = self._cancellable_tts_synthesis(lambda: tts.synthesize_google_linear16(translated, target), cancel_event)
                if audio is None:
                    return None
                synthesis_seconds = time.perf_counter() - synthesis_started
                timing["tts_synthesis_completed_at"] = time.time()
                if not self._session_active(session):
                    return None
                echo_window = self._open_echo_window(tts_device)
                playback_started = time.perf_counter()
                timing["tts_playback_started_at"] = time.time()
                play_linear16(audio, tts_device, volume=config["tts_volume"]) if session is None else play_linear16(audio, tts_device, cancel_event=cancel_event, volume=config["tts_volume"])
                playback_seconds = time.perf_counter() - playback_started
                timing["tts_playback_completed_at"] = time.time()
            if not self._session_active(session):
                return None
            tts_failed = False
        except LocalVoiceUnavailable:
            if not self._session_active(session):
                return None
            tts_failed = True
            self._missing_voice_languages.add(target)
            self._publish(session, self.status, self._t("{source}：未安裝 {target} 的 Windows 語音，已略過播放；請在 Windows 設定新增該語言的語音，或改用其他 TTS 服務", source=direction_label(direction, self.config.get("app_language", "zh-TW")), target=target))
        except Exception as exc:
            if not self._session_active(session):
                return None
            now = time.time()
            if "tts_synthesis_started_at" in timing:
                timing.setdefault("tts_synthesis_completed_at", now)
            if "tts_playback_started_at" in timing:
                timing.setdefault("tts_playback_completed_at", now)
            tts_failed = True
            self._record_provider_error(direction, exc)
            self._publish(session, self.status, self._t("{source}：TTS 失敗：{error}", source=direction_label(direction, self.config.get("app_language", "zh-TW")), error=exc))
        finally:
            if echo_window:
                echo_window[1] = time.perf_counter()
        tts_metrics = {
            "last_tts_failed": tts_failed,
            "last_tts_latency_seconds": time.perf_counter() - tts_started,
            "last_tts_synthesis_seconds": synthesis_seconds,
            "last_tts_playback_seconds": playback_seconds,
            "last_tts_queue_depth": self._tts_queue_depth(),
        }
        self._record_metrics(direction, tts_metrics, set(tts_metrics))
        return time.perf_counter() - tts_started

    @staticmethod
    def _cancellable_tts_synthesis(synthesize: Callable[[], bytes], cancel_event: threading.Event) -> bytes | None:
        if cancel_event.is_set():
            return None
        result = queue.Queue(maxsize=1)

        def run() -> None:
            try:
                result.put((True, synthesize()))
            except Exception as exc:
                result.put((False, exc))

        # ponytail: requests cannot interrupt in-flight I/O; the daemon exits at the provider timeout.
        threading.Thread(target=run, daemon=True).start()
        while not cancel_event.wait(0.05):
            try:
                succeeded, value = result.get_nowait()
            except queue.Empty:
                continue
            if succeeded:
                return value
            raise value
        return None

    def _record_provider_error(self, direction: str, error: Exception) -> None:
        status_code = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
        with self._metrics_lock:
            provider_errors = int(self.config.get("last_provider_error_count", 0)) + 1
            rate_limits = int(self.config.get("last_rate_limit_count", 0)) + (status_code == 429)
            values = {"last_provider_error_count": provider_errors, "last_rate_limit_count": rate_limits}
            self._pipeline(direction).metrics.update(values)
            self.config.update(values)
            self._dirty_state_keys.update(values)

    def _record_metrics(self, direction: str, values: dict, keys: set[str]) -> None:
        with self._metrics_lock:
            self._pipeline(direction).metrics.update(values)
            updates = {key: values[key] for key in keys}
            if "last_max_queue_depth" in keys:
                updates["last_max_queue_depth"] = max(int(pipeline.metrics.get("last_max_queue_depth", 0)) for pipeline in self.pipelines.values())
            if "last_dropped_segments" in keys:
                updates["last_dropped_segments"] = sum(int(pipeline.metrics.get("last_dropped_segments", 0)) for pipeline in self.pipelines.values())
            self.config.update(updates)
            self._dirty_state_keys.update(keys)

    def _flush_state(self) -> None:
        # One state.json write per segment instead of one per metric update; disk I/O runs outside the metrics lock.
        with self._state_write_lock:
            with self._metrics_lock:
                keys = self._dirty_state_keys - MEMORY_ONLY_STATE_KEYS
                self._dirty_state_keys = set()
                snapshot = dict(self.config)
            if keys and not self._write_state(snapshot, keys):
                with self._metrics_lock:
                    self._dirty_state_keys.update(keys)

    def _save_state(self, keys: set[str], include_memory_only: bool = False) -> None:
        self._write_state(self.config, keys if include_memory_only else keys - MEMORY_ONLY_STATE_KEYS)

    def _write_state(self, config: dict, keys: set[str]) -> bool:
        """Save diagnostic state; a failure is logged and never raised."""
        if self.state_root is None:
            return True
        try:
            save_config_state(self.state_root, config, keys)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("Could not save diagnostic state: %s", exc)
            return False
        return True
