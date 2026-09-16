"""Publish generated song-search prompts to the private GitHub repo.

Copies the merged big prompt and every per-video small prompt into the
repository under ``published_prompts/<YYYY-MM-DD>/<batch-root>/`` and pushes
via the WSL git checkout (credentials live in WSL, not on Windows), so a
batch's prompts survive local drive churn and stay shareable.

Usage:
    python scripts\\publish_prompts_github.py --root E:\\clip\\a --merged "E:\\clip\\a\\网页版GPT大搜歌提示词.md" --prompt file1.txt --prompt file2.txt
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

REPO_DIR = Path(r"C:\Users\终焉\Documents\Codex\song_serch_lyrics")
PUBLISHED_ROOT = "published_prompts"


def _wsl_path(path: Path) -> str:
    """Convert a Windows path to its /mnt/<drive> WSL equivalent."""
    resolved = str(path.resolve())
    drive = resolved[0].lower()
    rest = resolved[2:].replace("\\", "/")
    return f"/mnt/{drive}{rest}"


def _wsl_git(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    # 必须用 /usr/bin/git：裸 "git" 会经 WSL interop 落到 Windows 的 git.exe，
    # 它不认识 /mnt/c 路径。
    completed = subprocess.run(
        ["wsl.exe", "-e", "/usr/bin/git", "-C", _wsl_path(REPO_DIR), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )

    def _decode(raw: bytes) -> str:
        if b"\x00" in raw[:200]:  # wsl.exe banner is UTF-16 on some hosts
            try:
                return raw.decode("utf-16-le", errors="replace")
            except Exception:
                pass
        return raw.decode("utf-8", errors="replace")

    completed.stdout = _decode(completed.stdout or b"")
    completed.stderr = _decode(completed.stderr or b"")
    return completed


def publish(merged: Path | None, prompts: list[Path], batch_label: str) -> dict[str, object]:
    date_dir = time.strftime("%Y-%m-%d")
    target_root = REPO_DIR / PUBLISHED_ROOT / date_dir / batch_label
    copied: list[Path] = []
    if merged is not None and merged.is_file():
        target = target_root / merged.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(merged.read_bytes())
        copied.append(target)
    for prompt in prompts:
        if not prompt.is_file():
            continue
        video_dir = prompt.parent.parent.name  # [date][id]ASR音频切片
        target = target_root / "prompts" / video_dir / prompt.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(prompt.read_bytes())
        copied.append(target)
    if not copied:
        return {"published": 0, "pushed": False, "reason": "no prompt files"}

    rel_paths = [str(p.relative_to(REPO_DIR)).replace("\\", "/") for p in copied]
    add = _wsl_git("add", "--", *rel_paths, timeout=120)
    if add.returncode != 0:
        # _wsl_git 已把 stdout/stderr 解码为 str，不能再调 .decode()
        return {"published": len(copied), "pushed": False, "reason": (add.stderr or "")[-300:]}
    commit = _wsl_git(
        "commit",
        "-m",
        f"prompts: {batch_label} {date_dir}（{len(copied)} 个文件）",
        timeout=120,
    )
    if commit.returncode != 0:
        out = commit.stdout or ""
        if "nothing to commit" in out:
            return {"published": len(copied), "pushed": False, "reason": "nothing to commit"}
        return {"published": len(copied), "pushed": False, "reason": (commit.stderr or "")[-300:]}
    push = _wsl_git("push", "origin", "song_serch_lyrics", timeout=300)
    if push.returncode != 0:
        return {"published": len(copied), "pushed": False, "reason": (push.stderr or "")[-300:]}
    return {"published": len(copied), "pushed": True, "target": str(target_root)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="批次根目录（E:\\clip\\a），用于目录命名")
    parser.add_argument("--merged", default=None, type=Path, help="合并大提示词路径")
    parser.add_argument("--prompt", action="append", default=[], type=Path, help="小提示词路径，可重复")
    args = parser.parse_args(argv)

    batch_label = args.root.resolve().name
    merged = args.merged if args.merged else None
    result = publish(merged, list(args.prompt), batch_label)
    print(f"GitHub 提示词发布：{result}", flush=True)
    return 0 if result.get("pushed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
