from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.import_gpt_songlist_outputs import parse_merged_output, render_section


class Event:
    def __init__(self, src_in: str, src_out: str) -> None:
        self.src_in = src_in
        self.src_out = src_out


class ImportGptSonglistOutputsTests(unittest.TestCase):
    def test_ignores_noncanonical_filename_and_regenerates_times(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "download.md"
            source.write_text(
                "\n".join(
                    [
                        "文件名：歌单_2026-08-10abc123DEF45_VTuber.md",
                        "",
                        "# [2026-08-10][abc123DEF45]恢复切片",
                        "",
                        "## 来源核对",
                        "",
                        "来源说明不进入结果。",
                        "",
                        "## 主歌单",
                        "",
                        "```text",
                        "01. 少女レイ - みきとP feat.初音ミク",
                        "```",
                        "",
                        "## 开始时间版索引",
                        "",
                        "```text",
                        "9:59:59 01. 错误 / 错误",
                        "```",
                        "",
                        "## 起止时间版索引",
                        "",
                        "```text",
                        "9:59:59 ~ 9:59:59 01. 错误 / 错误",
                        "```",
                    ]
                ),
                encoding="utf-8",
            )

            section = parse_merged_output(source)[0]
            filename, text = render_section(section, [Event("0:01:02", "0:04:05")])

        self.assertEqual(filename, "歌单_[2026-08-10][abc123DEF45]_VTuber.md")
        self.assertIn("# [2026-08-10][abc123DEF45] VTuber", text)
        self.assertEqual(text.count("```text"), 3)
        self.assertIn("0:01:02 01. 少女レイ / みきとP feat.初音ミク", text)
        self.assertIn(
            "0:01:02 ~ 0:04:05 01. 少女レイ / みきとP feat.初音ミク",
            text,
        )
        self.assertNotIn("恢复切片", text)
        self.assertNotIn("来源说明", text)

    def test_rejects_duplicate_or_nonsequential_main_index(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "download.md"
            source.write_text(
                "\n".join(
                    [
                        "# [2026-08-10][abc123DEF45] title",
                        "## 主歌单",
                        "```text",
                        "02. Song - Artist",
                        "```",
                    ]
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "index 02 != 01"):
                parse_merged_output(source)


if __name__ == "__main__":
    unittest.main()
