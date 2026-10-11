from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from app.biliup_mcp import BiliupMcpClient
from scripts import chatgpt_web_bridge as bridge
from scripts import resolve_timeline_sop_worker as resolve_worker
from scripts import timeline_number_sop as timeline_sop


VIDEO_ID = "I1evQrOVMDA"
RAW_LINK = (
    "https://raw.githubusercontent.com/Marica7731/song_serch_lyrics/"
    "song_serch_lyrics/published_prompts/2026-10-11/example.md"
)


class FakeResponse:
    def __init__(self, value: dict[str, object]):
        self.body = json.dumps(value).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, limit: int) -> bytes:
        return self.body[:limit]


class FakeTimelineItem:
    def GetMediaPoolItem(self):
        return self

    def GetClipProperty(self):
        return {
            "File Path": (
                "G:\\VTUBER\\2026-10-10\\creator\\"
                f"[2026-10-10][{VIDEO_ID}] source.mp4"
            )
        }

    def GetStart(self):
        return 120


class FakeTimeline:
    def GetTrackCount(self, track_type: str) -> int:
        assert track_type == "video"
        return 1

    def GetItemListInTrack(self, track_type: str, track_number: int):
        assert (track_type, track_number) == ("video", 1)
        return [FakeTimelineItem()]


def test_resolve_first_item_extracts_video_id_after_date_prefix():
    item, video_id, frame = resolve_worker._first_video_item(FakeTimeline())

    assert isinstance(item, FakeTimelineItem)
    assert video_id == VIDEO_ID
    assert frame == 120


def test_private_prompt_marker_is_added_to_uploaded_prompt_but_not_handoff_message(tmp_path: Path):
    prompt = tmp_path / "merged.md"
    prompt.write_text("# song prompt\n", encoding="utf-8")

    marker = bridge.append_private_prompt_read_challenge(prompt)
    message = bridge.build_gpt_handoff_message(18, [RAW_LINK])

    assert marker.startswith("PRIVATE_PROMPT_READ:")
    assert marker in prompt.read_text(encoding="utf-8")
    assert marker not in message
    assert "仅当你确实读取该私有 raw 链接后才能回传" in message


def test_timeline_sop_usercommand_runcommand_parses_and_passes_number():
    repo_root = Path(timeline_sop.__file__).resolve().parents[1]
    user_command = repo_root / "dopus_user_commands" / "时间线编号SOP.ouc"
    root = ET.parse(user_command).getroot()
    instructions = [
        (node.text or "").strip()
        for node in root.findall("./function/instruction")
    ]
    command_line = next(line for line in instructions if line.startswith("cmd.RunCommand"))

    assert command_line == (
        'cmd.RunCommand "G:\\codex-work\\song_serch_lyrics\\run_timeline_number_sop.bat " '
        '& CStr(timelineNumber)'
    )

    if os.name != "nt":
        pytest.skip("VBScript syntax validation requires Windows Script Host")
    cscript = shutil.which("cscript.exe")
    if not cscript:
        pytest.skip("Windows Script Host is not installed")

    temp_root = Path(r"G:\codex-work\_tmp")
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="timeline-sop-vbscript-", dir=temp_root) as directory:
        script = Path(directory) / "timeline-sop-runcommand.vbs"
        script.write_text(
            "\n".join(
                [
                    "Option Explicit",
                    "Class MockCommand",
                    "    Public Captured",
                    "    Public Sub RunCommand(ByVal value)",
                    "        Captured = value",
                    "    End Sub",
                    "End Class",
                    "Dim cmd, timelineNumber",
                    "Set cmd = New MockCommand",
                    "timelineNumber = 18",
                    command_line,
                    'If cmd.Captured <> "G:\\codex-work\\song_serch_lyrics\\run_timeline_number_sop.bat 18" Then WScript.Quit 4',
                    "WScript.StdOut.WriteLine cmd.Captured",
                ]
            ),
            encoding="utf-8",
        )
        result = subprocess.run(
            [cscript, "//NoLogo", str(script)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == (
        "G:\\codex-work\\song_serch_lyrics\\run_timeline_number_sop.bat 18"
    )


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("songlist\nPRIVATE_PROMPT_READ:" + "a" * 32, (True, "private_prompt_read_confirmed")),
        ("songlist\nPRIVATE_PROMPT_READ:" + "a" * 31, (False, "private_prompt_read_marker_missing_or_not_final")),
        (
            "songlist\n```text\nPRIVATE_PROMPT_READ:" + "a" * 32,
            (False, "private_prompt_read_marker_inside_code_fence"),
        ),
        (
            "songlist\nPRIVATE_PROMPT_READ:" + "a" * 32 + "\nPRIVATE_PROMPT_READ:" + "a" * 32,
            (False, "private_prompt_read_marker_not_unique"),
        ),
    ],
)
def test_private_prompt_marker_requires_exact_final_unfenced_line(answer: str, expected: tuple[bool, str]):
    marker = "PRIVATE_PROMPT_READ:" + "a" * 32

    assert bridge.validate_private_prompt_read(answer, marker) == expected


def test_chatgpt_bridge_posts_links_to_local_service_and_returns_plain_text(monkeypatch):
    captured: dict[str, object] = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse(
            {"conversation_id": "conversation-1", "choices": [{"message": {"content": "full markdown"}}]}
        )

    monkeypatch.setattr(bridge, "urlopen", fake_urlopen)
    result = bridge.send_to_chatgpt_web(
        base_url="http://127.0.0.1:8080",
        timeline_number=18,
        raw_links=[RAW_LINK],
        project_id="project-18",
        timeout_seconds=321,
    )

    payload = captured["payload"]
    assert captured["url"] == "http://127.0.0.1:8080/v1/chat/completions"
    assert captured["timeout"] == 321
    assert payload["project_id"] == "project-18"
    assert len(payload["messages"]) == 2
    assert payload["messages"][0]["role"] == "system"
    assert RAW_LINK in payload["messages"][1]["content"]
    assert result["answer"] == "full markdown"
    assert result["conversation_id"] == "conversation-1"


@pytest.mark.parametrize("url", ["https://example.com", "http://192.168.1.2:8080", "file:///tmp/bridge"])
def test_chatgpt_bridge_rejects_non_loopback_endpoints(url: str):
    with pytest.raises(bridge.ChatGPTWebBridgeError):
        bridge.validate_loopback_base_url(url)


def test_songlist_validator_requires_standard_sections_and_source_id():
    filename = f"歌单_[2026-10-10][{VIDEO_ID}]_VTuber.md"
    answer = (
        f"文件名：{filename}\n"
        "## 主歌单\n```text\n"
        f"{VIDEO_ID} song\n```\n"
        "## 开始时间版索引\n```text\nindex\n```\n"
        "## 起止时间版索引\n```text\nrange\n```\n"
    )

    valid, detail, v3_valid, v3_detail = timeline_sop._validate_songlist_markdown(
        answer,
        [{"video_id": VIDEO_ID}],
        [],
        filename,
    )

    assert valid is True
    assert detail == "complete_songlist_without_v3_context"
    assert v3_valid is None
    assert v3_detail == "v3_not_applicable"


def test_run_ledger_keeps_timing_dependency_checkpoint_and_next_action(tmp_path: Path):
    ledger = timeline_sop.RunLedger(tmp_path / "run", 18)
    ledger.record(
        "asr",
        "running",
        expected_checkpoint="wait for terminal ASR summary",
        next_action="continue Resolve render observation",
    )

    state = json.loads((tmp_path / "run" / "timeline_sop_state.json").read_text(encoding="utf-8"))
    lane = state["lanes"]["asr"]
    event = json.loads((tmp_path / "run" / "timeline_sop_events.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert lane["state"] == "running"
    assert lane["depends_on"] == "verified ALE/EDL export and source manifest"
    assert lane["expected_checkpoint"] == "wait for terminal ASR summary"
    assert lane["next_action"] == "continue Resolve render observation"
    assert isinstance(lane["elapsed_seconds"], float)
    assert isinstance(lane["variance_seconds"], float)
    assert event["lane"] == "asr"
    assert isinstance(event["elapsed_seconds"], float)


class FakeBiliupClient:
    def __init__(self, *, automatic_submission: bool = False):
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.list_sessions_count = 0
        self.automatic_submission = automatic_submission

    def call_tool(self, name: str, arguments: dict[str, object]):
        self.calls.append((name, arguments))
        if name == "list_sessions":
            self.list_sessions_count += 1
            if self.list_sessions_count == 1:
                return [
                    {
                        "sessionId": "universal-entry",
                        "isUniversalImportEntry": True,
                        "autoSubmitEnabled": self.automatic_submission,
                    }
                ]
            return [{"sessionId": "draft-18", "autoSubmitEnabled": False}]
        if name == "preview_universal_import":
            return {"videoId": VIDEO_ID, "targetTemplateName": "【歌切】模板"}
        if name == "run_universal_import":
            return {
                "activeSessionId": "draft-18",
                "sessions": [
                    {
                        "sessionId": "draft-18",
                        "templateName": "【歌切】模板",
                        "partCount": 2,
                        "active": True,
                        "seasonId": 123,
                        "sectionId": 456,
                    }
                ],
            }
        if name == "queue_session_videos":
            return {"queued": 2}
        if name == "list_upload_queue":
            return [
                {"uid": 88, "templateName": "【歌切】模板", "fileName": "V1-001.mp4"},
                {"uid": 88, "templateName": "【歌切】模板", "fileName": "V1-002.mp4"},
            ]
        raise AssertionError(f"unexpected Biliup tool call: {name}")


def test_biliup_import_uses_preview_route_and_verifies_queue_without_submission(tmp_path: Path, monkeypatch):
    folder = tmp_path / "[2026-10-10][I1evQrOVMDA] source"
    folder.mkdir()
    (folder / "V1-001.mp4").write_bytes(b"part one")
    (folder / "V1-002.mp4").write_bytes(b"part two")
    run_root = tmp_path / "run"
    run_root.mkdir()
    client = FakeBiliupClient()
    monkeypatch.setattr(BiliupMcpClient, "from_default_config", lambda: client)

    receipt = timeline_sop._import_source_folder(88, VIDEO_ID, folder, 2, "2026-10-10", run_root)

    assert receipt["status"] == "completed"
    assert receipt["source"] == VIDEO_ID
    assert receipt["part_count"] == 2
    saved = json.loads((run_root / "biliup_imports" / f"{VIDEO_ID}.json").read_text(encoding="utf-8"))
    assert saved["clip_date"] == "2026-10-10"
    names = [name for name, _arguments in client.calls]
    assert names == [
        "list_sessions",
        "preview_universal_import",
        "run_universal_import",
        "list_sessions",
        "queue_session_videos",
        "list_upload_queue",
    ]
    assert not any(name in {"submit_session", "set_session_auto_submit"} for name in names)


def test_biliup_import_stops_before_import_when_universal_entry_has_auto_submit_enabled(tmp_path: Path, monkeypatch):
    folder = tmp_path / "source"
    folder.mkdir()
    (folder / "V1-001.mp4").write_bytes(b"part one")
    run_root = tmp_path / "run"
    run_root.mkdir()
    client = FakeBiliupClient(automatic_submission=True)
    monkeypatch.setattr(BiliupMcpClient, "from_default_config", lambda: client)

    with pytest.raises(RuntimeError, match="automatic submission enabled"):
        timeline_sop._import_source_folder(88, VIDEO_ID, folder, 1, "2026-10-10", run_root)

    assert [name for name, _arguments in client.calls] == ["list_sessions"]


def test_dopus_installer_adds_one_button_and_is_idempotent(tmp_path: Path):
    powershell = shutil.which("pwsh")
    if not powershell:
        pytest.skip("PowerShell 7 is required for the DOpus installer integration test")
    repo_root = Path(timeline_sop.__file__).resolve().parents[1]
    installer = repo_root / "scripts" / "install_timeline_sop_dopus.ps1"
    appdata = tmp_path / "appdata"
    buttons = appdata / "Buttons"
    buttons.mkdir(parents=True)
    toolbar = buttons / "应用.dop"
    original_toolbar = (
        '<?xml version="1.0" encoding="UTF-8"?>\r\n'
        '<toolbar>\r\n'
        '\t<buttons backcol="none" display="label" textcol="none" type="menu">\r\n'
        '\t</buttons>\r\n'
        '</toolbar>\r\n'
    )
    toolbar.write_text(original_toolbar, encoding="utf-8-sig")
    backup_root = tmp_path / "backups"

    for _ in range(2):
        result = subprocess.run(
            [
                powershell,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(installer),
                "-AppDataRoot",
                str(appdata),
                "-BackupRoot",
                str(backup_root),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    root = ET.parse(toolbar).getroot()
    matching = [
        button
        for button in root.findall("./buttons/button")
        if button.findtext("label") == "时间线编号SOP"
    ]
    installed = appdata / "UserCommands" / "时间线编号SOP.ouc"
    assert len(matching) == 1
    assert matching[0].findtext("function/instruction") == "时间线编号SOP"
    assert installed.read_bytes() == (repo_root / "dopus_user_commands" / "时间线编号SOP.ouc").read_bytes()
    assert len(list(backup_root.iterdir())) == 2
