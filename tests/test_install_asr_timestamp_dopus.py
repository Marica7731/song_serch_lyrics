from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install_asr_timestamp_dopus.ps1"
PWSH = shutil.which("pwsh") or r"C:\Program Files\PowerShell\7\pwsh.exe"
TEST_TEMP_ROOT = Path(r"G:\codex-work\_pytest_temp_asr_timestamp_dopus")
COMMAND = "ASR时间戳批量识别"


class AsrTimestampDopusInstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        if os.name != "nt" or not Path(PWSH).is_file():
            self.skipTest("The DOpus installer is a Windows PowerShell script")
        TEST_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="install-case-", dir=TEST_TEMP_ROOT)
        self.root = Path(self.temp.name)
        self.appdata = self.root / "Directory Opus"
        self.buttons = self.appdata / "Buttons"
        self.user_commands = self.appdata / "UserCommands"
        self.buttons.mkdir(parents=True)
        self.user_commands.mkdir()
        self.toolbar = self.buttons / "Applications.dop"
        self.other = self.buttons / "应用.dop"
        self.toolbar.write_text(
            '<?xml version="1.0" encoding="UTF-8"?><toolbar><buttons>'
            '<button><label>Existing User Button</label><function><instruction>keep</instruction></function></button>'
            '</buttons></toolbar>',
            encoding="utf-8",
        )
        self.backup_root = self.root / "backups"

    def tearDown(self) -> None:
        if hasattr(self, "temp"):
            self.temp.cleanup()

    def _run_installer(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                PWSH,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(INSTALL_SCRIPT),
                "-AppDataRoot",
                str(self.appdata),
                "-ToolbarPath",
                str(self.toolbar),
                "-BackupRoot",
                str(self.backup_root),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )

    def test_installs_once_and_preserves_existing_toolbar_and_backup(self) -> None:
        original = self.toolbar.read_bytes()

        first = self._run_installer()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        installed = ET.parse(self.toolbar).getroot()
        labels = [item.text for item in installed.findall("./buttons/button/label")]
        self.assertIn("Existing User Button", labels)
        self.assertEqual(labels.count(COMMAND), 1)
        installed_command = self.user_commands / f"{COMMAND}.ouc"
        self.assertEqual(
            installed_command.read_bytes(),
            (REPO_ROOT / "dopus_user_commands" / f"{COMMAND}.ouc").read_bytes(),
        )
        backup_files = list(self.backup_root.rglob("Applications.dop"))
        self.assertEqual(len(backup_files), 1)
        self.assertEqual(backup_files[0].read_bytes(), original)

        second = self._run_installer()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        installed_again = ET.parse(self.toolbar).getroot()
        labels_again = [item.text for item in installed_again.findall("./buttons/button/label")]
        self.assertEqual(labels_again.count(COMMAND), 1)

    def test_duplicate_in_other_toolbar_stops_before_write(self) -> None:
        self.other.write_text(
            '<?xml version="1.0" encoding="UTF-8"?><toolbar><buttons>'
            f'<button><label>{COMMAND}</label><function><instruction>{COMMAND}</instruction></function></button>'
            '</buttons></toolbar>',
            encoding="utf-8",
        )
        before = self.toolbar.read_bytes()
        result = self._run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists in another toolbar", result.stderr)
        self.assertEqual(self.toolbar.read_bytes(), before)
        self.assertFalse((self.user_commands / f"{COMMAND}.ouc").exists())

    def test_updates_only_a_tracked_usercommand_and_managed_toolbar_tip(self) -> None:
        current_command = (REPO_ROOT / "dopus_user_commands" / f"{COMMAND}.ouc").read_bytes()
        head_command = subprocess.run(
            ["git", "show", f"HEAD:dopus_user_commands/{COMMAND}.ouc"],
            cwd=REPO_ROOT,
            capture_output=True,
            timeout=10,
            check=True,
        ).stdout
        old_ref = "HEAD^" if head_command == current_command else "HEAD"
        tracked = subprocess.run(
            ["git", "show", f"{old_ref}:dopus_user_commands/{COMMAND}.ouc"],
            cwd=REPO_ROOT,
            capture_output=True,
            timeout=10,
            check=True,
        ).stdout
        installed_command = self.user_commands / f"{COMMAND}.ouc"
        installed_command.write_bytes(tracked)
        old_tip = "输入多个 BV 号；依次续跑 ASR、GPT 识别、私库归档与飞书文件发送。"
        self.toolbar.write_text(
            '<?xml version="1.0" encoding="UTF-8"?><toolbar><buttons>'
            f'<button><label>{COMMAND}</label><tip>{old_tip}</tip><function><instruction>{COMMAND}</instruction></function></button>'
            '</buttons></toolbar>',
            encoding="utf-8",
        )
        before_toolbar = self.toolbar.read_bytes()

        result = self._run_installer()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            installed_command.read_bytes(),
            (REPO_ROOT / "dopus_user_commands" / f"{COMMAND}.ouc").read_bytes(),
        )
        button = ET.parse(self.toolbar).getroot().find("./buttons/button")
        self.assertEqual(button.findtext("tip"), "输入多个 BV 号；可选择逐条发布时间戳评论与飞书成功通知。")
        backups = list(self.backup_root.rglob(f"{COMMAND}.ouc"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), tracked)
        toolbar_backups = list(self.backup_root.rglob("Applications.dop"))
        self.assertEqual(len(toolbar_backups), 1)
        self.assertEqual(toolbar_backups[0].read_bytes(), before_toolbar)

    def test_refuses_locally_edited_usercommand_without_writing(self) -> None:
        installed_command = self.user_commands / f"{COMMAND}.ouc"
        installed_command.write_text("local edit\n", encoding="utf-8")
        before_command = installed_command.read_bytes()
        before_toolbar = self.toolbar.read_bytes()

        result = self._run_installer()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("local edits", result.stderr)
        self.assertEqual(installed_command.read_bytes(), before_command)
        self.assertEqual(self.toolbar.read_bytes(), before_toolbar)
        self.assertFalse(self.backup_root.exists())


if __name__ == "__main__":
    unittest.main()
