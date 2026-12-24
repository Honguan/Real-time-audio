import os
import subprocess
import tempfile
import time
import wave
from pathlib import Path

from .audio import find_device


# Preferred Windows language IDs (hex) per target language; other regions of the same language are used last.
SAPI_LANGUAGES = {"zh": "404;804", "en": "409", "ja": "411", "ko": "412"}
MISSING_VOICE_EXIT_CODE = 3


class LocalVoiceUnavailable(RuntimeError):
    """No installed Windows voice speaks the requested language."""


def play_linear16(audio: bytes, device_name: str = "", samplerate: int = 24000, cancel_event=None, volume: int = 100) -> None:
    import numpy as np
    import sounddevice as sd

    if cancel_event is not None and cancel_event.is_set():
        return
    device = find_device(device_name, want_output=True)
    data = np.frombuffer(audio, dtype="int16")
    volume = max(0, min(100, int(volume)))
    if volume != 100:
        data = (data.astype("int32") * volume // 100).clip(-32768, 32767).astype("int16")
    block_frames = max(1, samplerate // 20)
    hostapi = sd.query_hostapis(sd.query_devices(device)["hostapi"])["name"]
    extra_settings = sd.WasapiSettings(auto_convert=True) if hostapi == "Windows WASAPI" else None
    with sd.OutputStream(samplerate=samplerate, device=device, channels=1, dtype="int16", extra_settings=extra_settings) as stream:
        for offset in range(0, len(data), block_frames):
            if cancel_event is not None and cancel_event.is_set():
                stream.abort()
                return
            stream.write(data[offset:offset + block_frames])


def _play_wav(path: Path, device_name: str, cancel_event=None) -> None:
    with wave.open(str(path), "rb") as handle:
        if handle.getsampwidth() != 2:
            raise RuntimeError("本機 TTS 輸出不是 16-bit PCM")
        play_linear16(handle.readframes(handle.getnframes()), device_name, handle.getframerate(), cancel_event)


def list_windows_sapi_voices() -> list[str]:
    # Pipe UTF-8 so non-ASCII voice names decode the same under any console code page or Python UTF-8 mode.
    script = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$voice = New-Object -ComObject SAPI.SpVoice
foreach ($candidate in $voice.GetVoices()) {
    $candidate.GetDescription()
}
"""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def speak_windows_sapi(text: str, device_name: str = "", rate: int = 0, volume: int = 100, voice_name: str = "", cancel_event=None, target_language: str = "") -> dict[str, float]:
    script = r"""
$voice = New-Object -ComObject SAPI.SpVoice
$voice.Rate = [int]$env:RAT_TTS_RATE
$voice.Volume = [int]$env:RAT_TTS_VOLUME
$voiceName = $env:RAT_TTS_VOICE
if ($env:RAT_TTS_LANGUAGES) {
    $languages = $env:RAT_TTS_LANGUAGES -split ';'
    $primary = [Convert]::ToInt32($languages[0], 16) -band 0x3FF
    $selected = $null
    $best = 0
    foreach ($candidate in $voice.GetVoices()) {
        foreach ($language in $candidate.GetAttribute('Language') -split ';') {
            if (-not $language -or ([Convert]::ToInt32($language, 16) -band 0x3FF) -ne $primary) { continue }
            $position = [Array]::IndexOf($languages, $language.TrimStart('0'))
            $score = if ($voiceName -and $candidate.GetDescription() -like "*$voiceName*") { 100 } elseif ($position -ge 0) { 10 - $position } else { 1 }
            if ($score -gt $best) {
                $best = $score
                $selected = $candidate
            }
        }
    }
    if ($null -eq $selected) { exit 3 }
    $voice.Voice = $selected
} elseif ($voiceName) {
    foreach ($candidate in $voice.GetVoices()) {
        if ($candidate.GetDescription() -like "*$voiceName*") {
            $voice.Voice = $candidate
            break
        }
    }
}
$wavPath = $env:RAT_TTS_WAV
if ($wavPath) {
    $stream = New-Object -ComObject SAPI.SpFileStream
    $stream.Open($wavPath, 3, $false)
    $voice.AudioOutputStream = $stream
}
[void]$voice.Speak($env:RAT_TTS_TEXT)
if ($wavPath) {
    $stream.Close()
}
"""
    with tempfile.TemporaryDirectory() as tmp:
        wav_path = Path(tmp) / "sapi.wav"
        env = os.environ.copy()
        env["RAT_TTS_TEXT"] = text
        env["RAT_TTS_WAV"] = str(wav_path) if device_name else ""
        env["RAT_TTS_RATE"] = str(max(-10, min(10, int(rate))))
        env["RAT_TTS_VOLUME"] = str(max(0, min(100, int(volume))))
        env["RAT_TTS_VOICE"] = voice_name
        env["RAT_TTS_LANGUAGES"] = SAPI_LANGUAGES.get(target_language.split("-")[0].lower(), "")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script]
        stage_started = time.perf_counter()
        stage_started_at = time.time()
        try:
            if cancel_event is None:
                subprocess.run(command, check=True, env=env, creationflags=creationflags)
            else:
                process = subprocess.Popen(command, env=env, creationflags=creationflags)
                while process.poll() is None:
                    if cancel_event.wait(0.05):
                        process.terminate()
                        try:
                            process.wait(1)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                        return {}
                if process.returncode:
                    raise subprocess.CalledProcessError(process.returncode, command)
        except subprocess.CalledProcessError as exc:
            if env["RAT_TTS_LANGUAGES"] and exc.returncode == MISSING_VOICE_EXIT_CODE:
                raise LocalVoiceUnavailable(target_language) from exc
            raise
        if device_name:
            synthesis_completed_at = time.time()
            synthesis_seconds = time.perf_counter() - stage_started
            playback_started = time.perf_counter()
            playback_started_at = time.time()
            _play_wav(wav_path, device_name, cancel_event)
            return {
                "tts_synthesis_started_at": stage_started_at,
                "tts_synthesis_completed_at": synthesis_completed_at,
                "tts_playback_started_at": playback_started_at,
                "tts_playback_completed_at": time.time(),
                "last_tts_synthesis_seconds": synthesis_seconds,
                "last_tts_playback_seconds": time.perf_counter() - playback_started,
            }
        return {
            "tts_synthesis_started_at": stage_started_at,
            "tts_synthesis_completed_at": stage_started_at,
            "tts_playback_started_at": stage_started_at,
            "tts_playback_completed_at": time.time(),
            "last_tts_synthesis_seconds": 0.0,
            "last_tts_playback_seconds": time.perf_counter() - stage_started,
        }
