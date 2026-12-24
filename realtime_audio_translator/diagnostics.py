import os
from dataclasses import dataclass, field
from pathlib import Path

from .ai_auto_tuner import recommend_tuning
from .asr import resident_model_available
from .audio import find_device, same_device_identity, virtual_mic_recaptures_tts
from .config import APP_DIR
from .localization import diagnostic_fields
from .models import MODEL_INVALID, MODEL_MISSING, MODEL_READY, model_status, models_dir
from .offline_translation import OfflineTranslationRegistry, translation_models_dir
from .performance import ASR_BUDGET_SECONDS, ASR_LATENCY, END_TO_END_P95, END_TO_END_P95_BUDGET_SECONDS, QUEUE_WAIT, QUEUE_WAIT_BUDGET_SECONDS, TRANSLATION_BUDGET_SECONDS, TRANSLATION_LATENCY, TTS_PLAYBACK, TTS_STAGE_BUDGET_SECONDS, TTS_SYNTHESIS, metric_value
from .runtime import runtime_blocks_start, runtime_dir, runtime_status


@dataclass(frozen=True)
class DiagnosticIssue:
    code: str
    severity: str
    title: str
    detail: str
    fix: str
    action: str
    # Placeholders for the English texts in localization.DIAGNOSTICS_ENGLISH.
    values: dict = field(default_factory=dict, compare=False)


def offline_translation_ready(config: dict, install: bool = False) -> bool:
    """Whether offline models cover each direction the enabled captures translate; install unpacks added model files."""
    source, target = str(config.get("source_language", "")), str(config.get("target_language", ""))
    pairs = [(source, target)] if config.get("microphone_enabled", True) else []
    if config.get("speaker_enabled", True) and source != "auto":
        pairs.append((target, source))
    if not pairs:
        return True
    registry = OfflineTranslationRegistry(config, install=install)
    return all(registry.available(*pair) for pair in pairs)


def _count(config: dict, key: str) -> int:
    try:
        return max(0, int(float(config.get(key, 0) or 0)))
    except (TypeError, ValueError):
        return 0


def _optional_float(config: dict, key: str) -> float | None:
    try:
        value = config.get(key)
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def _devices_overlap(left: str, right: str) -> bool:
    return same_device_identity(left, right)


def _find_device_safe(name_part: str, want_output: bool) -> int | None:
    try:
        return find_device(name_part, want_output=want_output)
    except Exception:
        return None


def _model_state(config: dict, repo_root: Path) -> str:
    model = config.get("model", "")
    app_models = models_dir(config)
    states = (model_status(model, repo_root / "_models", app_models), model_status(model, repo_root / "models", app_models))
    return MODEL_READY if MODEL_READY in states else MODEL_INVALID if MODEL_INVALID in states else MODEL_MISSING


def collect_diagnostics(config: dict, repo_root: Path) -> list[DiagnosticIssue]:
    issues: list[DiagnosticIssue] = []
    status = runtime_status(runtime_dir(config), config.get("device", "auto"), config.get("compute_type", "auto"))
    if status["corrupt"]:
        issues.append(DiagnosticIssue(
            "runtime_corrupt",
            "error",
            "runtime 未通過完整性驗證",
            f"{status['path']} 的檔案不完整、遭變更，或不是由本程式匯入",
            "使用「匯入已解壓 runtime」重新安裝；只用 CPU 時也可以刪除這個資料夾",
            "open_runtime",
            {"path": status["path"]},
        ))
    elif not status["ready"] and not runtime_blocks_start(status, resident_model_available()):
        issues.append(DiagnosticIssue(
            "runtime_optional",
            "info",
            "未安裝加速用 runtime",
            "語音辨識已內建於程式，用 CPU 不需要 runtime；NVIDIA 顯示卡要靠 runtime 內的 CUDA 元件才能加速",
            "沒有 NVIDIA 顯示卡可略過；有的話請從 Faster-Whisper-XXL 上游下載 runtime 與 CUDA DLL，再用「匯入已解壓 runtime」安裝",
            "open_runtime",
        ))
    elif not status["ready"]:
        cuda = status["device"] == "cuda"
        probe = f"；CUDA probe：{status['cuda_probe_output']}" if "CUDA --checkcuda probe" in status["missing"] else ""
        issues.append(DiagnosticIssue(
            "runtime_missing",
            "error",
            f"找不到可供 {'CUDA' if cuda else 'CPU'} 使用的語音辨識 runtime",
            f"缺少：{', '.join(status['missing'])}{probe}",
            "從 Faster-Whisper-XXL 上游下載 Windows runtime"
            + (" 與 CUDA DLL" if cuda else "")
            + "，解壓後使用「匯入已解壓 runtime」安裝"
            + ("；沒有 NVIDIA 顯示卡時，請把「ASR 裝置」改成 cpu 或 auto" if cuda else ""),
            "open_runtime",
            {"variant": "cuda" if cuda else "cpu", "missing": status["missing"], "probe": f"; CUDA probe: {status['cuda_probe_output']}" if probe else ""},
        ))
    if status["cpu_ready"]:
        cuda_detail = "可用" if status["cuda_ready"] else f"不可用（{', '.join(status['cuda_missing'])}）"
        issues.append(DiagnosticIssue("runtime_capabilities", "info", "runtime 執行能力", f"CPU：可用；CUDA：{cuda_detail}", "依需要選擇 ASR 裝置；CUDA 不可用時可使用 CPU", "optimize_settings", {"cuda": "available" if status["cuda_ready"] else f"unavailable ({', '.join(status['cuda_missing'])})"}))
    model_state = _model_state(config, repo_root)
    if model_state == MODEL_MISSING:
        issues.append(DiagnosticIssue(
            "model_missing",
            "error",
            "找不到語音辨識模型",
            f"目前模型：{config.get('model', '')}",
            "按「下載模型」，或把模型 zip 解壓到 models 資料夾",
            "download_model",
            {"model": config.get("model", "")},
        ))
    elif model_state == MODEL_INVALID:
        issues.append(DiagnosticIssue(
            "model_corrupt",
            "error",
            "語音辨識模型不完整或損毀",
            f"目前模型：{config.get('model', '')}",
            "刪除不完整模型後按「下載模型」重新下載，或重新解壓完整模型",
            "download_model",
            {"model": config.get("model", "")},
        ))
    tts_overlaps_speaker = _devices_overlap(config.get("speaker_device", ""), config.get("tts_output_device", ""))
    speaker_tts_overlaps_speaker = config.get("speaker_tts_enabled", False) and _devices_overlap(config.get("speaker_device", ""), config.get("speaker_tts_output_device", ""))
    if config.get("speaker_enabled", True) and config.get("tts_enabled", True) and (tts_overlaps_speaker or speaker_tts_overlaps_speaker):
        issues.append(DiagnosticIssue(
            "feedback_risk",
            "warning",
            "可能發生音訊回授",
            "喇叭來源與翻譯語音輸出看起來是同一個裝置",
            "把翻譯語音改到不同的輸出端點，或先關閉「播放對方翻譯」",
            "audio_settings",
        ))
    if config.get("tts_enabled", True) and config.get("virtual_mic_enabled", False) and not config.get("tts_output_device"):
        issues.append(DiagnosticIssue(
            "virtual_mic_route",
            "warning",
            "虛擬麥克風輸出可能未設定",
            "「TTS 輸出」仍使用系統預設端點",
            "選擇虛擬音訊線的輸出端點，並在通話軟體選擇對應的輸入端點",
            "audio_settings",
        ))
    tts_output_device = str(config.get("tts_output_device", ""))
    virtual_input_device = str(config.get("virtual_mic_input_device", ""))
    if (
        config.get("tts_enabled", True)
        and config.get("virtual_mic_enabled", False)
        and tts_output_device
        and _find_device_safe(tts_output_device, want_output=True) is None
    ):
        issues.append(DiagnosticIssue(
            "virtual_mic_device_missing",
            "warning",
            "找不到虛擬音訊輸出",
            "已儲存的虛擬音訊端點目前不可用",
            "重新連接虛擬音訊裝置，或重新選擇輸出端點",
            "audio_settings",
        ))
    if config.get("tts_enabled", True) and config.get("virtual_mic_enabled", False) and not virtual_input_device:
        issues.append(DiagnosticIssue(
            "virtual_mic_input_missing",
            "warning",
            "未選擇虛擬麥克風檢查輸入",
            "無法驗證虛擬音訊線的接收端點",
            "選擇與 TTS 輸出配對的虛擬音訊輸入端點",
            "audio_settings",
            {"variant": "unset"},
        ))
    if virtual_input_device and _find_device_safe(virtual_input_device, want_output=False) is None:
        issues.append(DiagnosticIssue(
            "virtual_mic_input_missing",
            "warning",
            "找不到虛擬麥克風輸入",
            "已儲存的虛擬音訊輸入端點目前不可用",
            "重新連接虛擬音訊裝置，或重新選擇輸入端點",
            "audio_settings",
        ))
    if config.get("microphone_enabled", True) and config.get("tts_enabled", True) and config.get("virtual_mic_enabled", False) and virtual_mic_recaptures_tts(config.get("microphone_device", ""), virtual_input_device):
        issues.append(DiagnosticIssue(
            "microphone_feedback_risk",
            "warning",
            "麥克風可能收到翻譯語音",
            "「麥克風來源」與虛擬音訊線的接收端點相同，會把翻譯語音再收回來",
            "「麥克風來源」請選實體麥克風；通話軟體才選虛擬音訊輸入端點",
            "audio_settings",
        ))
    if config.get("speaker_enabled", True) and _find_device_safe(config.get("speaker_device", ""), want_output=True) is None:
        issues.append(DiagnosticIssue("speaker_device_missing", "warning", "找不到喇叭來源", "未選到可用輸出裝置", "選擇正在播放 Discord 或遊戲語音的喇叭", "audio_settings"))
    if config.get("microphone_enabled", True) and _find_device_safe(config.get("microphone_device", ""), want_output=False) is None:
        issues.append(DiagnosticIssue("microphone_device_missing", "warning", "找不到麥克風", "未選到可用輸入裝置", "選擇你的實體麥克風", "audio_settings"))
    cloud = [name for name in (config.get("provider"), config.get("tts_provider")) if name in ("openai", "google")]
    if "openai" in cloud and not os.environ.get("OPENAI_API_KEY"):
        issues.append(DiagnosticIssue("cloud_credentials_missing", "error", "OpenAI API key 未設定", "OpenAI 翻譯服務需要 OPENAI_API_KEY", "設定環境變數 OPENAI_API_KEY，或改回本機翻譯服務", "api_settings", {"variant": "openai"}))
    if "google" in cloud and (not config.get("google_project_id") or not config.get("google_service_account_json")):
        issues.append(DiagnosticIssue("cloud_credentials_missing", "error", "Google 憑證未設定", "Google 翻譯服務需要專案 ID 與服務帳戶 JSON", "填入 Google 專案 ID 與 JSON 路徑，或改回本機翻譯服務", "api_settings", {"variant": "google"}))
    if config.get("provider") == "local" and not str(config.get("local_translate_url", "")).strip():
        if not offline_translation_ready(config):
            issues.append(DiagnosticIssue(
                "offline_translation_model_missing",
                "warning",
                "找不到離線翻譯模型",
                f"尚未在 {translation_models_dir(config)} 找到可用的 Argos 離線模型",
                "按「下載離線翻譯模型」下載目前語言的雙向模型，或把 Release 模型 zip 解壓到 translation 資料夾",
                "download_translation_models",
                {"path": translation_models_dir(config)},
            ))
            issues.append(DiagnosticIssue(
                "local_translate_url_missing",
                "info",
                "本機翻譯 URL 未設定",
                "未設定 URL 時會優先使用專案資料夾內的 Argos Translate 離線模型",
                "下載離線翻譯模型，或啟動 LibreTranslate 後填入 http://127.0.0.1:5000/translate",
                "local_translation",
            ))
    if config.get("last_translation_empty"):
        issues.append(DiagnosticIssue(
            "translation_empty",
            "warning",
            "翻譯結果空白",
            "最近一次翻譯沒有回傳文字",
            "檢查翻譯服務、「本機翻譯 URL」或改用其他翻譯服務",
            "local_translation",
        ))
    asr_model_score = _optional_float(config, "last_asr_model_score")
    if asr_model_score is not None:
        issues.append(DiagnosticIssue(
            "asr_model_score_available",
            "info",
            "語音辨識模型分數",
            f"最近平均 log probability 為 {asr_model_score:.2f}；這是未校準模型分數，不是正確率",
            "模型分數僅供比較；請用實際字幕品質判斷是否調整模型或音訊",
            "audio_settings",
            {"score": asr_model_score},
        ))
    elif config.get("last_source_text"):
        issues.append(DiagnosticIssue(
            "asr_model_score_unavailable",
            "info",
            "語音辨識模型分數無法取得",
            "目前 ASR 後端未提供模型分數",
            "請依實際字幕內容判斷辨識品質",
            "audio_settings",
        ))
    if config.get("last_source_text"):
        quality_signal = _optional_float(config, "last_provider_quality_signal")
        if quality_signal is None:
            detail = "翻譯供應商未提供可信品質分數"
            code = "translation_quality_unavailable"
            title = "翻譯品質訊號無法取得"
        else:
            detail = f"最近供應商品質訊號為 {quality_signal:.2f}；不視為校準後正確率"
            code = "translation_quality_signal"
            title = "翻譯供應商品質訊號"
        issues.append(DiagnosticIssue(
            code,
            "info",
            title,
            detail,
            "請依實際翻譯內容判斷品質；需要時可按「修正上次翻譯」加入術語",
            "local_translation",
            {"score": quality_signal},
        ))
    if config.get("last_translation_heuristic_warning"):
        issues.append(DiagnosticIssue(
            "translation_heuristic_warning",
            "info",
            "翻譯啟發式提示",
            str(config["last_translation_heuristic_warning"]),
            "提示不是品質分數；請依實際翻譯內容判斷品質",
            "local_translation",
            {"notice": str(config["last_translation_heuristic_warning"])},
        ))
    if config.get("last_tts_failed"):
        issues.append(DiagnosticIssue(
            "tts_no_sound",
            "warning",
            "TTS 沒有聲音",
            "最近一次翻譯語音播放失敗",
            "檢查「TTS 輸出」、VB-CABLE 與 TTS 服務設定",
            "audio_settings",
        ))
    tts_synthesis = metric_value(config, TTS_SYNTHESIS) or 0
    tts_playback = metric_value(config, TTS_PLAYBACK) or 0
    if tts_synthesis > TTS_STAGE_BUDGET_SECONDS or tts_playback > TTS_STAGE_BUDGET_SECONDS:
        issues.append(DiagnosticIssue(
            "tts_latency_high",
            "warning",
            "TTS 延遲過高",
            f"合成約 {tts_synthesis:.1f} 秒；播放約 {tts_playback:.1f} 秒",
            "合成慢時檢查 TTS 供應商；播放慢時檢查音訊輸出裝置",
            "audio_settings",
            {"synthesis": tts_synthesis, "playback": tts_playback},
        ))
    if config.get("virtual_mic_enabled", False) and config.get("last_virtual_mic_failed"):
        issues.append(DiagnosticIssue(
            "virtual_mic_no_output",
            "warning",
            "Discord 沒有收到虛擬麥克風聲音",
            "最近一次「測試虛擬麥克風」播放失敗",
            "確認「TTS 輸出」與通話軟體麥克風分別選擇虛擬音訊線的配對端點",
            "audio_settings",
        ))
    if config.get("last_asr_failed"):
        cause = str(config.get("last_error") or "").strip()
        issues.append(DiagnosticIssue(
            "asr_runtime_failed",
            "error",
            "語音辨識無法啟動",
            cause or "最近一次啟動語音辨識失敗",
            "重新下載模型；使用 CUDA 時請確認 runtime 與 CUDA12 DLL 完整，或把「ASR 裝置」改成 cpu",
            "open_runtime",
            {"cause": cause or "Speech recognition failed to load the last time a session started"},
        ))
    if config.get("last_ffmpeg_failed"):
        issues.append(DiagnosticIssue(
            "ffmpeg_failed",
            "error",
            "ffmpeg 無法呼叫",
            "最近一次 runtime 檢查無法執行 ffmpeg",
            "重新解壓 runtime zip，確認 ffmpeg.exe 直接放在 runtime 資料夾",
            "open_runtime",
        ))
    if config.get("last_mic_quiet"):
        issues.append(DiagnosticIssue(
            "microphone_no_sound",
            "warning",
            "麥克風沒有聲音",
            "最近一次「測試麥克風」音量低於語音門檻",
            "確認麥克風輸入裝置、系統音量與權限設定",
            "audio_settings",
        ))
    if config.get("last_speaker_quiet"):
        issues.append(DiagnosticIssue(
            "speaker_no_sound",
            "warning",
            "系統音訊沒有聲音",
            "最近一次「測試喇叭」沒有偵測到有效聲音",
            "播放 Discord 或遊戲語音後再測試，並確認喇叭來源選對裝置",
            "audio_settings",
        ))
    if config.get("source_language") == "auto":
        language_model_score = _optional_float(config, "last_language_model_score")
        if language_model_score is not None and language_model_score < 0.7:
            detected = config.get("last_detected_language") or "目前語言"
            issues.append(DiagnosticIssue(
                "language_model_score_low",
                "info",
                "語言判斷模型分數偏低",
                f"最近偵測為 {detected}，模型分數 {language_model_score:.2f}；不視為校準後正確率",
                "若字幕語言跳動，請把「來源語言」從 auto 改成固定語言。",
                "language_settings",
                {"language": config.get("last_detected_language") or "the current language", "score": language_model_score},
            ))
        elif config.get("last_detected_language") and language_model_score is None:
            issues.append(DiagnosticIssue(
                "language_model_score_unavailable",
                "info",
                "語言模型分數無法取得",
                f"最近偵測為 {config['last_detected_language']}，但後端未提供模型分數",
                "若字幕語言跳動，請把「來源語言」從 auto 改成固定語言。",
                "language_settings",
                {"language": config["last_detected_language"]},
            ))
    asr_latency = metric_value(config, ASR_LATENCY) or 0
    translation_latency = metric_value(config, TRANSLATION_LATENCY) or 0
    queue_wait = metric_value(config, QUEUE_WAIT) or 0
    p95_latency = metric_value(config, END_TO_END_P95) or 0
    if asr_latency > ASR_BUDGET_SECONDS:
        issues.append(DiagnosticIssue("asr_latency_high", "warning", "ASR 推論過慢", f"最近一次 ASR 約 {asr_latency:.1f} 秒", "改用較小模型、GPU 或低延遲分段", "optimize_settings", {"seconds": asr_latency}))
    rate_limits = _count(config, "last_rate_limit_count")
    dropped_segments = _count(config, "last_dropped_segments")
    if translation_latency > TRANSLATION_BUDGET_SECONDS or rate_limits > 0:
        title = "翻譯網路或供應商過慢" if config.get("provider") in {"google", "openai"} else "本機翻譯過慢"
        issues.append(DiagnosticIssue("translation_latency_high", "warning", title, f"最近一次翻譯約 {translation_latency:.1f} 秒；限流 {rate_limits} 次", "檢查網路、API 限流，或改用本機翻譯", "api_settings", {"seconds": translation_latency, "limits": rate_limits}))
    if queue_wait > QUEUE_WAIT_BUDGET_SECONDS or dropped_segments > 0:
        issues.append(DiagnosticIssue("audio_queue_backlog", "warning", "音訊佇列處理落後", f"等待約 {queue_wait:.1f} 秒；已略過 {dropped_segments} 段", "縮短分段、改用較快模型，或降低輸入負載", "optimize_settings", {"seconds": queue_wait, "dropped": dropped_segments}))
    if p95_latency > END_TO_END_P95_BUDGET_SECONDS:
        issues.append(DiagnosticIssue(
            "subtitle_latency_high",
            "warning",
            "字幕延遲過高",
            f"端到端 p95 延遲約 {p95_latency:.1f} 秒",
            "按「自動優化」套用低延遲分段與 VAD 設定",
            "optimize_settings",
            {"seconds": p95_latency},
        ))
    cuda_devices = config.get("last_cuda_devices")
    tuning_cuda_devices = 1
    tuning_vram_gb = 4
    if cuda_devices not in (None, ""):
        try:
            cuda_devices = int(float(cuda_devices))
        except Exception:
            cuda_devices = 0
        try:
            vram_gb = int(float(config.get("last_vram_gb") or 0))
        except Exception:
            vram_gb = 0
        tuning_cuda_devices = cuda_devices
        tuning_vram_gb = vram_gb
        if config.get("device") == "cuda" and cuda_devices < 1:
            issues.append(DiagnosticIssue(
                "gpu_unavailable",
                "warning",
                "GPU 不支援或無法使用",
                "最近一次 CUDA 檢查沒有偵測到可用 GPU",
                "按「自動優化」切換 CPU 與較小模型，或確認 CUDA12 runtime 已解壓",
                "optimize_settings",
            ))
        if cuda_devices >= 1 and vram_gb < 4 and str(config.get("model", "")).startswith("large"):
            issues.append(DiagnosticIssue(
                "gpu_low_vram",
                "warning",
                "GPU 記憶體不足",
                f"最近一次 CUDA 檢查 VRAM 約 {vram_gb} GB",
                "按「自動優化」改用 medium 模型",
                "optimize_settings",
                {"vram": vram_gb},
            ))
    if config.get("ai_auto_optimize", True):
        tuning = recommend_tuning(config, cuda_devices=tuning_cuda_devices, vram_gb=tuning_vram_gb)
        if tuning:
            issues.append(DiagnosticIssue(
                "auto_tune_recommended",
                "info",
                "可套用自動優化建議",
                "；".join(item.title for item in tuning),
                "按「自動優化」套用建議設定",
                "optimize_settings",
                {"items": [item.title for item in tuning]},
            ))
    last_error = str(config.get("last_error") or "").strip()
    if last_error:
        issues.append(DiagnosticIssue(
            "recent_error",
            "warning",
            "最近錯誤提示",
            last_error,
            "先依上方診斷項目處理；需要細節時開啟 app.log 查看最近事件",
            "open_logs",
            {"error": last_error},
        ))
    if config.get("app_language") == "en":
        issues = [DiagnosticIssue(issue.code, issue.severity, *diagnostic_fields("en", issue.code, issue.title, issue.detail, issue.fix, issue.values), issue.action) for issue in issues]
    return issues
