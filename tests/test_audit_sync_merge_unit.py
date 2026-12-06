"""Issue #503 unit acceptance legs for sync merge edge behavior.

Every command uses the real store.py CLI in child processes against unique
throwaway stores; the module pins the operator store before importing guards.
"""
from __future__ import annotations

import atexit
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
PY = sys.executable
NS = "project:audit503-merge-unit"
NS_OTHER = "project:audit503-merge-unit-other"
ROW_ID = "c5300000-0000-4000-8000-000000000001"
EPISODE_ID = "c5300000-0000-4000-8000-000000000002"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-503-merge-unit-"))
atexit.register(shutil.rmtree, _SCRATCH, ignore_errors=True)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402

_PINNED_KEYS = ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_BACKUP_DIR", "ZMEM_MODELS_DIR",
                "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_SESSION",
                "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS",
                "ZMEM_PYTHON")
_ENV_TOKEN = _store_env_pin.acquire(_PINNED_KEYS)


def tearDownModule():  # noqa: N802 - unittest hook
    _store_env_pin.release(_ENV_TOKEN)


@atexit.register
def _release_env_at_exit():
    _store_env_pin.release(_ENV_TOKEN)


os.environ.update({"ZMEM_STORE": str(_SCRATCH / "store.sqlite"),
                   "ZMEM_DATA": str(_SCRATCH),
                   "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"),
                   "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"),
                   "ZMEM_MODEL_AUTODOWNLOAD": "0",
                   "PYTHONIOENCODING": "utf-8"})
for _key in ("ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS",
             "ZMEM_PYTHON"):
    os.environ.pop(_key, None)
sys.path.insert(0, str(SCRIPTS_DIR))
import _store_guard  # noqa: E402,F401

_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR",
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
    "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET", "ZMEM_MODEL_AUTODOWNLOAD",
    "ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE", "ZMEM_QUERY_CONTEXT",
    "ZMEM_TRANSCRIPT", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON",
    "ZMEM_CROSS_PROJECT", "ZMEM_REMOTE_URL", "ZMEM_CROSS_ENCODER",
    "ZMEM_BACKUP_DIR", "ZMEM_PROMOTION_REVIEW_DIR",
)


def _child_env(tmp: Path) -> dict:
    env = {key: value for key, value in os.environ.items()
           if key not in _STRIP_ENV}
    env.update({"ZMEM_STORE": str(tmp / "store.sqlite"),
                "ZMEM_DATA": str(tmp),
                "ZMEM_BACKUP_DIR": str(tmp / "backups"),
                "ZMEM_MODELS_DIR": str(tmp / "no-models"),
                "ZMEM_MODEL_AUTODOWNLOAD": "0",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1"})
    return env


def _row(**over) -> dict:
    row = {"kind": "memory", "id": ROW_ID, "namespace": NS,
           "type": "lesson", "content": "audit503 merge unit row",
           "tags": "alpha", "source_ref": "", "confidence": 0.8,
           "signal": "test", "valid_from": "", "valid_until": "",
           "update_of": "", "taint": "trusted_internal",
           "ingestion_ts": "2026-11-01T00:00:00Z", "superseded_at": "",
           "supersede_reason": "", "merged_from": "", "trust_score": 0.8,
           "applied_count": 0, "violated_count": 0, "state_rev": 0,
           "links": []}
    row.update(over)
    return row


def _episode(ended_at="", token_count=0, summary_memory_id="") -> dict:
    return {"kind": "episode", "id": EPISODE_ID, "namespace": NS,
            "started_at": "2026-11-01T08:00:00Z", "ended_at": ended_at,
            "summary_memory_id": summary_memory_id, "token_count": token_count}


def _summary_line(stdout: str) -> str:
    return next((line.strip() for line in (stdout or "").splitlines()
                 if line.startswith("[zmem] ingest-jsonl:")), "")


class _SyncMergeCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="audit503-merge-unit-")
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)

    def _run(self, tmp: Path, *args):
        return subprocess.run(
            [PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT),
            capture_output=True, text=True, env=_child_env(tmp), timeout=240)

    def _init(self, tmp: Path):
        result = self._run(tmp, "init")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _write(self, tmp: Path, filename: str, rows) -> str:
        path = tmp / filename
        with open(path, "w", encoding="utf-8", newline="\n") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        return str(path)

    def _seed(self, tmp: Path, rows):
        self._init(tmp)
        path = self._write(tmp, "seed.jsonl", rows)
        result = self._run(tmp, "ingest-jsonl", "--in", path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def _query(self, tmp: Path, sql: str, params=()):
        with closing(sqlite3.connect(str(tmp / "store.sqlite"))) as conn:
            return conn.execute(sql, params).fetchall()

    def _row_bytes(self, tmp: Path, row_id=ROW_ID):
        with closing(sqlite3.connect(str(tmp / "store.sqlite"))) as conn:
            cursor = conn.execute("SELECT * FROM memory WHERE id=?", (row_id,))
            columns = [item[0] for item in cursor.description]
            row = cursor.fetchone()
        return (columns, tuple(row)) if row is not None else None

    def test_peer_revision_does_not_block_authoritative_replay(self):
        self._init(self.dir)
        peer = self._write(self.dir, "peer.jsonl", [_row(state_rev=12)])
        result = self._run(self.dir, "ingest-jsonl", "--in", peer,
                           "--trust", "untrusted-peer", "--allow-namespace", NS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._query(self.dir, "SELECT state_rev FROM memory WHERE id=?", (ROW_ID,)),
                         [(0,)])

        update = self._write(self.dir, "authoritative.jsonl",
                             [_row(state_rev=2, applied_count=1)])
        result = self._run(self.dir, "ingest-jsonl", "--in", update)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._query(self.dir, "SELECT state_rev, applied_count FROM memory WHERE id=?",
                                     (ROW_ID,)), [(2, 1)])

    def test_closed_episode_stays_closed_on_older_open_replay(self):
        local = self.dir / "closed-local"
        older = self.dir / "older-source"
        local.mkdir()
        older.mkdir()
        summary = _row(id="c5300000-0000-4000-8000-000000000003",
                       content="distinct episode summary")
        self._seed(local, [_row(), summary,
                           _episode("2026-11-02T09:00:00Z", 42, summary["id"])])
        self.assertEqual(self._query(local,
            "SELECT summary_memory_id FROM episode WHERE id=?", (EPISODE_ID,)),
            [(summary["id"],)])
        self._seed(older, [_row(), _episode()])
        export = self._run(older, "export-jsonl", "--out", str(older / "open.jsonl"))
        self.assertEqual(export.returncode, 0, export.stdout + export.stderr)
        result = self._run(local, "ingest-jsonl", "--in", str(older / "open.jsonl"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._query(local,
            "SELECT ended_at, token_count, summary_memory_id FROM episode WHERE id=?",
            (EPISODE_ID,)), [("2026-11-02T09:00:00Z", 42, summary["id"])])

    def test_episode_close_is_one_reported_payload_update(self):
        local = self.dir / "episode-open-local"
        source = self.dir / "episode-closed-source"
        local.mkdir()
        source.mkdir()
        self._seed(local, [_row(), _episode()])
        self._seed(source, [_row(), _episode("2026-11-02T09:00:00Z", 42, ROW_ID)])
        export_path = source / "closed.jsonl"
        exported = self._run(source, "export-jsonl", "--out", str(export_path))
        self.assertEqual(exported.returncode, 0, exported.stdout + exported.stderr)

        closed = self._run(local, "ingest-jsonl", "--in", str(export_path))
        self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
        self.assertEqual(self._query(local,
            "SELECT ended_at, token_count, summary_memory_id FROM episode WHERE id=?",
            (EPISODE_ID,)), [("2026-11-02T09:00:00Z", 42, ROW_ID)])
        self.assertEqual(closed.stderr.strip(),
                         "[zmem] ingest-jsonl: episodes_closed=1")
        self.assertIn("episodes_skipped=1", _summary_line(closed.stdout))

        replay = self._run(local, "ingest-jsonl", "--in", str(export_path))
        self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
        self.assertEqual(replay.stderr, "")
        self.assertIn("episodes_skipped=1", _summary_line(replay.stdout))

    def test_strict_namespace_and_type_conflicts_are_byte_unchanged(self):
        for label, identity_change in (
                ("namespace", {"namespace": NS_OTHER}),
                ("type", {"type": "fact"})):
            with self.subTest(identity=label):
                local = self.dir / (label + "-local")
                source = self.dir / (label + "-source")
                local.mkdir()
                source.mkdir()
                self._seed(local, [_row()])
                self._seed(source, [_row(**identity_change, applied_count=9,
                                         violated_count=1, trust_score=0.1)])
                export_path = source / "conflict.jsonl"
                exported = self._run(source, "export-jsonl", "--out", str(export_path))
                self.assertEqual(exported.returncode, 0, exported.stdout + exported.stderr)
                before = self._row_bytes(local)
                result = self._run(local, "ingest-jsonl", "--in", str(export_path),
                                   "--strict")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self._row_bytes(local), before)
                self.assertEqual(result.stderr.strip(),
                                 "[zmem] ingest-jsonl: conflict_skipped=1")

    def test_authoritative_newer_revision_skips_superseded_local_row(self):
        other_id = "c5300000-0000-4000-8000-000000000005"
        incoming = _row(applied_count=8, violated_count=2, trust_score=0.25,
                        tags="incoming", state_rev=3)
        other = _row(id=other_id, content="other row lands in strict lane")

        for lane in ("default", "strict"):
            with self.subTest(lane=lane):
                local = self.dir / (lane + "-superseded-local")
                local.mkdir()
                self._seed(local, [_row(applied_count=2, violated_count=1,
                                        trust_score=0.75, tags="local",
                                        state_rev=1)])
                superseded = self._run(local, "supersede", "--id", ROW_ID,
                                       "--reason", "sync merge regression")
                self.assertEqual(superseded.returncode, 0,
                                 superseded.stdout + superseded.stderr)
                before = self._query(local,
                    "SELECT trust_score, applied_count, violated_count, tags, "
                    "state_rev, superseded_at FROM memory WHERE id=?",
                    (ROW_ID,))
                self.assertIsNotNone(before[0][-1])
                path = self._write(local, "authoritative.jsonl", [incoming, other])
                args = ["ingest-jsonl", "--in", path]
                if lane == "strict":
                    args.append("--strict")
                result = self._run(local, *args)

                self.assertEqual(result.returncode, 0,
                                 result.stdout + result.stderr)
                self.assertNotIn("malformed", result.stderr.lower())
                if lane == "default":
                    self.assertIn("skipped=1", _summary_line(result.stdout))
                self.assertEqual(self._query(local,
                    "SELECT trust_score, applied_count, violated_count, tags, "
                    "state_rev, superseded_at FROM memory WHERE id=?",
                    (ROW_ID,)), before)
                self.assertEqual(self._query(local,
                    "SELECT id FROM memory WHERE id=?", (other_id,)), [(other_id,)])

    def test_merge_stderr_only_for_a_real_merge(self):
        source = self.dir / "merge-source"
        local = self.dir / "merge-local"
        source.mkdir()
        local.mkdir()
        self._seed(source, [_row(tags="alpha,beta", trust_score=0.4,
                                 applied_count=2, confidence=0.9)])
        self._seed(local, [_row(tags="alpha", trust_score=0.8,
                                applied_count=0, confidence=0.7)])
        with closing(sqlite3.connect(str(source / "store.sqlite"))) as conn, conn:
            conn.execute("UPDATE memory SET state_rev=2 WHERE id=?",
                         (ROW_ID,))
        with closing(sqlite3.connect(str(local / "store.sqlite"))) as conn, conn:
            conn.execute("UPDATE memory SET state_rev=1 WHERE id=?",
                         (ROW_ID,))
        export_path = source / "newer.jsonl"
        exported = self._run(source, "export-jsonl", "--out", str(export_path))
        self.assertEqual(exported.returncode, 0, exported.stdout + exported.stderr)

        generation_before_merge = self._query(
            local, "SELECT value FROM meta WHERE key='mutation_generation'")
        first = self._run(local, "ingest-jsonl", "--in", str(export_path))
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(self._query(
            local, "SELECT applied_count, violated_count, confidence, "
            "trust_score, tags, state_rev FROM memory WHERE id=?", (ROW_ID,)),
            [(2, 0, 0.9, 0.4, "alpha,beta", 2)])
        generation_after_merge = self._query(
            local, "SELECT value FROM meta WHERE key='mutation_generation'")
        self.assertGreater(int(generation_after_merge[0][0]),
                           int(generation_before_merge[0][0]))
        self.assertEqual(first.stderr.strip(),
                         "[zmem] ingest-jsonl: merged 1 existing row(s) forward")
        self.assertIn("skipped=1", _summary_line(first.stdout))

        before_replay = self._row_bytes(local)
        before_generation = self._query(
            local, "SELECT value FROM meta WHERE key='mutation_generation'")
        second = self._run(local, "ingest-jsonl", "--in", str(export_path))
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(second.stderr, "")
        self.assertEqual(_summary_line(second.stdout), _summary_line(first.stdout))
        self.assertEqual(self._row_bytes(local), before_replay)
        self.assertEqual(self._query(
            local, "SELECT value FROM meta WHERE key='mutation_generation'"),
            before_generation)

    def test_peer_type_counter_is_last_and_zero_for_ordinary_file(self):
        for label, rows, expected in (
                ("event", [_row(type="fact"), _row(
                    id="c5300000-0000-4000-8000-000000000003", type="event")], 1),
                ("ordinary", [_row(type="fact")], 0)):
            with self.subTest(file=label):
                tmp = self.dir / ("peer-" + label)
                tmp.mkdir()
                self._init(tmp)
                path = self._write(tmp, "peer.jsonl", rows)
                result = self._run(tmp, "ingest-jsonl", "--in", path,
                                   "--trust", "untrusted-peer",
                                   "--allow-namespace", NS)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                line = _summary_line(result.stdout)
                self.assertTrue(line.endswith(f"peer_type_refused={expected}"), line)
                if label == "event":
                    self.assertEqual(self._query(tmp,
                        "SELECT id FROM memory WHERE type='event'"), [])
                    self.assertEqual(self._query(tmp,
                        "SELECT count(*) FROM memory WHERE type='fact'"), [(1,)])

    def test_strict_later_refusal_rolls_back_prior_forward_merge(self):
        local = self.dir / "strict-rollback-local"
        local.mkdir()
        tombstoned_id = "c5300000-0000-4000-8000-000000000004"
        self._seed(local, [_row(applied_count=3, trust_score=1.0),
                           _row(id=tombstoned_id,
                                content="audit503 rollback tombstone target")])
        before = self._row_bytes(local)
        before_generation = self._query(
            local, "SELECT value FROM meta WHERE key='mutation_generation'")
        forward = _row(applied_count=5, trust_score=0.9,
                       state_rev=1)
        refused = _row(id=tombstoned_id,
                       content="audit503 rollback tombstone target",
                       superseded_at="2026-11-02T09:00:00Z",
                       supersede_reason="strict rollback regression")
        bad_path = self._write(local, "merge-then-refuse.jsonl", [forward, refused])
        result = self._run(local, "ingest-jsonl", "--in", bad_path, "--strict")
        self.assertNotEqual(result.returncode, 0,
                            result.stdout + result.stderr)
        self.assertIn("strict import refused memory row", result.stderr)
        self.assertEqual(self._row_bytes(local), before)
        self.assertEqual(self._query(
            local, "SELECT value FROM meta WHERE key='mutation_generation'"),
            before_generation)

        good_path = self._write(local, "merge-only.jsonl", [forward])
        result = self._run(local, "ingest-jsonl", "--in", good_path, "--strict")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        state = self._query(local,
            "SELECT applied_count, trust_score FROM memory WHERE id=?", (ROW_ID,))
        self.assertEqual(state, [(5, 0.9)])
        self.assertEqual(self._query(local,
            "SELECT state_rev FROM memory WHERE id=?", (ROW_ID,)), [(1,)])
        self.assertEqual(result.stderr.strip(),
                         "[zmem] ingest-jsonl: merged 1 existing row(s) forward")

    def test_same_tag_set_with_different_serialization_is_noop(self):
        local = self.dir / "tag-order-local"
        source = self.dir / "tag-order-source"
        local.mkdir()
        source.mkdir()
        self._seed(local, [_row(tags="alpha,beta")])
        with closing(sqlite3.connect(str(local / "store.sqlite"))) as conn, conn:
            conn.execute("UPDATE memory SET tags=? WHERE id=?",
                         (" beta,alpha ", ROW_ID))
        self._seed(source, [_row(tags="alpha,beta")])
        export_path = source / "same-tags.jsonl"
        exported = self._run(source, "export-jsonl", "--out", str(export_path))
        self.assertEqual(exported.returncode, 0, exported.stdout + exported.stderr)
        before = self._row_bytes(local)
        before_generation = self._query(
            local, "SELECT value FROM meta WHERE key='mutation_generation'")
        result = self._run(local, "ingest-jsonl", "--in", str(export_path))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self._row_bytes(local), before)
        self.assertEqual(self._query(
            local, "SELECT value FROM meta WHERE key='mutation_generation'"),
            before_generation)

    def test_strict_mixed_counter_vector_merges_on_newer_revision(self):
        local = self.dir / "mixed-local"
        source = self.dir / "mixed-source"
        local.mkdir()
        source.mkdir()
        self._seed(local, [_row(applied_count=0, violated_count=2,
                                trust_score=0.9, state_rev=0)])
        self._seed(source, [_row(applied_count=2, violated_count=0,
                                 trust_score=0.6, state_rev=1)])
        export_path = source / "mixed.jsonl"
        exported = self._run(source, "export-jsonl", "--out", str(export_path))
        self.assertEqual(exported.returncode, 0, exported.stdout + exported.stderr)
        result = self._run(local, "ingest-jsonl", "--in", str(export_path), "--strict")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._query(local,
            "SELECT applied_count, violated_count, trust_score, state_rev "
            "FROM memory WHERE id=?", (ROW_ID,)), [(2, 0, 0.6, 1)])
        self.assertEqual(result.stderr.strip(),
                         "[zmem] ingest-jsonl: merged 1 existing row(s) forward")


def _run_case(method: str) -> None:
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
        unittest.TestSuite([_SyncMergeCase(method)]))
    if not result.wasSuccessful():
        raise AssertionError(stream.getvalue())


def test_closed_episode_stays_closed_on_older_open_replay():
    _run_case("test_closed_episode_stays_closed_on_older_open_replay")


def test_strict_namespace_and_type_conflicts_are_byte_unchanged():
    _run_case("test_strict_namespace_and_type_conflicts_are_byte_unchanged")


def test_merge_stderr_only_for_a_real_merge():
    _run_case("test_merge_stderr_only_for_a_real_merge")


def test_peer_type_counter_is_last_and_zero_for_ordinary_file():
    _run_case("test_peer_type_counter_is_last_and_zero_for_ordinary_file")


def test_strict_mixed_counter_vector_merges_on_newer_revision():
    _run_case("test_strict_mixed_counter_vector_merges_on_newer_revision")


def test_strict_later_refusal_rolls_back_prior_forward_merge():
    _run_case("test_strict_later_refusal_rolls_back_prior_forward_merge")


def test_same_tag_set_with_different_serialization_is_noop():
    _run_case("test_same_tag_set_with_different_serialization_is_noop")


if __name__ == "__main__":
    unittest.main(verbosity=2)
