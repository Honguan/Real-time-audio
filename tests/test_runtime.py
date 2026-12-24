import os
import tempfile
import unittest
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

from realtime_audio_translator.archive_install import verify_install_manifest, write_install_manifest
from realtime_audio_translator.runtime import DEFAULT_RUNTIME_DIR, install_runtime_from, runtime_blocks_start, runtime_dir, runtime_install_message, runtime_status, whisper_exe


class RuntimeTests(unittest.TestCase):
    def test_runtime_status_reports_missing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            status = runtime_status(Path(tmp))
            self.assertFalse(status["ready"])
            self.assertIn("faster-whisper-xxl.exe", status["missing"])

    def test_runtime_status_requires_ffmpeg_and_xxl_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "faster-whisper-xxl.exe").write_text("exe", encoding="utf-8")

            status = runtime_status(root)

            self.assertFalse(status["ready"])
            self.assertIn("ffmpeg.exe", status["missing"])
            self.assertIn("_xxl_data", status["missing"])

            (root / "ffmpeg.exe").write_text("ff", encoding="utf-8")
            (root / "_xxl_data").mkdir()
            write_install_manifest(root)
            status = runtime_status(root, "cpu")
            self.assertTrue(status["ready"])
            self.assertTrue(status["cpu_ready"])
            self.assertFalse(status["cuda_ready"])
            self.assertIn("cublasLt64_12.dll", status["cuda_missing"])

    def test_runtime_status_blocks_cuda_until_dlls_and_probe_are_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "_xxl_data").mkdir()
            (root / "faster-whisper-xxl.exe").write_text("exe", encoding="utf-8")
            (root / "ffmpeg.exe").write_text("ff", encoding="utf-8")
            for name in ("cublas64_12.dll", "cublasLt64_12.dll", "cudnn64_9.dll"):
                (root / name).write_text("dll", encoding="utf-8")
            write_install_manifest(root)

            failed = subprocess.CompletedProcess([], 0, "CUDA device: 0", "")
            with patch("realtime_audio_translator.runtime.subprocess.run", return_value=failed):
                status = runtime_status(root, "cuda")
            self.assertFalse(status["ready"])
            self.assertIn("CUDA --checkcuda probe", status["missing"])

            passed = subprocess.CompletedProcess([], 0, "CUDA device: 1", "")
            with patch("realtime_audio_translator.runtime.subprocess.run", return_value=passed):
                status = runtime_status(root, "cuda")
            self.assertTrue(status["ready"])
            self.assertTrue(status["cuda_ready"])
            self.assertEqual(status["cuda_probe_output"], "CUDA device: 1")

    def test_only_cuda_or_a_damaged_runtime_blocks_the_in_app_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for device in ("cpu", "auto"):
                self.assertFalse(runtime_blocks_start(runtime_status(root, device), True))
                self.assertTrue(runtime_blocks_start(runtime_status(root, device), False))
            self.assertTrue(runtime_blocks_start(runtime_status(root, "cuda"), True))
            self.assertFalse(runtime_status(root / "absent")["corrupt"])

            (root / "faster-whisper-xxl.exe").write_text("exe", encoding="utf-8")
            (root / "ffmpeg.exe").write_text("ff", encoding="utf-8")
            (root / "_xxl_data").mkdir()
            write_install_manifest(root)
            (root / "ffmpeg.exe").write_text("xx", encoding="utf-8")
            status = runtime_status(root, "cpu", verify_hashes=True)
            self.assertTrue(status["corrupt"])
            self.assertTrue(runtime_blocks_start(status, True))

    def test_runtime_status_rejects_exe_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "faster-whisper-xxl.exe").mkdir()
            (root / "ffmpeg.exe").mkdir()
            (root / "_xxl_data").mkdir()

            status = runtime_status(root)

            self.assertFalse(status["ready"])
            self.assertIn("faster-whisper-xxl.exe", status["missing"])
            self.assertIn("ffmpeg.exe", status["missing"])

    def test_default_runtime_dir_uses_cuda12_folder(self):
        self.assertEqual(DEFAULT_RUNTIME_DIR.name, "cuda12")
        self.assertEqual(DEFAULT_RUNTIME_DIR.parent.name, "runtime")

    def test_runtime_dir_accepts_public_runtime_path_alias(self):
        self.assertEqual(runtime_dir({"runtime_path": "custom-runtime"}), Path("custom-runtime"))

    def test_runtime_dir_expands_windows_environment_variables(self):
        self.assertEqual(runtime_dir({"runtime_path": r"%USERPROFILE%\runtime"}), Path(os.environ["USERPROFILE"]) / "runtime")

    def test_runtime_install_message_includes_release_and_cuda12_package(self):
        message = runtime_install_message(Path("runtime"))

        self.assertIn("runtime", message)
        self.assertIn("匯入已解壓 runtime", message)
        self.assertIn("驗證內容後安全替換", message)
        self.assertIn("Faster-Whisper-XXL Windows runtime", message)
        self.assertIn("https://github.com/Purfview/whisper-standalone-win/releases", message)
        self.assertIn("cuBLAS.and.cuDNN_CUDA12_win_v3.7z", message)
        self.assertIn("faster-whisper-xxl.exe", message)
        self.assertIn("ffmpeg.exe", message)
        cpu_message = runtime_install_message(Path("runtime"), "cpu")
        self.assertIn("CPU 模式不需要 CUDA DLL", cpu_message)
        self.assertNotIn("runtime-cuda12-dlls", cpu_message)

    def test_gui_runtime_missing_prompts_use_runtime_install_message(self):
        gui_source = (Path(__file__).parents[1] / "realtime_audio_translator" / "gui.py").read_text(encoding="utf-8")

        self.assertNotIn('f"Put faster-whisper-xxl.exe in {exe.parent}"', gui_source)
        self.assertNotIn("Runtime missing: {', '.join(status['missing'])}", gui_source)

    def test_whisper_exe_uses_runtime_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "faster-whisper-xxl.exe"
            exe.write_text("", encoding="utf-8")
            self.assertEqual(whisper_exe(root), exe)

    def test_install_runtime_from_copies_extracted_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            (source / "faster-whisper-xxl.exe").write_text("exe", encoding="utf-8")
            (source / "ffmpeg.exe").write_text("ffmpeg", encoding="utf-8")
            (source / "_xxl_data").mkdir()
            (source / "cublas64_12.dll").write_text("dll", encoding="utf-8")

            install_runtime_from(source, target)

            self.assertTrue((target / "faster-whisper-xxl.exe").exists())
            self.assertTrue((target / "cublas64_12.dll").exists())

    def test_install_runtime_from_accepts_parent_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "download"
            nested = source / "Faster-Whisper-XXL"
            target = root / "target"
            nested.mkdir(parents=True)
            (nested / "faster-whisper-xxl.exe").write_text("exe", encoding="utf-8")
            (nested / "ffmpeg.exe").write_text("ffmpeg", encoding="utf-8")
            (nested / "_xxl_data").mkdir()

            install_runtime_from(source, target)

            self.assertTrue((target / "faster-whisper-xxl.exe").exists())

    def test_install_runtime_from_accepts_existing_runtime_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "runtime"
            runtime.mkdir()
            (runtime / "faster-whisper-xxl.exe").write_text("exe", encoding="utf-8")
            (runtime / "ffmpeg.exe").write_text("ffmpeg", encoding="utf-8")
            (runtime / "_xxl_data").mkdir()

            self.assertEqual(install_runtime_from(runtime, runtime), runtime)

    def test_incomplete_runtime_import_preserves_existing_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            target = root / "runtime"
            source.mkdir()
            target.mkdir()
            (source / "faster-whisper-xxl.exe").write_text("incomplete", encoding="utf-8")
            current = target / "faster-whisper-xxl.exe"
            current.write_text("working", encoding="utf-8")
            (target / "ffmpeg.exe").write_text("ffmpeg", encoding="utf-8")
            (target / "_xxl_data").mkdir()
            write_install_manifest(target)

            with self.assertRaisesRegex(RuntimeError, "ffmpeg.exe"):
                install_runtime_from(source, target)

            self.assertEqual(current.read_text(encoding="utf-8"), "working")
            self.assertTrue(verify_install_manifest(target, verify_hashes=True))

    def test_runtime_import_writes_verifiable_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            target = root / "runtime"
            (source / "_xxl_data").mkdir(parents=True)
            (source / "faster-whisper-xxl.exe").write_text("exe", encoding="utf-8")
            (source / "ffmpeg.exe").write_text("ffmpeg", encoding="utf-8")

            install_runtime_from(source, target)

            self.assertTrue(verify_install_manifest(target, verify_hashes=True))
            self.assertTrue(runtime_status(target)["ready"])

    def test_runtime_execution_status_rejects_same_size_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "_xxl_data").mkdir()
            executable = root / "faster-whisper-xxl.exe"
            executable.write_bytes(b"working")
            (root / "ffmpeg.exe").write_bytes(b"ffmpeg!")
            write_install_manifest(root)

            executable.write_bytes(b"altered")

            self.assertTrue(runtime_status(root)["ready"])
            self.assertFalse(runtime_status(root, verify_hashes=True)["ready"])

    def test_package_script_is_zip_only(self):
        script = (Path(__file__).parents[1] / "scripts" / "package.ps1").read_text(encoding="utf-8")

        self.assertNotIn("iscc", script.lower())
        self.assertNotIn("Inno Setup", script)
        self.assertNotIn("RealtimeAudioTranslatorSetup", script)
        self.assertNotIn(".iss", script)
        self.assertNotIn("Missing app build", script)
        self.assertNotIn("Nothing to zip", script)
        self.assertNotIn("RuntimeSource must contain", script)
        self.assertNotIn("ModelsSource not found", script)
        self.assertIn("$RuntimeSkippedWarning", script)
        self.assertIn("[switch]$SkipApp", script)
        self.assertIn("[switch]$AppendOutput", script)

    def test_release_wrapper_scripts_exist(self):
        root = Path(__file__).parents[1]
        app_script = (root / "scripts" / "package_app_zip.ps1").read_text(encoding="utf-8")
        runtime_script = (root / "scripts" / "package_runtime_zip.ps1").read_text(encoding="utf-8")
        models_script = (root / "scripts" / "package_models_zip.ps1").read_text(encoding="utf-8")
        checksums_script = (root / "scripts" / "make_checksums.ps1").read_text(encoding="utf-8")

        self.assertIn("package.ps1", app_script)
        self.assertIn("-SkipRuntime", app_script)
        self.assertIn("-SkipModels", app_script)
        self.assertIn("-SkipApp", runtime_script)
        self.assertIn("RuntimeCoreFormat", runtime_script)
        self.assertIn("-AppendOutput", runtime_script)
        self.assertIn("-SkipApp", models_script)
        self.assertIn("-AppendOutput", models_script)
        self.assertIn("SHA256SUMS.txt", checksums_script)

    def test_package_script_creates_app_runtime_zips_and_checksums(self):
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            dist = work / "RealtimeAudioTranslator"
            runtime = work / "runtime"
            out = work / "release"
            (dist / "_internal").mkdir(parents=True)
            (dist / "RealtimeAudioTranslator.exe").write_text("app", encoding="utf-8")
            (dist / "_internal" / "lib.txt").write_text("lib", encoding="utf-8")
            (runtime / "_xxl_data").mkdir(parents=True)
            (runtime / "faster-whisper-xxl.exe").write_text("fw", encoding="utf-8")
            (runtime / "ffmpeg.exe").write_text("ff", encoding="utf-8")
            (runtime / "_xxl_data" / "data.txt").write_text("data", encoding="utf-8")
            (runtime / "cublas64_12.dll").write_text("cuda", encoding="utf-8")
            (runtime / "cublasLt64_12.dll").write_text("cuda", encoding="utf-8")
            (runtime / "cudnn64_9.dll").write_text("cuda", encoding="utf-8")

            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(root / "scripts" / "package.ps1"),
                    "-SkipBuild",
                    "-Version",
                    "v0.0.0-test",
                    "-OutputDir",
                    str(out),
                    "-DistDir",
                    str(dist),
                    "-RuntimeSource",
                    str(runtime),
                ],
                cwd=root,
                check=True,
            )

            app_zip = out / "RealtimeAudioTranslator-v0.0.0-test-win-x64.zip"
            runtime_zip = out / "RealtimeAudioTranslator-runtime-cuda12-v0.0.0-test.zip"
            self.assertTrue(app_zip.exists())
            self.assertTrue(runtime_zip.exists())
            self.assertTrue((out / "SHA256SUMS.txt").exists())
            self.assertFalse(list(out.glob("*.bin")))
            self.assertFalse((out / "RealtimeAudioTranslatorSetup.exe").exists())

            with zipfile.ZipFile(app_zip) as archive:
                self.assertIn("RealtimeAudioTranslator.exe", archive.namelist())
                self.assertIn("_internal/lib.txt", archive.namelist())
                self.assertIn("assets/icon.png", archive.namelist())
                self.assertIn("README_QUICK_START_zh-TW.txt", archive.namelist())
                self.assertIn("release_version.txt", archive.namelist())
                for name in ("LICENSE", "THIRD_PARTY_NOTICES.md", "THIRD_PARTY_LICENSES.txt", "SBOM.cdx.json"):
                    self.assertIn(name, archive.namelist())
            with zipfile.ZipFile(runtime_zip) as archive:
                self.assertIn("faster-whisper-xxl.exe", archive.namelist())
                self.assertIn("ffmpeg.exe", archive.namelist())
                self.assertIn("cublas64_12.dll", archive.namelist())
                self.assertIn("cublasLt64_12.dll", archive.namelist())
                self.assertIn("cudnn64_9.dll", archive.namelist())
                self.assertIn("_xxl_data/data.txt", archive.namelist())
                self.assertIn("runtime_manifest.json", archive.namelist())
                self.assertIn("THIRD_PARTY_NOTICES.md", archive.namelist())
                self.assertIn("SBOM.cdx.json", archive.namelist())
                runtime_readme = archive.read("RUNTIME_README.txt").decode("utf-8-sig")
                self.assertIn("解壓縮到", runtime_readme)
                self.assertIn("%USERPROFILE%\\.realtime-audio\\runtime\\cuda12", runtime_readme)

    def test_package_script_splits_runtime_core_and_cuda_dlls(self):
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            runtime = work / "runtime"
            out = work / "release"
            (runtime / "_xxl_data").mkdir(parents=True)
            (runtime / "faster-whisper-xxl.exe").write_text("fw", encoding="utf-8")
            (runtime / "ffmpeg.exe").write_text("ff", encoding="utf-8")
            (runtime / "_xxl_data" / "data.txt").write_text("data", encoding="utf-8")
            for name in ("cublas64_12.dll", "cublasLt64_12.dll", "cudnn64_9.dll"):
                (runtime / name).write_text("cuda", encoding="utf-8")

            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(root / "scripts" / "package.ps1"),
                    "-SkipBuild",
                    "-SkipApp",
                    "-SkipModels",
                    "-SplitRuntime",
                    "-Version",
                    "v0.0.0-test",
                    "-OutputDir",
                    str(out),
                    "-RuntimeSource",
                    str(runtime),
                ],
                cwd=root,
                check=True,
            )

            core_zip = out / "RealtimeAudioTranslator-runtime-cuda12-core-v0.0.0-test.zip"
            dll_zip = out / "RealtimeAudioTranslator-runtime-cuda12-dlls-v0.0.0-test.zip"
            self.assertTrue(core_zip.exists())
            self.assertTrue(dll_zip.exists())
            with zipfile.ZipFile(core_zip) as archive:
                self.assertIn("faster-whisper-xxl.exe", archive.namelist())
                self.assertIn("_xxl_data/data.txt", archive.namelist())
                self.assertNotIn("cublas64_12.dll", archive.namelist())
                self.assertIn("THIRD_PARTY_NOTICES.md", archive.namelist())
            with zipfile.ZipFile(dll_zip) as archive:
                self.assertIn("cublas64_12.dll", archive.namelist())
                self.assertIn("cublasLt64_12.dll", archive.namelist())
                self.assertIn("cudnn64_9.dll", archive.namelist())
                self.assertNotIn("faster-whisper-xxl.exe", archive.namelist())
                self.assertIn("THIRD_PARTY_NOTICES.md", archive.namelist())

    def test_package_script_rejects_incomplete_runtime_source(self):
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            dist = work / "RealtimeAudioTranslator"
            runtime = work / "runtime"
            out = work / "release"
            (dist / "_internal").mkdir(parents=True)
            (dist / "RealtimeAudioTranslator.exe").write_text("app", encoding="utf-8")
            runtime.mkdir()
            (runtime / "faster-whisper-xxl.exe").write_text("fw", encoding="utf-8")

            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(root / "scripts" / "package.ps1"),
                    "-SkipBuild",
                    "-Version",
                    "v0.0.0-test",
                    "-OutputDir",
                    str(out),
                    "-DistDir",
                    str(dist),
                    "-RuntimeSource",
                    str(runtime),
                ],
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ffmpeg.exe", result.stderr + result.stdout)

    def test_package_script_requires_xxl_data_and_cuda12_dll(self):
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            dist = work / "RealtimeAudioTranslator"
            runtime = work / "runtime"
            out = work / "release"
            (dist / "_internal").mkdir(parents=True)
            (dist / "RealtimeAudioTranslator.exe").write_text("app", encoding="utf-8")
            runtime.mkdir()
            (runtime / "faster-whisper-xxl.exe").write_text("fw", encoding="utf-8")
            (runtime / "ffmpeg.exe").write_text("ff", encoding="utf-8")
            (runtime / "not_cuda12.dll").write_text("dll", encoding="utf-8")

            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(root / "scripts" / "package.ps1"),
                    "-SkipBuild",
                    "-Version",
                    "v0.0.0-test",
                    "-OutputDir",
                    str(out),
                    "-DistDir",
                    str(dist),
                    "-RuntimeSource",
                    str(runtime),
                ],
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("_xxl_data", result.stderr + result.stdout)

            (runtime / "_xxl_data").mkdir()
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(root / "scripts" / "package.ps1"),
                    "-SkipBuild",
                    "-Version",
                    "v0.0.0-test",
                    "-OutputDir",
                    str(out),
                    "-DistDir",
                    str(dist),
                    "-RuntimeSource",
                    str(runtime),
                ],
                cwd=root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("cublas64_12.dll", result.stderr + result.stdout)

    def test_package_script_keeps_model_folder_in_model_zip(self):
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            dist = work / "RealtimeAudioTranslator"
            model = work / "whisper-small"
            out = work / "release"
            (dist / "_internal").mkdir(parents=True)
            (dist / "RealtimeAudioTranslator.exe").write_text("app", encoding="utf-8")
            model.mkdir()
            (model / "model.bin").write_text("model", encoding="utf-8")

            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(root / "scripts" / "package.ps1"),
                    "-SkipBuild",
                    "-Version",
                    "v0.0.0-test",
                    "-OutputDir",
                    str(out),
                    "-DistDir",
                    str(dist),
                    "-ModelsSource",
                    str(model),
                    "-ModelName",
                    "whisper-small",
                ],
                cwd=root,
                check=True,
            )

            model_zip = out / "RealtimeAudioTranslator-models-whisper-small-v0.0.0-test.zip"
            self.assertTrue(model_zip.exists())
            self.assertIn("RealtimeAudioTranslator-models-whisper-small-v0.0.0-test.zip", (out / "SHA256SUMS.txt").read_text(encoding="utf-8"))
            with zipfile.ZipFile(model_zip) as archive:
                self.assertIn("whisper-small/model.bin", archive.namelist())
                self.assertIn("MODEL_README.txt", archive.namelist())
                self.assertIn("LICENSE", archive.namelist())
                self.assertIn("THIRD_PARTY_NOTICES.md", archive.namelist())
                self.assertIn("SBOM.cdx.json", archive.namelist())
                model_readme = archive.read("MODEL_README.txt").decode("utf-8-sig")
                self.assertIn("解壓縮到", model_readme)
                self.assertIn("%USERPROFILE%\\.realtime-audio\\models\\whisper-small", model_readme)

    def test_wrapper_scripts_append_runtime_and_refresh_checksums(self):
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            dist = work / "RealtimeAudioTranslator"
            runtime = work / "runtime"
            out = work / "release"
            (dist / "_internal").mkdir(parents=True)
            (dist / "RealtimeAudioTranslator.exe").write_text("app", encoding="utf-8")
            (dist / "_internal" / "lib.txt").write_text("lib", encoding="utf-8")
            (runtime / "_xxl_data").mkdir(parents=True)
            (runtime / "faster-whisper-xxl.exe").write_text("fw", encoding="utf-8")
            (runtime / "ffmpeg.exe").write_text("ff", encoding="utf-8")
            (runtime / "_xxl_data" / "data.txt").write_text("data", encoding="utf-8")
            (runtime / "cublas64_12.dll").write_text("cuda", encoding="utf-8")
            (runtime / "cublasLt64_12.dll").write_text("cuda", encoding="utf-8")
            (runtime / "cudnn64_9.dll").write_text("cuda", encoding="utf-8")

            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(root / "scripts" / "package_app_zip.ps1"),
                    "-SkipBuild",
                    "-Version",
                    "v0.0.0-test",
                    "-OutputDir",
                    str(out),
                    "-DistDir",
                    str(dist),
                ],
                cwd=root,
                check=True,
            )
            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(root / "scripts" / "package_runtime_zip.ps1"),
                    "-Version",
                    "v0.0.0-test",
                    "-OutputDir",
                    str(out),
                    "-RuntimeSource",
                    str(runtime),
                ],
                cwd=root,
                check=True,
            )
            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(root / "scripts" / "make_checksums.ps1"),
                    "-OutputDir",
                    str(out),
                ],
                cwd=root,
                check=True,
            )

            self.assertTrue((out / "RealtimeAudioTranslator-v0.0.0-test-win-x64.zip").exists())
            self.assertTrue((out / "RealtimeAudioTranslator-runtime-cuda12-v0.0.0-test.zip").exists())
            checksums = (out / "SHA256SUMS.txt").read_text(encoding="utf-8")
            self.assertIn("RealtimeAudioTranslator-v0.0.0-test-win-x64.zip", checksums)
            self.assertIn("RealtimeAudioTranslator-runtime-cuda12-v0.0.0-test.zip", checksums)
            for name in ("LICENSE", "THIRD_PARTY_NOTICES.md", "THIRD_PARTY_LICENSES.txt", "SBOM.cdx.json"):
                self.assertIn(name, checksums)


if __name__ == "__main__":
    unittest.main()
