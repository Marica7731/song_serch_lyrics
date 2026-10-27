from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.validate_songlist_naming import validate_markdown


class ValidateSonglistNamingTests(unittest.TestCase):
    def test_accepts_verified_section_and_rejects_comment_only_identity(self):
        valid = """## [2026-07-27][abc123DEF45] VTuber

```text
01. DAYBREAK FRONTLINE - Orangestar feat.IA
```

### 独立核验证据

- 01. DAYBREAK FRONTLINE / Orangestar feat.IA | https://example.com/daybreak
"""
        invalid = valid.replace("Orangestar feat.IA", "Orangestar")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "songlist.md"
            path.write_text(valid, encoding="utf-8")
            self.assertEqual(validate_markdown(path, require_evidence=True), (1, 1))
            path.write_text(invalid, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "P主 feat.音源"):
                validate_markdown(path, require_evidence=True)

    def test_rejects_space_after_feat_for_synth_voice(self):
        text = """## [2026-07-27][abc123DEF45] VTuber

```text
01. DAYBREAK FRONTLINE - Orangestar feat. IA
```

### 独立核验证据

- 01. DAYBREAK FRONTLINE / Orangestar feat. IA | https://example.com/daybreak
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "songlist.md"
            path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "feat\\. 后禁止空格"):
                validate_markdown(path, require_evidence=True)

    def test_rejects_space_after_feat_for_sekai_voice(self):
        text = """## [2026-07-27][abc123DEF45] VTuber

```text
01. エリカの憂い - 香椎モイミ feat. 星界
```

### 独立核验证据

- 01. エリカの憂い / 香椎モイミ feat. 星界 | https://example.com/erika
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "songlist.md"
            path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "feat\\. 后禁止空格"):
                validate_markdown(path, require_evidence=True)

    def test_rejects_missing_or_mismatched_evidence(self):
        text = """## [2026-07-27][abc123DEF45] VTuber

```text
01. Song - Artist
```
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "songlist.md"
            path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "missing independent evidence URL"):
                validate_markdown(path, require_evidence=True)

            path.write_text(
                text
                + "\n### 独立核验证据\n\n"
                + "- 01. Different / Artist | https://example.com/song\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "evidence identity differs"):
                validate_markdown(path, require_evidence=True)

    def test_rejects_unparseable_main_line_instead_of_ignoring_it(self):
        text = """## [2026-07-27][abc123DEF45] VTuber

```text
01. Song - Artist
this line must not be ignored
```

### 独立核验证据

- 01. Song / Artist | https://example.com/song
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "songlist.md"
            path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "invalid main line 2"):
                validate_markdown(path)

    def test_splits_historical_merged_file_by_repeated_filename(self):
        text = """文件名：歌单_[2026-07-27]_VTuber_完整汇总.md

文件名：歌单_[2026-07-26][abc123DEF45]_VTuber.md

# [2026-07-26][abc123DEF45]

## 主结果

```text
01. Song A - Artist A
```

### 独立核验证据

- 01. Song A / Artist A | https://example.com/a

文件名：歌单_[2026-07-26][zyx987WVU65]_VTuber.md

# [2026-07-26][zyx987WVU65]

## 主结果

```text
01. Song B - Artist B
```

### 独立核验证据

- 01. Song B / Artist B | https://example.com/b
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "merged.md"
            path.write_text(text, encoding="utf-8")
            self.assertEqual(validate_markdown(path, require_evidence=True), (2, 2))

    def test_allows_only_exact_unconfirmed_pair_when_explicitly_enabled(self):
        text = """## [2026-07-27][abc123DEF45] VTuber

```text
01. 未确认 - 未确认
```
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "songlist.md"
            path.write_text(text, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "requires --allow-unconfirmed"):
                validate_markdown(path)
            self.assertEqual(
                validate_markdown(path, allow_unconfirmed=True),
                (1, 1),
            )

            path.write_text(text.replace("未确认 - 未确认", "未确认 - Artist"), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "partial unconfirmed"):
                validate_markdown(path, allow_unconfirmed=True)


if __name__ == "__main__":
    unittest.main()
