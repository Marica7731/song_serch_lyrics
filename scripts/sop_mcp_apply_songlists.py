"""Reusable AI/MCP workflow script for Timeline SOP post-import naming & queueing.

Watches completed `biliup_imports/*.json` receipts in one or more SOP run
directories (or a parent `--batch-dir`), applies finalized V3 songlist JSON
items (`biliup-title-naming/v3`) via Biliup local MCP, strictly verifies all
metadata and part titles by read-back, and queues uploads (`queue_session_videos`).

By default this script NEVER submits and ALWAYS enforces `autoSubmitEnabled=false`
to avoid Biliup's client-side 10s retry storm on Bilibili rate limits (`137022`).
Submission is strictly opt-in via `--submit` when explicitly authorized for the batch.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_TOKEN_FILE = Path(os.environ.get("APPDATA", ""), "com.biliup.app", "mcp-token")
DEFAULT_BILIUP_LOG_DIR = Path(os.environ.get("APPDATA", ""), "biliup", "logs")
DEFAULT_MCP_URL = "http://127.0.0.1:8765/mcp"

BACKOFF_SCHEDULE_SEC = [45 * 60, 60 * 60, 90 * 60, 120 * 60, 120 * 60]
SUBMIT_SUCCESS_GAP_SEC = 90
UNKNOWN_MARKERS = ("未确定", "未确认")


def log_line(msg: str, log_file: Path | None) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def mcp_call(
    tool: str,
    args: dict[str, Any] | None = None,
    *,
    mcp_url: str = DEFAULT_MCP_URL,
    token_file: Path = DEFAULT_TOKEN_FILE,
    timeout: int = 90,
) -> dict[str, Any]:
    token = token_file.read_text(encoding="utf-8").strip()
    payload = {
        "jsonrpc": "2.0",
        "id": tool,
        "method": "tools/call",
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            },
            "name": tool,
            "arguments": args or {},
        },
    }
    req = urllib.request.Request(
        mcp_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": tool,
            "Origin": mcp_url.rsplit("/mcp", 1)[0],
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("result", {})


def mcp_error_text(res: dict[str, Any]) -> str:
    parts = [
        str(c["text"])
        for c in (res.get("content") or [])
        if isinstance(c, dict) and c.get("text")
    ]
    if res.get("structuredContent"):
        parts.append(json.dumps(res["structuredContent"], ensure_ascii=False))
    return " | ".join(parts)


def is_rate_limit_error(text: str) -> bool:
    return (
        "137022" in text
        or "投稿过于频繁" in text
        or "请求过于频繁" in text
    )


def load_songlist_items(songlist_paths: list[Path]) -> dict[str, dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    for md_path in songlist_paths:
        text = md_path.read_text(encoding="utf-8")
        blocks = re.findall(r"```json\s*(\{.*?\})\s*```", text, re.S)
        if not blocks:
            raise ValueError(f"No JSON block found in songlist: {md_path}")
        v3 = json.loads(blocks[-1])
        if v3.get("schema") != "biliup-title-naming/v3":
            raise ValueError(f"Unexpected schema in {md_path}: {v3.get('schema')!r}")
        for it in v3.get("items") or []:
            vid = str(it.get("video_id") or "").strip()
            if not vid:
                raise ValueError(f"Missing video_id in {md_path}")
            items[vid] = it
    if not items:
        raise ValueError("Loaded 0 songlist items")
    return items


def resolve_run_roots(batch_dir: Path | None, explicit_roots: list[Path]) -> list[Path]:
    roots = list(explicit_roots)
    if batch_dir is not None:
        bm = json.loads((batch_dir / "batch_manifest.json").read_text(encoding="utf-8-sig"))
        for r in bm.get("runs") or []:
            rr = r.get("run_root")
            if rr:
                p = Path(rr)
                if p not in roots:
                    roots.append(p)
    if not roots:
        raise ValueError("Provide --batch-dir or at least one --run-root")
    return roots


def is_runs_completed(batch_dir: Path | None, run_roots: list[Path]) -> bool:
    if batch_dir is not None:
        bm = json.loads((batch_dir / "batch_manifest.json").read_text(encoding="utf-8-sig"))
        if bm.get("state") == "completed":
            return True
        runs = bm.get("runs") or []
        return bool(runs) and all(r.get("state") == "completed" for r in runs)
    done = []
    for root in run_roots:
        state_file = root / "timeline_sop_state.json"
        if not state_file.is_file():
            done.append(False)
            continue
        st = json.loads(state_file.read_text(encoding="utf-8-sig"))
        done.append(st.get("terminal") == "completed" or st.get("state") == "completed")
    return bool(done) and all(done)


def collect_completed_imports(run_roots: list[Path]) -> set[str]:
    completed: set[str] = set()
    for root in run_roots:
        imp_dir = root / "biliup_imports"
        if not imp_dir.is_dir():
            continue
        for jf in imp_dir.glob("*.json"):
            try:
                if json.loads(jf.read_text(encoding="utf-8-sig")).get("status") == "completed":
                    completed.add(jf.stem)
            except Exception:
                continue
    return completed


def extract_vid_from_session(detail: dict[str, Any]) -> str:
    fields = detail.get("fields") or {}
    for key in ("imported_source_url", "source"):
        m = re.search(r"(?:youtu\.be/|v=)([0-9A-Za-z_-]{11})", str(fields.get(key) or ""))
        if m:
            return m.group(1)
    for v in fields.get("videos") or []:
        for key in ("videoname", "filename", "path", "title"):
            m = re.search(r"\[([0-9A-Za-z_-]{11})\]", str(v.get(key) or ""))
            if m:
                return m.group(1)
    return ""


def strictly_verify_session(detail: dict[str, Any], item: dict[str, Any]) -> tuple[bool, str]:
    f = detail.get("fields") or {}
    title = str(f.get("title") or "").strip()
    videos = f.get("videos") or []
    parts = [str(v.get("title") or "") for v in videos]
    has_cover = bool(f.get("hasCover") or f.get("coverUrl"))
    source = str(f.get("source") or "").strip()
    season_id = f.get("season_id")
    tid = f.get("tid")
    unknowns = [p for p in parts if any(mk in p for mk in UNKNOWN_MARKERS)]
    expected_title = str(item.get("final_title") or "").strip()
    expected_parts = [str(p) for p in (item.get("part_titles") or [])]
    ok = (
        title == expected_title
        and parts == expected_parts
        and has_cover
        and bool(source)
        and bool(season_id)
        and bool(tid)
        and not unknowns
    )
    if ok:
        return True, "ok"
    return (
        False,
        f"title_ok={title == expected_title} parts_ok={parts == expected_parts} "
        f"({len(parts)}/{len(expected_parts)}) cover={has_cover} source={bool(source)} "
        f"season={season_id} tid={tid} unknowns={len(unknowns)}",
    )


def all_parts_completed(detail: dict[str, Any]) -> tuple[bool, int, int]:
    videos = (detail.get("fields") or {}).get("videos") or []
    if not videos:
        return False, 0, 0
    done = sum(
        1
        for v in videos
        if v.get("cid")
        or str(v.get("status") or "") == "Completed"
        or v.get("uploadCompleted") is True
        or v.get("complete") is True
    )
    return done == len(videos), done, len(videos)


def scan_submitted_bvs(
    target_vids: set[str],
    submitted: dict[str, dict[str, Any]],
    *,
    biliup_log_dir: Path,
    log_file: Path | None,
) -> None:
    if not biliup_log_dir.is_dir():
        return
    files = sorted(biliup_log_dir.glob("biliup-*.log"), key=lambda p: p.stat().st_mtime)[-3:]
    for fp in files:
        for line in fp.read_text(encoding="utf-8", errors="replace").splitlines():
            if "归档投稿回执 v1:" not in line:
                continue
            try:
                j = json.loads(line.split("归档投稿回执 v1:", 1)[1].strip())
                vid = str(j.get("sourceVideoId") or "")
                bvid = str(j.get("bvid") or "")
                if vid in target_vids and bvid and vid not in submitted:
                    submitted[vid] = {
                        "bvid": bvid,
                        "aid": j.get("aid"),
                        "title": j.get("title"),
                        "parts": len(j.get("parts") or []),
                    }
                    log_line(f"SUBMITTED BV RECEIPT: {vid} -> {bvid} ({len(j.get('parts') or [])}P)", log_file)
            except Exception:
                continue


def load_state(state_file: Path | None) -> dict[str, Any]:
    if state_file is not None and state_file.is_file():
        st = json.loads(state_file.read_text(encoding="utf-8"))
    else:
        st = {}
    st.setdefault("verified_queued", {})
    st.setdefault("submitted_bvs", {})
    st.setdefault("rate_limit_hits", 0)
    st.setdefault("next_submit_at", 0.0)
    st.setdefault("permanent_session_errors", {})
    st.setdefault("errors", [])
    return st


def save_state(state_file: Path | None, st: dict[str, Any]) -> None:
    if state_file is None:
        return
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Apply finalized V3 songlists, verify via read-back, and queue uploads via Biliup MCP (default: NO SUBMIT)."
    )
    p.add_argument("--batch-dir", type=Path, default=None, help="Parent SOP batch directory containing batch_manifest.json.")
    p.add_argument("--run-root", type=Path, action="append", default=[], help="SOP single run directory (repeatable).")
    p.add_argument("--songlist", type=Path, action="append", required=True, help="Finalized V3 songlist Markdown path (repeatable).")
    p.add_argument("--state-file", type=Path, default=None, help="Optional checkpoint JSON path.")
    p.add_argument("--log-file", type=Path, default=None, help="Optional persistent log file path.")
    p.add_argument("--mcp-url", default=DEFAULT_MCP_URL, help="Biliup MCP endpoint URL.")
    p.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE, help="Biliup MCP bearer token file.")
    p.add_argument("--biliup-log-dir", type=Path, default=DEFAULT_BILIUP_LOG_DIR, help="Biliup logs directory for BV receipts.")
    p.add_argument("--poll-seconds", type=int, default=20, help="Polling interval in seconds.")
    p.add_argument("--max-hours", type=float, default=12.0, help="Maximum runtime before exiting.")
    p.add_argument("--submit", action="store_true", help="OPT-IN ONLY: submit ready verified sessions one-by-one with 137022 backoff.")
    p.add_argument(
        "--accept-continuity-vid",
        action="append",
        default=[],
        help="Video ID explicitly allowed to retry submit with acceptCurrentVideoList=true after verified split.",
    )
    p.add_argument("--dry-run", action="store_true", help="Validate inputs and songlists without mutating Biliup.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    items = load_songlist_items(args.songlist)
    run_roots = resolve_run_roots(args.batch_dir, args.run_root)
    target_vids = list(items.keys())
    target_vid_set = set(target_vids)
    expected_parts = sum(len(items[v].get("part_titles") or []) for v in target_vids)
    continuity_vids = set(args.accept_continuity_vid)

    if args.dry_run:
        log_line(
            f"DRY-RUN OK: songlists={len(args.songlist)} items={len(items)} expected_parts={expected_parts} "
            f"run_roots={len(run_roots)} submit={args.submit}",
            args.log_file,
        )
        return 0

    st = load_state(args.state_file)
    save_state(args.state_file, st)
    log_line(
        f"STARTED: mode={'submit' if args.submit else 'no-submit'} items={len(items)} "
        f"expected_parts={expected_parts} verified_queued={len(st['verified_queued'])}",
        args.log_file,
    )

    max_loops = max(1, int(args.max_hours * 3600 / max(1, args.poll_seconds)))
    for loop in range(1, max_loops + 1):
        try:
            scan_submitted_bvs(
                target_vid_set,
                st["submitted_bvs"],
                biliup_log_dir=args.biliup_log_dir,
                log_file=args.log_file,
            )
            sessions = mcp_call("list_sessions", mcp_url=args.mcp_url, token_file=args.token_file).get("structuredContent") or []
            session_by_id = {s["sessionId"]: s for s in sessions}

            # Always enforce autoSubmitEnabled=false to avoid 10s retry storm on 137022.
            enabled_now = [s["sessionId"] for s in sessions if s.get("autoSubmitEnabled")]
            if enabled_now:
                mcp_call(
                    "set_session_auto_submit",
                    {"sessionIds": enabled_now, "enabled": False},
                    mcp_url=args.mcp_url,
                    token_file=args.token_file,
                )
                log_line(f"SAFETY GUARD: disabled autoSubmitEnabled on {len(enabled_now)} tab(s)", args.log_file)

            imported_ok = collect_completed_imports(run_roots)

            for s in sessions:
                sid = s["sessionId"]
                det = mcp_call("get_session", {"sessionId": sid}, mcp_url=args.mcp_url, token_file=args.token_file).get("structuredContent") or {}
                vid = extract_vid_from_session(det)
                if not vid or vid not in target_vid_set or vid in st["verified_queued"] or vid in st["submitted_bvs"]:
                    continue
                if vid not in imported_ok:
                    continue
                item = items[vid]
                single_md = "```json\n" + json.dumps({"schema": "biliup-title-naming/v3", "items": [item]}, ensure_ascii=False, indent=2) + "\n```"
                r_app = mcp_call(
                    "apply_batch_title_markdown",
                    {"markdown": single_md},
                    mcp_url=args.mcp_url,
                    token_file=args.token_file,
                )
                if r_app.get("isError"):
                    log_line(f"ERROR apply {vid}: {mcp_error_text(r_app)[:300]}", args.log_file)
                    continue
                det2 = mcp_call("get_session", {"sessionId": sid}, mcp_url=args.mcp_url, token_file=args.token_file).get("structuredContent") or {}
                ok, why = strictly_verify_session(det2, item)
                if not ok:
                    log_line(f"VERIFY FAILED {vid}: {why}", args.log_file)
                    continue
                r_q = mcp_call("queue_session_videos", {"sessionId": sid}, mcp_url=args.mcp_url, token_file=args.token_file)
                if r_q.get("isError"):
                    log_line(f"ERROR queue {vid}: {mcp_error_text(r_q)[:300]}", args.log_file)
                    continue
                st["verified_queued"][vid] = sid
                save_state(args.state_file, st)
                log_line(f"VERIFIED & QUEUED (autoSubmit=false): {vid} ({len(item.get('part_titles') or [])}P) sid={sid[:8]}", args.log_file)

            if args.submit and time.time() >= float(st["next_submit_at"]) and len(st["submitted_bvs"]) < len(target_vids):
                for vid in target_vids:
                    if vid in st["submitted_bvs"] or vid in st["permanent_session_errors"]:
                        continue
                    sid = st["verified_queued"].get(vid)
                    if not sid or sid not in session_by_id:
                        continue
                    det = mcp_call("get_session", {"sessionId": sid}, mcp_url=args.mcp_url, token_file=args.token_file).get("structuredContent") or {}
                    ok_meta, why_meta = strictly_verify_session(det, items[vid])
                    if not ok_meta:
                        log_line(f"SUBMIT SKIP {vid}: meta verify failed ({why_meta})", args.log_file)
                        continue
                    done_up, _, n_tot = all_parts_completed(det)
                    if not (done_up and n_tot == len(items[vid].get("part_titles") or [])):
                        continue
                    sr = mcp_call(
                        "submit_session",
                        {"sessionId": sid},
                        mcp_url=args.mcp_url,
                        token_file=args.token_file,
                        timeout=120,
                    )
                    err_txt = mcp_error_text(sr)
                    if sr.get("isError") and "分P编号不连续" in err_txt and vid in continuity_vids:
                        sr = mcp_call(
                            "submit_session",
                            {"sessionId": sid, "acceptCurrentVideoList": True},
                            mcp_url=args.mcp_url,
                            token_file=args.token_file,
                            timeout=120,
                        )
                        err_txt = mcp_error_text(sr)
                    if not sr.get("isError"):
                        st["rate_limit_hits"] = 0
                        st["next_submit_at"] = time.time() + SUBMIT_SUCCESS_GAP_SEC
                        scan_submitted_bvs(
                            target_vid_set,
                            st["submitted_bvs"],
                            biliup_log_dir=args.biliup_log_dir,
                            log_file=args.log_file,
                        )
                        log_line(f"SUBMIT OK: {vid} -> next gap {SUBMIT_SUCCESS_GAP_SEC}s", args.log_file)
                    elif is_rate_limit_error(err_txt):
                        idx = min(int(st["rate_limit_hits"]), len(BACKOFF_SCHEDULE_SEC) - 1)
                        wait_sec = BACKOFF_SCHEDULE_SEC[idx]
                        st["rate_limit_hits"] = int(st["rate_limit_hits"]) + 1
                        st["next_submit_at"] = time.time() + wait_sec
                        log_line(
                            f"RATE LIMITED (137022) on {vid} [hit #{st['rate_limit_hits']}] -> backoff {wait_sec // 60}m",
                            args.log_file,
                        )
                    else:
                        st["permanent_session_errors"][vid] = err_txt[:400]
                        st["next_submit_at"] = time.time() + 15
                        log_line(f"SUBMIT ERROR {vid}: {err_txt[:300]}", args.log_file)
                    save_state(args.state_file, st)
                    break

            uploaded_parts = 0
            for vid in target_vids:
                sid = st["verified_queued"].get(vid)
                if sid and sid in session_by_id:
                    det = mcp_call("get_session", {"sessionId": sid}, mcp_url=args.mcp_url, token_file=args.token_file).get("structuredContent") or {}
                    _, n_done, _ = all_parts_completed(det)
                    uploaded_parts += n_done

            batch_done = is_runs_completed(args.batch_dir, run_roots)
            if loop % 15 == 1:
                log_line(
                    f"HEARTBEAT loop={loop}: verified_queued={len(st['verified_queued'])}/{len(target_vids)} "
                    f"uploaded_parts={uploaded_parts}/{expected_parts} submitted={len(st['submitted_bvs'])}/{len(target_vids)} "
                    f"imports={len(imported_ok)} batch_done={batch_done}",
                    args.log_file,
                )

            if not args.submit and len(st["verified_queued"]) == len(target_vids) and batch_done and uploaded_parts >= expected_parts:
                log_line(f"COMPLETED (no-submit): {len(target_vids)}/{len(target_vids)} verified & {uploaded_parts}/{expected_parts}P uploaded.", args.log_file)
                return 0
            if args.submit and len(st["submitted_bvs"]) == len(target_vids) and batch_done:
                log_line(f"COMPLETED (submit): {len(target_vids)}/{len(target_vids)} submitted.", args.log_file)
                return 0
            if args.submit and len(st["verified_queued"]) == len(target_vids) and batch_done and int(st["rate_limit_hits"]) >= len(BACKOFF_SCHEDULE_SEC):
                log_line(f"STOPPED: still rate-limited (137022) after {st['rate_limit_hits']} backoff probes.", args.log_file)
                return 3
        except Exception as exc:
            err_msg = f"loop={loop} EXC: {type(exc).__name__}: {exc}"
            log_line(err_msg, args.log_file)
            st["errors"].append(err_msg)
            st["errors"] = st["errors"][-50:]
            save_state(args.state_file, st)

        time.sleep(args.poll_seconds)

    log_line("REACHED MAX RUNTIME LIMIT.", args.log_file)
    return 2


if __name__ == "__main__":
    sys.exit(main())
