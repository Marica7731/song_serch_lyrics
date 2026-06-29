import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.cli import _select_embeddable_web_prompt_files, _write_merged_web_prompt_markdowns


class BatchMergedPromptTests(unittest.TestCase):
    def test_merged_markdown_skips_prompt_indexes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body = root / "网页搜歌提示词.txt"
            body.write_text("文件: sample.mp4\n转写文本:\n[openai_whisper.medium] 歌詞\n", encoding="utf-8")
            index = root / "网页搜歌提示词_索引.txt"
            index.write_text("Prompt parts\n\npart 01\n", encoding="utf-8")

            self.assertEqual(_select_embeddable_web_prompt_files([str(index), str(body)]), [str(body.resolve())])

    def test_writes_merged_markdown_every_three_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summaries = []
            for idx in range(4):
                folder = root / f"folder{idx + 1}"
                folder.mkdir()
                prompt = folder / f"网页搜歌提示词_第01组.txt"
                prompt.write_text(f"prompt text {idx + 1}\n```unsafe fence\n", encoding="utf-8")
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
            self.assertIn("folder3", first)
            self.assertNotIn("```unsafe", first)
            self.assertIn("第 2/2 组", second)
            self.assertIn("folder4", second)


if __name__ == "__main__":
    unittest.main()
