"""Regression coverage for automatic capture-subject identities."""

from __future__ import annotations

import _store_guard  # noqa: F401

import sys
import unittest
from pathlib import Path


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from storelib import subject, write  # noqa: E402


class CaptureIdentityEdgeTests(unittest.TestCase):
    def test_alias_mentions_and_sentence_endings_share_one_identity(self) -> None:
        tags = subject.derive_capture_identity("", "PR #544 matches pull request no. 544.")
        self.assertEqual(subject.identities(tags), {"captured-pr-544"})

    def test_reduced_projection_still_respects_explicit_subjects(self) -> None:
        row = {"id": "legacy", "tags": "task:one", "type": "fact"}
        self.assertEqual(write._subject_admit([(row, 0.99)], "task:two", "fact", emit=False), [])

    def test_alias_hash_and_strict_value_boundaries(self) -> None:
        self.assertEqual(
            subject.identities(subject.derive_capture_identity("", "PR #544 is queued.")),
            frozenset({"captured-pr-544"}),
        )
        self.assertEqual(
            subject.identities(subject.derive_capture_identity("", "Pull request #544 is queued.")),
            frozenset({"captured-pr-544"}),
        )
        for prose in (
            "The file report needs review.",
            "The project needs an owner.",
            "Station 1101-extra-token-is-too-long-because-it-keeps-going-"
            "012345678901234567890123456789012345678901234567890123456789",
        ):
            self.assertEqual(subject.derive_capture_identity("ops; review", prose), "ops; review")

    def test_operator_task_captured_prefix_is_never_rewritten(self) -> None:
        tags = "ops; task:captured-station-1101, review"
        self.assertEqual(
            subject.derive_capture_identity(tags, "Station 1102 needs calibration."),
            tags,
        )

    def test_update_replaces_only_reserved_automatic_metadata(self) -> None:
        prior = "ops, zmem:captured:captured-station-1101, review"
        updated = subject.derive_capture_identity(prior, "Station 1102 needs calibration.")
        self.assertEqual(
            subject.identities(updated), frozenset({"captured-station-1102"})
        )
        self.assertNotIn("captured-station-1101", updated)

    def test_legacy_untagged_candidate_uses_stored_content_without_mutation(self) -> None:
        legacy = {
            "id": "legacy-1101",
            "content": "Station 1101 calibration value is 8341 millivolts.",
            "tags": "calibration",
            "type": "fact",
        }
        incoming = subject.derive_capture_identity(
            "calibration", "Station 1102 calibration value is 8341 millivolts."
        )
        self.assertEqual(write._subject_admit([(legacy, 0.99)], incoming, "fact", emit=False), [])
        self.assertEqual(legacy["tags"], "calibration")

    def test_generic_candidate_retains_inherited_automatic_identity(self) -> None:
        keeper = {
            "id": "inherited-1101",
            "content": "The calibration note was merged into this summary.",
            "tags": "ops,zmem:captured:captured-station-1101",
            "type": "fact",
        }
        incoming = subject.derive_capture_identity(
            "ops", "Station 1102 calibration value is 8341 millivolts.",
        )
        self.assertEqual(
            write._subject_admit([(keeper, 0.99)], incoming, "fact", emit=False),
            [],
        )
        self.assertIn("zmem:captured:captured-station-1101", keeper["tags"])

    def test_two_lessons_keep_automatic_capture_carve_out(self) -> None:
        first_tags = "zmem:captured:captured-station-1101"
        second_tags = "zmem:captured:captured-station-1102"
        self.assertFalse(subject.automatic_capture_conflict(
            first_tags, "lesson", "Station 1101 calibration value is 8341 millivolts.",
            second_tags, "lesson", "Station 1102 calibration value is 8354 millivolts.",
        ))
        self.assertFalse(subject.maintenance_capture_conflict(
            first_tags, "lesson", "A generic keeper summary.",
            "", "lesson", "Unlabelled lesson summary.",
        ))

    def test_legacy_same_subject_and_lessons_remain_admissible(self) -> None:
        legacy = {
            "id": "legacy-1101",
            "content": "Station 1101 calibration value is 8341 millivolts.",
            "tags": "calibration",
            "type": "fact",
        }
        same = subject.derive_capture_identity("", legacy["content"])
        self.assertEqual(len(write._subject_admit([(legacy, 0.99)], same, "fact", emit=False)), 1)
        self.assertEqual(len(write._subject_admit([(legacy, 0.99)], same, "lesson", emit=False)), 1)


    def test_same_automatic_subject_conflicting_measurement_is_preserved(self) -> None:
        legacy = {
            "id": "legacy-1101",
            "content": "Station 1101 calibration value is 8341 millivolts.",
            "tags": "calibration",
            "type": "fact",
        }
        incoming_content = "Station 1101 calibration value is 8354 mV."
        incoming_tags = subject.derive_capture_identity("calibration", incoming_content)
        admitted = write._subject_admit(
            [(legacy, 0.99)], incoming_tags, "fact", emit=False,
            content=incoming_content,
        )
        self.assertEqual(admitted, [])
        self.assertEqual(legacy["tags"], "calibration")

    def test_equivalent_or_ambiguous_measurements_do_not_veto(self) -> None:
        equivalent = {
            "id": "equivalent-1101",
            "content": "Station 1101 calibration value is 8.341 V.",
            "tags": "calibration",
            "type": "fact",
        }
        incoming_content = "Station 1101 calibration value is 8341 millivolts."
        incoming_tags = subject.derive_capture_identity("", incoming_content)
        self.assertEqual(
            len(write._subject_admit(
                [(equivalent, 0.99)], incoming_tags, "fact", emit=False,
                content=incoming_content,
            )),
            1,
        )
        ambiguous = dict(equivalent)
        ambiguous["content"] = (
            "Station 1101 calibration value is 8341 millivolts at 2 amperes."
        )
        self.assertEqual(
            len(write._subject_admit(
                [(ambiguous, 0.99)], incoming_tags, "fact", emit=False,
                content=incoming_content,
            )),
            1,
        )

    def test_lessons_keep_the_existing_exception_for_conflicting_measurements(self) -> None:
        legacy = {
            "id": "lesson-1101",
            "content": "Station 1101 calibration value is 8341 millivolts.",
            "tags": "calibration",
            "type": "lesson",
        }
        incoming_content = "Station 1101 calibration value is 8354 mV."
        incoming_tags = subject.derive_capture_identity("", incoming_content)
        self.assertEqual(
            len(write._subject_admit(
                [(legacy, 0.99)], incoming_tags, "lesson", emit=False,
                content=incoming_content,
            )),
            1,
        )


if __name__ == "__main__":
    unittest.main()
