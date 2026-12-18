"""The fail-closed ``os.stat`` double in test_doctor_path_probes (issue #680) classifies every input form correctly.

``_Unreachable`` is the fixture helper that replaced a closure keyed on the literal ``str`` share root:
denied paths raise the injected error; on Windows any other network (UNC) path fails closed with
``AssertionError`` instead of reaching the real ``os.stat``; integer file descriptors and local paths pass
through to the real stat. The frozen acceptance check (``test_doctor_unc_double_680.py``) proves the share
root is intercepted and that unrecognized network paths fail closed *inside the fixture's own case*, where
every probe is a denied path - so an overbroad guard that raised for LOCAL paths would not turn that check
red. This file exercises the helper directly: an overbroad guard (raise for every path), a deny set that
no longer folds the ``Path``/``bytes``/case/slash forms of the root, or a guard that lets an unrecognized
network path through each turn a named case red. On POSIX the UNC literals are ordinary relative paths:
denial still applies to the exact root (deny-set membership is platform-independent), the fold cases and
the fail-closed guard are Windows properties, and the POSIX expectations below state what happens there.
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
        """RED under an overbroad guard that raises for local paths (str and Path forms)."""
        with tempfile.TemporaryDirectory(prefix="zmem-680-edges-") as tmp:
            local = Path(tmp) / "scratch.txt"
            local.write_text("edges", encoding="utf-8")
            double = self._double(ROOT)
            self.assertEqual(double(str(local)).st_size, 5)
            self.assertEqual(double(local).st_size, 5)
            self.assertEqual(double(os.fsencode(local)).st_size, 5)

    def test_bytes_and_path_forms_of_the_root_raise_the_injected_error(self):
        """RED if deny-set membership no longer folds the bytes/Path forms of the root."""
        double = self._double(ROOT)
        for probe in (ROOT, Path(ROOT), os.fsencode(ROOT), ROOT + "\\"):
            with self.subTest(probe=probe):
                with self.assertRaises(FileNotFoundError) as caught:
                    double(probe)
                self.assertEqual(getattr(caught.exception, "winerror", None), 53)

    def test_case_and_slash_variants_of_the_root(self):
        """Windows: ``Path`` equality folds case and separators, so the variants are denied.
        POSIX: the variants are distinct relative paths and reach the real stat."""
        double = self._double(ROOT)
        for probe in (r"\\HOST\Share", "//host/share", Path("//host/share")):
            with self.subTest(probe=probe):
                if WINDOWS:
                    with self.assertRaises(FileNotFoundError):
                        double(probe)
                else:
                    with self.assertRaises(FileNotFoundError) as caught:
                        double(probe)
                    self.assertIsNone(getattr(caught.exception, "winerror", None),
                                     "a POSIX relative path must reach the real stat, not the injected error")

    def test_unrecognized_network_path_fails_closed_on_windows(self):
        """Windows: an unrecognized UNC path raises AssertionError and never reaches the real stat
        (RED if the guard forwards it). POSIX: it is a relative path and reaches the real stat."""
        double = self._double(ROOT)
        for probe in (ROOT + r"\other", r"\\host\other-share", os.fsencode(r"\\host\other-share")):
            with self.subTest(probe=probe):
                if WINDOWS:
                    with self.assertRaises(AssertionError) as caught:
                        double(probe)
                    self.assertIn("real os.stat", str(caught.exception))
                else:
                    with self.assertRaises(FileNotFoundError):
                        double(probe)

    def test_denied_child_stays_distinct_from_the_root(self):
        """Denying the child ``root\\x`` must not deny the root itself, and vice versa."""
        child = self._double(ROOT + "\\x")
        with self.assertRaises(FileNotFoundError):
            child(ROOT + "\\x")
        if WINDOWS:
            with self.assertRaises(AssertionError):
                child(ROOT)
        root = self._double(ROOT)
        with self.assertRaises(FileNotFoundError):
            root(ROOT)
        if WINDOWS:
            with self.assertRaises(AssertionError):
                root(ROOT + "\\x")


if __name__ == "__main__":
    unittest.main(verbosity=2)
