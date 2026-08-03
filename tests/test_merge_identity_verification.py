from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.merge_identity_verification import merge_identity_verification


class MergeIdentityVerificationTests(unittest.TestCase):
    def test_merges_confirmed_and_leaves_unconfirmed_out(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            precheck = root / "precheck.json"
            precheck.write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "video_id": "abc12345678",
                                "slice_decisions": [
                                    {"event_number": 1},
                                    {"event_number": 2},
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            evidence = root / "agent.json"
            evidence.write_text(
                json.dumps(
                    {
                        "abc12345678": {
                            "1": {
                                "title": "ロミオとシンデレラ",
                                "artist": "doriko feat. 初音ミク",
                                "status": "confirmed",
                                "evidence": "lyrics https://example.com/1",
                            },
                            "2": {
                                "title": "未確認",
                                "artist": "未確認",
                                "status": "unconfirmed",
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            output = root / "overrides.json"
            report = root / "report.json"

            result = merge_identity_verification(precheck, [evidence], output, report)
            merged = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(result["applied_count"], 1)
        self.assertEqual(result["skipped_count"], 1)
        self.assertEqual(merged["abc12345678"]["1"]["artist"], "doriko feat.初音ミク")
        self.assertNotIn("2", merged["abc12345678"])

    def test_merges_luna_items_wrapper_and_evidence_urls(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            precheck = root / "precheck.json"
            precheck.write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "video_id": "abc12345678",
                                "slice_decisions": [{"event_number": 7}],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            evidence = root / "luna.json"
            evidence.write_text(
                json.dumps(
                    {
                        "group": "03",
                        "items": [
                            {
                                "video_id": "abc12345678",
                                "event_number": 7,
                                "title": "ロミオとシンデレラ",
                                "artist": "doriko feat.初音ミク",
                                "status": "confirmed",
                                "evidence_urls": ["https://example.com/lyrics"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            output = root / "overrides.json"
            report = root / "report.json"
            result = merge_identity_verification(precheck, [evidence], output, report)
            merged = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(result["applied_count"], 1)
        self.assertEqual(
            merged["abc12345678"]["7"]["evidence"],
            "https://example.com/lyrics",
        )


if __name__ == "__main__":
    unittest.main()
