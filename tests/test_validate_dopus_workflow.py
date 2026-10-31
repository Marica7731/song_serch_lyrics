from __future__ import annotations

import importlib.util
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "validate_dopus_workflow.py"
)
SPEC = importlib.util.spec_from_file_location("validate_dopus_workflow", SCRIPT_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)
ValidationError = MODULE.ValidationError
validate_static = MODULE.validate_static


class DopusWorkflowValidationTests(unittest.TestCase):
    def _write_fixture(self, root: Path) -> tuple[Path, Path]:
        repo_root = root / "repo"
        appdata_root = root / "Directory Opus"
        repo_commands = repo_root / "dopus_user_commands"
        installed_commands = appdata_root / "UserCommands"
        buttons_dir = appdata_root / "Buttons"
        (repo_root / "scripts").mkdir(parents=True, exist_ok=True)
        repo_commands.mkdir(parents=True)
        installed_commands.mkdir(parents=True)
        buttons_dir.mkdir(parents=True)

        toolbar_buttons = []
        fixtures = (
            (
                "全文件评论获取",
                "全文件评论获取",
                "全文件评论获取.ouc",
                "run_comment_songlist_mini.bat",
                "comment_audit",
            ),
            (
                "全文件夹识别",
                "全文件夹识别",
                "全文件夹识别.ouc",
                "run_comment_timestamp_precheck.bat",
                "--asr-mode all --asr-source audio_first --asr-audio-format wav",
            ),
            (
                "评论优先识别",
                "评论优先识别",
                "全文件夹识别（评论优先）.ouc",
                "run_comment_timestamp_precheck.bat",
                "--asr-mode needs_asr --asr-source audio_first",
            ),
            (
                "时间线编号SOP",
                "时间线编号SOP",
                "时间线编号SOP.ouc",
                "run_timeline_number_sop.bat",
                "",
            ),
            (
                "ASR时间戳批量识别",
                "ASR时间戳批量识别",
                "ASR时间戳批量识别.ouc",
                "run_asr_only_gpt_timestamp_batch.bat",
                "",
            ),
        )
        bat_modes: dict[str, str] = {}
        for label, command, filename, bat_name, mode in fixtures:
            toolbar_buttons.append(
                "<button><label>"
                f"{label}</label><function><instruction>{command}</instruction>"
                "</function></button>"
            )
            ouc_text = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                "<usercommand><function>"
                f"<instruction>{repo_root / bat_name} {mode}</instruction>"
                "</function></usercommand>"
            )
            if bat_name == "run_asr_only_gpt_timestamp_batch.bat":
                ouc_text = ouc_text.replace(
                    "</function>",
                    "<instruction>MsgBox --publish-comment</instruction></function>",
                )
            (repo_commands / filename).write_text(ouc_text, encoding="utf-8")
            (installed_commands / filename).write_text(ouc_text, encoding="utf-8")
            bat_modes[bat_name] = mode

        toolbar = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f"<toolbar>{''.join(toolbar_buttons)}</toolbar>"
        )
        (buttons_dir / "Applications.dop").write_text(toolbar, encoding="utf-8")

        for bat_name in bat_modes:
            (repo_root / bat_name).write_text(
                '@echo off\n'
                'chcp 65001 >nul\n'
                'set "PYTHONUTF8=1"\n'
                'set "PYTHONIOENCODING=utf-8"\n'
                'set "LOG_FILE=%TEMP%\\fixture.log"\n'
                'pushd "%~dp0"\n'
                'if /I "%~1"=="--validate-completed-log" goto validate_completed_log\n'
                'if "%ERRORLEVEL%"=="-1073740791" goto normalize_teardown\n'
                'if "%ERRORLEVEL%"=="3221226505" goto normalize_teardown\n'
                'python -m app.cli full-folder-identify "%ROOT%" --biliup-title-v3 --render-output-root "E:\\clip\\a" '
                '--remote-asr auto --remote-asr-host daily-song-list-mac >>"%LOG_FILE%" 2>&1\n'
                'set "ERR=%ERRORLEVEL%"\n'
                'type "%LOG_FILE%"\n'
                'if not "%ERR%"=="0" (\n'
                'pause\n'
                ')\n'
                'python -m app.cli cleanup-ignored-rendered-slices "%ROOT%" "E:\\clip\\a" --max-mb 5 --stable-seconds 8\n'
                'popd\nexit /b %ERR%\n'
                ':validate_completed_log\n'
                'py -3.11 -X utf8 scripts\\validate_asr_completion.py '
                '--normalize-log fixture.normalized.log --validate-completed-log\n'
                ':normalize_teardown\n'
                'py -3.11 -X utf8 scripts\\validate_asr_completion.py '
                '--normalize-log fixture.normalized.log\n'
                'if not "%VALIDATION_ERR%"=="0" goto auto_resume_after_teardown\n'
                'echo Strict completion validation passed; normalized persistent log is "fixture.normalized.log".\n'
                'python -m app.cli cleanup-ignored-rendered-slices "%ROOT%" "E:\\clip\\a" --max-mb 5 --stable-seconds 8\n'
                'popd\nexit /b 0\n'
                ':auto_resume_after_teardown\n'
                'python -m app.cli cleanup-ignored-rendered-slices "%ROOT%" "E:\\clip\\a" --max-mb 5 --stable-seconds 8\n',
                encoding="utf-8",
            )
            if bat_name == "run_timeline_number_sop.bat":
                (repo_root / bat_name).write_text(
                    '@echo off\n'
                    'chcp 65001 >nul\n'
                    'set "PYTHONUTF8=1"\n'
                    'set "PYTHONIOENCODING=utf-8"\n'
                    'pushd "%~dp0"\n'
                    'set "LOG_DIR=G:\\codex-work\\_timeline_sop_runs"\n'
                    'set "CONSOLE_LOG=%LOG_DIR%\\dopus_launcher_console.log"\n'
                    'echo [%DATE% %TIME%] 时间线 SOP 已启动：%~1\n'
                    'py -3.11 -X utf8 -u scripts\\timeline_console_tee.py --log-file "%CONSOLE_LOG%" --timeline-spec "%~1"\n'
                    'set "ERR=%ERRORLEVEL%"\n'
                    'popd\n'
                    'exit /b %ERR%\n',
                    encoding="utf-8",
                )
                (repo_root / "scripts" / "timeline_console_tee.py").write_text(
                    'TIMELINE_SCRIPT = "scripts/timeline_number_sop.py"\n',
                    encoding="utf-8",
                )
            if bat_name == "run_asr_only_gpt_timestamp_batch.bat":
                (repo_root / bat_name).write_text(
                    '@echo off\n'
                    'chcp 65001 >nul\n'
                    'set "PYTHONUTF8=1"\n'
                    'set "PYTHONIOENCODING=utf-8"\n'
                    'pushd "%~dp0"\n'
                    'set "TARGETS=%~1"\n'
                    'set "PUBLISH_COMMENT=--publish-comment"\n'
                    'py -3.11 -X utf8 -u scripts\\asr_only_gpt_timestamp_batch.py "%TARGETS%" %PUBLISH_COMMENT%\n'
                    'set "RESULT=%ERRORLEVEL%"\n'
                    'popd\n'
                    'exit /b %RESULT%\n',
                    encoding="utf-8",
                )
                (repo_root / "scripts" / "asr_only_gpt_timestamp_batch.py").write_text(
                    'most_recent_resumable_or_complete = True\n'
                    'validate_complete_receipts = True\n'
                    'print("继续后续 BV")\n'
                    'parser.add_argument("--no-feishu")\n'
                    'parser.add_argument("--publish-comment")\n',
                    encoding="utf-8",
                )
            if bat_name == "run_comment_timestamp_precheck.bat":
                bat_path = repo_root / bat_name
                bat_text = bat_path.read_text(encoding="utf-8")
                bat_text += (
                    '\npython -m app.cli full-folder-identify "%ROOT%" --biliup-title-v3 --render-output-root "E:\\clip\\a" '
                    '--asr-mode all --asr-source audio_first\n'
                )
                bat_path.write_text(bat_text, encoding="utf-8")
        return repo_root, appdata_root

    def test_accepts_quota_independent_installed_chain(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))

            report = validate_static(
                repo_root,
                appdata_root / "Buttons" / "Applications.dop",
                appdata_root / "UserCommands",
            )

            self.assertEqual(report["status"], "ok")
            self.assertEqual(len(report["checks"]), 5)
            self.assertTrue(all(item["quota_independent"] for item in report["checks"]))

    def test_rejects_timeline_sop_bat_without_number_forwarding(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            bat_path = repo_root / "run_timeline_number_sop.bat"
            bat_path.write_text(
                bat_path.read_text(encoding="utf-8").replace("--timeline-spec", "--timeline-index"),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValidationError, "选择器传给本地编排脚本"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_rejects_comment_precheck_without_persistent_error_log(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            (repo_root / "run_comment_timestamp_precheck.bat").write_text(
                '@echo off\nchcp 65001 >nul\n'
                'set "PYTHONUTF8=1"\n'
                'set "PYTHONIOENCODING=utf-8"\n'
                'pushd "%~dp0"\n'
                "python -m app.cli sample\n"
                'set "ERR=%ERRORLEVEL%"\npopd\nexit /b %ERR%\n',
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValidationError, "persistent log"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_rejects_comment_precheck_without_v3_on_every_identify_run(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            bat_path = repo_root / "run_comment_timestamp_precheck.bat"
            bat_text = bat_path.read_text(encoding="utf-8")
            bat_path.write_text(
                bat_text.replace('set "BILIUP_TITLE_V3_ARG=--biliup-title-v3"\n', "", 1).replace(
                    "--biliup-title-v3 ", ""
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValidationError, "V3"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_rejects_broad_small_video_deletion_in_production_wrapper(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            bat_path = repo_root / "run_comment_timestamp_precheck.bat"
            bat_text = bat_path.read_text(encoding="utf-8").replace(
                "--biliup-title-v3 ",
                "--biliup-title-v3 --delete-small-direct-videos-mb 5 ",
                1,
            )
            bat_path.write_text(bat_text, encoding="utf-8")

            with self.assertRaisesRegex(ValidationError, "preserve source videos"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_rejects_comment_precheck_without_resolve_output_root_on_every_run(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            bat_path = repo_root / "run_comment_timestamp_precheck.bat"
            bat_text = bat_path.read_text(encoding="utf-8").replace(
                '--render-output-root "E:\\clip\\a" ',
                "",
                1,
            )
            bat_path.write_text(bat_text, encoding="utf-8")

            with self.assertRaisesRegex(ValidationError, "E:\\\\clip"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_rejects_comment_precheck_without_small_slice_cleanup_on_main_and_resume(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            bat_path = repo_root / "run_comment_timestamp_precheck.bat"
            bat_text = bat_path.read_text(encoding="utf-8")
            bat_path.write_text(
                bat_text.replace("cleanup-ignored-rendered-slices", "cleanup-rendered-slices"),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValidationError, "EDL-ignored stable render slices"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_rejects_teardown_success_without_small_slice_cleanup(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            bat_path = repo_root / "run_comment_timestamp_precheck.bat"
            bat_text = bat_path.read_text(encoding="utf-8")
            marker = bat_text.index("Strict completion validation passed")
            start = bat_text.index("python -m app.cli cleanup-ignored-rendered-slices", marker)
            end = bat_text.index("popd", start)
            bat_path.write_text(bat_text[:start] + bat_text[end:], encoding="utf-8")

            with self.assertRaisesRegex(ValidationError, "after strict teardown completion"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_rejects_control_characters_in_comment_precheck_script(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            bat_path = repo_root / "run_comment_timestamp_precheck.bat"
            bat_text = bat_path.read_text(encoding="utf-8")
            bat_path.write_text(
                bat_text.replace(
                    "scripts\\validate_asr_completion.py",
                    "scripts" + chr(11) + "alidate_asr_completion.py",
                    1,
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValidationError, "control character"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_rejects_comment_precheck_without_utf8_console_environment(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            bat_path = repo_root / "run_comment_timestamp_precheck.bat"
            unsafe = bat_path.read_text(encoding="utf-8").replace(
                'chcp 65001 >nul\nset "PYTHONUTF8=1"\nset "PYTHONIOENCODING=utf-8"\n',
                "",
            )
            bat_path.write_text(unsafe, encoding="utf-8")

            with self.assertRaisesRegex(ValidationError, "UTF-8"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_rejects_installed_command_drift(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            installed = (
                appdata_root / "UserCommands" / "全文件评论获取.ouc"
            )
            installed.write_text(
                installed.read_text(encoding="utf-8").replace(
                    "run_comment_songlist_mini.bat",
                    "old_entry.bat",
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValidationError, "不一致"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_allows_cosmetic_template_drift_without_rewriting_installed_command(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            installed = appdata_root / "UserCommands" / "全文件评论获取.ouc"
            installed.write_text(
                installed.read_text(encoding="utf-8").replace(
                    "<usercommand>",
                    '<usercommand tip="user-customized">',
                ),
                encoding="utf-8",
            )

            report = validate_static(
                repo_root,
                appdata_root / "Buttons" / "Applications.dop",
                appdata_root / "UserCommands",
                require_repo_installed_identical=False,
            )

            comment_check = next(
                item for item in report["checks"] if item["user_command"] == "全文件评论获取"
            )
            self.assertFalse(comment_check["repo_installed_identical"])

    def test_can_validate_only_selected_commands(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            selected = tuple(
                item
                for item in MODULE.EXPECTATIONS
                if item.user_command not in {"全文件评论获取", "时间线编号SOP", "ASR时间戳批量识别"}
            )

            report = validate_static(
                repo_root,
                appdata_root / "Buttons" / "Applications.dop",
                appdata_root / "UserCommands",
                expectations=selected,
            )

            self.assertEqual(
                [item["user_command"] for item in report["checks"]],
                ["全文件夹识别", "评论优先识别"],
            )

    def test_cli_uses_explicit_user_toolbar_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            toolbar_path = appdata_root / "Buttons" / "Applications.dop"
            output = io.StringIO()

            with redirect_stdout(output):
                result = MODULE.main(
                    [
                        "--repo-root",
                        str(repo_root),
                        "--appdata-root",
                        str(appdata_root),
                        "--toolbar-path",
                        str(toolbar_path),
                        "--only-user-command",
                        "时间线编号SOP",
                    ]
                )

            self.assertEqual(result, 0, output.getvalue())
            self.assertIn("DOPUS_VALIDATION_OK commands=1 mini=no", output.getvalue())

    def test_rejects_same_bat_filename_in_stale_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            repo_ouc = (
                repo_root / "dopus_user_commands" / "全文件评论获取.ouc"
            )
            installed_ouc = (
                appdata_root / "UserCommands" / "全文件评论获取.ouc"
            )
            stale_path = Path(temp_dir) / "old-copy" / "run_comment_songlist_mini.bat"
            unsafe = repo_ouc.read_text(encoding="utf-8").replace(
                str(repo_root / "run_comment_songlist_mini.bat"),
                str(stale_path),
            )
            repo_ouc.write_text(unsafe, encoding="utf-8")
            installed_ouc.write_text(unsafe, encoding="utf-8")

            with self.assertRaisesRegex(ValidationError, "不是当前仓库"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )

    def test_rejects_explicit_codex_executable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            repo_root, appdata_root = self._write_fixture(Path(temp_dir))
            repo_ouc = repo_root / "dopus_user_commands" / "全文件评论获取.ouc"
            installed_ouc = (
                appdata_root / "UserCommands" / "全文件评论获取.ouc"
            )
            unsafe = repo_ouc.read_text(encoding="utf-8").replace(
                "</function>",
                "<instruction>codex.exe exec task.md</instruction></function>",
            )
            repo_ouc.write_text(unsafe, encoding="utf-8")
            installed_ouc.write_text(unsafe, encoding="utf-8")

            with self.assertRaisesRegex(ValidationError, "额度依赖"):
                validate_static(
                    repo_root,
                    appdata_root / "Buttons" / "Applications.dop",
                    appdata_root / "UserCommands",
                )


if __name__ == "__main__":
    unittest.main()
