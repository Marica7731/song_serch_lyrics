import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.cli import _balanced_prompt_entry_groups, _select_embeddable_web_prompt_files, _write_merged_web_prompt_markdowns


class BatchMergedPromptTests(unittest.TestCase):
    def _write_prompt_with_song_count(self, path: Path, song_count: int) -> None:
        lines = []
        for idx in range(song_count):
            lines.extend([f"文件: sample{idx + 1}.mp4", "转写文本:", f"prompt text {idx + 1}"])
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_merged_markdown_skips_prompt_indexes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = root / "网页搜歌提示词.txt"
            body.write_text("文件: sample.mp4\n转写文本:\n[openai_whisper.medium] 歌詞\n", encoding="utf-8")
            index = root / "网页搜歌提示词_索引.txt"
            index.write_text("Prompt parts\n\npart 01\n", encoding="utf-8")

            self.assertEqual(_select_embeddable_web_prompt_files([str(index), str(body)]), [str(body.resolve())])

    def test_writes_merged_markdown_balanced_by_song_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summaries = []
            for idx, song_count in enumerate([30, 5, 25, 10]):
                folder = root / f"folder{idx + 1}"
                folder.mkdir()
                prompt = folder / f"网页搜歌提示词_第01组.txt"
                self._write_prompt_with_song_count(prompt, song_count)
                summaries.append(
                    {
                        "root_dir": str(folder),
                        "web_search_prompt_files": [str(prompt)],
                    }
                )

            outputs = _write_merged_web_prompt_markdowns(root, summaries, folders_per_file=3)

            self.assertEqual(
                [Path(path).name for path in outputs],
                ["网页版GPT批量识别大提示词_第01组.md", "网页版GPT批量识别大提示词_第02组.md"],
            )
            first = Path(outputs[0]).read_text(encoding="utf-8")
            second = Path(outputs[1]).read_text(encoding="utf-8")
            self.assertIn("第 1/2 组", first)
            self.assertIn("完整 Markdown", first)
            self.assertIn("歌单_[YYYY-MM-DD][VIDEO_ID]_VTuber.md", first)
            self.assertIn("秦基博", first)
            self.assertIn("ONE OK ROCK", first)
            self.assertIn("folder1", first)
            self.assertIn("folder2", first)
            self.assertIn("folder3", second)
            self.assertIn("folder4", second)
            self.assertNotIn("```unsafe", first)
            self.assertIn("第 2/2 组", second)

    def test_balances_seven_folders_by_song_count_without_splitting_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summaries = []
            expected_counts = {}
            for idx, song_count in enumerate([7, 9, 25, 23, 28, 7, 8]):
                folder = root / f"folder{idx + 1}"
                folder.mkdir()
                prompt = folder / "网页搜歌提示词_第01组.txt"
                self._write_prompt_with_song_count(prompt, song_count)
                summary = {
                    "root_dir": str(folder),
                    "web_search_prompt_files": [str(prompt)],
                }
                summaries.append(summary)
                expected_counts[str(folder)] = song_count

            groups = _balanced_prompt_entry_groups(summaries, max_folders_per_group=3)
            group_song_counts = [
                sum(expected_counts[entry["root_dir"]] for entry in group)
                for group in groups
            ]

            self.assertEqual(len(groups), 3)
            self.assertTrue(all(len(group) <= 3 for group in groups))
            self.assertEqual(sum(group_song_counts), 107)
            self.assertLessEqual(max(group_song_counts) - min(group_song_counts), 6)
            self.assertEqual(
                sorted(entry["root_dir"] for group in groups for entry in group),
                sorted(expected_counts),
            )


if __name__ == "__main__":
    unittest.main()
