from __future__ import annotations

import json
import os
import re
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


class FakeProjectTimeline:
    def __init__(self, name: str, unique_id: str):
        self.name = name
        self.unique_id = unique_id

    def GetName(self) -> str:
        return self.name

    def GetUniqueId(self) -> str:
        return self.unique_id


class FakeMediaPoolItem:
    def __init__(self, name: str, unique_id: str):
        self.name = name
        self.unique_id = unique_id

    def GetName(self) -> str:
        return self.name

    def GetUniqueId(self) -> str:
        return self.unique_id


class FakeMediaPoolFolder:
    def __init__(self, name: str, clips=None, children=None):
        self.name = name
        self.clips = list(clips or [])
        self.children = list(children or [])

    def GetName(self) -> str:
        return self.name

    def GetClipList(self):
        return self.clips

    def GetSubFolderList(self):
        return self.children


class FakeMediaPool:
    def __init__(self, root: FakeMediaPoolFolder):
        self.root = root

    def GetRootFolder(self) -> FakeMediaPoolFolder:
        return self.root


class FakeProject:
    def __init__(self, timelines, media_pool: FakeMediaPool):
        self.timelines = list(timelines)
        self.media_pool = media_pool

    def GetTimelineCount(self) -> int:
        return len(self.timelines)

    def GetTimelineByIndex(self, index: int):
        return self.timelines[index - 1] if 1 <= index <= len(self.timelines) else None

    def GetMediaPool(self) -> FakeMediaPool:
        return self.media_pool


def test_resolve_first_item_extracts_video_id_after_date_prefix():
    item, video_id, frame = resolve_worker._first_video_item(FakeTimeline())

    assert isinstance(item, FakeTimelineItem)
    assert video_id == VIDEO_ID
    assert frame == 120


def test_timeline_23_is_selected_by_number_regex_without_media_pool_path():
    target = FakeProjectTimeline("Timeline_023", "timeline-23")
    project = FakeProject(
        [FakeProjectTimeline(f"Timeline {index}", f"timeline-{index}") for index in range(1, 23)]
        + [target],
        None,
    )

    timeline, match = resolve_worker._find_timeline_by_number(project, 23)

    assert timeline is target
    assert match == {
        "timeline_index": 23,
        "timeline_match_name": "Timeline_023",
        "timeline_match_pattern": r"\s*Timeline[\s_-]*0*23\s*",
    }


def test_timeline_lookup_rejects_ambiguous_project_name_matches():
    project = FakeProject(
        [
            FakeProjectTimeline("Timeline 23", "timeline-23"),
            FakeProjectTimeline("Timeline_023", "timeline-023"),
        ],
        None,
    )

    with pytest.raises(RuntimeError, match="project timeline matching.*found 2"):
        resolve_worker._find_timeline_by_number(project, 23)


def test_timeline_number_regex_does_not_match_a_longer_number():
    project = FakeProject([FakeProjectTimeline("Timeline 230", "timeline-230")], None)

    with pytest.raises(RuntimeError, match="found 0"):
        resolve_worker._find_timeline_by_number(project, 23)


@pytest.mark.parametrize(
    ("specification", "expected"),
    [
        ("23", [23]),
        ("18-21", [18, 19, 20, 21]),
        ("18～21, 23", [18, 19, 20, 21, 23]),
        ("18；20、22", [18, 20, 22]),
    ],
)
def test_parse_timeline_numbers(specification, expected):
    assert timeline_sop.parse_timeline_numbers(specification) == expected


@pytest.mark.parametrize("specification", ["0", "1000", "21-18", "18,18", "18abc", "-18"])
def test_parse_timeline_numbers_rejects_invalid_or_duplicate_values(specification):
    with pytest.raises(ValueError):
        timeline_sop.parse_timeline_numbers(specification)


def test_timeline_batch_runs_each_number_in_order_and_continues_after_failure(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", tmp_path / "runs")
    calls: list[int] = []

    def fake_run(number, *, original_t0=None, continued_from_run_ids=None, _on_run_root=None):
        calls.append(number)
        run_root = tmp_path / "per-timeline" / str(number)
        run_root.mkdir(parents=True)
        (run_root / "timeline_sop_state.json").write_text(
            json.dumps({"terminal": "ready_for_manual_submission" if number != 19 else "partial"}),
            encoding="utf-8",
        )
        if _on_run_root:
            _on_run_root(run_root)
        return 2 if number == 19 else 0

    monkeypatch.setattr(timeline_sop, "run_timeline_sop", fake_run)

    result = timeline_sop.run_timeline_batch(
        timeline_sop.parse_timeline_numbers("18-21"),
        requested_spec="18-21",
    )

    assert result == 2
    assert calls == [18, 19, 20, 21]
    batch_root = Path(re.search(r"TIMELINE_SOP_BATCH_ROOT=(.+)", capsys.readouterr().out).group(1))
    manifest = json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))
    assert manifest["timeline_numbers"] == [18, 19, 20, 21]
    assert [item["exit_code"] for item in manifest["runs"]] == [0, 2, 0, 0]
    assert manifest["state"] == "partial"
    assert manifest["manual_submission_required"] is True
    assert manifest["automatic_submission_called"] is False


def test_render_settings_use_the_exact_source_folder_and_clip_names(tmp_path: Path):
    source_path = (
        "G:\\VTUBER\\2026-10-10\\creator\\"
        f"[2026-10-10][{VIDEO_ID}] source.mp4"
    )

    target_dir, settings = resolve_worker._render_settings_for_source(
        tmp_path,
        source_path,
        VIDEO_ID,
        120,
        999,
    )

    assert target_dir == tmp_path.resolve() / f"[2026-10-10][{VIDEO_ID}] source"
    assert settings == {
        "SelectAllFrames": False,
        "MarkIn": 120,
        "MarkOut": 999,
        "TargetDir": str(target_dir),
        "CustomName": VIDEO_ID,
    }


def test_render_job_verification_reports_actual_and_expected_target_dirs(tmp_path: Path):
    expected_dir = tmp_path / f"[2026-10-10][{VIDEO_ID}] source"
    wrong_dir = tmp_path / "wrong"
    job = {
        "TimelineName": "Timeline 20",
        "IsExportVideo": True,
        "IsExportAudio": True,
        "RenderMode": "Individual clips",
        "AudioCodec": "flac",
        "AudioBitDepth": 24,
        "AudioSampleRate": 48000,
        "OutputFilename": f"V1-0001_{VIDEO_ID}",
        "TargetDir": str(wrong_dir),
    }

    mismatches = resolve_worker._verify_render_job(
        job,
        {"JobStatus": "Ready"},
        timeline_name="Timeline 20",
        first_video_id=VIDEO_ID,
        target_dir_root=str(tmp_path),
        expected_target_dir=str(expected_dir),
    )

    assert any(f"TargetDir={str(wrong_dir)!r}" in item for item in mismatches)
    assert any(f"expected={str(expected_dir)!r}" in item for item in mismatches)


def test_render_job_verification_rejects_duplicate_resolve_clip_prefix(tmp_path: Path):
    job = {
        "TimelineName": "Timeline 20",
        "IsExportVideo": True,
        "IsExportAudio": True,
        "RenderMode": "Individual clips",
        "AudioCodec": "flac",
        "AudioBitDepth": 24,
        "AudioSampleRate": 48000,
        "OutputFilename": f"V1-0001_V1-0001_{VIDEO_ID}.mp4",
        "TargetDir": str(tmp_path / f"[2026-10-10][{VIDEO_ID}] source"),
    }

    mismatches = resolve_worker._verify_render_job(
        job,
        {"JobStatus": "Ready"},
        timeline_name="Timeline 20",
        first_video_id=VIDEO_ID,
        target_dir_root=str(tmp_path),
        expected_target_dir=str(tmp_path / f"[2026-10-10][{VIDEO_ID}] source"),
    )

    assert any("OutputFilename" in item for item in mismatches)


def test_timeline_sop_bootstraps_repository_import_path():
    assert str(timeline_sop.REPO_ROOT) in timeline_sop.sys.path


def test_private_prompt_marker_is_added_to_uploaded_prompt_but_not_handoff_message(tmp_path: Path):
    prompt = tmp_path / "merged.md"
    prompt.write_text("# song prompt\n", encoding="utf-8")

    marker = bridge.append_private_prompt_read_challenge(prompt)
    message = bridge.build_gpt_handoff_message(18, [RAW_LINK])

    assert marker.startswith("PRIVATE_PROMPT_READ:")
    assert marker in prompt.read_text(encoding="utf-8")
    assert marker not in message
    assert "仅当你确实读取该私有 raw 链接后才能回传" in message


def test_timeline_sop_usercommand_runcommand_quotes_a_multi_timeline_spec():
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
        '& Chr(34) & rawSpec & Chr(34)'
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
                    "Dim cmd, rawSpec, expectedCommand",
                    "Set cmd = New MockCommand",
                    'rawSpec = "18-21"',
                    'expectedCommand = "G:\\codex-work\\song_serch_lyrics\\run_timeline_number_sop.bat " & Chr(34) & "18-21" & Chr(34)',
                    command_line,
                    "If cmd.Captured <> expectedCommand Then WScript.Quit 4",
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
        'G:\\codex-work\\song_serch_lyrics\\run_timeline_number_sop.bat "18-21"'
    )


def test_resolve_worker_uses_bundled_python_and_sets_api_paths(tmp_path: Path, monkeypatch):
    install_root = tmp_path / "DaVinci Resolve"
    python_executable = install_root / "ResolvePython" / "ResolvePython.exe"
    script_modules = install_root / "ResolvePython" / "lib" / "modules"
    script_library = install_root / "fusionscript.dll"
    python_executable.parent.mkdir(parents=True)
    script_modules.mkdir(parents=True)
    python_executable.write_bytes(b"runtime")
    script_library.write_bytes(b"library")
    monkeypatch.setenv("RESOLVE_INSTALL_ROOT", str(install_root))
    for name in ("RESOLVE_PYTHON_EXECUTABLE", "RESOLVE_SCRIPT_API", "RESOLVE_SCRIPT_LIB"):
        monkeypatch.delenv(name, raising=False)

    run_root = tmp_path / "run"
    log_root = run_root / "logs"
    log_root.mkdir(parents=True)
    captured: dict[str, object] = {}

    class FakeProcess:
        pid = 1234

    process = FakeProcess()

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return process

    monkeypatch.setattr(timeline_sop.subprocess, "Popen", fake_popen)
    result = timeline_sop._start_resolve_worker(
        21,
        run_root,
        log_root / "resolve_render_worker.log",
    )

    assert result is process
    assert captured["command"][0] == str(python_executable.resolve())
    environment = captured["kwargs"]["env"]
    assert environment["RESOLVE_SCRIPT_API"] == str(script_modules.resolve())
    assert environment["RESOLVE_SCRIPT_LIB"] == str(script_library.resolve())


def test_resolve_worker_failure_receipt_reports_immediate_error_as_immediate(tmp_path: Path):
    detail = timeline_sop._resolve_worker_failure_detail(
        2,
        {"error": "ImportError: fusionscript.dll missing"},
        tmp_path / "resolve_render_worker.log",
        120,
    )

    assert "exited before ALE/EDL export (exit=2)" in detail
    assert "ImportError: fusionscript.dll missing" in detail
    assert "after 120s" not in detail


def test_resolve_worker_failure_receipt_reports_actual_timeout(tmp_path: Path):
    detail = timeline_sop._resolve_worker_failure_detail(
        None,
        {},
        tmp_path / "resolve_render_worker.log",
        120,
    )

    assert "timed out after 120s" in detail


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


def test_chatgpt_bridge_reports_child_startup_failure_without_waiting_for_timeout(tmp_path: Path, monkeypatch):
    python_path = tmp_path / "python.exe"
    config_path = tmp_path / "bridge.json"
    python_path.write_bytes(b"python")
    config_path.write_text("{}", encoding="utf-8")
    launched = []

    class ExitedProcess:
        def poll(self):
            return 2

    def fake_popen(*_args, **_kwargs):
        launched.append(True)
        return ExitedProcess()

    monkeypatch.setattr(bridge, "_bridge_health", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bridge.time, "sleep", lambda *_args: pytest.fail("must not wait after child exit"))

    with pytest.raises(bridge.ChatGPTWebBridgeError, match=r"exited during startup \(exit 2\)"):
        bridge.ensure_chatgpt_web_bridge(
            base_url="http://127.0.0.1:8080",
            python_path=python_path,
            config_path=config_path,
            log_path=tmp_path / "bridge.log",
            timeout_seconds=120,
        )

    assert launched == [True]


def test_chatgpt_bridge_reports_missing_login_without_waiting_for_startup_timeout(tmp_path: Path, monkeypatch):
    python_path = tmp_path / "python.exe"
    config_path = tmp_path / "bridge.json"
    python_path.write_bytes(b"python")
    config_path.write_text("{}", encoding="utf-8")

    class WaitingForLoginProcess:
        def poll(self):
            return None

    bridge_started = {"value": False}

    def fake_popen(*_args, **kwargs):
        bridge_started["value"] = True
        kwargs["stdout"].write(b"Auth failed: No access token - not logged into ChatGPT - waiting for login\n")
        kwargs["stdout"].flush()
        return WaitingForLoginProcess()

    def fake_health(*_args, **_kwargs):
        if bridge_started["value"]:
            return {"status": "starting"}
        return None

    monkeypatch.setattr(bridge, "_bridge_health", fake_health)
    monkeypatch.setattr(bridge.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bridge.time, "sleep", lambda *_args: pytest.fail("must not wait for user login"))

    with pytest.raises(bridge.ChatGPTWebBridgeError, match="dedicated ChatGPT Chrome profile needs login"):
        bridge.ensure_chatgpt_web_bridge(
            base_url="http://127.0.0.1:8080",
            python_path=python_path,
            config_path=config_path,
            log_path=tmp_path / "bridge.log",
            timeout_seconds=120,
        )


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


def test_finish_run_closes_any_lane_left_running(tmp_path: Path):
    ledger = timeline_sop.RunLedger(tmp_path / "run", 23)
    ledger.record("private_publish_and_web_gpt", "running", "starting handoff")

    result = timeline_sop._finish_run(ledger, tmp_path / "run")

    state = json.loads((tmp_path / "run" / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert result == 2
    assert state["lanes"]["private_publish_and_web_gpt"]["state"] == "failed"
    assert state["terminal"] == "partial"
    assert all(item["state"] != "running" for item in state["lanes"].values())


def test_resume_gpt_lane_uses_saved_receipts_without_rerunning_prior_work(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "existing-run"
    (run_root / "biliup_imports").mkdir(parents=True)
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    original_start = "2026-10-11T14:11:45.963+08:00"
    (run_root / "run_manifest.json").write_text(
        json.dumps({"timeline_number": 23, "started_at": original_start}),
        encoding="utf-8",
    )
    initial_state = {
        "schema": "timeline-number-sop/v1",
        "run_id": run_root.name,
        "timeline_number": 23,
        "started_at": original_start,
        "updated_at": original_start,
        "elapsed_seconds": 150.0,
        "lanes": {
            "resolve_export_render": {"state": "completed"},
            "asr": {"state": "completed"},
            "biliup_account_selection": {"state": "completed"},
            "biliup_import": {"state": "running"},
            "biliup_v3_context": {"state": "completed"},
        },
        "manual_submission": "required_after_user_review",
    }
    (run_root / "timeline_sop_state.json").write_text(json.dumps(initial_state), encoding="utf-8")
    (run_root / "timeline_sources.json").write_text(
        json.dumps({"sources": [{"video_id": VIDEO_ID, "clip_date": "2026-10-10"}]}),
        encoding="utf-8",
    )
    (run_root / "biliup_imports" / f"{VIDEO_ID}.json").write_text(
        json.dumps({"video_id": VIDEO_ID, "source_video_id": VIDEO_ID, "status": "completed"}),
        encoding="utf-8",
    )
    asr_log = run_root / "asr-terminal.log"
    asr_log.write_text(
        json.dumps(
            {
                "root_dir": str(run_root),
                "workflow_finished_at": original_start,
                "workflow_elapsed_seconds": 140,
                "merged_markdown_prompts": ["prompt.md"],
                "results": [],
            }
        ),
        encoding="utf-8",
    )
    (run_root / "asr_log_receipt.json").write_text(json.dumps({"path": str(asr_log)}), encoding="utf-8")
    (run_root / "biliup_v3_context.json").write_text(
        json.dumps({"items": [{"video_id": VIDEO_ID}], "naming_prompt": "naming"}),
        encoding="utf-8",
    )
    called: list[str] = []

    def fake_prepare(**kwargs):
        called.append("gpt")
        assert kwargs["timeline_number"] == 23
        assert kwargs["run_started"].isoformat().startswith("2026-10-11T14:11:45.963")
        return {
            "response_path": run_root / "answer.md",
            "final_songlist_path": run_root / "songlist.md",
            "complete_songlist_markdown": True,
            "songlist_validation": "complete",
            "complete_v3_markdown": True,
            "v3_validation": "complete",
            "expected_v3_ids": [VIDEO_ID],
            "response": {"answer": "complete markdown"},
        }

    def fake_apply(markdown, expected_ids, saved_run_root):
        called.append("apply")
        assert markdown == "complete markdown"
        assert expected_ids == [VIDEO_ID]
        assert saved_run_root == run_root
        return {"applied": True}

    monkeypatch.setattr(timeline_sop, "_prepare_publish_and_send", fake_prepare)
    monkeypatch.setattr(timeline_sop, "_apply_songlist", fake_apply)

    assert timeline_sop.resume_timeline_gpt(run_root) == 0
    state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert called == ["gpt", "apply"]
    assert state["lanes"]["biliup_import"]["state"] == "completed"
    assert state["lanes"]["private_publish_and_web_gpt"]["state"] == "completed"
    assert state["lanes"]["biliup_draft_apply"]["state"] == "completed"
    assert state["automatic_submission_called"] is False
    assert state["terminal"] == "ready_for_manual_submission"


def test_resume_gpt_lane_refuses_an_existing_send_receipt(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "existing-run"
    run_root.mkdir(parents=True)
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    (run_root / "chatgpt_send_receipt.json").write_text("{}", encoding="utf-8")

    with pytest.raises(RuntimeError, match="refusing to repeat or overlap a GPT handoff"):
        timeline_sop.resume_timeline_gpt(run_root)


def test_resume_gpt_lane_retries_only_a_proven_not_sent_bridge_failure(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "existing-run"
    (run_root / "biliup_imports").mkdir(parents=True)
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    original_start = "2026-10-11T14:11:45.963+08:00"
    (run_root / "run_manifest.json").write_text(
        json.dumps({"timeline_number": 23, "started_at": original_start}), encoding="utf-8"
    )
    (run_root / "timeline_sop_state.json").write_text(
        json.dumps(
            {
                "schema": "timeline-number-sop/v1",
                "run_id": run_root.name,
                "timeline_number": 23,
                "started_at": original_start,
                "updated_at": original_start,
                "elapsed_seconds": 150.0,
                "lanes": {
                    "resolve_export_render": {"state": "completed"},
                    "asr": {"state": "completed"},
                    "biliup_account_selection": {"state": "completed"},
                    "biliup_import": {"state": "completed"},
                    "biliup_v3_context": {"state": "completed"},
                },
                "manual_submission": "required_after_user_review",
            }
        ),
        encoding="utf-8",
    )
    (run_root / "timeline_sources.json").write_text(
        json.dumps({"sources": [{"video_id": VIDEO_ID, "clip_date": "2026-10-10"}]}),
        encoding="utf-8",
    )
    (run_root / "biliup_imports" / f"{VIDEO_ID}.json").write_text(
        json.dumps({"video_id": VIDEO_ID, "source_video_id": VIDEO_ID, "status": "completed"}),
        encoding="utf-8",
    )
    asr_log = run_root / "asr-terminal.log"
    asr_log.write_text(
        json.dumps(
            {
                "root_dir": str(run_root),
                "workflow_finished_at": original_start,
                "workflow_elapsed_seconds": 140,
                "merged_markdown_prompts": ["prompt.md"],
                "results": [],
            }
        ),
        encoding="utf-8",
    )
    (run_root / "asr_log_receipt.json").write_text(json.dumps({"path": str(asr_log)}), encoding="utf-8")
    (run_root / "biliup_v3_context.json").write_text(
        json.dumps({"items": [{"video_id": VIDEO_ID}], "naming_prompt": "naming"}),
        encoding="utf-8",
    )
    prompt_path = run_root / "网页版GPT大搜歌提示词_V3.md"
    marker = "PRIVATE_PROMPT_READ:" + "a" * 32
    prompt_path.write_text(f"prompt\n{marker}\n", encoding="utf-8")
    publish_target = str(run_root / "published_prompts")
    publish_receipt = {"pushed": True, "target": publish_target, "raw_links": [RAW_LINK]}
    handoff_state = {
        "github_state": "completed",
        "chatgpt_state": "failed_before_send",
        "github_target": publish_target,
        "github_raw_links": [RAW_LINK],
        "prompt_path": str(prompt_path),
        "private_prompt_read_marker": marker,
    }
    send_receipt = {"status": "not_sent", "automatic_retry": False, "error": "bridge failed before send"}
    (run_root / "github_publish_receipt.json").write_text(json.dumps(publish_receipt), encoding="utf-8")
    (run_root / "gpt_handoff_state.json").write_text(json.dumps(handoff_state), encoding="utf-8")
    (run_root / "chatgpt_send_receipt.json").write_text(json.dumps(send_receipt), encoding="utf-8")
    called: list[str] = []

    def fake_prepare(**kwargs):
        called.append("send")
        assert kwargs["existing_handoff_state"] == handoff_state
        assert kwargs["existing_publish_result"] == publish_receipt
        (run_root / "chatgpt_send_receipt.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")
        return {
            "response_path": run_root / "answer.md",
            "final_songlist_path": run_root / "songlist.md",
            "complete_songlist_markdown": True,
            "songlist_validation": "complete",
            "complete_v3_markdown": True,
            "v3_validation": "complete",
            "expected_v3_ids": [VIDEO_ID],
            "response": {"answer": "complete markdown"},
        }

    def fake_apply(markdown, expected_ids, saved_run_root):
        called.append("apply")
        assert markdown == "complete markdown"
        assert expected_ids == [VIDEO_ID]
        assert saved_run_root == run_root
        return {"applied": True}

    monkeypatch.setattr(timeline_sop, "_prepare_publish_and_send", fake_prepare)
    monkeypatch.setattr(timeline_sop, "_apply_songlist", fake_apply)

    assert timeline_sop.resume_timeline_gpt(run_root) == 0

    archived = json.loads(
        (run_root / "chatgpt_send_attempts" / "attempt-001-not-sent.json").read_text(encoding="utf-8")
    )
    state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert archived == send_receipt
    assert called == ["send", "apply"]
    assert state["terminal"] == "ready_for_manual_submission"
    assert state["automatic_submission_called"] is False


def test_run_ledger_prints_live_checkpoint_for_the_button_console(tmp_path: Path, capsys):
    ledger = timeline_sop.RunLedger(tmp_path / "run", 21)
    ledger.record(
        "resolve_export_render",
        "running",
        expected_checkpoint="Resolve exports Timeline 21 ALE/EDL",
    )

    output = capsys.readouterr().out
    assert "[resolve_export_render] running" in output
    assert "Resolve exports Timeline 21 ALE/EDL" in output


def test_run_ledger_keeps_original_t0_elapsed_offset(tmp_path: Path):
    original_t0 = "2026-10-11T12:17:13.743+08:00"
    ledger = timeline_sop.RunLedger(
        tmp_path / "run",
        21,
        started_at=original_t0,
        elapsed_offset_seconds=300.0,
    )
    ledger.record("resolve_export_render", "running", expected_checkpoint="start worker")

    state = json.loads((tmp_path / "run" / "timeline_sop_state.json").read_text(encoding="utf-8"))
    event = json.loads((tmp_path / "run" / "timeline_sop_events.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert state["started_at"] == original_t0
    assert state["elapsed_seconds"] >= 300.0
    assert event["elapsed_seconds"] >= 300.0
    assert state["lanes"]["resolve_export_render"]["elapsed_seconds"] < 300.0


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
