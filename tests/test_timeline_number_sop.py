from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import xml.etree.ElementTree as ET
from pathlib import Path
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest import mock

import pytest

from app.biliup_mcp import BiliupMcpClient, BiliupMcpError
from scripts import chatgpt_web_bridge as bridge
from scripts import chatgpt_default_browser_bridge as default_browser_bridge
from scripts import resolve_timeline_sop_worker as resolve_worker
from scripts import resolve_timeline_sop_batch_worker as batch_resolve_worker
from scripts import timeline_console_tee
from scripts import timeline_number_sop as timeline_sop


@pytest.fixture(autouse=True)
def prevent_live_feishu_sends_from_timeline_sop_tests(monkeypatch):
    """Keep test runs local unless a test explicitly replaces this stub."""
    monkeypatch.setattr(timeline_sop, "send_feishu_text", lambda _message: True)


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
    def GetName(self):
        return f"[2026-10-10][{VIDEO_ID}] source.mp4"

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

    def GetEnd(self):
        return 200


class FakeSourceTimelineItem:
    def __init__(self, video_id: str, source_name: str, start: int, end: int):
        self.video_id = video_id
        self.source_name = source_name
        self.start = start
        self.end = end

    def GetName(self):
        return self.source_name

    def GetMediaPoolItem(self):
        return self

    def GetClipProperty(self):
        return {"File Path": f"G:\\VTUBER\\2026-10-10\\[{self.video_id}]\\{self.source_name}"}

    def GetStart(self):
        return self.start

    def GetEnd(self):
        return self.end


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
    item, video_id, source_name, frame = resolve_worker._first_video_item(FakeTimeline())

    assert isinstance(item, FakeTimelineItem)
    assert video_id == VIDEO_ID
    assert source_name == f"[2026-10-10][{VIDEO_ID}] source"
    assert frame == 120


def test_timeline_source_items_validate_all_sources_without_splitting_render_job():
    first_id = VIDEO_ID
    second_id = "OtherVideo1"
    first_name = f"[2026-10-10][{first_id}] first.mp4"
    second_name = f"[2026-10-10][{second_id}] second.mp4"

    class TwoSourceTimeline:
        items = [
            FakeSourceTimelineItem(first_id, first_name, 100, 200),
            FakeSourceTimelineItem(first_id, first_name, 200, 300),
            FakeSourceTimelineItem(second_id, second_name, 300, 450),
        ]

        def GetTrackCount(self, track_type: str) -> int:
            assert track_type == "video"
            return 1

        def GetItemListInTrack(self, track_type: str, track_number: int):
            assert (track_type, track_number) == ("video", 1)
            return self.items

    items = resolve_worker._timeline_source_items(
        TwoSourceTimeline(),
        [
            {"video_id": first_id, "source_name": first_name, "expected_count": 2},
            {"video_id": second_id, "source_name": second_name, "expected_count": 1},
        ],
    )

    assert [(item["video_id"], item["start_frame"], item["end_frame"]) for item in items] == [
        (first_id, 100, 200),
        (first_id, 200, 300),
        (second_id, 300, 450),
    ]


def test_timeline_source_items_allow_non_contiguous_sources_in_one_job():
    first_id = VIDEO_ID
    second_id = "OtherVideo1"
    first_name = f"[2026-10-10][{first_id}] first.mp4"
    second_name = f"[2026-10-10][{second_id}] second.mp4"

    class InterleavedTimeline:
        items = [
            FakeSourceTimelineItem(first_id, first_name, 0, 100),
            FakeSourceTimelineItem(second_id, second_name, 100, 200),
            FakeSourceTimelineItem(first_id, first_name, 200, 300),
        ]

        def GetTrackCount(self, track_type: str) -> int:
            return 1

        def GetItemListInTrack(self, track_type: str, track_number: int):
            return self.items

    items = resolve_worker._timeline_source_items(
        InterleavedTimeline(),
        [
            {"video_id": first_id, "source_name": first_name, "expected_count": 2},
            {"video_id": second_id, "source_name": second_name, "expected_count": 1},
        ],
    )

    assert [item["video_id"] for item in items] == [first_id, second_id, first_id]


@pytest.mark.parametrize(
    ("number", "timeline_name"),
    [(22, "Timeline-022"), (23, "Timeline_023")],
)
def test_timeline_is_selected_by_number_regex_without_media_pool_path(number, timeline_name):
    target = FakeProjectTimeline(timeline_name, f"timeline-{number}")
    project = FakeProject(
        [FakeProjectTimeline(f"Timeline {index}", f"timeline-{index}") for index in range(1, number)]
        + [target],
        None,
    )

    timeline, match = resolve_worker._find_timeline_by_number(project, number)

    assert timeline is target
    assert match == {
        "timeline_index": number,
        "timeline_match_name": timeline_name,
        "timeline_match_pattern": rf"\s*Timeline[\s_-]*0*{number}\s*",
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


def test_resolve_worker_writes_export_receipt_from_timeline_regex_match(tmp_path: Path, monkeypatch):
    resolve_modules = tmp_path / "ResolvePython" / "lib" / "modules"
    resolve_modules.mkdir(parents=True)
    monkeypatch.setenv("RESOLVE_INSTALL_ROOT", str(tmp_path))

    class ExportTimeline(FakeProjectTimeline):
        def Export(self, destination: str, _export_type: object, _none_type: object) -> bool:
            Path(destination).write_text("export", encoding="utf-8")
            return True

    timeline = ExportTimeline("Timeline_023", "timeline-23")

    class Project:
        def GetTimelineCount(self):
            return 1

        def IsRenderingInProgress(self):
            return False

        def GetTimelineByIndex(self, index: int):
            return timeline if index == 1 else None

        def GetName(self):
            return "Test Project"

    project = Project()

    class ProjectManager:
        def GetCurrentProject(self):
            return project

    class Resolve:
        EXPORT_ALE = 1
        EXPORT_EDL = 2
        EXPORT_NONE = 0

        def GetProjectManager(self):
            return ProjectManager()

    fake_resolve_module = types.ModuleType("DaVinciResolveScript")
    fake_resolve_module.scriptapp = lambda _name: Resolve()
    monkeypatch.setitem(sys.modules, "DaVinciResolveScript", fake_resolve_module)
    monkeypatch.setattr(
        resolve_worker,
        "_resolve_sources",
        lambda _run_root: [
            {
                "video_id": VIDEO_ID,
                "source_name": f"[2026-10-10][{VIDEO_ID}] source.mp4",
                "expected_count": 3,
            }
        ],
    )
    monkeypatch.setattr(resolve_worker, "_group_all_events_for_unknown", lambda _run_root: [])
    monkeypatch.setattr(
        resolve_worker,
        "_start_and_wait_render",
        lambda _resolve, _project, _timeline, _name, _root, _sources, state, _state_path, _event_path, _started, update: update(
            render_state="completed"
        ),
    )

    run_root = tmp_path / "run"
    result = resolve_worker._run(
        types.SimpleNamespace(timeline_number=23, run_root=str(run_root), render_output_root=str(tmp_path / "render"))
    )

    receipt = json.loads((run_root / "resolve_export_ready.json").read_text(encoding="utf-8"))
    assert result == 0
    assert receipt["timeline_name"] == "Timeline_023"
    assert receipt["timeline_match_name"] == "Timeline_023"
    assert receipt["timeline_match_pattern"] == r"\s*Timeline[\s_-]*0*23\s*"
    assert receipt["event_count"] == 3
    assert "media_pool_match" not in receipt


@pytest.mark.parametrize(
    ("specification", "expected"),
    [
        ("23", [23]),
        ("22,23", [22, 23]),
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


def test_timeline_lock_reclaims_dead_process_owner(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    lock_path = runs_root / ".locks" / "Timeline21.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text("48492 2026-10-11T16:17:00.232+08:00\n", encoding="utf-8")
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    monkeypatch.setattr(timeline_sop, "_timeline_lock_owner_is_running", lambda _pid, _started: False)

    lock = timeline_sop.TimelineRunLock(21)
    lock.acquire()

    assert lock_path.read_text(encoding="utf-8").startswith(f"{os.getpid()} ")
    launcher_log = (runs_root / "dopus_launcher.log").read_text(encoding="utf-8")
    assert "status=stale_lock_reclaimed reason=owner_not_running pid=48492" in launcher_log
    lock.release()
    assert not lock_path.exists()


def test_timeline_lock_keeps_live_owner_and_reports_pid(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    lock_path = runs_root / ".locks" / "Timeline21.lock"
    lock_path.parent.mkdir(parents=True)
    lock_record = "48492 2026-10-11T16:17:00.232+08:00\n"
    lock_path.write_text(lock_record, encoding="utf-8")
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    monkeypatch.setattr(timeline_sop, "_timeline_lock_owner_is_running", lambda _pid, _started: True)

    with pytest.raises(RuntimeError, match="already running under PID 48492"):
        timeline_sop.TimelineRunLock(21).acquire()

    assert lock_path.read_text(encoding="utf-8") == lock_record
    assert "status=lock_rejected reason=owner_running pid=48492" in (
        runs_root / "dopus_launcher.log"
    ).read_text(encoding="utf-8")


def test_timeline_lock_does_not_fail_when_launcher_log_is_temporarily_unavailable(
    tmp_path: Path, monkeypatch, capsys
):
    runs_root = tmp_path / "runs"
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    monkeypatch.setattr(
        timeline_sop,
        "_append_log",
        lambda *_args: (_ for _ in ()).throw(PermissionError("log is temporarily locked")),
    )

    lock = timeline_sop.TimelineRunLock(21)
    lock.acquire()
    lock.release()

    assert not lock.path.exists()
    assert "TIMELINE_SOP_LAUNCHER_LOG_FAILURE: PermissionError" in capsys.readouterr().err


def _patch_timeline_batch_fakes(tmp_path: Path, monkeypatch, *, timeline_numbers: list[int]):
    calls: list[int] = []
    call_counts: dict[int, int] = {}
    barrier = threading.Barrier(len(timeline_numbers))

    class FinishedProcess:
        returncode = 0

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    def fake_start_worker(plan_path, state_path, _console_path):
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
        jobs = []
        for entry in plan["timelines"]:
            run_root = Path(entry["run_root"])
            now = datetime.now().astimezone().isoformat(timespec="milliseconds")
            (run_root / "resolve_export_ready.json").write_text(
                json.dumps({"timeline_number": entry["timeline_number"]}), encoding="utf-8"
            )
            (run_root / "resolve_render_state.json").write_text(
                json.dumps(
                    {
                        "timeline_number": entry["timeline_number"],
                        "export_state": "completed",
                        "render_state": "completed",
                        "render_started_at": now,
                        "terminal": "completed",
                    }
                ),
                encoding="utf-8",
            )
            jobs.append({"timeline_number": entry["timeline_number"], "job_id": f"job-{entry['timeline_number']}"})
        Path(state_path).write_text(json.dumps({"state": "completed", "jobs": jobs}), encoding="utf-8")
        return FinishedProcess()

    def fake_run(
        number,
        *,
        original_t0=None,
        continued_from_run_ids=None,
        _on_run_root=None,
        _prepared_run_root=None,
        _external_resolve_worker=False,
        _batch_id="",
    ):
        calls.append(number)
        call_counts[number] = call_counts.get(number, 0) + 1
        assert _external_resolve_worker is True
        assert _batch_id
        if call_counts[number] == 1:
            barrier.wait(timeout=5)
        run_root = Path(_prepared_run_root)
        should_fail_once = number == 19 and call_counts[number] == 1
        state = {"terminal": "partial" if should_fail_once else "completed"}
        (run_root / "timeline_sop_state.json").write_text(json.dumps(state), encoding="utf-8")
        if _on_run_root:
            _on_run_root(run_root)
        return 2 if should_fail_once else 0

    monkeypatch.setattr(timeline_sop, "_start_resolve_batch_worker", fake_start_worker)
    monkeypatch.setattr(timeline_sop, "run_timeline_sop", fake_run)
    return calls


def test_timeline_batch_queues_resolve_once_and_runs_independent_lanes_concurrently(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", tmp_path / "runs")
    calls = _patch_timeline_batch_fakes(tmp_path, monkeypatch, timeline_numbers=[18, 19, 20, 21])

    result = timeline_sop.run_timeline_batch(
        timeline_sop.parse_timeline_numbers("18-21"),
        requested_spec="18-21",
    )

    assert result == 0
    assert sorted(calls) == [18, 19, 19, 20, 21]
    batch_root = Path(re.search(r"TIMELINE_SOP_BATCH_ROOT=(.+)", capsys.readouterr().out).group(1))
    manifest = json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))
    assert manifest["timeline_numbers"] == [18, 19, 20, 21]
    assert [item["exit_code"] for item in manifest["runs"]] == [0, 0, 0, 0]
    assert manifest["state"] == "completed"
    assert manifest["runs"][1]["resume_attempts"] == 1
    assert manifest["manual_submission_required"] is True


def test_timeline_batch_22_23_creates_independent_run_records(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", tmp_path / "runs")
    calls = _patch_timeline_batch_fakes(tmp_path, monkeypatch, timeline_numbers=[22, 23])

    result = timeline_sop.run_timeline_batch([22, 23], requested_spec="22,23")

    assert result == 0
    assert sorted(calls) == [22, 23]
    console = capsys.readouterr().out
    batch_root = Path(re.search(r"TIMELINE_SOP_BATCH_ROOT=(.+)", console).group(1))
    manifest = json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))
    assert manifest["timeline_numbers"] == [22, 23]
    assert [item["timeline_number"] for item in manifest["runs"]] == [22, 23]
    assert manifest["runs"][0]["run_root"] != manifest["runs"][1]["run_root"]
    assert manifest["state"] == "completed"
    assert manifest["automatic_submission_called"] is False
    assert manifest["automatic_submission_called"] is False
    assert manifest["resolve_queue_mode"] == "single Resolve queue; all verified jobs start together"
    assert "可直接转发：" not in console
    card = (batch_root / "codex_supervision_prompt.txt").read_text(encoding="utf-8")
    assert "时间线：22–23" in card
    assert "Timeline 22 子运行目录：" in card
    assert "Timeline 23 子运行目录：" in card
    copied, footer = card.split("可直接转发：\n", 1)[1].splitlines()
    assert str(batch_root) in copied
    assert "子运行目录" not in copied
    assert copied.count("docs\\timeline-number-sop.md") == 1
    assert "docs\\timeline-number-sop.md" in copied
    assert "AGENTS.md" not in copied
    assert len(copied) - len(str(batch_root)) < 230
    assert footer == "========== 监督目标卡结束 =========="
    assert "不要自动投稿" not in card
    assert not (Path(manifest["runs"][0]["run_root"]) / "codex_supervision_prompt.txt").exists()
    assert not (Path(manifest["runs"][1]["run_root"]) / "codex_supervision_prompt.txt").exists()


def test_timeline_batch_keeps_retrying_unresolved_asr_checkpoint_until_complete(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(timeline_sop, "_auto_resume_retry_delay", lambda _attempt: 0.0)
    calls = _patch_timeline_batch_fakes(tmp_path, monkeypatch, timeline_numbers=[36])

    def fake_terminal_asr_run(number, *, _prepared_run_root=None, **_kwargs):
        calls.append(number)
        run_root = Path(_prepared_run_root)
        retry_count = len(calls)
        if retry_count >= 4:
            state = {
                "terminal": "completed",
                "required_lane_states": {
                    "resolve_export_render": "completed",
                    "asr": "completed",
                    "biliup_import": "completed",
                    "private_publish_and_web_gpt": "completed",
                },
                "lanes": {"asr": {"state": "completed"}},
            }
            (run_root / "timeline_sop_state.json").write_text(json.dumps(state), encoding="utf-8")
            return 0
        state = {
            "terminal": "partial",
            "required_lane_states": {
                "resolve_export_render": "completed",
                "asr": "failed",
                "biliup_import": "completed",
                "private_publish_and_web_gpt": "failed",
            },
            "lanes": {
                "asr": {
                    "state": "failed",
                    "detail": (
                        timeline_sop.TERMINAL_ASR_NO_TRANSCRIPT_MARKER
                        if retry_count == 1
                        else "ASR child exited before writing a validated terminal receipt"
                    ),
                    "next_action": "Retry the same ASR checkpoint automatically until a validated receipt exists.",
                }
            },
        }
        (run_root / "timeline_sop_state.json").write_text(json.dumps(state), encoding="utf-8")
        return 2

    monkeypatch.setattr(timeline_sop, "run_timeline_sop", fake_terminal_asr_run)

    result = timeline_sop.run_timeline_batch([36], requested_spec="36")

    assert result == 0
    assert calls == [36] * 4
    output = capsys.readouterr().out
    assert "no attempt limit" in output
    batch_root = Path(re.search(r"TIMELINE_SOP_BATCH_ROOT=(.+)", output).group(1))
    manifest = json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))
    assert manifest["runs"][0]["state"] == "completed"
    log = (batch_root / "logs" / "automatic_resume.jsonl").read_text(encoding="utf-8")
    assert log.count("asr_checkpoint_retry_scheduled") == 3


def test_timeline_batch_keeps_retrying_when_asr_is_done_but_gpt_is_not_submitted(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(timeline_sop, "_auto_resume_retry_delay", lambda _attempt: 0.0)
    calls = _patch_timeline_batch_fakes(tmp_path, monkeypatch, timeline_numbers=[36])

    def gpt_incomplete_until_fourth_run(number, *, _prepared_run_root=None, **_kwargs):
        calls.append(number)
        run_root = Path(_prepared_run_root)
        retry_count = len(calls)
        (run_root / "网页版GPT大搜歌提示词_V3.md").write_text("V3 prompt ready", encoding="utf-8")
        if retry_count >= 4:
            state = {
                "terminal": "completed",
                "required_lane_states": {
                    "resolve_export_render": "completed",
                    "asr": "completed",
                    "biliup_import": "completed",
                    "private_publish_and_web_gpt": "completed",
                },
                "lanes": {"asr": {"state": "completed"}, "private_publish_and_web_gpt": {"state": "completed"}},
            }
            (run_root / "timeline_sop_state.json").write_text(json.dumps(state), encoding="utf-8")
            (run_root / "chatgpt_send_receipt.json").write_text(
                json.dumps({"status": "submitted", "job_id": "fresh-test-job"}), encoding="utf-8"
            )
            return 0
        state = {
            "terminal": "partial",
            "required_lane_states": {
                "resolve_export_render": "completed",
                "asr": "completed",
                "biliup_import": "completed",
                "private_publish_and_web_gpt": "failed",
            },
            "lanes": {
                "asr": {"state": "completed"},
                "private_publish_and_web_gpt": {
                    "state": "failed",
                    "detail": "prompt generated but no submitted receipt exists",
                },
            },
        }
        (run_root / "timeline_sop_state.json").write_text(json.dumps(state), encoding="utf-8")
        assert not (run_root / "chatgpt_send_receipt.json").exists()
        return 2

    monkeypatch.setattr(timeline_sop, "run_timeline_sop", gpt_incomplete_until_fourth_run)
    result = timeline_sop.run_timeline_batch([36], requested_spec="36")

    assert result == 0
    assert calls == [36] * 4
    output = capsys.readouterr().out
    assert "no attempt limit" in output
    batch_root = Path(re.search(r"TIMELINE_SOP_BATCH_ROOT=(.+)", output).group(1))
    manifest = json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))
    item = manifest["runs"][0]
    assert item["state"] == "completed"
    assert item["exit_code"] == 0
    assert item["resume_attempts"] == 3
    log = (batch_root / "logs" / "automatic_resume.jsonl").read_text(encoding="utf-8")
    assert log.count("incomplete_checkpoint_retry_scheduled") == 3
    assert "automatic_resume_suppressed_attempt_limit" not in log


def test_batch_checkpoint_retry_is_immediate_without_capping_attempt_count():
    assert [timeline_sop._auto_resume_retry_delay(attempt) for attempt in (1, 2, 3, 4, 5, 100)] == [
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
    ]


def test_asr_wrapper_retries_checkpoint_without_attempt_limit():
    assert timeline_sop._asr_wrapper_retry_allowed(1)
    assert timeline_sop._asr_wrapper_retry_allowed(2)
    assert timeline_sop._asr_wrapper_retry_allowed(3)
    assert timeline_sop._asr_wrapper_retry_allowed(100)
    assert not timeline_sop._asr_wrapper_retry_allowed(0)
    assert [timeline_sop._asr_wrapper_retry_delay(attempt) for attempt in range(1, 7)] == [
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
    ]


def test_gpt_v3_context_retry_uses_capped_exponential_backoff():
    assert [timeline_sop._gpt_v3_context_retry_delay(attempt) for attempt in range(1, 9)] == [
        15.0,
        30.0,
        60.0,
        120.0,
        240.0,
        300.0,
        300.0,
        300.0,
    ]
    assert timeline_sop._is_gpt_v3_context_mcp_error(
        "V3 命名上下文批量 MCP 请求失败；修复 MCP 后可从此只读检查点重试"
    )
    assert not timeline_sop._is_gpt_v3_context_mcp_error("ChatGPT send was rejected before submission")


def test_gpt_v3_context_retry_state_persists_across_process_restart(tmp_path: Path):
    run_root = tmp_path / "run"
    (run_root / "logs").mkdir(parents=True)
    first_now = datetime(2026, 10, 31, tzinfo=timezone.utc).timestamp()
    second_now = first_now + 1_000.0

    first, first_delay = timeline_sop._schedule_gpt_v3_context_retry(
        run_root,
        failure_count=0,
        error="V3 命名上下文批量 MCP 请求失败: timeout",
        now_epoch=first_now,
    )
    persisted = json.loads((run_root / "gpt_v3_context_retry_state.json").read_text(encoding="utf-8"))
    second, second_delay = timeline_sop._schedule_gpt_v3_context_retry(
        run_root,
        failure_count=persisted["consecutive_failures"],
        error="V3 命名上下文批量 MCP 请求失败: timeout",
        now_epoch=second_now,
    )

    assert first_delay == 15.0
    assert first["next_retry_epoch"] == first_now + 15.0
    assert second_delay == 30.0
    assert second["consecutive_failures"] == 2
    assert second["next_retry_epoch"] == second_now + 30.0
    events = (run_root / "logs" / "automatic_resume.jsonl").read_text(encoding="utf-8")
    assert events.count('"event": "gpt_v3_context_retry_scheduled"') == 2


def test_biliup_import_retry_state_persists_and_keeps_ambiguous_dispatch_readback_only(tmp_path: Path):
    run_root = tmp_path / "run"
    (run_root / "logs").mkdir(parents=True)
    (run_root / "biliup_imports").mkdir()
    now = datetime(2026, 10, 31, tzinfo=timezone.utc).timestamp()

    first, first_delay = timeline_sop._schedule_biliup_import_retry(
        run_root,
        video_id="abcdefghijk",
        failure_count=0,
        error="Biliup MCP request timed out",
        retry_action="reconcile_only_until_live_session_and_queue_readback_proves_completion_or_absence",
        now_epoch=now,
    )
    receipt_path = run_root / "biliup_imports" / "abcdefghijk.json"
    timeline_sop._atomic_json(receipt_path, {"video_id": "abcdefghijk", "coordinator_retry": first})
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))["coordinator_retry"]
    second, second_delay = timeline_sop._schedule_biliup_import_retry(
        run_root,
        video_id="abcdefghijk",
        failure_count=persisted["consecutive_failures"],
        error="Biliup MCP request timed out",
        retry_action=first["retry_action"],
        now_epoch=now + 1_000.0,
    )

    assert first_delay == 15.0
    assert second_delay == 30.0
    assert second["consecutive_failures"] == 2
    assert second["retry_action"].startswith("reconcile_only")
    events = (run_root / "logs" / "automatic_resume.jsonl").read_text(encoding="utf-8")
    assert events.count('"event": "biliup_import_retry_scheduled"') == 2


def test_biliup_resume_reconciles_ambiguous_dispatch_before_any_new_import(tmp_path: Path, monkeypatch):
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    source_folder = tmp_path / Path(source_name).stem
    source_folder.mkdir()
    (source_folder / f"V1-0001_{Path(source_name).stem}.mp4").write_bytes(b"part one")
    run_root = tmp_path / "run"
    receipt_dir = run_root / "biliup_imports"
    receipt_dir.mkdir(parents=True)
    receipt_path = receipt_dir / f"{VIDEO_ID}.json"
    timeline_sop._atomic_json(
        receipt_path,
        {
            "video_id": VIDEO_ID,
            "uid": 88,
            "status": "reconciliation_pending",
            "expected_template": "template",
            "active_attempt": {"tool": "run_universal_import", "state": "requesting"},
        },
    )
    reconciliations = []

    def pending_readback(**kwargs):
        reconciliations.append(kwargs["video_id"])
        return {"status": "reconciliation_pending", "detail": "MCP readback timed out"}

    monkeypatch.setattr(timeline_sop, "_reconcile_dispatched_import", pending_readback)
    monkeypatch.setattr(
        timeline_sop,
        "_import_source_files",
        lambda *_args, **_kwargs: pytest.fail("ambiguous import must never be replayed before readback"),
    )

    with pytest.raises(BiliupMcpError, match="no duplicate import was sent"):
        timeline_sop._import_source_files_with_mcp_restart_retry(
            88, VIDEO_ID, tmp_path, source_name, 1, "2026-10-10", run_root
        )

    assert reconciliations == [VIDEO_ID]
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["active_attempt"]["state"] == "requesting"


def test_biliup_resume_may_replay_only_after_live_readback_confirms_absence(tmp_path: Path, monkeypatch):
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    source_folder = tmp_path / Path(source_name).stem
    source_folder.mkdir()
    (source_folder / f"V1-0001_{Path(source_name).stem}.mp4").write_bytes(b"part one")
    run_root = tmp_path / "run"
    receipt_dir = run_root / "biliup_imports"
    receipt_dir.mkdir(parents=True)
    receipt_path = receipt_dir / f"{VIDEO_ID}.json"
    timeline_sop._atomic_json(
        receipt_path,
        {
            "video_id": VIDEO_ID,
            "uid": 88,
            "status": "reconciliation_pending",
            "expected_template": "template",
            "active_attempt": {"tool": "run_universal_import", "state": "requesting"},
        },
    )
    monkeypatch.setattr(
        timeline_sop,
        "_reconcile_dispatched_import",
        lambda **_kwargs: {"status": "confirmed_absent", "readback_count": 3},
    )
    seen_attempts = []

    def import_after_absence(*_args, **_kwargs):
        saved = json.loads(receipt_path.read_text(encoding="utf-8"))
        seen_attempts.append(saved["active_attempt"]["state"])
        return {"status": "completed", "session_id": "session"}

    monkeypatch.setattr(timeline_sop, "_import_source_files", import_after_absence)

    result = timeline_sop._import_source_files_with_mcp_restart_retry(
        88, VIDEO_ID, tmp_path, source_name, 1, "2026-10-10", run_root
    )

    assert result["status"] == "completed"
    assert seen_attempts == ["confirmed_absent_by_live_readback"]


def test_biliup_terminal_time_uses_verified_source_readbacks(tmp_path: Path):
    run_root = tmp_path / "run"
    (run_root / "biliup_imports").mkdir(parents=True)
    sources = [{"video_id": "abcdefghijk"}, {"video_id": "lmnopqrstuv"}]
    receipts = [
        {
            "video_id": "abcdefghijk",
            "status": "completed",
            "finished_at": "2026-10-20T05:04:08.267+08:00",
            "part_count": 2,
            "queue_readback_count": 2,
        },
        {
            "video_id": "lmnopqrstuv",
            "status": "completed",
            "finished_at": "2026-10-20T05:10:05.340+08:00",
            "part_count": 3,
            "queue_readback_count": 3,
        },
    ]
    for receipt in receipts:
        (run_root / "biliup_imports" / f"{receipt['video_id']}.json").write_text(
            json.dumps(receipt), encoding="utf-8"
        )
    (run_root / "timeline_sop_events.jsonl").write_text(
        json.dumps(
            {
                "timestamp": "2026-10-20T05:10:07.870+08:00",
                "lane": "biliup_import",
                "state": "completed",
                "detail": "confirmed Source Name output groups=2/2; all import receipts include queue readback",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    timing = timeline_sop._biliup_import_timing(run_root, sources)
    assert timing["complete"] is True
    assert timing["source_receipt_finished_at"] == "2026-10-20T05:10:05.340+08:00"
    assert timing["group_verified_at"] == "2026-10-20T05:10:07.870+08:00"
    assert timeline_sop._biliup_import_terminal_at(run_root, sources, {}) == "2026-10-20T05:10:07.870+08:00"


def test_run_ledger_keeps_receipt_terminal_wall_time(tmp_path: Path):
    started_at = "2026-10-20T04:58:54.730+08:00"
    finished_at = "2026-10-20T05:10:07.870+08:00"
    ledger = timeline_sop.RunLedger(
        tmp_path / "run",
        41,
        started_at=started_at,
        initial_state={
            "started_at": started_at,
            "lanes": {
                "biliup_import": {
                    "state": "running",
                    "started_at": started_at,
                    "elapsed_seconds": 0.0,
                }
            },
        },
    )
    ledger.record("biliup_import", "running")
    ledger.record("biliup_import", "completed", "queue readback verified", finished_at=finished_at)

    lane = ledger.state["lanes"]["biliup_import"]
    assert lane["finished_at"] == finished_at
    assert lane["elapsed_seconds"] == timeline_sop._timing_delta(started_at, finished_at)


def test_resumed_lane_terminal_elapsed_uses_original_wall_clock_start(tmp_path: Path):
    started_at = "2026-10-20T04:58:56.188+08:00"
    finished_at = "2026-10-20T05:36:17.096+08:00"
    ledger = timeline_sop.RunLedger(
        tmp_path / "run",
        42,
        started_at=started_at,
        initial_state={
            "started_at": started_at,
            "lanes": {
                "asr": {
                    "state": "running",
                    "started_at": started_at,
                    "elapsed_seconds": 1553.531,
                }
            },
        },
    )

    with mock.patch.object(timeline_sop, "_stamp", return_value=finished_at):
        ledger.record("asr", "running", "resume existing ASR checkpoint")
        ledger.record("asr", "completed", "reused transcript checkpoints")

    lane = ledger.state["lanes"]["asr"]
    assert lane["finished_at"] == finished_at
    assert lane["elapsed_seconds"] == timeline_sop._timing_delta(started_at, finished_at)


def test_timeline_launcher_restarts_checkpoints_without_attempt_limit():
    launcher = Path(__file__).resolve().parents[1] / "run_timeline_number_sop.bat"
    text = launcher.read_text(encoding="utf-8")
    assert "MAX_AUTO_RESUME_ATTEMPTS" not in text
    assert "timeline_sop_retry_limit" not in text
    assert 'if "%ERR%"=="76" goto timeline_sop_manual_review' in text
    assert "retry_policy=immediate_unbounded_checkpoint_recovery" in text
    assert "retry_after_seconds=0" in text
    assert "timeout /t" not in text
    assert "status=launcher_terminal_no_checkpoint" in text
    assert "status=launcher_terminal_manual_review" in text


def test_asr_checkpoint_is_unresolved_until_validated_complete_state():
    assert timeline_sop._has_unresolved_asr_checkpoint(
        {"required_lane_states": {"asr": "failed"}, "lanes": {"asr": {"state": "failed"}}}
    )
    assert timeline_sop._has_unresolved_asr_checkpoint(
        {"required_lane_states": {"asr": "running"}, "lanes": {"asr": {"state": "running"}}}
    )
    assert timeline_sop._has_unresolved_asr_checkpoint(
        {"required_lane_states": {"asr": "completed"}, "lanes": {"asr": {"state": "failed"}}}
    )
    assert not timeline_sop._has_unresolved_asr_checkpoint(
        {"required_lane_states": {"asr": "completed"}, "lanes": {"asr": {"state": "completed"}}}
    )
    assert not timeline_sop._has_unresolved_asr_checkpoint({"required_lane_states": {}, "lanes": {}})


def test_completed_batch_children_are_preserved_during_checkpoint_resume(tmp_path: Path):
    completed = {"state": "completed", "terminal": "completed", "exit_code": 0}
    partial = {"state": "partial", "terminal": "partial", "exit_code": 2}

    assert timeline_sop._batch_run_item_is_completed(completed)
    assert not timeline_sop._batch_run_item_is_completed(partial)

    run_root = tmp_path / "run"
    run_root.mkdir()
    (run_root / "chatgpt_send_receipt.json").write_text(
        json.dumps({"status": "submitted", "job_id": "job-confirmed"}),
        encoding="utf-8",
    )
    completed_child = {
        "terminal": "completed",
        "required_lane_states": {
            "resolve_export_render": "completed",
            "asr": "completed",
            "biliup_import": "completed",
            "private_publish_and_web_gpt": "completed",
        },
    }
    assert timeline_sop._batch_child_state_is_completed(completed_child, run_root)
    completed_child["required_lane_states"]["biliup_import"] = "partial"
    assert not timeline_sop._batch_child_state_is_completed(completed_child, run_root)


def test_terminal_ambiguous_gpt_checkpoint_does_not_schedule_automatic_batch_resume(tmp_path: Path):
    run_root = tmp_path / "run"
    run_root.mkdir()
    (run_root / "chatgpt_send_receipt.json").write_text(
        json.dumps(
            {
                "status": "unknown_or_failed",
                "job_id": "job-123",
                "finished_at": "2026-11-06T07:26:26+08:00",
            }
        ),
        encoding="utf-8",
    )
    state = {
        "lanes": {
            "private_publish_and_web_gpt": {
                "state": "unknown",
                "detail": "The exact browser job produced no submitted receipt.",
            }
        }
    }

    assert timeline_sop._has_terminal_unconfirmed_gpt_checkpoint(state, run_root)
    assert not timeline_sop._has_terminal_unconfirmed_gpt_checkpoint(
        {"lanes": {"private_publish_and_web_gpt": {"state": "running"}}}, run_root
    )


def test_asr_terminal_summary_rejects_partial_distributed_receipt(tmp_path: Path):
    run_root = tmp_path / "run"
    run_root.mkdir()
    log_path = tmp_path / "asr.log"
    summary = {
        "root_dir": str(run_root),
        "workflow_finished_at": "2026-10-20T12:00:00+00:00",
        "workflow_elapsed_seconds": 60,
        "merged_markdown_prompts": [str(tmp_path / "prompt.md")],
        "results": [{"video_id": "aaa11111111"}],
        "distributed_asr": {
            "status": "complete_with_terminal_missing",
            "required": 3,
            "resolved_count": 2,
            "remaining_count": 1,
            "terminal_missing_count": 1,
        },
    }
    log_path.write_text(json.dumps(summary), encoding="utf-8")

    with pytest.raises(RuntimeError, match="not complete"):
        timeline_sop._parse_asr_terminal_json(log_path, run_root)

    summary["distributed_asr"] = {
        "status": "complete_with_low_quality",
        "required": 3,
        "resolved_count": 3,
        "remaining_count": 0,
        "terminal_missing_count": 0,
    }
    log_path.write_text(json.dumps(summary), encoding="utf-8")
    assert timeline_sop._parse_asr_terminal_json(log_path, run_root) == summary


def test_timeline_batch_reconnects_to_existing_resolve_job_after_worker_crash(tmp_path: Path, monkeypatch, capsys):
    runs_root = tmp_path / "runs"
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    observer_started = threading.Event()
    observer_calls: list[Path] = []

    class FinishedProcess:
        returncode = 3

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    def fake_start_worker(plan_path, state_path, _console_path):
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
        run_root = Path(plan["timelines"][0]["run_root"])
        (run_root / "resolve_render_state.json").write_text(
            json.dumps(
                {
                    "timeline_number": 31,
                    "batch_id": plan["batch_id"],
                    "export_state": "completed",
                    "render_state": "running",
                    "render_job_id": "existing-job-31",
                    "terminal": "running",
                }
            ),
            encoding="utf-8",
        )
        jobs = [
            {
                "timeline_number": 31,
                "run_root": str(run_root),
                "job_id": "existing-job-31",
            }
        ]
        Path(state_path).write_text(
            json.dumps({"batch_id": plan["batch_id"], "state": "partial", "jobs": jobs}),
            encoding="utf-8",
        )
        return FinishedProcess()

    def fake_observer(state_path, _console_path):
        state = json.loads(Path(state_path).read_text(encoding="utf-8"))
        run_root = Path(state["jobs"][0]["run_root"])
        render_path = run_root / "resolve_render_state.json"
        render = json.loads(render_path.read_text(encoding="utf-8"))
        render.update(render_state="completed", terminal="completed", render_progress=100)
        render_path.write_text(json.dumps(render), encoding="utf-8")
        state.update(state="completed")
        Path(state_path).write_text(json.dumps(state), encoding="utf-8")
        observer_calls.append(Path(state_path))
        observer_started.set()

        class ObserverProcess(FinishedProcess):
            returncode = 0

        return ObserverProcess()

    def fake_run(number, *, _prepared_run_root, _batch_id, **_kwargs):
        run_root = Path(_prepared_run_root)
        (run_root / "resolve_render_state.json").write_text(
            json.dumps(
                {
                    "timeline_number": number,
                    "batch_id": _batch_id,
                    "export_state": "completed",
                    "render_state": "running",
                    "render_job_id": "existing-job-31",
                    "terminal": "running",
                }
            ),
            encoding="utf-8",
        )
        assert observer_started.wait(timeout=5)
        (run_root / "timeline_sop_state.json").write_text(
            json.dumps({"terminal": "completed", "required_lane_states": {}}),
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(timeline_sop, "_start_resolve_batch_worker", fake_start_worker)
    monkeypatch.setattr(timeline_sop, "_start_resolve_batch_observer", fake_observer)
    monkeypatch.setattr(timeline_sop, "run_timeline_sop", fake_run)

    result = timeline_sop.run_timeline_batch([31], requested_spec="31")

    output = capsys.readouterr().out
    assert result == 0
    assert len(observer_calls) == 1
    assert "attached read-only observer" in output
    assert "no job will be requeued" in output
    batch_root = Path(re.search(r"TIMELINE_SOP_BATCH_ROOT=(.+)", output).group(1))
    manifest = json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))
    assert manifest["state"] == "completed"


def test_timeline_batch_resume_reuses_completed_render_and_original_run_root(tmp_path: Path, monkeypatch, capsys):
    runs_root = tmp_path / "runs"
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    batch_root = runs_root / "_batches" / "batch-resume-test"
    (batch_root / "logs").mkdir(parents=True)
    run_root = runs_root / "run31"
    (run_root / "logs").mkdir(parents=True)
    (run_root / "resolve_render_state.json").write_text(
        json.dumps({"render_state": "completed", "terminal": "completed"}),
        encoding="utf-8",
    )
    (batch_root / "resolve_batch_queue_state.json").write_text(
        json.dumps({"state": "completed", "jobs": [{"timeline_number": 31, "run_root": str(run_root)}]}),
        encoding="utf-8",
    )
    manifest = {
        "schema": "timeline-number-sop-batch/v1",
        "batch_id": "batch-resume-test",
        "requested_spec": "31",
        "timeline_numbers": [31],
        "started_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "state": "running",
        "runs": [{"timeline_number": 31, "state": "running", "run_root": str(run_root), "exit_code": None}],
    }
    (batch_root / "batch_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def fail_if_render_requeued(*_args, **_kwargs):
        raise AssertionError("completed Resolve render must be reused")

    def resume_child(number, *, _prepared_run_root, _batch_id, **_kwargs):
        assert number == 31
        assert Path(_prepared_run_root) == run_root
        assert _batch_id == "batch-resume-test"
        (run_root / "timeline_sop_state.json").write_text(
            json.dumps({"terminal": "completed", "required_lane_states": {}}),
            encoding="utf-8",
        )
        return 0

    monkeypatch.setattr(timeline_sop, "_start_resolve_batch_worker", fail_if_render_requeued)
    monkeypatch.setattr(timeline_sop, "run_timeline_sop", resume_child)

    resumable = timeline_sop._find_incomplete_timeline_batch([31], "31")
    assert resumable == batch_root
    result = timeline_sop.run_timeline_batch(
        [31], requested_spec="31", resume_batch_root=resumable
    )

    output = capsys.readouterr().out
    updated = json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))
    assert result == 0
    assert "recovered completed render checkpoints" in output
    assert updated["state"] == "completed"
    assert updated["runs"][0]["resume_attempts"] == 1
    assert len(list((runs_root / "_batches").iterdir())) == 1


def test_rendered_source_can_import_before_global_render_finishes():
    assert timeline_sop._render_allows_source_import("running", 100.0)
    assert timeline_sop._render_allows_source_import("completed", 100.0)
    assert not timeline_sop._render_allows_source_import("starting", 100.0)
    assert not timeline_sop._render_allows_source_import("failed", 100.0)
    assert not timeline_sop._render_allows_source_import("running", None)


def test_launcher_retry_recognizes_only_its_completed_batch_and_resumes_partial_state(
    tmp_path: Path, monkeypatch
):
    runs_root = tmp_path / "runs"
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    batch_root = runs_root / "_batches" / "batch-this-launch"
    run_root = runs_root / "run31"
    (batch_root / "logs").mkdir(parents=True)
    (run_root / "logs").mkdir(parents=True)
    (run_root / "timeline_sop_state.json").write_text(
        json.dumps(
            {
                "terminal": "completed",
                "required_lane_states": {
                    "resolve_export_render": "completed",
                    "asr": "completed",
                    "biliup_import": "completed",
                    "private_publish_and_web_gpt": "completed",
                },
            }
        ),
        encoding="utf-8",
    )
    (run_root / "chatgpt_send_receipt.json").write_text(
        json.dumps({"status": "submitted", "job_id": "fresh-job-31"}), encoding="utf-8"
    )
    manifest = {
        "batch_id": "batch-this-launch",
        "requested_spec": "31",
        "launcher_id": "launch-1",
        "timeline_numbers": [31],
        "started_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "state": "completed",
        "runs": [{"timeline_number": 31, "run_root": str(run_root), "exit_code": 0}],
    }
    (batch_root / "batch_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert timeline_sop._find_incomplete_timeline_batch([31], "31", "launch-1") is None
    assert timeline_sop._find_completed_timeline_batch([31], "31", "launch-1") == batch_root
    assert timeline_sop._find_completed_timeline_batch([31], "31", "other-launch") is None

    (run_root / "chatgpt_send_receipt.json").unlink()
    assert timeline_sop._find_incomplete_timeline_batch([31], "31", "launch-1") == batch_root
    assert timeline_sop._find_completed_timeline_batch([31], "31", "launch-1") is None

    (run_root / "timeline_sop_state.json").write_text(
        json.dumps({"terminal": "partial"}), encoding="utf-8"
    )
    assert timeline_sop._find_incomplete_timeline_batch([31], "31", "launch-1") == batch_root


def test_render_settings_put_source_name_token_in_directory_and_keep_one_timeline_job(tmp_path: Path):
    target_dir, settings = resolve_worker._render_settings_for_timeline(tmp_path, 120, 999)

    expected_target = tmp_path.resolve() / "%{Source Name}"
    assert target_dir == expected_target
    assert settings == {
        "SelectAllFrames": False,
        "MarkIn": 120,
        "MarkOut": 999,
        "TargetDir": str(expected_target),
    }


def test_resolve_batch_worker_adds_every_timeline_before_starting_one_queue(tmp_path: Path, monkeypatch):
    from scripts import resolve_timeline_sop_worker

    module_dir = tmp_path / "resolve-modules"
    module_dir.mkdir()
    monkeypatch.setenv("RESOLVE_SCRIPT_API", str(module_dir))

    class Timeline:
        def __init__(self, number: int):
            self.number = number
            self.name = f"Timeline {number}"

        def GetName(self):
            return self.name

        def GetUniqueId(self):
            return f"timeline-{self.number}"

        def Export(self, path, _kind, _sidecars):
            Path(path).write_text(f"Timeline {self.number}", encoding="utf-8")
            return True

        def SetCurrentTimecode(self, _timecode):
            return True

        def GetSetting(self, name):
            return {
                "timelineFrameRate": "30",
                "timelineResolutionWidth": "1920",
                "timelineResolutionHeight": "1080",
            }[name]

        def GetEndFrame(self):
            return 300

    class TimelineClip:
        def GetMediaPoolItem(self):
            return self

    class MediaPool:
        def SetSelectedClip(self, _item):
            return True

    class Project:
        def __init__(self):
            self.timelines = {number: Timeline(number) for number in (25, 26)}
            self.current = self.timelines[25]
            self.jobs = []
            self.started = False
            self.start_calls = []

        def GetCurrentProject(self):
            return self

        def GetName(self):
            return "Test Project"

        def IsRenderingInProgress(self):
            return False

        def GetRenderPresetList(self):
            return ["4500"]

        def GetCurrentTimeline(self):
            return self.current

        def SetCurrentTimeline(self, timeline):
            self.current = timeline
            return True

        def GetCurrentRenderMode(self):
            return 0

        def SetCurrentRenderMode(self, _mode):
            return True

        def LoadRenderPreset(self, name):
            return name == "4500"

        def GetMediaPool(self):
            return MediaPool()

        def SetRenderSettings(self, settings):
            self.render_settings = dict(settings)
            return True

        def AddRenderJob(self):
            number = self.current.number
            job_id = f"job-{number}"
            self.jobs.append({
                **self.render_settings,
                "JobId": job_id,
                "TimelineName": self.current.name,
                "FormatWidth": 1920,
                "FormatHeight": 1080,
            })
            return job_id

        def DeleteRenderJob(self, job_id):
            self.jobs = [job for job in self.jobs if job["JobId"] != job_id]
            return True

        def GetRenderJobs(self):
            return list(self.jobs)

        def GetRenderJobStatus(self, _job_id):
            return {"JobStatus": "Complete", "CompletionPercentage": 100} if self.started else {"JobStatus": "Ready"}

        def StartRendering(self, job_ids):
            # The batch must be fully prepared before the queue is launched.
            assert len(self.jobs) == 2
            self.start_calls.append(list(job_ids))
            self.started = True
            return True

    class Resolve:
        EXPORT_ALE = "ALE"
        EXPORT_EDL = "EDL"
        EXPORT_NONE = "NONE"

        def __init__(self, project):
            self.project = project

        def GetProjectManager(self):
            return self

        def GetCurrentProject(self):
            return self.project

        def GetCurrentPage(self):
            return "edit"

        def OpenPage(self, _page):
            return True

    project = Project()
    resolve = Resolve(project)
    monkeypatch.setitem(
        sys.modules,
        "DaVinciResolveScript",
        types.SimpleNamespace(scriptapp=lambda _name: resolve),
    )
    monkeypatch.setattr(
        resolve_worker,
        "_find_timeline_by_number",
        lambda _project, number: (project.timelines[number], {"timeline_match_name": f"Timeline {number}"}),
    )
    monkeypatch.setattr(
        resolve_worker,
        "_resolve_sources",
        lambda run_root: [
            {
                "video_id": f"video0000{int(run_root.name[-2:]):02d}",
                "source_name": f"[2026-10-10][video0000{int(run_root.name[-2:]):02d}] clip.mp4",
                "expected_count": 1,
            }
        ],
    )
    monkeypatch.setattr(
        resolve_worker,
        "_timeline_source_items",
        lambda _timeline, sources: [
            {
                "item": TimelineClip(),
                "video_id": sources[0]["video_id"],
                "source_name": Path(sources[0]["source_name"]).stem,
                "start_frame": 0,
                "end_frame": 100,
            }
        ],
    )
    monkeypatch.setattr(
        resolve_worker,
        "_render_settings_for_timeline",
        lambda root, start, end: (
            Path(root) / "%{Source Name}",
            {
                "TargetDir": str(Path(root) / "%{Source Name}"),
                "MarkIn": start,
                "MarkOut": end,
            },
        ),
    )
    monkeypatch.setattr(resolve_worker, "_verify_render_job", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        resolve_worker,
        "_verify_render_output_files",
        lambda _root, _sources, _started, **_kwargs: {"status": "passed", "sources": []},
    )

    run_roots = [tmp_path / "run25", tmp_path / "run26"]
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "batch_id": "batch-test",
                "timelines": [
                    {"timeline_number": number, "run_root": str(run_root)}
                    for number, run_root in zip((25, 26), run_roots, strict=True)
                ],
            }
        ),
        encoding="utf-8",
    )
    state_path = tmp_path / "queue-state.json"

    result = batch_resolve_worker._run(plan, tmp_path / "render", state_path)

    assert result == 0
    assert project.start_calls == [["job-25", "job-26"]]
    assert [len(json.loads((root / "resolve_render_state.json").read_text(encoding="utf-8"))["render_jobs"]) for root in run_roots] == [1, 1]
    assert json.loads(state_path.read_text(encoding="utf-8"))["state"] == "completed"


def test_resolve_batch_state_write_retries_transient_windows_sharing_error(tmp_path: Path, monkeypatch):
    target = tmp_path / "state.json"
    original_replace = batch_resolve_worker.os.replace
    attempts = 0

    def flaky_replace(source, destination):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("temporary Windows sharing violation")
        return original_replace(source, destination)

    monkeypatch.setattr(batch_resolve_worker.os, "replace", flaky_replace)

    batch_resolve_worker._write_json(target, {"state": "running"})

    assert attempts == 3
    assert json.loads(target.read_text(encoding="utf-8")) == {"state": "running"}


def test_resolve_batch_observer_reconnects_to_existing_job_without_requeueing(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "run31"
    run_root.mkdir()
    render_root = tmp_path / "render"
    source_name = f"[2026-10-10][{VIDEO_ID}] source"
    output_dir = render_root / source_name
    output_dir.mkdir(parents=True)
    (output_dir / f"V1-0001_{source_name}.mp4").write_bytes(b"rendered")
    started_epoch = time.time() - 60
    (run_root / "timeline_sources.json").write_text(
        json.dumps(
            {
                "sources": [
                    {
                        "video_id": VIDEO_ID,
                        "source_name": source_name + ".mp4",
                        "expected_count": 1,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (run_root / "resolve_render_state.json").write_text(
        json.dumps(
            {
                "timeline_number": 31,
                "batch_id": "batch-31",
                "project_name": "Test Project",
                "export_state": "completed",
                "render_state": "timed_out",
                "render_job_id": "job-31",
                "render_batch_started_epoch": started_epoch,
                "render_source_groups": [
                    {
                        "video_id": VIDEO_ID,
                        "target_dir": str(output_dir),
                        "expected_count": 1,
                    }
                ],
                "render_jobs": [{"job_id": "job-31", "status": {"JobStatus": "Rendering"}}],
            }
        ),
        encoding="utf-8",
    )
    queue_state = tmp_path / "queue.json"
    queue_state.write_text(
        json.dumps(
            {
                "schema": "timeline-resolve-queue/v1",
                "batch_id": "batch-31",
                "state": "partial",
                "jobs": [
                    {
                        "timeline_number": 31,
                        "run_root": str(run_root),
                        "job_id": "job-31",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    modules = tmp_path / "resolve-modules"
    modules.mkdir()
    monkeypatch.setenv("RESOLVE_SCRIPT_API", str(modules))

    class Project:
        add_calls = 0
        start_calls = 0

        def GetName(self):
            return "Test Project"

        def GetRenderJobStatus(self, job_id):
            assert job_id == "job-31"
            return {"JobStatus": "Complete", "CompletionPercentage": 100}

    project = Project()

    class Resolve:
        def GetProjectManager(self):
            return self

        def GetCurrentProject(self):
            return project

    monkeypatch.setitem(
        sys.modules,
        "DaVinciResolveScript",
        types.SimpleNamespace(scriptapp=lambda _name: Resolve()),
    )

    result = batch_resolve_worker._observe_existing(queue_state, render_root)

    final_state = json.loads(queue_state.read_text(encoding="utf-8"))
    final_receipt = json.loads((run_root / "resolve_render_state.json").read_text(encoding="utf-8"))
    assert result == 0
    assert final_state["state"] == "completed"
    assert final_receipt["render_state"] == "completed"
    assert final_receipt["render_output_progress"]["observed_total"] == 1
    assert project.add_calls == 0
    assert project.start_calls == 0


def test_resolve_observer_reuses_live_process_for_shared_batch(tmp_path: Path):
    class FakeProcess:
        def __init__(self, exit_code=None):
            self.exit_code = exit_code

        def poll(self):
            return self.exit_code

    state_path = tmp_path / "batch.json"
    starts = []
    existing = FakeProcess()
    process, started = timeline_sop._reuse_or_start_resolve_observer(
        existing,
        state_path,
        state_path,
        lambda: starts.append(FakeProcess()) or starts[-1],
    )

    assert process is existing
    assert started is False
    assert starts == []

    process, started = timeline_sop._reuse_or_start_resolve_observer(
        FakeProcess(exit_code=3),
        state_path,
        state_path,
        lambda: starts.append(FakeProcess()) or starts[-1],
    )
    assert process is starts[0]
    assert started is True
    assert len(starts) == 1


def test_ready_resolve_job_maps_to_queued_render_state():
    assert batch_resolve_worker._render_state_from_observed_status("Ready", "timed_out") == "queued"
    assert batch_resolve_worker._render_state_from_observed_status("Rendering", "queued") == "running"


def test_render_job_verification_accepts_resolve_source_name_path_readbacks(tmp_path: Path):
    wrong_dir = tmp_path / "wrong"
    target_template = tmp_path / "%{Source Name}"
    job = {
        "TimelineName": "Timeline 20",
        "IsExportVideo": True,
        "IsExportAudio": True,
        "RenderMode": "Individual clips",
        "AudioCodec": "flac",
        "AudioBitDepth": 24,
        "AudioSampleRate": 48000,
        "OutputFilename": f"V1-0003_[2026-10-10][{VIDEO_ID}] source.mp4 及更多",
        "TargetDir": str(tmp_path),
    }

    mismatches = resolve_worker._verify_render_job(
        job,
        {"JobStatus": "Ready"},
        timeline_name="Timeline 20",
        source_names=[f"[2026-10-10][{VIDEO_ID}] source.mp4"],
        expected_target_dir=str(target_template),
        acceptable_target_dirs=[str(tmp_path), str(tmp_path / f"[2026-10-10][{VIDEO_ID}] source")],
    )

    assert mismatches == []
    job["TargetDir"] = str(wrong_dir)
    mismatches = resolve_worker._verify_render_job(
        job,
        {"JobStatus": "Ready"},
        timeline_name="Timeline 20",
        source_names=[f"[2026-10-10][{VIDEO_ID}] source.mp4"],
        expected_target_dir=str(target_template),
        acceptable_target_dirs=[str(tmp_path), str(tmp_path / f"[2026-10-10][{VIDEO_ID}] source")],
    )
    assert any("TargetDir=" in item for item in mismatches)


def test_resolve_render_status_disconnect_is_reported_as_recoverable_error():
    class DisconnectedProject:
        GetRenderJobStatus = None

    with pytest.raises(RuntimeError, match=r"Resolve API disconnected.*job-42.*GetRenderJobStatus is unavailable"):
        batch_resolve_worker._get_render_job_status(DisconnectedProject(), "job-42")

    class FailingProject:
        def GetRenderJobStatus(self, _job_id):
            raise ConnectionError("Resolve scripting connection closed")

    with pytest.raises(RuntimeError, match=r"Resolve API disconnected.*job-43.*ConnectionError"):
        batch_resolve_worker._get_render_job_status(FailingProject(), "job-43")


def test_failed_resolve_checkpoint_and_batch_recovery_timing():
    assert [timeline_sop._resolve_recovery_retry_delay(attempt) for attempt in range(1, 7)] == [
        1.0,
        1.0,
        1.0,
        1.0,
        1.0,
        1.0,
    ]
    assert [timeline_sop._auto_resume_retry_delay(attempt) for attempt in range(1, 7)] == [
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
    ]
    assert timeline_sop._resolve_recovery_is_due("failed", 100.0, now_epoch=99.0) is False
    assert timeline_sop._resolve_recovery_is_due("failed", 100.0, now_epoch=100.0) is True
    assert timeline_sop._resolve_recovery_is_due("failed", None, now_epoch=99.0) is True
    assert timeline_sop._resolve_recovery_is_due("timed_out", 100.0, now_epoch=1.0) is True
    assert timeline_sop._resolve_recovery_is_due("starting", None, now_epoch=1.0) is True
    assert timeline_sop._resolve_recovery_is_due("completed", None, now_epoch=101.0) is False


def test_resolve_recovery_disk_full_waits_for_output_volume_space(monkeypatch, tmp_path):
    monkeypatch.setattr(
        timeline_sop.shutil,
        "disk_usage",
        lambda _path: types.SimpleNamespace(free=4096),
    )
    disk_full = OSError(112, "No space left on device")
    disk_full.winerror = 112

    gate = timeline_sop._resolve_recovery_disk_space_gate(
        {"render_output_root": str(tmp_path)},
        disk_full,
    )

    assert gate is not None
    assert gate["output_root"] == str(tmp_path)
    assert gate["free_bytes_at_failure"] == 4096
    assert gate["minimum_free_bytes"] == 4096 + timeline_sop.RESOLVE_RECOVERY_SPACE_RESERVE_BYTES
    assert gate["recheck_seconds"] == 30.0
    assert timeline_sop._resolve_recovery_disk_space_gate(
        {"render_output_root": str(tmp_path)},
        RuntimeError("Resolve API disconnected"),
    ) is None

    monkeypatch.setattr(
        timeline_sop.shutil,
        "disk_usage",
        lambda _path: types.SimpleNamespace(free=gate["minimum_free_bytes"] - 1),
    )
    assert timeline_sop._resolve_recovery_disk_space_sufficient(gate) == (
        False,
        gate["minimum_free_bytes"] - 1,
    )

    monkeypatch.setattr(
        timeline_sop.shutil,
        "disk_usage",
        lambda _path: types.SimpleNamespace(free=gate["minimum_free_bytes"]),
    )
    assert timeline_sop._resolve_recovery_disk_space_sufficient(gate) == (
        True,
        gate["minimum_free_bytes"],
    )


def test_resolve_supervisor_recovers_worker_exit_with_stale_running_state():
    assert timeline_sop._resolve_queue_worker_requires_recovery({"state": "preparing", "worker_pid": 55492}, False)
    assert timeline_sop._resolve_queue_worker_requires_recovery({"state": "running", "worker_pid": 55492}, False)
    assert timeline_sop._resolve_queue_worker_requires_recovery({"state": "failed", "worker_pid": 55492}, False)
    assert not timeline_sop._resolve_queue_worker_requires_recovery({"state": "running", "worker_pid": 55492}, True)
    assert not timeline_sop._resolve_queue_worker_requires_recovery({"state": "running", "worker_pid": 0}, False)


def test_resolve_supervisor_resumes_other_failed_lane_after_shared_worker_finishes():
    failed_lane = ["failed", "completed"]

    assert not timeline_sop._resolve_queue_checkpoint_recovery_needed(
        {"state": "running", "worker_pid": 55492},
        True,
        failed_lane,
    )
    assert timeline_sop._resolve_queue_checkpoint_recovery_needed(
        {"state": "completed", "worker_pid": 55492},
        False,
        failed_lane,
    )
    assert not timeline_sop._resolve_queue_checkpoint_recovery_needed(
        {"state": "completed", "worker_pid": 55492},
        False,
        ["completed", "completed"],
    )


def test_resume_batch_reattaches_to_latest_resolve_recovery_queue(tmp_path: Path):
    batch_root = tmp_path / "batch"
    default_path = batch_root / "resolve_batch_queue_state.json"
    default_path.parent.mkdir(parents=True)
    default_path.write_text(
        json.dumps({"state": "partial", "started_at": "2026-10-25T04:00:00+08:00", "jobs": [{"job_id": "old"}]}),
        encoding="utf-8",
    )
    older = batch_root / "render_recovery" / "Timeline51_attempt29" / "resolve_batch_queue_state.json"
    latest = batch_root / "render_recovery" / "Timeline51_attempt30" / "resolve_batch_queue_state.json"
    older.parent.mkdir(parents=True)
    latest.parent.mkdir(parents=True)
    older.write_text(
        json.dumps({"state": "partial", "started_at": "2026-10-25T04:59:00+08:00", "jobs": [{"job_id": "older"}]}),
        encoding="utf-8",
    )
    latest.write_text(
        json.dumps({"state": "running", "started_at": "2026-10-25T05:03:37+08:00", "worker_pid": 11796, "jobs": [{"job_id": "live"}]}),
        encoding="utf-8",
    )

    assert timeline_sop._latest_resolve_queue_state_path(batch_root, default_path) == latest


def test_resolve_batch_worker_retries_transient_api_connection(monkeypatch):
    calls: list[str] = []

    class Project:
        def GetName(self):
            return "Test Project"

    project = Project()

    class Manager:
        def GetCurrentProject(self):
            return project

    class Resolve:
        def GetProjectManager(self):
            return Manager()

    resolve = Resolve()

    class DVR:
        def scriptapp(self, name):
            calls.append(name)
            return resolve if len(calls) == 3 else None

    clock = {"value": 0.0}

    def monotonic():
        current = clock["value"]
        clock["value"] += 0.25
        return current

    monkeypatch.setattr(batch_resolve_worker, "_resolve_application_alive", lambda: True)
    monkeypatch.setattr(batch_resolve_worker.time, "monotonic", monotonic)
    monkeypatch.setattr(batch_resolve_worker.time, "sleep", lambda _seconds: None)

    connected_resolve, manager, connected_project = batch_resolve_worker._connect_resolve_project(
        DVR(),
        "Test Project",
    )

    assert calls == ["Resolve", "Resolve", "Resolve"]
    assert connected_resolve is resolve
    assert isinstance(manager, Manager)
    assert connected_project is project


def test_render_job_verification_rejects_duplicate_resolve_clip_prefix(tmp_path: Path):
    job = {
        "TimelineName": "Timeline 20",
        "IsExportVideo": True,
        "IsExportAudio": True,
        "RenderMode": "Individual clips",
        "AudioCodec": "flac",
        "AudioBitDepth": 24,
        "AudioSampleRate": 48000,
        "OutputFilename": f"V1-0001_V1-0001_[2026-10-10][{VIDEO_ID}] source.mp4",
        "TargetDir": str(tmp_path),
    }

    mismatches = resolve_worker._verify_render_job(
        job,
        {"JobStatus": "Ready"},
        timeline_name="Timeline 20",
        source_names=[f"[2026-10-10][{VIDEO_ID}] source.mp4"],
        expected_target_dir=str(tmp_path / "%{Source Name}"),
        acceptable_target_dirs=[str(tmp_path)],
    )

    assert any("OutputFilename" in item for item in mismatches)


def test_render_worker_creates_one_job_for_multiple_source_folders(tmp_path: Path):
    first_id = VIDEO_ID
    second_id = "OtherVideo1"
    first_name = f"[2026-10-10][{first_id}] first.mp4"
    second_name = f"[2026-10-10][{second_id}] second.mp4"
    items = [
        FakeSourceTimelineItem(first_id, first_name, 100, 200),
        FakeSourceTimelineItem(first_id, first_name, 200, 300),
        FakeSourceTimelineItem(second_id, second_name, 300, 450),
    ]

    class RenderTimeline:
        def __init__(self):
            self.timecode = "00:00:00:00"

        def GetTrackCount(self, track_type: str) -> int:
            assert track_type == "video"
            return 1

        def GetItemListInTrack(self, track_type: str, track_number: int):
            assert (track_type, track_number) == ("video", 1)
            return items

        def GetSetting(self, key: str) -> str:
            return {
                "timelineFrameRate": "30",
                "timelineResolutionWidth": "1920",
                "timelineResolutionHeight": "1080",
            }[key]

        def GetEndFrame(self) -> int:
            return 450

        def SetCurrentTimecode(self, timecode: str) -> bool:
            self.timecode = timecode
            return True

        def GetCurrentTimecode(self) -> str:
            return self.timecode

    timeline = RenderTimeline()

    class RenderMediaPool:
        def SetSelectedClip(self, _media: object) -> bool:
            return True

    class RenderProject:
        def __init__(self):
            self.current_timeline = timeline
            self.render_mode = 0
            self.settings = None
            self.job = None
            self.started = False
            self.add_job_calls = 0
            self.start_calls = []

        def IsRenderingInProgress(self) -> bool:
            return False

        def GetRenderPresetList(self):
            return ["4500"]

        def GetCurrentTimeline(self):
            return self.current_timeline

        def SetCurrentTimeline(self, value):
            self.current_timeline = value
            return True

        def SetCurrentRenderMode(self, mode: int) -> bool:
            self.render_mode = mode
            return True

        def GetCurrentRenderMode(self) -> int:
            return self.render_mode

        def LoadRenderPreset(self, name: str) -> bool:
            return name == "4500"

        def GetMediaPool(self):
            return RenderMediaPool()

        def SetRenderSettings(self, settings: dict[str, object]) -> bool:
            self.settings = settings
            return True

        def AddRenderJob(self) -> str:
            self.add_job_calls += 1
            self.job = {
                "JobId": "job-1",
                "TimelineName": "Timeline 24",
                "IsExportVideo": True,
                "IsExportAudio": True,
                "RenderMode": "Individual clips",
                "AudioCodec": "flac",
                "AudioBitDepth": 24,
                "AudioSampleRate": 48000,
                "OutputFilename": f"V1-0001_{Path(first_name).stem}.mp4",
                "TargetDir": str(tmp_path),
                "MarkIn": 100,
                "MarkOut": 449,
                "FormatWidth": 1920,
                "FormatHeight": 1080,
            }
            return "job-1"

        def GetRenderJobs(self):
            return [self.job] if self.job else []

        def GetRenderJobStatus(self, _job_id: str):
            return {"JobStatus": "Complete", "CompletionPercentage": 100} if self.started else {"JobStatus": "Ready"}

        def StartRendering(self, job_ids: list[str]) -> bool:
            self.start_calls.append(job_ids)
            self.started = True
            for source, count in ((first_name, 2), (second_name, 1)):
                source_stem = Path(source).stem
                output_dir = tmp_path / source_stem
                output_dir.mkdir(parents=True, exist_ok=True)
                video_id = first_id if source == first_name else second_id
                for index in range(1, count + 1):
                    (output_dir / f"V1-{index:04d}_{source_stem}.mp4").write_bytes(video_id.encode())
            return True

    class RenderResolve:
        def GetCurrentPage(self) -> str:
            return "edit"

        def OpenPage(self, _page: str) -> bool:
            return True

    project = RenderProject()
    state: dict[str, object] = {}
    updates = []

    resolve_worker._start_and_wait_render(
        RenderResolve(),
        project,
        timeline,
        "Timeline 24",
        str(tmp_path),
        [
            {"video_id": first_id, "source_name": first_name, "expected_count": 2},
            {"video_id": second_id, "source_name": second_name, "expected_count": 1},
        ],
        state,
        tmp_path / "state.json",
        tmp_path / "events.jsonl",
        time.monotonic(),
        lambda **event: updates.append(event),
    )

    assert project.add_job_calls == 1
    assert project.start_calls == [["job-1"]]
    assert project.settings["TargetDir"].endswith("%{Source Name}")
    assert state["render_state"] == "completed"
    assert len(state["render_jobs"]) == 1
    assert [source["actual_count"] for source in state["render_output_audit"]["sources"]] == [2, 1]


def test_source_output_snapshot_reads_only_the_matching_source_folder(tmp_path: Path):
    source_name = f"[2026-10-10][{VIDEO_ID}] source"
    source_folder = tmp_path / source_name
    source_folder.mkdir()
    first = source_folder / f"V1-0003_{source_name}.mp4"
    second = source_folder / f"V1-0007_{source_name}.mp4"
    unrelated = tmp_path / "V1-0004_[2026-10-10][OtherVideo01] unrelated.mp4"
    for path in (first, second, unrelated):
        path.write_bytes(b"mp4")

    snapshot, reason = timeline_sop._source_output_snapshot(
        tmp_path,
        VIDEO_ID,
        source_name,
        2,
        time.time() - 1,
    )

    assert len(snapshot) == 2
    assert reason == "ready_to_stabilize"
    assert timeline_sop._source_output_files(tmp_path, VIDEO_ID, source_name) == [first, second]


def test_source_output_snapshot_rejects_video_id_files_with_wrong_source_name(tmp_path: Path):
    source_name = f"[2026-10-10][{VIDEO_ID}] source"
    source_folder = tmp_path / source_name
    source_folder.mkdir()
    wrong = source_folder / f"V1-0003_[2026-10-10][{VIDEO_ID}] different source.mp4"
    wrong.write_bytes(b"mp4")

    snapshot, reason = timeline_sop._source_output_snapshot(
        tmp_path,
        VIDEO_ID,
        f"[2026-10-10][{VIDEO_ID}] source",
        1,
        time.time() - 1,
    )

    assert snapshot == ()
    assert "filename_does_not_match_Source_Name" in reason


def test_resolve_output_audit_requires_source_named_subfolders(tmp_path: Path):
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    folder = tmp_path / Path(source_name).stem
    folder.mkdir()
    output = folder / f"V1-0001_{Path(source_name).stem}.mp4"
    output.write_bytes(b"mp4")

    audit = resolve_worker._verify_render_output_files(
        tmp_path,
        [{"video_id": VIDEO_ID, "source_name": source_name, "expected_count": 1}],
        time.time() - 1,
    )

    assert audit["status"] == "passed"
    assert audit["sources"][0]["output_folder"] == str(folder.resolve())


def test_resolve_output_audit_rejects_fresh_root_level_files(tmp_path: Path):
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    folder = tmp_path / Path(source_name).stem
    folder.mkdir()
    (folder / f"V1-0001_{Path(source_name).stem}.mp4").write_bytes(b"mp4")
    (tmp_path / f"V1-0002_{Path(source_name).stem}.mp4").write_bytes(b"mp4")

    audit = resolve_worker._verify_render_output_files(
        tmp_path,
        [{"video_id": VIDEO_ID, "source_name": source_name, "expected_count": 1}],
        time.time() - 1,
    )

    assert audit["status"] == "failed"
    assert audit["unexpected_root_files"] == [f"V1-0002_{Path(source_name).stem}.mp4"]


def test_resolve_batch_output_audit_accepts_only_receipted_short_clip_cleanup(tmp_path: Path):
    run_root = tmp_path / "run"
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    source_folder = tmp_path / Path(source_name).stem
    source_folder.mkdir(parents=True)
    (source_folder / f"V1-0002_{Path(source_name).stem}.mp4").write_bytes(b"mp4")
    (run_root / "short_clip_cleanup").mkdir(parents=True)
    (run_root / "source_import_plan.json").write_text(
        json.dumps(
            {
                "sources": [
                    {
                        "video_id": VIDEO_ID,
                        "short_slice_threshold_seconds": 15,
                        "short_slice_events": [{"event_number": 1, "edl_duration_seconds": 0.816667}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    cleanup_path = run_root / "short_clip_cleanup" / f"{VIDEO_ID}.json"
    cleanup_path.write_text(
        json.dumps(
            {
                "status": "completed",
                "threshold_seconds": 15,
                "clips": [
                    {
                        "event_number": 1,
                        "file_name": f"V1-0001_{Path(source_name).stem}.mp4",
                        "edl_duration_seconds": 0.816667,
                        "state": "deleted",
                        "deleted_at": "2026-10-10T00:00:00+08:00",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    sources = [
        {
            "video_id": VIDEO_ID,
            "source_name": source_name,
            "expected_count": 2,
            "event_numbers": [1, 2],
        }
    ]

    excluded = batch_resolve_worker._verified_short_clip_event_numbers(run_root)
    audit = resolve_worker._verify_render_output_files(
        tmp_path,
        sources,
        time.time() - 1,
        excluded_event_numbers=excluded,
    )

    assert excluded == {1}
    assert audit["status"] == "passed"
    assert audit["sources"][0]["render_expected_count"] == 2
    assert audit["sources"][0]["expected_count"] == 1
    assert audit["sources"][0]["actual_count"] == 1
    assert audit["sources"][0]["excluded_event_numbers"] == [1]

    cleanup = json.loads(cleanup_path.read_text(encoding="utf-8"))
    cleanup["status"] = "cleaning"
    cleanup_path.write_text(json.dumps(cleanup), encoding="utf-8")
    excluded = batch_resolve_worker._verified_short_clip_event_numbers(run_root)
    audit = resolve_worker._verify_render_output_files(
        tmp_path,
        sources,
        time.time() - 1,
        excluded_event_numbers=excluded,
    )
    assert excluded == set()
    assert audit["status"] == "failed"


def test_biliup_dispatch_checkpoint_preserves_accepted_import_on_lane_retry():
    original = {
        "status": "reconciliation_pending",
        "active_attempt": {"tool": "run_universal_import", "state": "response_received"},
        "run_universal_import_result_received": True,
        "import_result": {"activeSessionId": "original"},
    }
    result = timeline_sop._biliup_dispatch_checkpoint(original, {"status": "dispatching", "files": ["file"]})
    assert result == {**original, "status": "reconciling", "files": ["file"]}


def test_reconcile_existing_biliup_draft_keeps_cid_parts_and_does_not_enqueue_again(tmp_path, monkeypatch):
    from app.biliup_mcp import BiliupMcpClient

    source = "OoPBunXMCw8"
    files = [tmp_path / "first.mp4", tmp_path / "second.mp4"]
    receipt_path = tmp_path / "biliup_imports" / f"{source}.json"
    timeline_sop._atomic_json(receipt_path, {
        "expected_template": "Singer",
        "run_universal_import_result_received": True,
        "import_result": {"activeSessionId": "original"},
    })
    responses = {
        "list_sessions": [{"sessionId": name, "uid": 7, "templateName": "Singer"} for name in ("other", "original")],
        "list_upload_queue": [{"fileName": "second.mp4", "uid": 7, "templateName": "Singer"}],
        "get_session": {"fields": {"imported_source_url": f"https://youtu.be/{source}", "videos": [
            {"fileName": "remote-token", "originalFileName": "first.mp4", "complete": True, "cid": 10},
            {"fileName": "second.mp4"},
        ]}},
    }

    class Client:
        def call_tool(self, name, args):
            if name == "get_session":
                assert args["sessionId"] == "original"
            return responses[name]

    monkeypatch.setattr(BiliupMcpClient, "from_default_config", Client)
    result = timeline_sop._reconcile_dispatched_import(uid=7, video_id=source, files=files, run_root=tmp_path)
    assert result["session_id"] == "original"
    assert result["part_count"] == 2
    assert result["queue_receipt"]["reusedOriginalQueue"]


def test_biliup_dispatch_event_reports_post_cleanup_import_count():
    detail, checkpoint = timeline_sop._biliup_dispatch_event_details(
        VIDEO_ID,
        r"E:\clip\a\source",
        import_count=17,
        render_expected_count=18,
        excluded_short_clip_count=1,
    )

    assert f"dispatching source={VIDEO_ID}; files=17 in E:\\clip\\a\\source" in detail
    assert "rendered=18, excluded_short=1" in detail
    assert "files=18" not in detail
    assert checkpoint.endswith("and 17 parts")


def test_timeline_console_tee_shows_and_persists_timestamped_progress_and_exit(monkeypatch, tmp_path: Path, capsys):
    class FakeProcess:
        stdout = iter(("[2026-10-11T22:10:00+08:00] +0.1s [resolve] running | start\n", "plain detail\n"))

        def wait(self):
            return 3

    monkeypatch.setattr(timeline_console_tee.subprocess, "Popen", lambda *args, **kwargs: FakeProcess())
    log_path = tmp_path / "launcher.log"

    result = timeline_console_tee.run_command(["python", "timeline_number_sop.py"], log_path)

    output = capsys.readouterr().out
    saved = log_path.read_text(encoding="utf-8")
    assert result == 3
    assert "status=child_start" in output
    assert "[resolve] running" in output
    assert "status=terminal exit_code=3" in output
    assert "status=child_start" in saved
    assert "plain detail" in saved
    assert "status=terminal exit_code=3" in saved


def test_timeline_sop_bootstraps_repository_import_path():
    assert str(timeline_sop.REPO_ROOT) in timeline_sop.sys.path


def test_gpt_handoff_message_contains_only_the_canonical_private_link_instructions():
    message = bridge.build_gpt_handoff_message(18, [RAW_LINK])

    assert "Timeline 18" in message
    assert RAW_LINK in message
    assert "第三版合并提示词为本轮唯一任务说明" in message
    assert "不得改用 V2 或旧版格式" in message
    assert "完整覆盖每个 video_id" in message
    assert "不得根据稿件链接为空、当前标签页状态或 Biliup 稿件是否匹配来省略命名项" in message
    assert "submission_url 为空时原样保留空字符串" in message
    assert "未匹配的稿件不猜测字段" not in message
    assert "PRIVATE_PROMPT_READ" not in message
    assert "不要投稿、上传或修改任何外部内容" in message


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


def test_timeline_asr_wrapper_defers_biliup_v3_context_to_gpt_lane(tmp_path: Path, monkeypatch):
    wrapper = tmp_path / "run_comment_timestamp_precheck.bat"
    wrapper.write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setattr(timeline_sop, "ASR_WRAPPER", wrapper)
    captured: dict[str, object] = {}

    class FakeProcess:
        stdout = io.StringIO("")

    process = FakeProcess()

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return process

    monkeypatch.setattr(timeline_sop.subprocess, "Popen", fake_popen)
    log_dir = tmp_path / "logs"
    run_root = tmp_path / "run"
    console_path = log_dir / "asr_wrapper_console.log"

    actual_process, reader = timeline_sop._start_asr(run_root, log_dir, console_path)
    reader.join(timeout=2)

    assert actual_process is process
    environment = captured["kwargs"]["env"]
    assert environment["SONG_SERCH_SKIP_BILIUP_TITLE_V3"] == "1"
    assert environment["SONG_SERCH_NO_PAUSE"] == "1"
    command_line = captured["command"][4]
    assert "--asr-mode all" in command_line
    assert "--asr-work-root" in command_line
    assert "--biliup-title-v3" not in command_line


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


def test_chatgpt_bridge_returns_on_prompt_submission_without_waiting_for_answer(monkeypatch):
    captured: dict[str, object] = {}

    def fake_urlopen(request, timeout):
        if request.full_url.endswith("/jobs"):
            captured["url"] = request.full_url
            captured["timeout"] = timeout
            captured["payload"] = json.loads(request.data.decode("utf-8"))
            return FakeResponse({"job_id": "job-1", "status": "queued"})
        return FakeResponse(
            {
                "job_id": "job-1",
                "status": "submitted",
                "submitted_at": 1791694676.0,
            }
        )

    monkeypatch.setattr(bridge, "urlopen", fake_urlopen)
    result = bridge.send_to_default_browser_chatgpt(
        base_url="http://127.0.0.1:18765",
        timeline_number=18,
        raw_links=[RAW_LINK],
        project_id="",
        prepared_tab_request_id="prepared-tab-18",
        timeout_seconds=31,
    )

    payload = captured["payload"]
    assert captured["url"] == "http://127.0.0.1:18765/jobs"
    assert captured["timeout"] == 10.0
    assert payload["project_id"] == ""
    assert payload["prepared_tab_request_id"] == "prepared-tab-18"
    assert "Timeline 18" in payload["message"]
    assert RAW_LINK in payload["message"]
    assert result["status"] == "submitted"
    assert result["job_id"] == "job-1"
    assert result["sent_link_count"] == 1
    assert "answer" not in result


def test_default_browser_bridge_starts_only_local_relay(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(bridge, "DEFAULT_BROWSER_BRIDGE_DATA_ROOT", tmp_path / "state")
    server_script = tmp_path / "chatgpt_default_browser_bridge.py"
    server_script.write_text("# local relay", encoding="utf-8")
    monkeypatch.setattr(bridge, "DEFAULT_BROWSER_BRIDGE_SERVER", server_script)
    started_commands = []

    class RunningProcess:
        def poll(self):
            return None

    def fake_popen(*_args, **_kwargs):
        started_commands.append(_args[0])
        return RunningProcess()

    health_calls = {"count": 0}

    def fake_health(*_args, **_kwargs):
        health_calls["count"] += 1
        if health_calls["count"] >= 3:
            return {"status": "healthy", "extension_connected": False}
        return None

    monkeypatch.setattr(bridge, "_bridge_health", fake_health)
    monkeypatch.setattr(bridge.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(bridge.time, "sleep", lambda *_args: None)

    result = bridge.ensure_default_browser_bridge(
        base_url="http://127.0.0.1:18765",
        log_path=tmp_path / "bridge.log",
        timeout_seconds=5,
    )

    assert result["status"] == "ready"
    assert result["started_by_this_call"] is True
    assert started_commands
    assert str(server_script) in started_commands[0]
    assert "chatgpt_web2api" not in " ".join(started_commands[0]).lower()
    assert "chrome.exe" not in " ".join(started_commands[0]).lower()


def test_default_browser_bridge_does_not_wait_for_extension_heartbeat_before_queueing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        bridge,
        "_bridge_health",
        lambda *_args, **_kwargs: {"status": "healthy", "extension_connected": False},
    )
    started_commands = []
    monkeypatch.setattr(bridge.subprocess, "Popen", lambda *args, **kwargs: started_commands.append(args))

    result = bridge.ensure_default_browser_bridge(
        base_url="http://127.0.0.1:18765",
        log_path=tmp_path / "bridge.log",
        timeout_seconds=1,
    )

    assert started_commands == []
    assert result["status"] == "ready"
    assert result["health"]["extension_connected"] is False


def test_job_fails_before_send_when_background_tab_creation_is_not_confirmed(monkeypatch):
    broker = default_browser_bridge.JobBroker()
    monotonic_now = {"value": 100.0}
    monkeypatch.setattr(default_browser_bridge.time, "monotonic", lambda: monotonic_now["value"])
    queued = broker.submit(timeline_number=23, message="private raw link")
    broker.pending_for_extension()

    assert broker.read_job(queued["job_id"])["status"] == "creating_tab"
    monotonic_now["value"] += default_browser_bridge.TAB_CREATION_TIMEOUT_SECONDS + 1
    timed_out = broker.read_job(queued["job_id"])

    assert timed_out["status"] == "failed_before_send"
    assert timed_out["error_code"] == "tab_creation_unconfirmed"
    assert "no prompt submission was attempted" in timed_out["error"]


def test_background_tab_request_survives_until_next_30_second_extension_poll(monkeypatch):
    broker = default_browser_bridge.JobBroker()
    monotonic_now = {"value": 100.0}
    monkeypatch.setattr(default_browser_bridge.time, "monotonic", lambda: monotonic_now["value"])
    queued = broker.request_tab(timeline_number=23)

    # The user can press the DOpus button immediately after an extension alarm.
    # The next alarm arrives 30 seconds later, so the queued request must still
    # be available then instead of expiring before the extension ever sees it.
    monotonic_now["value"] += 30.0
    requests = broker.pending_tab_requests(extension_version="1.4.3")

    assert requests == [
        {
            "request_id": queued["request_id"],
            "timeline_number": 23,
            "extension_version": "1.4.3",
        }
    ]
    assert broker.read_tab_request(queued["request_id"])["status"] == "creating_tab"


def test_bridge_health_uses_fresh_extension_and_chatgpt_page_observations(monkeypatch):
    broker = default_browser_bridge.JobBroker()
    monotonic_now = {"value": 100.0}
    monkeypatch.setattr(default_browser_bridge.time, "monotonic", lambda: monotonic_now["value"])

    broker.pending_for_extension(extension_version="1.2.0")
    worker_health = broker.health()
    assert worker_health["extension_connected"] is True
    assert worker_health["default_chatgpt_tab_ready"] is False
    assert worker_health["extension_last_seen_at"]
    assert worker_health["checked_at"]
    assert worker_health["pending_poll_count"] == 1
    assert worker_health["last_pending_job_count"] == 0
    assert worker_health["last_pending_poll_at"]
    assert worker_health["extension_version"] == "1.2.0"

    broker.poll({
        "origin": "https://chatgpt.com",
        "has_composer": True,
        "composer_empty": True,
    })
    page_health = broker.health()
    assert page_health["default_chatgpt_tab_ready"] is True
    assert page_health["composer_empty"] is True
    assert page_health["chatgpt_page_last_seen_at"]

    monotonic_now["value"] += default_browser_bridge.CHATGPT_PAGE_STATUS_TTL_SECONDS + 1
    stale_page_health = broker.health()
    assert stale_page_health["extension_connected"] is True
    assert stale_page_health["default_chatgpt_tab_ready"] is False
    assert stale_page_health["composer_empty"] is False


def test_job_broker_offers_independent_jobs_without_calling_them_dispatched():
    broker = default_browser_bridge.JobBroker()
    first = broker.submit(timeline_number=22, message="prompt for 22")
    second = broker.submit(timeline_number=23, message="prompt for 23")
    offered = broker.pending_for_extension()["jobs"]

    assert {job["job_id"] for job in offered} == {first["job_id"], second["job_id"]}
    assert broker.read_job(first["job_id"])["status"] == "creating_tab"
    assert broker.read_job(second["job_id"])["status"] == "creating_tab"
    assert broker.progress({"job_id": first["job_id"], "event": "tab_created"})["status"] == "offered"
    assert broker.progress({"job_id": second["job_id"], "event": "tab_created"})["status"] == "offered"
    assert broker.read_job(first["job_id"])["status"] == "offered"
    assert broker.read_job(second["job_id"])["status"] == "offered"
    assert broker.pending_for_extension()["jobs"] == []

    first_page = broker.poll({
        "job_id": first["job_id"],
        "origin": "https://chatgpt.com",
        "has_composer": True,
        "composer_empty": True,
    })
    second_page = broker.poll({
        "job_id": second["job_id"],
        "origin": "https://chatgpt.com",
        "has_composer": True,
        "composer_empty": True,
    })

    assert first_page["job"]["message"] == "prompt for 22"
    assert second_page["job"]["message"] == "prompt for 23"
    assert broker.read_job(first["job_id"])["status"] == "offered"


def test_job_broker_marks_submitted_only_after_browser_confirmation():
    broker = default_browser_bridge.JobBroker()
    queued = broker.submit(timeline_number=23, message="private raw link")
    broker.pending_for_extension()
    assert broker.read_job(queued["job_id"])["status"] == "creating_tab"
    created = broker.progress({"job_id": queued["job_id"], "event": "tab_created"})
    assert created["status"] == "offered"
    assert broker.read_job(queued["job_id"])["tab_created_at"]
    assert broker.read_job(queued["job_id"])["status"] == "offered"
    accepted = broker.progress({"job_id": queued["job_id"], "event": "handoff_started"})
    assert accepted["status"] == "accepted"
    attempted = broker.progress({"job_id": queued["job_id"], "event": "prompt_submit_attempted"})
    assert attempted["status"] == "submitting"
    assert broker.read_job(queued["job_id"])["status"] == "submitting"
    submitted = broker.progress({"job_id": queued["job_id"], "event": "prompt_submitted"})
    result = broker.read_job(queued["job_id"])

    assert submitted["status"] == "submitted"
    assert result["status"] == "submitted"
    assert result["submitted_at"]
    assert "message" not in result
    assert "answer" not in result


def test_default_browser_http_handoff_reaches_submitted_without_waiting_for_answer(tmp_path: Path, monkeypatch):
    diagnostics_path = tmp_path / "bridge" / "diagnostics.jsonl"
    broker = default_browser_bridge.JobBroker()
    monkeypatch.setattr(default_browser_bridge, "BROKER", broker)
    monkeypatch.setattr(
        default_browser_bridge,
        "DIAGNOSTICS",
        default_browser_bridge.DiagnosticStore(diagnostics_path),
    )
    server = default_browser_bridge.LoopbackHTTPServer(
        ("127.0.0.1", 0), default_browser_bridge.BridgeRequestHandler
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    extension_origin = "chrome-extension://" + "a" * 32
    runner_result: list[dict[str, object]] = []
    runner_error: list[BaseException] = []
    observed_statuses: list[tuple[str, str]] = []

    def run_runner() -> None:
        try:
            runner_result.append(
                bridge.send_to_default_browser_chatgpt(
                    base_url=base_url,
                    timeline_number=22,
                    raw_links=[RAW_LINK],
                    timeout_seconds=5,
                    status_observer=lambda snapshot: observed_statuses.append(
                        ("tab" if snapshot.get("tab_request_id") else "job", str(snapshot["status"]))
                    ),
                )
            )
        except BaseException as exc:  # keep the worker failure visible to the test thread
            runner_error.append(exc)

    def extension_get(path: str) -> dict[str, object]:
        request = Request(base_url + path, headers={"Origin": extension_origin})
        with urlopen(request, timeout=2) as response:
            return json.loads(response.read().decode("utf-8"))

    def extension_post(path: str, payload: dict[str, object]) -> dict[str, object]:
        request = Request(
            base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": extension_origin},
            method="POST",
        )
        with urlopen(request, timeout=2) as response:
            return json.loads(response.read().decode("utf-8"))

    worker = threading.Thread(target=run_runner, daemon=True)
    try:
        worker.start()
        deadline = time.monotonic() + 2
        pending: dict[str, object] = {"jobs": [], "tab_requests": []}
        while time.monotonic() < deadline:
            pending = extension_get("/extension/pending?extension_version=1.4.3")
            if pending.get("tab_requests"):
                break
            time.sleep(0.02)
        tab_requests = pending.get("tab_requests") or []
        assert len(tab_requests) == 1
        assert pending.get("jobs") == []
        tab_request_id = str(tab_requests[0]["request_id"])
        created_tab = extension_post(
            "/extension/tab-progress",
            {
                "request_id": tab_request_id,
                "event": "tab_created",
                "extension_version": "1.4.3",
            },
        )
        assert created_tab == {"request_id": tab_request_id, "accepted": True, "status": "tab_created"}
        assert extension_get(f"/tabs/prepare/{tab_request_id}")["extension_version"] == "1.4.3"
        assert extension_get("/extension/pending?extension_version=1.4.3")["jobs"] == []
        page_ready = extension_post(
            "/extension/tab-progress",
            {
                "request_id": tab_request_id,
                "event": "page_ready",
                "has_composer": True,
                "composer_empty": True,
                "extension_version": "1.4.3",
            },
        )
        assert page_ready == {"request_id": tab_request_id, "accepted": True, "status": "ready"}
        assert extension_get(f"/tabs/prepare/{tab_request_id}")["status"] == "ready"

        deadline = time.monotonic() + 2
        pending = {"jobs": [], "tab_requests": []}
        while time.monotonic() < deadline:
            pending = extension_get("/extension/pending?extension_version=1.4.3")
            if pending.get("jobs"):
                break
            time.sleep(0.02)
        jobs = pending.get("jobs") or []
        assert len(jobs) == 1
        assert jobs[0]["prepared_tab_request_id"] == tab_request_id
        job_id = str(jobs[0]["job_id"])
        created = extension_post(
            "/extension/progress", {"job_id": job_id, "event": "tab_created"}
        )
        assert created["status"] == "offered"
        extension_health = default_browser_bridge.BROKER.health()
        assert extension_health["pending_poll_count"] >= 1
        assert extension_health["last_pending_job_count"] == 1
        assert extension_health["extension_version"] == "1.4.3"

        accepted = extension_post(
            "/extension/next",
            {
                "job_id": job_id,
                "origin": "https://chatgpt.com",
                "has_composer": True,
                "composer_empty": True,
            },
        )
        assert accepted["job"]["message"].find(RAW_LINK) >= 0
        assert extension_post(
            "/extension/progress", {"job_id": job_id, "event": "handoff_started"}
        )["status"] == "accepted"
        assert extension_post(
            "/extension/progress", {"job_id": job_id, "event": "prompt_submit_attempted"}
        )["status"] == "submitting"
        unknown = extension_post(
            "/extension/progress",
            {
                "job_id": job_id,
                "event": "unknown_or_failed",
                "error_code": "chatgpt_submit_unconfirmed",
            },
        )
        assert unknown["status"] == "unknown_or_failed"
        late_confirmation_deadline = time.monotonic() + 2
        while time.monotonic() < late_confirmation_deadline and ("job", "unknown_or_failed") not in observed_statuses:
            time.sleep(0.01)
        assert ("job", "unknown_or_failed") in observed_statuses
        assert extension_post(
            "/extension/progress",
            {
                "job_id": job_id,
                "event": "chatgpt_api_response",
                "submission_proof": "chatgpt_api_2xx",
                "http_status": 200,
                "extension_version": "1.4.3",
            },
        )["status"] == "submitted"

        worker.join(timeout=3)
        assert not worker.is_alive()
        assert not runner_error
        assert runner_result[0]["status"] == "submitted"
        assert runner_result[0]["job_id"] == job_id
        assert runner_result[0]["submission_proof"] == "chatgpt_api_2xx"
        assert runner_result[0]["http_status"] == 200
        assert "answer" not in runner_result[0]
        assert observed_statuses.index(("tab", "ready")) < observed_statuses.index(("job", "queued"))
        assert observed_statuses[-1] == ("job", "submitted")
        assert any(event["event"] == "extension_pending_polled" for event in default_browser_bridge.DIAGNOSTICS.recent())

        readback = extension_get("/diagnostics?limit=100")
        events = [entry["event"] for entry in readback["events"]]
        assert "background_tab_created" in events
        assert "chatgpt_tab_page_ready" in events
        assert "background_tab_attached" in events
        assert events.index("background_tab_created") < events.index("chatgpt_tab_page_ready")
        assert events.index("chatgpt_tab_page_ready") < events.index("background_tab_attached")
        assert all(
            entry.get("extension_version") == "1.4.3"
            for entry in readback["events"]
            if entry["event"] in {"background_tab_created", "chatgpt_tab_page_ready", "background_tab_attached"}
        )
        assert events[-4:] == [
            "handoff_started",
            "prompt_submit_attempted",
            "handoff_failed",
            "chatgpt_api_response",
        ]
        serialized_events = diagnostics_path.read_text(encoding="utf-8")
        assert RAW_LINK not in serialized_events
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)


def test_default_browser_handoff_fails_fast_when_extension_never_polls(tmp_path: Path, monkeypatch):
    diagnostics_path = tmp_path / "bridge" / "diagnostics.jsonl"
    monkeypatch.setattr(default_browser_bridge, "BROKER", default_browser_bridge.JobBroker())
    monkeypatch.setattr(
        default_browser_bridge,
        "DIAGNOSTICS",
        default_browser_bridge.DiagnosticStore(diagnostics_path),
    )
    monkeypatch.setattr(bridge, "EXTENSION_DISPATCH_TIMEOUT_SECONDS", 0.05)
    server = default_browser_bridge.LoopbackHTTPServer(
        ("127.0.0.1", 0), default_browser_bridge.BridgeRequestHandler
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"

    try:
        with pytest.raises(bridge.ChatGPTWebBridgeError) as raised:
            bridge.send_to_default_browser_chatgpt(
                base_url=base_url,
                timeline_number=23,
                raw_links=[RAW_LINK],
                timeout_seconds=2,
            )
        assert raised.value.status == "failed_before_send"
        assert not raised.value.job_id
        assert raised.value.tab_request_id
        request = default_browser_bridge.BROKER.read_tab_request(raised.value.tab_request_id)
        assert request["status"] == "failed_before_send"
        assert request["error_code"] == "handoff_timeout"
        assert "no prompt was sent" in request["error"]
        assert default_browser_bridge.BROKER.health()["pending_jobs"] == 0
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)


def test_job_timeout_preserves_unknown_after_prompt_submission_attempt():
    broker = default_browser_bridge.JobBroker()
    queued = broker.submit(timeline_number=23, message="private raw link")
    broker.pending_for_extension()
    broker.progress({"job_id": queued["job_id"], "event": "tab_created"})
    broker.progress({"job_id": queued["job_id"], "event": "handoff_started"})
    broker.progress({"job_id": queued["job_id"], "event": "prompt_submit_attempted"})

    result = broker.timeout_job(queued["job_id"])

    assert result["status"] == "unknown_or_failed"
    assert broker.read_job(queued["job_id"])["error_code"] == "handoff_timeout"


def test_api_success_receipt_upgrades_late_unknown_without_resubmitting():
    broker = default_browser_bridge.JobBroker()
    queued = broker.submit(timeline_number=23, message="private raw link")
    broker.pending_for_extension()
    broker.progress({"job_id": queued["job_id"], "event": "tab_created"})
    broker.progress({"job_id": queued["job_id"], "event": "handoff_started"})
    broker.progress({"job_id": queued["job_id"], "event": "prompt_submit_attempted"})
    assert broker.timeout_job(queued["job_id"])["status"] == "unknown_or_failed"

    result = broker.progress(
        {
            "job_id": queued["job_id"],
            "event": "chatgpt_api_response",
            "submission_proof": "chatgpt_api_2xx",
            "http_status": 200,
        }
    )

    assert result["accepted"] is True
    assert result["status"] == "submitted"
    saved = broker.read_job(queued["job_id"])
    assert saved["submission_proof"] == "chatgpt_api_2xx"
    assert saved["http_status"] == 200
    assert broker.health()["pending_jobs"] == 0


def test_chatgpt_api_rejection_is_terminal_and_keeps_http_status():
    broker = default_browser_bridge.JobBroker()
    queued = broker.submit(timeline_number=23, message="private raw link")
    broker.pending_for_extension()
    broker.progress({"job_id": queued["job_id"], "event": "tab_created"})
    broker.progress({"job_id": queued["job_id"], "event": "handoff_started"})
    broker.progress({"job_id": queued["job_id"], "event": "prompt_submit_attempted"})

    result = broker.progress(
        {
            "job_id": queued["job_id"],
            "event": "chatgpt_api_response",
            "submission_proof": "chatgpt_api_rejection",
            "http_status": 429,
        }
    )

    assert result["accepted"] is True
    assert result["status"] == "rejected_by_server"
    saved = broker.read_job(queued["job_id"])
    assert saved["http_status"] == 429
    assert saved["error_code"] == "chatgpt_http_error"


def test_chatgpt_request_observation_diagnostic_is_allowlisted_and_content_free(tmp_path: Path):
    diagnostics_path = tmp_path / "bridge" / "diagnostics.jsonl"
    diagnostics = default_browser_bridge.DiagnosticStore(diagnostics_path)
    event = diagnostics.record(
        {
            "event": "chatgpt_api_request_started",
            "stage": "submit_prompt",
            "outcome": "started",
            "timeline_number": 23,
            "job_id": "job_123",
            "extension_version": "1.4.3",
            "request_observed": True,
        }
    )

    assert event["request_observed"] is True
    assert event["extension_version"] == "1.4.3"
    assert "message" not in event and "url" not in event
    assert "private raw link" not in diagnostics_path.read_text(encoding="utf-8")


def test_extension_observes_exact_chatgpt_request_id_without_intercepting_or_reading_body():
    repo_root = Path(timeline_sop.__file__).resolve().parents[1]
    extension_root = repo_root / "scripts" / "chatgpt_default_browser_extension"
    manifest = json.loads((extension_root / "manifest.json").read_text(encoding="utf-8"))
    background = (extension_root / "background.js").read_text(encoding="utf-8")

    assert "webRequest" in manifest["permissions"]
    assert "webRequestBlocking" not in manifest["permissions"]
    assert "requestBody" not in background
    assert "onBeforeRequest.addListener" in background
    assert "onHeadersReceived.addListener" in background
    assert "item?.request_id === details.requestId" in background
    assert "await trackingWrite" in background
    assert "requestTrackingWrites.set(requestId, tracking)" in background
    assert "response.body" not in background
    assert "request_ids: []" in background


def test_inspect_run_stops_polling_terminally_ambiguous_gpt_without_resending(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "run-23"
    (run_root / "biliup_imports").mkdir(parents=True)
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    (run_root / "run_manifest.json").write_text(
        json.dumps({"run_id": "run-23", "timeline_number": 23}), encoding="utf-8"
    )
    (run_root / "timeline_sop_state.json").write_text(
        json.dumps(
            {
                "run_id": "run-23",
                "timeline_number": 23,
                "terminal": "partial",
                "elapsed_seconds": 12,
                "lanes": {"asr": {"state": "completed", "next_action": "keep receipt"}},
                "independent_lines": {"resolve_to_biliup": {"state": "completed"}},
            }
        ),
        encoding="utf-8",
    )
    (run_root / "chatgpt_send_receipt.json").write_text(
        json.dumps(
            {
                "status": "unknown_or_failed",
                "job_id": "job-23",
                "finished_at": "2026-10-11T18:01:00+08:00",
                "automatic_retry": False,
                "raw_links": [RAW_LINK],
                "prompt_path": "private prompt body must not appear",
            }
        ),
        encoding="utf-8",
    )
    (run_root / "gpt_handoff_state.json").write_text(
        json.dumps({"chatgpt_state": "unknown_or_failed", "chatgpt_started_at": "2026-10-11T18:00:00+08:00"}),
        encoding="utf-8",
    )
    (run_root / "github_publish_receipt.json").write_text(
        json.dumps({"pushed": True, "raw_links": [RAW_LINK]}), encoding="utf-8"
    )
    import_path = run_root / "biliup_imports" / f"{VIDEO_ID}.json"
    import_path.write_text(json.dumps({"video_id": VIDEO_ID, "status": "completed", "bvid": "BV123"}), encoding="utf-8")

    before = {path.relative_to(run_root).as_posix(): path.read_bytes() for path in run_root.rglob("*") if path.is_file()}
    summary = timeline_sop.inspect_timeline_run(run_root)
    after = {path.relative_to(run_root).as_posix(): path.read_bytes() for path in run_root.rglob("*") if path.is_file()}

    assert before == after
    assert summary["timeline_number"] == 23
    assert summary["lanes"]["resolve_to_biliup"]["state"] == "completed"
    assert summary["gpt_send_receipt"]["status"] == "unknown_or_failed"
    assert summary["gpt_resume_allowed"] is False
    assert "terminally ambiguous" in summary["next_action"]["gpt"]
    assert "stop polling" in summary["next_action"]["gpt"]
    assert "do not resend" in summary["next_action"]["gpt"]
    serialized = json.dumps(summary)
    assert RAW_LINK not in serialized
    assert "private prompt body" not in serialized


def test_inspect_run_polls_exact_job_only_while_confirmation_window_is_open(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "run-live-job"
    run_root.mkdir(parents=True)
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    (run_root / "run_manifest.json").write_text(
        json.dumps({"run_id": "run-live-job", "timeline_number": 23}), encoding="utf-8"
    )
    (run_root / "timeline_sop_state.json").write_text(
        json.dumps({"run_id": "run-live-job", "terminal": "partial"}), encoding="utf-8"
    )
    (run_root / "chatgpt_send_receipt.json").write_text(
        json.dumps({"status": "unknown_or_failed", "job_id": "job-live"}), encoding="utf-8"
    )

    summary = timeline_sop.inspect_timeline_run(run_root)

    assert summary["gpt_resume_allowed"] is False
    assert "poll only its exact job ID" in summary["next_action"]["gpt"]
    assert "do not create a replacement job" in summary["next_action"]["gpt"]


@pytest.mark.parametrize(
    ("receipt", "expected_action"),
    [
        (
            {"status": "sending", "job_id": "job-expired", "started_at": "2020-01-01T00:00:00+00:00"},
            "confirmation window has expired",
        ),
        ({"status": "unknown_or_failed"}, "has no exact job ID"),
    ],
)
def test_inspect_run_does_not_recommend_polling_without_a_live_job_window_or_exact_id(
    tmp_path: Path, monkeypatch, receipt: dict[str, str], expected_action: str
):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "run-no-safe-poll"
    run_root.mkdir(parents=True)
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    (run_root / "run_manifest.json").write_text(
        json.dumps({"run_id": "run-no-safe-poll", "timeline_number": 23}), encoding="utf-8"
    )
    (run_root / "timeline_sop_state.json").write_text(
        json.dumps({"run_id": "run-no-safe-poll", "terminal": "partial"}), encoding="utf-8"
    )
    (run_root / "chatgpt_send_receipt.json").write_text(json.dumps(receipt), encoding="utf-8")

    summary = timeline_sop.inspect_timeline_run(run_root)

    assert summary["gpt_resume_allowed"] is False
    assert expected_action in summary["next_action"]["gpt"]
    assert "do not resend" in summary["next_action"]["gpt"] or "do not retry" in summary["next_action"]["gpt"]


def test_inspect_run_allows_gpt_resume_after_publish_failure_before_any_send(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "timeline-27"
    run_root.mkdir(parents=True)
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    (run_root / "run_manifest.json").write_text(
        json.dumps({"run_id": "timeline-27", "timeline_number": 27}), encoding="utf-8"
    )
    (run_root / "timeline_sop_state.json").write_text(
        json.dumps(
            {
                "run_id": "timeline-27",
                "timeline_number": 27,
                "terminal": "partial",
                "lanes": {"private_publish_and_web_gpt": {"state": "failed"}},
            }
        ),
        encoding="utf-8",
    )
    (run_root / "gpt_handoff_state.json").write_text(
        json.dumps({"github_state": "failed", "chatgpt_state": "waiting"}), encoding="utf-8"
    )
    (run_root / "github_publish_receipt.json").write_text(
        json.dumps({"published": 0, "pushed": False, "reason": "optional comment JSON missing"}),
        encoding="utf-8",
    )
    asr_log = run_root / "asr-terminal.log"
    asr_log.write_text(
        json.dumps({"workflow_finished_at": "2026-10-11T18:28:31.546+08:00", "merged_markdown_prompts": ["prompt.md"]}),
        encoding="utf-8",
    )
    (run_root / "asr_log_receipt.json").write_text(json.dumps({"path": str(asr_log)}), encoding="utf-8")

    summary = timeline_sop.inspect_timeline_run(run_root)

    assert summary["gpt_send_receipt"] is None
    assert summary["gpt_resume_allowed"] is True
    assert "safe to send the same complete prompt" in summary["next_action"]["gpt"]


def test_inspect_run_rejects_paths_outside_timeline_run_root(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)

    with pytest.raises(ValueError, match="must be inside"):
        timeline_sop.inspect_timeline_run(outside)


def test_default_browser_diagnostics_are_persistent_and_reject_prompt_or_url_fields(tmp_path: Path):
    diagnostics_path = tmp_path / "bridge" / "diagnostics.jsonl"
    diagnostics = default_browser_bridge.DiagnosticStore(diagnostics_path)
    event = diagnostics.record(
        {
            "event": "page_probe",
            "stage": "page",
            "outcome": "not_ready",
            "page_host": "chatgpt.com",
            "visible": True,
            "has_composer": False,
            "composer_empty": False,
            "submission_proof": "user_message_match",
            "user_message_count_before": 0,
            "user_message_count_after": 1,
            "conversation_turn_count_before": 0,
            "conversation_turn_count_after": 1,
            "composer_text_match": True,
            "expected_text_length": 12000,
            "composer_text_length": 12000,
            "send_button_present": True,
            "send_button_enabled": True,
            "message_match": True,
            "route_changed": True,
            "stop_control_present": False,
        }
    )

    assert event["event"] == "page_probe"
    assert event["page_host"] == "chatgpt.com"
    assert event["submission_proof"] == "user_message_match"
    assert event["user_message_count_after"] == 1
    assert event["composer_text_match"] is True
    assert event["expected_text_length"] == 12000
    assert event["composer_text_length"] == 12000
    assert diagnostics.recent() == [event]
    persisted = diagnostics_path.read_text(encoding="utf-8")
    assert "prompt body" not in persisted
    assert "answer body" not in persisted
    assert "conversation URL" not in persisted

    with pytest.raises(default_browser_bridge.BridgeError, match="unsupported fields"):
        diagnostics.record(
            {
                "event": "page_probe",
                "stage": "page",
                "url": "https://chatgpt.com/c/private-conversation",
                "message": "prompt body",
                "answer": "answer body",
            }
        )


def test_default_browser_diagnostic_endpoint_accepts_only_extension_origin(tmp_path: Path, monkeypatch):
    diagnostics_path = tmp_path / "bridge" / "diagnostics.jsonl"
    monkeypatch.setattr(
        default_browser_bridge,
        "DIAGNOSTICS",
        default_browser_bridge.DiagnosticStore(diagnostics_path),
    )
    server = default_browser_bridge.LoopbackHTTPServer(("127.0.0.1", 0), default_browser_bridge.BridgeRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    extension_origin = "chrome-extension://" + "a" * 32
    try:
        request = Request(
            f"{base_url}/extension/diagnostic",
            data=json.dumps({"event": "content_script_loaded", "stage": "page", "outcome": "started"}).encode(),
            headers={"Content-Type": "application/json", "Origin": extension_origin},
            method="POST",
        )
        with urlopen(request, timeout=2) as response:
            accepted = json.loads(response.read().decode())
        with urlopen(f"{base_url}/diagnostics?limit=1", timeout=2) as response:
            readback = json.loads(response.read().decode())

        assert accepted["accepted"] is True
        assert readback["log_path"] == str(diagnostics_path)
        assert [event["event"] for event in readback["events"]] == ["content_script_loaded"]

        rejected = Request(
            f"{base_url}/extension/diagnostic",
            data=json.dumps({"event": "page_probe", "stage": "page"}).encode(),
            headers={"Content-Type": "application/json", "Origin": "https://chatgpt.com"},
            method="POST",
        )
        with pytest.raises(HTTPError) as error:
            urlopen(rejected, timeout=2)
        assert error.value.code == 403
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_default_browser_pending_poll_accepts_vivaldi_extension_origin_serialization(tmp_path: Path, monkeypatch):
    diagnostics_path = tmp_path / "bridge" / "diagnostics.jsonl"
    monkeypatch.setattr(
        default_browser_bridge,
        "DIAGNOSTICS",
        default_browser_bridge.DiagnosticStore(diagnostics_path),
    )
    broker = default_browser_bridge.JobBroker()
    monkeypatch.setattr(default_browser_bridge, "BROKER", broker)
    queued = broker.submit(timeline_number=23, message="test message")
    server = default_browser_bridge.LoopbackHTTPServer(("127.0.0.1", 0), default_browser_bridge.BridgeRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    extension_id = "iinnehdecckbfdphjbcimfmncefmlfoh"
    try:
        for index, suffix in enumerate(("", "/")):
            origin = f"chrome-extension://{extension_id}{suffix}"
            request = Request(
                f"{base_url}/extension/pending?extension_version=1.4.0",
                headers={"Accept": "application/json", "Origin": origin},
            )
            with urlopen(request, timeout=2) as response:
                result = json.loads(response.read().decode())
                assert response.headers.get("Access-Control-Allow-Origin") == origin
            expected_jobs = [{"job_id": queued["job_id"], "timeline_number": 23}] if index == 0 else []
            assert result == {"jobs": expected_jobs}

        health = default_browser_bridge.BROKER.health()
        diagnostics = default_browser_bridge.DIAGNOSTICS.recent()
        assert health["pending_poll_count"] == 2
        assert health["last_pending_job_count"] == 0
        assert health["extension_version"] == "1.4.0"
        assert [event["origin_shape"] for event in diagnostics] == ["extension", "extension_trailing_slash"]
        assert [event["event"] for event in diagnostics] == ["extension_pending_polled", "extension_pending_polled"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_default_browser_pending_poll_accepts_originless_extension_fetch_metadata(tmp_path: Path, monkeypatch):
    diagnostics_path = tmp_path / "bridge" / "diagnostics.jsonl"
    monkeypatch.setattr(
        default_browser_bridge,
        "DIAGNOSTICS",
        default_browser_bridge.DiagnosticStore(diagnostics_path),
    )
    monkeypatch.setattr(default_browser_bridge, "BROKER", default_browser_bridge.JobBroker())
    server = default_browser_bridge.LoopbackHTTPServer(("127.0.0.1", 0), default_browser_bridge.BridgeRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        extension_request = Request(
            f"{base_url}/extension/pending",
            headers={
                "Accept": "application/json",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-Dest": "empty",
            },
        )
        with urlopen(extension_request, timeout=2) as response:
            assert json.loads(response.read().decode()) == {"jobs": []}

        rejected_page_request = Request(
            f"{base_url}/extension/pending",
            headers={
                "Accept": "application/json",
                "Origin": "https://example.com",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-Dest": "empty",
            },
        )
        with pytest.raises(HTTPError) as error:
            urlopen(rejected_page_request, timeout=2)
        assert error.value.code == 403

        rejected_navigation_request = Request(
            f"{base_url}/extension/pending",
            headers={"Accept": "application/json", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "empty"},
        )
        with pytest.raises(HTTPError) as error:
            urlopen(rejected_navigation_request, timeout=2)
        assert error.value.code == 403

        events = default_browser_bridge.DIAGNOSTICS.recent()
        assert events[-2]["origin_shape"] == "other"
        assert events[-2]["fetch_mode"] == "cors"
        assert events[-2]["fetch_site"] == "cross-site"
        assert events[-2]["fetch_destination"] == "empty"
        assert events[-1]["origin_shape"] == "missing"
        assert events[-1]["fetch_mode"] == "no-cors"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_default_browser_extension_uses_background_tabs_and_submission_receipts():
    extension_root = Path(bridge.__file__).resolve().parent / "chatgpt_default_browser_extension"
    manifest = json.loads((extension_root / "manifest.json").read_text(encoding="utf-8"))
    background = (extension_root / "background.js").read_text(encoding="utf-8")
    content = (extension_root / "content.js").read_text(encoding="utf-8")

    assert set(manifest["host_permissions"]) == {
        "http://127.0.0.1:18765/*",
        "https://chatgpt.com/*",
    }
    assert manifest["content_scripts"][0]["matches"] == ["https://chatgpt.com/*"]
    assert manifest["content_scripts"][0]["js"] == ["answer_capture.js", "content.js"]
    assert manifest["version"] == "1.5.3"
    assert set(manifest["permissions"]) == {"alarms", "storage", "tabs", "webRequest"}
    assert "cookies" not in background.lower()
    assert "composerText(composer)" in content
    assert '"composer_fill_checked"' in content
    assert "normalizeVisibleText(composerText(current)) !== expectedText" in content
    assert 'button.getAttribute("aria-disabled") !== "true"' in content
    assert '"composer_text_mismatch"' in content
    assert "unsent draft" in content
    assert 'chrome.tabs.create({ url: "about:blank", active: false })' in background
    assert 'chrome.tabs.update(tab.id, { url: CHATGPT_URL, active: false })' in background
    assert 'document.visibilityState !== "visible"' not in content
    assert '"/extension/diagnostic"' in background
    assert '"prompt_submitted"' in content
    assert "waitForAnswer" not in content
    assert "waitForSubmitted" in content
    assert "function submissionEvidence(expectedMessage, baseline)" in content
    assert "normalizeVisibleText(node.innerText || node.textContent).includes(expected)" in content
    assert "submission_proof: evidence.proof" in content
    assert "user_message_count_after" in content
    assert "const deadline = Date.now() + 20_000;" in content
    assert "composerText(activeComposer)" in content
    assert "origin: location.origin" in content


def test_gpt_handoff_publishes_merged_prompt_as_path_then_queues_browser_job(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "Timeline23"
    run_root.mkdir()
    source_prompt = run_root / "source-prompt.md"
    source_prompt.write_text("source prompt", encoding="utf-8")
    merged_prompt = run_root / "网页版GPT大搜歌提示词_V3.md"
    merged_prompt.write_text(
        "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
        "## V3 命名上下文未匹配\n",
        encoding="utf-8",
    )
    published_args: list[tuple[object, list[Path]]] = []
    sent: list[dict[str, object]] = []
    prepared_tabs: list[dict[str, object]] = []

    import app.cli
    import scripts.publish_prompts_github as publish_module

    monkeypatch.setattr(app.cli, "_build_edl_timeline_text", lambda *_args: "timeline evidence")

    naming_prompt = (
        "待命名稿件：\n"
        f"1. video_id: {VIDEO_ID}\n"
        "原标题：Original title\n"
        "APP 模板：${template_title} ${translated_title}\n"
        "变量已展开的完整标题骨架：群友推荐 <translated_title>\n"
    )
    monkeypatch.setattr(
        app.cli,
        "_build_biliup_v3_context",
        lambda *_args, **_kwargs: {
            "items": [{
                "video_id": VIDEO_ID,
                "original_title": "Original title",
                "app_template": "${template_title} ${translated_title}",
                "resolved_title_skeleton": "群友推荐 <translated_title>",
            }],
            "naming_prompt": naming_prompt,
        "context_errors": [],
        },
    )

    def merge_prompt(_sources, *, output, timeline_text, biliup_context):
        assert timeline_text == "timeline evidence"
        assert biliup_context["items"][0]["video_id"] == VIDEO_ID
        Path(output).write_text(
            "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
            "## 本机 Biliup V3 命名上下文\n"
            + biliup_context["naming_prompt"]
            + "\n## 输入文件\n",
            encoding="utf-8",
        )
        return {"output": str(Path(output))}

    monkeypatch.setattr(app.cli, "_merge_gpt_prompt", merge_prompt)

    def publish(merged, prompts, batch_label, **_kwargs):
        assert prepared_tabs and prepared_tabs[0]["status"] == "ready"
        assert isinstance(merged, Path)
        assert merged.is_file()
        assert batch_label == run_root.name
        published_args.append((merged, prompts))
        return {"pushed": True, "raw_links": [RAW_LINK], "target": str(tmp_path / "private-archive")}

    monkeypatch.setattr(publish_module, "publish", publish)
    monkeypatch.setattr(
        bridge,
        "load_bridge_settings",
        lambda _root: {"base_url": "http://127.0.0.1:18765", "project_id": ""},
    )
    monkeypatch.setattr(
        bridge,
        "ensure_default_browser_bridge",
        lambda **_kwargs: {
            "started_by_this_call": False,
            "health": {
                "extension_connected": True,
                "extension_version": json.loads(
                    bridge.DEFAULT_BROWSER_EXTENSION_MANIFEST.read_text(encoding="utf-8")
                )["version"],
            },
        },
    )

    def prepare_tab(**kwargs):
        assert kwargs["timeline_number"] == 23
        result = {
            "request_id": "tab-request-23",
            "timeline_number": 23,
            "status": "ready",
            "tab_created_at": "2026-10-11T18:29:49+08:00",
            "page_ready_at": "2026-10-11T18:29:50+08:00",
            "extension_version": "1.4.1",
        }
        prepared_tabs.append(result)
        kwargs["status_observer"]({**result, "observed_at": result["page_ready_at"]})
        return result

    monkeypatch.setattr(bridge, "prepare_background_chatgpt_tab", prepare_tab)

    def send(**kwargs):
        sent.append(kwargs)
        kwargs["status_observer"]({"status": "submitted", "job_id": "test-job-23"})
        return {
            "status": "submitted",
            "job_id": "test-job-23",
            "submitted_at": "2026-10-11T18:30:00+08:00",
            "sent_link_count": 1,
        }

    monkeypatch.setattr(bridge, "send_to_default_browser_chatgpt", send)

    result = timeline_sop._prepare_publish_and_send(
        timeline_number=23,
        run_root=run_root,
        sources=[{"video_id": VIDEO_ID}],
        asr_summary={
            "results": [{"web_search_prompt_files": [str(source_prompt)]}],
            "merged_markdown_prompts": [str(merged_prompt)],
        },
        state_path=run_root / "gpt_handoff_state.json",
        local_config_root=tmp_path,
        run_started=datetime(2026, 10, 11, tzinfo=timezone.utc),
    )

    assert result["status"] == "submitted"
    assert published_args == [(merged_prompt, [source_prompt])]
    assert sent[0]["timeline_number"] == 23
    assert sent[0]["raw_links"] == [RAW_LINK]
    assert sent[0]["prepared_tab_request_id"] == "tab-request-23"
    receipt = json.loads((run_root / "chatgpt_send_receipt.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "submitted"
    assert receipt["prompt_path"] == str(merged_prompt)
    assert receipt["answer_waited"] is False
    assert receipt["extension_version"] == "1.4.1"
    tab_receipt = json.loads((run_root / "chatgpt_tab_prepare_receipt.json").read_text(encoding="utf-8"))
    assert tab_receipt["status"] == "ready"
    assert tab_receipt["extension_version"] == "1.4.1"


def test_github_publish_exception_is_persisted_with_real_diagnostic(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "Timeline30"
    run_root.mkdir()
    source_prompt = run_root / "source-prompt.md"
    source_prompt.write_text("source prompt", encoding="utf-8")
    merged_prompt = run_root / "网页版GPT大搜歌提示词_V3.md"
    merged_prompt.write_text("complete V3 prompt", encoding="utf-8")

    import app.cli
    import scripts.chatgpt_web_bridge as bridge
    import scripts.publish_prompts_github as publish_module

    monkeypatch.setattr(app.cli, "_build_edl_timeline_text", lambda *_args: "timeline evidence")
    monkeypatch.setattr(timeline_sop, "_ensure_timeline_v3_prompt", lambda **_kwargs: merged_prompt)
    monkeypatch.setattr(
        bridge,
        "load_bridge_settings",
        lambda _root: {"base_url": "http://127.0.0.1:18765", "project_id": ""},
    )
    monkeypatch.setattr(
        bridge,
        "ensure_default_browser_bridge",
        lambda **_kwargs: {"started_by_this_call": False, "health": {"extension_version": "1.4.3"}},
    )
    monkeypatch.setattr(
        bridge,
        "prepare_background_chatgpt_tab",
        lambda **_kwargs: {
            "request_id": "tab-request-30",
            "timeline_number": 30,
            "status": "ready",
            "extension_version": "1.4.3",
        },
    )

    def raise_publish(*_args, **_kwargs):
        raise RuntimeError("push failed with a useful diagnostic")

    monkeypatch.setattr(publish_module, "publish", raise_publish)

    with pytest.raises(RuntimeError, match="push failed with a useful diagnostic"):
        timeline_sop._prepare_publish_and_send(
            timeline_number=30,
            run_root=run_root,
            sources=[{"video_id": VIDEO_ID}],
            asr_summary={"results": [{"web_search_prompt_files": [str(source_prompt)]}]},
            state_path=run_root / "gpt_handoff_state.json",
            local_config_root=tmp_path,
            run_started=datetime(2026, 10, 12, tzinfo=timezone.utc),
        )

    receipt = json.loads((run_root / "github_publish_receipt.json").read_text(encoding="utf-8"))
    assert receipt["pushed"] is False
    assert receipt["failed_stage"] == "publish_call_exception"
    assert receipt["exception_type"] == "RuntimeError"
    assert receipt["exception_message"] == "RuntimeError: push failed with a useful diagnostic"
    assert "raise_publish" in receipt["exception_traceback"]
    state = json.loads((run_root / "gpt_handoff_state.json").read_text(encoding="utf-8"))
    assert state["github_state"] == "failed"
    assert state["github_failure"]["exception_message"] == receipt["exception_message"]
    assert state["github_failure"]["exception_traceback"] == receipt["exception_traceback"]


def test_timeline_gpt_handoff_rebuilds_stale_prompt_with_complete_context_for_every_source(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "Timeline25"
    run_root.mkdir()
    source_prompt = run_root / "source-prompt.md"
    source_prompt.write_text("source prompt", encoding="utf-8")
    stale_prompt = run_root / "网页版GPT大搜歌提示词_V3.md"
    stale_prompt.write_text(
        "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
        "## V3 命名上下文未匹配\n",
        encoding="utf-8",
    )
    import app.cli

    context_calls = []
    merge_calls = []
    actual_merge_prompt = app.cli._merge_gpt_prompt

    def build_context(root, video_ids):
        context_calls.append((root, video_ids))
        item = {
            "video_id": VIDEO_ID,
            "original_title": "原始直播标题",
            "app_template": "${template_title} ${date} ${translated_title}",
            "resolved_title_skeleton": "群友推荐 2026-10-11 <translated_title>",
        }
        naming_prompt = (
            "待命名稿件：\n"
            f"1. video_id: {VIDEO_ID}\n"
            "原标题：原始直播标题\n"
            "APP 模板：${template_title} ${date} ${translated_title}\n"
            "变量已展开的完整标题骨架：群友推荐 2026-10-11 <translated_title>\n"
        )
        return {
            "items": [item],
            "naming_prompt": naming_prompt,
            "context_errors": [],
        }

    def merge_prompt(_sources, *, output, timeline_text, biliup_context):
        merge_calls.append(biliup_context)
        assert timeline_text == "timeline evidence"
        assert [item["video_id"] for item in biliup_context["items"]] == [VIDEO_ID]
        assert not biliup_context["context_errors"]
        return actual_merge_prompt(
            [str(source_prompt)],
            output=output,
            timeline_text=timeline_text,
            biliup_context=biliup_context,
        )

    monkeypatch.setattr(app.cli, "_build_edl_timeline_text", lambda *_args: "timeline evidence")
    monkeypatch.setattr(app.cli, "_build_biliup_v3_context", build_context)
    monkeypatch.setattr(app.cli, "_merge_gpt_prompt", merge_prompt)

    result = timeline_sop._ensure_timeline_v3_prompt(
        run_root=run_root,
        sources=[{"video_id": VIDEO_ID}],
        asr_summary={"merged_markdown_prompts": [str(stale_prompt)]},
        prompt_paths=[source_prompt],
        timeline_text="timeline evidence",
    )

    assert result.name == "网页版GPT大搜歌提示词_V3.md"
    assert context_calls == [(run_root, [VIDEO_ID])]
    assert len(merge_calls) == 1
    rebuilt_text = result.read_text(encoding="utf-8")
    assert VIDEO_ID in rebuilt_text
    assert "群友推荐 2026-10-11 <translated_title>" in rebuilt_text
    assert "V3 命名上下文未匹配" not in rebuilt_text
    context_receipt = json.loads((run_root / "biliup_v3_context.json").read_text(encoding="utf-8"))
    assert context_receipt["complete"] is True
    assert context_receipt["source_video_ids"] == [VIDEO_ID]


def test_timeline_v3_prompt_requires_context_for_every_source(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "Timeline30"
    run_root.mkdir()
    source_prompt = run_root / "source-prompt.md"
    source_prompt.write_text("source prompt", encoding="utf-8")
    import app.cli

    monkeypatch.setattr(
        app.cli,
        "_build_biliup_v3_context",
        lambda *_args, **_kwargs: {
            "items": [],
            "naming_prompt": "",
            "context_errors": [{"video_id": VIDEO_ID, "reason": "route lookup failed"}],
        },
    )
    monkeypatch.setattr(app.cli, "_build_edl_timeline_text", lambda *_args: "timeline evidence")
    monkeypatch.setattr(
        app.cli,
        "_merge_gpt_prompt",
        lambda *_args, **_kwargs: pytest.fail("incomplete naming context must not be published"),
    )

    with pytest.raises(RuntimeError, match="V3 命名上下文未覆盖全部来源"):
        timeline_sop._ensure_timeline_v3_prompt(
            run_root=run_root,
            sources=[{"video_id": VIDEO_ID}],
            asr_summary={},
            prompt_paths=[source_prompt],
            timeline_text="timeline evidence",
        )

    receipt = json.loads((run_root / "biliup_v3_context.json").read_text(encoding="utf-8"))
    assert receipt["complete"] is False
    assert receipt["missing_video_ids"] == [VIDEO_ID]


def test_timeline_v3_prompt_does_not_accept_an_id_from_a_non_context_list(
    tmp_path: Path, monkeypatch
):
    run_root = tmp_path / "Timeline30"
    run_root.mkdir()
    source_prompt = run_root / "source-prompt.md"
    source_prompt.write_text("source prompt", encoding="utf-8")
    first_id = "FirstVdo001"
    second_id = "SecondVdo01"
    title = "Same source title"
    template = "群友推荐 ${translated_title}"
    skeleton = "群友推荐 <translated_title>"
    naming_prompt = (
        "未匹配稿件清单：\n"
        f"1. video_id: {first_id}\n"
        "待命名稿件：\n"
        f"1. video_id: {second_id}\n"
        f"原标题：{title}\nAPP 模板：{template}\n"
        f"变量已展开的完整标题骨架：{skeleton}\n"
    )
    items = [
        {
            "video_id": video_id,
            "original_title": title,
            "app_template": template,
            "resolved_title_skeleton": skeleton,
        }
        for video_id in (first_id, second_id)
    ]

    import app.cli

    monkeypatch.setattr(
        app.cli,
        "_build_biliup_v3_context",
        lambda *_args, **_kwargs: {
            "items": items,
            "naming_prompt": naming_prompt,
            "context_errors": [],
        },
    )
    monkeypatch.setattr(app.cli, "_build_edl_timeline_text", lambda *_args: "timeline evidence")

    def write_merged(_sources, *, output, timeline_text, biliup_context):
        Path(output).write_text(
            "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
            "## 本机 Biliup V3 命名上下文\n"
            + biliup_context["naming_prompt"]
            + "\n## 输入文件\n",
            encoding="utf-8",
        )
        return {"output": str(Path(output))}

    monkeypatch.setattr(app.cli, "_merge_gpt_prompt", write_merged)

    with pytest.raises(RuntimeError, match="没有保留每个来源"):
        timeline_sop._ensure_timeline_v3_prompt(
            run_root=run_root,
            sources=[{"video_id": first_id}, {"video_id": second_id}],
            asr_summary={},
            prompt_paths=[source_prompt],
            timeline_text="timeline evidence",
        )


def test_missing_ready_background_tab_fails_before_publishing_private_prompt(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "Timeline23"
    run_root.mkdir()
    source_prompt = run_root / "source-prompt.md"
    source_prompt.write_text("source prompt", encoding="utf-8")
    publish_calls: list[Path] = []

    import app.cli
    import scripts.publish_prompts_github as publish_module

    naming_prompt = (
        "待命名稿件：\n"
        f"1. video_id: {VIDEO_ID}\n"
        "原标题：Original title\n"
        "APP 模板：${template_title} ${translated_title}\n"
        "变量已展开的完整标题骨架：群友推荐 <translated_title>\n"
    )
    monkeypatch.setattr(app.cli, "_build_edl_timeline_text", lambda *_args: "timeline evidence")
    monkeypatch.setattr(
        app.cli,
        "_build_biliup_v3_context",
        lambda *_args, **_kwargs: {
            "items": [{
                "video_id": VIDEO_ID,
                "original_title": "Original title",
                "app_template": "${template_title} ${translated_title}",
                "resolved_title_skeleton": "群友推荐 <translated_title>",
            }],
            "naming_prompt": naming_prompt,
                "context_errors": [],
        },
    )
    def merge_prompt(_sources, *, output, **_kwargs):
        Path(output).write_text(
            "<!-- biliup-songlist-prompt-protocol: biliup-title-naming/v3 -->\n"
            "## 本机 Biliup V3 命名上下文\n"
            + naming_prompt
            + "\n## 输入文件\n",
            encoding="utf-8",
        )
        return {"output": str(Path(output))}

    monkeypatch.setattr(app.cli, "_merge_gpt_prompt", merge_prompt)

    monkeypatch.setattr(
        bridge,
        "load_bridge_settings",
        lambda _root: {"base_url": "http://127.0.0.1:18765", "project_id": ""},
    )
    monkeypatch.setattr(
        bridge,
        "ensure_default_browser_bridge",
        lambda **_kwargs: {
            "started_by_this_call": False,
            "health": {"extension_connected": True, "extension_version": None},
        },
    )
    monkeypatch.setattr(
        bridge,
        "prepare_background_chatgpt_tab",
        lambda **_kwargs: (_ for _ in ()).throw(
            bridge.ChatGPTWebBridgeError("background tab not ready; no prompt was queued", tab_request_id="tab-request-23")
        ),
    )
    monkeypatch.setattr(
        publish_module,
        "publish",
        lambda merged, *_args, **_kwargs: publish_calls.append(Path(merged)),
    )

    with pytest.raises(RuntimeError, match="no prompt was queued"):
        timeline_sop._prepare_publish_and_send(
            timeline_number=23,
            run_root=run_root,
            sources=[{"video_id": VIDEO_ID}],
            asr_summary={"results": [{"web_search_prompt_files": [str(source_prompt)]}]},
            state_path=run_root / "gpt_handoff_state.json",
            local_config_root=tmp_path,
            run_started=datetime(2026, 10, 11, tzinfo=timezone.utc),
        )

    state = json.loads((run_root / "gpt_handoff_state.json").read_text(encoding="utf-8"))
    receipt = json.loads((run_root / "chatgpt_send_receipt.json").read_text(encoding="utf-8"))
    tab_receipt = json.loads((run_root / "chatgpt_tab_prepare_receipt.json").read_text(encoding="utf-8"))
    assert publish_calls == []
    assert state["github_state"] == "not_attempted"
    assert state["chatgpt_state"] == "failed_before_send"
    assert receipt["status"] == "not_sent"
    assert receipt["tab_request_id"] == "tab-request-23"
    assert tab_receipt["status"] == "failed_before_send"
    assert tab_receipt["tab_request_id"] == "tab-request-23"
    canonical_v3_prompt = run_root / "网页版GPT大搜歌提示词_V3.md"
    assert canonical_v3_prompt.is_file()
    prompt_text = canonical_v3_prompt.read_text(encoding="utf-8")
    assert "biliup-title-naming/v3" in prompt_text
    assert VIDEO_ID in prompt_text


@pytest.mark.parametrize("url", ["https://example.com", "http://192.168.1.2:8080", "file:///tmp/bridge"])
def test_chatgpt_bridge_rejects_non_loopback_endpoints(url: str):
    with pytest.raises(bridge.ChatGPTWebBridgeError):
        bridge.validate_loopback_base_url(url)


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


def test_atomic_json_retries_transient_windows_replace_failures(tmp_path: Path, monkeypatch):
    target = tmp_path / "state.json"
    original_replace = timeline_sop.os.replace
    attempts = 0

    def replace_with_transient_lock(source, destination):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("transient Windows file lock")
        return original_replace(source, destination)

    monkeypatch.setattr(timeline_sop.os, "replace", replace_with_transient_lock)
    timeline_sop._atomic_json(target, {"terminal": "completed"})

    assert attempts == 3
    assert json.loads(target.read_text(encoding="utf-8")) == {"terminal": "completed"}
    assert not list(tmp_path.glob(".state.json.*.tmp"))


def test_run_ledger_serializes_concurrent_lane_checkpoints(tmp_path: Path):
    ledger = timeline_sop.RunLedger(tmp_path / "run", 35)
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def record_lane(index: int) -> None:
        try:
            barrier.wait(timeout=2)
            ledger.record(f"parallel_lane_{index}", "running", f"checkpoint={index}")
        except BaseException as exc:  # expose worker failures in the test thread
            errors.append(exc)

    workers = [threading.Thread(target=record_lane, args=(index,)) for index in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=3)

    assert not errors
    state = json.loads((tmp_path / "run" / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert {f"parallel_lane_{index}" for index in range(8)} <= set(state["lanes"])


def test_run_ledger_refreshes_elapsed_time_for_running_lanes_on_checkpoint_writes(tmp_path: Path):
    ledger = timeline_sop.RunLedger(tmp_path / "run", 18)
    ledger.record("asr", "running", expected_checkpoint="wait for ASR outputs")
    initial = json.loads((tmp_path / "run" / "timeline_sop_state.json").read_text(encoding="utf-8"))
    time.sleep(0.01)

    ledger._write()

    updated = json.loads((tmp_path / "run" / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert updated["lanes"]["asr"]["elapsed_seconds"] > initial["lanes"]["asr"]["elapsed_seconds"]
    assert updated["lanes"]["asr"]["variance_seconds"] > initial["lanes"]["asr"]["variance_seconds"]


def test_resolve_render_recovery_returns_lane_to_running_without_resetting_time(tmp_path: Path):
    run_root = tmp_path / "run"
    original_started = "2026-10-15T02:56:50.205+08:00"
    initial_state = {
        "schema": "timeline-number-sop/v1",
        "run_id": "run",
        "timeline_number": 36,
        "started_at": original_started,
        "elapsed_seconds": 3600.0,
        "lanes": {
            "resolve_export_render": {
                "state": "partial",
                "started_at": original_started,
                "finished_at": "2026-10-15T03:48:52.147+08:00",
                "elapsed_seconds": 3121.9,
                "detail": "Resolve worker disconnected",
            }
        },
    }
    ledger = timeline_sop.RunLedger(run_root, 36, initial_state=initial_state)

    timeline_sop._record_resolve_render_lane_state(
        ledger,
        {
            "render_state": "running",
            "render_attempt": 2,
            "render_recovery_plan": {"valid_outputs": ["one.mp4", "two.mp4"]},
        },
    )

    state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    lane = state["lanes"]["resolve_export_render"]
    assert lane["state"] == "running"
    assert lane["started_at"] == original_started
    assert lane["elapsed_seconds"] >= 3121.9
    assert lane["detail"] == (
        "Resolve render attempt=2 is running; verified existing outputs=2; "
        "continue this saved checkpoint without repeating completed work"
    )
    assert "finished_at" not in lane


def test_resolve_render_recovery_lane_accepts_persisted_valid_output_count(tmp_path: Path):
    run_root = tmp_path / "run"
    ledger = timeline_sop.RunLedger(run_root, 51)

    timeline_sop._record_resolve_render_lane_state(
        ledger,
        {
            "render_state": "running",
            "render_attempt": 34,
            "render_recovery_plan": {"valid_outputs": 180},
        },
    )

    state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert state["lanes"]["resolve_export_render"]["state"] == "running"
    assert "verified existing outputs=180" in state["lanes"]["resolve_export_render"]["detail"]


def test_finish_run_closes_any_lane_left_running(tmp_path: Path, monkeypatch):
    notices: list[str] = []
    monkeypatch.setattr(timeline_sop, "send_feishu_text", lambda message: notices.append(message) or True)
    ledger = timeline_sop.RunLedger(tmp_path / "run", 23)
    ledger.record("private_publish_and_web_gpt", "running", "starting handoff")

    result = timeline_sop._finish_run(ledger, tmp_path / "run")

    state = json.loads((tmp_path / "run" / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert result == 2
    assert state["lanes"]["private_publish_and_web_gpt"]["state"] == "failed"
    assert state["terminal"] == "partial"
    assert all(item["state"] != "running" for item in state["lanes"].values())
    assert len(notices) == 1
    assert "时间线 SOP 未完成" in notices[0]


def test_finish_run_does_not_treat_generated_prompt_as_gpt_submission(tmp_path: Path, monkeypatch):
    notices: list[str] = []
    monkeypatch.setattr(timeline_sop, "send_feishu_text", lambda message: notices.append(message) or True)
    run_root = tmp_path / "run"
    run_root.mkdir()
    (run_root / "网页版GPT大搜歌提示词_V3.md").write_text("complete prompt", encoding="utf-8")
    ledger = timeline_sop.RunLedger(run_root, 41)
    for lane in ("resolve_export_render", "asr", "biliup_import"):
        ledger.record(lane, "running", f"starting {lane}")
        ledger.record(lane, "completed", f"completed {lane}")
    ledger.record("private_publish_and_web_gpt", "running", "V3 prompt generated; awaiting submitted receipt")

    result = timeline_sop._finish_run(ledger, run_root)

    state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert result == 2
    assert state["terminal"] == "partial"
    assert state["required_lane_states"]["asr"] == "completed"
    assert state["required_lane_states"]["private_publish_and_web_gpt"] == "failed"
    assert state["independent_lines"]["asr_to_gpt"]["state"] == "partial"
    assert not (run_root / "chatgpt_send_receipt.json").exists()
    assert "时间线 SOP 未完成" in notices[0]


def test_finish_run_does_not_treat_completed_gpt_lane_without_submitted_receipt_as_complete(
    tmp_path: Path, monkeypatch
):
    notices: list[str] = []
    monkeypatch.setattr(timeline_sop, "send_feishu_text", lambda message: notices.append(message) or True)
    run_root = tmp_path / "run-no-gpt-receipt"
    ledger = timeline_sop.RunLedger(run_root, 41)
    for lane in ("resolve_export_render", "asr", "biliup_import", "private_publish_and_web_gpt"):
        ledger.record(lane, "running", f"starting {lane}")
        ledger.record(lane, "completed", f"completed {lane}")

    assert timeline_sop._finish_run(ledger, run_root) == 2
    state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert state["terminal"] == "partial"
    assert state["required_lane_states"]["private_publish_and_web_gpt"] == "partial"
    assert not (run_root / "timeline_sop_timing_report.md").exists()
    assert "时间线 SOP 未完成" in notices[0]


def test_reopen_false_completed_checkpoint_preserves_receipts_and_invalidates_report(tmp_path: Path):
    run_root = tmp_path / "run-stale-completed"
    run_root.mkdir()
    (run_root / "timeline_sop_state.json").write_text(
        json.dumps(
            {
                "terminal": "completed",
                "lanes": {
                    "resolve_export_render": {"state": "completed"},
                    "asr": {"state": "completed"},
                    "biliup_import": {"state": "completed"},
                    "private_publish_and_web_gpt": {"state": "completed"},
                },
                "finished_at": "2026-10-20T06:16:23+08:00",
            }
        ),
        encoding="utf-8",
    )
    (run_root / "timeline_sop_timing_report.md").write_text("stale report", encoding="utf-8")
    (run_root / "asr_log_receipt.json").write_text('{"status":"completed"}', encoding="utf-8")

    reopened = timeline_sop._reopen_false_completed_run(
        run_root, json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    )

    assert reopened is not None
    assert reopened["terminal"] == "partial"
    assert reopened["lanes"]["private_publish_and_web_gpt"]["state"] == "partial"
    assert reopened["required_lane_states"]["private_publish_and_web_gpt"] == "partial"
    assert reopened["invalidated_timing_report_path"]
    assert not (run_root / "timeline_sop_timing_report.md").exists()
    assert Path(reopened["invalidated_timing_report_path"]).exists()
    assert (run_root / "asr_log_receipt.json").exists()
    events = (run_root / "logs" / "automatic_resume.jsonl").read_text(encoding="utf-8")
    assert "stale_completed_checkpoint_reopened" in events


def test_parent_batch_submitted_receipt_requires_matching_timeline_and_all_source_ids(
    tmp_path: Path, monkeypatch
):
    runs_root = tmp_path / "runs"
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    batch_id = "batch-41-42"
    run_root = runs_root / "timeline-41"
    batch_root = runs_root / "_batches" / batch_id
    aggregate_root = batch_root / "gpt_batch_41_42"
    run_root.mkdir(parents=True)
    aggregate_root.mkdir(parents=True)

    def write_json(path: Path, value: dict):
        path.write_text(json.dumps(value), encoding="utf-8")

    write_json(run_root / "run_manifest.json", {"batch_id": batch_id, "timeline_number": 41})
    write_json(
        run_root / "timeline_sources.json",
        {"sources": [{"video_id": "TRoDBACLeBw"}, {"video_id": "GJ7OxAZHT8M"}]},
    )
    write_json(
        batch_root / "batch_manifest.json",
        {
            "batch_id": batch_id,
            "runs": [{"timeline_number": 41, "run_root": str(run_root)}],
        },
    )
    aggregate_manifest = {
        "batch_id": batch_id,
        "included_timelines": [41, 42],
        "source_video_ids": ["TRoDBACLeBw", "GJ7OxAZHT8M", "4aAOcJP1ogo"],
    }
    write_json(aggregate_root / "run_manifest.json", aggregate_manifest)
    write_json(
        aggregate_root / "chatgpt_send_receipt.json",
        {"status": "submitted", "job_id": "aggregate-job-41-42"},
    )
    completed_state = {
        "terminal": "completed",
        "required_lane_states": {
            "resolve_export_render": "completed",
            "asr": "completed",
            "biliup_import": "completed",
            "private_publish_and_web_gpt": "completed",
        },
    }

    assert timeline_sop._has_submitted_gpt_receipt(run_root)
    assert timeline_sop._timeline_run_has_valid_completion(run_root, completed_state)

    aggregate_manifest["included_timelines"] = [42]
    write_json(aggregate_root / "run_manifest.json", aggregate_manifest)
    assert not timeline_sop._has_submitted_gpt_receipt(run_root)

    aggregate_manifest["included_timelines"] = [41, 42]
    aggregate_manifest["source_video_ids"] = ["TRoDBACLeBw"]
    write_json(aggregate_root / "run_manifest.json", aggregate_manifest)
    assert not timeline_sop._has_submitted_gpt_receipt(run_root)


def test_resume_uses_parent_batch_submitted_receipt_without_resending(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    batch_id = "batch-41-42"
    run_root = runs_root / "timeline-41"
    batch_root = runs_root / "_batches" / batch_id
    aggregate_root = batch_root / "gpt_batch_41_42"
    run_root.mkdir(parents=True)
    aggregate_root.mkdir(parents=True)
    started_at = "2026-10-20T04:58:53+08:00"
    source_id = "TRoDBACLeBw"
    (run_root / "run_manifest.json").write_text(
        json.dumps(
            {
                "batch_id": batch_id,
                "timeline_number": 41,
                "started_at": started_at,
            }
        ),
        encoding="utf-8",
    )
    (run_root / "timeline_sources.json").write_text(
        json.dumps({"sources": [{"video_id": source_id}]}), encoding="utf-8"
    )
    (run_root / "timeline_sop_state.json").write_text(
        json.dumps(
            {
                "terminal": "partial",
                "lanes": {
                    "resolve_export_render": {"state": "completed"},
                    "asr": {"state": "running", "started_at": started_at},
                    "biliup_import": {"state": "completed"},
                    "private_publish_and_web_gpt": {"state": "partial"},
                },
            }
        ),
        encoding="utf-8",
    )
    asr_summary_path = run_root / "asr_terminal.json"
    asr_summary_path.write_text(
        json.dumps(
            {
                "root_dir": str(run_root),
                "workflow_started_at": started_at,
                "workflow_finished_at": "2026-10-20T06:16:23+08:00",
                "workflow_elapsed_seconds": 4648.64,
                "merged_markdown_prompts": ["prompt.md"],
                "results": [],
                "distributed_asr": {
                    "status": "complete",
                    "required": 0,
                    "resolved_count": 0,
                    "remaining_count": 0,
                    "terminal_missing_count": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    (run_root / "asr_log_receipt.json").write_text(
        json.dumps({"path": str(asr_summary_path)}), encoding="utf-8"
    )
    (batch_root / "batch_manifest.json").write_text(
        json.dumps(
            {
                "batch_id": batch_id,
                "runs": [{"timeline_number": 41, "run_root": str(run_root)}],
            }
        ),
        encoding="utf-8",
    )
    (aggregate_root / "run_manifest.json").write_text(
        json.dumps(
            {
                "batch_id": batch_id,
                "included_timelines": [41, 42],
                "source_video_ids": [source_id, "GJ7OxAZHT8M", "4aAOcJP1ogo"],
            }
        ),
        encoding="utf-8",
    )
    (aggregate_root / "chatgpt_send_receipt.json").write_text(
        json.dumps(
            {
                "status": "submitted",
                "job_id": "aggregate-job-41-42",
                "started_at": "2026-10-20T06:47:40.767+08:00",
                "finished_at": "2026-10-20T06:48:04.859+08:00",
                "prompt_path": str(aggregate_root / "prompt.md"),
                "prompt_archive_path": str(aggregate_root / "published_prompt.md"),
            }
        ),
        encoding="utf-8",
    )
    sent: list[str] = []
    notices: list[str] = []
    monkeypatch.setattr(timeline_sop, "_prepare_publish_and_send", lambda **_kwargs: sent.append("send"))
    monkeypatch.setattr(timeline_sop, "_notify_timeline_terminal", lambda *_args: None)
    monkeypatch.setattr(timeline_sop, "_write_batch_manifest_sync_receipt", lambda _run_root: None)
    monkeypatch.setattr(
        timeline_sop, "_notify_gpt_submission_once", lambda *_args: notices.append("notice") or True
    )

    assert timeline_sop.resume_timeline_gpt(run_root) == 0

    state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    gpt_events = [
        json.loads(line)
        for line in (run_root / "timeline_sop_events.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("lane") == "private_publish_and_web_gpt"
    ]
    assert sent == []
    assert notices == []
    assert not (run_root / "chatgpt_send_receipt.json").exists()
    assert state["lanes"]["asr"]["state"] == "completed"
    assert state["lanes"]["asr"]["finished_at"] == "2026-10-20T06:16:23+08:00"
    assert state["lanes"]["private_publish_and_web_gpt"]["state"] == "completed"
    assert state["lanes"]["private_publish_and_web_gpt"]["finished_at"] == "2026-10-20T06:48:04.859+08:00"
    assert state["independent_lines"]["asr_to_gpt"]["local_prompt_path"] == str(aggregate_root / "prompt.md")
    assert state["independent_lines"]["asr_to_gpt"]["private_archive_prompt_path"] == str(aggregate_root / "published_prompt.md")
    assert "parent-batch browser job as submitted" in gpt_events[-1]["detail"]


def test_parent_batch_sync_reopens_completed_child_without_submitted_receipt(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    run_root = runs_root / "timeline-41"
    batch_root = runs_root / "_batches" / "batch-41-42"
    run_root.mkdir(parents=True)
    batch_root.mkdir(parents=True)
    (run_root / "run_manifest.json").write_text(
        json.dumps({"batch_id": "batch-41-42", "timeline_number": 41}), encoding="utf-8"
    )
    (run_root / "timeline_sources.json").write_text(
        json.dumps({"sources": [{"video_id": "TRoDBACLeBw"}]}), encoding="utf-8"
    )
    (run_root / "timeline_sop_state.json").write_text(
        json.dumps(
            {
                "terminal": "completed",
                "lanes": {
                    "resolve_export_render": {"state": "completed"},
                    "asr": {"state": "completed"},
                    "biliup_import": {"state": "completed"},
                    "private_publish_and_web_gpt": {"state": "completed"},
                },
                "required_lane_states": {
                    "resolve_export_render": "completed",
                    "asr": "completed",
                    "biliup_import": "completed",
                    "private_publish_and_web_gpt": "completed",
                },
            }
        ),
        encoding="utf-8",
    )
    batch_manifest = {
        "batch_id": "batch-41-42",
        "state": "completed",
        "runs": [{"timeline_number": 41, "state": "completed", "run_root": str(run_root)}],
    }
    (batch_root / "batch_manifest.json").write_text(json.dumps(batch_manifest), encoding="utf-8")

    result = timeline_sop._sync_parent_batch_manifest_after_resume(run_root)

    child_state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    refreshed_batch = json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))
    assert result["state"] == "partial"
    assert child_state["terminal"] == "partial"
    assert child_state["lanes"]["private_publish_and_web_gpt"]["state"] == "partial"
    assert refreshed_batch["state"] == "partial"
    assert refreshed_batch["runs"][0]["state"] == "partial"

    submitted_at = "2026-10-20T06:48:04.859+08:00"
    completed_lane_states = {
        "resolve_export_render": "completed",
        "asr": "completed",
        "biliup_import": "completed",
        "private_publish_and_web_gpt": "completed",
    }
    child_state["terminal"] = "completed"
    child_state["finished_at"] = submitted_at
    child_state["required_lane_states"] = completed_lane_states
    (run_root / "timeline_sop_state.json").write_text(json.dumps(child_state), encoding="utf-8")
    (run_root / "chatgpt_send_receipt.json").write_text(
        json.dumps({"status": "submitted", "job_id": "job-41", "finished_at": submitted_at}),
        encoding="utf-8",
    )

    completed_result = timeline_sop._sync_parent_batch_manifest_after_resume(run_root)
    completed_batch = json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))
    assert completed_result["state"] == "completed"
    assert completed_batch["state"] == "completed"
    assert completed_batch["finished_at"] == submitted_at


def test_finish_run_sends_completed_notice_once(tmp_path: Path, monkeypatch):
    notices: list[str] = []
    monkeypatch.setattr(timeline_sop, "send_feishu_text", lambda message: notices.append(message) or True)
    ledger = timeline_sop.RunLedger(tmp_path / "run", 35)
    for lane in ("resolve_export_render", "asr", "biliup_import", "private_publish_and_web_gpt"):
        ledger.record(lane, "running", f"starting {lane}")
        ledger.record(lane, "completed", f"completed {lane}")
    ledger.record("workflow", "running", "coordinator is still waiting on required lanes")
    submitted_at = "2026-10-20T06:48:04.859+08:00"
    (tmp_path / "run" / "chatgpt_send_receipt.json").write_text(
        json.dumps({"status": "submitted", "job_id": "fresh-job-35", "finished_at": submitted_at}),
        encoding="utf-8",
    )
    ledger.state["timing_report_error"] = "UnboundLocalError from an earlier report attempt"

    assert timeline_sop._finish_run(ledger, tmp_path / "run") == 0
    state = json.loads((tmp_path / "run" / "timeline_sop_state.json").read_text(encoding="utf-8"))
    receipt = json.loads((tmp_path / "run" / "timeline_sop_terminal_notice.json").read_text(encoding="utf-8"))
    workflow = state["lanes"]["workflow"]
    assert state["finished_at"] == workflow["finished_at"]
    assert state["finished_at"] != submitted_at
    assert (
        timeline_sop._timing_delta(workflow["started_at"], workflow["finished_at"])
        == workflow["elapsed_seconds"]
    )
    assert "timing_report_error" not in state
    assert receipt["status"] == "sent"
    assert receipt["terminal"] == "completed"
    assert len(notices) == 1
    assert "时间线 SOP 完成" in notices[0]

    assert timeline_sop._finish_run(ledger, tmp_path / "run") == 0
    assert len(notices) == 1


def test_timing_report_scopes_host_wall_to_reconciled_successful_dispatch(tmp_path: Path):
    run_root = tmp_path / "run"
    run_root.mkdir()
    manifest_path = run_root / "distributed_asr_run.json"
    events_path = run_root / "distributed_asr_events.jsonl"
    manifest_path.write_text(json.dumps({"queue_remaining_count": 0}), encoding="utf-8")
    wrapper_log_dir = run_root / "logs"
    wrapper_log_dir.mkdir()
    (wrapper_log_dir / "asr_wrapper_console.log").write_text(
        "ASR_MODEL_READY model=whisper_transformers:ja_760m revision=test device=cuda:0 "
        "model_load_seconds=41.160 startup_seconds=41.313\n"
        "ASR_ADAPTIVE_RESULT model=whisper_transformers:ja_760m revision=test device=cuda "
        "source=first.wav inference_seconds=5.127 retry_count=0\n"
        "ASR_ADAPTIVE_RESULT model=whisper_transformers:ja_760m revision=test device=cuda "
        "source=second.wav inference_seconds=3.394 retry_count=1\n"
        "ASR_ADAPTIVE_RESULT model=moss:q4mix-v2 device=wsl2-cuda "
        "source=other.wav inference_seconds=999.000 retry_count=0\n",
        encoding="utf-8",
    )
    events = [
        {"event": "host_dispatch_started", "host": "mac", "job_id": "old-job", "timestamp": 1000},
        {"event": "host_dispatch_finished", "host": "mac", "job_id": "old-job", "timestamp": 1040},
        {"event": "task_finished", "host": "windows", "job_id": "failed-job", "task_id": "failed-task", "success": False, "timestamp": 1500},
        {"event": "host_dispatch_started", "host": "windows", "job_id": "success-job", "timestamp": 2000},
        {"event": "host_dispatch_started", "host": "mac", "job_id": "success-job", "timestamp": 2000},
        {"event": "host_batch_finished", "host": "windows", "job_id": "success-job", "elapsed_seconds": 10, "attempted_audio_seconds": 100},
        {"event": "host_batch_finished", "host": "mac", "job_id": "success-job", "elapsed_seconds": 12, "attempted_audio_seconds": 120},
        {"event": "task_finished", "host": "windows", "job_id": "success-job", "task_id": "task-w", "success": True, "timestamp": 2009},
        {"event": "task_finished", "host": "mac", "job_id": "success-job", "task_id": "task-m", "success": True, "timestamp": 2011},
        {"event": "host_dispatch_finished", "host": "windows", "job_id": "success-job", "timestamp": 2010},
        {"event": "host_dispatch_finished", "host": "mac", "job_id": "success-job", "timestamp": 2012},
    ]
    events_path.write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")
    summary_path = run_root / "asr_terminal_reconciliation.json"
    summary_path.write_text(
        json.dumps(
            {
                "root_dir": str(run_root),
                "workflow_started_at": "2026-10-20T04:58:54+08:00",
                "workflow_finished_at": "2026-10-20T06:16:23+08:00",
                "workflow_elapsed_seconds": 4649,
                "merged_markdown_prompts": ["prompt.md"],
                "results": [{"task_id": "task-w"}, {"task_id": "task-m"}],
                "distributed_asr": {
                    "status": "complete",
                    "required": 2,
                    "resolved_count": 2,
                    "remaining_count": 0,
                    "terminal_missing_count": 0,
                    "manifest": str(manifest_path),
                    "events_path": str(events_path),
                    "hosts": {
                        "windows": {"planned": 1, "completed": 1, "failed": 0, "failures": [{"error": "model load timed out after 60 seconds"}]},
                        "mac": {"planned": 1, "completed": 1, "failed": 0},
                    },
                    "assignments": {"windows": ["task-w"], "mac": ["task-m"]},
                    "assignment_seconds": {"windows": 100, "mac": 120},
                    "queue_remaining_count": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    (run_root / "asr_log_receipt.json").write_text(
        json.dumps(
            {
                "receipt_type": "reconciled_from_distributed_outputs",
                "path": str(summary_path),
                "source_log_path": str(run_root / "original-asr.log"),
            }
        ),
        encoding="utf-8",
    )
    (run_root / "asr_completion_reconciliation_receipt.json").write_text(
        json.dumps(
            {
                "final_successful_dispatch_job_id": "success-job",
                "verified_task_count": 2,
                "required_task_count": 2,
                "source_events_path": str(events_path),
                "anomalies": ["60-second CUDA model-load timeout"],
            }
        ),
        encoding="utf-8",
    )
    (run_root / "chatgpt_send_receipt.json").write_text(
        json.dumps(
            {
                "status": "submitted",
                "job_id": "report-job",
                "started_at": "2026-10-20T06:47:40.767+08:00",
                "browser_submitted_at": 1792450084.8495,
                "finished_at": "2026-10-20T06:48:04.859+08:00",
            }
        ),
        encoding="utf-8",
    )
    state = {
        "run_id": "run",
        "timeline_number": 41,
        "started_at": "2026-10-20T04:58:53+08:00",
        "finished_at": "2026-10-20T06:48:04+08:00",
        "terminal": "completed",
        "elapsed_seconds": 3160,
        "lanes": {},
    }

    report_path = timeline_sop._write_timing_report(types.SimpleNamespace(state=state), run_root)
    report = report_path.read_text(encoding="utf-8")

    assert "Windows 与 Mac 的端间完成尾差：最大 2.000 秒（00:00:02）" in report
    assert "| Windows/CUDA | 1 | 100.000 秒（00:01:40） | 1/0 | 10.000 秒（00:00:10） |" in report
    assert "| Mac/MPS | 1 | 120.000 秒（00:02:00） | 1/0 | 12.000 秒（00:00:12） |" in report
    assert "协调器已持久化的累计计时短于完整 T0 到终态墙钟" in report
    assert "双机墙钟、分配数和速度表按最终成功派发 job `success-job`" in report
    assert "60-second CUDA model-load timeout" in report
    assert "| Windows/CUDA 启动累计 | 41.313 秒（00:00:41） | — |" in report
    assert "| Windows/CUDA 模型加载 | 41.160 秒（00:00:41） | — |" in report
    assert "| Windows/CUDA 累计推理 | 8.521 秒（00:00:08） | — |" in report
    assert "999.000 秒" not in report
    assert "40.000 秒（00:00:40）" not in report
    assert "提交回执时间 `2026-10-20T06:48:04.859+08:00`" in report
    assert "提交回执时间 `1792450084.8495`" not in report


def test_dispatch_summary_uses_last_successful_nonempty_job_after_checkpoint_only_wrapper():
    events = [
        {
            "event": "host_batch_finished",
            "host": "mac",
            "job_id": "successful-job",
            "timestamp": 1000.0,
            "attempted_audio_seconds": 100.0,
            "elapsed_seconds": 150.0,
            "queue_remaining": 34,
        },
        {
            "event": "host_batch_finished",
            "host": "windows",
            "job_id": "successful-job",
            "timestamp": 1250.0,
            "attempted_audio_seconds": 500.0,
            "elapsed_seconds": 400.0,
            "queue_remaining": 0,
        },
        {
            "event": "host_dispatch_finished",
            "host": "mac",
            "job_id": "successful-job",
            "timestamp": 1000.0,
            "planned": 1,
            "completed": 1,
            "failed": 0,
            "elapsed_seconds": 150.0,
            "assigned_task_ids": ["m1"],
        },
        {
            "event": "host_dispatch_finished",
            "host": "windows",
            "job_id": "successful-job",
            "timestamp": 1250.0,
            "planned": 2,
            "completed": 2,
            "failed": 0,
            "elapsed_seconds": 400.0,
            "assigned_task_ids": ["w1", "w2"],
        },
        {
            "event": "final_cleanup_result",
            "host": "coordinator",
            "job_id": "successful-job",
            "remaining": 0,
            "required": 3,
            "completed": 3,
        },
    ]
    manifest = {
        "job_id": "empty-checkpoint-wrapper",
        "required_tasks": [
            {"task_id": "w1", "duration_seconds": 300.0},
            {"task_id": "w2", "duration_seconds": 200.0},
            {"task_id": "m1", "duration_seconds": 100.0},
        ],
        "assignments": {"windows": [], "mac": []},
    }

    summary = timeline_sop._dispatch_summary_from_events(
        events,
        manifest,
        preferred_job_id="empty-checkpoint-wrapper",
    )

    assert summary["job_id"] == "successful-job"
    assert summary["hosts"]["windows"]["task_ids"] == ["w1", "w2"]
    assert summary["hosts"]["windows"]["audio_seconds"] == 500.0
    assert summary["hosts"]["mac"]["task_ids"] == ["m1"]
    assert summary["hosts"]["mac"]["audio_seconds"] == 100.0
    assert summary["queue_remaining"] == 0
    assert summary["idle_tail_seconds"] == 250.0
    assert summary["first_finished_host"] == "mac"
    assert summary["queue_remaining_at_first_host_finish"] == 34


def test_dispatch_summary_reconciles_failed_primary_task_through_fallback_receipt():
    events = [
        {
            "event": "host_dispatch_finished",
            "host": "windows",
            "phase": "primary",
            "job_id": "recovered-job",
            "timestamp": 2000.0,
            "planned": 2,
            "completed": 1,
            "failed": 1,
            "elapsed_seconds": 120.0,
            "assigned_task_ids": ["task-a", "task-b"],
        },
        {
            "event": "task_finished",
            "host": "windows",
            "phase": "primary",
            "job_id": "recovered-job",
            "task_id": "task-a",
            "success": True,
            "timestamp": 1980.0,
        },
        {
            "event": "task_finished",
            "host": "windows",
            "phase": "primary",
            "job_id": "recovered-job",
            "task_id": "task-b",
            "success": False,
            "timestamp": 1990.0,
        },
        {
            "event": "task_finished",
            "host": "windows",
            "phase": "fallback",
            "job_id": "recovered-job",
            "task_id": "task-b",
            "success": True,
            "timestamp": 2014.0,
        },
        {
            "event": "final_cleanup_result",
            "host": "coordinator",
            "job_id": "recovered-job",
            "remaining": 0,
            "required": 2,
            "completed": 2,
        },
    ]

    summary = timeline_sop._dispatch_summary_from_events(
        events,
        {"required_tasks": [{"task_id": "task-a"}, {"task_id": "task-b"}]},
        preferred_job_id="recovered-job",
    )

    assert summary["job_id"] == "recovered-job"
    assert summary["hosts"]["windows"]["planned"] == 2
    assert summary["hosts"]["windows"]["completed"] == 1
    assert summary["hosts"]["windows"]["failed"] == 1
    assert summary["queue_remaining"] == 0


def test_dispatch_summary_counts_partial_host_success_before_host_failure():
    events = [
        {
            "event": "host_dispatch_started",
            "host": "windows",
            "phase": "primary",
            "job_id": "partial-host-job",
            "timestamp": 100.0,
            "start_at_utc": "1970-01-01T00:01:40+00:00",
        },
        {
            "event": "host_dispatch_started",
            "host": "mac",
            "phase": "primary",
            "job_id": "partial-host-job",
            "timestamp": 100.0,
            "start_at_utc": "1970-01-01T00:01:40+00:00",
        },
        {
            "event": "task_finished",
            "host": "windows",
            "phase": "primary",
            "job_id": "partial-host-job",
            "task_id": "win-task",
            "success": True,
            "timestamp": 110.0,
        },
        {
            "event": "host_dispatch_finished",
            "host": "windows",
            "phase": "primary",
            "job_id": "partial-host-job",
            "timestamp": 110.0,
            "planned": 1,
            "completed": 1,
            "failed": 0,
            "elapsed_seconds": 10.0,
            "assigned_task_ids": ["win-task"],
        },
        {
            "event": "task_finished",
            "host": "mac",
            "phase": "primary",
            "job_id": "partial-host-job",
            "task_id": "mac-task-a",
            "status": "complete",
            "timestamp": 115.0,
        },
        {
            "event": "host_failed",
            "host": "mac",
            "phase": "primary",
            "job_id": "partial-host-job",
            "timestamp": 120.0,
            "planned": 2,
            "completed": 0,
            "failed": 2,
            "assigned_task_ids": ["mac-task-a", "mac-task-b"],
        },
        {
            "event": "task_finished",
            "host": "windows",
            "phase": "fallback",
            "job_id": "partial-host-job",
            "task_id": "mac-task-b",
            "status": "complete",
            "timestamp": 125.0,
        },
        {
            "event": "final_cleanup_result",
            "host": "coordinator",
            "job_id": "partial-host-job",
            "remaining": 0,
            "required": 3,
            "completed": 3,
        },
    ]

    summary = timeline_sop._dispatch_summary_from_events(
        events,
        {"required_tasks": [{"task_id": "win-task"}, {"task_id": "mac-task-a"}, {"task_id": "mac-task-b"}]},
        preferred_job_id="partial-host-job",
    )

    assert summary["hosts"]["mac"]["planned"] == 2
    assert summary["hosts"]["mac"]["completed"] == 1
    assert summary["hosts"]["mac"]["failed"] == 1
    assert summary["hosts"]["mac"]["wall_seconds"] == 20.0
    assert summary["idle_tail_seconds"] == 10.0


def test_count_asr_adaptive_timeout_events_from_primary_log(tmp_path):
    log_path = tmp_path / "asr.log"
    log_path.write_text(
        "ASR_ADAPTIVE_TIMEOUT model=whisper source=first.wav\n"
        "ASR_ADAPTIVE_RESULT model=whisper source=second.wav\n"
        "  ASR_ADAPTIVE_TIMEOUT model=whisper source=first.wav\n",
        encoding="utf-8",
    )
    retry_log_path = tmp_path / "asr-retry.log"
    retry_log_path.write_text(
        "ASR_ADAPTIVE_TIMEOUT model=whisper source=first.wav\n",
        encoding="utf-8",
    )

    assert timeline_sop._count_asr_adaptive_timeout_events(log_path) == 2
    assert timeline_sop._count_asr_adaptive_timeout_events([log_path, retry_log_path]) == 3
    assert timeline_sop._count_asr_adaptive_timeout_events(tmp_path / "missing.log") is None


def test_primary_dual_host_summary_reconstructs_allocation_and_recovery_tail():
    events = [
        {"event": "host_dispatch_started", "host": "windows", "phase": "primary", "job_id": "main", "timestamp": 1000.0},
        {"event": "host_dispatch_started", "host": "mac", "phase": "primary", "job_id": "main", "timestamp": 1000.0},
        {"event": "host_dispatch_finished", "host": "windows", "phase": "primary", "job_id": "main", "timestamp": 1204.062, "elapsed_seconds": 204.062, "planned": 2, "completed": 1, "failed": 1, "assigned_task_ids": ["w1", "w2"]},
        {"event": "host_dispatch_finished", "host": "mac", "phase": "primary", "job_id": "main", "timestamp": 1206.75, "elapsed_seconds": 206.75, "planned": 1, "completed": 1, "failed": 0, "assigned_task_ids": ["m1"]},
        {"event": "host_dispatch_finished", "host": "windows", "phase": "primary", "job_id": "recovery", "timestamp": 1320.0, "planned": 1, "completed": 1, "failed": 0, "assigned_task_ids": ["w2"]},
    ]
    manifest = {
        "required_tasks": [
            {"task_id": "w1", "duration_seconds": 100.0},
            {"task_id": "w2", "duration_seconds": 100.0},
            {"task_id": "m1", "duration_seconds": 200.0},
        ]
    }

    summary = timeline_sop._primary_dual_host_summary(
        events,
        manifest,
        final_successful_job_id="recovery",
    )

    assert summary["job_id"] == "main"
    assert summary["hosts"]["windows"]["task_count"] == 2
    assert summary["hosts"]["windows"]["failed"] == 1
    assert summary["hosts"]["windows"]["audio_seconds"] == 200.0
    assert summary["hosts"]["mac"]["task_count"] == 1
    assert summary["hosts"]["mac"]["wall_seconds"] == 206.75
    assert summary["queue_remaining"] == 0
    assert summary["idle_tail_seconds"] == 2.688
    assert summary["mac_idle_recovery_tail_seconds"] == 113.25


def test_dispatch_imbalance_findings_flag_idle_host_with_unstarted_work():
    lines, signals = timeline_sop._dispatch_imbalance_findings(
        {
            "first_finished_host": "mac",
            "queue_remaining_at_first_host_finish": 34,
        },
        250.129,
    )

    rendered = "\n".join(lines)
    assert "Mac/MPS 最先完成其派发时，未开始共享队列仍有 34 项" in rendered
    assert "零预测窗口下应领取最短未开始任务并在完成后重算" in rendered
    assert "明显单端长尾：250.129 秒" in rendered
    assert signals == [
        "Mac/MPS 完成时仍有 34 项未开始任务",
        "明显单端长尾 250.129 秒，需修复/核验调度路径",
    ]


def test_v3_prompt_context_coverage_checks_required_fields_after_trimming():
    context = {
        "complete": True,
        "source_video_ids": ["TRoDBACLeBw", "GJ7OxAZHT8M"],
        "items": [
            {
                "video_id": "TRoDBACLeBw",
                "original_title": "Title one",
                "app_template": "${template_title}[${date}]${translated_title} ",
                "resolved_title_skeleton": "[2026-10-19]<translated_title>",
            },
            {
                "video_id": "GJ7OxAZHT8M",
                "original_title": "Title two",
                "app_template": "Template two",
                "resolved_title_skeleton": "[2026-10-20]<translated_title>",
            },
        ],
    }
    prompt_text = (
        "TRoDBACLeBw Title one ${template_title}[${date}]${translated_title} "
        "[2026-10-19]<translated_title>"
    )

    result = timeline_sop._v3_prompt_context_coverage(context, prompt_text, ["TRoDBACLeBw"])

    assert result["context_complete"] is True
    assert result["context_order_matches"] is True
    assert result["covered_count"] == 1
    assert result["complete"] is True
    assert result["missing_fields"] == {}


def test_timing_report_uses_resolve_and_biliup_receipt_windows(tmp_path: Path):
    run_root = tmp_path / "run"
    (run_root / "biliup_imports").mkdir(parents=True)
    (run_root / "timeline_sources.json").write_text(
        json.dumps({"sources": [{"video_id": "abcdefghijk", "source_name": "source"}]}),
        encoding="utf-8",
    )
    (run_root / "resolve_render_state.json").write_text(
        json.dumps(
            {
                "render_state": "completed",
                "render_started_at": "2026-10-20T05:09:47.869+08:00",
                "render_finished_at": "2026-10-20T05:35:45.088+08:00",
                "render_jobs": [{"job_id": "resolve-job"}],
            }
        ),
        encoding="utf-8",
    )
    (run_root / "biliup_imports" / "abcdefghijk.json").write_text(
        json.dumps(
            {
                "video_id": "abcdefghijk",
                "status": "completed",
                "finished_at": "2026-10-20T05:36:00.429+08:00",
                "part_count": 1,
                "queue_readback_count": 1,
            }
        ),
        encoding="utf-8",
    )
    (run_root / "timeline_sop_events.jsonl").write_text(
        "\n".join(
            json.dumps(event)
            for event in (
                {
                    "lane": "biliup_import",
                    "state": "running",
                    "detail": "dispatching source=abcdefghijk",
                    "timestamp": "2026-10-20T05:19:55.793+08:00",
                },
                {
                    "lane": "biliup_import",
                    "state": "completed",
                    "detail": "confirmed Source Name output groups=1/1",
                    "timestamp": "2026-10-20T05:36:00.721+08:00",
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )
    state = {
        "run_id": "run",
        "timeline_number": 42,
        "started_at": "2026-10-20T04:58:53.675+08:00",
        "finished_at": "2026-10-20T05:37:07.185+08:00",
        "terminal": "completed",
        "elapsed_seconds": 2293.509,
        "lanes": {
            "resolve_export_render": {
                "state": "completed",
                "started_at": "2026-10-20T04:58:53.681+08:00",
                "finished_at": "2026-10-20T05:36:06.065+08:00",
                "elapsed_seconds": 2212.016,
            },
            "biliup_import": {
                "state": "completed",
                "started_at": "2026-10-20T04:58:56.199+08:00",
                "finished_at": "2026-10-20T05:36:06.067+08:00",
                "elapsed_seconds": 2224.516,
            },
        },
    }

    report = timeline_sop._write_timing_report(types.SimpleNamespace(state=state), run_root).read_text(encoding="utf-8")

    assert "| biliup_import | completed | 首条派发→全组队列确认 | 2026-10-20T05:19:55.793+08:00 | 2026-10-20T05:36:00.721+08:00 | 964.928 秒（00:16:04） | 2229.868 秒（00:37:09） |" in report
    assert "| resolve_export_render | completed | Resolve render receipt | 2026-10-20T05:09:47.869+08:00 | 2026-10-20T05:35:45.088+08:00 | 1557.219 秒（00:25:57） | 2232.384 秒（00:37:12） |" in report
    assert "lane 生命周期跨度（含等待）" in report
    assert "resolve_export_render 台账 elapsed_seconds 与起止时间戳差 20.368 秒" in report
    assert "Resolve lane 启动到实际渲染开始的前置/队列窗口：654.188 秒（00:10:54）" in report


def test_batch_timing_report_separates_render_import_and_gpt_receipts(tmp_path: Path):
    batch_root = tmp_path / "_batches" / "batch-41-42"
    batch_root.mkdir(parents=True)
    run_roots = [tmp_path / "Timeline41", tmp_path / "Timeline42"]
    source_sets = [
        ["TRoDBACLeBw", "GJ7OxAZHT8M"],
        ["4aAOcJP1ogo", "Vs-3c5aOhTk", "Rie6VQ8RGa8"],
    ]
    render_times = [
        ("2026-10-20T04:58:58.766+08:00", "2026-10-20T05:09:47.749+08:00"),
        ("2026-10-20T05:09:47.869+08:00", "2026-10-20T05:35:45.088+08:00"),
    ]
    lane_finishes = [
        "2026-10-20T05:10:05.344+08:00",
        "2026-10-20T05:36:06.067+08:00",
    ]
    source_finishes = [
        ["2026-10-20T05:04:08.267+08:00", "2026-10-20T05:10:05.340+08:00"],
        [
            "2026-10-20T05:20:05.078+08:00",
            "2026-10-20T05:25:27.158+08:00",
            "2026-10-20T05:36:00.429+08:00",
        ],
    ]
    group_finishes = ["2026-10-20T05:10:07.870+08:00", "2026-10-20T05:36:00.721+08:00"]
    dispatch_starts = ["2026-10-20T05:04:00+08:00", "2026-10-20T05:19:55+08:00"]
    all_ids: list[str] = []

    def write_json(path: Path, value: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def context_item(source_id: str) -> dict[str, str]:
        return {
            "video_id": source_id,
            "original_title": f"Title-{source_id}",
            "app_template": f"Template-{source_id}",
            "resolved_title_skeleton": f"Skeleton-{source_id}",
        }

    def context_text(source_ids: list[str]) -> str:
        return " ".join(
            value
            for source_id in source_ids
            for value in (
                source_id,
                context_item(source_id)["original_title"],
                context_item(source_id)["app_template"],
                context_item(source_id)["resolved_title_skeleton"],
            )
        )

    for index, (timeline, run_root, source_ids) in enumerate(zip((41, 42), run_roots, source_sets, strict=True)):
        run_root.mkdir(parents=True)
        all_ids.extend(source_ids)
        write_json(
            run_root / "timeline_sources.json",
            {"timeline_number": timeline, "sources": [{"video_id": source_id} for source_id in source_ids]},
        )
        write_json(
            run_root / "resolve_render_state.json",
            {"render_state": "completed", "render_started_at": render_times[index][0], "render_finished_at": render_times[index][1]},
        )
        write_json(
            run_root / "timeline_sop_state.json",
            {
                "started_at": "2026-10-20T04:58:53.662+08:00",
                "lanes": {
                    "biliup_import": {"state": "completed", "finished_at": lane_finishes[index]},
                    "asr": {
                        "state": "completed",
                        "started_at": (
                            "2026-10-20T04:58:54.719+08:00"
                            if timeline == 41
                            else "2026-10-20T04:58:56.188+08:00"
                        ),
                        "finished_at": (
                            "2026-10-20T06:16:23.360+08:00"
                            if timeline == 41
                            else "2026-10-20T05:36:17.095+08:00"
                        ),
                        "detail": (
                            "reconciled complete distributed-ASR summary"
                            if timeline == 41
                            else "elapsed=8.889s; folders=3; prompts=1"
                        ),
                    },
                },
            },
        )
        (run_root / "网页版GPT大搜歌提示词_V3.md").write_text(context_text(source_ids), encoding="utf-8")
        write_json(
            run_root / "biliup_v3_context.json",
            {"complete": True, "source_video_ids": source_ids, "items": [context_item(source_id) for source_id in source_ids]},
        )
        event_rows = [
            {"timestamp": dispatch_starts[index], "lane": "biliup_import", "state": "running", "detail": f"dispatching source={source_ids[0]}"},
            {
                "timestamp": group_finishes[index],
                "lane": "biliup_import",
                "state": "completed",
                "detail": f"confirmed Source Name output groups={len(source_ids)}/{len(source_ids)}; all import receipts include queue readback",
            },
        ]
        if timeline == 42:
            event_rows.extend(
                [
                    {
                        "timestamp": "2026-10-20T05:17:20.856+08:00",
                        "lane": "asr",
                        "state": "running",
                        "detail": "ASR wrapper attempt=1/2 failed; one checkpoint restart remains in 5s",
                    },
                    {
                        "timestamp": "2026-10-20T05:24:38.669+08:00",
                        "lane": "asr",
                        "state": "failed",
                        "detail": "ASR wrapper failed after 2/2 attempts; no further automatic restart",
                    },
                ]
            )
        (run_root / "timeline_sop_events.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in event_rows), encoding="utf-8"
        )
        for source_id, finished_at in zip(source_ids, source_finishes[index], strict=True):
            write_json(
                run_root / "biliup_imports" / f"{source_id}.json",
                {
                    "video_id": source_id,
                    "status": "completed",
                    "finished_at": finished_at,
                    "part_count": 1,
                    "queue_readback_count": 1,
                },
            )

    write_json(
        run_roots[0] / "asr_completion_reconciliation_receipt.json",
        {
            "status": "complete",
            "verified_task_count": 29,
            "required_task_count": 29,
            "workflow_started_at": "2026-10-20T04:58:54.719+08:00",
            "workflow_finished_at": "2026-10-20T06:16:23.360+08:00",
            "workflow_elapsed_seconds": 4648.642,
            "windows_task_ids": [f"win-{index}" for index in range(21)],
            "mac_task_ids": [f"mac-{index}" for index in range(3)],
            "windows_host_wall_seconds": 86.094,
            "mac_host_wall_seconds": 94.985,
            "windows_attempted_audio_seconds": 5314.333,
            "mac_attempted_audio_seconds": 532.733,
            "windows_audio_seconds_per_wall_second": 61.7271,
            "mac_audio_seconds_per_wall_second": 5.6086,
            "windows_finished_at": "2026-10-20T06:14:39.804+08:00",
            "mac_finished_at": "2026-10-20T06:14:48.688+08:00",
            "final_queue_remaining": 0,
            "anomalies": [
                "Windows/CUDA Whisper-JA 760M model-load timeout at 2026-10-20T05:00:14.040+08:00.",
                "Mac remote result readback stalled; next ASR dispatch at 2026-10-20T06:04:30.466+08:00 after 3856.426s (64.274 min).",
                "Prior Windows batch recorded 6 failed tasks; later checkpoint runs resolved the full 29-task input set.",
                "The outer timeline state last updated at 2026-10-20T05:51:34.465+08:00; V3 prompt and parent GPT submitted receipts continued later and were reconciled from their own evidence.",
                "Final successful dispatch ended Windows at 2026-10-20T06:14:39.804+08:00 and Mac at 2026-10-20T06:14:48.688+08:00; the measured tail is 8.884s with no remaining queue.",
            ],
        },
    )
    write_json(
        run_roots[0] / "asr_work" / "distributed_mac_recovery_receipt.json",
        {
            "recovered_at": "2026-10-20T06:03:28.299+08:00",
            "job_id": "08049688beaafe2a",
            "host": "mac/mps",
            "task_id": "b2ba5a417da931c1",
            "source_name": "V1-0021_GJ7OxAZHT8M.wav",
            "status": "complete",
            "reason": "Remote result.json confirmed task completion while local result.tar remained empty.",
        },
    )
    terminal_log_path = run_roots[1] / "asr-terminal.json"
    write_json(
        terminal_log_path,
        {
            "root_dir": str(run_roots[1]),
            "workflow_started_at": "2026-10-20T05:36:08.206+08:00",
            "workflow_finished_at": "2026-10-20T05:36:17.095+08:00",
            "workflow_elapsed_seconds": 8.889,
            "merged_markdown_prompts": ["prompt.md"],
            "results": [{"video_id": "4aAOcJP1ogo"}],
            "distributed_asr": {
                "status": "complete_with_low_quality",
                "required": 65,
                "resolved_count": 65,
                "remaining_count": 0,
                "terminal_missing_count": 0,
                "manifest": str(run_roots[1] / "distributed_asr_run.json"),
            },
        },
    )
    write_json(
        run_roots[1] / "asr_log_receipt.json",
        {"path": str(terminal_log_path)},
    )
    write_json(
        run_roots[1] / "distributed_asr_run.json",
        {
            "resumed_count": 65,
            "assignments": {"windows": [], "mac": []},
            "queue_remaining_count": 0,
        },
    )

    aggregate_root = batch_root / "gpt_batch_41_42"
    write_json(
        aggregate_root / "run_manifest.json",
        {"batch_id": "batch-41-42", "included_timelines": [41, 42], "source_video_ids": all_ids},
    )
    write_json(
        aggregate_root / "biliup_v3_context.json",
        {"complete": True, "source_video_ids": all_ids, "items": [context_item(source_id) for source_id in all_ids]},
    )
    (aggregate_root / "网页版GPT大搜歌提示词_V3.md").write_text(context_text(all_ids), encoding="utf-8")
    write_json(
        aggregate_root / "chatgpt_send_receipt.json",
        {"status": "submitted", "job_id": "batch-gpt-job", "http_status": 200, "finished_at": "2026-10-20T06:48:04.859+08:00"},
    )
    manifest = {
        "batch_id": "batch-41-42",
        "started_at": "2026-10-20T04:58:53.662+08:00",
        "state": "completed",
        "runs": [
            {"timeline_number": timeline, "run_root": str(run_root)}
            for timeline, run_root in zip((41, 42), run_roots, strict=True)
        ],
    }

    report_path = timeline_sop._write_batch_timing_report(batch_root, manifest)
    report = report_path.read_text(encoding="utf-8")
    assert "37:07" in report
    assert "36:46" in report
    assert "32:00" in report
    assert "5.346 秒" in report
    assert "2.526 秒" in report
    assert "来源 ID 顺序与父批次输入完全一致：是" in report
    assert "合并 V3 正文包含全部 5 个来源 ID：是" in report
    assert "必需字段覆盖 Timeline 41 2/2; Timeline 42 3/3；各自完整：是" in report
    assert "父批次 V3 命名上下文必需字段覆盖：5/5；上下文完整且顺序匹配：是" in report
    assert "Timeline 41：GPT submitted：是；job=`batch-gpt-job`" in report
    assert "Timeline 42：GPT submitted：是；job=`batch-gpt-job`" in report
    assert "父批次 GPT receipt submitted：是；覆盖本批全部来源且可作为子提交证据：是" in report
    assert "GPT 提交单独列出，不并入 Resolve→Biliup 用时" in report
    assert "4648.642 秒（01:17:28）" in report
    assert "2240.907 秒（00:37:20）" in report
    assert "8.889 秒（00:00:08）" in report
    assert "检查点复用 65 项" in report
    assert "Windows 当前分配 0 项" in report
    assert "Mac 当前分配 0 项" in report
    assert "3856.426s (64.274 min)" in report
    assert "Windows/CUDA Whisper-JA 760M model-load timeout" in report
    assert "Mac remote result readback stalled" in report
    assert "Remote result.json confirmed task completion while local result.tar remained empty" in report
    assert "Windows/CUDA 的 60 秒模型加载失败是早期单项异常" in report
    assert "失败后立即无次数上限重读同一 output" in report
    assert "5314.333 音频秒" in report
    assert "532.733 音频秒" in report
    assert "2/2 attempts" in report
    assert "5s" in report
    assert "依 SOP 列为待核信号，不直接判为正常" in report
    assert "64.274 分钟恢复长尾，属于已修复的恢复器异常" in report
    assert "提示词生成不作为 GPT 完成态" in report

    single_state = json.loads((run_roots[0] / "timeline_sop_state.json").read_text(encoding="utf-8"))
    single_report_path = timeline_sop._write_timing_report(types.SimpleNamespace(state=single_state), run_roots[0])
    single_report = single_report_path.read_text(encoding="utf-8")
    assert "已恢复的历史失败尝试" in single_report
    assert "台账状态滞后，后续 ASR/GPT 回执已完成对账" in single_report
    assert "末次双机完成回执及尾差" in single_report
    assert "后续检查点已恢复至 29/29，缺失 0、队列 0" in single_report
    assert "待查异常：" not in single_report


def test_batch_timing_report_accepts_separate_child_gpt_submissions(tmp_path: Path):
    batch_root = tmp_path / "_batches" / "batch-43-44"
    batch_root.mkdir(parents=True)
    run_roots = [tmp_path / "Timeline43", tmp_path / "Timeline44"]
    source_sets = [["AAAAAAAAAAA", "BBBBBBBBBBB"], ["CCCCCCCCCCC"]]

    def write_json(path: Path, value: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def context_item(source_id: str) -> dict[str, str]:
        return {
            "video_id": source_id,
            "original_title": f"Title-{source_id}",
            "app_template": f"Template-{source_id}",
            "resolved_title_skeleton": f"Skeleton-{source_id}",
        }

    def context_text(source_ids: list[str]) -> str:
        return " ".join(
            value
            for source_id in source_ids
            for value in (
                source_id,
                context_item(source_id)["original_title"],
                context_item(source_id)["app_template"],
                context_item(source_id)["resolved_title_skeleton"],
            )
        )

    for timeline, run_root, source_ids in zip((43, 44), run_roots, source_sets, strict=True):
        run_root.mkdir(parents=True)
        write_json(
            run_root / "timeline_sources.json",
            {"timeline_number": timeline, "sources": [{"video_id": source_id} for source_id in source_ids]},
        )
        write_json(
            run_root / "timeline_sop_state.json",
            {
                "started_at": "2026-10-21T02:00:00+08:00",
                "lanes": {"biliup_import": {"state": "completed", "finished_at": "2026-10-21T02:10:00+08:00"}},
            },
        )
        (run_root / "网页版GPT大搜歌提示词_V3.md").write_text(context_text(source_ids), encoding="utf-8")
        write_json(
            run_root / "biliup_v3_context.json",
            {"complete": True, "source_video_ids": source_ids, "items": [context_item(source_id) for source_id in source_ids]},
        )
        write_json(
            run_root / "chatgpt_send_receipt.json",
            {
                "status": "submitted",
                "job_id": f"timeline-{timeline}-job",
                "http_status": 200,
                "finished_at": f"2026-10-21T02:{timeline - 30:02d}:00+08:00",
            },
        )

    manifest = {
        "batch_id": "batch-43-44",
        "started_at": "2026-10-21T02:00:00+08:00",
        "state": "completed",
        "runs": [
            {"timeline_number": timeline, "run_root": str(run_root)}
            for timeline, run_root in zip((43, 44), run_roots, strict=True)
        ],
    }

    report = timeline_sop._write_batch_timing_report(batch_root, manifest).read_text(encoding="utf-8")
    assert "## Timeline 43,44 提示词与网页 GPT 覆盖" in report
    assert "必需字段覆盖 Timeline 43 2/2; Timeline 44 1/1；各自完整：是" in report
    assert "本轮网页 GPT 子时间线 submitted：2/2" in report
    assert "Timeline 43：GPT submitted：是；job=`timeline-43-job`；HTTP=200" in report
    assert "Timeline 44：GPT submitted：是；job=`timeline-44-job`；HTTP=200" in report
    assert "父批次合并清单/提示词：本轮未使用；按子时间线提示词分别提交。" in report
    assert "父批次 GPT receipt：不适用（无父级合并提交）。" in report


def test_partial_terminal_notice_is_deferred_while_batch_will_resume(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "run-36"
    run_root.mkdir(parents=True)
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    batch_root = runs_root / "_batches" / "batch-36"
    batch_root.mkdir(parents=True)
    (run_root / "run_manifest.json").write_text(json.dumps({"batch_id": "batch-36"}), encoding="utf-8")
    (batch_root / "batch_manifest.json").write_text(
        json.dumps(
            {
                "state": "running",
                "runs": [{"run_root": str(run_root), "state": "running", "exit_code": None}],
            }
        ),
        encoding="utf-8",
    )
    notices: list[str] = []
    monkeypatch.setattr(timeline_sop, "send_feishu_text", lambda message: notices.append(message) or True)
    ledger = timeline_sop.RunLedger(run_root, 36)
    ledger.state.update(terminal="partial", finished_at=timeline_sop._stamp())

    assert timeline_sop._notify_timeline_terminal(ledger, run_root) is False
    assert notices == []
    log = (run_root / "logs" / "automatic_resume.jsonl").read_text(encoding="utf-8")
    assert "suppress_premature_partial_terminal_notice" in log


def test_resolve_exit_notice_is_sent_once(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "run-36"
    (run_root / "logs").mkdir(parents=True)
    (run_root / "run_manifest.json").write_text(
        json.dumps({"timeline_number": 36, "started_at": "2026-10-15T02:56:50+08:00"}),
        encoding="utf-8",
    )
    notices: list[str] = []
    monkeypatch.setattr(timeline_sop, "send_feishu_text", lambda message: notices.append(message) or True)

    assert timeline_sop._notify_resolve_exit_once(run_root, details="自动恢复已开始") is True
    assert timeline_sop._notify_resolve_exit_once(run_root, details="自动恢复已开始") is False
    assert len(notices) == 1
    assert "达芬奇异常退出，自动恢复中" in notices[0]
    receipt = json.loads((run_root / "logs" / "resolve_exit_notice.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "sent"


@pytest.mark.parametrize(
    ("stdout", "returncode", "expected"),
    [
        (b"", 0, None),
        (b"INFO: No tasks are running which match the specified criteria.\r\n", 0, False),
        (b'"Resolve.exe","1234","Console","1","100,000 K"\r\n', 0, True),
        (b"", 1, None),
    ],
)
def test_resolve_process_probe_distinguishes_absent_from_failed_probe(
    monkeypatch,
    stdout: bytes,
    returncode: int,
    expected: bool | None,
):
    monkeypatch.setattr(timeline_sop.os, "name", "nt")
    monkeypatch.setattr(
        timeline_sop.subprocess,
        "run",
        lambda *_args, **_kwargs: types.SimpleNamespace(stdout=stdout, returncode=returncode),
    )

    assert timeline_sop._resolve_application_alive() is expected


def test_resolve_output_reconciliation_restores_completed_checkpoint(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "run-36"
    run_root.mkdir()
    output_root = tmp_path / "render"
    source_name = "[2026-10-14][I1evQrOVMDA] singing.mp4"
    folder_name = Path(source_name).stem
    source_folder = output_root / folder_name
    source_folder.mkdir(parents=True)
    output = source_folder / f"V1-0001_{Path(source_name).stem}.mp4"
    output.write_bytes(b"rendered")
    (run_root / "timeline_sources.json").write_text(
        json.dumps(
            {"sources": [{"video_id": "I1evQrOVMDA", "source_name": source_name, "folder_name": folder_name, "event_numbers": [1]}]}
        ),
        encoding="utf-8",
    )
    (run_root / "source_import_plan.json").write_text(json.dumps({"sources": []}), encoding="utf-8")
    monkeypatch.setattr(timeline_sop, "RENDER_OUTPUT_ROOT", output_root)
    monkeypatch.setattr(timeline_sop, "_ffprobe_resolve_output", lambda _path: True)
    render_state = {
        "render_state": "failed",
        "render_error": "stale observer failure",
        "render_job_status": {"JobStatus": "Complete", "CompletionPercentage": 100},
    }

    result = timeline_sop._reconcile_completed_resolve_outputs(run_root, render_state)

    saved = json.loads((run_root / "resolve_render_state.json").read_text(encoding="utf-8"))
    assert result["status"] == "passed"
    assert result["expected_outputs"] == result["valid_outputs"] == 1
    assert saved["render_state"] == "completed"
    assert saved["render_error"] is None
    assert saved["render_reconciled_prior_errors"] == ["stale observer failure"]
    assert (run_root / "logs" / "resolve_output_reconciliation.json").is_file()


def test_resolve_output_reconciliation_does_not_complete_when_output_is_missing(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "run-36"
    run_root.mkdir()
    monkeypatch.setattr(timeline_sop, "RENDER_OUTPUT_ROOT", tmp_path / "render")
    monkeypatch.setattr(timeline_sop, "_ffprobe_resolve_output", lambda _path: True)
    (run_root / "timeline_sources.json").write_text(
        json.dumps(
            {"sources": [{"video_id": "I1evQrOVMDA", "source_name": "[2026-10-14][I1evQrOVMDA] singing.mp4", "folder_name": "singing", "event_numbers": [1]}]}
        ),
        encoding="utf-8",
    )
    (run_root / "source_import_plan.json").write_text(json.dumps({"sources": []}), encoding="utf-8")

    result = timeline_sop._reconcile_completed_resolve_outputs(
        run_root,
        {"render_state": "failed", "render_job_status": {"JobStatus": "Complete", "CompletionPercentage": 100}},
    )

    assert result["status"] == "not_reconciled"
    assert not (run_root / "resolve_render_state.json").exists()


def test_prepare_publish_and_send_returns_existing_submission_without_opening_tab(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "run-36"
    run_root.mkdir()
    receipt = {"status": "submitted", "job_id": "job-already-submitted", "prompt_path": "prompt.md"}
    (run_root / "chatgpt_send_receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    monkeypatch.setattr(timeline_sop, "_prepare_publish_and_send_locked", lambda **_kwargs: pytest.fail("duplicate GPT handoff"))
    monkeypatch.setattr(timeline_sop, "_notify_gpt_submission_once", lambda *_args: False)

    result = timeline_sop._prepare_publish_and_send(
        timeline_number=36,
        run_root=run_root,
        sources=[],
        asr_summary={},
        state_path=run_root / "gpt_handoff_state.json",
        local_config_root=tmp_path,
        run_started=datetime.now().astimezone(),
    )

    assert result["status"] == "submitted"
    assert result["job_id"] == "job-already-submitted"
    assert not (run_root / "chatgpt_tab_prepare_receipt.json").exists()


def test_gpt_submission_lock_is_shared_across_run_roots(tmp_path: Path, monkeypatch):
    lock_path = tmp_path / "bridge" / "timeline_sop_submission.lock"
    monkeypatch.setattr(timeline_sop, "GPT_SUBMISSION_GLOBAL_LOCK_PATH", lock_path)
    first_run = tmp_path / "timeline-70"
    second_run = tmp_path / "timeline-71"

    with timeline_sop._gpt_submission_file_lock(first_run):
        with pytest.raises(timeline_sop.GPTSubmissionInProgress):
            with timeline_sop._gpt_submission_file_lock(second_run):
                pytest.fail("a second timeline acquired the shared browser lock")


def test_resume_gpt_lane_does_not_depend_on_biliup_import_or_wait_for_gpt_answer(tmp_path: Path, monkeypatch):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "existing-run"
    run_root.mkdir(parents=True)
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
                "biliup_import": {"state": "partial"},
        },
        "manual_submission": "required_after_user_review",
    }
    (run_root / "timeline_sop_state.json").write_text(json.dumps(initial_state), encoding="utf-8")
    (run_root / "timeline_sources.json").write_text(
        json.dumps({"sources": [{"video_id": VIDEO_ID, "clip_date": "2026-10-10"}]}),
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
                "distributed_asr": {
                    "status": "complete",
                    "required": 0,
                    "resolved_count": 0,
                    "remaining_count": 0,
                    "terminal_missing_count": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    (run_root / "asr_log_receipt.json").write_text(json.dumps({"path": str(asr_log)}), encoding="utf-8")
    called: list[str] = []

    def fake_prepare(**kwargs):
        called.append("gpt")
        assert kwargs["timeline_number"] == 23
        assert "context" not in kwargs
        assert kwargs["run_started"].isoformat().startswith("2026-10-11T14:11:45.963")
        (run_root / "gpt_handoff_state.json").write_text(
            json.dumps(
                {
                    "github_state": "completed",
                    "chatgpt_state": "submitted",
                    "prompt_path": str(run_root / "网页版GPT大搜歌提示词_V3.md"),
                    "prompt_archive_path": str(
                        run_root / "published_prompts" / "网页版GPT大搜歌提示词_V3.md"
                    ),
                }
            ),
            encoding="utf-8",
        )
        (run_root / "chatgpt_send_receipt.json").write_text(
            json.dumps(
                {
                    "status": "submitted",
                    "job_id": "browser-job-23",
                    "prompt_path": str(run_root / "网页版GPT大搜歌提示词_V3.md"),
                    "prompt_archive_path": str(run_root / "published_prompts" / "网页版GPT大搜歌提示词_V3.md"),
                }
            ),
            encoding="utf-8",
        )
        return {
            "status": "submitted",
            "job_id": "browser-job-23",
            "prompt_path": run_root / "网页版GPT大搜歌提示词_V3.md",
            "prompt_archive_path": run_root / "published_prompts" / "网页版GPT大搜歌提示词_V3.md",
        }

    monkeypatch.setattr(timeline_sop, "_prepare_publish_and_send", fake_prepare)

    assert timeline_sop.resume_timeline_gpt(run_root) == 0
    state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert called == ["gpt"]
    assert state["lanes"]["biliup_import"]["state"] == "partial"
    assert state["lanes"]["private_publish_and_web_gpt"]["state"] == "completed"
    assert state["independent_lines"]["asr_to_gpt"]["state"] == "completed"
    assert state["independent_lines"]["resolve_to_biliup"]["state"] == "partial"
    assert state["independent_lines"]["asr_to_gpt"]["local_prompt_path"].endswith(
        "网页版GPT大搜歌提示词_V3.md"
    )
    assert state["independent_lines"]["asr_to_gpt"]["private_archive_prompt_path"].endswith(
        "published_prompts\\网页版GPT大搜歌提示词_V3.md"
    )
    assert state["automatic_submission_called"] is False
    assert state["terminal"] == "partial"


@pytest.mark.parametrize("status", ["not_sent", "failed_before_send", "rejected_by_server"])
def test_gpt_send_retries_only_explicit_no_submission_statuses(status: str):
    assert timeline_sop._gpt_send_recovery_disposition({"status": status}, {}) == "retry"


def test_gpt_send_job_id_overrides_later_no_send_status():
    assert timeline_sop._gpt_send_recovery_disposition(
        {"status": "not_sent", "job_id": "job-123"}, {}
    ) == "reconcile"
    assert timeline_sop._gpt_send_recovery_disposition(
        {"status": "failed_before_send"},
        {"chatgpt_state": "failed_before_send", "chatgpt_job_id": "job-456"},
    ) == "reconcile"


def test_gpt_receipt_selection_prefers_queued_job_over_later_not_sent(tmp_path: Path):
    attempts_dir = tmp_path / "chatgpt_send_attempts"
    attempts_dir.mkdir()
    queued = {"status": "queued", "job_id": "job-queued"}
    not_sent = {"status": "not_sent", "error": "tab did not become ready"}
    (attempts_dir / "attempt-001-queued.json").write_text(json.dumps(queued), encoding="utf-8")
    (attempts_dir / "attempt-002-not_sent.json").write_text(json.dumps(not_sent), encoding="utf-8")

    assert timeline_sop._latest_gpt_send_attempt(tmp_path) == queued
    assert timeline_sop._select_gpt_send_receipt(tmp_path, not_sent) == queued


def test_gpt_receipt_selection_reads_submitted_handoff_archive(tmp_path: Path):
    attempts_dir = tmp_path / "gpt_handoff_attempts"
    attempts_dir.mkdir()
    submitted = {"chatgpt_state": "submitted", "chatgpt_job_id": "job-confirmed"}
    (attempts_dir / "attempt-001-submitted.json").write_text(json.dumps(submitted), encoding="utf-8")
    later_not_sent = {"status": "not_sent", "error": "stale later snapshot"}

    selected = timeline_sop._select_gpt_send_receipt(tmp_path, later_not_sent)

    assert selected["status"] == "submitted"
    assert selected["job_id"] == "job-confirmed"


def test_gpt_receipt_selection_keeps_confirmed_root_submission(tmp_path: Path):
    attempts_dir = tmp_path / "chatgpt_send_attempts"
    attempts_dir.mkdir()
    (attempts_dir / "attempt-001-queued.json").write_text(
        json.dumps({"status": "queued", "job_id": "job-older"}), encoding="utf-8"
    )
    submitted = {"status": "submitted", "job_id": "job-confirmed"}

    assert timeline_sop._select_gpt_send_receipt(tmp_path, submitted) == submitted


@pytest.mark.parametrize("timeout_details", [
    {"error_code": "handoff_timeout"},
    {"error_code": "offer_ack_timeout"},
    {"error": "The extension did not acknowledge the offered job; no prompt submission was confirmed"},
])
def test_gpt_send_retries_one_bridge_confirmed_pre_send_timeout(tmp_path, monkeypatch, timeout_details):
    from scripts import chatgpt_web_bridge

    monkeypatch.setattr(chatgpt_web_bridge, "load_bridge_settings", lambda _root: {"base_url": "local"})
    snapshot = {"status": "failed_before_send", **timeout_details}
    monkeypatch.setattr(chatgpt_web_bridge, "read_default_browser_job_status", lambda _base, _job: snapshot)

    first, disposition = timeline_sop._reconcile_gpt_send_receipt(tmp_path, {"job_id": "first"})
    assert disposition == "retry"
    timeline_sop._archive_retryable_gpt_receipt(tmp_path, first)
    timeline_sop._archive_retryable_gpt_receipt(tmp_path, first)
    assert len(list((tmp_path / "chatgpt_send_attempts").glob("*.json"))) == 1

    _, disposition = timeline_sop._reconcile_gpt_send_receipt(tmp_path, {"job_id": "second"})
    assert disposition == "pre_send_recovery_exhausted"

    snapshot["status"] = "unknown_or_failed"
    _, disposition = timeline_sop._reconcile_gpt_send_receipt(tmp_path, {"job_id": "uncertain"})
    assert disposition == "reconcile"


@pytest.mark.parametrize("status", ["queued", "sending", "submitting", "unknown_or_failed", ""])
def test_ambiguous_gpt_send_status_requires_exact_job_reconciliation(status: str):
    receipt = {"status": status, "job_id": "job-123"} if status else {"job_id": "job-123"}
    assert timeline_sop._gpt_send_recovery_disposition(receipt, {}) == "reconcile"
    assert timeline_sop._gpt_send_recovery_disposition(None, {"chatgpt_state": "unknown_or_failed"}) == "reconcile"


def test_finished_ambiguous_gpt_receipt_expires_without_authorizing_retry():
    receipt = {
        "status": "unknown_or_failed",
        "job_id": "job-123",
        "started_at": 990.0,
        "finished_at": 999.0,
    }

    assert timeline_sop._gpt_send_confirmation_expired(receipt, {}, now_epoch=1000.0)
    assert timeline_sop._gpt_send_recovery_disposition(receipt, {}) == "reconcile"
    assert timeline_sop._gpt_result_is_terminal({"status": "unknown_or_failed"})


def test_gpt_reconciliation_deadline_is_bounded_and_never_retries_ambiguous_send():
    fresh = {"status": "sending", "job_id": "job-123", "started_at": 950.0}
    expired = {"status": "sending", "job_id": "job-123", "started_at": 900.0}
    confirmed_unsent = {"status": "failed_before_send", "job_id": "job-456", "started_at": 800.0}

    assert not timeline_sop._gpt_send_confirmation_expired(fresh, {}, now_epoch=1000.0)
    assert timeline_sop._gpt_send_confirmation_expired(expired, {}, now_epoch=1000.0)
    assert not timeline_sop._gpt_send_confirmation_expired(confirmed_unsent, {}, now_epoch=1000.0)
    assert not timeline_sop._gpt_result_is_terminal({"status": "sending"})


def test_gpt_send_without_any_prior_attempt_is_new():
    assert timeline_sop._gpt_send_recovery_disposition(None, None) == "new"
    assert timeline_sop._gpt_send_recovery_disposition(
        {"status": "submitted", "job_id": "job-123"}, {}
    ) == "submitted"
    assert timeline_sop._gpt_send_recovery_disposition(None, {"chatgpt_state": "submitted"}) == "reconcile"


def test_read_default_browser_job_status_reads_only_the_requested_job(monkeypatch):
    requested: dict[str, object] = {}

    def fake_urlopen(request, timeout):
        requested["url"] = request.full_url
        requested["timeout"] = timeout
        return FakeResponse({"job_id": "job-123", "status": "submitted", "submission_proof": "proof"})

    monkeypatch.setattr(bridge, "urlopen", fake_urlopen)
    result = bridge.read_default_browser_job_status("http://127.0.0.1:18765", "job-123")

    assert requested["url"] == "http://127.0.0.1:18765/jobs/job-123"
    assert result["status"] == "submitted"
    assert result["job_id"] == "job-123"


def test_find_recent_default_browser_job_ids_filters_by_timeline_and_attempt_time(monkeypatch):
    requested: dict[str, object] = {}

    def fake_urlopen(request, timeout):
        requested["url"] = request.full_url
        return FakeResponse(
            {
                "events": [
                    {
                        "event": "runner_job_queued",
                        "timestamp": "2026-10-14T19:01:00+00:00",
                        "timeline_number": 36,
                        "job_id": "current-job",
                    },
                    {
                        "event": "runner_job_queued",
                        "timestamp": "2026-10-14T18:59:00+00:00",
                        "timeline_number": 36,
                        "job_id": "old-job",
                    },
                    {
                        "event": "runner_job_queued",
                        "timestamp": "2026-10-14T19:02:00+00:00",
                        "timeline_number": 35,
                        "job_id": "other-timeline-job",
                    },
                ]
            }
        )

    monkeypatch.setattr(bridge, "urlopen", fake_urlopen)
    candidates = bridge.find_recent_default_browser_job_ids(
        "http://127.0.0.1:18765", 36, "2026-10-15T03:00:00+08:00"
    )

    assert requested["url"] == "http://127.0.0.1:18765/diagnostics?limit=200"
    assert candidates == ["current-job"]


def test_reconcile_gpt_receipt_updates_exact_job_without_creating_another(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "run"
    (run_root / "logs").mkdir(parents=True)
    original = {"status": "unknown_or_failed", "job_id": "job-123", "automatic_retry": False}
    (run_root / "chatgpt_send_receipt.json").write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(bridge, "load_bridge_settings", lambda _root: {"base_url": "http://127.0.0.1:18765"})
    monkeypatch.setattr(
        bridge,
        "read_default_browser_job_status",
        lambda _base, job_id: {"job_id": job_id, "status": "submitted", "submission_proof": "proof"},
    )

    updated, disposition = timeline_sop._reconcile_gpt_send_receipt(run_root, original)

    assert disposition == "submitted"
    assert updated["job_id"] == "job-123"
    assert updated["submission_proof"] == "proof"
    saved = json.loads((run_root / "chatgpt_send_receipt.json").read_text(encoding="utf-8"))
    assert saved["status"] == "submitted"
    assert json.loads((run_root / "logs" / "gpt_reconciliation.jsonl").read_text(encoding="utf-8"))["job_id"] == "job-123"


def test_reconcile_recovers_missing_job_id_from_unique_diagnostic_event(tmp_path: Path, monkeypatch):
    run_root = tmp_path / "run"
    (run_root / "logs").mkdir(parents=True)
    (run_root / "run_manifest.json").write_text(
        json.dumps({"timeline_number": 36, "started_at": "2026-10-15T03:00:00+08:00"}),
        encoding="utf-8",
    )
    original = {
        "status": "unknown_or_failed",
        "timeline_number": 36,
        "started_at": "2026-10-15T03:01:00+08:00",
    }
    (run_root / "chatgpt_send_receipt.json").write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(bridge, "load_bridge_settings", lambda _root: {"base_url": "http://127.0.0.1:18765"})
    monkeypatch.setattr(bridge, "find_recent_default_browser_job_ids", lambda *_args, **_kwargs: ["recovered-job"])
    monkeypatch.setattr(
        bridge,
        "read_default_browser_job_status",
        lambda _base, job_id: {"job_id": job_id, "status": "submitted", "submission_proof": "proof"},
    )

    updated, disposition = timeline_sop._reconcile_gpt_send_receipt(run_root, original)

    assert disposition == "submitted"
    assert updated["job_id"] == "recovered-job"
    assert updated["job_id_recovered_from_diagnostics"] is True


def test_interrupted_resolve_plan_preserves_valid_imported_clips_and_excludes_short_events(tmp_path: Path):
    output_root = tmp_path / "rendered"
    imported_dir = output_root / "[2026-10-10][sourceA]"
    pending_dir = output_root / "[2026-10-10][sourceB]"
    imported_dir.mkdir(parents=True)
    pending_dir.mkdir(parents=True)
    valid_one = imported_dir / "V1-0001_[2026-10-10][sourceA].mp4"
    valid_two = imported_dir / "V1-0002_[2026-10-10][sourceA].mp4"
    corrupt = pending_dir / "V1-0003_[2026-10-10][sourceB].mp4"
    for path in (valid_one, valid_two, corrupt):
        path.write_bytes(b"media")
    source_groups = [
        {"video_id": "sourceA", "source_name": "[2026-10-10][sourceA]", "target_dir": str(imported_dir)},
        {"video_id": "sourceB", "source_name": "[2026-10-10][sourceB]", "target_dir": str(pending_dir)},
    ]
    items = [
        {"video_id": "sourceA", "source_name": "[2026-10-10][sourceA]", "start_frame": 0, "end_frame": 10},
        {"video_id": "sourceA", "source_name": "[2026-10-10][sourceA]", "start_frame": 10, "end_frame": 20},
        {"video_id": "sourceB", "source_name": "[2026-10-10][sourceB]", "start_frame": 20, "end_frame": 30},
        {"video_id": "sourceB", "source_name": "[2026-10-10][sourceB]", "start_frame": 30, "end_frame": 40},
        {"video_id": "sourceB", "source_name": "[2026-10-10][sourceB]", "start_frame": 40, "end_frame": 50},
    ]

    probed_paths = []

    def probe_pending_output(path: Path) -> bool:
        probed_paths.append(path)
        return path != corrupt

    result = batch_resolve_worker._plan_interrupted_render_ranges(
        items,
        source_groups,
        render_output_root=output_root,
        imported_video_ids={"sourceA"},
        excluded_event_numbers={5},
        probe_output=probe_pending_output,
    )

    assert probed_paths == [corrupt.resolve()]
    assert result["valid_outputs"] == [str(valid_one.resolve()), str(valid_two.resolve())]
    assert result["invalid_outputs"] == [str(corrupt.resolve())]
    assert result["missing_outputs"] == [
        str(corrupt.resolve()),
        str((pending_dir / "V1-0004_[2026-10-10][sourceB].mp4").resolve()),
    ]
    assert [(item["start_index"], item["end_index"], item["video_id"]) for item in result["ranges"]] == [
        (3, 4, "sourceB")
    ]
    assert valid_one.is_file() and valid_two.is_file() and corrupt.is_file()


def test_interrupted_resolve_plan_uses_full_edl_source_name_when_resolve_name_is_truncated(tmp_path: Path):
    output_root = tmp_path / "rendered"
    full_source_name = "[2026-10-10][sourceA] Mr.Children clip.mp4"
    truncated_resolve_name = "[2026-10-10][sourceA] Mr"
    folder_name = Path(full_source_name).stem
    target_dir = output_root / folder_name
    target_dir.mkdir(parents=True)
    valid_output = target_dir / f"V1-0001_{folder_name}.mp4"
    valid_output.write_bytes(b"valid render")
    source_groups = [
        {
            "video_id": "sourceA",
            "source_name": full_source_name,
            "target_dir": str(target_dir),
        }
    ]
    items = [
        {
            "video_id": "sourceA",
            "source_name": truncated_resolve_name,
            "start_frame": 0,
            "end_frame": 10,
        }
    ]

    result = batch_resolve_worker._plan_interrupted_render_ranges(
        items,
        source_groups,
        render_output_root=output_root,
        imported_video_ids={"sourceA"},
        probe_output=lambda path: path == valid_output,
    )

    assert result["valid_outputs"] == [str(valid_output.resolve())]
    assert result["invalid_outputs"] == []
    assert result["missing_outputs"] == []
    assert result["ranges"] == []


def test_interrupted_resolve_plan_preserves_extensionless_source_name_with_period_and_tags(tmp_path: Path):
    output_root = tmp_path / "rendered"
    source_name_with_extension = "[2026-10-24][sourceA] Yadokari. #vtuber #歌枠.mp4"
    saved_source_name = Path(source_name_with_extension).stem
    target_dir = output_root / saved_source_name
    target_dir.mkdir(parents=True)
    valid_output = target_dir / f"V1-0001_{saved_source_name}.mp4"
    valid_output.write_bytes(b"valid render")
    source_groups = [
        {
            "video_id": "sourceA",
            "source_name": saved_source_name,
            "target_dir": str(target_dir),
        }
    ]
    items = [
        {
            "video_id": "sourceA",
            "source_name": "[2026-10-24][sourceA] Yadokari",
            "start_frame": 0,
            "end_frame": 10,
        }
    ]

    result = batch_resolve_worker._plan_interrupted_render_ranges(
        items,
        source_groups,
        render_output_root=output_root,
        imported_video_ids={"sourceA"},
        probe_output=lambda path: path == valid_output,
    )

    assert result["valid_outputs"] == [str(valid_output.resolve())]
    assert result["invalid_outputs"] == []
    assert result["missing_outputs"] == []
    assert result["ranges"] == []


def test_interrupted_resolve_uses_full_timeline_job_only_without_existing_outputs():
    plan = {
        "valid_outputs": ["E:/clip/a/source/V1-0001.mp4"],
        "invalid_outputs": [],
        "missing_outputs": ["E:/clip/a/source/V1-0002.mp4"],
    }

    assert not batch_resolve_worker._can_recover_as_one_full_timeline_job(
        plan,
        imported_video_ids=set(),
        excluded_event_numbers=set(),
    )
    assert batch_resolve_worker._can_recover_as_one_full_timeline_job(
        {"valid_outputs": [], "invalid_outputs": [], "missing_outputs": ["missing.mp4"]},
        imported_video_ids=set(),
        excluded_event_numbers=set(),
    )
    assert not batch_resolve_worker._can_recover_as_one_full_timeline_job(
        {"valid_outputs": [], "invalid_outputs": ["corrupt.mp4"], "missing_outputs": ["missing.mp4"]},
        imported_video_ids=set(),
        excluded_event_numbers=set(),
    )
    assert not batch_resolve_worker._can_recover_as_one_full_timeline_job(
        plan,
        imported_video_ids={"sourceA"},
        excluded_event_numbers=set(),
    )
    assert not batch_resolve_worker._can_recover_as_one_full_timeline_job(
        plan,
        imported_video_ids=set(),
        excluded_event_numbers={12},
    )
    assert not batch_resolve_worker._can_recover_as_one_full_timeline_job(
        {"valid_outputs": ["existing.mp4"], "invalid_outputs": [], "missing_outputs": []},
        imported_video_ids=set(),
        excluded_event_numbers=set(),
    )


@pytest.mark.parametrize(
    ("send_status", "handoff_status", "attempt_suffix", "expect_send"),
    [
        ("not_sent", "failed_before_send", "not_sent", True),
        ("rejected_by_server", "rejected_by_server", "rejected_by_server", True),
        ("unknown_or_failed", "unknown_or_failed", "unknown_or_failed", False),
        (None, "unknown_or_failed", "unknown_or_failed", False),
        (None, "submitted", "submitted", False),
    ],
)
def test_resume_gpt_lane_retries_only_confirmed_unsent_attempts(
    tmp_path: Path,
    monkeypatch,
    send_status: str | None,
    handoff_status: str,
    attempt_suffix: str,
    expect_send: bool,
):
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
                "distributed_asr": {
                    "status": "complete",
                    "required": 0,
                    "resolved_count": 0,
                    "remaining_count": 0,
                    "terminal_missing_count": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    (run_root / "asr_log_receipt.json").write_text(json.dumps({"path": str(asr_log)}), encoding="utf-8")
    prompt_path = run_root / "网页版GPT大搜歌提示词_V3.md"
    prompt_path.write_text("prompt\n", encoding="utf-8")
    publish_target = str(run_root / "published_prompts")
    publish_receipt = {"pushed": True, "target": publish_target, "raw_links": [RAW_LINK]}
    handoff_state = {
        "github_state": "completed",
        "chatgpt_state": handoff_status,
        "github_target": publish_target,
        "github_raw_links": [RAW_LINK],
        "prompt_path": str(prompt_path),
        "prompt_archive_path": str(Path(publish_target) / prompt_path.name),
    }
    send_receipt = (
        {"status": send_status, "automatic_retry": False, "error": "browser confirmation missing"}
        if send_status is not None
        else None
    )
    (run_root / "github_publish_receipt.json").write_text(json.dumps(publish_receipt), encoding="utf-8")
    (run_root / "gpt_handoff_state.json").write_text(json.dumps(handoff_state), encoding="utf-8")
    if send_receipt is not None:
        (run_root / "chatgpt_send_receipt.json").write_text(json.dumps(send_receipt), encoding="utf-8")
    sibling_run = runs_root / "timeline-22"
    sibling_run.mkdir()
    (sibling_run / "timeline_sop_state.json").write_text(
        json.dumps(
            {
                "terminal": "completed",
                "finished_at": "2026-10-11T18:28:31.545+08:00",
                "required_lane_states": {
                    "resolve_export_render": "completed",
                    "asr": "completed",
                    "biliup_import": "completed",
                    "private_publish_and_web_gpt": "completed",
                },
            }
        ),
        encoding="utf-8",
    )
    (sibling_run / "chatgpt_send_receipt.json").write_text(
        json.dumps({"status": "submitted", "job_id": "browser-job-22"}), encoding="utf-8"
    )
    batch_root = runs_root / "_batches" / "batch-22-23"
    batch_root.mkdir(parents=True)
    (batch_root / "batch_manifest.json").write_text(
        json.dumps(
            {
                "schema": "timeline-number-sop-batch/v1",
                "batch_id": "batch-22-23",
                "requested_spec": "22,23",
                "started_at": original_start,
                "updated_at": original_start,
                "finished_at": original_start,
                "state": "partial",
                "runs": [
                    {
                        "timeline_number": 22,
                        "state": "partial",
                        "terminal": "partial",
                        "exit_code": 2,
                        "run_root": str(sibling_run),
                        "finished_at": original_start,
                    },
                    {
                        "timeline_number": 23,
                        "state": "partial",
                        "terminal": "partial",
                        "exit_code": 2,
                        "run_root": str(run_root),
                        "finished_at": original_start,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    called: list[str] = []

    def fake_prepare(**kwargs):
        called.append("send")
        assert kwargs["existing_handoff_state"] == handoff_state
        assert kwargs["existing_publish_result"] == publish_receipt
        (run_root / "chatgpt_send_receipt.json").write_text(
            json.dumps({"status": "submitted", "job_id": "browser-job-23"}), encoding="utf-8"
        )
        (run_root / "gpt_handoff_state.json").write_text(
            json.dumps(
                {
                    **handoff_state,
                    "chatgpt_state": "submitted",
                }
            ),
            encoding="utf-8",
        )
        return {
            "status": "submitted",
            "job_id": "browser-job-23",
            "prompt_path": prompt_path,
            "prompt_archive_path": Path(publish_target) / prompt_path.name,
        }

    monkeypatch.setattr(timeline_sop, "_prepare_publish_and_send", fake_prepare)

    if not expect_send:
        monkeypatch.setattr(
            timeline_sop,
            "_reconcile_gpt_send_receipt",
            lambda _run_root, receipt, _handoff_state=None: (receipt, "reconcile"),
        )
        monkeypatch.setattr(timeline_sop, "_finish_run", lambda _ledger, _run_root: 2)
        assert timeline_sop.resume_timeline_gpt(run_root) == 2
        assert called == []
        if send_receipt is not None:
            assert json.loads((run_root / "chatgpt_send_receipt.json").read_text(encoding="utf-8")) == send_receipt
        assert not (run_root / "chatgpt_send_attempts").exists()
        return

    assert timeline_sop.resume_timeline_gpt(run_root) == 0

    archive_root = "chatgpt_send_attempts" if send_receipt is not None else "gpt_handoff_attempts"
    archive = run_root / archive_root / f"attempt-001-{attempt_suffix}.json"
    archived = json.loads(archive.read_text(encoding="utf-8"))
    state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert archived == (send_receipt if send_receipt is not None else handoff_state)
    assert called == ["send"]
    assert state["terminal"] == "completed"
    assert state["independent_lines"]["asr_to_gpt"]["state"] == "completed"
    assert state["independent_lines"]["resolve_to_biliup"]["state"] == "completed"
    assert state["automatic_submission_called"] is False
    batch = json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))
    assert batch["state"] == "completed"
    assert [item["state"] for item in batch["runs"]] == ["completed", "completed"]
    assert [
        item["current"]["timeline_number"]
        for item in batch["continuation_history"][0]["reconciled_runs"]
    ] == [22, 23]
    sync_receipt = json.loads((run_root / "batch_manifest_sync_receipt.json").read_text(encoding="utf-8"))
    assert sync_receipt["status"] == "updated"
    repeated_sync = timeline_sop._sync_parent_batch_manifest_after_resume(run_root)
    assert repeated_sync["status"] == "already_current"
    assert len(json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))["continuation_history"]) == 1
    (sibling_run / "timeline_sop_state.json").unlink()
    missing_child_sync = timeline_sop._sync_parent_batch_manifest_after_resume(run_root)
    assert missing_child_sync["state"] == "partial"
    assert json.loads((batch_root / "batch_manifest.json").read_text(encoding="utf-8"))["state"] == "partial"
    events = [
        json.loads(line)
        for line in (run_root / "timeline_sop_events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    resume_start = next(
        event for event in events
        if event.get("lane") == "private_publish_and_web_gpt"
        and event.get("state") == "running"
    )
    assert "retrying the same private GPT prompt" in resume_start["detail"]


def test_resume_gpt_lane_recovers_a_failure_before_private_publish_without_repeating_processing(
    tmp_path: Path, monkeypatch
):
    runs_root = tmp_path / "runs"
    run_root = runs_root / "timeline-23"
    run_root.mkdir(parents=True)
    monkeypatch.setattr(timeline_sop, "RUNS_ROOT", runs_root)
    original_start = "2026-10-11T18:28:31.546+08:00"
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
                "lanes": {
                    "resolve_export_render": {"state": "completed"},
                    "asr": {"state": "completed"},
                    "biliup_import": {"state": "completed"},
                },
            }
        ),
        encoding="utf-8",
    )
    (run_root / "timeline_sources.json").write_text(
        json.dumps({"sources": [{"video_id": VIDEO_ID, "clip_date": "2026-10-10"}]}), encoding="utf-8"
    )
    asr_log = run_root / "asr-terminal.log"
    asr_log.write_text(
        json.dumps(
            {
                "root_dir": str(run_root),
                "workflow_finished_at": original_start,
                "workflow_elapsed_seconds": 63.5,
                "merged_markdown_prompts": ["prompt.md"],
                "results": [],
                "distributed_asr": {
                    "status": "complete",
                    "required": 0,
                    "resolved_count": 0,
                    "remaining_count": 0,
                    "terminal_missing_count": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    (run_root / "asr_log_receipt.json").write_text(json.dumps({"path": str(asr_log)}), encoding="utf-8")
    old_handoff = {"github_state": "starting", "chatgpt_state": "waiting", "updated_at": original_start}
    (run_root / "gpt_handoff_state.json").write_text(json.dumps(old_handoff), encoding="utf-8")
    called: list[dict[str, object]] = []

    def fake_prepare(**kwargs):
        called.append(kwargs)
        assert kwargs["existing_handoff_state"] is None
        assert kwargs["existing_publish_result"] is None
        (run_root / "gpt_handoff_state.json").write_text(
            json.dumps({"github_state": "completed", "chatgpt_state": "submitted"}), encoding="utf-8"
        )
        (run_root / "chatgpt_send_receipt.json").write_text(
            json.dumps({"status": "submitted", "job_id": "timeline-23-job", "prompt_path": "prompt.md"}),
            encoding="utf-8",
        )
        return {"status": "submitted", "job_id": "timeline-23-job", "prompt_path": "prompt.md"}

    monkeypatch.setattr(timeline_sop, "_prepare_publish_and_send", fake_prepare)

    assert timeline_sop.resume_timeline_gpt(run_root) == 0
    archived = json.loads((run_root / "gpt_handoff_attempts" / "attempt-001-waiting.json").read_text(encoding="utf-8"))
    state = json.loads((run_root / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert archived == old_handoff
    assert len(called) == 1
    assert state["lanes"]["asr"]["state"] == "completed"
    assert state["lanes"]["private_publish_and_web_gpt"]["state"] == "completed"
    assert state["terminal"] == "completed"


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


def test_startup_emits_copyable_supervision_prompt_card(tmp_path: Path, monkeypatch, capsys):
    copied_prompts = []
    monkeypatch.setenv("TIMELINE_COPY_SUPERVISION_PROMPT", "1")
    monkeypatch.setattr(timeline_sop, "_copy_supervision_prompt", copied_prompts.append)
    run_root = tmp_path / "Timeline32"
    run_root.mkdir()

    card_path = timeline_sop._emit_supervision_prompt_card(
        32,
        "2026-10-14T00:41:48+08:00",
        run_root,
        resuming=False,
    )

    card = card_path.read_text(encoding="utf-8")
    console = capsys.readouterr().out
    assert console == ""
    assert "时间线：32" in card
    assert "启动方式：按钮启动" in card
    assert "可直接转发：" in card
    copied, footer = card.split("可直接转发：\n", 1)[1].splitlines()
    assert str(run_root) in copied
    assert "docs\\timeline-number-sop.md" in copied
    assert copied.count("docs\\timeline-number-sop.md") == 1
    assert "遇到故障直接修复，从原检查点续跑，按实际回执验收" in copied
    assert len(copied) - len(str(run_root)) < 230
    assert footer == "========== 监督目标卡结束 =========="
    assert "AGENTS.md" not in copied
    assert copied_prompts == [copied]
    timeline_sop._emit_supervision_prompt_card(32, "2026-10-01T00:00:00+08:00", run_root, resuming=True)
    assert copied_prompts == [copied]


def test_persistent_asr_log_selection_uses_latest_retry(tmp_path: Path):
    console_path = tmp_path / "asr_wrapper_console.log"
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    first_log = log_dir / "first-attempt.log"
    latest_log = log_dir / "latest-attempt.log"
    first_log.write_text("first attempt", encoding="utf-8")
    latest_log.write_text("latest attempt", encoding="utf-8")
    console_path.write_text(
        f"Persistent log: {first_log}\nPersistent log: {latest_log}\n",
        encoding="utf-8",
    )

    assert timeline_sop._find_persistent_asr_log(console_path, log_dir) == latest_log


def test_terminal_moss_no_transcript_requires_completed_auto_language_review(tmp_path: Path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    console_path = tmp_path / "asr_wrapper_console.log"
    persistent_log = log_dir / "latest-attempt.log"
    console_path.write_text(f"Persistent log: {persistent_log}\n", encoding="utf-8")

    persistent_log.write_text(
        "MOSS returned no timestamped transcription segments after one language=auto review\n",
        encoding="utf-8",
    )
    assert timeline_sop._terminal_asr_no_transcript_detail(console_path, log_dir)

    persistent_log.write_text("MOSS returned no timestamped transcription segments\n", encoding="utf-8")
    assert timeline_sop._terminal_asr_no_transcript_detail(console_path, log_dir) is None


def test_submitted_gpt_receipt_emits_one_chinese_feishu_notice(tmp_path: Path, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(timeline_sop, "send_feishu_text", lambda text: sent.append(text) or True)
    run_started = datetime.fromisoformat("2026-10-14T00:41:48+08:00")
    submitted_at = datetime.fromisoformat("2026-10-14T01:19:35+08:00").timestamp()
    receipt = {
        "status": "submitted",
        "job_id": "timeline-32-job",
        "browser_submitted_at": submitted_at,
        "submission_proof": "chatgpt_api_2xx",
        "http_status": 200,
        "sent_link_count": 13,
        "prompt_path": str(tmp_path / "prompt.md"),
    }

    assert timeline_sop._notify_gpt_submission_once(tmp_path, 32, run_started, receipt)
    assert not timeline_sop._notify_gpt_submission_once(tmp_path, 32, run_started, receipt)

    assert len(sent) == 1
    assert "网页 GPT 提交成功" in sent[0]
    assert "HTTP=200" in sent[0]
    assert "链接数=13" in sent[0]
    assert "[时间线通知]" not in sent[0]
    notice_receipt = json.loads((tmp_path / "gpt_submission_notice.json").read_text(encoding="utf-8"))
    assert notice_receipt["status"] == "sent"
    assert notice_receipt["job_id"] == "timeline-32-job"


def test_failed_gpt_notice_retries_from_submitted_receipt_without_resending_prompt(tmp_path: Path, monkeypatch):
    sent: list[str] = []
    results = iter([False, True])

    def fake_send(text: str) -> bool:
        sent.append(text)
        return next(results)

    monkeypatch.setattr(timeline_sop, "send_feishu_text", fake_send)
    run_started = datetime.fromisoformat("2026-10-14T00:41:48+08:00")
    receipt = {
        "status": "submitted",
        "job_id": "timeline-32-job",
        "submission_proof": "chatgpt_api_2xx",
        "http_status": 200,
        "prompt_path": str(tmp_path / "prompt.md"),
    }

    assert not timeline_sop._notify_gpt_submission_once(tmp_path, 32, run_started, receipt)
    assert timeline_sop._notify_gpt_submission_once(tmp_path, 32, run_started, receipt)
    assert not timeline_sop._notify_gpt_submission_once(tmp_path, 32, run_started, receipt)

    assert len(sent) == 2
    notice_receipt = json.loads((tmp_path / "gpt_submission_notice.json").read_text(encoding="utf-8"))
    assert notice_receipt["status"] == "sent"
    assert notice_receipt["attempt_count"] == 2


def test_import_lane_terminal_check_requires_every_source_receipt():
    sources = [{"video_id": "source-a"}, {"video_id": "source-b"}]
    receipts = {
        "source-a": {"status": "completed"},
        "source-b": {"status": "completed_all_parts_excluded"},
    }

    assert timeline_sop._imports_terminal(sources, receipts)
    assert not timeline_sop._imports_terminal(sources, {"source-a": receipts["source-a"]})
    assert not timeline_sop._imports_terminal([], {})


def test_run_ledger_keeps_emoji_template_names_from_turning_success_into_failure(tmp_path: Path, monkeypatch):
    class StrictGbkConsole:
        encoding = "gbk"

        def __init__(self):
            self.output: list[str] = []

        def write(self, value: str) -> int:
            value.encode(self.encoding)
            self.output.append(value)
            return len(value)

        def flush(self):
            return None

    console = StrictGbkConsole()
    monkeypatch.setattr(timeline_sop.sys, "stdout", console)
    ledger = timeline_sop.RunLedger(tmp_path / "run", 31)

    ledger.record("biliup_import", "running", "template=明日夢かなえ 弾き語り🎸; parts=15")

    state = json.loads((tmp_path / "run" / "timeline_sop_state.json").read_text(encoding="utf-8"))
    assert state["lanes"]["biliup_import"]["detail"].endswith("parts=15")
    assert "\\U0001f3b8" in "".join(console.output)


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
            return [{"sessionId": "draft-18", "autoSubmitEnabled": self.automatic_submission}]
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
                        "autoSubmitEnabled": self.automatic_submission,
                    }
                ],
            }
        if name == "queue_session_videos":
            return {"queued": 2}
        if name == "list_upload_queue":
            return [
                {
                    "uid": 88,
                    "templateName": "【歌切】模板",
                    "fileName": f"V1-0001_[2026-10-10][{VIDEO_ID}] source.mp4",
                },
                {
                    "uid": 88,
                    "templateName": "【歌切】模板",
                    "fileName": f"V1-0002_[2026-10-10][{VIDEO_ID}] source.mp4",
                },
            ]
        raise AssertionError(f"unexpected Biliup tool call: {name}")


def test_biliup_import_uses_preview_route_and_verifies_queue_without_submission(tmp_path: Path, monkeypatch):
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    source_folder = tmp_path / Path(source_name).stem
    source_folder.mkdir()
    (source_folder / f"V1-0001_{Path(source_name).stem}.mp4").write_bytes(b"part one")
    (source_folder / f"V1-0002_{Path(source_name).stem}.mp4").write_bytes(b"part two")
    run_root = tmp_path / "run"
    run_root.mkdir()
    client = FakeBiliupClient()
    monkeypatch.setattr(BiliupMcpClient, "from_default_config", lambda: client)

    receipt = timeline_sop._import_source_files(
        88, VIDEO_ID, tmp_path, source_name, 2, "2026-10-10", run_root
    )

    assert receipt["status"] == "completed"
    assert receipt["source"] == VIDEO_ID
    assert receipt["part_count"] == 2
    assert receipt["imported_session_auto_submit_enabled"] is False
    assert receipt["pre_import_auto_submit_settings"] == [
        {"session_id": "universal-entry", "enabled": False}
    ]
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


def test_biliup_app_starts_when_mcp_and_app_process_are_absent(tmp_path: Path, monkeypatch):
    class FakeProcess:
        pid = 4321

        def poll(self):
            return None

    class DiscoveringClient:
        def __init__(self):
            self.discoveries = 0

        def _discover_port(self):
            self.discoveries += 1
            if self.discoveries < 3:
                raise BiliupMcpError(timeline_sop.MCP_DISCOVERY_MISS)
            return 8765

    run_root = tmp_path / "run"
    run_root.mkdir()
    executable = tmp_path / "biliup-app.exe"
    executable.write_bytes(b"test executable placeholder")
    client = DiscoveringClient()
    launches = []

    monkeypatch.setattr(timeline_sop.sys, "platform", "win32")
    monkeypatch.setattr(timeline_sop, "BILIUP_APP_DEFAULT_EXE", executable)
    monkeypatch.setattr(timeline_sop, "_biliup_app_process_running", lambda: False)
    monkeypatch.setattr(timeline_sop, "BILIUP_APP_STARTUP_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(
        timeline_sop.subprocess,
        "Popen",
        lambda *args, **kwargs: (launches.append((args, kwargs)) or FakeProcess()),
    )

    receipt = timeline_sop._ensure_biliup_app_running(client, run_root)

    assert receipt["state"] == "mcp_ready"
    assert receipt["app_started"] is True
    assert receipt["port"] == 8765
    assert len(launches) == 1
    assert launches[0][0][0] == [str(executable)]
    saved = json.loads((run_root / "biliup_mcp_app_recovery.json").read_text(encoding="utf-8"))
    assert saved["state"] == "mcp_ready"
    assert saved["pid"] == 4321


def test_biliup_app_recovery_does_not_launch_duplicate_running_process(tmp_path: Path, monkeypatch):
    class MissingMcpClient:
        def _discover_port(self):
            raise BiliupMcpError(timeline_sop.MCP_DISCOVERY_MISS)

    run_root = tmp_path / "run"
    run_root.mkdir()
    monkeypatch.setattr(timeline_sop.sys, "platform", "win32")
    monkeypatch.setattr(timeline_sop, "_biliup_app_process_running", lambda: True)
    monkeypatch.setattr(
        timeline_sop.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("must not launch a second Biliup app"),
    )

    receipt = timeline_sop._ensure_biliup_app_running(MissingMcpClient(), run_root)

    assert receipt["state"] == "app_running_mcp_not_ready"
    assert receipt["app_started"] is False


def test_account_selection_retries_after_automatic_biliup_app_start(tmp_path: Path, monkeypatch):
    client = object()
    calls = 0

    def select(_client):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise BiliupMcpError(timeline_sop.MCP_DISCOVERY_MISS)
        return 88

    run_root = tmp_path / "run"
    run_root.mkdir()
    monkeypatch.setattr(BiliupMcpClient, "from_default_config", lambda: client)
    monkeypatch.setattr(timeline_sop, "_select_account", select)
    monkeypatch.setattr(
        timeline_sop,
        "_ensure_biliup_app_running",
        lambda _client, _run_root: {"state": "mcp_ready", "port": 8765, "app_started": True},
    )

    assert timeline_sop._select_account_with_app_recovery(run_root) == 88
    assert calls == 2


def test_biliup_import_retries_only_when_mcp_restart_prevents_discovery(tmp_path: Path, monkeypatch):
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    source_folder = tmp_path / Path(source_name).stem
    source_folder.mkdir()
    (source_folder / f"V1-0001_{Path(source_name).stem}.mp4").write_bytes(b"part one")
    (source_folder / f"V1-0002_{Path(source_name).stem}.mp4").write_bytes(b"part two")
    run_root = tmp_path / "run"
    run_root.mkdir()
    client = FakeBiliupClient()
    discovery_failures = 1

    class RestartingClient:
        def call_tool(self, name: str, arguments: dict[str, object]):
            nonlocal discovery_failures
            if discovery_failures:
                discovery_failures -= 1
                raise BiliupMcpError(timeline_sop.MCP_DISCOVERY_MISS)
            return client.call_tool(name, arguments)

    monkeypatch.setattr(BiliupMcpClient, "from_default_config", lambda: RestartingClient())
    monkeypatch.setattr(
        timeline_sop,
        "_ensure_biliup_app_running",
        lambda *_args: {"state": "mcp_ready", "port": 8765, "app_started": False},
    )
    monkeypatch.setattr(timeline_sop.time, "sleep", lambda _seconds: None)

    receipt = timeline_sop._import_source_files_with_mcp_restart_retry(
        88, VIDEO_ID, tmp_path, source_name, 2, "2026-10-10", run_root
    )

    assert receipt["status"] == "completed"
    assert [name for name, _arguments in client.calls] == [
        "list_sessions",
        "preview_universal_import",
        "run_universal_import",
        "list_sessions",
        "queue_session_videos",
        "list_upload_queue",
    ]
    saved = json.loads((run_root / "biliup_imports" / f"{VIDEO_ID}.json").read_text(encoding="utf-8"))
    assert saved["status"] == "completed"
    assert saved["automatic_submission_called"] is False


def test_biliup_discovery_wait_releases_shared_import_lock(tmp_path: Path, monkeypatch):
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    source_folder = tmp_path / Path(source_name).stem
    source_folder.mkdir()
    (source_folder / f"V1-0001_{Path(source_name).stem}.mp4").write_bytes(b"part one")
    run_root = tmp_path / "run"
    run_root.mkdir()
    client = FakeBiliupClient()
    discovery_failures = 2
    checked_waits = 0

    class RestartingClient:
        def call_tool(self, name: str, arguments: dict[str, object]):
            nonlocal discovery_failures
            if discovery_failures:
                discovery_failures -= 1
                raise BiliupMcpError(timeline_sop.MCP_DISCOVERY_MISS)
            result = client.call_tool(name, arguments)
            if name == "run_universal_import":
                # This test creates one output; the shared fake normally returns two.
                result["sessions"][0]["partCount"] = 1
            return result

    def check_lock_is_free(_seconds: float):
        nonlocal checked_waits
        acquired = timeline_sop.BILIUP_IMPORT_LOCK.acquire(blocking=False)
        assert acquired, "waiting for MCP restart must not block unrelated source imports"
        if acquired:
            timeline_sop.BILIUP_IMPORT_LOCK.release()
        checked_waits += 1

    monkeypatch.setattr(BiliupMcpClient, "from_default_config", lambda: RestartingClient())
    recovery_checks = []
    monkeypatch.setattr(
        timeline_sop,
        "_ensure_biliup_app_running",
        lambda *_args: (recovery_checks.append(True) or {"state": "app_running_mcp_not_ready"}),
    )
    monkeypatch.setattr(timeline_sop.time, "sleep", check_lock_is_free)

    receipt = timeline_sop._import_source_files_with_mcp_restart_retry(
        88, VIDEO_ID, tmp_path, source_name, 1, "2026-10-10", run_root
    )

    assert receipt["status"] == "completed"
    assert checked_waits == 2
    assert len(recovery_checks) == 1
    saved = json.loads((run_root / "biliup_imports" / f"{VIDEO_ID}.json").read_text(encoding="utf-8"))
    assert len(saved["retry_history"]) == 2
    assert all(item["retry_safe"] for item in saved["retry_history"])


def test_biliup_import_does_not_retry_ambiguous_post_discovery_transport_failure(
    tmp_path: Path, monkeypatch
):
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    source_folder = tmp_path / Path(source_name).stem
    source_folder.mkdir()
    (source_folder / f"V1-0001_{Path(source_name).stem}.mp4").write_bytes(b"part one")
    run_root = tmp_path / "run"
    run_root.mkdir()
    calls = 0

    class TransportFailureClient:
        def call_tool(self, _name: str, _arguments: dict[str, object]):
            nonlocal calls
            calls += 1
            raise BiliupMcpError("Biliup MCP is unavailable on the selected localhost port")

    monkeypatch.setattr(BiliupMcpClient, "from_default_config", lambda: TransportFailureClient())
    monkeypatch.setattr(timeline_sop.time, "sleep", lambda _seconds: None)

    with pytest.raises(BiliupMcpError, match="unavailable on the selected localhost port"):
        timeline_sop._import_source_files_with_mcp_restart_retry(
            88, VIDEO_ID, tmp_path, source_name, 1, "2026-10-10", run_root
        )

    assert calls == 1


def test_biliup_import_selects_active_receiving_draft_when_import_returns_other_sessions(
    tmp_path: Path, monkeypatch
):
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    source_folder = tmp_path / Path(source_name).stem
    source_folder.mkdir()
    (source_folder / f"V1-0001_{Path(source_name).stem}.mp4").write_bytes(b"part one")
    (source_folder / f"V1-0002_{Path(source_name).stem}.mp4").write_bytes(b"part two")
    run_root = tmp_path / "run"
    run_root.mkdir()
    client = FakeBiliupClient()
    original_call = client.call_tool

    def call_tool(name: str, arguments: dict[str, object]):
        result = original_call(name, arguments)
        if name == "run_universal_import":
            result["sessions"].insert(
                0,
                {
                    "sessionId": "preexisting-draft",
                    "templateName": "旧模板",
                    "partCount": 1,
                    "active": False,
                },
            )
        return result

    client.call_tool = call_tool
    monkeypatch.setattr(BiliupMcpClient, "from_default_config", lambda: client)

    receipt = timeline_sop._import_source_files(
        88, VIDEO_ID, tmp_path, source_name, 2, "2026-10-10", run_root
    )

    assert receipt["status"] == "completed"
    assert receipt["session_id"] == "draft-18"
    assert receipt["template_name"] == "【歌切】模板"


def test_biliup_import_preserves_user_auto_submit_setting_and_continues(tmp_path: Path, monkeypatch):
    source_name = f"[2026-10-10][{VIDEO_ID}] source.mp4"
    source_folder = tmp_path / Path(source_name).stem
    source_folder.mkdir()
    (source_folder / f"V1-0001_{Path(source_name).stem}.mp4").write_bytes(b"part one")
    (source_folder / f"V1-0002_{Path(source_name).stem}.mp4").write_bytes(b"part two")
    run_root = tmp_path / "run"
    run_root.mkdir()
    client = FakeBiliupClient(automatic_submission=True)
    monkeypatch.setattr(BiliupMcpClient, "from_default_config", lambda: client)

    receipt = timeline_sop._import_source_files(
        88, VIDEO_ID, tmp_path, source_name, 2, "2026-10-10", run_root
    )

    assert receipt["status"] == "completed"
    assert receipt["part_count"] == 2
    assert receipt["pre_import_auto_submit_settings"] == [
        {"session_id": "universal-entry", "enabled": True}
    ]
    assert receipt["imported_session_auto_submit_enabled"] is True
    assert [name for name, _arguments in client.calls] == [
        "list_sessions",
        "preview_universal_import",
        "run_universal_import",
        "list_sessions",
        "queue_session_videos",
        "list_upload_queue",
    ]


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


def test_job_broker_queues_without_reusing_the_existing_tabs_draft():
    broker = default_browser_bridge.JobBroker()
    broker.poll({"url": "https://chatgpt.com/", "has_composer": True, "composer_empty": False})

    queued = broker.submit(timeline_number=23, message="private raw link")
    assert queued["status"] == "queued"
    assert broker.health()["pending_jobs"] == 1
    # The extension creates a separate inactive tab and verifies its composer;
    # an unrelated draft in the user's current tab is never reused or cleared.
