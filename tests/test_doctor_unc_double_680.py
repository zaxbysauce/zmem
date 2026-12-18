"""The os.stat double in test_doctor_path_probes intercepts the share root in
the form production passes (issue #680).

``test_unreachable_network_host_is_unreadable_not_absent`` patches ``os.stat``
with a double keyed on the literal ``str`` root, while production turns
``CLAUDE_CONFIG_DIR`` into a ``Path`` and probes that. On Windows the ``Path``
form of a UNC share root carries a trailing separator, so the key never
matched and the double forwarded the share root to the REAL ``os.stat``. The
verdict then depended on how the live network answers the unreachable host:
WinError 53 on the dev host (a false pass), WinError 64 on the CI runner (the
issue's failure).

The discriminating checks, and the check that pins the case's own controls,
run that very case in-process under a sentinel installed as ``os.stat``
BEFORE the case builds its double (the double reads ``os.stat`` at patch
time, inside the case). A network path that reaches the sentinel is recorded
and answered with a marked error instead of the real stat, so nothing here
touches the network and the verdict is the same on every host. A spy on
``doctor._probe_path`` additionally records what the case probes, so its own
controls cannot be deleted silently. The two remaining checks freeze the
production classification the fix must leave alone.

Windows: the discriminating checks are RED at base, GREEN after the fix.
POSIX: ``Path(r"\\\\host\\share")`` is not a root and carries no trailing
separator, so the fixture's key already matches; the sentinel treats nothing
as a network path there and the file is GREEN at both ends.
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCTOR = REPO_ROOT / "skills" / "memory" / "scripts" / "doctor.py"
sys.path.insert(0, str(DOCTOR.parent))
import doctor  # noqa: E402

import test_doctor_path_probes as probes  # noqa: E402

FIXTURE_CASE = "test_unreachable_network_host_is_unreadable_not_absent"
SHARE_ROOT = r"\\host\share"
# Share paths the fixture's deny set never names: one BENEATH the share root
# (a root-only key repair must not pass) and one elsewhere on the network
# (the guarantee is not a prefix of the root).
UNRECOGNIZED_SHARES = (SHARE_ROOT + r"\other", r"\\host\other-share")
MISSING_SHARE = r"\\host\nosuchshare"
MARKER = "ZMEM680_REAL_STAT_SENTINEL"

_leaked: list[str] = []
_true_stat = os.stat


class RealStatReached(OSError):
    """The sentinel's answer to a network path: names the leak where the
    fixture's own assertion output can show it."""


def _is_network_path(path) -> bool:
    """A UNC path in any form (str, bytes or Path; either separator). POSIX
    has no UNC roots, so nothing is a network path there."""
    if os.name != "nt":
        return False
    try:
        return os.path.normpath(os.fsdecode(os.fspath(path))).startswith("\\\\")
    except TypeError:
        return False


def _describe(path) -> str:
    """The path as production passed it: its type and its exact text (a
    Windows UNC root rendered through ``Path`` keeps a trailing separator)."""
    try:
        return "%s: %s" % (type(path).__name__, os.fsdecode(os.fspath(path)))
    except TypeError:
        return repr(path)


def _leaks() -> str:
    return "; ".join(_leaked)


def _same_path(left, right) -> bool:
    """Path equality folds the forms of one path (trailing separators)."""
    try:
        return Path(left) == Path(right)
    except (TypeError, ValueError):
        return False


def _sentinel_stat(path=".", *args, **kwargs):
    """Installed as ``os.stat`` before the fixture runs, so the fixture's
    double captures it as ``real``. A network path is recorded and refused;
    every other path reaches the true stat unchanged."""
    if not isinstance(path, int) and _is_network_path(path):
        _leaked.append(_describe(path))
        raise RealStatReached("%s: %s" % (MARKER, _describe(path)))
    return _true_stat(path, *args, **kwargs)


class DoctorUncDouble680Test(unittest.TestCase):
    def setUp(self):
        self.assertIs(os.stat, _true_stat)
        _leaked.clear()
        os.stat = _sentinel_stat
        self.addCleanup(self._restore_stat)

    @staticmethod
    def _restore_stat():
        os.stat = _true_stat
        _leaked.clear()

    def _assert_sentinel_live(self):
        """Windows only: the sentinel intercepts the share root in the exact
        form production passes (a ``Path``), so a leak cannot hide behind a
        dead sentinel."""
        if os.name != "nt":
            return
        self.assertIs(os.stat, _sentinel_stat)
        with self.assertRaises(RealStatReached) as caught:
            os.stat(Path(SHARE_ROOT))
        self.assertIn(MARKER, str(caught.exception))
        self.assertEqual(len(_leaked), 1, _leaked)
        _leaked.clear()

    def _run_fixture_case(self):
        """Run the fixture's named case in-process; return its TestResult."""
        self.assertIs(os.stat, _sentinel_stat)
        try:
            case = probes.DoctorPathProbesTest(FIXTURE_CASE)
        except ValueError as exc:
            # A missing case name raises ValueError in TestCase.__init__ before
            # the runner inspects anything; surface it through the same
            # AC_CASE_ERROR diagnostic instead of leaking a raw ValueError.
            self.fail("AC_CASE_ERROR: the fixture case could not be constructed "
                      "(the name %r was not found): %s" % (FIXTURE_CASE, exc))
        suite = unittest.TestSuite([case])
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertIs(os.stat, _sentinel_stat)  # mock.patch restored it
        return result

    def _assert_case_ran(self, result):
        """Fail if the case did not run, was skipped, was an expected failure,
        or raised any error."""
        if result.testsRun != 1:
            self.fail("AC_CASE_NOT_RUN: the fixture case did not run (testsRun=%d)"
                      % result.testsRun)
        if result.skipped:
            self.fail("AC_CASE_SKIPPED: the fixture case was skipped (%s); a skipped "
                      "case witnesses nothing" % (result.skipped[0][1],))
        if result.expectedFailures:
            self.fail("AC_CASE_EXPECTED_FAILURE: the fixture case was marked "
                      "expectedFailure; an expected failure witnesses nothing")
        for _test, trace in result.errors:
            self.fail("AC_CASE_ERROR: the fixture case raised before completing, so a "
                      "leak-free verdict would be vacuous: " + trace)

    @staticmethod
    def _verdict_excerpt(result) -> str:
        for _test, trace in result.failures + result.errors:
            lines = [line for line in trace.strip().splitlines() if line.strip()]
            return lines[-1][:900]
        return "(the case reported no failure)"

    # --- AC1.ii: fail closed -- the share root never reaches the real stat
    def test_share_root_never_reaches_real_stat(self):
        """RED at base, GREEN after the fix.

        Under the fixture's own case, no network path may reach the real
        ``os.stat``: the double must intercept the share root in the form
        production passes (a ``Path``). At base on Windows the root is
        forwarded as ``\\\\host\\share\\`` and recorded here. On POSIX the key
        already matches and nothing is a network path: GREEN at both ends."""
        self._assert_sentinel_live()
        result = self._run_fixture_case()
        self._assert_case_ran(result)
        if _leaked:
            self.fail("AC1_II_LEAK: %d network path(s) reached the real os.stat "
                      "through the fixture's os.stat double (nothing may touch "
                      "the network): %s" % (len(_leaked), _leaks()))
        # A nested assertion failure is recorded in result.failures, not
        # result.errors. If the case failed without leaking, the root-probe
        # point may not have been reached and a leak-free verdict would be
        # vacuous; require the case to have run to completion. (At base the
        # leak fires first, preserving the AC1_II_LEAK diagnostic.)
        if result.failures:
            self.fail("AC_CASE_FAILED: the fixture case recorded a failure without a "
                      "leak, so the leak-free verdict is not trustworthy (the case did "
                      "not run to completion): %s" % self._verdict_excerpt(result))

    # --- AC1.i: the emitted warning carries the injected WinError 53 ------
    def test_unreachable_root_warning_carries_injected_error(self):
        """RED at base, GREEN after the fix.

        Runs the fixture's case under the sentinel and requires it to pass:
        its own assertion that the native-memory warning carries the INJECTED
        WinError 53 holds only if the double intercepted the share root. At
        base the root falls through, the sentinel's marked error replaces the
        injected one, and the case fails. A change that skips the case, marks
        it expectedFailure, or lets a guard raise into it fails here too."""
        self._assert_sentinel_live()
        result = self._run_fixture_case()
        self._assert_case_ran(result)
        if not result.wasSuccessful():
            self.fail("AC1_I_WARNING_NOT_INJECTED: the fixture case did not pass "
                      "under the sentinel, so the emitted warning did not carry "
                      "the injected WinError 53 (leaked: %s): %s"
                      % (_leaks(), self._verdict_excerpt(result)))
        if _leaked:
            self.fail("AC1_I_WARNING_NOT_INJECTED: the case passed yet a network "
                      "path reached the real os.stat: %s" % _leaks())

    # --- AC1.ii, class-wide: an unrecognized share path fails closed too --
    def test_unrecognized_share_path_fails_closed_under_the_double(self):
        """RED at base, GREEN after the fix.

        Keying the root correctly is not enough: while the fixture's double
        is patched, a share path its deny set does NOT name must never reach
        the real ``os.stat`` either (refused, not forwarded), whether it lies
        beneath the root (``\\\\host\\share\\other``) or elsewhere on the
        network (``\\\\host\\other-share``). The production check the fixture
        calls is wrapped so that, under the double, a ``Path`` to each is
        stat'd before the real check runs. If a future edit stops the fixture
        calling that check under its double, this fails with
        AC1_II_PROBE_NOT_RUN rather than passing vacuously."""
        self._assert_sentinel_live()
        seen = {}
        real_check = doctor._check_claude_native_memory

        def probing_check(home):
            # Inside the fixture's `with mock.patch("os.stat", ...)`.
            seen["double_active"] = os.stat is not _sentinel_stat
            for share in UNRECOGNIZED_SHARES:
                try:
                    os.stat(Path(share))
                    seen[share] = "returned a stat result"
                except Exception as exc:  # recorded; never propagated
                    seen[share] = "%s: %s" % (type(exc).__name__, exc)
            return real_check(home)

        with mock.patch.object(doctor, "_check_claude_native_memory", probing_check):
            result = self._run_fixture_case()
        self._assert_case_ran(result)
        if not seen.get("double_active") or any(s not in seen for s in UNRECOGNIZED_SHARES):
            self.fail("AC1_II_PROBE_NOT_RUN: the fixture case no longer calls "
                      "doctor._check_claude_native_memory under its os.stat "
                      "double, so the unrecognized-share probes never executed "
                      "(seen=%r)" % seen)
        if _leaked:
            outcomes = "; ".join("%s -> %s" % (s, seen[s]) for s in UNRECOGNIZED_SHARES)
            self.fail("AC1_II_UNRECOGNIZED_LEAK: a share path the deny set does "
                      "not name reached the real os.stat through the fixture's "
                      "double (probe outcomes: %s): %s" % (outcomes, _leaks()))

    # --- AC2 (preserving): the fixture still runs its own controls -------
    def test_fixture_still_runs_its_child_and_missing_share_controls(self):
        """GREEN at base and after the fix (preserving).

        The fix must keep the case's controls: ``_probe_path`` on the child
        ``\\\\host\\share\\x`` and on the root itself (both unreadable), and on
        ``\\\\host\\nosuchshare`` under WinError 67 (absent). A spy on
        ``doctor._probe_path`` records what the case actually probes, so
        deleting a control is RED without pinning the source's shape. The
        child and root controls must run every time; the WinError 67 control
        is required whenever the case runs to completion (at base the case
        aborts at its injected-error assertion, before that control)."""
        probed = []
        real_probe = doctor._probe_path

        def spying_probe(path, *args, **kwargs):
            try:
                verdict = real_probe(path, *args, **kwargs)
            except Exception as exc:
                probed.append((str(path), "raised %s" % type(exc).__name__))
                raise
            probed.append((str(path), verdict))
            return verdict

        with mock.patch.object(doctor, "_probe_path", spying_probe):
            result = self._run_fixture_case()
        self._assert_case_ran(result)

        def verdicts(target):
            return [verdict for path, verdict in probed if _same_path(path, target)]

        states = {target: [v[0] if isinstance(v, tuple) else v for v in verdicts(target)]
                  for target in (SHARE_ROOT + "\\x", SHARE_ROOT)}
        if not states[SHARE_ROOT + "\\x"]:
            self.fail("AC2_CHILD_CONTROL_MISSING: the case no longer probes %s"
                      % (SHARE_ROOT + "\\x"))
        if not states[SHARE_ROOT]:
            self.fail("AC2_ROOT_PROBE_MISSING: the case no longer probes the share root")
        for target in (SHARE_ROOT + "\\x", SHARE_ROOT):
            if any(verdict != "unreadable" for verdict in states[target]):
                self.fail("AC2_CONTROL_NOT_UNREADABLE: _probe_path on %s gave %r"
                          % (target, states[target]))
        if result.wasSuccessful():
            if not verdicts(MISSING_SHARE):
                self.fail("AC2_MISSING_SHARE_CONTROL_MISSING: the completed case never "
                          "probed %s" % MISSING_SHARE)
            if verdicts(MISSING_SHARE) != [("absent", None, False)]:
                self.fail("AC2_MISSING_SHARE_CONTROL_NOT_ABSENT: _probe_path on %s gave %r"
                          % (MISSING_SHARE, verdicts(MISSING_SHARE)))

    # --- AC2 (preserving): the missing-share control ---------------------
    def test_winerror_67_missing_share_is_still_absent(self):
        """GREEN at base and after the fix (preserving).

        An unknown share (WinError 67) is still absent through
        ``doctor._probe_path``: the fix must not turn every network error
        into "unreadable"."""
        missing = FileNotFoundError(2, "The network name cannot be found")
        missing.winerror = 67
        with mock.patch("os.stat", side_effect=missing):
            self.assertEqual(doctor._probe_path(r"\\host\nosuchshare"),
                             ("absent", None, False))

    # --- AC3 (preserving): production classification is unchanged ---------
    def test_winerror_53_unreachable_host_is_still_unreadable(self):
        """GREEN at base and after the fix (preserving).

        Production still classifies an unreachable host (WinError 53) as
        unreadable, never absent, carrying the injected error's text: the fix
        lives in the fixture, not in ``_probe_path``."""
        error = FileNotFoundError(2, "The network path was not found")
        error.winerror = 53
        with mock.patch("os.stat", side_effect=error):
            self.assertEqual(doctor._probe_path(Path(SHARE_ROOT)),
                             ("unreadable", "FileNotFoundError: " + str(error), False))


def _suite(names):
    main = sys.modules[__name__]
    if names:
        suite = unittest.TestSuite()
        for name in names:  # Class.method, resolved against this module
            class_name, _, method = name.rpartition(".")
            suite.addTest(getattr(main, class_name)(method))
        return suite
    suite = unittest.TestSuite()
    for name, obj in sorted(globals().items()):
        if (isinstance(obj, type) and issubclass(obj, unittest.TestCase)
                and obj.__module__ == __name__):
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(obj))
    return suite


if __name__ == "__main__":
    # No arguments: every check. `Class.method` arguments: those checks only.
    outcome = unittest.TextTestRunner(verbosity=2).run(_suite(sys.argv[1:]))
    sys.exit(0 if outcome.wasSuccessful() else 1)
