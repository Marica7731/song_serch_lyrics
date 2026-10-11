from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
RUNS_ROOT = Path(r"G:\codex-work\_timeline_sop_runs")
RENDER_OUTPUT_ROOT = Path(r"E:\clip\a")
FINAL_SONGLIST_ROOT = Path(r"E:\clip")
ASR_WRAPPER = REPO_ROOT / "run_comment_timestamp_precheck.bat"
RESOLVE_WORKER = REPO_ROOT / "scripts" / "resolve_timeline_sop_worker.py"
DEFAULT_RESOLVE_INSTALL_ROOT = Path(r"G:\DaVinci Resolve")
EXPORT_WAIT_SECONDS = 120
ASR_TIMEOUT_SECONDS = 12 * 60 * 60
SOURCE_STABLE_SECONDS = 8.0
SOURCE_SETTLE_AFTER_RENDER_SECONDS = 45.0
MAIN_POLL_SECONDS = 1.0
VIDEO_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")
DATE_ID_RE = re.compile(r"\[(\d{4}-\d{2}-\d{2})\]\[([A-Za-z0-9_-]{11})\]")
PERSISTENT_LOG_RE = re.compile(r'Persistent log:\s*"?(.+?)"?\s*$', re.IGNORECASE)
TERMINAL_ASR_KEYS = {
    "root_dir",
    "workflow_finished_at",
    "workflow_elapsed_seconds",
    "merged_markdown_prompts",
    "results",
}
LANE_PLAN = {
    "resolve_export_render": {
        "depends_on": "DOpus timeline-number input and an open Resolve project",
        "target_duration_seconds": 43_200,
        "target_basis": "12-hour observation bound",
    },
    "asr": {
        "depends_on": "verified ALE/EDL export and source manifest",
        "target_duration_seconds": 43_200,
        "target_basis": "12-hour observation bound",
    },
    "biliup_account_selection": {
        "depends_on": "local Biliup MCP server and one eligible account",
        "target_duration_seconds": 30,
        "target_basis": "soft target",
    },
    "biliup_import": {
        "depends_on": "Resolve render output, stable file count, and eligible account",
        "target_duration_seconds": 150,
        "target_basis": "per-source soft target",
    },
    "biliup_v3_context": {
        "depends_on": "ASR completion and terminal Biliup import results",
        "target_duration_seconds": 150,
        "target_basis": "soft target",
    },
    "private_publish_and_web_gpt": {
        "depends_on": "ASR prompts, V3 context, and private GitHub publishing",
        "target_duration_seconds": 1_200,
        "target_basis": "web request target",
    },
    "biliup_draft_apply": {
        "depends_on": "complete GPT Markdown and imported matching drafts",
        "target_duration_seconds": 150,
        "target_basis": "soft target",
    },
}


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


class RunLedger:
    def __init__(
        self,
        run_root: Path,
        timeline_number: int,
        *,
        started_at: str | None = None,
        elapsed_offset_seconds: float = 0.0,
        initial_state: dict[str, Any] | None = None,
    ):
        self.run_root = run_root
        self.started_monotonic = time.monotonic()
        self.elapsed_offset_seconds = max(
            0.0,
            elapsed_offset_seconds,
            float((initial_state or {}).get("elapsed_seconds") or 0.0),
        )
        self.state_path = run_root / "timeline_sop_state.json"
        self.events_path = run_root / "timeline_sop_events.jsonl"
        self._lane_started: dict[str, float] = {}
        self.state = initial_state or {
            "schema": "timeline-number-sop/v1",
            "run_id": run_root.name,
            "timeline_number": timeline_number,
            "started_at": started_at or _stamp(),
            "updated_at": _stamp(),
            "lanes": {},
            "lane_plan": LANE_PLAN,
            "manual_submission": "required_after_user_review",
            "automatic_submission_called": False,
        }
        self.state.setdefault("lanes", {})
        self.state.setdefault("lane_plan", LANE_PLAN)
        self.state.setdefault("manual_submission", "required_after_user_review")
        self.state["automatic_submission_called"] = False
        self._write()

    def _write(self) -> None:
        self.state["updated_at"] = _stamp()
        self.state["elapsed_seconds"] = round(
            self.elapsed_offset_seconds + time.monotonic() - self.started_monotonic,
            3,
        )
        _atomic_json(self.state_path, self.state)

    def record(
        self,
        lane: str,
        state: str,
        detail: str = "",
        expected_checkpoint: str = "",
        next_action: str = "",
    ) -> None:
        now = time.monotonic()
        current = dict(self.state["lanes"].get(lane) or {})
        plan = LANE_PLAN.get(lane, {})
        current["depends_on"] = plan.get("depends_on", "")
        current["target_duration_seconds"] = plan.get("target_duration_seconds")
        current["target_basis"] = plan.get("target_basis", "")
        if state == "running" and lane not in self._lane_started:
            self._lane_started[lane] = now
            current["started_at"] = _stamp()
        current.update({"state": state, "updated_at": _stamp()})
        if expected_checkpoint:
            current["expected_checkpoint"] = expected_checkpoint
        if detail:
            current["detail"] = detail
        if lane in self._lane_started:
            elapsed = round(now - self._lane_started[lane], 3)
            current["elapsed_seconds"] = elapsed
            target = plan.get("target_duration_seconds")
            current["variance_seconds"] = round(elapsed - target, 3) if target is not None else None
        if state in {"completed", "failed", "partial", "timed_out", "skipped"} and lane in self._lane_started:
            current["finished_at"] = _stamp()
        if next_action:
            current["next_action"] = next_action
        elif state == "running":
            current["next_action"] = "Poll the recorded checkpoint, update elapsed time, and continue the next ready independent lane"
        elif state in {"failed", "partial", "timed_out"}:
            current["next_action"] = "Inspect this lane's receipt and log; resume only this lane without repeating completed imports or sends"
        elif state == "completed":
            current["next_action"] = "Keep its receipt and continue dependent lanes"
        elif state == "skipped":
            current["next_action"] = "Continue with independent lanes; retain the skip reason"
        self.state["lanes"][lane] = current
        self._write()
        event = {
            "timestamp": _stamp(),
            "elapsed_seconds": round(
                self.elapsed_offset_seconds + now - self.started_monotonic,
                3,
            ),
            "lane": lane,
            "state": state,
            "detail": detail,
            "expected_checkpoint": expected_checkpoint,
        }
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
            handle.flush()
        checkpoint = expected_checkpoint or detail
        if checkpoint:
            checkpoint = " ".join(checkpoint.split())[:240]
        suffix = f" | {checkpoint}" if checkpoint else ""
        print(
            f"[{event['timestamp']}] +{event['elapsed_seconds']:.1f}s [{lane}] {state}{suffix}",
            flush=True,
        )


class TimelineRunLock:
    def __init__(self, timeline_number: int):
        self.path = RUNS_ROOT / ".locks" / "ActiveTimelineSop.lock"
        self.token = f"{os.getpid()} {_stamp()}"

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            age = time.time() - self.path.stat().st_mtime
            if age < 12 * 60 * 60:
                raise RuntimeError(
                    f"Timeline lock already exists and is newer than 12 hours: {self.path}; "
                    "inspect the linked run folder before starting another render"
                ) from exc
            self.path.unlink()
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(self.token + "\n")

    def release(self) -> None:
        try:
            if self.path.is_file() and self.path.read_text(encoding="utf-8").strip() == self.token:
                self.path.unlink()
        except OSError:
            pass


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def parse_timeline_numbers(specification: str) -> list[int]:
    """Parse one timeline number, inclusive ranges, and comma/space-separated lists."""
    normalized = re.sub(r"\s*[-~～]\s*", "-", str(specification or "").strip())
    if not normalized:
        raise ValueError("enter a timeline number, range, or list")
    tokens = re.split(r"[\s,，;；、]+", normalized)
    numbers: list[int] = []
    for token in tokens:
        if not token:
            continue
        match = re.fullmatch(r"(\d{1,3})(?:-(\d{1,3}))?", token)
        if not match:
            raise ValueError(f"invalid timeline selector: {token!r}")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if not 1 <= start <= 999 or not 1 <= end <= 999:
            raise ValueError("timeline numbers must be between 1 and 999")
        if end < start:
            raise ValueError(f"timeline range runs backwards: {token!r}")
        numbers.extend(range(start, end + 1))
    if not numbers:
        raise ValueError("enter at least one timeline number")
    if len(set(numbers)) != len(numbers):
        raise ValueError("timeline selector contains a duplicate number")
    return numbers


def _append_log(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()


def _resolve_worker_runtime() -> tuple[Path, Path, Path, Path]:
    install_root = Path(os.environ.get("RESOLVE_INSTALL_ROOT") or DEFAULT_RESOLVE_INSTALL_ROOT).resolve()
    python_executable = Path(
        os.environ.get("RESOLVE_PYTHON_EXECUTABLE")
        or install_root / "ResolvePython" / "ResolvePython.exe"
    ).resolve()
    script_modules = Path(
        os.environ.get("RESOLVE_SCRIPT_API")
        or install_root / "ResolvePython" / "lib" / "modules"
    ).resolve()
    script_library = Path(
        os.environ.get("RESOLVE_SCRIPT_LIB") or install_root / "fusionscript.dll"
    ).resolve()
    return install_root, python_executable, script_modules, script_library


def _resolve_worker_failure_detail(
    exit_code: int | None,
    worker_state: dict[str, Any],
    console_path: Path,
    timeout_seconds: int,
) -> str:
    if exit_code is None:
        return (
            f"Resolve worker timed out after {timeout_seconds}s before ALE/EDL export; "
            f"the worker was stopped. Log: {console_path}"
        )
    worker_error = str(
        worker_state.get("error")
        or worker_state.get("render_error")
        or "worker exited without a terminal error receipt"
    )
    return (
        f"Resolve worker exited before ALE/EDL export (exit={exit_code}): "
        f"{worker_error}. Log: {console_path}"
    )


def _start_resolve_worker(timeline_number: int, run_root: Path, console_path: Path) -> subprocess.Popen[Any]:
    install_root, python_executable, script_modules, script_library = _resolve_worker_runtime()
    required_paths = (
        ("Resolve Python executable", python_executable, python_executable.is_file()),
        ("Resolve scripting modules", script_modules, script_modules.is_dir()),
        ("Resolve scripting library", script_library, script_library.is_file()),
    )
    missing = [f"{label}: {path}" for label, path, exists in required_paths if not exists]
    if missing:
        raise FileNotFoundError("Resolve scripting runtime is incomplete: " + "; ".join(missing))
    command = [
        str(python_executable),
        str(RESOLVE_WORKER),
        "--timeline-number",
        str(timeline_number),
        "--run-root",
        str(run_root),
        "--render-output-root",
        str(RENDER_OUTPUT_ROOT),
    ]
    environment = os.environ.copy()
    environment.update(
        {
            "RESOLVE_INSTALL_ROOT": str(install_root),
            "RESOLVE_PYTHON_EXECUTABLE": str(python_executable),
            "RESOLVE_SCRIPT_API": str(script_modules),
            "RESOLVE_SCRIPT_LIB": str(script_library),
        }
    )
    with console_path.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    return process


def _tee_output(stream: Any, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", errors="replace") as handle:
        for line in iter(stream.readline, ""):
            handle.write(line)
            handle.flush()
        stream.close()


def _terminate_process_tree(process: subprocess.Popen[Any], timeout_seconds: float = 15.0) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_seconds,
            check=False,
        )
    else:
        process.terminate()
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5.0)


def _start_asr(run_root: Path, log_dir: Path, console_path: Path) -> tuple[subprocess.Popen[Any], threading.Thread]:
    if not ASR_WRAPPER.is_file():
        raise FileNotFoundError(f"ASR wrapper is missing: {ASR_WRAPPER}")
    extra = [
        "--asr-mode",
        "all",
        "--asr-source",
        "audio_first",
        "--asr-audio-format",
        "wav",
        "--no-publish-github",
    ]
    cmdline = subprocess.list2cmdline([str(ASR_WRAPPER), str(run_root), *extra])
    environment = os.environ.copy()
    environment["SONG_SERCH_LOG_DIR"] = str(log_dir)
    environment["SONG_SERCH_NO_PAUSE"] = "1"
    process = subprocess.Popen(
        ["cmd.exe", "/d", "/s", "/c", cmdline],
        cwd=REPO_ROOT,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if process.stdout is None:
        raise RuntimeError("Could not capture ASR wrapper output")
    reader = threading.Thread(target=_tee_output, args=(process.stdout, console_path), daemon=True)
    reader.start()
    return process, reader


def _find_persistent_asr_log(console_path: Path, fallback_log_dir: Path) -> Path | None:
    try:
        lines = console_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        match = PERSISTENT_LOG_RE.search(line.strip())
        if match:
            candidate = Path(match.group(1).strip().strip('"'))
            if candidate.is_file():
                return candidate
    candidates = sorted(
        fallback_log_dir.glob("song_serch_lyrics_comment_timestamp_*.log"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _parse_asr_terminal_json(log_path: Path, expected_root: Path) -> dict[str, Any]:
    text = log_path.read_text(encoding="utf-8-sig", errors="replace")
    decoder = json.JSONDecoder()
    found: dict[str, Any] | None = None
    cursor = 0
    while True:
        start = text.find("{", cursor)
        if start < 0:
            break
        try:
            value, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            cursor = start + 1
            continue
        cursor = max(end, start + 1)
        if not isinstance(value, dict) or not TERMINAL_ASR_KEYS.issubset(value):
            continue
        try:
            if Path(str(value.get("root_dir") or "")).resolve() == expected_root.resolve():
                found = value
        except OSError:
            continue
    if found is None:
        raise RuntimeError("The ASR log has no terminal summary for this exact timeline run")
    if not isinstance(found.get("results"), list) or not found.get("merged_markdown_prompts"):
        raise RuntimeError("The ASR terminal summary is incomplete or contains no merged prompt")
    return found


def _select_account(client: Any) -> int:
    accounts = client.call_tool("list_accounts", {})
    if isinstance(accounts, dict):
        accounts = accounts.get("accounts") or accounts.get("items") or []
    eligible = [
        item
        for item in accounts
        if isinstance(item, dict)
        and not bool(item.get("expired"))
        and int(item.get("uid") or 0) > 0
    ]
    if len(eligible) != 1:
        raise RuntimeError(
            f"Expected one non-expired Bilibili account for this automatic import; found {len(eligible)}"
        )
    return int(eligible[0]["uid"])


def _validate_context(value: Any, expected_ids: list[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeError("Biliup returned no structured V3 context")
    naming_prompt = str(value.get("naming_prompt") or "").strip()
    items = value.get("items")
    if not isinstance(items, list):
        raise RuntimeError("Biliup V3 context has no items array")
    returned_ids = {
        str(item.get("video_id") or "").strip()
        for item in items
        if isinstance(item, dict)
    }
    if any(video_id not in returned_ids for video_id in expected_ids):
        raise RuntimeError("Biliup V3 context omitted one or more requested source IDs")
    if not naming_prompt:
        raise RuntimeError("Biliup returned an empty V3 naming prompt")
    return value


def _get_biliup_context(uid: int, sources: list[dict[str, Any]]) -> dict[str, Any]:
    from app.biliup_mcp import BiliupMcpClient

    valid_sources = [
        item
        for item in sources
        if item.get("clip_date") and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(item.get("clip_date")))
    ]
    unmatched: list[dict[str, str]] = [
        {"video_id": str(item.get("video_id") or ""), "reason": "source name has no [YYYY-MM-DD][video_id] date"}
        for item in sources
        if item not in valid_sources
    ]
    if not valid_sources:
        return {"items": [], "naming_prompt": "", "unmatched_video_ids": [item["video_id"] for item in unmatched], "unmatched_errors": unmatched}
    arguments = {
        "uid": uid,
        "items": [
            {"videoId": str(item["video_id"]), "clipDate": str(item["clip_date"])}
            for item in valid_sources
        ],
    }
    client = BiliupMcpClient.from_default_config()
    requested_ids = [str(item["video_id"]) for item in valid_sources]
    try:
        context = _validate_context(
            client.call_tool("get_batch_title_context", arguments),
            requested_ids,
        )
        context["unmatched_video_ids"] = [item["video_id"] for item in unmatched]
        context["unmatched_errors"] = unmatched
        return context
    except Exception as batch_error:  # noqa: BLE001 - preserve independently matched items.
        matched_items: list[dict[str, Any]] = []
        naming_parts: list[str] = []
        for source in valid_sources:
            video_id = str(source["video_id"])
            try:
                single = _validate_context(
                    client.call_tool(
                        "get_batch_title_context",
                        {
                            "uid": uid,
                            "items": [{"videoId": video_id, "clipDate": str(source["clip_date"])}],
                        },
                    ),
                    [video_id],
                )
                matched_items.extend(item for item in single["items"] if isinstance(item, dict))
                prompt = str(single.get("naming_prompt") or "").strip()
                if prompt and prompt not in naming_parts:
                    naming_parts.append(prompt)
            except Exception as item_error:  # noqa: BLE001 - this source remains identifiable in the prompt.
                unmatched.append(
                    {
                        "video_id": video_id,
                        "reason": str(item_error)[:300] or str(batch_error)[:300],
                    }
                )
        return {
            "items": matched_items,
            "naming_prompt": "\n\n".join(naming_parts),
            "unmatched_video_ids": list(dict.fromkeys(item["video_id"] for item in unmatched if item.get("video_id"))),
            "unmatched_errors": unmatched,
        }


def _source_folder_snapshot(folder: Path, expected_count: int, render_started_epoch: float) -> tuple[tuple[Any, ...], str]:
    if not folder.is_dir():
        return (), "folder_not_found"
    files = sorted(
        (
            item
            for item in folder.glob("V1-*.mp4")
            if item.is_file()
        ),
        key=lambda item: item.name.casefold(),
    )
    if len(files) < expected_count:
        return (), f"rendering_files={len(files)}/{expected_count}"
    if len(files) > expected_count:
        return (), f"unexpected_extra_files={len(files)}/{expected_count}"
    if any(item.stat().st_size <= 0 for item in files):
        return (), "empty_render_file"
    if any(item.stat().st_mtime < render_started_epoch - 2 for item in files):
        return (), "stale_file_from_before_this_render"
    snapshot = tuple((item.name, item.stat().st_size, item.stat().st_mtime_ns) for item in files)
    return snapshot, "ready_to_stabilize"


def _standard_songlist_filename(
    timeline_number: int,
    run_started: datetime,
    sources: list[dict[str, Any]],
) -> str:
    source_ids = list(dict.fromkeys(str(item.get("video_id") or "").strip() for item in sources))
    source_ids = [video_id for video_id in source_ids if re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id)]
    source_dates = list(
        dict.fromkeys(
            str(item.get("clip_date") or "").strip()
            for item in sources
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(item.get("clip_date") or ""))
        )
    )
    day = source_dates[0] if len(source_dates) == 1 else run_started.strftime("%Y-%m-%d")
    if len(source_ids) == 1:
        return f"歌单_[{day}][{source_ids[0]}]_VTuber.md"
    return f"歌单_[{day}]_VTuber_第{timeline_number}组合并.md"


def _unique_songlist_path(
    timeline_number: int,
    run_started: datetime,
    sources: list[dict[str, Any]],
) -> Path:
    base = FINAL_SONGLIST_ROOT / _standard_songlist_filename(timeline_number, run_started, sources)
    if not base.exists():
        return base
    suffix = run_started.strftime("%H%M%S")
    candidate = base.with_name(f"{base.stem}_{suffix}{base.suffix}")
    counter = 2
    while candidate.exists():
        candidate = base.with_name(f"{base.stem}_{suffix}_{counter}{base.suffix}")
        counter += 1
    return candidate


def _validate_songlist_markdown(
    answer: str,
    sources: list[dict[str, Any]],
    expected_v3_ids: list[str],
    expected_filename: str,
) -> tuple[bool, str, bool | None, str]:
    text = str(answer or "").strip()
    required_headings = ("## 主歌单", "## 开始时间版索引", "## 起止时间版索引")
    if not text.startswith("文件名："):
        return False, "missing_standard_filename_line", False if expected_v3_ids else None, ""
    actual_filename = text.splitlines()[0].split("：", 1)[1].strip().strip('"`')
    if actual_filename != expected_filename:
        return False, f"standard_filename_mismatch:{actual_filename}", False if expected_v3_ids else None, ""
    missing_headings = [heading for heading in required_headings if heading not in text]
    if missing_headings:
        return False, "missing_songlist_sections:" + ",".join(missing_headings), False if expected_v3_ids else None, ""
    text_fences = len(re.findall(r"```text\s*\n", text, re.IGNORECASE))
    required_text_fences = max(3, 3 * len(sources))
    if text_fences < required_text_fences:
        return False, f"too_few_text_songlist_blocks:{text_fences}", False if expected_v3_ids else None, ""
    song_body = text
    v3_start = song_body.find("\n```json")
    if v3_start >= 0:
        song_body = song_body[:v3_start]
    missing_ids = [
        str(item.get("video_id") or "").strip()
        for item in sources
        if str(item.get("video_id") or "").strip() not in song_body
    ]
    if missing_ids:
        return False, "missing_source_video_ids:" + ",".join(missing_ids), False if expected_v3_ids else None, ""
    if expected_v3_ids:
        from scripts.chatgpt_web_bridge import validate_complete_markdown

        v3_valid, v3_detail = validate_complete_markdown(text, expected_v3_ids)
        if not v3_valid:
            return False, "invalid_v3:" + v3_detail, False, v3_detail
        return True, "complete_songlist_and_v3", True, v3_detail
    if "biliup-songlist-prompt-protocol: biliup-title-naming/v3" in text:
        return False, "unexpected_v3_marker_without_matched_context", None, "unexpected_v3_marker"
    return True, "complete_songlist_without_v3_context", None, "v3_not_applicable"


def _prepare_publish_and_send(
    *,
    timeline_number: int,
    run_root: Path,
    sources: list[dict[str, Any]],
    asr_summary: dict[str, Any],
    context: dict[str, Any],
    state_path: Path,
    local_config_root: Path,
    run_started: datetime,
    existing_handoff_state: dict[str, Any] | None = None,
    existing_publish_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from app.cli import _build_edl_timeline_text, _merge_gpt_prompt
    from scripts.chatgpt_web_bridge import (
        append_private_prompt_read_challenge,
        ensure_chatgpt_web_bridge,
        load_bridge_settings,
        send_to_chatgpt_web,
    )
    from scripts.publish_prompts_github import publish

    handoff_state: dict[str, Any] = dict(
        existing_handoff_state
        or {
            "updated_at": _stamp(),
            "github_state": "starting",
            "chatgpt_state": "waiting",
            "draft_apply_state": "waiting",
        }
    )
    context_items = [item for item in (context.get("items") or []) if isinstance(item, dict)]
    if existing_handoff_state is not None:
        merged_path = Path(str(handoff_state.get("prompt_path") or "")).resolve()
        expected_merged_path = (run_root / "网页版GPT大搜歌提示词_V3.md").resolve()
        private_read_marker = str(handoff_state.get("private_prompt_read_marker") or "")
        raw_links = [str(item) for item in (handoff_state.get("github_raw_links") or [])]
        receipt_links = [str(item) for item in ((existing_publish_result or {}).get("raw_links") or [])]
        if (
            merged_path != expected_merged_path
            or not merged_path.is_file()
            or not re.fullmatch(r"PRIVATE_PROMPT_READ:[0-9a-f]{32}", private_read_marker)
            or not existing_publish_result
            or existing_publish_result.get("pushed") is not True
            or not raw_links
            or raw_links != receipt_links
            or str(handoff_state.get("github_target") or "")
            != str(existing_publish_result.get("target") or "")
        ):
            raise RuntimeError("saved pre-send GPT handoff does not match its completed private publish receipt")
        handoff_state.update(
            {
                "github_state": "completed",
                "chatgpt_state": "starting_bridge",
                "updated_at": _stamp(),
            }
        )
        _atomic_json(state_path, handoff_state)
    else:
        _atomic_json(state_path, handoff_state)
        prompt_paths = sorted(
            {
                Path(str(path)).resolve()
                for result in asr_summary.get("results", [])
                if isinstance(result, dict)
                for path in (result.get("web_search_prompt_files") or [])
                if str(path) and Path(str(path)).is_file()
            }
        )
        if not prompt_paths:
            raise RuntimeError("ASR terminal summary did not identify any source-level web search prompts")
        all_source_ids = [str(item["video_id"]) for item in sources]
        timeline_text = _build_edl_timeline_text(run_root, all_source_ids or None)
        prompt_context = context if context_items else None
        merged_path = run_root / (
            "网页版GPT大搜歌提示词_V3.md" if prompt_context is not None else "网页版GPT大搜歌提示词.md"
        )
        merge_result = _merge_gpt_prompt(
            [str(path) for path in prompt_paths],
            output=str(merged_path),
            timeline_text=timeline_text,
            biliup_context=prompt_context,
        )
        private_read_marker = append_private_prompt_read_challenge(merge_result["output"])
        handoff_state.update(
            {
                "prompt_path": str(merge_result["output"]),
                "prompt_count": len(prompt_paths),
                "context_item_count": len(context.get("items") or []),
                "private_prompt_read_marker": private_read_marker,
                "github_state": "running",
                "updated_at": _stamp(),
            }
        )
        _atomic_json(state_path, handoff_state)

        video_ids = [
            str(item.get("video_id") or "").strip()
            for item in context_items
            if isinstance(item, dict) and item.get("video_id")
        ] or all_source_ids
        comments_dir = run_root / "youtube_comment_raw"
        comment_jsons = [comments_dir / f"{video_id}.info.json" for video_id in video_ids]
        publish_result = publish(
            merged_path,
            prompt_paths,
            run_root.name,
            comment_jsons=comment_jsons,
            allow_unverified_comments=True,
        )
        _atomic_json(run_root / "github_publish_receipt.json", publish_result)
        if not publish_result.get("pushed") or not publish_result.get("raw_links"):
            handoff_state.update(
                {
                    "github_state": "failed",
                    "github_detail": str(publish_result.get("reason") or "private prompt push did not complete"),
                    "updated_at": _stamp(),
                }
            )
            _atomic_json(state_path, handoff_state)
            raise RuntimeError(handoff_state["github_detail"])
        raw_links = [str(item) for item in publish_result["raw_links"]]
        handoff_state.update(
            {
                "github_state": "completed",
                "github_target": str(publish_result.get("target") or ""),
                "github_raw_links": raw_links,
                "github_finished_at": _stamp(),
                "chatgpt_state": "starting_bridge",
                "updated_at": _stamp(),
            }
        )
        _atomic_json(state_path, handoff_state)

    bridge = load_bridge_settings(local_config_root)
    bridge_log = run_root / "logs" / "chatgpt_web2api.log"
    try:
        bridge_receipt = ensure_chatgpt_web_bridge(
            base_url=bridge["base_url"],
            python_path=bridge["python_path"],
            config_path=bridge["config_path"],
            log_path=bridge_log,
            timeout_seconds=120.0,
        )
    except Exception as exc:  # noqa: BLE001 - no private links are sent without a healthy local bridge.
        detail = f"{type(exc).__name__}: {exc}"
        send_receipt = {
            "timeline_number": timeline_number,
            "started_at": _stamp(),
            "status": "not_sent",
            "error": detail,
            "automatic_retry": False,
            "bridge_log": str(bridge_log),
        }
        _atomic_json(run_root / "chatgpt_send_receipt.json", send_receipt)
        handoff_state.update(
            {
                "chatgpt_state": "failed_before_send",
                "chatgpt_detail": detail,
                "updated_at": _stamp(),
            }
        )
        _atomic_json(state_path, handoff_state)
        raise RuntimeError(f"Private GitHub prompts are published, but ChatGPT was not sent: {detail}") from exc

    send_receipt = {
        "timeline_number": timeline_number,
        "started_at": _stamp(),
        "status": "sending",
        "raw_links": raw_links,
        "private_prompt_read_marker": private_read_marker,
        "bridge_started_by_this_call": bridge_receipt.get("started_by_this_call", False),
        "bridge_health": bridge_receipt.get("health", {}),
    }
    _atomic_json(run_root / "chatgpt_send_receipt.json", send_receipt)
    handoff_state.update({"chatgpt_state": "sending", "chatgpt_started_at": send_receipt["started_at"], "updated_at": _stamp()})
    _atomic_json(state_path, handoff_state)
    try:
        response = send_to_chatgpt_web(
            base_url=bridge["base_url"],
            timeline_number=timeline_number,
            raw_links=raw_links,
            project_id=bridge.get("project_id", ""),
            timeout_seconds=1_800.0,
        )
    except Exception as exc:  # noqa: BLE001 - never retry an ambiguous web send.
        send_receipt.update(
            {
                "status": "unknown_or_failed",
                "finished_at": _stamp(),
                "error": f"{type(exc).__name__}: {exc}",
                "automatic_retry": False,
            }
        )
        _atomic_json(run_root / "chatgpt_send_receipt.json", send_receipt)
        handoff_state.update(
            {
                "chatgpt_state": "unknown_or_failed",
                "chatgpt_detail": send_receipt["error"],
                "updated_at": _stamp(),
            }
        )
        _atomic_json(state_path, handoff_state)
        raise

    answer = str(response["answer"])
    response_path = run_root / "网页版GPT回复.md"
    response_path.write_text(answer.rstrip() + "\n", encoding="utf-8")
    from scripts.chatgpt_web_bridge import validate_private_prompt_read

    private_read_verified, private_read_detail = validate_private_prompt_read(answer, private_read_marker)
    songlist_answer = answer
    if private_read_verified:
        songlist_answer = re.sub(
            rf"(?m)^\s*{re.escape(private_read_marker)}\s*$\n?",
            "",
            songlist_answer,
        ).rstrip()
    expected_v3_ids = [
        str(item.get("video_id") or "").strip()
        for item in context_items
        if isinstance(item, dict) and item.get("video_id")
    ]
    expected_songlist_filename = _standard_songlist_filename(timeline_number, run_started, sources)
    songlist_valid, songlist_validation, complete_v3_markdown, v3_validation = _validate_songlist_markdown(
        songlist_answer,
        sources,
        expected_v3_ids,
        expected_songlist_filename,
    )
    if not private_read_verified:
        songlist_valid = False
        complete_v3_markdown = False if expected_v3_ids else None
        songlist_validation = f"private_prompt_read_not_verified:{private_read_detail}"
        v3_validation = private_read_detail if expected_v3_ids else "v3_not_applicable"
    elif expected_v3_ids and not complete_v3_markdown:
        songlist_valid = False
    final_songlist: Path | None = None
    if songlist_valid:
        FINAL_SONGLIST_ROOT.mkdir(parents=True, exist_ok=True)
        final_songlist = _unique_songlist_path(timeline_number, run_started, sources)
        final_songlist.write_text(songlist_answer.rstrip() + "\n", encoding="utf-8")
    send_receipt.update(
        {
            "status": "completed" if songlist_valid else "response_invalid",
            "finished_at": _stamp(),
            "conversation_id": response.get("conversation_id", ""),
            "response_path": str(response_path),
            "final_songlist_path": str(final_songlist) if final_songlist else "",
            "answer_characters": len(answer),
            "private_prompt_read_verified": private_read_verified,
            "private_prompt_read_validation": private_read_detail,
            "complete_songlist_markdown": songlist_valid,
            "songlist_validation": songlist_validation,
            "complete_v3_markdown": complete_v3_markdown,
            "v3_validation": v3_validation,
        }
    )
    _atomic_json(run_root / "chatgpt_send_receipt.json", send_receipt)
    handoff_state.update(
        {
            "chatgpt_state": "completed" if songlist_valid else "response_invalid",
            "chatgpt_finished_at": send_receipt["finished_at"],
            "response_path": str(response_path),
            "final_songlist_path": str(final_songlist) if final_songlist else "",
            "complete_songlist_markdown": songlist_valid,
            "private_prompt_read_verified": private_read_verified,
            "private_prompt_read_validation": private_read_detail,
            "songlist_validation": songlist_validation,
            "complete_v3_markdown": complete_v3_markdown,
            "v3_validation": v3_validation,
            "updated_at": _stamp(),
        }
    )
    _atomic_json(state_path, handoff_state)
    if not songlist_valid:
        raise RuntimeError(
            f"ChatGPT returned text, but it is not a complete standard songlist: {songlist_validation}; "
            f"raw response saved to {response_path}"
        )
    return {
        "response": response,
        "response_path": response_path,
        "final_songlist_path": final_songlist,
        "complete_songlist_markdown": songlist_valid,
        "songlist_validation": songlist_validation,
        "complete_v3_markdown": complete_v3_markdown,
        "v3_validation": v3_validation,
        "expected_v3_ids": expected_v3_ids,
        "github_receipt": publish_result,
    }


def _apply_songlist(markdown: str, expected_ids: list[str], run_root: Path) -> dict[str, Any]:
    from app.biliup_mcp import BiliupMcpClient
    from scripts.chatgpt_web_bridge import validate_complete_markdown

    valid, reason = validate_complete_markdown(markdown, expected_ids)
    if not valid:
        raise RuntimeError(f"GPT Markdown was not applied to Biliup drafts: {reason}")
    if len(markdown) > 200_000:
        raise RuntimeError("GPT Markdown exceeds the Biliup MCP 200000-character limit")
    client = BiliupMcpClient.from_default_config()
    receipt = client.call_tool("apply_batch_title_markdown", {"markdown": markdown})
    _atomic_json(run_root / "biliup_draft_apply_receipt.json", receipt if isinstance(receipt, dict) else {"result": receipt})
    return receipt if isinstance(receipt, dict) else {"result": receipt}


def _read_source_manifest(run_root: Path) -> list[dict[str, Any]]:
    manifest = _read_json(run_root / "timeline_sources.json")
    if not manifest or not isinstance(manifest.get("sources"), list):
        return []
    return [item for item in manifest["sources"] if isinstance(item, dict)]


def resume_timeline_gpt(run_root: Path) -> int:
    run_root = run_root.resolve()
    runs_root = RUNS_ROOT.resolve()
    try:
        run_root.relative_to(runs_root)
    except ValueError as exc:
        raise ValueError(f"run folder must be inside {runs_root}") from exc

    github_publish_receipt = _read_json(run_root / "github_publish_receipt.json")
    previous_send_receipt = _read_json(run_root / "chatgpt_send_receipt.json")
    if (run_root / "网页版GPT回复.md").exists() or (run_root / "biliup_draft_apply_receipt.json").exists():
        raise RuntimeError("refusing to repeat a GPT handoff that already has an answer or draft-apply receipt")
    previous_handoff = _read_json(run_root / "gpt_handoff_state.json")
    reuse_handoff_state: dict[str, Any] | None = None
    reuse_publish_result: dict[str, Any] | None = None
    if previous_send_receipt is not None:
        safe_pre_send_failure = (
            previous_send_receipt.get("status") == "not_sent"
            and previous_send_receipt.get("automatic_retry") is False
            and previous_handoff is not None
            and previous_handoff.get("chatgpt_state") == "failed_before_send"
            and previous_handoff.get("github_state") == "completed"
            and github_publish_receipt is not None
            and github_publish_receipt.get("pushed") is True
        )
        if not safe_pre_send_failure:
            raise RuntimeError("refusing to repeat or overlap a GPT handoff; the previous send is not proven unsent")
        receipt_links = [str(item) for item in (github_publish_receipt.get("raw_links") or [])]
        if not receipt_links or receipt_links != [
            str(item) for item in (previous_handoff.get("github_raw_links") or [])
        ]:
            raise RuntimeError("refusing GPT recovery because the unsent handoff links do not match the publish receipt")
        attempts_dir = run_root / "chatgpt_send_attempts"
        attempts_dir.mkdir(parents=True, exist_ok=True)
        attempt_number = 1
        while (attempts_dir / f"attempt-{attempt_number:03d}-not-sent.json").exists():
            attempt_number += 1
        _atomic_json(attempts_dir / f"attempt-{attempt_number:03d}-not-sent.json", previous_send_receipt)
        reuse_handoff_state = previous_handoff
        reuse_publish_result = github_publish_receipt
    elif previous_handoff is not None:
        safe_before_send_state = (
            previous_handoff.get("chatgpt_state") in {"waiting", "starting_bridge", "failed_before_send"}
            and not previous_handoff.get("chatgpt_started_at")
            and previous_handoff.get("github_state") == "completed"
            and github_publish_receipt is not None
            and github_publish_receipt.get("pushed") is True
        )
        if not safe_before_send_state:
            raise RuntimeError("GPT handoff state is not proven to be before-send; inspect it before recovery")
        reuse_handoff_state = previous_handoff
        reuse_publish_result = github_publish_receipt

    manifest = _read_json(run_root / "run_manifest.json")
    state = _read_json(run_root / "timeline_sop_state.json")
    source_records = _read_source_manifest(run_root)
    if not manifest or not state or not source_records:
        raise RuntimeError("run folder is missing its manifest, state, or timeline source list")
    timeline_number = int(manifest.get("timeline_number") or 0)
    if not 1 <= timeline_number <= 999:
        raise RuntimeError("run manifest has an invalid timeline number")
    if state.get("terminal") == "ready_for_manual_submission":
        raise RuntimeError("this timeline run is already complete")
    source_ids = [str(item.get("video_id") or "").strip() for item in source_records]
    import_receipts = [
        _read_json(run_root / "biliup_imports" / f"{video_id}.json")
        for video_id in source_ids
    ]
    if any(not receipt or receipt.get("status") != "completed" for receipt in import_receipts):
        raise RuntimeError("not every source has a completed Universal Import receipt")
    asr_receipt = _read_json(run_root / "asr_log_receipt.json")
    asr_path = Path(str((asr_receipt or {}).get("path") or ""))
    if not asr_path.is_file():
        raise RuntimeError("the completed ASR persistent log is missing")
    asr_summary = _parse_asr_terminal_json(asr_path, run_root)
    context = _read_json(run_root / "biliup_v3_context.json")
    if not context:
        raise RuntimeError("Biliup V3 context is missing; GPT handoff cannot be reconstructed")
    try:
        run_started = datetime.fromisoformat(str(manifest["started_at"]))
    except (KeyError, ValueError) as exc:
        raise RuntimeError("run manifest has no valid original start time") from exc

    lock = TimelineRunLock(timeline_number)
    lock.acquire()
    try:
        ledger = RunLedger(
            run_root,
            timeline_number,
            initial_state=state,
        )
        ledger.record(
            "biliup_import",
            "completed",
            f"confirmed source folders={len(import_receipts)}/{len(source_records)} from saved import receipts",
        )
        ledger.record(
            "private_publish_and_web_gpt",
            "running",
            (
                "retrying only a bridge-start failure proven not_sent; reusing the existing private prompt and publish receipt"
                if previous_send_receipt is not None
                else "resuming from verified ASR, V3 context, and completed import receipts before the GPT send"
            ),
            expected_checkpoint="publish private prompt, send raw links once, and save the GPT answer",
        )
        ledger.record("workflow", "running", "resuming only the missing GPT and draft-apply lanes")
        try:
            result = _prepare_publish_and_send(
                timeline_number=timeline_number,
                run_root=run_root,
                sources=source_records,
                asr_summary=asr_summary,
                context=context,
                state_path=run_root / "gpt_handoff_state.json",
                local_config_root=REPO_ROOT,
                run_started=run_started,
                existing_handoff_state=reuse_handoff_state,
                existing_publish_result=reuse_publish_result,
            )
        except Exception as exc:  # noqa: BLE001 - preserve actual send ambiguity and never retry here.
            receipt = _read_json(run_root / "chatgpt_send_receipt.json") or {}
            handoff = _read_json(run_root / "gpt_handoff_state.json") or {}
            send_status = str(receipt.get("status") or "")
            if send_status in {"sending", "unknown_or_failed"}:
                lane_state = "unknown"
                next_action = "Inspect the saved send receipt and web bridge conversation; do not resend automatically"
            elif handoff.get("github_state") == "completed":
                lane_state = "partial"
                next_action = "Inspect the private publish and send receipts before continuing; do not publish or send again automatically"
            else:
                lane_state = "failed"
                next_action = "Inspect the saved GPT handoff failure log before resuming"
            _append_log(run_root / "timeline_sop_failure.log", traceback.format_exc())
            ledger.record(
                "private_publish_and_web_gpt",
                lane_state,
                f"{type(exc).__name__}: {exc}",
                next_action=next_action,
            )
            ledger.record("biliup_draft_apply", "skipped", "No validated GPT answer is available")
            ledger.record("workflow", "failed", "GPT recovery did not reach a verified complete answer")
            return _finish_run(ledger, run_root)

        ledger.record(
            "private_publish_and_web_gpt",
            "completed",
            f"answer={result.get('response_path')}; final_songlist={result.get('final_songlist_path')}; "
            f"songlist={result.get('songlist_validation')}; V3={result.get('v3_validation')}",
        )
        expected_v3_ids = list(result.get("expected_v3_ids") or [])
        imported_ids = {
            str(receipt.get("source_video_id") or receipt.get("video_id") or "")
            for receipt in import_receipts
            if isinstance(receipt, dict)
        }
        if (
            result.get("complete_v3_markdown")
            and expected_v3_ids
            and set(expected_v3_ids).issubset(imported_ids)
        ):
            ledger.record(
                "biliup_draft_apply",
                "running",
                expected_checkpoint="apply the verified Markdown to matching open drafts and read back the receipt",
            )
            try:
                answer = str((result.get("response") or {}).get("answer") or "")
                receipt = _apply_songlist(answer, expected_v3_ids, run_root)
                _atomic_json(run_root / "biliup_draft_apply_receipt.json", receipt)
                ledger.record(
                    "biliup_draft_apply",
                    "completed",
                    "Biliup accepted the verified Markdown for local drafts; no submission was called",
                )
            except Exception as exc:  # noqa: BLE001 - the GPT send is already complete and must not be repeated.
                _append_log(run_root / "timeline_sop_failure.log", traceback.format_exc())
                ledger.record("biliup_draft_apply", "failed", f"{type(exc).__name__}: {exc}")
        else:
            ledger.record(
                "biliup_draft_apply",
                "skipped",
                "GPT answer does not contain a complete V3 payload matching the imported source IDs",
            )
        ledger.record("workflow", "completed", "GPT recovery lane reached a terminal result")
        return _finish_run(ledger, run_root)
    finally:
        lock.release()


def _read_asr_output_for_process(
    process: subprocess.Popen[Any],
    console_path: Path,
    log_dir: Path,
    run_root: Path,
) -> dict[str, Any]:
    log_path = _find_persistent_asr_log(console_path, log_dir)
    if not log_path:
        raise RuntimeError(f"ASR wrapper finished without a persistent log in {log_dir}")
    _atomic_json(run_root / "asr_log_receipt.json", {"path": str(log_path), "found_at": _stamp()})
    if process.returncode != 0:
        raise RuntimeError(f"ASR wrapper exit code was {process.returncode}; see {log_path}")
    return _parse_asr_terminal_json(log_path, run_root)


def run_timeline_sop(
    timeline_number: int,
    *,
    original_t0: datetime | None = None,
    continued_from_run_ids: list[str] | None = None,
    _on_run_root: Callable[[Path], None] | None = None,
) -> int:
    if not 1 <= timeline_number <= 999:
        raise ValueError("timeline number must be between 1 and 999")
    attempt_started = datetime.now().astimezone()
    if original_t0 is not None:
        if original_t0.tzinfo is None:
            raise ValueError("original T0 must include a timezone offset")
        t0 = original_t0.astimezone(attempt_started.tzinfo)
        elapsed_offset_seconds = (attempt_started - t0).total_seconds()
        if elapsed_offset_seconds < 0:
            raise ValueError("original T0 cannot be in the future")
    else:
        t0 = attempt_started
        elapsed_offset_seconds = 0.0
    run_started = t0
    RUNS_ROOT.mkdir(parents=True, exist_ok=True)
    run_id = attempt_started.strftime("%Y%m%dT%H%M%S") + f"_Timeline{timeline_number}_{os.getpid()}"
    run_root = RUNS_ROOT / run_id
    run_root.mkdir(parents=False, exist_ok=False)
    log_dir = run_root / "logs"
    log_dir.mkdir()
    ledger = RunLedger(
        run_root,
        timeline_number,
        started_at=t0.isoformat(timespec="milliseconds"),
        elapsed_offset_seconds=elapsed_offset_seconds,
    )
    lock = TimelineRunLock(timeline_number)
    try:
        lock.acquire()
    except Exception as exc:
        ledger.record("workflow", "failed", f"{type(exc).__name__}: {exc}")
        return _finish_run(ledger, run_root)
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix=f"timeline-{timeline_number}")
    future_account: Future[int] | None = None
    future_context: Future[dict[str, Any]] | None = None
    future_import: Future[dict[str, Any]] | None = None
    future_gpt: Future[dict[str, Any]] | None = None
    future_apply: Future[dict[str, Any]] | None = None
    pending_import: dict[str, Any] | None = None
    import_receipts: dict[str, dict[str, Any]] = {}
    stability: dict[str, tuple[tuple[Any, ...], float]] = {}
    asr_summary: dict[str, Any] | None = None
    gpt_result: dict[str, Any] | None = None
    account_uid: int | None = None
    context: dict[str, Any] = {}
    context_ready = False
    context_started = False
    render_started_epoch: float | None = None
    resolve_console = run_root / "logs" / "resolve_render_worker.log"
    asr_console = run_root / "logs" / "asr_wrapper_console.log"
    run_meta = {
        "run_id": run_id,
        "timeline_number": timeline_number,
        "started_at": ledger.state["started_at"],
        "attempt_started_at": attempt_started.isoformat(timespec="milliseconds"),
        "continued_from_run_ids": list(continued_from_run_ids or []),
        "run_root": str(run_root),
        "render_output_root": str(RENDER_OUTPUT_ROOT),
        "manual_submission_required": True,
        "automatic_submission_called": False,
    }
    _atomic_json(run_root / "run_manifest.json", run_meta)
    if _on_run_root is not None:
        _on_run_root(run_root)

    try:
        if not ASR_WRAPPER.is_file():
            raise FileNotFoundError(f"ASR wrapper is missing: {ASR_WRAPPER}")
        ledger.record(
            "resolve_export_render",
            "running",
            expected_checkpoint="Resolve exports Timeline N ALE/EDL, verifies the 4500 Individual Clips job, and starts rendering",
        )
        resolve_process = _start_resolve_worker(timeline_number, run_root, resolve_console)
        export_ready = run_root / "resolve_export_ready.json"
        export_deadline = time.monotonic() + EXPORT_WAIT_SECONDS
        while time.monotonic() < export_deadline and not export_ready.is_file():
            if resolve_process.poll() is not None:
                break
            time.sleep(0.5)
        ready_receipt = _read_json(export_ready)
        if not ready_receipt:
            worker_exit_code = resolve_process.poll()
            worker_state = _read_json(render_state_path) or {}
            if worker_exit_code is None:
                resolve_process.terminate()
                try:
                    resolve_process.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    resolve_process.kill()
                    resolve_process.wait(timeout=5.0)
            else:
                ledger.state["resolve_worker_exit_code"] = worker_exit_code
            failure_detail = _resolve_worker_failure_detail(
                worker_exit_code,
                worker_state,
                resolve_console,
                EXPORT_WAIT_SECONDS,
            )
            ledger.record(
                "resolve_export_render",
                "failed",
                failure_detail,
            )
            ledger.record("asr", "skipped", "ALE/EDL export is required to start the recognition lane")
            return _finish_run(ledger, run_root)

        sources = _read_source_manifest(run_root)
        if not sources:
            ledger.record("asr", "failed", "Export receipt exists but source manifest has no valid video IDs")
            return _finish_run(ledger, run_root)
        _atomic_json(run_root / "source_import_plan.json", {"sources": sources})
        ledger.record(
            "asr",
            "running",
            expected_checkpoint="full-folder-identify completes ASR and writes per-source web search prompts",
        )
        asr_process: subprocess.Popen[Any] | None = None
        asr_reader: threading.Thread | None = None
        asr_start_monotonic = time.monotonic()
        asr_done = False
        asr_error = ""
        try:
            asr_process, asr_reader = _start_asr(run_root, log_dir, asr_console)
        except Exception as exc:  # noqa: BLE001 - Resolve rendering and Biliup imports remain independent.
            asr_done = True
            asr_error = f"{type(exc).__name__}: {exc}"
            ledger.record("asr", "failed", asr_error)

        ledger.record(
            "biliup_account_selection",
            "running",
            expected_checkpoint="select the unique non-expired Bilibili account before the first import",
        )

        def select_account() -> int:
            from app.biliup_mcp import BiliupMcpClient

            client = BiliupMcpClient.from_default_config()
            return _select_account(client)

        future_account = executor.submit(select_account)

        ledger.record(
            "biliup_import",
            "running",
            expected_checkpoint="each complete source folder has exactly its ALE/EDL event count and stable V1 MP4 files",
        )
        render_state_path = run_root / "resolve_render_state.json"
        render_done_epoch: float | None = None
        render_state_seen = ""
        account_error = ""
        context_error = ""
        context = {}
        gpt_error = ""
        import_error = ""
        last_wait_report = time.monotonic()
        no_progress_since = time.monotonic()

        while True:
            now = time.monotonic()
            resolve_state = _read_json(render_state_path) or {}
            current_render_state = str(resolve_state.get("render_state") or "starting")
            if resolve_state.get("render_started_at") and render_started_epoch is None:
                try:
                    render_started_epoch = datetime.fromisoformat(
                        str(resolve_state["render_started_at"])
                    ).timestamp()
                    no_progress_since = now
                except ValueError:
                    render_started_epoch = None
            if current_render_state != render_state_seen:
                render_state_seen = current_render_state
                if current_render_state in {"failed", "timed_out"}:
                    ledger.record(
                        "resolve_export_render",
                        "partial",
                        str(resolve_state.get("render_error") or resolve_state.get("error") or current_render_state),
                    )
                elif current_render_state == "completed":
                    render_done_epoch = now
                    ledger.record(
                        "resolve_export_render",
                        "completed",
                        f"render job={resolve_state.get('render_job_id')}; output={RENDER_OUTPUT_ROOT}",
                    )

            if not asr_done and asr_process and asr_process.poll() is not None:
                if asr_reader:
                    asr_reader.join(timeout=3.0)
                asr_done = True
                try:
                    asr_summary = _read_asr_output_for_process(asr_process, asr_console, log_dir, run_root)
                    ledger.record(
                        "asr",
                        "completed",
                        f"elapsed={asr_summary.get('workflow_elapsed_seconds')}s; "
                        f"folders={asr_summary.get('folders')}; prompts={len(asr_summary.get('merged_markdown_prompts') or [])}",
                    )
                except Exception as exc:  # noqa: BLE001
                    asr_error = f"{type(exc).__name__}: {exc}"
                    ledger.record("asr", "failed", asr_error)
                no_progress_since = now
            elif not asr_done and asr_process and now - asr_start_monotonic > ASR_TIMEOUT_SECONDS:
                asr_done = True
                try:
                    _terminate_process_tree(asr_process)
                    asr_error = f"ASR wrapper exceeded {ASR_TIMEOUT_SECONDS}s and its process tree was stopped"
                except Exception as exc:  # noqa: BLE001 - keep timeout failure explicit in the ledger.
                    asr_error = (
                        f"ASR wrapper exceeded {ASR_TIMEOUT_SECONDS}s; process-tree stop failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
                ledger.record("asr", "timed_out", asr_error)

            if future_account and future_account.done():
                try:
                    account_uid = future_account.result()
                    ledger.record("biliup_account_selection", "completed", f"selected eligible account uid={account_uid}")
                except Exception as exc:  # noqa: BLE001
                    account_error = f"{type(exc).__name__}: {exc}"
                    ledger.record("biliup_account_selection", "failed", account_error)
                future_account = None

            sources_by_id = {str(item["video_id"]): item for item in sources}
            if render_started_epoch is not None and account_uid is not None and future_import is None:
                output_folders = _discover_output_folders(RENDER_OUTPUT_ROOT)
                for video_id, source in sources_by_id.items():
                    if video_id in import_receipts:
                        continue
                    folder = output_folders.get(video_id)
                    if folder is None:
                        continue
                    snapshot, reason = _source_folder_snapshot(
                        folder,
                        int(source.get("expected_count") or 0),
                        render_started_epoch,
                    )
                    if not snapshot:
                        stability.pop(video_id, None)
                        continue
                    previous = stability.get(video_id)
                    if not previous or previous[0] != snapshot:
                        stability[video_id] = (snapshot, now)
                        continue
                    if now - previous[1] < SOURCE_STABLE_SECONDS:
                        continue
                    path = str(folder.resolve())
                    _atomic_json(
                        run_root / "biliup_imports" / f"{video_id}.json",
                        {
                            "video_id": video_id,
                            "status": "dispatching",
                            "started_at": _stamp(),
                            "folder": path,
                            "files": [str(item) for item in sorted(folder.glob("V1-*.mp4"))],
                            "expected_count": int(source.get("expected_count") or 0),
                            "clip_date": str(source.get("clip_date") or ""),
                            "uid": account_uid,
                        },
                    )
                    ledger.record(
                        "biliup_import",
                        "running",
                        f"dispatching source={video_id}; files={len(snapshot)}; route uses existing Universal Import",
                        expected_checkpoint=f"readback template, route, source ID, and {len(snapshot)} parts",
                    )
                    future_import = executor.submit(
                        _import_source_folder,
                        account_uid,
                        video_id,
                        folder,
                        int(source.get("expected_count") or 0),
                        str(source.get("clip_date") or ""),
                        run_root,
                    )
                    pending_import = source
                    no_progress_since = now
                    break

            if future_import and future_import.done():
                source_id = str((pending_import or {}).get("video_id") or "")
                try:
                    receipt = future_import.result()
                    import_receipts[source_id] = receipt
                    ledger.record(
                        "biliup_import",
                        "running",
                        f"source={source_id} imported; session={receipt.get('session_id')}; "
                        f"template={receipt.get('template_name')}; parts={receipt.get('part_count')}",
                    )
                except Exception as exc:  # noqa: BLE001 - continue other sources after a source-local failure.
                    import_error = f"{type(exc).__name__}: {exc}"
                    failed_receipt = {
                        "video_id": source_id,
                        "status": "failed_or_unknown",
                        "finished_at": _stamp(),
                        "error": import_error,
                        "automatic_retry": False,
                    }
                    import_receipts[source_id] = failed_receipt
                    _atomic_json(run_root / "biliup_imports" / f"{source_id}.json", failed_receipt)
                    ledger.record("biliup_import", "partial", f"source={source_id}: {import_error}")
                future_import = None
                pending_import = None
                no_progress_since = now

            render_terminal = current_render_state in {"completed", "failed", "timed_out"}
            if resolve_process.poll() is not None and not render_terminal:
                worker_state = _read_json(render_state_path) or {}
                current_render_state = str(worker_state.get("render_state") or "failed")
                if current_render_state not in {"completed", "failed", "timed_out"}:
                    current_render_state = "failed"
                    ledger.record(
                        "resolve_export_render",
                        "failed",
                        f"Resolve worker exited with state={worker_state.get('render_state') or 'missing'}",
                    )
                render_terminal = True
            if render_terminal and render_done_epoch is None:
                render_done_epoch = now
            imports_terminal = len(import_receipts) >= len(sources)
            if (
                render_terminal
                and future_import is None
                and future_account is None
                and render_done_epoch is not None
                and now - render_done_epoch >= SOURCE_SETTLE_AFTER_RENDER_SECONDS
            ):
                for source in sources:
                    video_id = str(source.get("video_id") or "")
                    if video_id in import_receipts:
                        continue
                    import_receipts[video_id] = {
                        "video_id": video_id,
                        "status": "not_imported",
                        "finished_at": _stamp(),
                        "reason": "render ended but the folder did not reach the expected stable event count",
                        "automatic_retry": False,
                    }
                    ledger.record("biliup_import", "partial", f"source={video_id}: expected output folder was incomplete")
                imports_terminal = True

            if asr_done and imports_terminal and future_import is None and not context_started:
                context_started = True
                if asr_error:
                    context = {
                        "items": [],
                        "naming_prompt": "",
                        "unmatched_video_ids": [str(item.get("video_id") or "") for item in sources],
                        "unmatched_errors": [
                            {"video_id": str(item.get("video_id") or ""), "reason": "ASR did not produce a final songlist"}
                            for item in sources
                        ],
                    }
                    context_ready = True
                    _atomic_json(run_root / "biliup_v3_context.json", context)
                    ledger.record("biliup_v3_context", "skipped", "ASR did not produce prompts")
                else:
                    imported_ids = {
                        video_id
                        for video_id, receipt in import_receipts.items()
                        if receipt.get("status") == "completed"
                    }
                    imported_sources = [
                        source
                        for source in sources
                        if str(source.get("video_id") or "") in imported_ids
                    ]
                    if account_uid is None or not imported_sources:
                        context_error = account_error or "No imported Biliup drafts are available for V3 context"
                        context = {
                            "items": [],
                            "naming_prompt": "",
                            "unmatched_video_ids": [str(item.get("video_id") or "") for item in sources],
                            "unmatched_errors": [
                                {"video_id": str(item.get("video_id") or ""), "reason": context_error}
                                for item in sources
                            ],
                        }
                        context_ready = True
                        _atomic_json(run_root / "biliup_v3_context.json", context)
                        ledger.record("biliup_v3_context", "partial", context_error)
                    else:
                        ledger.record(
                            "biliup_v3_context",
                            "running",
                            expected_checkpoint="read the exact imported draft IDs, template names, submission links, and part counts",
                        )
                        future_context = executor.submit(_get_biliup_context, account_uid, imported_sources)

            if future_context and future_context.done():
                try:
                    context = future_context.result()
                    imported_ids = {
                        video_id
                        for video_id, receipt in import_receipts.items()
                        if receipt.get("status") == "completed"
                    }
                    unmatched_sources = [
                        item for item in sources if str(item.get("video_id") or "") not in imported_ids
                    ]
                    context.setdefault("unmatched_video_ids", [])
                    context.setdefault("unmatched_errors", [])
                    for source in unmatched_sources:
                        video_id = str(source.get("video_id") or "")
                        if video_id not in context["unmatched_video_ids"]:
                            context["unmatched_video_ids"].append(video_id)
                        context["unmatched_errors"].append(
                            {
                                "video_id": video_id,
                                "reason": str(import_receipts.get(video_id, {}).get("reason") or "Biliup import was not confirmed"),
                            }
                        )
                    _atomic_json(run_root / "biliup_v3_context.json", context)
                    context_ready = True
                    ledger.record(
                        "biliup_v3_context",
                        "partial" if context.get("unmatched_video_ids") else "completed",
                        f"matched={len(context.get('items') or [])}; unmatched={len(context.get('unmatched_video_ids') or [])}",
                    )
                except Exception as exc:  # noqa: BLE001 - song identification still proceeds without title context.
                    context_error = f"{type(exc).__name__}: {exc}"
                    context = {
                        "items": [],
                        "naming_prompt": "",
                        "unmatched_video_ids": [str(item.get("video_id") or "") for item in sources],
                        "unmatched_errors": [
                            {"video_id": str(item.get("video_id") or ""), "reason": context_error}
                            for item in sources
                        ],
                    }
                    _atomic_json(run_root / "biliup_v3_context.json", context)
                    context_ready = True
                    ledger.record("biliup_v3_context", "partial", context_error)
                future_context = None

            if asr_done and asr_summary and context_ready and not future_gpt and gpt_result is None:
                ledger.record(
                    "private_publish_and_web_gpt",
                    "running",
                    expected_checkpoint="publish merged prompt/comments to private GitHub, send raw links once, save GPT Markdown response",
                )
                handoff_path = run_root / "gpt_handoff_state.json"
                future_gpt = executor.submit(
                    _prepare_publish_and_send,
                    timeline_number=timeline_number,
                    run_root=run_root,
                    sources=sources,
                    asr_summary=asr_summary,
                    context=context,
                    state_path=handoff_path,
                    local_config_root=REPO_ROOT,
                    run_started=run_started,
                )

            if future_gpt and future_gpt.done():
                try:
                    gpt_result = future_gpt.result()
                    ledger.record(
                        "private_publish_and_web_gpt",
                        "completed",
                        f"answer={gpt_result.get('response_path')}; "
                        f"final_songlist={gpt_result.get('final_songlist_path')}; "
                        f"songlist={gpt_result.get('songlist_validation')}; "
                        f"V3={gpt_result.get('v3_validation')}",
                    )
                except Exception as exc:  # noqa: BLE001
                    gpt_error = f"{type(exc).__name__}: {exc}"
                    state = _read_json(run_root / "gpt_handoff_state.json") or {}
                    github_state = str(state.get("github_state") or "")
                    if github_state == "completed":
                        ledger.record("private_publish_and_web_gpt", "partial", gpt_error)
                    else:
                        ledger.record("private_publish_and_web_gpt", "failed", gpt_error)
                    gpt_result = {"complete_songlist_markdown": False, "complete_v3_markdown": False, "expected_v3_ids": []}
                future_gpt = None

            if imports_terminal and future_import is None and gpt_result is not None and future_apply is None:
                good_imports = [
                    value
                    for value in import_receipts.values()
                    if value.get("status") == "completed"
                ]
                good_source_ids = {str(value.get("source") or value.get("video_id") or "") for value in good_imports}
                expected_v3_ids = list(gpt_result.get("expected_v3_ids") or [])
                if not good_imports:
                    ledger.record("biliup_draft_apply", "skipped", "No Biliup imports were confirmed")
                elif not gpt_result.get("complete_v3_markdown") or not expected_v3_ids:
                    ledger.record(
                        "biliup_draft_apply",
                        "skipped",
                        f"GPT response does not contain a complete matching V3 JSON: {gpt_result.get('v3_validation')}",
                    )
                elif not set(expected_v3_ids).issubset(good_source_ids):
                    ledger.record(
                        "biliup_draft_apply",
                        "skipped",
                        "GPT V3 IDs do not exactly target the drafts confirmed by Universal Import",
                    )
                else:
                    ledger.record(
                        "biliup_draft_apply",
                        "running",
                        expected_checkpoint="apply full GPT Markdown to matching open draft IDs and read back the MCP receipt",
                    )
                    answer = str(gpt_result["response"]["answer"])
                    future_apply = executor.submit(_apply_songlist, answer, expected_v3_ids, run_root)

            if future_apply and future_apply.done():
                try:
                    result = future_apply.result()
                    _atomic_json(run_root / "biliup_draft_apply_receipt.json", result)
                    ledger.record(
                        "biliup_draft_apply",
                        "completed",
                        "Biliup accepted the V3 Markdown for local drafts; no queue submission was called",
                    )
                except Exception as exc:  # noqa: BLE001
                    ledger.record("biliup_draft_apply", "failed", f"{type(exc).__name__}: {exc}")
                future_apply = None
                no_progress_since = now

            if resolve_process.poll() is not None and "resolve_worker_exit_code" not in ledger.state:
                ledger.state["resolve_worker_exit_code"] = resolve_process.returncode
                worker_state = _read_json(render_state_path) or {}
                if worker_state.get("export_state") == "completed" and worker_state.get("render_state") == "completed":
                    ledger.record(
                        "resolve_export_render",
                        "completed",
                        f"Resolve worker exit={resolve_process.returncode}; verified job={worker_state.get('render_job_id')}",
                    )
                elif worker_state.get("export_state") == "completed":
                    ledger.record(
                        "resolve_export_render",
                        "partial",
                        str(worker_state.get("render_error") or worker_state.get("error") or "render did not complete"),
                    )
                else:
                    ledger.record(
                        "resolve_export_render",
                        "failed",
                        str(worker_state.get("error") or f"Resolve worker exit={resolve_process.returncode}"),
                    )

            asr_terminal = asr_done
            resolve_terminal = resolve_process.poll() is not None
            if asr_error and asr_terminal and imports_terminal and resolve_terminal:
                if "biliup_v3_context" not in ledger.state["lanes"]:
                    ledger.record("biliup_v3_context", "skipped", "ASR did not produce a final songlist")
                if "private_publish_and_web_gpt" not in ledger.state["lanes"]:
                    ledger.record("private_publish_and_web_gpt", "skipped", "ASR did not produce source prompts")
                if "biliup_draft_apply" not in ledger.state["lanes"]:
                    ledger.record("biliup_draft_apply", "skipped", "No GPT songlist is available to apply")
            gpt_state = (ledger.state["lanes"].get("private_publish_and_web_gpt") or {}).get("state")
            gpt_terminal = gpt_result is not None or gpt_state in {
                "completed",
                "failed",
                "partial",
                "skipped",
            }
            apply_terminal = future_apply is None and (
                "biliup_draft_apply" in ledger.state["lanes"]
                and ledger.state["lanes"]["biliup_draft_apply"]["state"] in {"completed", "failed", "skipped"}
            )
            if (
                resolve_terminal
                and asr_terminal
                and imports_terminal
                and future_import is None
                and future_account is None
                and future_context is None
                and gpt_terminal
                and apply_terminal
            ):
                break
            if now - last_wait_report >= 30:
                last_wait_report = now
                ledger.record(
                    "workflow",
                    "running",
                    f"resolve={current_render_state}; asr={'completed' if asr_done else 'running'}; "
                    f"imports={len(import_receipts)}/{len(sources)}; "
                    f"gpt={'completed' if gpt_result else 'running_or_waiting'}",
                    expected_checkpoint="continue independent lanes and record a timestamped checkpoint",
                )
            time.sleep(MAIN_POLL_SECONDS)

        if len(import_receipts) == len(sources):
            good_count = sum(value.get("status") == "completed" for value in import_receipts.values())
            if good_count == len(sources):
                ledger.record("biliup_import", "completed", f"confirmed source folders={good_count}/{len(sources)}")
            else:
                ledger.record("biliup_import", "partial", f"confirmed source folders={good_count}/{len(sources)}")
        elif import_error:
            ledger.record("biliup_import", "partial", import_error)
        if future_account is None and "biliup_account_selection" in ledger.state["lanes"]:
            account_state = ledger.state["lanes"]["biliup_account_selection"]["state"]
            if account_state not in {"completed", "failed", "skipped"}:
                ledger.record("biliup_account_selection", "partial", "Account selection did not reach a terminal result")
        if future_context is None and "biliup_v3_context" in ledger.state["lanes"]:
            context_state = ledger.state["lanes"]["biliup_v3_context"]["state"]
            if context_state not in {"completed", "failed", "partial", "skipped"}:
                ledger.record("biliup_v3_context", "partial", "V3 context did not reach a terminal result")
        _atomic_json(
            run_root / "biliup_import_summary.json",
            {
                "uid": account_uid,
                "sources": list(import_receipts.values()),
                "automatic_submission_called": False,
                "manual_submission_required": True,
            },
        )
        return _finish_run(ledger, run_root)
    except Exception as exc:  # noqa: BLE001 - persist unexpected coordinator failures as terminal lane states.
        detail = f"Unhandled {type(exc).__name__}: {exc}"
        _append_log(run_root / "timeline_sop_failure.log", traceback.format_exc())
        pending_futures = {
            "biliup_account_selection": future_account,
            "biliup_v3_context": future_context,
            "biliup_import": future_import,
            "private_publish_and_web_gpt": future_gpt,
            "biliup_draft_apply": future_apply,
        }
        for lane, lane_state in list(ledger.state.get("lanes", {}).items()):
            if lane_state.get("state") != "running":
                continue
            future = pending_futures.get(lane)
            if future is not None and not future.done():
                ledger.record(
                    lane,
                    "unknown",
                    f"{detail}; the lane operation may still be in flight. Inspect its receipt before any retry.",
                    next_action="Inspect the lane receipt and process state; do not retry an operation with an ambiguous result",
                )
            else:
                ledger.record(lane, "failed", detail)
        ledger.record("workflow", "failed", detail)
        return _finish_run(ledger, run_root)
    finally:
        executor.shutdown(wait=False, cancel_futures=False)
        lock.release()


def _discover_output_folders(output_root: Path) -> dict[str, Path]:
    if not output_root.is_dir():
        return {}
    try:
        from app.songfind.comment_precheck import _discover_video_folders

        return _discover_video_folders(output_root)
    except Exception:  # noqa: BLE001 - use only the project parser; do not guess directory names.
        return {}


def _import_source_folder(
    uid: int,
    video_id: str,
    folder: Path,
    expected_count: int,
    clip_date: str,
    run_root: Path,
) -> dict[str, Any]:
    from app.biliup_mcp import BiliupMcpClient

    files = sorted(
        (item for item in folder.glob("V1-*.mp4") if item.is_file()),
        key=lambda item: item.name.casefold(),
    )
    if len(files) != expected_count or any(item.stat().st_size <= 0 for item in files):
        raise RuntimeError(
            f"Source folder changed after its stable check: {len(files)}/{expected_count} non-empty MP4 files"
        )
    receipt_path = run_root / "biliup_imports" / f"{video_id}.json"
    receipt = _read_json(receipt_path) or {}
    receipt.update(
        {
            "status": "dispatching",
            "dispatch_started_at": _stamp(),
            "folder": str(folder.resolve()),
            "files": [str(item.resolve()) for item in files],
            "uid": uid,
            "video_id": video_id,
            "expected_count": expected_count,
            "clip_date": clip_date,
            "automatic_submission_called": False,
        }
    )
    _atomic_json(receipt_path, receipt)
    client = BiliupMcpClient.from_default_config()
    sessions_before = client.call_tool("list_sessions", {})
    if not isinstance(sessions_before, list):
        raise RuntimeError("Biliup did not return the existing draft session list")
    if any(
        isinstance(item, dict)
        and bool(item.get("autoSubmitEnabled"))
        and bool(item.get("isUniversalImportEntry"))
        for item in sessions_before
    ):
        raise RuntimeError(
            "The existing Universal Import entry has automatic submission enabled; "
            "no files were imported by this SOP call"
        )
    preview = client.call_tool(
        "preview_universal_import",
        {"uid": uid, "paths": [str(item.resolve()) for item in files]},
    )
    if not isinstance(preview, dict):
        raise RuntimeError("Universal Import route preview returned no structured result")
    if str(preview.get("videoId") or "") != video_id:
        raise RuntimeError("Universal Import route preview source ID does not match the requested source")
    expected_template = str(preview.get("targetTemplateName") or "").strip()
    if not expected_template:
        raise RuntimeError("Universal Import route preview has no matched or fallback template")

    # Universal Import is allowed to queue uploads. This workflow never calls
    # submit_session or set_session_auto_submit; final submission remains manual.
    result = client.call_tool(
        "run_universal_import",
        {
            "uid": uid,
            "paths": [str(item.resolve()) for item in files],
            "activate": True,
        },
    )
    if not isinstance(result, dict):
        raise RuntimeError("Universal Import returned no structured receipt")
    sessions = result.get("sessions")
    if not isinstance(sessions, list) or len(sessions) != 1 or not isinstance(sessions[0], dict):
        raise RuntimeError("Universal Import did not return exactly one source session")
    session = sessions[0]
    session_id = str(session.get("sessionId") or "")
    template_name = str(session.get("templateName") or "")
    part_count = int(session.get("partCount") or 0)
    active_session_id = str(result.get("activeSessionId") or "")
    if session.get("active") is not True or active_session_id != session_id:
        raise RuntimeError("Universal Import did not leave the actual receiving draft active")
    if not session_id or not template_name:
        raise RuntimeError("Universal Import readback is missing the active draft or matched template")
    if template_name != expected_template:
        raise RuntimeError(
            f"Universal Import selected {template_name!r}; route preview expected {expected_template!r}"
        )
    if part_count != expected_count:
        raise RuntimeError(
            f"Universal Import readback part count={part_count}, expected={expected_count}"
        )

    sessions_after = client.call_tool("list_sessions", {})
    if not isinstance(sessions_after, list):
        raise RuntimeError("Biliup did not return a session readback after Universal Import")
    target_sessions = [
        item
        for item in sessions_after
        if isinstance(item, dict) and str(item.get("sessionId") or "") == session_id
    ]
    if len(target_sessions) != 1:
        raise RuntimeError("The imported draft was not found exactly once in Biliup session readback")
    if bool(target_sessions[0].get("autoSubmitEnabled")):
        raise RuntimeError(
            "The imported draft has automatic submission enabled; the SOP did not change that setting"
        )

    queue_receipt = client.call_tool("queue_session_videos", {"sessionId": session_id})
    if not isinstance(queue_receipt, dict):
        raise RuntimeError("Biliup did not return a structured upload-queue receipt")
    queue_after = client.call_tool("list_upload_queue", {})
    if not isinstance(queue_after, list):
        raise RuntimeError("Biliup did not return the upload queue readback")
    expected_names = {item.name.casefold() for item in files}
    queued_names = {
        str(item.get("fileName") or "").casefold()
        for item in queue_after
        if isinstance(item, dict)
        and int(item.get("uid") or 0) == uid
        and str(item.get("templateName") or "") == template_name
    }
    missing_queue_names = sorted(expected_names - queued_names)
    if missing_queue_names:
        raise RuntimeError(
            "Biliup queue readback is missing imported files: " + ", ".join(missing_queue_names)
        )
    receipt.update(
        {
            "status": "completed",
            "finished_at": _stamp(),
            "session_id": session_id,
            "template_name": template_name,
            "part_count": part_count,
            "source_video_id": video_id,
            "clip_date": clip_date,
            "route_preview": preview,
            "queue_receipt": queue_receipt,
            "queue_readback_count": len(expected_names),
            "season_id": session.get("seasonId"),
            "section_id": session.get("sectionId"),
            "import_result": result,
        }
    )
    _atomic_json(receipt_path, receipt)
    return {
        "status": "completed",
        "session_id": session_id,
        "template_name": template_name,
        "part_count": part_count,
        "source": video_id,
        "queue_receipt": queue_receipt,
    }


def run_timeline_batch(
    timeline_numbers: list[int],
    *,
    original_t0: datetime | None = None,
    continued_from_run_ids: list[str] | None = None,
    requested_spec: str = "",
) -> int:
    if not timeline_numbers:
        raise ValueError("at least one timeline number is required")
    if any(not 1 <= number <= 999 for number in timeline_numbers):
        raise ValueError("timeline numbers must be between 1 and 999")
    if len(set(timeline_numbers)) != len(timeline_numbers):
        raise ValueError("timeline batch contains a duplicate number")

    batch_started = datetime.now().astimezone()
    batch_id = batch_started.strftime("%Y%m%dT%H%M%S_%f") + f"_TimelineBatch_{os.getpid()}"
    batch_root = RUNS_ROOT / "_batches" / batch_id
    batch_root.mkdir(parents=True, exist_ok=False)
    manifest_path = batch_root / "batch_manifest.json"
    manifest: dict[str, Any] = {
        "schema": "timeline-number-sop-batch/v1",
        "batch_id": batch_id,
        "requested_spec": requested_spec,
        "timeline_numbers": timeline_numbers,
        "started_at": batch_started.isoformat(timespec="milliseconds"),
        "updated_at": _stamp(),
        "state": "running",
        "manual_submission_required": True,
        "automatic_submission_called": False,
        "runs": [],
    }
    _atomic_json(manifest_path, manifest)

    for timeline_number in timeline_numbers:
        item: dict[str, Any] = {
            "timeline_number": timeline_number,
            "state": "running",
            "started_at": _stamp(),
            "exit_code": None,
        }
        manifest["runs"].append(item)
        manifest["updated_at"] = _stamp()
        _atomic_json(manifest_path, manifest)

        def record_run_root(path: Path, entry: dict[str, Any] = item) -> None:
            entry["run_root"] = str(path)
            manifest["updated_at"] = _stamp()
            _atomic_json(manifest_path, manifest)

        try:
            exit_code = run_timeline_sop(
                timeline_number,
                original_t0=original_t0,
                continued_from_run_ids=continued_from_run_ids,
                _on_run_root=record_run_root,
            )
            item["exit_code"] = int(exit_code)
            run_root = Path(str(item.get("run_root") or ""))
            state = _read_json(run_root / "timeline_sop_state.json") if str(run_root) else None
            item["terminal"] = str((state or {}).get("terminal") or "unknown")
            item["state"] = "completed" if exit_code == 0 else "partial"
            if state:
                item["required_lane_states"] = state.get("required_lane_states", {})
        except Exception as exc:  # noqa: BLE001 - continue later independent timeline runs.
            item["exit_code"] = 2
            item["state"] = "failed"
            item["error"] = f"{type(exc).__name__}: {exc}"
            _append_log(batch_root / f"Timeline {timeline_number} failure.log", traceback.format_exc())
        finally:
            item["finished_at"] = _stamp()
            manifest["updated_at"] = _stamp()
            _atomic_json(manifest_path, manifest)

    complete = all(item.get("exit_code") == 0 for item in manifest["runs"])
    manifest["state"] = "completed" if complete else "partial"
    manifest["finished_at"] = _stamp()
    manifest["elapsed_seconds"] = round(
        (datetime.fromisoformat(manifest["finished_at"]) - batch_started).total_seconds(),
        3,
    )
    _atomic_json(manifest_path, manifest)
    print(f"TIMELINE_SOP_BATCH_TERMINAL={'COMPLETED' if complete else 'PARTIAL'}")
    print(f"TIMELINE_SOP_BATCH_ROOT={batch_root}")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0 if complete else 2


def _finish_run(ledger: RunLedger, run_root: Path) -> int:
    for lane, lane_state in list(ledger.state.get("lanes", {}).items()):
        if lane_state.get("state") == "running":
            ledger.record(
                lane,
                "failed",
                "The coordinator reached a terminal exit without a terminal receipt for this lane.",
                next_action="Inspect the lane log and receipt; resume only after confirming whether an external action completed",
            )
    required = {
        "resolve_export_render",
        "asr",
        "biliup_import",
        "private_publish_and_web_gpt",
        "biliup_draft_apply",
    }
    lanes = ledger.state.get("lanes", {})
    states = {name: (lanes.get(name) or {}).get("state") for name in required}
    complete = (
        states.get("resolve_export_render") == "completed"
        and states.get("asr") == "completed"
        and states.get("biliup_import") == "completed"
        and states.get("private_publish_and_web_gpt") == "completed"
        and states.get("biliup_draft_apply") == "completed"
    )
    ledger.state["terminal"] = "ready_for_manual_submission" if complete else "partial"
    ledger.state["manual_submission"] = "required_after_user_review"
    ledger.state["automatic_submission_called"] = False
    ledger.state["finished_at"] = _stamp()
    ledger.state["required_lane_states"] = states
    ledger._write()
    print(f"TIMELINE_SOP_TERMINAL={'READY_FOR_MANUAL_SUBMISSION' if complete else 'PARTIAL'}")
    print(f"TIMELINE_SOP_RUN_ROOT={run_root}")
    print(json.dumps(ledger.state, ensure_ascii=False, indent=2))
    return 0 if complete else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run one or more numbered Resolve + ASR + private GitHub + web GPT + Biliup draft SOPs."
    )
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--timeline-number", type=int, help="run one timeline (legacy option)")
    selection.add_argument(
        "--timeline-spec",
        help="one number, inclusive range, or list, for example 23, 18-21, or 18,20,23",
    )
    selection.add_argument(
        "--resume-gpt-run",
        type=Path,
        help="resume only the GPT handoff for a run with verified ASR/import receipts and no prior send receipt",
    )
    parser.add_argument("--original-t0", type=datetime.fromisoformat)
    parser.add_argument("--continued-from", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        if args.resume_gpt_run is not None:
            return resume_timeline_gpt(args.resume_gpt_run)
        if args.timeline_spec is not None:
            timeline_numbers = parse_timeline_numbers(args.timeline_spec)
            return run_timeline_batch(
                timeline_numbers,
                original_t0=args.original_t0,
                continued_from_run_ids=args.continued_from,
                requested_spec=args.timeline_spec,
            )
        if not 1 <= args.timeline_number <= 999:
            raise ValueError("timeline number must be between 1 and 999")
        return run_timeline_sop(
            args.timeline_number,
            original_t0=args.original_t0,
            continued_from_run_ids=args.continued_from,
        )
    except Exception as exc:  # noqa: BLE001 - DOpus gets a durable, user-visible failure receipt.
        print(f"TIMELINE_SOP_START_FAILED: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
