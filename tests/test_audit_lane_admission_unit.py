"""Issue #505 regression legs not covered by the frozen acceptance files."""
from __future__ import annotations

import atexit
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
PY = sys.executable
NS = "project:audit505-unit"

# Pin the process before any storelib import, as required by the store guard.
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-505-unit-import-"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402

_PINNED_KEYS = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_BACKUP_DIR", "ZMEM_MODELS_DIR",
    "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_SESSION",
    "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON",
)
_ENV_TOKEN = _store_env_pin.acquire(_PINNED_KEYS)
os.environ.update({
    "ZMEM_STORE": str(_SCRATCH / "store.sqlite"),
    "ZMEM_DATA": str(_SCRATCH),
    "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"),
    "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"),
    "ZMEM_MODEL_AUTODOWNLOAD": "0",
    "PYTHONIOENCODING": "utf-8",
})
for _name in ("ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0",
              "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON"):
    os.environ.pop(_name, None)
sys.path.insert(0, str(SCRIPTS_DIR))
import _store_guard  # noqa: E402,F401


def tearDownModule():  # noqa: N802 - unittest hook
    _store_env_pin.release(_ENV_TOKEN)


@atexit.register
def _release_env_at_exit():
    _store_env_pin.release(_ENV_TOKEN)


_STRIP_ENV = {
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR",
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
    "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET", "ZMEM_MODEL_AUTODOWNLOAD",
    "ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE", "ZMEM_QUERY_CONTEXT",
    "ZMEM_TRANSCRIPT", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON",
    "ZMEM_CROSS_PROJECT", "ZMEM_REMOTE_URL", "ZMEM_CROSS_ENCODER",
    "ZMEM_BACKUP_DIR", "ZMEM_PROMOTION_REVIEW_DIR", "ZMEM_CAPTURE_MODE",
}


def _child_env(tmp: Path) -> dict:
    env = {key: value for key, value in os.environ.items()
           if key not in _STRIP_ENV}
    env.update({
        "ZMEM_STORE": str(tmp / "store.sqlite"), "ZMEM_DATA": str(tmp),
        "ZMEM_BACKUP_DIR": str(tmp / "backups"),
        "ZMEM_MODELS_DIR": str(tmp / "no-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "ZMEM_PROMOTION_REVIEW_DIR": str(tmp / "promotion-review"),
        "ZMEM_SKILLS_DIRS": str(tmp / "skills"),
    })
    return env


class _LaneAdmissionCase(unittest.TestCase):
    __test__ = False
    maxDiff = None

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="audit505-lane-unit-")
        self.dir = Path(self._temp.name)
        self.addCleanup(self._temp.cleanup)

    def _run(self, tmp: Path, *args, stdin=None, timeout=300,
             embed_profile=""):
        env = _child_env(tmp)
        if embed_profile:
            env["ZMEM_EMBED_PROFILE"] = embed_profile
        return subprocess.run(
            [PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT),
            capture_output=True, text=True, input=stdin, env=env, timeout=timeout)

    def _init(self, tmp: Path):
        result = self._run(tmp, "init")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _add(self, tmp: Path, content: str, *, type_="lesson", confidence=0.9,
             taint=None, expired=False):
        args = ["add", "--namespace", NS, "--type", type_, "--content",
                content, "--signal", "test", "--confidence", str(confidence),
                "--json"]
        if taint:
            args += ["--taint", taint]
        if expired:
            args += ["--expiry-class", "setting", "--inject-until",
                     "2020-01-01T00:00:00Z"]
        result = self._run(tmp, *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])["id"]

    def _query(self, tmp: Path, sql: str, params=()):
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def test_pack_500_row_keyset_boundary_and_naive_negative_control(self):
        tmp = self.dir / "keyset"
        tmp.mkdir()
        self._init(tmp)
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            for index in range(500):
                mid = "a5050000-0000-4000-8000-%012d" % index
                conn.execute(
                    "INSERT INTO memory (id,namespace,type,content,tags,source_ref,"
                    "confidence,signal,taint,ingestion_ts) "
                    "VALUES (?,?,'state',?,'','','0.95','test','trusted_internal',"
                    "'2026-11-01T00:00:00Z')",
                    (mid, NS, "expired-boundary-%d" % index))
                conn.execute(
                    "INSERT INTO memory_expiry (memory_id,inject_until,expiry_class) "
                    "VALUES (?,?,'setting')", (mid, "2020-01-01T00:00:00Z"))
            eligible = "b5050000-0000-4000-8000-000000000001"
            conn.execute(
                "INSERT INTO memory (id,namespace,type,content,tags,source_ref,"
                "confidence,signal,taint,ingestion_ts) "
                "VALUES (?,?,'lesson','keyset-eligible-row','','',0.62,'test',"
                "'trusted_internal','2026-11-02T00:00:00Z')", (eligible, NS))
            conn.commit()
            # SQLite's ascending row-value comparison cannot represent the mixed sort.
            first = conn.execute(
                "SELECT id,confidence,(retrieval_count+surfaced_count),ingestion_ts "
                "FROM memory WHERE namespace=? ORDER BY confidence DESC, "
                "(retrieval_count+surfaced_count) DESC, ingestion_ts DESC,id ASC "
                "LIMIT 500", (NS,)).fetchall()
            last = first[-1]
            naive = conn.execute(
                "SELECT id FROM memory WHERE namespace=? AND "
                "(confidence,(retrieval_count+surfaced_count),ingestion_ts,id) "
                "< (?,?,?,?) ORDER BY confidence DESC, "
                "(retrieval_count+surfaced_count) DESC, ingestion_ts DESC,id ASC "
                "LIMIT 500", (NS, last[1], last[2], last[3], last[0])).fetchall()
            self.assertGreater(len(naive), 1)
            self.assertTrue(set(r[0] for r in naive) & {r[0] for r in first})
        finally:
            conn.close()
        result = self._run(tmp, "export-pack", "--namespace", NS,
                           "--project-limit", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        project = result.stdout.split("## Cross-project lessons", 1)[0]
        self.assertEqual(project.count("keyset-eligible-row"), 1, result.stdout)
        self.assertNotIn("expired-boundary-", project)
        self.assertEqual(result.stdout.count("keyset-eligible-row"), 1,
                         result.stdout)

    def test_export_pack_zero_limit_returns_without_scanning(self):
        tmp = self.dir / "zero"
        tmp.mkdir()
        self._init(tmp)
        from storelib.sync import _pack_query, cmd_export_pack
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        statements = []
        conn.set_trace_callback(statements.append)
        stdout = io.StringIO()
        try:
            with patch("storelib.sync._pack_query", wraps=_pack_query) as query:
                with redirect_stdout(stdout):
                    self.assertEqual(cmd_export_pack(
                        conn, namespace=NS, project_limit=0), 2)
            query.assert_called_once()
            self.assertEqual(query.call_args.args[1], "user:global")
            self.assertFalse(any(NS in statement for statement in statements))
        finally:
            conn.close()
        global_id = "e5050000-0000-4000-8000-000000000001"
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            conn.execute(
                "INSERT INTO memory (id,namespace,type,content,tags,source_ref,"
                "confidence,signal,taint,ingestion_ts) VALUES (?, 'user:global',"
                "'lesson','global-only-visible-row','','',0.9,'test',"
                "'trusted_internal','2026-11-01T00:00:00Z')", (global_id,))
            conn.commit()
        finally:
            conn.close()
        result = self._run(tmp, "export-pack", "--namespace", NS,
                           "--project-limit", "0")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("global-only-visible-row", result.stdout)
        self.assertNotIn("- **[", result.stdout.split("## Cross-project", 1)[0])

    def _training_capture(self, tmp: Path, memory_id: str, tag: int):
        session = "audit505-training-session-%d" % tag
        evidence = {
            "session_id": session, "lane": "claude", "moment": "user_prompt",
            "kind": "test_result", "ts": "2026-11-01T08:00:00Z",
            "excerpt": "audit505 training evidence %d" % tag,
            "ref_path": "audit505://training/%d" % tag, "ref_offset": 0,
        }
        result = self._run(tmp, "evidence", "write", stdin=json.dumps(evidence))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        evidence_id = result.stdout.strip().splitlines()[-1]
        episode = self._run(tmp, "episode-open", "--namespace", NS, "--json")
        self.assertEqual(episode.returncode, 0, episode.stdout + episode.stderr)
        episode_id = json.loads(episode.stdout.strip().splitlines()[-1])["id"]
        membership = self._run(tmp, "episode-add", "--episode", episode_id,
                               "--memory", memory_id, "--json")
        self.assertEqual(membership.returncode, 0,
                         membership.stdout + membership.stderr)
        delivery = {
            "schema_version": 1,
            "delivery_snapshot_id": "00000000-0000-4000-8000-%012d" % tag,
            "task_id": "audit505-training-%d" % tag,
            "source_event_id": evidence_id, "project_key": "zmem",
            "session_id": session,
            "context_fence": "<zmem>\n- %s\n</zmem>\n" % memory_id,
            "ops_tokens": ["pytest"], "prompt": "Verify export eligibility.",
            "assistant_response": "The export eligibility is verified.",
            "outcome_kind": "test", "outcome_value": "passed",
            "evidence_ref": evidence_id,
            "consent_scope": "explicit-training-opt-in",
            "content_license": "internal-review", "redaction_status": "redacted",
            "redaction_policy_version": "capture-v1",
            "captured_at": "2026-11-01T08:00:00Z", "memory_ids": [memory_id],
        }
        delivery_path = tmp / ("delivery-%d.json" % tag)
        delivery_path.write_text(json.dumps(delivery), encoding="utf-8")
        result = self._run(tmp, "capture-training-delivery", "--input",
                           str(delivery_path), embed_profile="fake")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ack_path = tmp / ("ack-%d.json" % tag)
        ack_path.write_text(json.dumps({
            "delivery_snapshot_id": delivery["delivery_snapshot_id"],
            "session_id": session, "attestation": "audit505-display-attestation",
        }), encoding="utf-8")
        result = self._run(tmp, "capture-training-acknowledge", "--input",
                           str(ack_path), embed_profile="fake")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        completion = {key: value for key, value in delivery.items()
                      if key not in ("context_fence", "ops_tokens", "captured_at")}
        completion_path = tmp / ("completion-%d.json" % tag)
        completion_path.write_text(json.dumps(completion), encoding="utf-8")
        result = self._run(tmp, "capture-training-completion", "--input",
                           str(completion_path), embed_profile="fake")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_training_excluded_counts_name_expired_and_taint(self):
        tmp = self.dir / "training"
        tmp.mkdir()
        self._init(tmp)
        expired = self._add(tmp, "training-expired-source", type_="state",
                            expired=True)
        tainted = self._add(tmp, "training-tainted-source",
                            taint="untrusted_web")
        self._training_capture(tmp, expired, 1)
        self._training_capture(tmp, tainted, 2)
        output = tmp / "training-output"
        result = self._run(tmp, "export-training", str(output),
                           "--snapshot-id", "audit505-unit-training",
                           "--reviewer-confirmed", embed_profile="fake")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        counts = json.loads((output / "manifest.json").read_text(
            encoding="utf-8"))["excluded_counts"]
        self.assertGreaterEqual(counts.get("expired", 0), 1, counts)
        self.assertGreaterEqual(counts.get("taint", 0), 1, counts)

    def test_promote_store_filters_associations_without_purging_destination(self):
        src, dst = self.dir / "promote-src", self.dir / "promote-dst"
        src.mkdir()
        dst.mkdir()
        self._init(src)
        carried_a = self._add(src, "carried-link-endpoint-a")
        carried_b = self._add(src, "carried-link-endpoint-b")
        excluded = self._add(src, "source-expired-summary", type_="state",
                             expired=True)
        dropped_taint = self._add(src, "source-tainted", taint="untrusted_web")
        link = self._run(src, "links", "--add", "--id", carried_a,
                         "--id", carried_b, "--relation", "related")
        self.assertEqual(link.returncode, 0, link.stdout + link.stderr)
        episode = self._run(src, "episode-open", "--namespace", NS, "--json")
        self.assertEqual(episode.returncode, 0, episode.stdout + episode.stderr)
        episode_id = json.loads(episode.stdout.strip().splitlines()[-1])["id"]
        for memory_id in (carried_a, excluded):
            member = self._run(src, "episode-add", "--episode", episode_id,
                               "--memory", memory_id, "--json")
            self.assertEqual(member.returncode, 0, member.stdout + member.stderr)
        conn = sqlite3.connect(str(src / "store.sqlite"))
        matching_episode_id = episode_id + "-matching"
        try:
            conn.execute("DELETE FROM memory_link WHERE relation='related'")
            for left, right in ((carried_a, carried_b), (carried_b, carried_a),
                                (carried_a, excluded), (carried_a, dropped_taint)):
                conn.execute(
                    "INSERT INTO memory_link (src_id,dst_id,relation,created_at) "
                    "VALUES (?,?,?,?)",
                    (left, right, "related", "2026-11-01T00:00:00Z"))
            conn.execute("UPDATE episode SET summary_memory_id=?, ended_at=?, "
                         "token_count=17 WHERE id=?",
                         (excluded, "2026-11-01T12:00:00Z", episode_id))
            conn.execute(
                "INSERT INTO episode (id,namespace,started_at,ended_at,"
                "summary_memory_id,token_count) VALUES (?,?,?,'source-ended',?,93)",
                (matching_episode_id, NS, "2026-10-30T00:00:00Z", excluded))
            conn.commit()
        finally:
            conn.close()
        self._init(dst)
        unrelated = self._add(dst, "unrelated-destination-row")
        conn = sqlite3.connect(str(dst / "store.sqlite"))
        try:
            conn.execute(
                "INSERT INTO episode (id,namespace,started_at,ended_at,"
                "summary_memory_id,token_count) VALUES (?,?,?,'destination-ended',?,91)",
                (episode_id, NS, "2026-10-30T00:00:00Z", unrelated))
            conn.execute(
                "INSERT INTO episode (id,namespace,started_at,ended_at,"
                "summary_memory_id,token_count) VALUES (?,?,?,'destination-ended',?,92)",
                (matching_episode_id, NS, "2026-10-30T00:00:00Z", excluded))
            conn.commit()
        finally:
            conn.close()
        dry = self._run(dst, "promote-store", "--from",
                        str(src / "store.sqlite"), "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        tallies = dict((key, int(value)) for key, value in re.findall(
            r"([A-Za-z_][A-Za-z0-9_]*)=(\d+)", dry.stdout.splitlines()[-1]))
        self.assertEqual(tallies.get("excluded_expired"), 1, dry.stdout)
        self.assertEqual(tallies.get("excluded_taint"), 1, dry.stdout)
        self.assertEqual(tallies.get("memory_link"), 2, dry.stdout)
        self.assertEqual(tallies.get("episode_memory"), 1, dry.stdout)
        self.assertEqual(tallies.get("episode_summary_cleared"), 1, dry.stdout)
        self.assertEqual(tallies.get("memory_link_excluded_skipped"), 2,
                         dry.stdout)
        self.assertEqual(tallies.get("episode_memory_excluded_skipped"), 1,
                         dry.stdout)
        self.assertEqual(tallies.get("memory_expiry_excluded_skipped"), 1,
                         dry.stdout)
        self.assertEqual(self._query(
            dst, "SELECT id FROM memory WHERE id=?", (unrelated,)), [(unrelated,)])
        self.assertEqual(self._query(
            dst, "SELECT id FROM episode WHERE id=?", (episode_id,)), [(episode_id,)])
        self.assertEqual(self._query(
            dst, "SELECT summary_memory_id FROM episode WHERE id=?",
            (episode_id,)), [(unrelated,)])
        self.assertEqual(self._query(
            dst, "SELECT summary_memory_id FROM episode WHERE id=?",
            (matching_episode_id,)), [(excluded,)])
        self.assertEqual(self._query(
            dst, "SELECT memory_id FROM memory_expiry WHERE memory_id=?",
            (excluded,)), [])
        self.assertEqual(self._query(
            dst, "SELECT src_id FROM memory_link WHERE src_id=? OR dst_id=?",
            (excluded, excluded)), [])
        self.assertEqual(self._query(
            dst, "SELECT episode_id FROM episode_memory WHERE memory_id=?",
            (excluded,)), [])
        result = self._run(dst, "promote-store", "--from", str(src / "store.sqlite"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._query(dst, "SELECT id FROM memory WHERE id=?",
                                     (excluded,)), [])
        self.assertEqual(self._query(dst, "SELECT id FROM memory WHERE id=?",
                                     (dropped_taint,)), [])
        self.assertEqual(len(self._query(dst, "SELECT id FROM memory WHERE id=?",
                                         (unrelated,))), 1)
        self.assertEqual(self._query(
            dst, "SELECT ended_at,token_count,summary_memory_id FROM episode WHERE id=?",
            (episode_id,)), [("destination-ended", 91, unrelated)])
        self.assertEqual(self._query(
            dst, "SELECT ended_at,token_count,summary_memory_id FROM episode WHERE id=?",
            (matching_episode_id,)), [("destination-ended", 92, "")])
        self.assertEqual(self._query(
            dst, "SELECT src_id,dst_id FROM memory_link WHERE "
            "(src_id=? AND dst_id=?) OR (src_id=? AND dst_id=?) "
            "ORDER BY src_id,dst_id",
            (carried_a, carried_b, carried_b, carried_a)),
            sorted([(carried_a, carried_b), (carried_b, carried_a)]))
        self.assertEqual(self._query(
            dst, "SELECT memory_id FROM episode_memory WHERE episode_id=? "
            "ORDER BY memory_id", (episode_id,)), [(carried_a,)])
        self.assertEqual(self._query(dst,
            "SELECT src_id FROM memory_link WHERE src_id=? OR dst_id=?",
            (excluded, excluded)), [])

    def test_promote_store_old_source_without_expiry_table_carries_live_row(self):
        src, dst = self.dir / "old-src", self.dir / "old-dst"
        src.mkdir()
        dst.mkdir()
        self._init(src)
        memory_id = self._add(src, "old-schema-live-row")
        conn = sqlite3.connect(str(src / "store.sqlite"))
        try:
            conn.execute("DROP TABLE memory_expiry")
            conn.commit()
        finally:
            conn.close()
        self._init(dst)
        result = self._run(dst, "promote-store", "--from",
                           str(src / "store.sqlite"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("excluded_expired", result.stdout)
        self.assertEqual(self._query(dst, "SELECT id FROM memory WHERE id=?",
                                     (memory_id,)), [(memory_id,)])

    def test_peer_quarantine_is_reason_specific_and_keeps_redacted_ref_compat(self):
        tmp = self.dir / "peer"
        tmp.mkdir()
        self._init(tmp)
        def write_row(name, *, content, source_ref=""):
            path = tmp / name
            path.write_text(json.dumps({
                "kind": "memory", "id": str(uuid.uuid4()), "namespace": NS,
                "type": "lesson", "content": content, "tags": "",
                "source_ref": source_ref, "confidence": 0.9,
                "signal": "test", "ingestion_ts": "2026-11-01T00:00:00Z",
            }) + "\n", encoding="utf-8")
            return path
        ref = "sshpass -p peerpassword audit source"
        ref_file = write_row("redacted-ref.jsonl", content="benign peer row",
                             source_ref=ref)
        result = self._run(tmp, "ingest-jsonl", "--in", str(ref_file), "--trust",
                           "untrusted-peer", "--allow-namespace", NS,
                           "--capture-mode", "manual")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ledgers = list((tmp / "quarantine").glob("*.jsonl"))
        self.assertEqual(len(ledgers), 1)
        record = json.loads(ledgers[0].read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(record["reason"], "source_ref_secret_like")
        self.assertNotIn("peerpassword", ledgers[0].read_text(encoding="utf-8"))
        self.assertIsInstance(record.get("source_ref"), str)
        self.assertIsInstance(record["row"].get("source_ref"), str)
        secret_file = write_row(
            "unredactable.jsonl",
            content="peer echo hunter2pipe | sudo -S /usr/bin/privileged-tool")
        result = self._run(tmp, "ingest-jsonl", "--in", str(secret_file), "--trust",
                           "untrusted-peer", "--allow-namespace", NS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(list((tmp / "quarantine").glob("*.jsonl"))), 1)
        self.assertNotIn("hunter2pipe", "".join(
            path.read_text(encoding="utf-8") for path in ledgers))


def _run_cases(cases):
    failures = []
    for method in cases:
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
            unittest.TestSuite([_LaneAdmissionCase(method)]))
        if not result.wasSuccessful():
            failures.append(method + ":\n" + stream.getvalue())
    if failures:
        raise AssertionError("%d admission leg(s) failed:\n%s" %
                             (len(failures), "\n".join(failures)))


def test_pack_500_row_keyset_boundary_and_naive_negative_control():
    _run_cases(["test_pack_500_row_keyset_boundary_and_naive_negative_control"])


def test_export_pack_zero_limit_returns_without_scanning():
    _run_cases(["test_export_pack_zero_limit_returns_without_scanning"])


def test_training_excluded_counts_name_expired_and_taint():
    _run_cases(["test_training_excluded_counts_name_expired_and_taint"])


def test_promote_store_filters_associations_without_purging_destination():
    _run_cases(["test_promote_store_filters_associations_without_purging_destination"])


def test_peer_quarantine_is_reason_specific_and_keeps_redacted_ref_compat():
    _run_cases(["test_peer_quarantine_is_reason_specific_and_keeps_redacted_ref_compat"])


def test_promote_store_old_source_without_expiry_table_carries_live_row():
    _run_cases(["test_promote_store_old_source_without_expiry_table_carries_live_row"])


if __name__ == "__main__":
    unittest.main()
