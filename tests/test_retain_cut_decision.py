"""AC5: a decision fragment before a paste marker is not retained."""

import unittest

from _retain_cut_support import candidates


class DecisionLeadinCutTest(unittest.TestCase):
    def test_cut_decision_leadin_is_dropped(self):
        staged = candidates(
            "Use tabs because quoted from the guide: spaces break alignment",
            kind="decision",
        )
        self.assertEqual(
            staged, [],
            "staged decision candidate whose message is `Use tabs because`",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
