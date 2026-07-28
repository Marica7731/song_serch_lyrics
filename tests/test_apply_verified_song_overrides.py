from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.apply_verified_song_overrides import apply_overrides


class ApplyVerifiedSongOverridesTests(unittest.TestCase):
    def _source_payload(self) -> dict:
        return {
            "items": [
                {
                    "video_id": "abc123DEF45",
                    "decision": "comment_candidate_complete",
                    "slice_decisions": [
                        {
                            "event_number": 1,
                            "song": "DAYBREAK FRONTLINE",
                            "artist": "Orangestar",
                            "decision": "use_comment",
                        }
                    ],
                }
            ]
        }

    def test_applies_independently_verified_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.json"
            overrides = root / "overrides.json"
            output = root / "output.json"
            source.write_text(
                json.dumps(self._source_payload(), ensure_ascii=False),
                encoding="utf-8",
            )
            overrides.write_text(
                json.dumps(
                    {
                        "abc123DEF45": {
                            "1": {
                                "title": "DAYBREAK FRONTLINE",
                                "artist": "Orangestar feat.IA",
                                "evidence": "官方 MV https://example.com/daybreak-frontline",
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            self.assertEqual(apply_overrides(source, overrides, output), (1, 1))
            payload = json.loads(output.read_text(encoding="utf-8"))
            item = payload["items"][0]
            self.assertEqual(item["decision"], "verified_complete")
            self.assertEqual(
                item["slice_decisions"][0]["artist"],
                "Orangestar feat.IA",
            )
            self.assertEqual(item["slice_decisions"][0]["decision"], "verified_asr")
            self.assertEqual(item["use_comment_count"], 0)
            self.assertEqual(item["needs_asr_slice_count"], 0)
            self.assertEqual(payload["verified_complete_count"], 1)
            self.assertEqual(payload["needs_asr_count"], 0)

    def test_rejects_missing_evidence_and_missing_synth_voice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.json"
            overrides = root / "overrides.json"
            output = root / "output.json"
            source.write_text(
                json.dumps(self._source_payload(), ensure_ascii=False),
                encoding="utf-8",
            )
            overrides.write_text(
                json.dumps(
                    {
                        "abc123DEF45": {
                            "1": {
                                "title": "DAYBREAK FRONTLINE",
                                "artist": "Orangestar",
                                "evidence": "",
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "requires an independent"):
                apply_overrides(source, overrides, output)

            data = json.loads(overrides.read_text(encoding="utf-8"))
            data["abc123DEF45"]["1"]["evidence"] = "https://example.com/daybreak-frontline"
            overrides.write_text(
                json.dumps(data, ensure_ascii=False),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "P主 feat.音源"):
                apply_overrides(source, overrides, output)


if __name__ == "__main__":
    unittest.main()
