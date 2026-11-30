"""Focused contract tests for structured capture identities."""

from __future__ import annotations

import _store_guard  # noqa: F401

import sys
import unittest
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from storelib import subject  # noqa: E402
from storelib.write import apply_capture_policy  # noqa: E402


class CaptureIdentityTests(unittest.TestCase):
    def test_labelled_station_identifiers_remain_distinct(self) -> None:
        first = subject.derive_capture_identity(
            "calibration,shift",
            "The reference calibration value for observatory station 1101 is 8341 millivolts.",
        )
        second = subject.derive_capture_identity(
            "calibration,shift",
            "The reference calibration value for observatory station 1102 is 8354 millivolts.",
        )
        self.assertEqual(subject.identities(first), {"captured-station-1101"})
        self.assertEqual(subject.identities(second), {"captured-station-1102"})
        self.assertTrue(subject.incompatible(first, "fact", second, "fact"))

    def test_same_labelled_identifier_is_stable_for_real_duplicates(self) -> None:
        content = "Station 1101 requires a lilac calibration reference."
        first = subject.derive_capture_identity("", content)
        second = subject.derive_capture_identity("", content)
        self.assertEqual(first, second)
        self.assertFalse(subject.incompatible(first, "fact", second, "fact"))

    def test_explicit_task_identity_is_authoritative(self) -> None:
        tags = subject.derive_capture_identity(
            "task:operator-request-9,calibration",
            "Station 1101 requires a lilac calibration reference.",
        )
        self.assertEqual(tags, "task:operator-request-9,calibration")

    def test_bare_values_and_multiple_subjects_do_not_infer_identity(self) -> None:
        self.assertEqual(subject.derive_capture_identity("calibration", "Use 8341 millivolts."), "calibration")
        self.assertEqual(
            subject.derive_capture_identity("calibration", "Station 1101 hands off to station 1102."),
            "calibration",
        )

    def test_shared_capture_policy_carries_inferred_identity(self) -> None:
        content, source_ref, tags, warnings = apply_capture_policy(
            content="The station 1101 calibration value is 8341 millivolts.",
            source_ref="session:operator-capture",
            tags="calibration",
            capture_mode="auto",
        )
        self.assertEqual(content, "The station 1101 calibration value is 8341 millivolts.")
        self.assertEqual(source_ref, "session:operator-capture")
        self.assertEqual(warnings[0]["type"], "source_ref_allowlisted")
        self.assertEqual(subject.identities(tags), {"captured-station-1101"})


if __name__ == "__main__":
    unittest.main()
