#!/usr/bin/env python
"""Staged reembed must not lock writers during inference or apply stale work."""
import os
import sqlite3
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _store_guard  # noqa: F401
import test_reembed as fixtures


class StagedReembedTests(fixtures.ReembedBase):
    def fingerprint(self):
        rows = [tuple(row) for row in self._conn.execute(
            "SELECT id,content,embedding,embedding_model,embedded_at "
            "FROM memory ORDER BY id")]
        meta = [tuple(row) for row in self._conn.execute("SELECT key,value FROM meta ORDER BY key")]
        ddl = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='memory_vec'").fetchone()
        vectors = []
        if ddl:
            vectors = [tuple(row) for row in self._conn.execute(
                "SELECT rowid,memory_id,embedding FROM memory_vec ORDER BY rowid")]
        return rows, meta, tuple(ddl) if ddl else None, vectors

    @unittest.skipUnless(fixtures._sqlite_vec_available(), "requires sqlite-vec to seed existing vec0 table")
    def test_flagless_backfill_degrades_when_existing_vec0_module_is_unavailable(self):
        self.seed(1)
        self.patch_stub(dim=384)
        self.assertEqual(self.R.reembed_embeddings(self._conn), 0)
        before = self._conn.execute("SELECT COUNT(*) FROM memory_vec").fetchone()[0]
        self.assertEqual(before, 1)
        self._conn.execute("UPDATE memory SET embedding=NULL WHERE id='row0'")
        self._conn.commit()
        self._conn.close()

        # A plain SQLite connection can read the retained virtual-table DDL
        # but cannot query it because sqlite-vec is not registered.
        self._conn = sqlite3.connect(str(self.store_path))
        self.assertEqual(self.R.reembed_embeddings(self._conn), 0)
        self._conn.close()
        self._conn = self.S.connect()
        self.S._prepare_store(self._conn)
        self.assertIsNotNone(self._conn.execute(
            "SELECT embedding FROM memory WHERE id='row0'"
        ).fetchone()[0])
        self.assertEqual(self._conn.execute(
            "SELECT COUNT(*) FROM memory_vec"
        ).fetchone()[0], before, "extension absence must not mutate vec0 rows")

    def test_concurrent_writer_commits_during_inference_and_invalidates_snapshot(self):
        for rebuild_all in (False, True):
            with self.subTest(rebuild_all=rebuild_all):
                self._conn.execute("DELETE FROM memory")
                self._conn.commit()
                self.seed(2)
                stub = self.patch_stub(dim=384)
                original = stub.embed_text
                writer_result = []

                def embedding_with_writer(text):
                    if not writer_result:
                        other = sqlite3.connect(str(self.store_path), timeout=0.2)
                        try:
                            other.execute("UPDATE memory SET content=? WHERE id='row0'",
                                          ("concurrent edit",))
                            other.commit()
                        finally:
                            other.close()
                        writer_result.append(self.fingerprint())
                    return original(text)

                stub.embed_text = embedding_with_writer
                rc = self.R.reembed_embeddings(self._conn, rebuild_all=rebuild_all)
                self.assertEqual(rc, 1)
                self.assertEqual(len(writer_result), 1)
                self.assertEqual(self.fingerprint(), writer_result[0])

    def test_apply_error_rolls_back_all_mutations(self):
        for rebuild_all in (False, True):
            with self.subTest(rebuild_all=rebuild_all):
                self._conn.execute("DELETE FROM memory")
                self._conn.commit()
                self.seed(2)
                self.patch_stub(dim=384)
                self._conn.execute(
                    "CREATE TRIGGER fail_reembed BEFORE UPDATE OF embedding ON memory "
                    "WHEN NEW.id='row1' BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
                self._conn.commit()
                before = self.fingerprint()
                try:
                    rc = self.R.reembed_embeddings(self._conn, rebuild_all=rebuild_all)
                    self.assertEqual(rc, 1)
                    self.assertEqual(self.fingerprint(), before)
                finally:
                    self._conn.execute("DROP TRIGGER fail_reembed")
                    self._conn.commit()

    def test_embed_failure_preserves_backfill_as_well_as_rebuild(self):
        for rebuild_all in (False, True):
            with self.subTest(rebuild_all=rebuild_all):
                self._conn.execute("DELETE FROM memory")
                self._conn.commit()
                self.seed(2)
                self.patch_stub(dim=384, fail_after=1)
                before = self.fingerprint()
                self.assertEqual(self.R.reembed_embeddings(
                    self._conn, rebuild_all=rebuild_all), 1)
                self.assertEqual(self.fingerprint(), before)

    @unittest.skipUnless(fixtures._sqlite_vec_available(), "requires sqlite-vec")
    def test_apply_error_after_dimension_swap_restores_previous_table(self):
        self.seed(2)
        self.patch_stub(dim=384)
        self.assertEqual(self.R.reembed_embeddings(self._conn, rebuild_all=True), 0)
        self._conn.execute(
            "CREATE TRIGGER fail_after_swap BEFORE UPDATE OF embedding ON memory "
            "BEGIN SELECT RAISE(ABORT, 'injected after swap'); END"
        )
        self._conn.commit()
        before = self.fingerprint()
        ddl = []
        self._conn.set_trace_callback(
            lambda sql: ddl.append(sql) if sql.startswith("DROP TABLE memory_vec") else None
        )
        try:
            result = self.R.reembed_embeddings(
                self._conn, rebuild_all=True, profile="fake", confirm=True,
            )
        finally:
            self._conn.set_trace_callback(None)
        self.assertEqual(result, 1)
        self.assertEqual(ddl, ["DROP TABLE memory_vec"])
        self.assertEqual(self.fingerprint(), before)

    def test_real_profile_readiness_and_inference_hold_shared_lease_outside_sql(self):
        self.seed(2)
        stub = self.patch_stub(dim=384)
        holds = []
        embed = stub.embed_text
        test = self

        class Lease:
            def __enter__(self):
                test.assertFalse(test._conn.in_transaction)
                test.assertFalse(holds)
                holds.append(True)

            def __exit__(self, *_exc):
                holds.pop()

        def embed_checked(text):
            self.assertEqual(holds, [True])
            return embed(text)

        def available_checked(**_):
            self.assertEqual(holds, [True])
            return True

        stub.embed_text = embed_checked
        stub.is_available = available_checked
        with patch.object(self.R, "_LocalInferenceLease", Lease):
            self.assertEqual(self.R.reembed_embeddings(self._conn, rebuild_all=True), 0)
        self.assertFalse(holds)

    def test_staging_file_is_private_and_removed(self):
        import stat
        import embedding_runtime_dir as runtime

        self.seed(1)
        stub = self.patch_stub(dim=384)
        original = stub.embed_text
        observed = []
        directory_class = runtime.RuntimeDirectory
        test = self

        class RecordingDirectory(directory_class):
            def __enter__(self):
                result = super().__enter__()
                observed.append(self)
                return result

        def inspect_stage(text):
            directory = observed[0]
            database = directory.path / "stage.sqlite"
            test.assertTrue(database.is_file())
            if os.name == "nt":
                impl = directory._impl
                handle = impl._open(database, runtime._READ_CONTROL)
                owner, acl, descriptor = (impl.c.c_void_p() for _ in range(3))
                try:
                    result = impl.a.GetSecurityInfo(
                        handle, 1, 5, impl.c.byref(owner), None,
                        impl.c.byref(acl), None, impl.c.byref(descriptor))
                    test.assertEqual(result, 0)
                    test.assertTrue(impl.a.EqualSid(owner, impl.sid))
                    test.assertTrue(acl.value)
                    info = (impl.w.DWORD * 3)()
                    test.assertTrue(impl.a.GetAclInformation(
                        acl, impl.c.byref(info), impl.c.sizeof(info), 2))
                    test.assertGreater(info[0], 0)
                    for i in range(info[0]):
                        ace = impl.c.c_void_p()
                        test.assertTrue(impl.a.GetAce(acl, i, impl.c.byref(ace)))
                        header = (impl.c.c_ubyte * 4).from_address(ace.value)
                        test.assertEqual(header[0], 0)
                        test.assertTrue(impl.a.EqualSid(ace.value + 8, impl.sid))
                finally:
                    if descriptor.value:
                        impl.k.LocalFree(descriptor)
                    impl.k.CloseHandle(handle)
            else:
                test.assertEqual(stat.S_IMODE(directory.path.stat().st_mode), 0o700)
            return original(text)

        stub.embed_text = inspect_stage
        with patch.object(runtime, "RuntimeDirectory", RecordingDirectory):
            self.assertEqual(self.R.reembed_embeddings(self._conn, rebuild_all=True), 0)
        self.assertEqual(len(observed), 1)
        self.assertFalse(observed[0].path.exists())
        self.assertIsNone(observed[0]._impl)

    def test_caller_transaction_is_not_committed(self):
        self.patch_stub(dim=384)
        self.seed(1)
        self._conn.execute("UPDATE memory SET content='uncommitted' WHERE id='row0'")
        self.assertEqual(self.R.reembed_embeddings(self._conn, rebuild_all=True), 1)
        self.assertTrue(self._conn.in_transaction)
        self._conn.rollback()
        self.assertNotEqual(self._conn.execute(
            "SELECT content FROM memory WHERE id='row0'").fetchone()[0], 'uncommitted')


if __name__ == '__main__':
    unittest.main()
