"""Collect a browser-downloaded V3 draft without waiting in the submission lane."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "run_artifacts" / "timeline_sop_runs"
DOWNLOADS = Path(r"D:\Download")
RECEIPT = "chatgpt_songlist_receipt.json"
OUTPUT = "网页版GPT歌单_待核对.md"
WINDOW = 90 * 60
REQUESTS = RUNS.parent / "timeline_songlist_requests"
LOCK = threading.Lock()
CLICK_WAIT = 75


def request_path(job_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id):
        raise ValueError("invalid job ID")
    return REQUESTS / (job_id + ".json")


def write_request(record: dict) -> None:
    path = request_path(record["job_id"])
    temp = path.with_suffix(f".{os.getpid()}.tmp")
    temp.write_text(json.dumps(record), encoding="utf-8")
    temp.replace(path)


def pending_downloads() -> list[dict]:
    """Only the collector creates requests. Browser probes receive no links or local paths."""
    result = []
    with LOCK:
        for path in REQUESTS.glob("*.json"):
            try:
                data = json.loads(path.read_bytes())
                if data["deadline"] <= time.time() or data.get("claimed_at"):
                    continue
                result.append({key: data[key] for key in ("job_id", "run_id", "timeline_number", "attempt")})
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return result


def browser_progress(payload: dict) -> dict:
    status = payload.get("status")
    if status not in ("tab_missing", "generating", "unavailable", "no_attachment", "ambiguous", "ready", "clicked"):
        raise ValueError("invalid download status")
    path = request_path(str(payload.get("job_id") or ""))
    with LOCK:
        if not path.is_file():
            return {"click": False}
        record = json.loads(path.read_bytes())
        if record["deadline"] <= time.time() or record["attempt"] != payload.get("attempt"):
            return {"click": False}
        if record.get("claimed_at"):
            if status != "clicked":
                return {"click": False}
        elif status == "ready":
            record["claimed_at"] = time.time()
        elif status == "clicked":
            return {"click": False}
        record.update(browser_status=status, observed_at=time.time())
        write_request(record)
        return {"click": status == "ready"}


def read_job(run: Path) -> tuple[dict, float]:
    receipt = json.loads((run / "chatgpt_send_receipt.json").read_bytes())
    if receipt.get("status") != "submitted" or not receipt.get("job_id"):
        raise ValueError("missing submitted job")
    submitted = receipt.get("browser_submitted_at") or receipt.get("submitted_at")
    return receipt, float(submitted) if submitted else datetime.fromisoformat(receipt["finished_at"]).timestamp()


def save(run: Path, job: dict, status: str, **fields) -> None:
    record = {"job_id": job["job_id"], "status": status, "submission_extension_version": job.get("extension_version"),
              "updated_at": datetime.now(timezone.utc).isoformat(), **fields}
    if status not in ("starting", "downloaded"):
        guidance = {
            "awaiting_extension": "检查本机桥和扩展 1.6.1 的轮询状态。",
            "tab_missing": "重新打开原会话并刷新页面，保留该标签。",
            "ambiguous": "保留一个原会话标签，检查是否有多份同名附件。",
            "unavailable": "网页未生成附件，检查原会话。不会自动重发。",
            "no_attachment": "检查原会话是否有标准 Markdown 下载卡片。",
            "generating": "等待网页生成附件，保留原标签。",
            "download_missing": "检查浏览器下载权限和 D:\\Download 目录。",
            "invalid_file": "核对新下载文件的正文及 V3 JSON。",
            "failed": "检查目录、已有文件和 error 字段。",
        }
        record["next_action"] = guidance.get(status) or guidance.get(fields.get("browser_status"))
        if status not in ("waiting", "attachment_unavailable", "ambiguous"):
            record["recovery_command"] = f'py -3.11 -X utf8 scripts/timeline_songlist_download.py "{run}" --recover'
    path = run / RECEIPT
    temp = path.with_suffix(f".{os.getpid()}.tmp")
    temp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def launch(run: Path) -> None:
    """A failed collector must never turn a submitted job into a retry."""
    if not run.resolve().is_relative_to(RUNS.resolve()):
        return
    try:
        job, submitted = read_job(run)
        if time.time() > submitted + WINDOW:
            return
        if (run / RECEIPT).exists():
            saved = json.loads((run / RECEIPT).read_bytes())
            if saved.get("status") not in ("starting", "waiting", "launch_failed"):
                return
            if time.time() - (run / RECEIPT).stat().st_mtime < 45:
                return
        save(run, job, "starting")
        try:
            subprocess.Popen(
                [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), str(run.resolve())],
                cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            save(run, job, "launch_failed", error=type(exc).__name__)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"网页歌单接收启动失败 {type(exc).__name__}", flush=True)


def collect(run: Path, downloads: Path, *, once: bool = False, recover: bool = False) -> bool:
    job, submitted = read_job(run)
    output = run / OUTPUT
    request = None
    progress = {}
    if recover:
        submitted = time.time()
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from scripts.archive_timeline_songlists import TEXT_BLOCK_RE, V3_JSON, load_download

        context = json.loads((run / "biliup_v3_context.json").read_bytes())
        ids = context["source_video_ids"]
        if not context.get("complete") or not ids or len(ids) != len(set(ids)):
            raise ValueError("incomplete V3 context")
        if output.exists():
            saved = json.loads((run / RECEIPT).read_bytes())
            if (saved.get("job_id") == job["job_id"] and saved.get("status") == "downloaded"
                    and saved.get("sha256") == hashlib.sha256(output.read_bytes()).hexdigest()):
                return True
            raise FileExistsError(OUTPUT)
        deadline = submitted + (300 if recover else WINDOW)
        if not once and deadline > time.time():
            candidate = request_path(job["job_id"])
            REQUESTS.mkdir(parents=True, exist_ok=True)
            if candidate.exists() and json.loads(candidate.read_bytes())["deadline"] > time.time():
                if (run / RECEIPT).exists() and time.time() - (run / RECEIPT).stat().st_mtime < 45:
                    previous = json.loads((run / RECEIPT).read_bytes())
                    if previous.get("status") == "waiting":
                        return False
                # A crashed collector may already have clicked. Preserve its claim and download window.
                record = json.loads(candidate.read_bytes())
                deadline = record["deadline"]
                submitted = record.get("window_start", submitted)
            else:
                record = {"job_id": job["job_id"], "run_id": run.name, "timeline_number": job["timeline_number"],
                          "deadline": deadline, "window_start": submitted, "attempt": secrets.token_hex(12), "number": 1}
                write_request(record)
            request = candidate
        save(run, job, "waiting", source_video_ids=ids, deadline=deadline)
        seen = set()
        rejected = 0
        while True:
            matches = {}
            if request:
                record = json.loads(request.read_bytes())
                progress = {"browser_status": record.get("browser_status", "awaiting_extension"),
                            "download_attempt": record["number"], "recovery": recover,
                            "observed_at": record.get("observed_at")}
            if not downloads.is_dir():
                raise FileNotFoundError("download directory unavailable")
            for path in downloads.glob("songlist_vtuber_group01_merged*.md"):
                try:
                    info = path.stat()
                    key = (path, info.st_mtime_ns, info.st_size)
                    if (not submitted <= info.st_mtime <= deadline or key in seen
                            or not 0 < info.st_size <= 4_000_000 or path.is_symlink()):
                        continue
                    body = path.read_bytes()
                    if len(body) != info.st_size:
                        continue
                    seen.add(key)
                    draft = load_download(path, body)
                    if list(draft.sections) != ids:
                        continue
                    payload = json.loads(V3_JSON.findall(body.decode("utf-8-sig").replace("\r\n", "\n"))[0])
                    if payload.get("schema") != "biliup-title-naming/v3" or any(
                        len(TEXT_BLOCK_RE.findall(section)) != 3 for _, section in draft.sections.values()
                    ):
                        raise ValueError("invalid songlist layout")
                    matches[hashlib.sha256(body).hexdigest()] = draft
                except OSError:
                    continue  # browser still writing or renaming
                except (ValueError, TypeError, KeyError, AttributeError, IndexError):
                    rejected += 1
            if len(matches) > 1:
                save(run, job, "ambiguous", count=len(matches))
                return False
            if matches:
                digest, draft = matches.popitem()
                if read_job(run)[0]["job_id"] != job["job_id"]:
                    raise ValueError("submission changed")
                with output.open("xb") as stream:
                    stream.write(draft.body)
                if hashlib.sha256(output.read_bytes()).hexdigest() != digest:
                    raise OSError("readback mismatch")
                save(run, job, "downloaded", **progress, source_video_ids=ids, source_file=draft.path.name,
                     sha256=digest, bytes=len(draft.body), file=OUTPUT, review_required=True)
                return True
            if once or time.time() >= deadline:
                save(run, job, "not_found" if once else "timed_out", **progress, rejected=rejected)
                return False
            if request:
                if progress["browser_status"] == "unavailable":
                    save(run, job, "attachment_unavailable", **progress)
                    return False
                if record.get("claimed_at") and time.time() - record["claimed_at"] >= CLICK_WAIT:
                    if record["number"] >= 2 or rejected:
                        save(run, job, "invalid_file" if rejected else "download_missing", **progress, rejected=rejected)
                        return False
                    # Only the attachment is retried. Never resubmit the original prompt.
                    record.pop("claimed_at")
                    record.update(attempt=secrets.token_hex(12), number=2, browser_status="retry_pending")
                    write_request(record)
                save(run, job, "waiting", **progress, deadline=deadline, rejected=rejected)
            time.sleep(5)
    except Exception as exc:
        save(run, job, "failed", error=type(exc).__name__)
        raise
    finally:
        if request:
            request.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="check the original download window without waiting")
    mode.add_argument("--recover", action="store_true", help="retrieve the attachment from the open original chat")
    args = parser.parse_args()
    if not args.run.resolve().is_relative_to(RUNS.resolve()):
        parser.error("expected a timeline run directory")
    ok = collect(args.run.resolve(), DOWNLOADS, once=args.once, recover=args.recover)
    print((args.run / RECEIPT).read_text(encoding="utf-8"))
    sys.exit(0 if ok else 1)
