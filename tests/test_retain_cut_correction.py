"""AC3: a correction fragment before a paste marker is not retained."""

import unittest

from _retain_cut_support import candidates


class CorrectionLeadinCutTest(unittest.TestCase):
    def test_cut_correction_leadin_is_dropped(self):
        staged = candidates("No, use quoted from the guide: spaces")
        self.assertEqual(
            staged, [],
            "staged correction candidate whose message is `No, use`",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
