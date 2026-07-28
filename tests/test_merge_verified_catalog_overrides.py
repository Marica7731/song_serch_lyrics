import json
from pathlib import Path
import tempfile
import unittest

from scripts.merge_verified_catalog_overrides import merge_reports


class MergeVerifiedCatalogOverridesTests(unittest.TestCase):
    def test_merges_catalog_rows_and_manual_override_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "catalog.json"
            report.write_text(
                json.dumps(
                    {
                        "source": "catalog",
                        "verified": [
                            {
                                "video_id": "videoid001",
                                "event_number": 2,
                                "title": "Song",
                                "artist": "Artist",
                                "selected": {"url": "https://example.com/catalog"},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            manual = root / "manual.json"
            manual.write_text(
                json.dumps(
                    {
                        "videoid001": {
                            "2": {
                                "title": "Correct Song",
                                "artist": "Correct Artist",
                                "evidence": "https://example.com/manual",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            overrides, audit = merge_reports([report], manual_path=manual)

        self.assertEqual(
            overrides["videoid001"]["2"],
            {
                "title": "Correct Song",
                "artist": "Correct Artist",
                "evidence": "https://example.com/manual",
            },
        )
        self.assertEqual(audit["catalog_verified_event_count"], 1)
        self.assertEqual(audit["manual_event_count"], 1)
        self.assertEqual(audit["merged_event_count"], 1)

    def test_rejects_catalog_identity_that_fails_vocaloid_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "catalog.json"
            report.write_text(
                json.dumps(
                    {
                        "source": "catalog",
                        "verified": [
                            {
                                "video_id": "videoid001",
                                "event_number": 1,
                                "title": "千本桜",
                                "artist": "黒うさP",
                                "selected": {"url": "https://example.com/catalog"},
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            overrides, audit = merge_reports([report])

        self.assertEqual(overrides, {})
        self.assertEqual(audit["rejected_count"], 1)

    def test_later_manual_file_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "catalog.json"
            report.write_text(
                json.dumps({"source": "catalog", "verified": []}),
                encoding="utf-8",
            )
            first = root / "first.json"
            second = root / "second.json"
            first.write_text(
                json.dumps(
                    {
                        "videoid001": {
                            "2": {
                                "title": "First",
                                "artist": "Artist",
                                "evidence": "https://example.com/first",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            second.write_text(
                json.dumps(
                    {
                        "videoid001": {
                            "2": {
                                "title": "Second",
                                "artist": "Artist",
                                "evidence": "https://example.com/second",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            overrides, audit = merge_reports(
                [report],
                manual_paths=[first, second],
            )

        self.assertEqual(overrides["videoid001"]["2"]["title"], "Second")
        self.assertEqual(audit["manual_event_count"], 2)
        self.assertEqual(audit["manual_overrides"], [str(first), str(second)])


if __name__ == "__main__":
    unittest.main()
