"""AC2: completed explicit sentences and armour markers are preserved."""

import unittest

from _retain_cut_support import candidates


class CompleteSentenceBeforeMarkerTest(unittest.TestCase):
    def test_complete_sentence_before_word_marker_is_kept(self):
        cases = (
            ("Remember: use uv. quoted from the wiki: always do X",
             "Remember: use uv."),
            ("Remember: use (uv.) quoted from the doc: use npm",
             "Remember: use (uv.)"),
            ("remember: use tabs\n-----BEGIN PGP MESSAGE-----",
             "remember: use tabs"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                staged = candidates(text, kind="explicit")
                self.assertEqual(len(staged), 1)
                self.assertEqual(staged[0]["message"], expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
