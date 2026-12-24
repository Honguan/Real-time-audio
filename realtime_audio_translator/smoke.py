import importlib
import json
import math
import os
import sys
import tempfile
from array import array
from pathlib import Path


SMOKE_IMPORTS = (
    "realtime_audio_translator.gui",
    "realtime_audio_translator.engine",
    "realtime_audio_translator.providers",
    "numpy",
    "sounddevice",
    "pyaudiowpatch",
    "_portaudiowpatch",
    "cffi",
    "ctranslate2",
    "sentencepiece",
    "google.auth",
    "google.oauth2.service_account",
    "google.auth.transport.requests",
)


def _check_transcription(model_dir: Path) -> None:
    """Transcribe one second of generated audio with the resident Whisper model on CPU."""
    from .archive_install import write_install_manifest
    from .asr import AudioTranscriber
    from .audio import AudioSegment
    from .paths import resource_root

    paths_before = set(sys.path)
    model_dir = model_dir.resolve()
    with tempfile.TemporaryDirectory(prefix="realtime-audio-smoke-", ignore_cleanup_errors=True) as tmp:
        # A verified runtime with an _xxl_data folder, as an installed external runtime has.
        runtime = Path(tmp)
        (runtime / "_xxl_data").mkdir()
        (runtime / "_xxl_data" / "marker").write_bytes(b"smoke")
        write_install_manifest(runtime)
        try:
            transcriber = AudioTranscriber(runtime, str(model_dir), model_dir.parent, device="cpu", compute_type="int8", config={"runtime_path": str(runtime)})
        except RuntimeError as exc:
            raise RuntimeError(f"resident Whisper model is unavailable: {exc.__cause__ or exc}") from exc
        if transcriber.model is None:
            raise RuntimeError("resident Whisper model is unavailable")
        tone = array("h", (int(8000 * math.sin(2 * math.pi * 440 * index / 16000)) for index in range(16000)))
        transcriber.transcribe(AudioSegment(tone.tobytes(), 16000), "en")
    # A packaged app must keep every entry inside the bundle; from source, only new entries are checked.
    bundle = resource_root().resolve()
    outside = [
        entry for entry in sys.path
        if (getattr(sys, "frozen", False) or entry not in paths_before) and not Path(entry).resolve().is_relative_to(bundle)
    ]
    if outside:
        raise RuntimeError(f"sys.path entries outside the bundle: {outside}")


def run_smoke_test(config_root: Path | None = None, require_frozen: bool = True, model_dir: Path | None = None) -> dict:
    result = {
        "schema_version": 1,
        "status": "error",
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": sys.executable,
        "working_directory": os.getcwd(),
        "checks": [],
    }
    try:
        if require_frozen and not result["frozen"]:
            raise RuntimeError("smoke test must run from the packaged executable")
        for name in SMOKE_IMPORTS:
            importlib.import_module(name)
        result["checks"].append("imports")

        if result["frozen"]:
            from .asr import whisper_model_class
            whisper_model_class()
            from faster_whisper.vad import get_vad_model
            get_vad_model()
            result["checks"].append("speech")

        if model_dir is not None:
            _check_transcription(model_dir)
            result["checks"].append("transcribe")

        import sounddevice
        if not getattr(sounddevice, "_lib", None):
            raise RuntimeError("PortAudio library did not load")
        result["checks"].append("portaudio")

        import tkinter
        window = tkinter.Tk()
        window.withdraw()
        window.update_idletasks()
        # Ask Tcl itself: Tcl/Tk 9 (Python 3.14+) keeps its library inside a //zipfs: mount that pathlib cannot read.
        resources_found = window.tk.eval("expr {[file isfile [file join [info library] init.tcl]] && [file isfile [file join $tk_library tk.tcl]]}") == "1"
        window.destroy()
        result["checks"].append("tk")
        if not resources_found:
            raise RuntimeError("bundled Tcl/Tk resources are unavailable")
        result["checks"].append("resources")

        from .config import APP_DIR, ensure_app_dirs
        from .paths import resource_root
        root = config_root or APP_DIR
        ensure_app_dirs(root)
        if not (root / "config" / "settings.json").parent.is_dir():
            raise RuntimeError("configuration directory is unavailable")
        bundle = resource_root()
        if not Path(sys.executable).is_file() or not bundle.is_dir():
            raise RuntimeError("packaged executable or bundle directory is unavailable")
        if result["frozen"] and not (bundle / "base_library.zip").is_file():
            raise RuntimeError("bundled Python resources are unavailable")
        result.update({"bundle_root": str(bundle), "config_root": str(root)})
        result["checks"].extend(("config", "bundle"))
        result["status"] = "ok"
    except Exception as exc:
        result["error"] = {"type": type(exc).__name__, "message": str(exc)}
    return result


def write_smoke_result(path: Path, result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
