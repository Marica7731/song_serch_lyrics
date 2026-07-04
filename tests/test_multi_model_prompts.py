import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.transcribe.multi_model as multi_model
from app.transcribe.multi_model import TXT_PROMPT_MAIN, TXT_PROMPT_INDEX, _write_parallel_prompt_index


class ParallelPromptIndexTests(unittest.TestCase):
    def test_parallel_prompt_index_does_not_overwrite_single_main_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_prompt = root / TXT_PROMPT_MAIN
            main_prompt.write_text("文件: sample.mp4\n转写文本:\n[openai_whisper.medium] 歌詞\n", encoding="utf-8")

            _write_parallel_prompt_index(root, [str(main_prompt.resolve())], [], total_files=1, chunk_sizes=[1])

            self.assertIn("转写文本:", main_prompt.read_text(encoding="utf-8"))
            self.assertIn("Prompt parts", (root / TXT_PROMPT_INDEX).read_text(encoding="utf-8"))

    def test_batch_transcribe_compare_progress_callback_after_each_file_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "V1-0001_sample.mp4"
            second = root / "V1-0002_sample.mp4"
            first.write_bytes(b"dummy")
            second.write_bytes(b"dummy")
            calls = []

            original = multi_model._process_video_for_compare

            def fake_process(file_path, *_args, **_kwargs):
                name = Path(file_path).name
                prompt_item = multi_model._fallback_prompt_item(name, "测试")
                return {
                    "file_result": {
                        "file_path": str(Path(file_path).resolve()),
                        "models": prompt_item["models"],
                        "screenshots": [],
                    },
                    "merged_lines": [f"===== {name} =====", prompt_item["segments"][0], ""],
                    "summary_rows": [],
                    "prompt_item": prompt_item,
                }

            try:
                multi_model._process_video_for_compare = fake_process
                multi_model.batch_transcribe_compare(
                    str(root),
                    recursive=False,
                    files_override=[str(first), str(second)],
                    num_workers=1,
                    write_codex_prompts=False,
                    progress_callback=calls.append,
                )
            finally:
                multi_model._process_video_for_compare = original

            self.assertEqual([call["completed"] for call in calls], [1, 2])
            self.assertTrue(all(call["web_search_prompt_files"] for call in calls))
            for call in calls:
                text = Path(call["web_search_prompt_files"][0]).read_text(encoding="utf-8")
                self.assertIn("转写文本:", text)


if __name__ == "__main__":
    unittest.main()
