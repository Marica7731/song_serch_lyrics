import json
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.build_unconfirmed_search_prompts import build


class UnconfirmedSearchPromptTests(unittest.TestCase):
    def test_arbitrary_precheck_uses_search_ladder_and_keeps_asr_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_root = root / "source"
            source_root.mkdir()
            (source_root / "V1-0001_abc12345678.wav.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n" + ("頭の歌詞 " * 20) + "\n"
                + "2\n00:00:01,000 --> 00:00:02,000\n" + ("結尾の歌詞 " * 20) + "\n",
                encoding="utf-8",
            )
            precheck = root / "precheck.json"
            precheck.write_text(
                json.dumps(
                    {
                        "root_dir": str(source_root),
                        "items": [
                            {
                                "video_id": "abc12345678",
                                "slice_decisions": [
                                    {
                                        "event_number": 1,
                                        "song": "未确定",
                                        "artist": "未确定",
                                        "source_in": "0:00:00",
                                        "source_out": "0:00:02",
                                        "matched_comment": "候选歌",
                                        "reason": "缺少独立证据",
                                    }
                                ],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            output = root / "unknown.md"
            entries, videos = build(root / "work", output, "2026-08-02", precheck)

            text = output.read_text(encoding="utf-8")
            self.assertEqual((entries, videos), (1, 1))
            self.assertIn("可使用具有合理置信度的网站", text)
            self.assertIn("明确查歌ネット（包括 Global 页面）", text)
            self.assertIn("区分页面未收录、当前无法访问和没有可检索歌词", text)
            self.assertIn("不要输出查询词、建议搜索片段、URL", text)
            self.assertIn("頭の歌詞", text)
            self.assertIn("結尾の歌詞", text)
            self.assertNotIn("status=confirmed|provisional|unresolved", text)


if __name__ == "__main__":
    unittest.main()
