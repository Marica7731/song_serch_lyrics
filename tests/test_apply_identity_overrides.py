from __future__ import annotations

import unittest

from scripts.apply_identity_overrides import _refresh_item_summary


class ApplyIdentityOverridesTests(unittest.TestCase):
    def test_refreshes_item_decision_after_row_overrides(self):
        item = {
            "decision": "needs_asr",
            "slice_decisions": [
                {"decision": "verified_asr"},
                {"decision": "use_comment"},
            ],
        }

        _refresh_item_summary(item)

        self.assertEqual(item["decision"], "comment_candidate_complete")
        self.assertEqual(item["use_comment_count"], 1)
        self.assertEqual(item["needs_asr_slice_count"], 0)

    def test_keeps_real_asr_gap_in_item_summary(self):
        item = {
            "decision": "verified_complete",
            "slice_decisions": [
                {"decision": "verified_asr"},
                {"decision": "needs_asr"},
            ],
        }

        _refresh_item_summary(item)

        self.assertEqual(item["decision"], "needs_asr")
        self.assertEqual(item["needs_asr_slice_count"], 1)


if __name__ == "__main__":
    unittest.main()
