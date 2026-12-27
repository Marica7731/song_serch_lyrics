"""Collect a browser-downloaded V3 draft without waiting in the submission lane."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "run_artifacts" / "timeline_sop_runs"
DOWNLOADS = Path(r"D:\Download")
RECEIPT = "chatgpt_songlist_receipt.json"
OUTPUT = "网页版GPT歌单_待核对.md"
WINDOW = 90 * 60


def read_job(run: Path) -> tuple[dict, float]:
    receipt = json.loads((run / "chatgpt_send_receipt.json").read_bytes())
    if receipt.get("status") != "submitted" or not receipt.get("job_id"):
        raise ValueError("missing submitted job")
    submitted = receipt.get("browser_submitted_at") or receipt.get("submitted_at")
    return receipt, float(submitted) if submitted else datetime.fromisoformat(receipt["finished_at"]).timestamp()


def save(run: Path, job: dict, status: str, **fields) -> None:
    record = {"job_id": job["job_id"], "status": status, "extension_version": job.get("extension_version"),
              "updated_at": datetime.now(timezone.utc).isoformat(), **fields}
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
        if (run / RECEIPT).exists() or time.time() > submitted + WINDOW:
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


def collect(run: Path, downloads: Path, *, once: bool = False) -> bool:
    job, submitted = read_job(run)
    output = run / OUTPUT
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
        deadline = submitted + WINDOW
        save(run, job, "waiting", source_video_ids=ids, deadline=deadline)
        seen = set()
        rejected = 0
        while True:
            matches = {}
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
                save(run, job, "downloaded", source_video_ids=ids, source_file=draft.path.name,
                     sha256=digest, bytes=len(draft.body), file=OUTPUT, review_required=True)
                return True
            if once or time.time() >= deadline:
                save(run, job, "not_found" if once else "timed_out", rejected=rejected)
                return False
            time.sleep(5)
    except Exception as exc:
        save(run, job, "failed", error=type(exc).__name__)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--once", action="store_true", help="check the original download window without waiting")
    args = parser.parse_args()
    if not args.run.resolve().is_relative_to(RUNS.resolve()):
        parser.error("expected a timeline run directory")
    ok = collect(args.run.resolve(), DOWNLOADS, once=args.once)
    print((args.run / RECEIPT).read_text(encoding="utf-8"))
    sys.exit(0 if ok else 1)
