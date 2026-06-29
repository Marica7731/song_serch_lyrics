import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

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


if __name__ == "__main__":
    unittest.main()
