from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install_timeline_sop_dopus.ps1"
PWSH = shutil.which("pwsh") or r"C:\Program Files\PowerShell\7\pwsh.exe"
TEST_TEMP_ROOT = Path(r"G:\codex-work\_pytest_temp_timeline_sop_installer")


def button(label: str) -> str:
    return (
        "<button><label>"
        f"{label}</label><function><instruction>{label}</instruction>"
        "</function></button>"
    )


class TimelineSopDopusInstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        if os.name != "nt" or not Path(PWSH).is_file():
            self.skipTest("The DOpus installer is a Windows PowerShell script")
        TEST_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(
            prefix="install-case-", dir=TEST_TEMP_ROOT
        )
        self.root = Path(self.temp.name)
        self.appdata = self.root / "Directory Opus"
        self.buttons = self.appdata / "Buttons"
        self.buttons.mkdir(parents=True)
        (self.appdata / "UserCommands").mkdir()
        self.selected = self.buttons / "应用.dop"
        self.other = self.buttons / "Applications.dop"
        self._write_toolbar(self.selected, button("保留的用户命令"))
        self._write_toolbar(self.other, button("另一条用户命令"))
        self.backup_root = self.root / "backups"

    def tearDown(self) -> None:
        if hasattr(self, "temp"):
            self.temp.cleanup()

    @staticmethod
    def _write_toolbar(path: Path, buttons: str) -> None:
        path.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            f"<toolbar><buttons>{buttons}</buttons></toolbar>",
            encoding="utf-8",
        )

    def _run_installer(self, *, toolbar_path: Path | None = None) -> subprocess.CompletedProcess[str]:
        command = [
            PWSH,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(INSTALL_SCRIPT),
            "-AppDataRoot",
            str(self.appdata),
            "-BackupRoot",
            str(self.backup_root),
        ]
        if toolbar_path is not None:
            command.extend(["-ToolbarPath", str(toolbar_path)])
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )

    def test_explicit_target_preserves_user_toolbar_and_leaves_other_toolbar_unchanged(self) -> None:
        other_before = self.other.read_bytes()

        result = self._run_installer(toolbar_path=self.selected)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        toolbar = ET.parse(self.selected).getroot()
        labels = [node.text for node in toolbar.findall("./buttons/button/label")]
        self.assertIn("保留的用户命令", labels)
        self.assertEqual(labels.count("时间线编号SOP"), 1)
        self.assertEqual(self.other.read_bytes(), other_before)
        installed = self.appdata / "UserCommands" / "时间线编号SOP.ouc"
        self.assertEqual(
            installed.read_bytes(),
            (REPO_ROOT / "dopus_user_commands" / "时间线编号SOP.ouc").read_bytes(),
        )

    def test_requires_explicit_target_when_multiple_toolbars_exist(self) -> None:
        selected_before = self.selected.read_bytes()
        other_before = self.other.read_bytes()

        result = self._run_installer()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Pass -ToolbarPath", result.stderr)
        self.assertEqual(self.selected.read_bytes(), selected_before)
        self.assertEqual(self.other.read_bytes(), other_before)
        self.assertFalse((self.appdata / "UserCommands" / "时间线编号SOP.ouc").exists())

    def test_refuses_a_duplicate_in_the_other_toolbar_before_any_write(self) -> None:
        self._write_toolbar(self.other, button("时间线编号SOP"))
        selected_before = self.selected.read_bytes()
        other_before = self.other.read_bytes()

        result = self._run_installer(toolbar_path=self.selected)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists in another toolbar", result.stderr)
        self.assertEqual(self.selected.read_bytes(), selected_before)
        self.assertEqual(self.other.read_bytes(), other_before)
        self.assertFalse((self.appdata / "UserCommands" / "时间线编号SOP.ouc").exists())


if __name__ == "__main__":
    unittest.main()
