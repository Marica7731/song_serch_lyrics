from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.query_itunes_title_matches import (
    audit_identity_overrides,
    CatalogQueryError,
    audit_precheck_candidates,
    exact_deezer_candidates,
    exact_musicbrainz_candidates,
)


class _Response(io.BytesIO):
    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


class CatalogQueryTests(unittest.TestCase):
    def test_identity_override_audit_uses_event_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "identities.json"
            source.write_text(
                json.dumps(
                    {
                        "videoid001": {
                            "7": {"title": "Song", "artist": "Artist"}
                        }
                    }
                ),
                encoding="utf-8",
            )
            with patch(
                "scripts.query_itunes_title_matches._query_with_retry",
                return_value=[
                    {
                        "title": "Song",
                        "artist": "Artist",
                        "url": "https://example.com/song",
                    }
                ],
            ):
                result = audit_identity_overrides(source)

        self.assertEqual(result["verified_count"], 1)
        self.assertEqual(result["verified"][0]["event_number"], 7)

    def test_deezer_error_payload_is_not_silent_empty_result(self) -> None:
        response = _Response(
            json.dumps({"error": {"code": 4, "message": "Quota"}}).encode()
        )
        with patch("urllib.request.urlopen", return_value=response):
            with self.assertRaisesRegex(CatalogQueryError, "Quota"):
                exact_deezer_candidates("夜に駆ける", "YOASOBI")

    def test_batch_audit_records_catalog_query_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            precheck = Path(temp_dir) / "precheck.json"
            precheck.write_text(
                json.dumps(
                    {
                        "items": [
                            {
                                "video_id": "video",
                                "slice_decisions": [
                                    {
                                        "event_number": 1,
                                        "source_in": "00:01:00",
                                        "song": "夜に駆ける",
                                        "artist": "YOASOBI",
                                        "reason_code": "comment_candidate",
                                    }
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with patch(
                "scripts.query_itunes_title_matches._query_with_retry",
                side_effect=CatalogQueryError("rate limited"),
            ):
                result = audit_precheck_candidates(
                    precheck,
                    provider="deezer",
                    concurrency=1,
                )

        self.assertEqual(result["verified_count"], 0)
        self.assertEqual(result["unresolved_count"], 1)
        self.assertEqual(
            result["unresolved"][0]["query_error"],
            "CatalogQueryError: rate limited",
        )

    def test_musicbrainz_exact_title_and_artist_credit(self) -> None:
        payload = {
            "recordings": [
                {
                    "id": "recording-id",
                    "title": "テトリス",
                    "artist-credit": [
                        {"name": "柊マグネタイト", "joinphrase": " feat. "},
                        {"name": "重音テト"},
                    ],
                },
                {
                    "id": "wrong-title",
                    "title": "テトリス (Live)",
                    "artist-credit": [{"name": "柊マグネタイト"}],
                },
            ]
        }
        response = _Response(
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )
        with (
            patch("urllib.request.urlopen", return_value=response),
            patch("scripts.query_itunes_title_matches.time.sleep"),
        ):
            rows = exact_musicbrainz_candidates("テトリス", "柊マグネタイト")

        self.assertEqual(
            rows,
            [
                {
                    "title": "テトリス",
                    "artist": "柊マグネタイト feat. 重音テト",
                    "url": "https://musicbrainz.org/recording/recording-id",
                }
            ],
        )


if __name__ == "__main__":
    unittest.main()
