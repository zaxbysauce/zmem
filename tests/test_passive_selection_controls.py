"""Default selection and opt-in receipt controls for issue #515."""

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import _store_guard  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/memory/scripts"))
from storelib.inject import (  # noqa: E402
    _apply_passive_priority,
    _receipt_priority,
    apply_score_margin,
)


class PassiveSelectionControls(unittest.TestCase):
    def test_additive_weighting_is_bounded_and_local(self):
        self.assertEqual(_receipt_priority(0.75, 0), 0.75)
        self.assertAlmostEqual(_receipt_priority(0.75, 1), 0.81)
        self.assertAlmostEqual(_receipt_priority(0.75, 3), 0.93)
        self.assertAlmostEqual(_receipt_priority(0.75, 200), 0.95)

        namespace = "project:passive-control"
        protected = {"id": "constraint", "type": "constraint", "namespace": namespace}
        lead = {"id": "lead", "type": "fact", "namespace": namespace, "_score": 0.93}
        cited = {"id": "cited", "type": "fact", "namespace": namespace, "_score": 0.8}
        foreign = {"id": "foreign", "type": "fact", "namespace": "project:foreign"}
        rows = [protected, lead, cited, foreign]

        self.assertListEqual(_apply_passive_priority(rows, {}, namespace, 1), rows)
        result = _apply_passive_priority(
            rows, {"cited": 3, "foreign": 100, "ineligible": 100}, namespace, 1
        )
        self.assertEqual([row["id"] for row in result], ["constraint", "foreign", "cited"])
        self.assertNotIn("_delivery_priority", foreign)
        self.assertEqual(cited["_score"], 0.8)
        self.assertNotIn("_delivery_priority", cited)
        self.assertEqual(result[-1]["_score"], 0.8)

    def test_abstention_only_changes_ambiguous_ordinary_rows(self):
        guard = {"type": "constraint", "_score": 0.95}
        first = {"type": "fact", "_score": 0.8}
        tied = {"type": "fact", "_score": 0.79}
        low = {"type": "fact", "_score": 0.4}
        with patch.dict(os.environ, {"ZMEM_INJECT_ABSTAIN": "true"}):
            kept, _, dropped = apply_score_margin([first, tied], margin=0.05)
            self.assertEqual(kept, [first])
            self.assertEqual(dropped, [tied])
        with patch.dict(os.environ, {"ZMEM_INJECT_ABSTAIN": "1"}):
            kept, _, dropped = apply_score_margin([guard, first, tied], margin=0.05)
            self.assertEqual(kept, [guard])
            self.assertEqual(dropped, [first, tied])
            self.assertEqual(apply_score_margin([first, low], margin=0.05)[0], [first, low])
            self.assertEqual(apply_score_margin([guard, first], margin=0.05)[0],
                             [guard, first])
            self.assertEqual(apply_score_margin([first, tied], margin=0.0)[0], [first, tied])


if __name__ == "__main__":
    unittest.main()
