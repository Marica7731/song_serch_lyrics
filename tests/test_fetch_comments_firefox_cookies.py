import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import fetch_comments_firefox_cookies as fetcher


class FetchCommentsFirefoxTests(unittest.TestCase):
    def test_all_missing_selects_empty_existing_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / "youtube_comment_raw"
            raw_dir.mkdir()
            (raw_dir / "video1234567.info.json").write_text(
                '{"comments": [], "description": "", "raw": {"initial_data": {}}}',
                encoding="utf-8",
            )
            precheck = root / "precheck.json"
            precheck.write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "video_id": "video1234567",
                                "expected_count": 8,
                                "comment_song_count": 0,
                                "fetch_error": "empty cache",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                fetcher._load_all_missing_video_ids(precheck, raw_dir),
                ["video1234567"],
            )

    def test_all_missing_skips_successfully_fetched_empty_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / "youtube_comment_raw"
            raw_dir.mkdir()
            (raw_dir / "video1234567.info.json").write_text(
                json.dumps({"comment_fetch_status": "empty", "comments": []}),
                encoding="utf-8",
            )
            precheck = root / "precheck.json"
            precheck.write_text(
                json.dumps({"items": [{"video_id": "video1234567", "expected_count": 8, "comment_song_count": 0}]}),
                encoding="utf-8",
            )

            self.assertEqual(fetcher._load_all_missing_video_ids(precheck, raw_dir), [])

    def test_all_missing_selects_unverified_cache_even_when_candidate_count_is_sufficient(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / "youtube_comment_raw"
            raw_dir.mkdir()
            (raw_dir / "video1234567.info.json").write_text(
                json.dumps({"comments": [{"text": "candidate song"}] * 5}),
                encoding="utf-8",
            )
            precheck = root / "precheck.json"
            precheck.write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "video_id": "video1234567",
                                "expected_count": 5,
                                "comment_song_count": 5,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                fetcher._load_all_missing_video_ids(precheck, raw_dir),
                ["video1234567"],
            )

    def test_fallback_merges_comments_and_never_replaces_nonempty_cache_with_zero(self):
        video_id = "video1234567"
        old = {"comments": [{"text": "00:01:00 old / artist"}], "description": "old description"}
        new = {
            "id": video_id,
            "comments": [{"text": "00:02:00 new / artist"}],
            "description": "new description",
            "comment_fetch_status": "complete",
        }
        merged = fetcher._merge_fetched_payload(old, new)
        self.assertEqual(len(merged["comments"]), 2)
        self.assertEqual(merged["comment_fetch_count"], 2)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / "youtube_comment_raw"
            raw_dir.mkdir()
            original = {"id": video_id, "comments": [{"text": "existing list"}]}
            output = raw_dir / f"{video_id}.info.json"
            output.write_text(json.dumps(original), encoding="utf-8")
            precheck = root / "precheck.json"
            precheck.write_text(
                json.dumps({"items": [{"video_id": video_id, "expected_count": 8, "comment_song_count": 0}]}),
                encoding="utf-8",
            )
            with mock.patch.object(fetcher, "_fetch_video", return_value={"id": video_id, "comments": [], "description": ""}):
                result = fetcher.main(["--all-missing", "--precheck", str(precheck), "--raw-dir", str(raw_dir)])

            self.assertEqual(result, 1)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), original)


if __name__ == "__main__":
    unittest.main()
