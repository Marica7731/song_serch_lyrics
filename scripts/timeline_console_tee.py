from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
REPO_ROOT = Path(__file__).resolve().parents[1]
TIMELINE_SCRIPT = REPO_ROOT / "scripts" / "timeline_number_sop.py"


def _timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def run_command(command: list[str], log_path: Path, *, cwd: Path = REPO_ROOT) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    environment = os.environ.copy()
    environment.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"})
    with log_path.open("a", encoding="utf-8") as log:
        def emit(line: str) -> None:
            rendered = f"[{_timestamp()}] {line.rstrip()}"
            print(rendered, flush=True)
            log.write(rendered + "\n")
            log.flush()

        emit(f"launcher=timeline_sop status=child_start command={subprocess.list2cmdline(command)}")
        try:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            assert process.stdout is not None
            for line in process.stdout:
                if line.rstrip():
                    output = line.rstrip()
                    print(output, flush=True)
                    log.write(output + "\n")
                    log.flush()
            exit_code = int(process.wait())
        except OSError as exc:
            emit(f"launcher=timeline_sop status=child_start_failed error={type(exc).__name__}: {exc}")
            return 2
        emit(f"launcher=timeline_sop status=terminal exit_code={exit_code}")
        return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stream timeline SOP progress to the console and a durable log.")
    parser.add_argument("--log-file", type=Path, required=True)
    parser.add_argument("--timeline-spec", required=True)
    parser.add_argument("--resume-latest", action="store_true")
    parser.add_argument("--launcher-id", default="")
    args = parser.parse_args(argv)
    command = [
        sys.executable,
        "-u",
        str(TIMELINE_SCRIPT),
        "--timeline-spec",
        args.timeline_spec,
    ]
    if args.launcher_id:
        command.extend(["--launcher-id", args.launcher_id])
    if args.resume_latest:
        command.append("--resume-latest")
    return run_command(command, args.log_file.resolve())


if __name__ == "__main__":
    raise SystemExit(main())
