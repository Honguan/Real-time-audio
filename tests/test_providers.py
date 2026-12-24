import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
import numpy as np
from realtime_audio_translator.archive_install import verify_install_manifest, write_install_manifest
from realtime_audio_translator.audio import device_identity
from realtime_audio_translator.chinese import to_traditional
from realtime_audio_translator.config import DEFAULT_CONFIG, _has_reparse_point, clear_cache, clear_logs, ensure_app_dirs, ensure_glossary_file, load_config, log_files_to_clear, save_audio_devices, save_config
from realtime_audio_translator.ai_memory import add_glossary_term, cache_translation, cached_translation
from realtime_audio_translator.offline_translation import OfflineTranslationRegistry, download_translation_models, install_translation_models, normalize_translation_text, translation_model_available, translation_model_pairs, translation_models_dir
from realtime_audio_translator.providers import HttpClient, ProviderRequestError, TextToSpeech, Translator, build_google_translate_request, build_openai_translation_request, google_access_token


class ProvidersTests(unittest.TestCase):
    def test_http_client_reuses_session_connections(self):
        calls = []

        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"output_text": "translated"}

        config = DEFAULT_CONFIG.copy()
        config.update({"provider": "openai", "translation_cache_enabled": False})
        translator = Translator(config)
        session = translator.http.session
        session.post = lambda *args, **kwargs: calls.append((args, kwargs)) or Response()
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}):
            first = translator.translate("one", "en", "zh")
            second = translator.translate("two", "en", "zh")

        self.assertIs(translator.http.session, session)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(isinstance(call[1]["timeout"], tuple) for call in calls))
        self.assertIsNone(first.provider_quality_signal)
        self.assertIsNone(second.provider_quality_signal)

    def test_http_client_retries_429_and_5xx_with_defined_backoff(self):
        class Response:
            def __init__(self, status_code, headers=None):
                self.status_code = status_code
                self.headers = headers or {}

        client = HttpClient()
        responses = [Response(429, {"Retry-After": "0.75"}), Response(507), Response(200)]
        calls = []
        client.session.post = lambda *args, **kwargs: calls.append(kwargs) or responses.pop(0)
        delays = []
        with patch("realtime_audio_translator.providers.random.uniform", return_value=0.05), patch("realtime_audio_translator.providers.time.sleep", delays.append):
            response = client.post("https://example.invalid")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 3)
        self.assertEqual(delays, [0.75, 0.55])

    def test_http_client_caps_network_retries_and_returns_structured_error(self):
        client = HttpClient()
        calls = []

        def fail(*args, **kwargs):
            calls.append(kwargs)
            raise requests.ConnectTimeout("offline")

        client.session.post = fail
        with patch("realtime_audio_translator.providers.random.uniform", return_value=0), patch("realtime_audio_translator.providers.time.sleep"):
            with self.assertRaises(ProviderRequestError) as raised:
                client.post("https://example.invalid")

        self.assertEqual((raised.exception.kind, raised.exception.attempts), ("connect_timeout", 3))
        self.assertEqual(len(calls), 3)

    def test_http_client_cancellation_and_budget_prevent_new_attempts(self):
        for cancelled, budget, expected_kind in ((True, 8.0, "cancelled"), (False, 0.0, "timeout")):
            with self.subTest(expected_kind=expected_kind):
                cancel = threading.Event()
                if cancelled:
                    cancel.set()
                client = HttpClient(cancel_event=cancel)
                calls = []
                client.session.post = lambda *args, **kwargs: calls.append(True)
                with patch("realtime_audio_translator.providers.HTTP_BUDGET_SECONDS", budget):
                    with self.assertRaises(ProviderRequestError) as raised:
                        client.post("https://example.invalid")
                self.assertEqual(raised.exception.kind, expected_kind)
                self.assertEqual(calls, [])

        cancel = threading.Event()
        client = HttpClient(cancel_event=cancel)
        client.session.post = lambda *args, **kwargs: cancel.set() or type("Response", (), {"status_code": 200})()
        with self.assertRaises(ProviderRequestError) as raised:
            client.post("https://example.invalid")
        self.assertEqual(raised.exception.kind, "cancelled")

    def test_google_access_token_reuses_credentials_until_near_expiry(self):
        import realtime_audio_translator.providers as providers_module

        created = []
        refreshed = []

        class Credentials:
            token = None
            expiry = None

            @classmethod
            def from_service_account_file(cls, path, scopes):
                created.append((path, scopes))
                return cls()

            def refresh(self, request):
                refreshed.append(request)
                assert request("https://oauth2.googleapis.com/token", method="POST").status == 200
                self.token = f"token-{len(refreshed)}"
                self.expiry = datetime.now(timezone.utc) + timedelta(hours=1)

        service_account_module = type(sys)("google.oauth2.service_account")
        service_account_module.Credentials = Credentials
        http = HttpClient()

        class Response:
            status_code = 200
            headers = {}
            content = b"{}"

        auth_requests = []
        http.session.post = lambda *args, **kwargs: auth_requests.append((args, kwargs)) or Response()
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "service-account.json"
            key.write_text("{}", encoding="utf-8")
            providers_module._GOOGLE_CREDENTIALS.clear()
            with patch.dict(sys.modules, {
                "google.oauth2.service_account": service_account_module,
            }):
                tokens = [google_access_token(str(key), http) for _ in range(100)]
                credentials = next(iter(providers_module._GOOGLE_CREDENTIALS.values()))
                credentials.expiry = datetime.now(timezone.utc) + timedelta(minutes=4)
                refreshed_token = google_access_token(str(key), http)

        self.assertEqual(len(created), 1)
        self.assertEqual(len(refreshed), 2)
        self.assertEqual(len(auth_requests), 2)
        self.assertEqual(set(tokens), {"token-1"})
        self.assertEqual(refreshed_token, "token-2")
        providers_module._GOOGLE_CREDENTIALS.clear()

    def test_provider_request_builders_do_not_embed_secrets(self):
        openai = build_openai_translation_request("hello", "zh-TW", "en")
        self.assertEqual(openai["headers"]["Authorization"], "Bearer ${OPENAI_API_KEY}")
        self.assertIn("Translate", openai["json"]["input"])

    def test_translation_returns_no_quality_signal_when_provider_does_not_supply_one(self):
        config = DEFAULT_CONFIG.copy()
        config["provider"] = "local"
        config["translation_cache_enabled"] = False
        translator = Translator(config)
        translator._local_translate = lambda text, source, target: "你好"

        result = translator.translate("hello", "en", "zh")

        self.assertEqual(result.text, "你好")
        self.assertIsNone(result.provider_quality_signal)
        self.assertIsNone(result.heuristic_warning)

        translator._local_translate = lambda text, source, target: text
        passthrough = translator.translate("unchanged", "en", "zh")
        self.assertIsNone(passthrough.provider_quality_signal)
        self.assertIn("與原文相同", passthrough.heuristic_warning)

        google_config = {**config, "provider": "google"}
        google = Translator(google_config)
        google._google_translate = lambda text, source, target: "你好"
        self.assertIsNone(google.translate("hello", "en", "zh").provider_quality_signal)

        contextual = build_openai_translation_request("it", "zh-TW", "en", context=[("hello", "你好")])
        self.assertIn("Recent context", contextual["json"]["input"])
        self.assertIn("hello -> 你好", contextual["json"]["input"])

        formal = build_openai_translation_request("hello", "zh-TW", "en", style="formal")
        self.assertIn("Style: formal.", formal["json"]["input"])

        glossary = build_openai_translation_request("push", "zh-TW", "en", glossary={"push": "push lane"})
        self.assertIn("Use these glossary translations first", glossary["json"]["input"])
        self.assertIn("push -> push lane", glossary["json"]["input"])

        google = build_google_translate_request("hello", "zh-TW", "en", "project-1")
        self.assertIn("/projects/project-1:translateText", google["url"])
        self.assertEqual(google["json"]["targetLanguageCode"], "zh-TW")

    def test_local_provider_fails_without_translation_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")
            translator = Translator(config)

            with patch("realtime_audio_translator.providers.translate_offline", return_value=""), patch.object(translator, "_argos_translate", return_value=""), patch("requests.post") as post:
                with self.assertRaisesRegex(RuntimeError, "找不到 zh→en 的本機翻譯模型"):
                    translator.translate("你好", "zh", "en")

            post.assert_not_called()

    def test_local_provider_can_use_installed_argos_without_url(self):
        class Translation:
            def translate(self, text):
                return f"本機:{text}"

        class Language:
            def __init__(self, code):
                self.code = code

            def get_translation(self, target):
                return Translation()

        package = type(sys)("argostranslate")
        module = type(sys)("argostranslate.translate")
        package.translate = module
        module.get_installed_languages = lambda: [Language("en"), Language("zh")]
        original_package = sys.modules.get("argostranslate")
        original_module = sys.modules.get("argostranslate.translate")
        sys.modules["argostranslate"] = package
        sys.modules["argostranslate.translate"] = module
        try:
            with tempfile.TemporaryDirectory() as tmp:
                config = DEFAULT_CONFIG.copy()
                config["provider"] = "local"
                config["models_path"] = str(Path(tmp) / "models")
                config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")
                translator = Translator(config)

                result = translator.translate("hello", "en", "zh-TW")
                self.assertEqual(result.text, "本機:hello")
                self.assertIsNone(result.provider_quality_signal)
        finally:
            if original_package is None:
                sys.modules.pop("argostranslate", None)
            else:
                sys.modules["argostranslate"] = original_package
            if original_module is None:
                sys.modules.pop("argostranslate.translate", None)
            else:
                sys.modules["argostranslate.translate"] = original_module

    def test_argos_inference_is_serialized_across_translators(self):
        active = 0
        max_active = 0
        active_lock = threading.Lock()

        class Translation:
            def translate(self, text):
                nonlocal active, max_active
                with active_lock:
                    active += 1
                    max_active = max(max_active, active)
                threading.Event().wait(0.01)
                with active_lock:
                    active -= 1
                return text

        class Language:
            def __init__(self, code):
                self.code = code

            def get_translation(self, target):
                return Translation()

        package = type(sys)("argostranslate")
        module = type(sys)("argostranslate.translate")
        package.translate = module
        module.get_installed_languages = lambda: [Language("en"), Language("zh")]
        with patch.dict(sys.modules, {"argostranslate": package, "argostranslate.translate": module}):
            translators = [Translator(DEFAULT_CONFIG.copy()), Translator(DEFAULT_CONFIG.copy())]
            threads = [
                threading.Thread(target=translator._argos_translate, args=(str(index), "en", "zh"))
                for index, translator in enumerate(translators * 10)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(max_active, 1)

    def test_local_provider_uses_project_offline_translation_models_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")
            with patch("realtime_audio_translator.providers.translate_offline", return_value="離線:hello"):
                translator = Translator(config)

                result = translator.translate("hello", "en", "zh")
                self.assertEqual(result.text, "離線:hello")
                self.assertIsNone(result.provider_quality_signal)

    def test_local_translation_model_assets_import_from_configured_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["models_path"] = str(Path(tmp) / "models")
            model_file = translation_models_dir(config) / "en_zh.argosmodel"
            model_file.parent.mkdir(parents=True)
            with zipfile.ZipFile(model_file, "w") as archive:
                archive.writestr("translate-en_zh/metadata.json", '{"from_code":"en","to_code":"zh"}')
                archive.writestr("translate-en_zh/model/model.bin", b"model")
                archive.writestr("translate-en_zh/sentencepiece.model", b"sentencepiece")

            self.assertEqual(install_translation_models(config), 1)

            package = translation_models_dir(config) / "packages" / "translate-en_zh"
            self.assertTrue((package / "metadata.json").is_file())
            self.assertTrue(verify_install_manifest(package, verify_hashes=True))

    def test_changed_translation_model_discards_loaded_inference_objects(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["models_path"] = str(Path(tmp) / "models")
            model_file = translation_models_dir(config) / "en_zh.argosmodel"
            model_file.parent.mkdir(parents=True)
            with zipfile.ZipFile(model_file, "w") as archive:
                archive.writestr("translate-en_zh/metadata.json", '{"from_code":"en","to_code":"zh"}')
                archive.writestr("translate-en_zh/model/model.bin", b"model")
                archive.writestr("translate-en_zh/sentencepiece.model", b"sentencepiece")
            registry = OfflineTranslationRegistry(config, install=False)
            self.assertFalse(registry.available("en", "zh"))
            install_translation_models(config)
            package = translation_models_dir(config) / "packages" / "translate-en_zh"
            registry.reload(install=False)
            self.assertTrue(registry.available("en", "zh"))
            registry.translators[package] = object()
            registry.tokenizers[package] = object()
            (package / "model" / "model.bin").write_bytes(b"stale-model")
            registry.reload(install=False)
            self.assertFalse(registry.available("en", "zh"))
            write_install_manifest(package)
            registry.reload(install=False)

            self.assertTrue(registry.available("en", "zh"))
            self.assertNotIn(package, registry.translators)
            self.assertNotIn(package, registry.tokenizers)

            shutil.rmtree(package)
            registry.reload(install=False)
            self.assertFalse(registry.available("en", "zh"))

    def test_offline_registry_reuses_discovery_and_models_across_concurrent_translation(self):
        import realtime_audio_translator.offline_translation as offline_module

        tokenizer_loads = 0
        translator_loads = 0

        class Tokenizer:
            def __init__(self, **_kwargs):
                nonlocal tokenizer_loads
                tokenizer_loads += 1

            def encode(self, text, **_kwargs):
                return [text]

            def decode(self, _tokens):
                return "translated"

        class Result:
            hypotheses = [["translated"]]

        class Model:
            def __init__(self, *_args, **_kwargs):
                nonlocal translator_loads
                translator_loads += 1

            def translate_batch(self, *_args, **_kwargs):
                return [Result()]

        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["models_path"] = str(Path(tmp) / "models")
            package = translation_models_dir(config) / "packages" / "translate-en_zh"
            (package / "model").mkdir(parents=True)
            (package / "model" / "model.bin").write_bytes(b"model")
            (package / "sentencepiece.model").write_bytes(b"sentencepiece")
            (package / "metadata.json").write_text('{"from_code":"en","to_code":"zh"}', encoding="utf-8")
            write_install_manifest(package)
            ctranslate2 = type(sys)("ctranslate2")
            ctranslate2.Translator = Model
            sentencepiece = type(sys)("sentencepiece")
            sentencepiece.SentencePieceProcessor = Tokenizer
            with patch.object(offline_module, "_installed_packages", wraps=offline_module._installed_packages) as discovery:
                registry = OfflineTranslationRegistry(config, install=False)
                results = []
                threads = [threading.Thread(target=lambda: results.append(registry.translate("hello", "en", "zh"))) for _ in range(12)]
                with patch.dict(sys.modules, {"ctranslate2": ctranslate2, "sentencepiece": sentencepiece}):
                    for thread in threads:
                        thread.start()
                    for thread in threads:
                        thread.join()

            self.assertEqual(results, ["translated"] * 12)
            self.assertEqual(discovery.call_count, 1)
            self.assertEqual((tokenizer_loads, translator_loads), (1, 1))
            self.assertGreater(registry.stats()["model_bytes"], 0)
            self.assertEqual(registry.stats()["loaded_models"], 1)

            entered = threading.Event()
            release = threading.Event()
            reloaded = threading.Event()

            class BlockingModel(Model):
                def translate_batch(self, *_args, **_kwargs):
                    entered.set()
                    release.wait(1)
                    return [Result()]

            registry.translators[package] = BlockingModel()
            translating = threading.Thread(target=registry.translate, args=("hello", "en", "zh"))
            reloading = threading.Thread(target=lambda: (registry.reload(install=False), reloaded.set()))
            with patch.dict(sys.modules, {"ctranslate2": ctranslate2, "sentencepiece": sentencepiece}):
                translating.start()
                self.assertTrue(entered.wait(1))
                reloading.start()
                self.assertFalse(reloaded.wait(0.05))
                release.set()
                translating.join()
                reloading.join()
            self.assertTrue(reloaded.is_set())

    def test_offline_registry_benchmark_avoids_steady_state_discovery(self):
        import realtime_audio_translator.offline_translation as offline_module

        config = DEFAULT_CONFIG.copy()

        def slow_discovery(_config):
            time.sleep(0.002)
            return []

        with patch.object(offline_module, "_installed_packages", side_effect=slow_discovery):
            started = time.monotonic()
            for _ in range(10):
                offline_module._installed_packages(config)
            baseline = time.monotonic() - started
            registry = OfflineTranslationRegistry(config, install=False)
            started = time.monotonic()
            for _ in range(10):
                registry.available("en", "zh")
            steady_state = time.monotonic() - started

        self.assertLess(steady_state * 5, baseline)

    def test_argos_install_rejects_archive_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["models_path"] = str(Path(tmp) / "models")
            models_path = translation_models_dir(config)
            model_file = models_path / "malicious.argosmodel"
            model_file.parent.mkdir(parents=True)
            with zipfile.ZipFile(model_file, "w") as archive:
                archive.writestr("../escape.txt", "escape")
                archive.writestr("translate-en_zh/metadata.json", '{"from_code":"en","to_code":"zh"}')
                archive.writestr("translate-en_zh/model/model.bin", b"model")
                archive.writestr("translate-en_zh/sentencepiece.model", b"sentencepiece")

            with self.assertRaises(RuntimeError):
                install_translation_models(config)

            self.assertFalse((models_path / "escape.txt").exists())

    def test_argos_install_failure_preserves_existing_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["models_path"] = str(Path(tmp) / "models")
            models_path = translation_models_dir(config)
            package = models_path / "packages" / "translate-en_zh"
            package.mkdir(parents=True)
            marker = package / "working.txt"
            marker.write_text("working", encoding="utf-8")
            model_file = models_path / "en_zh.argosmodel"
            with zipfile.ZipFile(model_file, "w") as archive:
                archive.writestr("translate-en_zh/metadata.json", '{"from_code":"en","to_code":"zh"}')
                archive.writestr("translate-en_zh/model/model.bin", b"model")
                archive.writestr("translate-en_zh/sentencepiece.model", b"sentencepiece")

            with patch("realtime_audio_translator.offline_translation.atomic_replace_tree", side_effect=RuntimeError("swap failed")):
                with self.assertRaisesRegex(RuntimeError, "swap failed"):
                    install_translation_models(config)

            self.assertEqual(marker.read_text(encoding="utf-8"), "working")

    def test_argos_download_failure_leaves_no_partial_archive(self):
        class IndexResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return [{"from_code": "en", "to_code": "zh", "links": ["https://example.invalid/en_zh.argosmodel"]}]

        class DownloadResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def raise_for_status(self):
                return None

            def iter_content(self, size):
                yield b"partial"
                raise RuntimeError("download failed")

        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["models_path"] = str(Path(tmp) / "models")
            models_path = translation_models_dir(config)
            package = models_path / "packages" / "translate-en_zh"
            package.mkdir(parents=True)
            marker = package / "working.txt"
            marker.write_text("working", encoding="utf-8")

            with patch("requests.get", side_effect=[IndexResponse(), DownloadResponse()]):
                with self.assertRaisesRegex(RuntimeError, "download failed"):
                    download_translation_models(config, "en", "zh")

            self.assertEqual(marker.read_text(encoding="utf-8"), "working")
            self.assertFalse((models_path / "en_zh.argosmodel").exists())
            self.assertEqual(list(models_path.glob("*.tmp")), [])

    def test_offline_translation_uses_english_pivot_for_basic_languages(self):
        self.assertEqual(
            translation_model_pairs("zh", "ja"),
            (("zh", "en"), ("en", "ja"), ("ja", "en"), ("en", "zh")),
        )

    def test_offline_translation_normalizes_sentencepiece_markers(self):
        self.assertEqual(normalize_translation_text("▁这是实时音频翻译测试."), "这是实时音频翻译测试.")
        self.assertEqual(normalize_translation_text("This is▁an▁instant▁voice test."), "This is an instant voice test.")

    def test_offline_translation_model_available_through_english_pivot(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["models_path"] = str(Path(tmp) / "models")
            packages = translation_models_dir(config) / "packages"
            for source, target in (("zh", "en"), ("en", "ja")):
                package = packages / f"translate-{source}_{target}"
                (package / "model").mkdir(parents=True)
                (package / "sentencepiece.model").write_bytes(b"test")
                (package / "metadata.json").write_text(
                    json.dumps({"from_code": source, "to_code": target}), encoding="utf-8"
                )
                write_install_manifest(package)

            self.assertTrue(translation_model_available(config, "zh", "ja"))

    def test_translation_model_verification_rejects_same_size_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["models_path"] = str(Path(tmp) / "models")
            package = translation_models_dir(config) / "packages" / "translate-en_zh"
            model = package / "model" / "model.bin"
            model.parent.mkdir(parents=True)
            model.write_bytes(b"good")
            (package / "sentencepiece.model").write_bytes(b"sentencepiece")
            (package / "metadata.json").write_text('{"from_code":"en","to_code":"zh"}', encoding="utf-8")
            write_install_manifest(package)
            self.assertTrue(translation_model_available(config, "en", "zh"))

            modified = model.stat().st_mtime_ns + 1_000_000
            model.write_bytes(b"evil")
            os.utime(model, ns=(modified, modified))

            self.assertFalse(translation_model_available(config, "en", "zh"))

    def test_local_argos_translation_persists_cache_without_url(self):
        class Translation:
            def translate(self, text):
                return f"本機:{text}"

        class Language:
            def __init__(self, code):
                self.code = code

            def get_translation(self, target):
                return Translation()

        package = type(sys)("argostranslate")
        module = type(sys)("argostranslate.translate")
        package.translate = module
        module.get_installed_languages = lambda: [Language("en"), Language("zh")]
        original_package = sys.modules.get("argostranslate")
        original_module = sys.modules.get("argostranslate.translate")
        sys.modules["argostranslate"] = package
        sys.modules["argostranslate.translate"] = module
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "translation_cache.db"
                config = DEFAULT_CONFIG.copy()
                config["provider"] = "local"
                config["record_logs"] = True
                config["models_path"] = str(Path(tmp) / "models")
                config["translation_cache_path"] = str(db)
                translator = Translator(config)
                fingerprint = translator._request_fingerprint("hello", "en", "zh-TW")

                self.assertEqual(translator.translate("hello", "en", "zh-TW").text, "本機:hello")
                self.assertEqual(cached_translation(db, fingerprint), "本機:hello")
        finally:
            if original_package is None:
                sys.modules.pop("argostranslate", None)
            else:
                sys.modules["argostranslate"] = original_package
            if original_module is None:
                sys.modules.pop("argostranslate.translate", None)
            else:
                sys.modules["argostranslate.translate"] = original_module

    def test_local_fallback_does_not_persist_original_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "translation_cache.db"
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["translation_cache_path"] = str(db)

            translator = Translator(config)
            fingerprint = translator._request_fingerprint("hello", "auto", "zh-TW")
            with patch("realtime_audio_translator.providers.translate_offline", return_value=""), patch.object(translator, "_argos_translate", return_value=""):
                with self.assertRaises(RuntimeError):
                    translator.translate("hello", "auto", "zh-TW")
            self.assertIsNone(cached_translation(db, fingerprint))

    def test_local_provider_rejects_cached_source_text_when_backend_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "translation_cache.db"
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["translation_cache_path"] = str(db)

            for memory_cached in (False, True):
                with self.subTest(memory_cached=memory_cached):
                    translator = Translator(config)
                    fingerprint = translator._request_fingerprint("你好", "zh", "en")
                    cache_translation(db, fingerprint, "local", "zh", "en", "你好", "你好")
                    if memory_cached:
                        translator._remember_cached(fingerprint, "你好")
                    with patch("realtime_audio_translator.providers.translate_offline", return_value=""), patch.object(translator, "_argos_translate", return_value=""):
                        with self.assertRaises(RuntimeError):
                            translator.translate("你好", "zh", "en")

    def test_translator_does_not_invent_quality_signal_without_local_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")
            translator = Translator(config)

            with patch("realtime_audio_translator.providers.translate_offline", return_value=""), patch.object(translator, "_argos_translate", return_value=""):
                with self.assertRaises(RuntimeError):
                    translator.translate("hello", "auto", "zh-TW")

        self.assertNotIn("provider_quality_signal", translator.__dict__)

    def test_local_provider_can_call_libretranslate_endpoint(self):
        import realtime_audio_translator.providers as providers_module

        calls = []

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"translatedText": "你好"}

        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["local_translate_url"] = "http://127.0.0.1:5000/translate"
            config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")
            translator = Translator(config)
            translator.http.session.post = lambda *args, **kwargs: calls.append((args, kwargs)) or Response()

            self.assertEqual(translator.translate("hello", "en", "zh-TW").text, "你好")

        self.assertEqual(calls[0][0][0], "http://127.0.0.1:5000/translate")
        self.assertEqual(calls[0][1]["json"]["q"], "hello")
        self.assertEqual(calls[0][1]["json"]["source"], "en")
        self.assertEqual(calls[0][1]["json"]["target"], "zh-TW")

    def test_openai_tts_requests_pcm_audio(self):
        import os
        import realtime_audio_translator.providers as providers_module

        calls = []

        class Response:
            content = b"pcm"

            def raise_for_status(self):
                return None

        original_key = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "test-key"
        tts = TextToSpeech(DEFAULT_CONFIG.copy())
        tts.http.session.post = lambda *args, **kwargs: calls.append((args, kwargs)) or Response()
        try:
            audio = tts.synthesize_openai_linear16("hello")
        finally:
            if original_key is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = original_key

        self.assertEqual(audio, b"pcm")
        self.assertEqual(calls[0][1]["json"]["response_format"], "pcm")

    def test_openai_tts_missing_key_uses_chinese_error(self):
        original_key = os.environ.get("OPENAI_API_KEY")
        os.environ.pop("OPENAI_API_KEY", None)
        try:
            with self.assertRaisesRegex(RuntimeError, "未設定 OPENAI_API_KEY"):
                TextToSpeech(DEFAULT_CONFIG.copy()).synthesize_openai_linear16("hello")
        finally:
            if original_key is not None:
                os.environ["OPENAI_API_KEY"] = original_key

    def test_google_tts_can_request_configured_voice(self):
        import realtime_audio_translator.providers as providers_module

        calls = []

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"audioContent": "cGNt"}

        original_token = providers_module.google_access_token
        providers_module.google_access_token = lambda path, http=None: "test-token"
        try:
            config = DEFAULT_CONFIG.copy()
            config["google_tts_voice"] = "en-US-Neural2-A"
            tts = TextToSpeech(config)
            tts.http.session.post = lambda *args, **kwargs: calls.append((args, kwargs)) or Response()
            audio = tts.synthesize_google_linear16("hello", "en-US")
        finally:
            providers_module.google_access_token = original_token

        self.assertEqual(audio, b"pcm")
        self.assertEqual(calls[0][1]["headers"]["Authorization"], "Bearer test-token")
        self.assertEqual(calls[0][1]["json"]["voice"]["name"], "en-US-Neural2-A")

    def test_local_tts_uses_windows_sapi(self):
        import realtime_audio_translator.providers as providers_module

        calls = []
        original_speak = providers_module.speak_windows_sapi
        providers_module.speak_windows_sapi = lambda text, device, rate=0, volume=100, voice_name="": calls.append((text, device, rate, volume, voice_name))
        try:
            config = DEFAULT_CONFIG.copy()
            config["tts_rate"] = -2
            config["tts_volume"] = 80
            config["tts_voice_name"] = "Microsoft Jenny"
            TextToSpeech(config).speak_local("hello", "CABLE Input")
        finally:
            providers_module.speak_windows_sapi = original_speak

        self.assertEqual(calls, [("hello", "CABLE Input", -2, 80, "Microsoft Jenny")])

    def test_windows_sapi_receives_voice_name(self):
        import realtime_audio_translator.tts as tts_module

        calls = []
        original_run = tts_module.subprocess.run
        tts_module.subprocess.run = lambda *args, **kwargs: calls.append((args, kwargs))
        try:
            identity = device_identity({"index": 4, "name": "虛擬輸出", "hostapi": "Windows WASAPI", "input_channels": 0, "output_channels": 2, "default_samplerate": 48000.0})
            with patch.object(tts_module, "_play_wav"):
                tts_module.speak_windows_sapi("hello", identity, voice_name="Microsoft Jenny")
        finally:
            tts_module.subprocess.run = original_run

        self.assertEqual(calls[0][1]["env"]["RAT_TTS_VOICE"], "Microsoft Jenny")

    def test_windows_sapi_routes_rendered_audio_by_device_identity(self):
        import realtime_audio_translator.tts as tts_module

        calls = []
        original_run = tts_module.subprocess.run
        tts_module.subprocess.run = lambda *args, **kwargs: calls.append((args, kwargs))
        try:
            identity = device_identity({"index": 4, "name": "虛擬輸出", "hostapi": "Windows WASAPI", "input_channels": 0, "output_channels": 2, "default_samplerate": 48000.0})
            with patch.object(tts_module, "_play_wav") as play:
                timing = tts_module.speak_windows_sapi("hello", identity)
        finally:
            tts_module.subprocess.run = original_run

        self.assertTrue(calls[0][1]["env"]["RAT_TTS_WAV"].endswith("sapi.wav"))
        self.assertEqual(play.call_args.args[1], identity)
        self.assertLessEqual(timing["tts_synthesis_completed_at"], timing["tts_playback_started_at"])
        self.assertGreaterEqual(timing["last_tts_synthesis_seconds"], 0.0)
        self.assertGreaterEqual(timing["last_tts_playback_seconds"], 0.0)

    def test_windows_sapi_terminates_when_cancelled(self):
        import realtime_audio_translator.tts as tts_module

        class Process:
            returncode = None
            terminated = False

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                self.returncode = 0

        process = Process()
        original_popen = tts_module.subprocess.Popen
        tts_module.subprocess.Popen = lambda *args, **kwargs: process
        cancel = threading.Event()
        cancel.set()
        try:
            tts_module.speak_windows_sapi("hello", cancel_event=cancel)
        finally:
            tts_module.subprocess.Popen = original_popen

        self.assertTrue(process.terminated)

    def test_pcm_playback_does_not_start_when_cancelled(self):
        import realtime_audio_translator.tts as tts_module

        class SoundDevice:
            played = False

            def play(self, *args, **kwargs):
                self.played = True

        sounddevice = SoundDevice()
        numpy = type("Numpy", (), {"frombuffer": staticmethod(lambda audio, dtype: audio)})()
        original_find_device = tts_module.find_device
        tts_module.find_device = lambda *args, **kwargs: 1
        cancel = threading.Event()
        cancel.set()
        try:
            with patch.dict(sys.modules, {"numpy": numpy, "sounddevice": sounddevice}):
                tts_module.play_linear16(b"audio", cancel_event=cancel)
        finally:
            tts_module.find_device = original_find_device

        self.assertFalse(sounddevice.played)

    def test_pcm_playback_uses_cancellable_device_stream(self):
        import realtime_audio_translator.tts as tts_module

        cancel = threading.Event()

        class Stream:
            aborted = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def write(self, data):
                cancel.set()

            def abort(self):
                self.aborted = True

        stream = Stream()
        devices = []

        class SoundDevice:
            def OutputStream(self, **kwargs):
                devices.append(kwargs["device"])
                return stream

            def query_devices(self, device):
                return {"hostapi": 0}

            def query_hostapis(self, index):
                return {"name": "MME"}

        numpy = type("Numpy", (), {"frombuffer": staticmethod(lambda audio, dtype: list(range(2400)))})()
        original_find_device = tts_module.find_device
        tts_module.find_device = lambda *args, **kwargs: 7
        try:
            with patch.dict(sys.modules, {"numpy": numpy, "sounddevice": SoundDevice()}):
                tts_module.play_linear16(b"audio", samplerate=24000, cancel_event=cancel)
        finally:
            tts_module.find_device = original_find_device

        self.assertEqual(devices, [7])
        self.assertTrue(stream.aborted)

    def test_pcm_playback_enables_native_conversion_only_for_wasapi(self):
        import realtime_audio_translator.tts as tts_module
        from unittest.mock import MagicMock

        for hostapi in ("Windows WASAPI", "MME"):
            with self.subTest(hostapi=hostapi):
                sd = MagicMock()
                sd.query_devices.return_value = {"hostapi": 2}
                sd.query_hostapis.return_value = {"name": hostapi}
                with patch.dict(sys.modules, {"sounddevice": sd}), patch.object(tts_module, "find_device", return_value=7):
                    tts_module.play_linear16(np.zeros(2400, dtype="<i2").tobytes(), samplerate=24000)
                sd.query_devices.assert_called_once_with(7)
                sd.query_hostapis.assert_called_once_with(2)
                if hostapi == "Windows WASAPI":
                    sd.WasapiSettings.assert_called_once_with(auto_convert=True)
                    expected = sd.WasapiSettings.return_value
                else:
                    sd.WasapiSettings.assert_not_called()
                    expected = None
                self.assertIs(sd.OutputStream.call_args.kwargs["extra_settings"], expected)
                self.assertEqual(sd.OutputStream.call_args.kwargs["samplerate"], 24000)

    def test_pcm_playback_applies_output_volume(self):
        import realtime_audio_translator.tts as tts_module

        written = []

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def write(self, data):
                written.extend(data.tolist())

        class SoundDevice:
            def OutputStream(self, **kwargs):
                return Stream()

            def query_devices(self, device):
                return {"hostapi": 0}

            def query_hostapis(self, index):
                return {"name": "MME"}

        original_find_device = tts_module.find_device
        tts_module.find_device = lambda *args, **kwargs: 7
        try:
            with patch.dict(sys.modules, {"sounddevice": SoundDevice()}):
                tts_module.play_linear16((10000).to_bytes(2, "little", signed=True), volume=50)
        finally:
            tts_module.find_device = original_find_device

        self.assertEqual(written, [5000])

    def test_windows_sapi_lists_voice_names(self):
        import realtime_audio_translator.tts as tts_module

        class Result:
            stdout = "Microsoft Jenny Desktop\r\n\r\nMicrosoft Haruka Desktop\r\n"

        original_run = tts_module.subprocess.run
        calls = []
        tts_module.subprocess.run = lambda *args, **kwargs: calls.append((args, kwargs)) or Result()
        try:
            voices = tts_module.list_windows_sapi_voices()
        finally:
            tts_module.subprocess.run = original_run

        self.assertEqual(voices, ["Microsoft Jenny Desktop", "Microsoft Haruka Desktop"])
        self.assertIn("[Console]::OutputEncoding = [Text.Encoding]::UTF8", calls[0][0][0][-1])
        self.assertEqual(calls[0][1]["encoding"], "utf-8")

    def test_google_translate_auto_source_omits_source_language(self):
        request = build_google_translate_request("hello", "zh", "auto", "project")
        self.assertNotIn("sourceLanguageCode", request["json"])
        self.assertEqual(request["json"]["targetLanguageCode"], "zh")

    def test_google_access_token_missing_json_uses_chinese_error(self):
        with self.assertRaisesRegex(RuntimeError, "未設定 Google 服務帳戶 JSON"):
            google_access_token("")
        with self.assertRaisesRegex(RuntimeError, "找不到 Google 服務帳戶 JSON"):
            google_access_token(str(Path("missing-google-service-account.json")))

    def test_to_traditional_converts_and_survives_failure(self):
        if sys.platform == "win32":
            self.assertEqual(to_traditional("什么软件😀"), "什麼軟件😀")
        with patch("realtime_audio_translator.chinese.ctypes.WinDLL", side_effect=OSError, create=True):
            self.assertEqual(to_traditional("软件"), "软件")

    @unittest.skipUnless(sys.platform == "win32", "Windows character mapping")
    def test_local_output_uses_taiwan_chinese_only_for_chinese_targets(self):
        translator = Translator(DEFAULT_CONFIG | {"provider": "local", "local_translate_url": ""})
        with patch("realtime_audio_translator.providers.translate_offline", return_value="软件网络"):
            self.assertEqual(translator._local_translate("x", "en", "zh"), "軟體網路")
            self.assertEqual(translator._local_translate("x", "en", "ja"), "软件网络")
        response = type("Response", (), {"raise_for_status": lambda self: None, "json": lambda self: {"translatedText": "软件"}})()
        translator.config["local_translate_url"] = "http://localhost"
        with patch.object(translator.http, "post", return_value=response):
            self.assertEqual(translator._local_translate("x", "en", "zh"), "軟體")

    def test_cloud_requests_ask_for_taiwan_chinese_without_storage(self):
        request = build_openai_translation_request("hello", "zh", "en")["json"]
        self.assertIn("Translate from English to Traditional Chinese (Taiwan).", request["input"])
        self.assertIs(request["store"], False)
        response = type("Response", (), {"raise_for_status": lambda self: None, "json": lambda self: {}})()
        translator = Translator(DEFAULT_CONFIG.copy())
        with patch("realtime_audio_translator.providers.google_access_token", return_value="t"), patch.object(translator.http, "post", return_value=response) as post:
            translator._google_translate("hello", "en", "zh")
        self.assertEqual(post.call_args.kwargs["json"]["targetLanguageCode"], "zh-TW")

    def test_google_tts_voice_is_sent_only_for_its_language(self):
        response = type("Response", (), {"raise_for_status": lambda self: None, "json": lambda self: {"audioContent": "cGNt"}})()
        for configured, target, expected in (
            ("en-US-Neural2-A", "zh", {"languageCode": "cmn-TW"}),
            ("en-US-Neural2-A", "en", {"languageCode": "en-US", "name": "en-US-Neural2-A"}),
            ("cmn-CN-Wavenet-A", "zh", {"languageCode": "cmn-CN", "name": "cmn-CN-Wavenet-A"}),
            ("cmn-TW-Wavenet-A", "ja", {"languageCode": "ja"}),
        ):
            tts = TextToSpeech(DEFAULT_CONFIG | {"google_tts_voice": configured})
            with self.subTest(configured=configured, target=target), patch("realtime_audio_translator.providers.google_access_token", return_value="t"), patch.object(tts.http, "post", return_value=response) as post:
                tts.synthesize_google_linear16("hello", target)
                self.assertEqual(post.call_args.kwargs["json"]["voice"], expected)

    def test_local_tts_forwards_target_language(self):
        with patch("realtime_audio_translator.providers.speak_windows_sapi") as speak:
            TextToSpeech(DEFAULT_CONFIG.copy()).speak_local("hello", "device", target_language="en")
        self.assertEqual(speak.call_args.kwargs, {"target_language": "en"})

    def test_argos_rejects_incomplete_download_and_replaces_invalid_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = DEFAULT_CONFIG | {"models_path": str(Path(tmp) / "models")}
            models_path = translation_models_dir(config)
            models_path.mkdir(parents=True)
            archive_path = Path(tmp) / "good.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("translate-en_zh/metadata.json", '{"from_code":"en","to_code":"zh"}')
                archive.writestr("translate-en_zh/model/model.bin", b"model")
                archive.writestr("translate-en_zh/sentencepiece.model", b"sentencepiece")
            good = archive_path.read_bytes()
            index = [{"from_code": a, "to_code": b, "links": [f"https://example.invalid/{a}_{b}.argosmodel"]} for a, b in (("en", "zh"), ("zh", "en"))]

            def get(payload):
                def fake(url, **kwargs):
                    response = MagicMock()
                    response.__enter__.return_value = response
                    response.json.return_value = index
                    response.iter_content.return_value = [payload]
                    return response
                return fake

            with patch("requests.get", side_effect=get(b"<html>error</html>")), self.assertRaisesRegex(RuntimeError, "ZIP"):
                download_translation_models(config, "en", "zh")
            self.assertEqual(list(models_path.glob("*.argosmodel")) + list(models_path.glob("*.tmp")), [])

            (models_path / "en_zh.argosmodel").write_bytes(b"<html>error</html>")
            (models_path / "ja_en.argosmodel").write_bytes(good)
            with self.assertLogs("realtime_audio_translator.offline_translation", "WARNING"):
                self.assertEqual(install_translation_models(config), 1)
            with patch("requests.get", side_effect=get(good)):
                download_translation_models(config, "en", "zh")
            self.assertEqual((models_path / "en_zh.argosmodel").read_bytes(), good)


if __name__ == "__main__":
    unittest.main()
