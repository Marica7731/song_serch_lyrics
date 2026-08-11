import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.songfind.comment_precheck import TimelineEvent

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "validate_final_songlists.py"
SPEC = importlib.util.spec_from_file_location("validate_final_songlists", SCRIPT_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
validate_songlists_report = MODULE.validate_songlists_report


class ValidateFinalSonglistsTests(unittest.TestCase):
    def test_passes_loaded_ignored_events_to_timeline_grouping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "歌单_[2026-07-25][abc123DEF45]_VTuber.md"
            path.write_text(
                """```text
01. Song - Artist
```
```text
0:12:34 01. Song / Artist
```
```text
0:12:34 ~ 0:16:40 01. Song / Artist
```
""",
                encoding="utf-8",
            )
            event = TimelineEvent(
                1,
                "Timeline",
                "abc123DEF45",
                "source.mp4",
                "0:00:00",
                "0:04:06",
                "0:12:34",
                "0:16:40",
            )
            ignored = {("Timeline 124", 110)}
            with (
                patch.object(MODULE, "_resolve_timeline_pairs", return_value=["pair"]),
                patch.object(MODULE, "_load_ignored_edl_events", return_value=ignored),
                patch.object(
                    MODULE,
                    "_group_all_timeline_pairs",
                    return_value={"abc123DEF45": [event]},
                ) as group,
            ):
                self.assertEqual(
                    validate_songlists_report(
                        root,
                        require_verified_evidence=False,
                    ),
                    (1, 1, 0),
                )

            group.assert_called_once_with(["pair"], ignored_edl_events=ignored)

    def test_allows_explicit_unconfirmed_and_requires_full_coverage(self):
        event = TimelineEvent(
            7,
            "Timeline 1",
            "abc123DEF45",
            "source.mp4",
            "0:00:00",
            "0:04:06",
            "0:12:34",
            "0:16:40",
        )
        markdown = """文件名：歌单_[2026-07-25][abc123DEF45]_VTuber.md

```text
01. 未确认 - 未确认
```

```text
0:12:34 01. 未确认 / 未确认
```

```text
0:12:34 ~ 0:16:40 01. 未确认 / 未确认
```
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "歌单_[2026-07-25][abc123DEF45]_VTuber.md").write_text(
                markdown,
                encoding="utf-8",
            )
            with (
                patch.object(MODULE, "_resolve_timeline_pairs", return_value=["pair"]),
                patch.object(
                    MODULE,
                    "_group_all_timeline_pairs",
                    return_value={"abc123DEF45": [event]},
                ),
            ):
                self.assertEqual(
                    validate_songlists_report(
                        root,
                        allow_unconfirmed=True,
                        require_all_videos=True,
                    ),
                    (1, 1, 1),
                )
                with self.assertRaisesRegex(ValueError, "unresolved song"):
                    validate_songlists_report(root)

    def test_reports_missing_video_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "歌单_[2026-07-25][abc123DEF45]_VTuber.md"
            path.write_text(
                """```text
01. Song - Artist
```
```text
0:12:34 01. Song / Artist
```
```text
0:12:34 ~ 0:16:40 01. Song / Artist
```
""",
                encoding="utf-8",
            )
            event = TimelineEvent(
                1,
                "Timeline",
                "abc123DEF45",
                "source.mp4",
                "0:00:00",
                "0:04:06",
                "0:12:34",
                "0:16:40",
            )
            with (
                patch.object(MODULE, "_resolve_timeline_pairs", return_value=["pair"]),
                patch.object(
                    MODULE,
                    "_group_all_timeline_pairs",
                    return_value={
                        "abc123DEF45": [event],
                        "def456GHI78": [event],
                    },
                ),
            ):
                with self.assertRaisesRegex(ValueError, "missing=\\['def456GHI78'\\]"):
                    validate_songlists_report(
                        root,
                        require_all_videos=True,
                        require_verified_evidence=False,
                    )

    def test_rejects_synth_producer_without_voice(self):
        event = TimelineEvent(
            1,
            "Timeline",
            "abc123DEF45",
            "source.mp4",
            "0:00:00",
            "0:04:06",
            "0:12:34",
            "0:16:40",
        )
        markdown = """```text
01. DAYBREAK FRONTLINE - Orangestar
```
```text
0:12:34 01. DAYBREAK FRONTLINE / Orangestar
```
```text
0:12:34 ~ 0:16:40 01. DAYBREAK FRONTLINE / Orangestar
```
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "歌单_[2026-07-25][abc123DEF45]_VTuber.md").write_text(
                markdown,
                encoding="utf-8",
            )
            with (
                patch.object(MODULE, "_resolve_timeline_pairs", return_value=["pair"]),
                patch.object(
                    MODULE,
                    "_group_all_timeline_pairs",
                    return_value={"abc123DEF45": [event]},
                ),
            ):
                with self.assertRaisesRegex(ValueError, "P主 feat.音源"):
                    validate_songlists_report(root)

    def test_rejects_song_source_suffix_in_all_three_blocks(self):
        event = TimelineEvent(
            1,
            "Timeline",
            "abc123DEF45",
            "source.mp4",
            "0:00:00",
            "0:04:06",
            "0:12:34",
            "0:16:40",
        )
        suffix = "\t「TVアニメ Example」"
        markdown = f"""```text
01. Song - Artist{suffix}
```
```text
0:12:34 01. Song / Artist{suffix}
```
```text
0:12:34 ~ 0:16:40 01. Song / Artist{suffix}
```
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "歌单_[2026-07-25][abc123DEF45]_VTuber.md").write_text(
                markdown,
                encoding="utf-8",
            )
            with (
                patch.object(MODULE, "_resolve_timeline_pairs", return_value=["pair"]),
                patch.object(
                    MODULE,
                    "_group_all_timeline_pairs",
                    return_value={"abc123DEF45": [event]},
                ),
            ):
                with self.assertRaisesRegex(ValueError, "禁止追加歌曲来源尾注"):
                    validate_songlists_report(root)

    def test_requires_matching_event_verification_with_url(self):
        event = TimelineEvent(
            7,
            "Timeline 1",
            "abc123DEF45",
            "source.mp4",
            "0:00:00",
            "0:04:06",
            "0:12:34",
            "0:16:40",
        )
        markdown = """```text
01. DAYBREAK FRONTLINE - Orangestar feat.IA
```
```text
0:12:34 01. DAYBREAK FRONTLINE / Orangestar feat.IA
```
```text
0:12:34 ~ 0:16:40 01. DAYBREAK FRONTLINE / Orangestar feat.IA
```
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "歌单_[2026-07-25][abc123DEF45]_VTuber.md").write_text(
                markdown,
                encoding="utf-8",
            )
            with (
                patch.object(MODULE, "_resolve_timeline_pairs", return_value=["pair"]),
                patch.object(
                    MODULE,
                    "_group_all_timeline_pairs",
                    return_value={"abc123DEF45": [event]},
                ),
            ):
                with self.assertRaisesRegex(ValueError, "no independent verification entry"):
                    validate_songlists_report(root, require_verified_evidence=True)

                (root / "comment_event_overrides.json").write_text(
                    """{
  "abc123DEF45": {
    "7": {
      "title": "DAYBREAK FRONTLINE",
      "artist": "Orangestar feat.IA",
      "evidence": "https://example.com/daybreak-frontline"
    }
  }
}
""",
                    encoding="utf-8",
                )
                self.assertEqual(
                    validate_songlists_report(root, require_verified_evidence=True),
                    (1, 1, 0),
                )


if __name__ == "__main__":
    unittest.main()
