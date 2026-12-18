"""The fail-closed ``os.stat`` double in test_doctor_path_probes (issue #680) classifies every input form correctly.

``_Unreachable`` is the fixture helper that replaced a closure keyed on the literal ``str`` share root:
denied paths raise the injected error; on Windows any other network (UNC) path fails closed with
``AssertionError`` instead of reaching the real ``os.stat``; integer file descriptors and local paths pass
through to the real stat. The frozen acceptance check (``test_doctor_unc_double_680.py``) proves the share
root is intercepted, and its ``probing_check`` wrapper stats unrecognized network paths around the
production check (a seam outside the fixture's own case, where every probe made under the
``_Unreachable`` double is a denied path - the case's missing-share control uses a different stat
patch) - so an overbroad guard that raised for LOCAL paths would not turn that check red. This file
exercises the helper
directly: an overbroad guard (raise for every path), a deny set that no longer folds the
``bytes``/``Path`` forms of the root, or a guard that lets an unrecognized network path through each turn
a named case red.

Platform contract (verified read-only with ``PurePosixPath``; see the plan-critic recheck PC-4/PC-5):
- Denial of the EXACT root forms (``str``, ``Path``, ``bytes``) is platform-independent: deny-set membership
  is ``Path`` equality on the decoded text, and those three forms decode to the same text everywhere.
- Folding of case, forward slashes and a trailing backslash is a WINDOWS ``Path`` property only. On POSIX a
  backslash is an ordinary filename character, so ``ROOT + "\\\\"`` is a distinct CONTROLLED RELATIVE name
  that misses the deny set, bypasses the Windows-only guard and reaches the real ``os.stat`` (native
  ``FileNotFoundError`` without ``winerror``). The forward-slash spelling ``//host/share`` is ABSOLUTE on
  POSIX, so it is probed on Windows only - this test never stats an ambient absolute path.
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tests"))
from test_doctor_path_probes import _Unreachable  # noqa: E402

ROOT = r"\\host\share"
WINDOWS = os.name == "nt"


def _injected() -> FileNotFoundError:
    error = FileNotFoundError(2, "The network path was not found")
    error.winerror = 53
    return error


class UnreachableDoubleEdgesTest(unittest.TestCase):
    def _double(self, *targets):
        return _Unreachable(_injected(), *targets)

    def _assert_injected(self, double, probe):
        with self.assertRaises(FileNotFoundError) as caught:
            double(probe)
        self.assertEqual(getattr(caught.exception, "winerror", None), 53)

    def _assert_reaches_real_stat(self, double, probe):
        """POSIX: a controlled RELATIVE name that is not denied reaches the real os.stat and fails natively
        (no such relative file exists in the checkout), carrying no injected winerror."""
        self.assertFalse(os.path.isabs(os.fsdecode(os.fspath(probe))), "probe must stay relative on POSIX")
        with self.assertRaises(FileNotFoundError) as caught:
            double(probe)
        self.assertIsNone(getattr(caught.exception, "winerror", None))

    def test_integer_fd_passes_through_to_the_real_stat(self):
        """RED if the helper decodes before handling fds (os.fspath(int) raises TypeError)."""
        with tempfile.TemporaryDirectory(prefix="zmem-680-edges-") as tmp:
            local = Path(tmp) / "scratch.txt"
            local.write_text("edges", encoding="utf-8")
            fd = os.open(local, os.O_RDONLY)
            try:
                st = self._double(ROOT)(fd)
            finally:
                os.close(fd)
            self.assertEqual(st.st_size, 5)

    def test_local_paths_pass_through_to_the_real_stat(self):
        """RED under an overbroad guard that raises for local paths (str, Path and bytes forms)."""
        with tempfile.TemporaryDirectory(prefix="zmem-680-edges-") as tmp:
            local = Path(tmp) / "scratch.txt"
            if WINDOWS and os.path.normpath(str(Path(tmp))).startswith("\\\\"):
                self.skipTest("tempfile returned a UNC path; the local pass-through "
                              "case needs a local scratch directory")
            local.write_text("edges", encoding="utf-8")
            double = self._double(ROOT)
            self.assertEqual(double(str(local)).st_size, 5)
            self.assertEqual(double(local).st_size, 5)
            self.assertEqual(double(os.fsencode(local)).st_size, 5)

    def test_exact_root_forms_raise_the_injected_error_on_every_platform(self):
        """RED if deny-set membership no longer folds the exact str/Path/bytes forms of the root."""
        double = self._double(ROOT)
        for probe in (ROOT, Path(ROOT), os.fsencode(ROOT)):
            with self.subTest(probe=probe):
                self._assert_injected(double, probe)

    def test_trailing_separator_form(self):
        """Windows: ``Path`` equality folds the UNC root's trailing backslash, so the form is denied
        (the original #680 mismatch). POSIX: a backslash is an ordinary character, so the form is a
        distinct controlled relative name that reaches the real stat."""
        double = self._double(ROOT)
        if WINDOWS:
            self._assert_injected(double, ROOT + "\\")
        else:
            self._assert_reaches_real_stat(double, ROOT + "\\")

    def test_case_variant_form(self):
        """Windows: ``Path`` equality folds case, so ``\\\\HOST\\Share`` is denied. POSIX: a distinct
        controlled relative name that reaches the real stat."""
        double = self._double(ROOT)
        if WINDOWS:
            self._assert_injected(double, r"\\HOST\Share")
        else:
            self._assert_reaches_real_stat(double, r"\\HOST\Share")

    @unittest.skipUnless(WINDOWS, "the forward-slash UNC spelling is absolute on POSIX; probed on Windows only")
    def test_forward_slash_form_folds_on_windows(self):
        """Windows: ``Path`` equality folds separators, so ``//host/share`` (str and Path) is denied."""
        double = self._double(ROOT)
        for probe in ("//host/share", Path("//host/share")):
            with self.subTest(probe=probe):
                self._assert_injected(double, probe)

    def test_unrecognized_network_path(self):
        """Windows: an unrecognized UNC path raises AssertionError and never reaches the real stat
        (RED if the guard forwards it). POSIX: the same backslash spellings are controlled relative
        names that reach the real stat and fail natively (no injected winerror)."""
        double = self._double(ROOT)
        for probe in (ROOT + r"\other", r"\\host\other-share", os.fsencode(r"\\host\other-share")):
            with self.subTest(probe=probe):
                if WINDOWS:
                    with self.assertRaises(AssertionError) as caught:
                        double(probe)
                    self.assertIn("real os.stat", str(caught.exception))
                else:
                    self._assert_reaches_real_stat(double, probe)

    def test_denied_child_stays_distinct_from_the_root(self):
        """Denying the child ``root\\x`` must not deny the root itself, and vice versa."""
        child = self._double(ROOT + "\\x")
        self._assert_injected(child, ROOT + "\\x")
        root = self._double(ROOT)
        self._assert_injected(root, ROOT)
        if WINDOWS:
            with self.assertRaises(AssertionError):
                child(ROOT)
            with self.assertRaises(AssertionError):
                root(ROOT + "\\x")
        else:
            # POSIX: the non-denied side is a controlled relative name that
            # reaches the real stat and fails natively (no injected winerror).
            self._assert_reaches_real_stat(child, ROOT)
            self._assert_reaches_real_stat(root, ROOT + "\\x")


if __name__ == "__main__":
    unittest.main(verbosity=2)
