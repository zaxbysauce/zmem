"""Blank input is refused by store writers and queued operation handling."""

import _store_guard  # noqa: F401
from contextlib import closing
from unittest import TestCase, main, mock
from uuid import uuid4

import test_applied_ops_idempotency as fixture


class BlankWriteStorePathsTest(TestCase):
    def setUp(self):
        fixture.setUpModule()
        self.addCleanup(fixture.tearDownModule)

    def test_direct_add_and_update_refuse_without_mutation(self):
        driver = fixture.AppliedOpsReplayIdempotencyTest()
        writer = fixture.ops.writelib
        with closing(driver._connect()) as conn:
            with self.assertRaisesRegex(ValueError, "content is empty"):
                writer.add_memory(conn, namespace="user:global", type_="fact",
                                  content="\u200b ")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 0)

            mid = writer.add_memory(conn, namespace="user:global", type_="fact",
                                    content="original live text")
            with self.assertRaisesRegex(ValueError, "content is empty"):
                writer.update_memory(conn, mid=mid, content=" \ufeff")
            self.assertFalse(conn.in_transaction)
            self.assertEqual([tuple(row) for row in conn.execute(
                "SELECT content, superseded_at FROM memory"
            )], [("original live text", None)])

    def test_authoritative_update_guard_rolls_back_if_effective_content_is_blank(self):
        driver = fixture.AppliedOpsReplayIdempotencyTest()
        writer = fixture.ops.writelib
        original_policy = writer.apply_capture_policy
        with closing(driver._connect()) as conn:
            mid = writer.add_memory(conn, namespace="user:global", type_="fact",
                                    content="original live text")

            def policy_with_locked_blank(**kwargs):
                content, source, tags, warnings = original_policy(**kwargs)
                return ("\u200b" if conn.in_transaction else content, source, tags, warnings)

            with mock.patch.object(writer, "apply_capture_policy",
                                   side_effect=policy_with_locked_blank) as policy:
                with self.assertRaisesRegex(ValueError, "content is empty"):
                    writer.update_memory(conn, mid=mid, content="ordinary replacement")
                self.assertEqual(policy.call_count, 2)
            self.assertFalse(conn.in_transaction)
            self.assertEqual([tuple(row) for row in conn.execute(
                "SELECT content, superseded_at FROM memory"
            )], [("original live text", None)])

    def test_queued_blank_does_not_fold_onto_legacy_row(self):
        driver = fixture.AppliedOpsReplayIdempotencyTest()
        writer = fixture.ops.writelib
        with closing(driver._connect()) as conn:
            mid = writer.add_memory(conn, namespace="user:global", type_="fact",
                                    content="legacy row seeded before blank admission")
            for content in ("   ", " \u200b"):
                with self.subTest(content=content):
                    conn.execute("UPDATE memory SET content = ?, content_norm = '' WHERE id = ?",
                                 (content, mid))
                    conn.commit()
                    for kind in ("add", "capture", "update"):
                        result = driver._apply(conn, {
                            "op_id": uuid4().hex, "op": kind,
                            "args": {"namespace": "user:global", "id": mid, "content": content},
                        })["receipts"][0]
                        self.assertEqual((result["status"], result["error"]),
                                         ("rejected", "bad_op"), result)
                    self.assertEqual([tuple(row) for row in conn.execute(
                        "SELECT content, superseded_at FROM memory"
                    )], [(content, None)])


if __name__ == "__main__":
    main(verbosity=2)
