from __future__ import annotations
import gzip
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import time
import zlib

SOURCE = Path("G:/codex-work/lrclib-db-dump-20261119T035719Z.sqlite3.gz")
OUTPUT = Path(__file__).resolve().parent / "data"
EXPECTED_SOURCE_SIZE = 64_325_951_597
EXPECTED_BYTES = 340_713_308_160
FINAL = OUTPUT / "lrclib-db-dump-20261119T035719Z.sqlite3"
PARTIAL = FINAL.with_suffix(".sqlite3.partial")
BUFFER = 16 * 1024 * 1024


def emit(event, **values):
    print(json.dumps({"event": event, "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **values}), flush=True)


def main():
    source_before = SOURCE.stat()
    if source_before.st_size != EXPECTED_SOURCE_SIZE:
        raise ValueError("unexpected gzip size")
    if FINAL.exists():
        raise FileExistsError("an extraction result already exists")
    resume = PARTIAL.stat().st_size if PARTIAL.exists() else 0
    if resume > EXPECTED_BYTES:
        raise ValueError("partial file exceeds the expected size")
    if shutil.disk_usage(OUTPUT).free < EXPECTED_BYTES - resume + 10_000_000_000:
        raise OSError("not enough G-drive space for the SQLite and operating headroom")

    with SOURCE.open("rb") as compressed:
        compressed.seek(-8, 2)
        expected_crc, size_modulo = struct.unpack("<II", compressed.read(8))
    if size_modulo != EXPECTED_BYTES % 2**32:
        raise ValueError("gzip trailer differs from measured size")

    started = time.monotonic()
    next_report = started + 15
    written = 0
    crc = 0
    emit("start", source=str(SOURCE), partial=str(PARTIAL), expanded_bytes=EXPECTED_BYTES, resume_bytes=resume)
    with gzip.open(SOURCE, "rb") as compressed, PARTIAL.open("rb+" if resume else "xb") as output:
        while block := compressed.read(BUFFER):
            if time.monotonic() - started > 7200:
                raise TimeoutError("bounded extraction window expired")
            if written + len(block) > EXPECTED_BYTES:
                raise ValueError("source expands beyond expected single SQLite image")
            reused = min(len(block), max(0, resume - written))
            if reused and output.read(reused) != block[:reused]:
                raise ValueError(f"existing output differs from gzip at offset {written}")
            if reused < len(block):
                output.write(block[reused:])
            if written < resume <= written + len(block):
                emit("resume_verified", reused_bytes=resume)
            crc = zlib.crc32(block, crc)
            written += len(block)
            now = time.monotonic()
            if now >= next_report:
                output.flush()
                emit("progress", checked_bytes=written, durable_prefix_bytes=max(resume, written), total_bytes=EXPECTED_BYTES,
                     elapsed_seconds=round(now - started), megabytes_per_second=round(written / (now - started) / 1_000_000, 1))
                next_report = now + 15
        output.flush()
        os.fsync(output.fileno())

    source_after = SOURCE.stat()
    if written != EXPECTED_BYTES or crc != expected_crc or source_after.st_mtime_ns != source_before.st_mtime_ns:
        raise ValueError("extracted bytes or source integrity did not pass")
    with PARTIAL.open("rb") as output:
        if output.read(16) != b"SQLite format 3\x00":
            raise ValueError("extracted image is not SQLite")
    PARTIAL.rename(FINAL)
    with sqlite3.connect(FINAL.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")]
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        pages = db.execute("PRAGMA page_count").fetchone()[0]
    if not tables or pages * page_size != written:
        raise ValueError("SQLite readback did not match extracted file")
    emit("complete", output=str(FINAL), written_bytes=written, crc32=f"{crc:08x}", tables=tables,
         page_count=pages, page_size=page_size, elapsed_seconds=round(time.monotonic() - started))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error) as error:
        emit("failed", message=str(error))
        raise SystemExit(1)
