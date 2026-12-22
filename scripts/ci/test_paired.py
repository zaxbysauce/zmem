"""Local controls, not CI evidence. Run: python scripts/ci/test_paired.py"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import paired


class Controls(unittest.TestCase):
    def test_multiline(self):
        self.assertEqual(paired.parse(LOG), {ID: None})
        self.assertEqual(paired.parse(SKIP.replace("\n", "\r\n")), {ID: "POSIX"})

    def test_not_an_ordinary_pass(self):
        for bad in ["", "OK", LOG.replace("ok", "expected failure"),
                    LOG.replace("ok", "unexpected success"), LOG.replace("OK", "FAILED"),
                    LOG.replace("1 test", "2 tests"), LOG + LOG, LOG[:-4],
                    SKIP.replace("skipped=1", "skipped=2"), "s\n" + SKIP.split("\n", 2)[2]]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                paired.parse(bad)

    def test_pair(self):
        key = (FILE, ID, "POSIX")
        self.assertEqual(paired.check({FILE: LOG}, {FILE: SKIP}, {key}), [])
        for linux, review in [({FILE: LOG}, set()), ({}, {key}), ({FILE: SKIP}, {key}),
                              ({FILE: LOG.replace("Case", "Other")}, {key}),
                              ({"other.py": LOG}, {key}), ({FILE: LOG}, {(FILE, ID, "other")})]:
            with self.subTest(linux=linux, review=review):
                self.assertTrue(paired.check(linux, {FILE: SKIP}, review))

    def test_binding(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / FILE).write_text(LOG)
            meta = "linux " + "a" * 40 + " 123 1\n" + FILE + " 0\nEND 0\n"
            for candidate in [meta.replace("a" * 40, "b" * 40), meta.replace("linux", "windows"),
                              meta.replace("123", "456"), meta.replace(" 1\n", " 2\n"),
                              meta.replace(" 0", " 1"), meta.split("END")[0], meta + meta]:
                (root / "manifest").write_text(candidate)
                with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                    paired.read(root, "linux", "a" * 40, "123:1")
            (root / "manifest").write_text(meta)
            self.assertEqual(paired.read(root, "linux", "a" * 40, "123:1"), {FILE: LOG})


FILE = "test_sample.py.log"
ID = "__main__.Case.test_it"
LOG = "test_it (" + ID + ")\ndescription ... ok\n\n------\nRan 1 test in 0.123s\n\nOK\n"
SKIP = LOG.replace("ok", "skipped 'POSIX'").replace("OK", "OK (skipped=1)")

if __name__ == "__main__":
    unittest.main()
