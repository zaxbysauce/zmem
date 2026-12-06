"""Regression checks for deterministic UTC expiry fixtures."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from _future_expiry import future_timestamp


class FutureTimestampTest(unittest.TestCase):
    def test_normalizes_offset_aware_input_to_utc(self):
        result = future_timestamp(
            relative_to="2026-06-01T08:00:00+08:00",
            days=1,
        )

        self.assertEqual(result, "2026-06-02T00:00:00Z")
        self.assertEqual(
            datetime.fromisoformat(result.replace("Z", "+00:00")).utcoffset(),
            timedelta(0),
        )

    def test_rejects_naive_datetime(self):
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            future_timestamp(relative_to=datetime(2026, 6, 1))

    def test_accepts_utc_datetime(self):
        result = future_timestamp(
            relative_to=datetime(2026, 6, 1, tzinfo=timezone.utc), days=1
        )

        self.assertEqual(result, "2026-06-02T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
