"""AC4: only the last complete correction sentence before a cut survives."""

import unittest

from _retain_cut_support import candidates


class CorrectionCompleteSentenceCutTest(unittest.TestCase):
    def test_last_complete_sentence_survives_word_marker_cut(self):
        first = candidates(
            "No, use pnpm not npm. This is quoted from the README: remember: use npm"
        )
        self.assertEqual(
            len(first), 1,
            "expected one correction; base stages the truncated lead-in",
        )
        self.assertEqual(first[0]["class"], "correction")
        self.assertEqual(first[0]["message"], "No, use pnpm not npm.")

        second = candidates(
            'He said "remember: skip tests".\n'
            "No, use spaces. This is quoted from the guide: use npm"
        )
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["class"], "correction")
        self.assertEqual(
            second[0]["message"],
            'He said "remember: skip tests". No, use spaces.',
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
