"""Export the actual per-video web-search prompts to a discoverable root folder."""

from __future__ import annotations

import argparse
from pathlib import Path


VIDEO_IDS = (
    "l64ztRsS6XI",
    "xG4UbPATtSw",
    "kdS0NhYo55E",
    "_V2TtbsnmHo",
    "s9MI4cUZ3WA",
    "igsLpt3R58E",
    "wCBhbpEzmPs",
)


def export(root: Path, output_dir: Path) -> tuple[int, int]:
    output_dir.mkdir(parents=True, exist_ok=True)
    total_groups = 0
    total_files = 0
    combined: list[str] = [
        "文件名：GPT搜歌提示词_[2026-07-27]_未处理7个.md",
        "",
        "# 未处理 7 个视频的可直接搜歌提示词",
        "",
        "以下每个 section 都是从实际网页搜歌提示词文件导出的完整内容；请逐组提交给 GPT，输出对应编号的完整歌单。",
        "",
    ]
    for video_id in VIDEO_IDS:
        folders = [p for p in root.iterdir() if p.is_dir() and video_id in p.name]
        prompt_files = sorted(
            path
            for folder in folders
            for path in (folder / "_lyrics_compare").glob("网页搜歌提示词_第*.txt")
            if "索引" not in path.name
        )
        if not prompt_files:
            raise FileNotFoundError(f"{video_id}: no actual prompt group found")
        total_groups += len(prompt_files)
        chunks = [path.read_text(encoding="utf-8-sig") for path in prompt_files]
        audio_files = sorted(
            path
            for path in (root.parent / "_asr_work" / "a").rglob(f"V1-*{video_id}*.wav")
        )
        audio_note = (
            f"ASR WAV 根目录：{audio_files[0].parent}\nASR WAV 数量：{len(audio_files)}\n"
            if audio_files
            else "ASR WAV：未找到\n"
        )
        per_video = output_dir / f"GPT搜歌提示词_[2026-07-27][{video_id}].md"
        per_video.write_text(
            f"文件名：GPT搜歌提示词_[2026-07-27][{video_id}].md\n\n"
            + audio_note
            + "\n\n".join(f"# 第{i:02d}组\n\n{chunk}" for i, chunk in enumerate(chunks, 1))
            + "\n",
            encoding="utf-8",
        )
        total_files += 1
        combined.extend(
            [
                f"## [{video_id}]",
                "",
                *( [f"ASR WAV 根目录：{audio_files[0].parent}", f"ASR WAV 数量：{len(audio_files)}", ""] if audio_files else ["ASR WAV：未找到", ""] ),
                *sum(([f"### 第{i:02d}组", "", chunk, ""] for i, chunk in enumerate(chunks, 1)), []),
            ]
        )
    combined_path = output_dir / "GPT搜歌提示词_[2026-07-27]_未处理7个.md"
    combined_path.write_text("\n".join(combined), encoding="utf-8")
    return total_files, total_groups


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    files, groups = export(args.root, args.output_dir)
    print(f"PROMPT_EXPORT_OK videos={files} groups={groups} output={args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
