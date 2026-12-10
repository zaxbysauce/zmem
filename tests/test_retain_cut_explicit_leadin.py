"""AC1: an explicit instruction cut mid-sentence is not retained."""

import unittest

from _retain_cut_support import candidates


class ExplicitLeadinCutTest(unittest.TestCase):
    def test_cut_explicit_leadin_is_dropped(self):
        staged = candidates(
            "Remember: the project instruction file says verbatim: never push to main",
            kind="explicit",
        )
        self.assertEqual(
            staged, [],
            "staged explicit candidate whose message is "
            "`Remember: the project instruction file says`",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
