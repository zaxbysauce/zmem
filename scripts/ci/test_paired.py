"""Local controls, not CI evidence. Run: python scripts/ci/test_paired.py"""
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import paired


class Controls(unittest.TestCase):
    def test_unknown_linux_skip_is_not_proof(self):
        self.assertTrue(paired.check({FILE: SKIP}, {FILE: LOG}, set()))

    def test_ci_native_binding(self):
        import json
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'native-exit.json'
            sha = 'b' * 40
            suite = 'model-absent-python-2'
            good = dict(commit=sha, run_id='123', run_attempt='2', suite=suite,
                        status='passed', native_exit_code=0)
            with self.assertRaises(OSError):
                paired.native(path, suite, sha, '123:2')
            for change in [dict(commit='a' * 40), dict(run_id='456'), dict(run_attempt='1'),
                           dict(suite='embeddings'), dict(status='failed'),
                           *(dict(native_exit_code=x) for x in [None, False, 0.0, '0', 1, 137])]:
                path.write_text(json.dumps(good | change), encoding='utf-8-sig')
                with self.subTest(change=change), self.assertRaises(ValueError):
                    paired.native(path, suite, sha, '123:2')
            path.write_text(json.dumps(good), encoding='utf-8-sig')
            paired.native(path, suite, sha, '123:2')

    def test_shard_deferral(self):
        name, identity, reason = next(iter(paired.REVIEWED))
        method = identity.split('.')[-1]
        skipped = SKIP.replace(ID, identity).replace('test_it (', method + ' (').replace(
            "'POSIX'", repr(reason))
        with TemporaryDirectory() as temp:
            receipt = Path(temp) / name
            receipt.write_text(skipped, encoding='utf-8')
            paired.pending(receipt)
            for bad in (LOG, SKIP, skipped[:-4], skipped.replace(repr(reason), repr(reason+'!'))):
                receipt.write_text(bad, encoding='utf-8')
                with self.assertRaises(ValueError):
                    paired.pending(receipt)

    def test_posix_parent_requires_real_counterpart(self):
        name = 'test_eval_scorecard_output_recovery.py.log'
        method = 'test_injection_report_in_nonwritable_parent_is_unchanged'
        identity = '__main__.OutputRecoveryAcceptance.' + method
        reason = 'host cannot establish writable file in non-writable parent'
        passed = LOG.replace(ID, identity).replace('test_it (', method + ' (')
        skipped = SKIP.replace(ID, identity).replace('test_it (', method + ' (').replace(
            "'POSIX'", repr(reason))
        windows = {name: skipped}
        self.assertEqual(paired.check({name: passed}, windows, paired.REVIEWED), [])
        for peer in ({}, windows, {name: passed.replace(method, 'test_other')}):
            self.assertTrue(paired.check(peer, windows, paired.REVIEWED))
        self.assertTrue(paired.check({name: passed}, {name: skipped.replace(reason, 'other')},
                                     paired.REVIEWED))

    def test_parent_chmod_ci_receipts(self):
        import json
        sha = 'b' * 40
        script = Path(paired.__file__).resolve()
        files = sorted((script.parents[2] / 'tests').glob('test_*.py'))
        inventory = script.with_name('paired-files.txt').read_text().splitlines()
        name = 'test_eval_scorecard_output_recovery.py.log'
        method = 'test_injection_report_in_nonwritable_parent_is_unchanged'
        identity = '__main__.OutputRecoveryAcceptance.' + method
        passed = LOG.replace(ID, identity).replace('test_it (', method + ' (')
        skipped = passed.replace(' ... ok', " ... skipped 'host cannot establish writable file "
                                 "in non-writable parent'").replace('OK\n', 'OK (skipped=1)\n')
        with TemporaryDirectory() as temp:
            root = Path(temp)
            linux = root / 'linux'
            shards = [root / f'model-absent-python-{i}' / 'paired' for i in range(1, 4)]
            for suite in ['embeddings', 'model-absent-pre-post', *(d.parent.name for d in shards)]:
                (root / suite).mkdir()
                (root / suite / 'native-exit.json').write_text(json.dumps(dict(
                    commit=sha, run_id='123', run_attempt='2', suite=suite,
                    status='passed', native_exit_code=0)))
            for index, directory in enumerate([linux, *shards]):
                directory.mkdir()
                lane = f'python-{index}' if index else 'linux'
                manifest = [f'{lane} {sha} 123 2']
                for path in inventory:
                    if index and Path(path).name not in {f.name for f in files[index-1::3]}:
                        continue
                    log = Path(path).name + '.log'
                    manifest.append(log + ' 0')
                    (directory / log).write_text(LOG)
                (directory / 'manifest').write_text('\n'.join([*manifest, 'END 0']))
            win, = (d / name for d in shards if (d / name).exists())

            def compare(attempt='123:2'):
                return subprocess.run([sys.executable, script, '--ci', sha, attempt, '123:2',
                                       linux, *shards], capture_output=True, text=True)

            win.write_text(skipped)
            (linux / name).write_text(passed)
            good = compare()
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertNotEqual(compare('123:1').returncode, 0)
            for peer in (skipped, LOG, ''):
                (linux / name).write_text(peer)
                self.assertNotEqual(compare().returncode, 0)
            # Equal inventories are insufficient if both omit the required case.
            win.write_text(LOG)
            (linux / name).write_text(LOG)
            self.assertNotEqual(compare().returncode, 0)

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

    def test_review_requires_exact_platform_case_and_real_peer(self):
        key = ('test_exec_bit.py.log', '__main__.ShebangLineGuardTest.test_store_py_direct_exec_posix',
               'POSIX-only: shebang dispatch does not exist on Windows')
        self.assertIn(key, paired.REVIEWED)
        for name, identity, reason in paired.REVIEWED:
            with self.subTest(identity=identity):
                method = identity.split('.')[-1]
                passed = LOG.replace(ID, identity).replace('test_it (', method + ' (')
                skipped = passed.replace(' ... ok', ' ... skipped ' + repr(reason)).replace(
                    'OK\n', 'OK (skipped=1)\n')
                self.assertFalse(paired.check({name: passed}, {name: skipped}, paired.REVIEWED))
                self.assertTrue(paired.check({name: skipped}, {name: skipped}, paired.REVIEWED))
                self.assertTrue(paired.check({name: passed}, {name: skipped.replace(
                    repr(reason), repr(reason + '!'))}, paired.REVIEWED))
                self.assertNotIn((name, identity + '_new', reason), paired.REVIEWED)
                self.assertNotIn(('other.log', identity, reason), paired.REVIEWED)

    def test_chown_pair_requires_posix_pass_not_privilege_skip(self):
        name = 'test_embedding_worker_runtime_dir.py.log'
        identity = '__main__.RuntimeDirectoryTests.test_posix_wrong_owner_refused'
        passed = LOG.replace(ID, identity).replace('test_it (', 'test_posix_wrong_owner_refused (')
        absent = passed.replace(' ... ok', " ... skipped 'POSIX uid ownership'").replace(
            'OK\n', 'OK (skipped=1)\n')
        unprivileged = absent.replace('POSIX uid ownership', 'requires POSIX chown privilege')
        self.assertFalse(paired.check({name: passed}, {name: absent}, paired.REVIEWED))
        self.assertTrue(paired.check({name: unprivileged}, {name: absent}, paired.REVIEWED))
        self.assertTrue(paired.check({name: passed}, {name: unprivileged}, paired.REVIEWED))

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
                         ('SKIP: unknown', 0), ('SKIPPED [1] why', 0),
                         ('======= 1 skipped =======', 0), ('1 skipped, 4 errors', 0)]:
            with self.subTest(text=text):
                self.assertEqual(subprocess.run(['grep', '-Eq', pattern], input=text+'\n',
                                                text=True).returncode, rc)

    def test_failed_loop_is_diagnostic_only(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / FILE).write_text(LOG)
            sha = 'a' * 40
            (root / 'manifest').write_text(f'python-3 {sha} 123 1\n{FILE} 0\nEND 1\n')
            with self.assertRaises(ValueError):
                paired.read(root, 'python-3', sha, '123:1')
            errors = []
            self.assertEqual(paired.read(root, 'python-3', sha, '123:1', errors=errors),
                             {FILE: LOG})
            self.assertEqual(len(errors), 1)
            self.assertIn('END 1', errors[0])
            with self.assertRaises(ValueError):
                paired.read(root, 'python-3', sha, '123:2', errors=[])

    def test_wrong_shard_rejected_even_if_union_matches(self):
        inventory = ['tests/test_a.py', 'tests/test_b.py', 'tests/test_c.py', 'tests/test_d.py']
        with self.assertRaisesRegex(ValueError, 'wrong shard'):
            paired.verify_shard(1, {'test_b.py.log'}, inventory)
        paired.verify_shard(1, {'test_a.py.log', 'test_d.py.log'}, inventory)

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
