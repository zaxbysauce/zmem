"""Boundary and compatibility checks for automatic retain's paste cut rule."""

import unittest

from _retain_cut_support import candidates, extract_candidates


class RetainSentenceBoundariesTest(unittest.TestCase):
    def test_word_markers_and_their_bounds(self):
        cases = (
            ("Remember: use uv quoted from the wiki: use npm", []),
            ("Remember: use e.g. PASTED FROM the guide: quick examples",
             ["Remember: use e.g."]),
            ("Remember: use v1.2 Verbatim: old instructions", []),
            ("Remember: use uv; quoted from the wiki: use npm", ["Remember: use uv;"]),
            ("Remember: use uv \r\n\t pasted from the wiki: use npm", ["Remember: use uv"]),
            ("Remember: use uv \n\t pasted from the wiki: use npm", ["Remember: use uv"]),
            ("quoted from the wiki: remember: use uv", []),
            ("  verbatim: remember: use uv", []),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual([row["message"] for row in candidates(text)], expected)

    def test_only_terminal_sentence_can_qualify(self):
        cases = (
            'No, use spaces. A separate observation. This is verbatim: example',
            'No, use spaces. He said "No, use tabs." This is verbatim: example',
            'No, use spaces (see the editor. Consider other defaults) verbatim: example',
        )
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(candidates(text), [])
        kept, = candidates(
            'No, use spaces. He said "Use tabs. Try them" verbatim: example',
        )
        self.assertEqual(kept["message"], "No, use spaces.")
        kept, = candidates(
            "No, use spaces (see the editor.) This is verbatim: example",
        )
        self.assertEqual(kept["message"], "No, use spaces (see the editor.)")
        self.assertEqual(candidates(
            'I considered "because I said so". This is verbatim: example',
            kind="decision"), [])
        kept, = candidates(
            "Tabs work because they align columns; This is verbatim: example",
            kind="decision",
        )
        self.assertEqual((kept["class"], kept["message"]),
                         ("decision", "Tabs work because they align columns;"))

    def test_other_markers_keep_existing_behavior(self):
        for marker in ("-----BEGIN", "-----begin", "[system]", ">>>"):
            with self.subTest(marker=marker):
                kept, = candidates("Remember: use uv " + marker + "\nuse npm")
                self.assertEqual(kept["message"], "Remember: use uv")
        for text in (
            "Remember: use uv",
            'Remember: use "quoted from" as a label',
        ):
            with self.subTest(text=text):
                kept, = candidates(text)
                self.assertEqual(kept["message"], text)

    def test_runner_diagnostics_keep_existing_aggregation(self):
        rows = [
            {
                "evidence_id": f"runner-{n}",
                "text": "Permission denied while running tests verbatim: details",
                "timestamp": f"2026-12-01T10:0{n}:00Z",
                "session": "retain-cut-session",
                "namespace": "project:retain-cut",
                "host": "hermes",
                "runner_error": "Permission denied",
            }
            for n in (1, 2)
        ]
        item, = extract_candidates(rows)
        self.assertEqual(item["class"], "outcome")
        self.assertEqual(item["patterns"], "permission_denied")
        self.assertEqual(item["message"], "Check filesystem/ownership permissions on the target path")
        self.assertEqual(item["evidence_ids"], ["runner-1", "runner-2"])


if __name__ == "__main__":
    unittest.main()
