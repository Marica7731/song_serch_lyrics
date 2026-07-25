import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "write_asr_batches.py"
SPEC = importlib.util.spec_from_file_location("write_asr_batches", SCRIPT_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
write_asr_batches = MODULE.write_asr_batches


class WriteAsrBatchesTests(unittest.TestCase):
    def test_writes_bounded_batches_and_reports_missing_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            precheck = root / "precheck.json"
            precheck.write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "video_id": "abc123DEF45",
                                "slice_decisions": [
                                    {
                                        "event_number": 1,
                                        "decision": "needs_asr",
                                        "local_file_path": r"E:\clips\video\V1-0001.mp4",
                                    },
                                    {
                                        "event_number": 2,
                                        "decision": "needs_asr",
                                        "local_file_path": r"E:\clips\video\V1-0002.mp4",
                                    },
                                    {
                                        "event_number": 3,
                                        "decision": "needs_asr",
                                        "local_file_path": "",
                                    },
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            result = write_asr_batches(
                precheck,
                output_dir=root / "batches",
                video_ids=["abc123DEF45"],
                batch_size=1,
            )

            video = result["videos"][0]
            self.assertEqual(video["local_target_count"], 2)
            self.assertEqual(video["missing_event_numbers"], [3])
            self.assertEqual(len(video["batches"]), 2)
            self.assertEqual(video["batches"][0]["event_numbers"], [1])
            self.assertEqual(
                Path(video["batches"][0]["targets_file"]).read_text(encoding="utf-8"),
                "E:\\clips\\video\\V1-0001.mp4\n",
            )
            self.assertTrue((root / "batches" / "manifest.json").is_file())

    def test_rejects_non_positive_batch_size(self):
        with self.assertRaisesRegex(ValueError, "positive"):
            write_asr_batches(
                Path("unused.json"),
                output_dir=Path("unused"),
                batch_size=0,
            )


if __name__ == "__main__":
    unittest.main()
