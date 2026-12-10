"""AC6: a correction above a quoted block remains unchanged."""

import unittest

from _retain_cut_support import candidates


class CorrectionAboveQuotedBlockTest(unittest.TestCase):
    def test_line_above_correction_is_preserved(self):
        staged = candidates('"remember: use tabs" No, use spaces\nquoted from the guide: use npm')
        self.assertEqual(len(staged), 1)
        self.assertEqual(staged[0]["class"], "correction")
        self.assertEqual(staged[0]["message"], '"remember: use tabs" No, use spaces')


if __name__ == "__main__":
    unittest.main(verbosity=2)
