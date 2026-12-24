import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from realtime_audio_translator.config import DEFAULT_CONFIG, _has_reparse_point, clear_cache, clear_logs, ensure_app_dirs, ensure_glossary_file, load_config, log_files_to_clear, save_audio_devices, save_config
from realtime_audio_translator.ai_memory import CACHE_SCHEMA_VERSION, _ensure_cache, add_glossary_term, cache_translation, cached_translation
from realtime_audio_translator.providers import HttpClient, TRANSLATION_MEMORY_CACHE_SIZE, TextToSpeech, Translator, build_google_translate_request, build_openai_translation_request, google_access_token


class TranslationCacheTests(unittest.TestCase):
    def test_empty_translation_does_not_block_later_success(self):
        for empty in ("", "   "):
            with self.subTest(empty=empty):
                translator = Translator(DEFAULT_CONFIG | {"provider": "local", "local_translate_url": "http://localhost",
                                                          "translation_cache_enabled": False})
                with patch.object(translator, "_local_translate", side_effect=[empty, "你好"]) as backend:
                    self.assertEqual(translator.translate("hello", "en", "zh").text, empty)
                    self.assertEqual(translator.translate("hello", "en", "zh").text, "你好")
                    self.assertEqual(translator.translate("hello", "en", "zh").text, "你好")
                self.assertEqual(backend.call_count, 2)


    def test_unavailable_persistent_cache_keeps_translation_and_memory_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            for failure in ("corrupt", "parent_file", "newer_schema"):
                with self.subTest(failure=failure):
                    path = Path(tmp) / failure
                    if failure == "corrupt":
                        path.write_bytes(b"not a SQLite database")
                    elif failure == "parent_file":
                        path.write_text("keep", encoding="utf-8")
                        path = path / "cache.db"
                    else:
                        db = sqlite3.connect(path)
                        db.execute(f"PRAGMA user_version = {CACHE_SCHEMA_VERSION + 1}")
                        db.close()
                    preserved = (path if failure != "parent_file" else path.parent).read_bytes()
                    config = DEFAULT_CONFIG | {"provider": "local", "local_translate_url": "http://localhost", "translation_cache_path": str(path)}
                    translator = Translator(config)
                    with patch.object(translator, "_local_translate", return_value="你好") as backend:
                        self.assertEqual(translator.translate("hello", "en", "zh").text, "你好")
                        self.assertEqual(translator.translate("hello", "en", "zh").text, "你好")
                    backend.assert_called_once()
                    self.assertEqual((path if failure != "parent_file" else path.parent).read_bytes(), preserved)

    def test_cache_write_failure_keeps_result_but_provider_failure_propagates(self):
        config = DEFAULT_CONFIG | {"provider": "local", "local_translate_url": "http://localhost", "translation_cache_path": "unused.db"}
        for error in (PermissionError("denied"), sqlite3.OperationalError("database is locked")):
            with self.subTest(error=error):
                translator = Translator(config)
                with patch("realtime_audio_translator.providers.cached_translation", return_value=None), patch("realtime_audio_translator.providers.cache_translation", side_effect=error), patch.object(translator, "_local_translate", return_value="你好"):
                    self.assertEqual(translator.translate("hello", "en", "zh").text, "你好")
                self.assertEqual(translator.context, [("hello", "你好")])
        translator = Translator(config)
        with patch("realtime_audio_translator.providers.cached_translation", side_effect=PermissionError("denied")), patch.object(translator, "_local_translate", side_effect=RuntimeError("backend unavailable")):
            with self.assertRaisesRegex(RuntimeError, "backend unavailable"):
                translator.translate("hello", "en", "zh")

    def test_empty_cache_path_does_not_access_current_directory(self):
        translator = Translator(DEFAULT_CONFIG | {"provider": "local", "translation_cache_path": ""})
        with patch("realtime_audio_translator.providers.cached_translation") as read, patch("realtime_audio_translator.providers.cache_translation") as write, patch.object(translator, "_local_translate", return_value="你好"):
            self.assertEqual(translator.translate("hello", "en", "zh").text, "你好")
        read.assert_not_called()
        write.assert_not_called()

    def test_translator_caches_repeated_requests(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"provider": "local", "translation_cache_enabled": False})
        translator = Translator(config)
        with patch.object(translator, "_local_translate", return_value="你好") as translate:
            fresh = translator.translate("hello", "en", "zh-TW")
            cached = translator.translate("hello", "en", "zh-TW")

        self.assertEqual(translate.call_count, 1)
        self.assertEqual((fresh.text, cached.text), ("你好", "你好"))
        self.assertIsNone(fresh.provider_quality_signal)
        self.assertIsNone(cached.provider_quality_signal)
        self.assertEqual(cached.heuristic_warning, "快取結果，未重新評分")

    def test_translator_sends_short_term_context_to_openai(self):
        import os
        import realtime_audio_translator.providers as providers_module

        calls = []

        class Response:
            def __init__(self, text):
                self.text = text

            def raise_for_status(self):
                return None

            def json(self):
                return {"output_text": self.text}

        original_key = os.environ.get("OPENAI_API_KEY")
        responses = [Response("你好"), Response("它")]
        os.environ["OPENAI_API_KEY"] = "test-key"
        try:
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "openai"
            config["translation_cache_enabled"] = False
            translator = Translator(config)
            translator.http.session.post = lambda *args, **kwargs: calls.append((args, kwargs)) or responses.pop(0)
            translator.translate("hello", "en", "zh-TW")
            translator.translate("it", "en", "zh-TW")
        finally:
            if original_key is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = original_key

        self.assertIn("hello -> 你好", calls[1][1]["json"]["input"])

    def test_short_term_context_keeps_only_recent_items(self):
        translator = Translator(DEFAULT_CONFIG.copy())
        for index in range(6):
            translator._remember_context(f"source {index}", f"target {index}")

        self.assertEqual(translator.context, [
            ("source 2", "target 2"),
            ("source 3", "target 3"),
            ("source 4", "target 4"),
            ("source 5", "target 5"),
        ])

    def test_translator_sends_glossary_to_openai(self):
        import os
        import realtime_audio_translator.providers as providers_module

        calls = []

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"output_text": "push lane"}

        original_key = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "test-key"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                glossary = Path(tmp) / "glossary.json"
                glossary.write_text(json.dumps({"push": "push lane"}), encoding="utf-8")
                config = DEFAULT_CONFIG.copy()
                config["provider"] = "openai"
                config["translation_cache_enabled"] = False
                config["glossary_path"] = str(glossary)

                translator = Translator(config)
                translator.http.session.post = lambda *args, **kwargs: calls.append((args, kwargs)) or Response()
                translator.translate("push now", "en", "zh-TW")
        finally:
            if original_key is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = original_key

        self.assertIn("push -> push lane", calls[0][1]["json"]["input"])

    def test_translation_memory_persists_cached_translation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "translation_cache.db"

            cache_translation(db, "openai-request", "openai", "en", "zh-TW", "hello", "你好")

            self.assertEqual(cached_translation(db, "openai-request"), "你好")
            self.assertIsNone(cached_translation(db, "different-request"))

    def test_cache_hit_does_not_require_writer_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "translation_cache.db"
            cache_translation(path, "request", "local", "en", "zh", "hello", "你好")
            connect = sqlite3.connect
            writer = connect(path)
            try:
                writer.execute("BEGIN IMMEDIATE")
                with patch("realtime_audio_translator.ai_memory.sqlite3.connect", side_effect=lambda path: connect(path, timeout=0.05)):
                    self.assertEqual(cached_translation(path, "request"), "你好")
                    self.assertIsNone(cached_translation(path, "missing"))
            finally:
                writer.rollback()
                writer.close()

    def test_cache_migration_preserves_legacy_rows_without_unsafe_hits(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "translation_cache.db"
            db = sqlite3.connect(db_path)
            try:
                db.execute(
                    """
                    CREATE TABLE translations (
                        provider TEXT NOT NULL,
                        source_language TEXT NOT NULL,
                        target_language TEXT NOT NULL,
                        source_text TEXT NOT NULL,
                        translated_text TEXT NOT NULL,
                        PRIMARY KEY (provider, source_language, target_language, source_text)
                    )
                    """
                )
                db.execute("INSERT INTO translations VALUES (?, ?, ?, ?, ?)", ("openai", "en", "zh-TW", "hello", "你好"))
                db.commit()
            finally:
                db.close()

            _ensure_cache(db_path)

            db = sqlite3.connect(db_path)
            try:
                columns = {row[1] for row in db.execute("PRAGMA table_info(translations)")}
                rows = db.execute("SELECT provider, source_language, target_language, source_text, translated_text FROM translations").fetchall()
                version = db.execute("PRAGMA user_version").fetchone()[0]
            finally:
                db.close()
            self.assertIn("request_fingerprint", columns)
            self.assertEqual(rows, [("openai", "en", "zh-TW", "hello", "你好")])
            self.assertEqual(version, CACHE_SCHEMA_VERSION)
            self.assertIsNone(cached_translation(db_path, "new-version-request"))

            db = sqlite3.connect(db_path)
            try:
                db.execute(f"PRAGMA user_version = {CACHE_SCHEMA_VERSION + 1}")
            finally:
                db.close()
            with self.assertRaises(RuntimeError):
                _ensure_cache(db_path)

    def test_memory_cache_is_lru_bounded(self):
        translator = Translator(DEFAULT_CONFIG.copy())
        for index in range(TRANSLATION_MEMORY_CACHE_SIZE + 1):
            translator._remember_cached(str(index), f"translated-{index}")

        self.assertEqual(len(translator.cache), TRANSLATION_MEMORY_CACHE_SIZE)
        self.assertNotIn("0", translator.cache)
        self.assertEqual(translator._memory_cached("1"), "translated-1")
        translator._remember_cached("next", "translated-next")
        self.assertIn("1", translator.cache)
        self.assertNotIn("2", translator.cache)

    def test_request_fingerprint_invalidates_changed_translation_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            glossary = Path(tmp) / "glossary.json"
            glossary.write_text(json.dumps({"push": "推進"}), encoding="utf-8")
            config = DEFAULT_CONFIG.copy()
            db = Path(tmp) / "translation_cache.db"
            config.update({"provider": "openai", "glossary_path": str(glossary), "translation_cache_path": str(db)})
            translator = Translator(config)
            initial = translator._request_fingerprint("push", "en", "zh-TW")
            cache_translation(db, initial, "openai", "en", "zh-TW", "push", "推進")
            fingerprints = {initial}

            for key, value in (
                ("translation_style", "formal"),
                ("openai_model", "different-model"),
                ("translation_backend_revision", "2"),
            ):
                original = translator.config[key]
                translator.config[key] = value
                changed = translator._request_fingerprint("push", "en", "zh-TW")
                fingerprints.add(changed)
                self.assertIsNone(cached_translation(db, changed))
                translator.config[key] = original
            glossary.write_text(json.dumps({"push": "前推"}), encoding="utf-8")
            changed = translator._request_fingerprint("push", "en", "zh-TW")
            fingerprints.add(changed)
            self.assertIsNone(cached_translation(db, changed))
            translator.context.append(("hold", "堅守"))
            changed = translator._request_fingerprint("push", "en", "zh-TW")
            fingerprints.add(changed)
            self.assertIsNone(cached_translation(db, changed))

        self.assertEqual(len(fingerprints), 6)

    def test_changed_style_is_a_cache_miss(self):
        config = DEFAULT_CONFIG.copy()
        config.update({"provider": "local", "translation_cache_enabled": False})
        translator = Translator(config)
        with patch.object(translator, "_local_translate", side_effect=("plain-result", "formal-result")) as translate:
            self.assertEqual(translator.translate("hello", "en", "zh-TW").text, "plain-result")
            translator.config["translation_style"] = "formal"
            self.assertEqual(translator.translate("hello", "en", "zh-TW").text, "formal-result")

        self.assertEqual(translate.call_count, 2)

    def test_installed_argos_package_upgrade_changes_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            package_dir = Path(tmp) / "translate-en_zh"
            package_dir.mkdir()
            metadata = package_dir / "metadata.json"
            metadata.write_text('{"from_code":"en","to_code":"zh","package_version":"1.0"}', encoding="utf-8")
            settings_module = type(sys)("argostranslate.settings")
            settings_module.package_dirs = [Path(tmp)]
            argos_module = type(sys)("argostranslate")
            argos_module.settings = settings_module
            translator = Translator(DEFAULT_CONFIG.copy())
            with patch.dict(sys.modules, {"argostranslate": argos_module, "argostranslate.settings": settings_module}):
                before = translator._request_fingerprint("hello", "en", "zh")
                metadata.write_text('{"from_code":"en","to_code":"zh","package_version":"1.1"}', encoding="utf-8")
                translator._offline_registry().reload(install=False)
                after = translator._request_fingerprint("hello", "en", "zh")

        self.assertNotEqual(before, after)

    def test_translator_uses_persistent_translation_cache(self):
        import os
        import realtime_audio_translator.providers as providers_module

        calls = []

        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"output_text": "你好"}

        original_key = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "test-key"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                config = DEFAULT_CONFIG.copy()
                config["provider"] = "openai"
                config["record_logs"] = True
                config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")
                http = HttpClient()
                http.session.post = lambda *args, **kwargs: calls.append((args, kwargs)) or Response()
                fresh = Translator(config, http=http).translate("hello", "en", "zh-TW")
                cached = Translator(config, http=http).translate("hello", "en", "zh-TW")
        finally:
            if original_key is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = original_key

        self.assertEqual(len(calls), 1)
        self.assertEqual((fresh.text, cached.text), ("你好", "你好"))
        self.assertIsNone(cached.provider_quality_signal)
        self.assertEqual(cached.heuristic_warning, "快取結果，未重新評分")

    def test_disk_cache_follows_conversation_log_consent(self):
        for label, record_logs, content in (("logs off", False, "both"), ("no text", True, "none"), ("original only", True, "original")):
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "translation_cache.db"
                config = {**DEFAULT_CONFIG, "provider": "local", "record_logs": record_logs, "conversation_log_content": content, "translation_cache_path": str(db)}
                translator = Translator(config)
                with patch.object(translator, "_local_translate", return_value="你好"):
                    self.assertEqual(translator.translate("hello", "en", "zh-TW").text, "你好")
                self.assertFalse(db.exists())

    def test_translator_clears_disk_cache_without_log_consent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "translation_cache.db"
            cache_translation(db, "old", "local", "en", "zh-TW", "hello", "舊翻譯")
            config = {**DEFAULT_CONFIG, "provider": "local", "record_logs": False, "translation_cache_path": str(db)}
            translator = Translator(config)
            with patch.object(translator, "_local_translate", return_value="你好"):
                self.assertEqual(translator.translate("hello", "en", "zh-TW").text, "你好")
            self.assertIsNone(cached_translation(db, "old"))

    def test_cache_writes_prune_rows_older_than_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "translation_cache.db"
            with sqlite3.connect(db) as connection:
                connection.execute("CREATE TABLE translations (request_fingerprint TEXT PRIMARY KEY, provider TEXT NOT NULL, source_language TEXT NOT NULL, target_language TEXT NOT NULL, source_text TEXT NOT NULL, translated_text TEXT NOT NULL)")
                connection.execute("INSERT INTO translations VALUES ('old', 'local', 'en', 'zh', 'old text', '舊')")
                connection.execute("PRAGMA user_version = 2")
            connection.close()

            cache_translation(db, "new", "local", "en", "zh", "hello", "你好", retention_days=7)

            self.assertIsNone(cached_translation(db, "old"))
            self.assertEqual(cached_translation(db, "new"), "你好")
            with sqlite3.connect(db) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], CACHE_SCHEMA_VERSION)
            connection.close()

    def test_add_glossary_term_preserves_existing_terms(self):
        with tempfile.TemporaryDirectory() as tmp:
            glossary = Path(tmp) / "glossary.json"
            glossary.write_text(json.dumps({"boss": "王"}), encoding="utf-8")

            add_glossary_term(glossary, "cooldown", "冷卻")

            self.assertEqual(json.loads(glossary.read_text(encoding="utf-8")), {"boss": "王", "cooldown": "冷卻"})

    def test_add_glossary_term_keeps_unreadable_glossary_unchanged(self):
        for content in (b'{"boss": "\xe7\x8e\x8b",}', '{"boss": "王"}'.encode("cp950"), b'["boss"]'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                glossary = Path(tmp) / "glossary.json"
                glossary.write_bytes(content)

                with self.assertRaises(ValueError):
                    add_glossary_term(glossary, "cooldown", "冷卻")

                self.assertEqual(glossary.read_bytes(), content)
                self.assertEqual(list(Path(tmp).iterdir()), [glossary])

    def test_glossary_saved_with_bom_keeps_its_terms(self):
        with tempfile.TemporaryDirectory() as tmp:
            glossary = Path(tmp) / "glossary.json"
            glossary.write_text(json.dumps({"boss": "王"}), encoding="utf-8-sig")

            self.assertEqual(Translator({"glossary_path": str(glossary)})._glossary(), {"boss": "王"})
            add_glossary_term(glossary, "cooldown", "冷卻")

            self.assertEqual(json.loads(glossary.read_text(encoding="utf-8")), {"boss": "王", "cooldown": "冷卻"})

    def test_translator_applies_glossary_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            glossary = Path(tmp) / "glossary.json"
            glossary.write_text(json.dumps({"Dragon Pit": "龍坑", "mid lane": "中路"}), encoding="utf-8")
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["models_path"] = str(Path(tmp) / "models")
            config["glossary_path"] = str(glossary)
            config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")

            with patch("realtime_audio_translator.providers.translate_offline", return_value="Push mid lane near Dragon Pit"):
                translated = Translator(config).translate("push mid", "en", "zh-TW")

        self.assertEqual(translated.text, "Push 中路 near 龍坑")

    def test_translator_applies_longer_glossary_terms_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            glossary = Path(tmp) / "glossary.json"
            glossary.write_text(json.dumps({"Dragon": "龍", "Dragon Pit": "龍坑"}), encoding="utf-8")
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["models_path"] = str(Path(tmp) / "models")
            config["glossary_path"] = str(glossary)
            config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")

            with patch("realtime_audio_translator.providers.translate_offline", return_value="Dragon Pit"):
                translated = Translator(config).translate("go there", "en", "zh-TW")

        self.assertEqual(translated.text, "龍坑")

    def test_translator_ignores_empty_glossary_terms(self):
        with tempfile.TemporaryDirectory() as tmp:
            glossary = Path(tmp) / "glossary.json"
            glossary.write_text(json.dumps({"": "BAD", "Dragon Pit": "龍坑"}), encoding="utf-8")
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["models_path"] = str(Path(tmp) / "models")
            config["glossary_path"] = str(glossary)
            config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")

            with patch("realtime_audio_translator.providers.translate_offline", return_value="Dragon Pit"):
                translated = Translator(config).translate("go there", "en", "zh-TW")

        self.assertEqual(translated.text, "龍坑")

    def test_translator_applies_glossary_to_cached_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            glossary = Path(tmp) / "glossary.json"
            glossary.write_text(json.dumps({"Dragon Pit": "龍坑"}), encoding="utf-8")
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["models_path"] = str(Path(tmp) / "models")
            config["glossary_path"] = str(glossary)
            config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")
            translator = Translator(config)

            with patch("realtime_audio_translator.providers.translate_offline", return_value="Dragon Pit"):
                self.assertEqual(translator.translate("go there", "en", "zh-TW").text, "龍坑")
                self.assertEqual(translator.translate("go there", "en", "zh-TW").text, "龍坑")

    def test_translator_ignores_invalid_glossary_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            glossary = Path(tmp) / "glossary.json"
            glossary.write_text("{bad", encoding="utf-8")
            config = DEFAULT_CONFIG.copy()
            config["provider"] = "local"
            config["models_path"] = str(Path(tmp) / "models")
            config["glossary_path"] = str(glossary)
            config["translation_cache_path"] = str(Path(tmp) / "translation_cache.db")

            with patch("realtime_audio_translator.providers.translate_offline", return_value="translated"):
                translated = Translator(config).translate("Dragon Pit", "en", "zh-TW")

        self.assertEqual(translated.text, "translated")

    def test_exact_glossary_source_skips_every_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            glossary = Path(tmp) / "glossary.json"
            glossary.write_text(json.dumps({"see you": "回頭見", "um": ""}), encoding="utf-8")
            for provider in ("local", "google", "openai"):
                translator = Translator(DEFAULT_CONFIG | {"provider": provider, "glossary_path": str(glossary), "translation_cache_path": ""})
                with self.subTest(provider=provider), patch.object(translator, f"_{provider}_translate", return_value="嗯") as backend:
                    self.assertEqual(translator.translate(" see you ", "en", "zh").text, "回頭見")
                    backend.assert_not_called()
                    self.assertEqual(translator.translate("um", "en", "zh").text, "嗯")
                    backend.assert_called_once()

    def test_glossary_respects_word_boundaries_and_replaces_once(self):
        translator = Translator(DEFAULT_CONFIG.copy())
        glossary = {"art": "藝術", "cat": "dog", "dog": "狗", "中路": "mid"}

        self.assertEqual(translator._apply_glossary("party art, cat dog 去art展 走中路吧", glossary), "party 藝術, dog 狗 去藝術展 走mid吧")

    def test_context_is_fingerprinted_only_for_short_utterances(self):
        translator = Translator(DEFAULT_CONFIG | {"provider": "openai"})
        texts = ("yes", "好", "we should meet at the north gate tomorrow", "我們明天早上在北邊的門口集合")
        before = [translator._request_fingerprint(text, "auto", "zh") for text in texts]
        translator.context.append(("hold", "堅守"))
        changed = [translator._request_fingerprint(text, "auto", "zh") != old for text, old in zip(texts, before)]

        self.assertEqual(changed, [True, True, False, False])


if __name__ == "__main__":
    unittest.main()
