"""Local controls, not CI evidence. Run: python scripts/ci/test_paired.py"""
import subprocess
import sys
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

    def test_all_paired_identities_are_required(self):
        for peer in ("", LOG + "noise", LOG.replace("Case", "Other")):
            with self.subTest(peer=peer):
                self.assertTrue(paired.check({FILE: peer}, {FILE: LOG}, set()))

    def test_noisy_direct_script(self):
        runner = Path(__file__).with_name("paired_run.py").resolve()
        with TemporaryDirectory() as temp:
            script = Path(temp) / "test_noise.py"
            script.write_text("""import sys, unittest
class Case(unittest.TestCase):
    def test_it(self):
        print('diagnostic on stdout')
        print('diagnostic on stderr', file=sys.stderr)
        self.assertEqual(sys.argv[0], 'test_noise.py')
        self.assertEqual(sys.path[0], str(__import__('pathlib').Path.cwd()))
    @unittest.skip('POSIX')
    def test_skipped(self): pass
if __name__ == '__main__': unittest.main()
""")
            log = Path(temp) / FILE
            command = [sys.executable, str(runner), str(log), script.name, '-v']
            result = subprocess.run(command, cwd=temp, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('diagnostic on stdout', result.stdout)
            self.assertIn('diagnostic on stderr', result.stderr)
            self.assertIn('OK (skipped=1)', result.stderr)
            self.assertEqual(paired.parse(log.read_text(encoding='utf-8')),
                             {ID: None, '__main__.Case.test_skipped': 'POSIX'})
            log.unlink()
            script.write_text(script.read_text().replace("print('diagnostic on stdout')", "self.fail('red')"))
            failure = subprocess.run(command, cwd=temp, text=True, capture_output=True)
            self.assertEqual(failure.returncode, 1)
            self.assertIn('AssertionError: red', failure.stderr)
            with self.assertRaises(ValueError):
                paired.parse(log.read_text(encoding='utf-8'))

    def test_skip_detector_distinguishes_ingest_statistics(self):
        runner = Path(__file__).parent / 'windows-container' / 'run-model-absent.sh'
        pattern, = [line.split("'")[1] for line in runner.read_text(encoding='utf-8').splitlines()
                    if line.startswith("  if grep -Eq '^(OK|FAILED)")]
        for text, rc in [('deduped=1 skipped=0 malformed=0', 1), ('14 passed, 1 skipped in 2s', 0),
                         ('OK (skipped=2)', 0), ('FAILED (errors=1, skipped=1)', 0),
                         ('test_it ... skipped "why"', 0), ('file::test_it SKIPPED', 0),
                         ('======= 1 skipped =======', 0), ('1 skipped, 4 errors', 0)]:
            with self.subTest(text=text):
                self.assertEqual(subprocess.run(['grep', '-Eq', pattern], input=text+'\n',
                                                text=True).returncode, rc)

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
