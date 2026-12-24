import importlib.util
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import types
from dataclasses import dataclass
from pathlib import Path

from .audio import AudioSegment, write_audio_segment
from .models import model_path
from .archive_install import verify_install_manifest
from .runtime import runtime_dir, whisper_exe


DLL_DIRECTORIES = []

# A segment past both limits is treated as text invented from music or noise.
NO_SPEECH_LIMIT = 0.6
LOGPROB_LIMIT = -1.0
# Detected languages below this probability give way to the caller's last confident one.
LANGUAGE_CONFIDENCE = 0.5


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    language: str | None
    language_probability: float | None = None
    model_score: float | None = None


def add_runtime_dll_directory(runtime_root: Path) -> None:
    """Make the runtime's CUDA libraries loadable; CTranslate2 looks them up through PATH."""
    if runtime_root.exists() and hasattr(os, "add_dll_directory"):
        DLL_DIRECTORIES.append(os.add_dll_directory(str(runtime_root)))
        paths = os.environ.get("PATH", "").split(os.pathsep)
        if str(runtime_root) not in paths:
            os.environ["PATH"] = os.pathsep.join([str(runtime_root), *paths])


def whisper_model_class():
    """Return faster-whisper's WhisperModel; PyAV only decodes media files, so release builds omit it."""
    try:
        import av  # noqa: F401
    except ImportError:
        sys.modules["av"] = types.ModuleType("av")
    from faster_whisper import WhisperModel

    return WhisperModel


def resident_model_available() -> bool:
    """Whether faster-whisper is installed, without importing it."""
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except (ImportError, ValueError):
        return False


class AudioTranscriber:
    fallback_reason = ""
    active_device = ""

    def __init__(self, repo_root: Path, model_name: str, model_dir: Path, device: str = "cuda", compute_type: str = "auto", config: dict | None = None, cancel_event: threading.Event | None = None):
        runtime_root = runtime_dir(config)
        if runtime_root.exists() and any(runtime_root.iterdir()) and not verify_install_manifest(runtime_root, verify_hashes=True):
            raise RuntimeError(f"runtime 未通過完整性驗證：{runtime_root}")
        add_runtime_dll_directory(runtime_root)
        local_model = model_path(model_name, model_dir, repo_root / "_models") or model_path(model_name, repo_root / "models", model_dir)
        self.model_name = local_model.name.removeprefix("faster-whisper-") if local_model else model_name
        self.model_dir = local_model.parent if local_model else model_dir
        self.device = device
        self.compute_type = compute_type
        self.exe_path = whisper_exe(runtime_root)
        self.model = None
        self._inference_lock = threading.Lock()
        self.cancel_event = cancel_event
        logger = logging.getLogger(__name__)
        for attempt in ("cuda", "cpu") if device == "auto" else (device,):
            # CPU has no 16-bit float types, so an automatic switch picks its own.
            cpu_switch = device == "auto" and attempt == "cpu" and "float16" in compute_type
            try:
                model = whisper_model_class()(self._model_path(), device=attempt, compute_type="auto" if cpu_switch else compute_type, download_root=str(model_dir))
                self._warm_up(model)
            except Exception as exc:
                error = exc
                logger.warning("Resident Whisper model unavailable on %s: %s", attempt, exc)
                continue
            self.model = model
            self.active_device = attempt
            return
        self.fallback_reason = (str(error).strip().splitlines() or [type(error).__name__])[0][:200]
        self.active_device = "" if device == "auto" else device
        if not self.exe_path.exists():
            raise RuntimeError(f"找不到 runtime：{self.exe_path}（{self.fallback_reason}）") from error
        logger.warning("Using %s for transcription", self.exe_path.name)

    @staticmethod
    def _warm_up(model) -> None:
        """Run one silent second so missing CUDA libraries surface before the session starts."""
        import numpy as np

        segments, _info = model.transcribe(np.zeros(16000, dtype=np.float32), language="en", beam_size=1, vad_filter=False)
        list(segments)

    def _model_path(self) -> str:
        local_model = model_path(self.model_name, self.model_dir, self.model_dir)
        return str(local_model.resolve()) if local_model else self.model_name

    def transcribe(self, audio: AudioSegment | Path, language: str | None = None) -> TranscriptionResult:
        if language == "auto":
            language = None
        with self._inference_lock:
            if self.cancel_event is not None and self.cancel_event.is_set():
                return TranscriptionResult("", language)
            if self.model is None:
                return self._transcribe_with_exe(audio, language, self.cancel_event)
            model_audio = str(audio) if isinstance(audio, Path) else self._model_audio(audio)
            options = {"vad_filter": True, "beam_size": 1, "condition_on_previous_text": False, "without_timestamps": True}
            segments, info = self.model.transcribe(model_audio, language=language or None, **options)
            detected = getattr(info, "language", None)
            probability = getattr(info, "language_probability", None)
            # Each caller thread keeps its own language; requests with a fixed language leave it alone.
            languages = vars(self).setdefault("_languages", {})
            caller = threading.get_ident()
            if not language:
                earlier = languages.get(caller)
                if earlier and earlier != detected and probability is not None and probability < LANGUAGE_CONFIDENCE:
                    # Segments are lazy, so the discarded detection is never decoded.
                    segments, info = self.model.transcribe(model_audio, language=earlier, **options)
                    detected = earlier
            texts = []
            model_scores = []
            for segment in segments:
                avg_logprob = getattr(segment, "avg_logprob", None)
                no_speech = getattr(segment, "no_speech_prob", None)
                if avg_logprob is not None and no_speech is not None and no_speech > NO_SPEECH_LIMIT and avg_logprob < LOGPROB_LIMIT:
                    continue
                texts.append(segment.text.strip())
                if avg_logprob is not None:
                    try:
                        model_scores.append(float(avg_logprob))
                    except Exception:
                        pass
            text = " ".join(text for text in texts if text).strip()
            if not language and text and detected and probability is not None and probability >= LANGUAGE_CONFIDENCE:
                languages[caller] = detected
            return TranscriptionResult(
                text,
                detected or language,
                probability,
                sum(model_scores) / len(model_scores) if model_scores else None,
            )

    @staticmethod
    def _model_audio(audio: AudioSegment):
        import numpy as np

        samples = np.frombuffer(audio.pcm, dtype="<i2").astype(np.float32)
        if audio.sample_rate > 16000 and samples.size:
            # Windowed-sinc low-pass at 7.2 kHz keeps higher tones from folding into speech.
            half = 16 * -(-audio.sample_rate // 16000)
            cutoff = 7200 / audio.sample_rate
            kernel = np.sinc(2 * cutoff * np.arange(-half, half + 1)) * np.hamming(2 * half + 1)
            samples = np.convolve(np.pad(samples, half, mode="edge"), (kernel / kernel.sum()).astype(np.float32), mode="valid")
        if audio.sample_rate != 16000 and samples.size:
            output_size = max(1, (samples.size - 1) * 16000 // audio.sample_rate + 1)
            positions = np.arange(output_size, dtype=np.float64) * audio.sample_rate / 16000
            samples = np.interp(positions, np.arange(samples.size), samples).astype(np.float32)
        return samples / 32768.0

    def _transcribe_with_exe(self, audio: AudioSegment | Path, language: str | None = None, cancel_event: threading.Event | None = None) -> TranscriptionResult:
        if language == "auto":
            language = None
        if cancel_event is not None and cancel_event.is_set():
            return TranscriptionResult("", language)
        local_model = model_path(self.model_name, self.model_dir, self.model_dir)
        if local_model and local_model.name != f"faster-whisper-{self.model_name}":
            raise RuntimeError(f"EXE 模式的模型目錄需以 faster-whisper- 開頭：{local_model}")
        with tempfile.TemporaryDirectory(prefix="realtime-audio-asr-") as tmp:
            out_dir = Path(tmp)
            wav_path = audio if isinstance(audio, Path) else write_audio_segment(out_dir / "segment.wav", audio)
            command = [
                str(self.exe_path),
                str(wav_path),
                "--model",
                self.model_name,
                "--model_dir",
                str(self.model_dir),
                "--compute_type",
                self.compute_type,
                "--output_dir",
                str(out_dir),
                "--output_format",
                "json",
                "--beep_off",
            ]
            # Without --device the EXE picks CUDA or CPU itself.
            if self.device != "auto":
                command.extend(["--device", self.device])
            if language:
                command.extend(["--language", language])
            if cancel_event is None:
                result = subprocess.run(command, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
            else:
                # File-backed output cannot block cancellation on a full pipe.
                with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stdout, tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stderr:
                    with subprocess.Popen(command, stdout=stdout, stderr=stderr, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
                        try:
                            while process.poll() is None:
                                if cancel_event.wait(0.05):
                                    return TranscriptionResult("", language)
                        finally:
                            if process.poll() is None:
                                process.kill()
                            process.wait()
                    if cancel_event.is_set():
                        return TranscriptionResult("", language)
                    stdout.seek(0)
                    stderr.seek(0)
                    result = subprocess.CompletedProcess(command, process.returncode, stdout.read(), stderr.read())
            if result.returncode != 0:
                raise RuntimeError((result.stderr or result.stdout).strip())
            json_files = list(out_dir.glob("*.json"))
            if not json_files:
                return TranscriptionResult("", language)
            data = json.loads(json_files[0].read_text(encoding="utf-8", errors="replace"))
            return TranscriptionResult(str(data.get("text") or "").strip(), data.get("language") or language)
