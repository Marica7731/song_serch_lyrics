from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.consolidate_songlists import consolidate


class ConsolidateSonglistsTests(unittest.TestCase):
    def test_preserves_complete_filename_sections_for_biliup_import(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for index, video_id in enumerate(("aaa11111111", "bbb22222222"), 1):
                name = f"歌单_[2026-07-27][{video_id}]_VTuber.md"
                (root / name).write_text(
                    "\n".join(
                        [
                            f"文件名：{name}",
                            "",
                            f"# [2026-07-27][{video_id}] VTuber",
                            "",
                            "命名用歌单：",
                            "```text",
                            f"01. Song {index} - Artist {index}",
                            "```",
                            "",
                            "### 需人工核对：未识别到的未确定歌曲",
                            "",
                            "无",
                        ]
                    ),
                    encoding="utf-8",
                )
            output = root / "merged.md"

            report = consolidate(root, output, "2026-07-27", "01")
            text = output.read_text(encoding="utf-8")

        self.assertEqual(report, (2, 2, 0))
        self.assertEqual(text.count("文件名："), 3)
        self.assertIn("文件名：歌单_[2026-07-27][aaa11111111]_VTuber.md", text)
        self.assertIn("文件名：歌单_[2026-07-27][bbb22222222]_VTuber.md", text)
        self.assertIn("# 本组未确定歌曲汇总\n\n无", text)

    def test_rejects_synth_producer_without_voice_before_merge(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            name = "歌单_[2026-07-27][aaa11111111]_VTuber.md"
            (root / name).write_text(
                "\n".join(
                    [
                        f"文件名：{name}",
                        "",
                        "命名用歌单：",
                        "```text",
                        "01. DAYBREAK FRONTLINE - Orangestar",
                        "```",
                    ]
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "P主 feat.音源"):
                consolidate(root, root / "merged.md", "2026-07-27", "01")

    def test_preserves_exact_unconfirmed_rows_and_uses_output_filename(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            name = "歌单_[2026-07-27][aaa11111111]_VTuber.md"
            (root / name).write_text(
                "\n".join(
                    [
                        f"文件名：{name}",
                        "",
                        "命名用歌单：",
                        "```text",
                        "01. 未确认 - 未确认",
                        "```",
                        "",
                        "### 需人工核对：未识别到的未确定歌曲",
                        "",
                        "- 01. 未确认 / 未确认",
                    ]
                ),
                encoding="utf-8",
            )
            output = root / "歌单_[2026-07-29]_VTuber_完整汇总.md"

            report = consolidate(root, output, "2026-07-29")
            text = output.read_text(encoding="utf-8")

        self.assertEqual(report, (1, 1, 1))
        self.assertTrue(text.startswith(f"文件名：{output.name}"))
        self.assertIn("01. 未确认 - 未确认", text)

    def test_counts_unresolved_reason_without_marker(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            name = "歌单_[2026-07-27][aaa11111111]_VTuber.md"
            (root / name).write_text(
                "\n".join(
                    [
                        f"文件名：{name}",
                        "",
                        "命名用歌单：",
                        "```text",
                        "01. 未确认 - 未确认",
                        "```",
                        "",
                        "### 需人工核对：未识别到的未确定歌曲",
                        "",
                        "- 01. EDL 事件 #1，`0:00:00 ~ 0:00:10`：评论候选缺少独立核验证据。",
                    ]
                ),
                encoding="utf-8",
            )
            output = root / "merged.md"
            report = consolidate(root, output, "2026-07-27")
            text = output.read_text(encoding="utf-8")

        self.assertEqual(report, (1, 1, 1))
        self.assertIn("评论候选缺少独立核验证据", text)


if __name__ == "__main__":
    unittest.main()
