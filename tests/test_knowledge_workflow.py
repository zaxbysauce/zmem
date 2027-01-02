"""Knowledge workflow tests (PR1, plan 2026-11-13).

Covers the capture pipeline end to end against a REAL temp store and a
REAL markdown vault (the same admission/target/journal/CAS pieces the CLI
subprocess drives), per the approved plan's validation promises:

  - capture order: screen FIRST (a secret-like body rejects the
    publication BEFORE any journal entry, file, or pointer row exists);
    journal intent BEFORE create; predecessor observed BEFORE create
  - local capture: created -> read -> check(digest match) -> idempotent
    recapture (noop) with the journal reaching `applied`
  - changed-version publication uses the CORRECTED journal verbatim — no
    workflow-side bypass (coordinator direction): a journal that still
    refuses a second digest for one identity makes capture fail honestly
    BEFORE the create; a corrected journal (probe-detected) advances the
    pointer to v2
  - crash recovery: resume from doc_pending / doc_verified /
    pointer_queued by re-running capture with the same screened input
  - remote-mode law: an old/unreachable hub means an explicit pending
    pointer, NO enqueue, and NEVER a local store created
  - slash-segment logical keys and digit-leading target ids (the
    knowledge.documents grammar) round-trip through the reserved ref
  - the CLI subprocess contract: --json stdout is PURE JSON (one line),
    read prints the content, check exits by verdict

Run: python tests/test_knowledge_workflow.py
"""

from __future__ import annotations

import os
import tempfile

# Scratch store BEFORE the isolation guard import (the guard resolves the
# store env chain at import time; this file drives real store writes).
_TMP = tempfile.mkdtemp(prefix="zmem-knwf-")
os.environ["ZMEM_STORE"] = os.path.join(_TMP, "store.sqlite")
os.environ.setdefault("ZMEM_MODEL_AUTODOWNLOAD", "0")

import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)

import json
import sqlite3
import subprocess
import sys
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
sys.path.insert(0, str(SCRIPTS_DIR))

from knowledge.config import load_knowledge_config  # noqa: E402
from knowledge.delivery import KnowledgeDelivery  # noqa: E402
from knowledge.documents import (  # noqa: E402
    MAX_CONTENT_BYTES, OversizedError, content_digest, prepare_document)
from knowledge.journal import JournalError, KnowledgeJournal  # noqa: E402
from knowledge import workflow  # noqa: E402
from storelib import knowledge as store_knowledge  # noqa: E402

NOTE_V1 = ("Pipefail breaks grep pipelines: a no-match grep under "
           "set -o pipefail kills the stage.\n")
NOTE_V2 = NOTE_V1 + "\nUpdated: quote '|| true' consciously when grepping.\n"
NOTE_V3 = NOTE_V2 + "one more line\n"
SECRET_NOTE = "deploy token: abcdef0123456789abcdef0123456789abcdef01\n"


def _init_store(tmp: str) -> str:
    """Create + migrate a scratch store through the real CLI (the same
    lifecycle every other subprocess test uses)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ZMEM_")}
    env.update({
        "ZMEM_HOME": str(REPO_ROOT),
        "ZMEM_STORE": os.path.join(tmp, "store.sqlite"),
        "ZMEM_DATA": tmp,
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "PYTHONIOENCODING": "utf-8",
    })
    proc = subprocess.run(
        [sys.executable, str(STORE_PY), "init"],
        capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
        timeout=120)
    assert proc.returncode == 0, proc.stderr[-500:]
    return os.path.join(tmp, "store.sqlite")


def _open_rw(store_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(store_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


class _Env:
    """One scratch data dir + vault + config + journal + delivery."""

    def __init__(self, *, target_id: str = "notes") -> None:
        self.tmp = tempfile.mkdtemp(prefix="zmem-knwf-env-")
        self.vault = Path(self.tmp) / "vault"
        self.vault.mkdir()
        self.target_id = target_id
        self.config_path = Path(self.tmp) / "config.json"
        self.config_path.write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                target_id: {"kind": "markdown", "root": str(self.vault)},
            }},
        }), encoding="utf-8")
        self.store_path = _init_store(self.tmp)
        # The sidecar dir exists in any real data dir; the journal's lock
        # opens before its first write would mkdir the parent (owner's
        # OSlock fix pending), so the fixture creates it up front.
        (Path(self.tmp) / "knowledge").mkdir(exist_ok=True)
        self.journal = KnowledgeJournal(
            Path(self.tmp) / "knowledge" / "journal.json")
        self.delivery = KnowledgeDelivery(
            Path(self.tmp) / "knowledge" / "delivery.json")

    def config(self):
        return load_knowledge_config(self.config_path)


class _UnsupportedHub:
    """A reachable hub WITHOUT the knowledge capability (an old hub)."""

    def hello(self):
        return {"protocol": 1, "capabilities": ["apply-ops"],
                "zmem_version": "0.152.0"}


class _UnreachableHub:
    def hello(self):
        return {"ok": False, "reason": "hub-unreachable"}


def _journal_supports_progression(tmp: str) -> bool:
    """Probe whether the journal allows a SECOND digest for an identity
    whose first attempt reached a terminal state (the corrected journal).
    Until that lands these cases SKIP with the blocker named — they
    activate automatically when the correction lands."""
    journal = KnowledgeJournal(
        Path(tmp) / "probe-journal.json")
    one = prepare_document("notes", "probe", "first body\n")
    two = prepare_document("notes", "probe", "second body\n")
    journal.record_intent(target_id="notes", logical_key="probe",
                          locator=one.locator, digest=one.digest)
    journal.mark(target_id="notes", logical_key="probe", state="doc_verified")
    journal.mark(target_id="notes", logical_key="probe",
                 state="pointer_queued")
    journal.mark(target_id="notes", logical_key="probe", state="applied")
    try:
        journal.record_intent(target_id="notes", logical_key="probe",
                              locator=two.locator, digest=two.digest)
    except JournalError:
        return False
    return True


class LocalCaptureTests(unittest.TestCase):
    def test_capture_read_check_idempotent(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            first = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertTrue(first["ok"])
            self.assertEqual(first["pointer"]["status"], "created")
            self.assertEqual(first["version"], 1)
            self.assertEqual(first["journal_state"], "applied")
            # The vault carries the canonical bytes at the derived locator.
            note_file = env.vault.joinpath(*first["locator"].split("/"))
            self.assertTrue(note_file.is_file())
            self.assertEqual(note_file.read_bytes(),
                             (NOTE_V1.rstrip("\n") + "\n").encode())
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertIsNotNone(pointer)
            self.assertEqual(pointer.full_sha256, first["digest"])
            # read round-trips through the target.
            read = workflow.read(
                target_id="notes", logical_key="run-notes", mode="local",
                conn=conn, config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertEqual(read["content"],
                             NOTE_V1.rstrip("\n") + "\n")
            self.assertEqual(read["provenance"], "pointer")
            # check verifies the readback digest.
            check = workflow.check(
                target_id="notes", logical_key="run-notes", mode="local",
                conn=conn, config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertTrue(check["matches"])
            # Idempotent recapture: same screened input -> noop everywhere.
            again = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertTrue(again["ok"])
            self.assertEqual(again["pointer"]["status"], "noop")
            self.assertTrue(again["existed_match"])
            rows = conn.execute(
                "SELECT count(*) c FROM memory WHERE source_ref LIKE "
                "'knowledge:%' AND superseded_at IS NULL").fetchone()
            self.assertEqual(rows["c"], 1)
        finally:
            conn.close()

    def test_screening_rejects_before_any_write(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            with self.assertRaises(workflow.WorkflowError) as ctx:
                workflow.capture(
                    target_id="notes", logical_key="run-notes",
                    text=SECRET_NOTE, mode="local", conn=conn,
                    config=env.config(), journal=env.journal,
                    delivery=env.delivery)
            self.assertIn("secret-like", str(ctx.exception))
            self.assertIsNone(env.journal.entry_for(
                "notes", "run-notes", namespace="user:global"))
            files = list(env.vault.rglob("*.md"))
            self.assertEqual(files, [])
            n = conn.execute(
                "SELECT count(*) c FROM memory WHERE source_ref LIKE "
                "'knowledge:%'").fetchone()
            self.assertEqual(n["c"], 0)
        finally:
            conn.close()

    def test_disabled_and_unknown_target(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            with self.assertRaises(workflow.WorkflowError):
                workflow.capture(
                    target_id="ghost", logical_key="k", text="x\n",
                    mode="local", conn=conn, config=env.config(),
                    journal=env.journal, delivery=env.delivery)
            disabled = load_knowledge_config(None)  # no knowledge object
            self.assertFalse(disabled.enabled)
            with self.assertRaises(workflow.WorkflowError):
                workflow.capture(
                    target_id="notes", logical_key="k", text="x\n",
                    mode="local", conn=conn, config=disabled,
                    journal=env.journal, delivery=env.delivery)
        finally:
            conn.close()

    def test_documents_grammar_round_trip(self):
        """Slash-segment keys and digit-leading target ids (the
        knowledge.documents grammar the reserved ref reuses)."""
        env = _Env(target_id="0notes")
        conn = _open_rw(env.store_path)
        try:
            result = workflow.capture(
                target_id="0notes", logical_key="projects/deep/run-7",
                text="grammar note\n", mode="local", conn=conn,
                config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertTrue(result["ok"])
            self.assertEqual(
                result["ref"], "knowledge:0notes:projects/deep/run-7")
            read = workflow.read(
                target_id="0notes", logical_key="projects/deep/run-7",
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertEqual(read["content"], "grammar note\n")
        finally:
            conn.close()

    def test_changed_version_uses_corrected_journal_only(self):
        """Changed-digest publication goes through the journal verbatim —
        no workflow bypass. Old journal: honest refusal BEFORE the create
        (nothing published). Corrected journal (probe-detected): the
        pointer advances to v2."""
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            first = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertTrue(first["ok"])
            if not _journal_supports_progression(env.tmp):
                # Blocker (reported): the shipped journal refuses a second
                # digest for one identity forever. The workflow must fail
                # HONESTLY before the create — never bypass to a sidecar.
                with self.assertRaises(workflow.WorkflowError) as ctx:
                    workflow.capture(
                        target_id="notes", logical_key="run-notes",
                        text=NOTE_V2, mode="local", conn=conn,
                        config=env.config(), journal=env.journal,
                        delivery=env.delivery)
                self.assertIn("corrected multi-version journal",
                              str(ctx.exception))
                # Nothing was published for v2 (refusal preceded create):
                # exactly the v1 note exists in the vault.
                self.assertEqual(len(list(env.vault.rglob("*.md"))), 1)
                return
            second = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V2,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertTrue(second["ok"])
            self.assertEqual(second["pointer"]["status"], "advanced")
            self.assertEqual(second["version"], 2)
            read = workflow.read(
                target_id="notes", logical_key="run-notes", mode="local",
                conn=conn, config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertEqual(read["content"],
                             NOTE_V2.rstrip("\n") + "\n")
        finally:
            conn.close()


class CrashRecoveryTests(unittest.TestCase):
    def _stopped_at(self, env, conn, state):
        """Publish NOTE_V1's intent/create up to (not including) `state`'s
        successor work — the crash point — by driving the pieces the
        workflow itself uses."""
        doc = prepare_document("notes", "run-notes", NOTE_V1)
        env.journal.record_intent(target_id="notes",
                                  logical_key="run-notes",
                                  locator=doc.locator, digest=doc.digest,
                                  namespace="user:global")
        if state in ("doc_verified", "pointer_queued"):
            from knowledge.documents import open_target
            open_target(env.config().targets["notes"]).create(doc)
            env.journal.mark(target_id="notes", logical_key="run-notes",
                             state="doc_verified", namespace="user:global")
        if state == "pointer_queued":
            env.journal.mark(target_id="notes", logical_key="run-notes",
                             state="pointer_queued",
                             namespace="user:global")
        return doc

    def test_resume_from_each_pending_state(self):
        for state in ("doc_pending", "doc_verified", "pointer_queued"):
            with self.subTest(state=state):
                env = _Env()
                conn = _open_rw(env.store_path)
                try:
                    doc = self._stopped_at(env, conn, state)
                    resumed = workflow.capture(
                        target_id="notes", logical_key="run-notes",
                        text=NOTE_V1, mode="local", conn=conn,
                        config=env.config(), journal=env.journal,
                        delivery=env.delivery)
                    self.assertTrue(resumed["ok"], resumed)
                    self.assertIn(resumed["pointer"]["status"],
                                  ("created", "noop"))
                    self.assertEqual(resumed["digest"], doc.digest)
                    entry = env.journal.entry_for("notes", "run-notes",
                                                  namespace="user:global")
                    self.assertEqual(entry.state, "applied")
                finally:
                    conn.close()

    def test_crash_after_link_before_applied(self):
        """Pointer landed but the verdict never reached the records —
        with the REALISTIC full staked intent (the probe's crash window):
        every retry reconciles (noop + applied); the stale stake is never
        replayed against the pointer its own attempt already moved."""
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            doc = prepare_document("notes", "run-notes", NOTE_V1)
            env.journal.record_intent(target_id="notes",
                                      logical_key="run-notes",
                                      locator=doc.locator,
                                      digest=doc.digest,
                                      namespace="user:global")
            env.journal.mark(target_id="notes", logical_key="run-notes",
                             state="doc_verified", namespace="user:global")
            env.journal.mark(target_id="notes", logical_key="run-notes",
                             state="pointer_queued",
                             namespace="user:global")
            env.delivery.set_intent(
                ref="knowledge:notes:run-notes", namespace="user:global",
                fields={"target": "notes", "key": "run-notes",
                        "namespace": "user:global", "digest": doc.digest,
                        "locator": doc.locator, "version": 1,
                        "expected_row_id": None, "row_id": None,
                        "state": "staked", "op_id": None, "staked": True})
            store_knowledge.link_pointer(
                conn, namespace="user:global", target="notes",
                key="run-notes", version=1, full_sha256=doc.digest,
                summary="s", locator=doc.locator, expected_row_id=None)
            for attempt in (1, 2):
                resumed = workflow.capture(
                    target_id="notes", logical_key="run-notes",
                    text=NOTE_V1, mode="local", conn=conn,
                    config=env.config(), journal=env.journal,
                    delivery=env.delivery)
                self.assertTrue(resumed["ok"], "retry %d: %r"
                                % (attempt, resumed))
                self.assertEqual(resumed["pointer"]["status"], "noop")
                self.assertEqual(resumed["journal_state"], "applied")
            self.assertEqual(
                env.journal.entry_for("notes", "run-notes",
                                      namespace="user:global").state,
                "applied")
            rows = conn.execute(
                "SELECT count(*) c FROM memory WHERE source_ref LIKE "
                "'knowledge:%' AND superseded_at IS NULL").fetchone()
            self.assertEqual(rows["c"], 1)  # exactly one live pointer row
        finally:
            conn.close()


class LocalCasTests(unittest.TestCase):
    """The pointer CAS laws, driven through the workflow's own handler."""

    def test_initial_create_refused_when_pointer_exists(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            doc = prepare_document("notes", "run-notes", NOTE_V1)
            store_knowledge.link_pointer(
                conn, namespace="user:global", target="notes",
                key="run-notes", version=1, full_sha256=doc.digest,
                summary="s", locator=doc.locator, expected_row_id=None)
            # A workflow first-create with a DIFFERENT key digest staked
            # against the existing pointer must surface cas_stale, not
            # silently win. (Same identity, same digest would be noop.)
            with self.assertRaises(
                    store_knowledge.KnowledgePointerCasError):
                store_knowledge.link_pointer(
                    conn, namespace="user:global", target="notes",
                    key="run-notes", version=2,
                    full_sha256=prepare_document(
                        "notes", "run-notes", NOTE_V2).digest,
                    summary="s2", expected_row_id=None)
        finally:
            conn.close()

    def test_lost_cas_race_only_one_advance_wins(self):
        """Two writers stake the SAME expected row: exactly one advance
        lands; the loser gets a stale CAS with nothing written."""
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            v1 = prepare_document("notes", "run-notes", NOTE_V1)
            created = store_knowledge.link_pointer(
                conn, namespace="user:global", target="notes",
                key="run-notes", version=1, full_sha256=v1.digest,
                summary="s", locator=v1.locator, expected_row_id=None)
            self.assertEqual(created["status"], "created")
            stake = created["row_id"]
            a = prepare_document("notes", "run-notes",
                                 "advance A body\n")
            b = prepare_document("notes", "run-notes",
                                 "advance B body\n")
            first = store_knowledge.link_pointer(
                conn, namespace="user:global", target="notes",
                key="run-notes", version=2, full_sha256=a.digest,
                summary="a", locator=a.locator, expected_row_id=stake)
            self.assertEqual(first["status"], "advanced")
            with self.assertRaises(
                    store_knowledge.KnowledgePointerCasError):
                store_knowledge.link_pointer(
                    conn, namespace="user:global", target="notes",
                    key="run-notes", version=3, full_sha256=b.digest,
                    summary="b", locator=b.locator,
                    expected_row_id=stake)
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.full_sha256, a.digest)
        finally:
            conn.close()


class WithdrawalWindowTests(unittest.TestCase):
    """#632: a secret rescan withdraws the pointer while a local capture or a
    retry runs.  The withdrawn text must not come back without the owner, and
    the next command must work."""

    WHO = {"target_id": "notes", "logical_key": "run-notes"}

    class _Stop(BaseException):
        """The process ends here."""

    def _fresh(self):
        self.env = _Env()
        self.conn = _open_rw(self.env.store_path)
        self.addCleanup(self.conn.close)

    def _run(self, command, **extra):
        return command(
            **self.WHO, mode="local", conn=self.conn,
            config=self.env.config(), journal=self.env.journal,
            delivery=self.env.delivery, **extra)

    def _save(self, text):
        return self._run(workflow.capture, text=text)

    def _live(self):
        return store_knowledge.get_pointer(
            self.conn, "user:global", "notes", "run-notes")

    def _latest(self):
        return self.env.journal.entry_for(
            "notes", "run-notes", namespace="user:global")

    def _end_pointer(self, withdraw=True):
        other = _open_rw(self.env.store_path)
        try:
            row_id = store_knowledge.get_pointer(
                other, "user:global", "notes", "run-notes").row_id
            other.execute("BEGIN IMMEDIATE")
            if withdraw:
                self.assertTrue(store_knowledge.quarantine_pointer_row(
                    other, row_id, reason="test rescan"))
            else:
                other.execute(
                    "UPDATE memory SET superseded_at=?, supersede_reason=? "
                    "WHERE id=?", ("2026-01-01T00:00:00Z", "moved", row_id))
            other.commit()
        finally:
            other.close()

    def _meanwhile(self, name, event):
        """Run ``event`` just before the journal entry (behind the first
        look at the pointer) or just before the link transaction."""
        owner = (self.env.journal if name == "record_intent"
                 else store_knowledge)
        original = getattr(owner, name)

        def interrupted(*args, **kwargs):
            event()
            return original(*args, **kwargs)

        return mock.patch.object(owner, name, interrupted)

    def _stopped_before_link(self, text):
        def stop():
            raise self._Stop
        with self._meanwhile("link_pointer", stop), \
                self.assertRaises(self._Stop):
            self._save(text)

    def _link_as_other(self, text, version):
        note = prepare_document("notes", "run-notes", text)
        store_knowledge.link_pointer(
            self.conn, namespace="user:global", target="notes",
            key="run-notes", version=version, full_sha256=note.digest,
            summary="s", locator=note.locator, expected_row_id=None)

    def test_same_text_is_reported_as_retired(self):
        for crashed, window in ((False, "record_intent"),
                                (True, "record_intent"),
                                (True, "link_pointer")):
            with self.subTest(crashed=crashed, window=window):
                self._fresh()
                if crashed:
                    # Linked, but stopped before its records: the stake with
                    # no expected row is still there.
                    self._stopped_before_link(NOTE_V1)
                    self._link_as_other(NOTE_V1, 1)
                else:
                    self._save(NOTE_V1)
                with self._meanwhile(window, self._end_pointer):
                    reply = self._save(NOTE_V1)
                self.assertIsNone(self._live(), "withdrawn text is live")
                self.assertFalse(reply["ok"], reply)
                self.assertEqual(reply["pointer"]["status"], "retired")
                self.assertEqual(reply["previous_note"], "retired")
                self.assertIn("knowledge reconcile",
                              reply["next_actions"][0])
                self.assertIn(self._latest().state,
                              ("applied", "quarantined"))
                # Nothing relinks it later, and new text is not blocked.
                self.assertEqual(
                    self._save(NOTE_V1)["pointer"]["status"], "retired")
                self.assertFalse(self._run(workflow.retry)["ok"])
                self.assertIsNone(self._live())
                fresh = self._save(NOTE_V2)
                self.assertTrue(fresh["ok"], fresh)
                self.assertEqual(fresh["version"], 2)

    def test_retired_reply_names_the_withdrawn_version(self):
        self._fresh()
        self._save(NOTE_V1)
        self._save(NOTE_V2)
        with self._meanwhile("record_intent", self._end_pointer):
            reply = self._save(NOTE_V2)
        self.assertEqual((reply["pointer"]["status"], reply["version"]),
                         ("retired", 2))
        self.assertEqual(self._save(NOTE_V2)["version"], 2)

    def test_retry_when_its_expected_row_is_withdrawn(self):
        """The stake names a live row, and that row is withdrawn before or
        during the retry: other text must not end without a next step."""
        for during in (False, True):
            with self.subTest(during=during):
                self._fresh()
                self._save(NOTE_V1)
                row_id = self._live().row_id

                def lose():
                    raise store_knowledge.KnowledgePointerCasError("lost")

                with self._meanwhile("link_pointer", lose):
                    self.assertEqual(
                        self._save(NOTE_V2)["pointer"]["status"], "cas_stale")
                if during:
                    with self._meanwhile("link_pointer", self._end_pointer):
                        reply = self._run(workflow.retry)
                    self.assertFalse(reply["ok"], reply)
                    self.assertIn("retry again", reply["error"])
                    self.assertIsNone(self._live())
                else:
                    self._end_pointer()
                landed = self._run(workflow.retry)
                self.assertTrue(landed["ok"], landed)
                self.assertEqual(self._live().version, 2)
                # The receipt keeps the stake that it settled.
                receipt = self.env.delivery.receipts()[landed["op_id"]]
                self.assertEqual(receipt["expected_row_id"], row_id)

    def test_new_text_takes_the_next_version(self):
        for window in ("record_intent", "link_pointer"):
            for then in ("retry", "other text"):
                with self.subTest(window=window, then=then):
                    self._fresh()
                    self._save(NOTE_V1)
                    with self._meanwhile(window, self._end_pointer):
                        reply = self._save(NOTE_V2)
                    self.assertIsNone(self._live(), "the version restarted")
                    self.assertEqual(reply["pointer"]["status"], "cas_stale")
                    self.assertEqual(reply["journal_state"], "quarantined")
                    self.assertEqual(reply.get("next_actions"),
                                     ["run knowledge retry"])
                    if then == "retry":
                        text = NOTE_V2
                        landed = self._run(workflow.retry)
                    else:
                        text = NOTE_V2 + "one more line\n"
                        landed = self._save(text)
                    self.assertTrue(landed["ok"], landed)
                    live = self._live()
                    self.assertEqual(
                        (live.version, live.full_sha256),
                        (2, prepare_document(
                            "notes", "run-notes", text).digest))

    def test_stake_on_a_withdrawn_row_is_not_reused(self):
        self._fresh()
        self._save(NOTE_V1)
        self._stopped_before_link(NOTE_V2)
        self._end_pointer()
        reply = self._save(NOTE_V2)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual((reply["pointer"]["status"], reply["version"]),
                         ("created", 2))

    def test_ordinary_orphan_still_links(self):
        for window in ("record_intent", "link_pointer"):
            with self.subTest(window=window):
                self._fresh()
                self._stopped_before_link(NOTE_V1)
                self._link_as_other(NOTE_V1, 1)
                with self._meanwhile(
                        window, lambda: self._end_pointer(withdraw=False)):
                    reply = self._save(NOTE_V1)
                self.assertTrue(reply["ok"], reply)
                self.assertEqual(reply["pointer"]["status"], "created")

    def test_retry_does_not_bring_withdrawn_text_back(self):
        for live_text, during in ((NOTE_V1, False), (NOTE_V1, True),
                                  (NOTE_V2, True)):
            with self.subTest(same=live_text == NOTE_V1, during=during):
                self._fresh()
                self._stopped_before_link(NOTE_V1)
                self._link_as_other(live_text, 3)
                self.assertEqual(
                    self._save(NOTE_V1)["pointer"]["status"], "cas_stale")
                if during:
                    with self._meanwhile("link_pointer", self._end_pointer):
                        reply = self._run(workflow.retry)
                else:
                    self._end_pointer()
                    reply = self._run(workflow.retry)
                self.assertIsNone(self._live(), "the retry linked")
                self.assertFalse(reply["ok"], reply)
                if live_text == NOTE_V1:
                    self.assertEqual(reply["pointer"]["status"], "retired")
                    self.assertIn("knowledge reconcile",
                                  reply["next_actions"][0])
                    self.assertFalse(self._run(workflow.retry)["ok"])
                    self.assertIsNone(self._live())
                else:
                    self.assertIn("retry again", reply["error"])
                    self.assertTrue(self._run(workflow.retry)["ok"])

    # -- an older withdrawn version

    @staticmethod
    def _once(event):
        """``event`` can use the command that it interrupts."""
        calls = []

        def run():
            if not calls:
                calls.append(1)
                event()
        return run

    def _digest(self, text):
        return prepare_document("notes", "run-notes", text).digest

    def _records(self):
        return (sorted(p.name for p in self.env.vault.rglob("*.md")),
                self.env.journal.entries(), self.env.delivery.snapshot())

    def _older_reply(self, reply, version=1):
        self.assertFalse(reply["ok"], reply)
        self.assertEqual((reply["pointer"]["status"], reply["version"]),
                         ("retired", version))
        # Reconcile restores the newest withdrawal only.
        actions = " ".join(reply["next_actions"])
        self.assertNotIn("reconcile", actions)
        self.assertIn("changed text", actions)

    def test_older_withdrawn_text_is_refused(self):
        """Version 1 was withdrawn and version 2 was published after it."""
        for newer_is_live in (True, False):
            with self.subTest(newer_is_live=newer_is_live):
                self._fresh()
                first = self._save(NOTE_V1)
                self._end_pointer()
                self.assertEqual(self._save(NOTE_V2)["version"], 2)
                if not newer_is_live:
                    self._end_pointer()
                self.env.vault.joinpath(
                    *first["locator"].split("/")).unlink()
                before = self._records()
                reply = self._save(NOTE_V1)
                live = self._live()
                self.assertEqual(live and live.version,
                                 2 if newer_is_live else None)
                self._older_reply(reply)
                self.assertIs(reply["doc_published"], False)
                self.assertEqual(self._records(), before, "a refusal wrote")
                # The advice works.
                self.assertEqual(
                    self._save(NOTE_V1 + "changed\n")["version"], 3)

    def test_older_withdrawn_text_ends_its_unfinished_entry(self):
        self._fresh()
        self._stopped_before_link(NOTE_V1)
        self._link_as_other(NOTE_V1, 1)
        self._end_pointer()
        self._link_as_other(NOTE_V2, 2)
        self._older_reply(self._save(NOTE_V1))
        self.assertEqual(self._latest().state, "quarantined")
        self.assertEqual(self._save(NOTE_V1 + "changed\n")["version"], 3)

    def test_older_withdrawn_text_during_a_capture(self):
        """Withdrawn and replaced between the two looks at the pointer, or
        just before the link."""
        def replace():
            self._end_pointer()
            self._link_as_other(NOTE_V2, 2)

        for name in ("record_intent", "link_pointer"):
            with self.subTest(before=name):
                self._fresh()
                first = self._save(NOTE_V1)
                # An unchanged note would end before the link.
                self.env.vault.joinpath(
                    *first["locator"].split("/")).unlink()
                with self._meanwhile(name, self._once(replace)):
                    reply = self._save(NOTE_V1)
                self.assertEqual(self._live().full_sha256,
                                 self._digest(NOTE_V2))
                self._older_reply(reply)

    def test_retry_of_an_older_withdrawn_text(self):
        for newer_is_live in (True, False):
            with self.subTest(newer_is_live=newer_is_live):
                self._fresh()
                self._stopped_before_link(NOTE_V1)
                self._link_as_other(NOTE_V1, 3)
                self.assertEqual(
                    self._save(NOTE_V1)["pointer"]["status"], "cas_stale")
                self._end_pointer()
                self._link_as_other(NOTE_V2, 4)
                if not newer_is_live:
                    self._end_pointer()
                reply = self._run(workflow.retry)
                live = self._live()
                self.assertEqual(live and live.version,
                                 4 if newer_is_live else None)
                self.assertFalse(reply["ok"], reply)
                self.assertEqual(reply["pointer"]["status"], "retired")
                self.assertIn("changed text", reply["next_actions"][0])

    def test_restored_text_is_not_an_older_withdrawal(self):
        """The owner brought it back, so its later replacement is normal."""
        self._fresh()
        self._save(NOTE_V1)
        self._end_pointer()
        self._link_as_other(NOTE_V1, 1)
        self.assertEqual(self._save(NOTE_V1)["pointer"]["status"], "noop")
        self.assertEqual(self._save(NOTE_V2)["version"], 2)
        again = self._save(NOTE_V1)
        self.assertEqual((again["pointer"]["status"], again["version"]),
                         ("advanced", 3))

    # -- a restore next to a capture of new text

    def test_restore_during_a_capture_of_new_text_wins(self):
        for resumed in (True, False):
            with self.subTest(resumed=resumed):
                self._fresh()
                self._save(NOTE_V1)
                self._end_pointer()
                if resumed:
                    self._stopped_before_link(NOTE_V2)
                with self._meanwhile("record_intent", self._once(
                        lambda: self._link_as_other(NOTE_V1, 1))):
                    reply = self._save(NOTE_V2)
                self.assertEqual(
                    (self._live().version, self._live().full_sha256),
                    (1, self._digest(NOTE_V1)), "the restore was replaced")
                self.assertEqual(reply["pointer"]["status"], "cas_stale")
                self.assertFalse(self._run(workflow.retry)["ok"])
                # The way out that the reply names.
                self.assertIn("live version", reply["next_actions"][0])
                self.assertTrue(self._save(NOTE_V1)["ok"])
                landed = self._save(NOTE_V2)
                self.assertEqual((landed["pointer"]["status"],
                                  landed["version"]), ("advanced", 2))

    # -- two captures at the same time

    def _intent(self):
        return self.env.delivery.get_intent(
            "knowledge:notes:run-notes", namespace="user:global")

    def test_two_captures_of_the_same_text(self):
        """The other one took the stake first: both replies are true, and one
        row is linked."""
        for earlier in (False, True):
            for finished in (False, True):
                with self.subTest(earlier=earlier, finished=finished):
                    self._fresh()
                    if earlier:
                        self._save(NOTE_V1)
                    other = (self._save if finished
                             else self._stopped_before_link)
                    kept = []

                    def run():
                        other(NOTE_V2)
                        kept.append(self._intent())

                    event = self._once(run)
                    set_intent = self.env.delivery.set_intent

                    def late(**kwargs):
                        event()
                        return set_intent(**kwargs)

                    with mock.patch.object(
                            self.env.delivery, "set_intent", late):
                        reply = self._save(NOTE_V2)
                    self.assertTrue(reply["ok"], reply)
                    self.assertNotIn("warning", reply)
                    self.assertEqual(reply["version"], 2 if earlier else 1)
                    self.assertEqual(self._live().full_sha256,
                                     self._digest(NOTE_V2))
                    self.assertEqual(self._latest().state, "applied")
                    self.assertEqual(self._intent()["row_id"],
                                     self._live().row_id)
                    want = kept[0]
                    if not finished:
                        # This capture landed the stake of the other one: the
                        # end state is new, and the stake itself is not.
                        want = {**want, "row_id": self._live().row_id,
                                "state": "advanced" if earlier else "created",
                                "staked": False,
                                "updated_at": self._intent()["updated_at"]}
                    self.assertEqual(self._intent(), want,
                                     "the record was replaced")
                    self.assertIs(self._save(NOTE_V2)["unchanged"], True)

    def _same_text_with_another_stake(self, owner, name, before, finished):
        """``before`` moves the pointer while a capture of NOTE_V2 runs, and
        then another capture of that text stakes what it sees.  Returns the
        reply, or the refusal, of the first one."""
        other = self._save if finished else self._stopped_before_link
        kept = []

        def run():
            before()
            other(NOTE_V2)
            kept.append((self._intent(), self.env.journal.entries()))

        event, original = self._once(run), getattr(owner, name)

        def late(*args, **kwargs):
            event()
            return original(*args, **kwargs)

        with mock.patch.object(owner, name, late):
            try:
                reply = self._save(NOTE_V2)
            except workflow.WorkflowError as exc:
                reply = str(exc)
        with self.subTest("record"):
            self.assertEqual(self._intent(), kept[0][0])
        with self.subTest("journal"):
            self.assertEqual(self.env.journal.entries(), kept[0][1])
        # The other capture is not disturbed: it can still land its stake.
        landed = self._save(NOTE_V2)
        self.assertEqual((landed["ok"], landed["version"]), (True, 2), landed)
        self.assertIs(landed.get("unchanged", False), finished)
        return reply

    def test_same_text_staked_on_a_restored_row(self):
        """First stake: no pointer.  Then a restore, and the other capture
        stakes the restored row."""
        for finished in (False, True):
            with self.subTest(finished=finished):
                self._fresh()
                self._save(NOTE_V1)
                self._end_pointer()
                reply = self._same_text_with_another_stake(
                    self.env.delivery, "set_intent",
                    lambda: self._link_as_other(NOTE_V1, 1), finished)
                self.assertIn("nothing was published", reply)

    def test_same_text_staked_after_a_withdrawal(self):
        """First stake: the live row.  Then it is withdrawn, and the other
        capture stakes "no pointer"."""
        for finished in (False, True):
            with self.subTest(finished=finished):
                self._fresh()
                self._save(NOTE_V1)
                reply = self._same_text_with_another_stake(
                    store_knowledge, "link_pointer", self._end_pointer,
                    finished)
                self.assertEqual(reply["pointer"]["status"],
                                 "noop" if finished else "cas_stale")
                if not finished:
                    self.assertEqual(reply["journal_state"], "pointer_queued")
                    self.assertIn("another capture", reply["warning"])
                    self.assertEqual(reply["next_actions"],
                                     ["repeat this capture"])

    def _follow(self, reply, text):
        """Do what each reply says, until ``text`` is live."""
        aside = "to keep the pending version: move the edited file to " \
            "another name, then "
        for _ in range(6):
            if reply["ok"]:
                break
            step = (reply.get("next_actions") or [reply.get("error")])[-1]
            if step.startswith(aside):
                path = self.env.vault.joinpath(
                    *reply["conflict"]["locator"].split("/"))
                os.replace(path, path.with_name("my-edit.md"))
                step = step[len(aside):]
            if step == "run knowledge retry":
                reply = self._run(workflow.retry)
                continue
            self.assertIn(step, (self.REPEAT, self.AGAIN, self.LIVE), reply)
            if step == self.LIVE:
                live = self._live().full_sha256
                self._lands(next(t for t in (NOTE_V1, NOTE_V2, NOTE_V3)
                                 if self._digest(t) == live))
            reply = self._save(text)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(self._live().full_sha256, self._digest(text))
        self.assertIs(self._save(text)["unchanged"], True)

    def test_steps_when_the_same_text_has_another_stake(self):
        """The first capture staked the live row.  Then the row is withdrawn,
        and the other capture stakes "no pointer" and stops.  Each way in
        which the first one can fail leaves the records to the other one."""
        for status, window in (("cas_stale", "link_pointer"),
                               ("edit", "prepare_link_pointer_embedding"),
                               ("conflict", "link_pointer")):
            with self.subTest(status=status):
                self._fresh()
                path = self._note_path(self._save(NOTE_V1))
                kept = []

                def event(_status=status, _path=path, _kept=kept):
                    self._end_pointer()
                    self._stopped_before_link(NOTE_V2)
                    _kept.append((self._intent(), self.env.journal.entries()))
                    if _status == "edit":
                        _path.write_bytes(b"typed in an editor\n")
                    if _status == "conflict":
                        raise store_knowledge.KnowledgePointerConflict("test")

                with self._meanwhile(window, self._once(event)):
                    reply = self._save(NOTE_V2)
                self.assertEqual(reply["pointer"]["status"],
                                 "conflict" if status == "edit" else status)
                self.assertEqual(
                    (self._intent(), self.env.journal.entries()), kept[0],
                    "the records of the other capture were changed")
                self.assertIn("another capture", reply["warning"])
                self._follow(reply, NOTE_V2)
                self.assertEqual(self._live().version, 2)

    def test_same_text_goes_on_after_the_first_one_ended(self):
        """The same start, but the other capture does not stop: it links when
        the first one has ended."""
        self._fresh()
        self._save(NOTE_V1)
        first_staked, other_staked = threading.Event(), threading.Event()
        link, ended = store_knowledge.link_pointer, []

        def first_capture():
            conn = _open_rw(self.env.store_path)
            try:
                ended.append(workflow.capture(
                    **self.WHO, mode="local", conn=conn, text=NOTE_V2,
                    config=self.env.config(), journal=self.env.journal,
                    delivery=self.env.delivery))
            finally:
                conn.close()

        first = threading.Thread(target=first_capture, daemon=True)

        def late(*args, **kwargs):
            if threading.current_thread() is first:
                first_staked.set()
                other_staked.wait(60)
            else:
                other_staked.set()
                first.join(60)
            return link(*args, **kwargs)

        with mock.patch.object(store_knowledge, "link_pointer", late):
            first.start()
            self.assertTrue(first_staked.wait(60))
            self._end_pointer()
            try:
                other = self._save(NOTE_V2)
            finally:
                other_staked.set()
                first.join(60)
        self.assertEqual((other["ok"], other["version"]), (True, 2), other)
        self.assertEqual(other["journal_state"], "applied")
        self.assertNotIn("warning", other)
        self.assertEqual(ended[0]["pointer"]["status"], "cas_stale")
        self._follow(ended[0], NOTE_V2)
        self.assertEqual(self._live().version, 2)

    def _stakes_over(self, text, other_text):
        """A capture of ``other_text`` stakes when this one has passed the
        journal.  This one stakes over it, and the other one links first.
        Returns both replies."""
        other_staked, staked = threading.Event(), threading.Event()
        link = store_knowledge.link_pointer
        get_intent, replies = self.env.delivery.get_intent, []

        def other_capture():
            conn = _open_rw(self.env.store_path)
            try:
                replies.append(workflow.capture(
                    **self.WHO, mode="local", conn=conn, text=other_text,
                    config=self.env.config(), journal=self.env.journal,
                    delivery=self.env.delivery))
            finally:
                conn.close()

        other = threading.Thread(target=other_capture, daemon=True)
        start = self._once(other.start)

        def late_look(*args, **kwargs):
            if threading.current_thread() is not other:
                start()
                other_staked.wait(60)
            return get_intent(*args, **kwargs)

        def late_link(*args, **kwargs):
            if threading.current_thread() is other:
                other_staked.set()
                staked.wait(60)
            else:
                staked.set()
                other.join(60)
            return link(*args, **kwargs)

        with mock.patch.object(self.env.delivery, "get_intent", late_look), \
                mock.patch.object(store_knowledge, "link_pointer", late_link):
            try:
                reply = self._save(text)
            finally:
                staked.set()
                other.join(60)
        self.assertEqual(len(replies), 1, "the other capture did not end")
        return reply, replies[0]

    def test_repeat_that_loses_to_other_text_can_land(self):
        """The journal entry of the repeated text has ended, so a retry
        cannot use its stake.  The next capture must not use it either."""
        self._fresh()
        self._save(NOTE_V1)
        reply, other = self._stakes_over(NOTE_V1, NOTE_V2)
        self.assertEqual((other["ok"], other["version"]), (True, 2), other)
        self.assertEqual((reply["pointer"]["status"], reply["journal_state"]),
                         ("cas_stale", None))
        self.assertFalse(self._run(workflow.retry)["ok"])
        self.assertEqual(reply.get("next_actions"), [self.AGAIN])
        self._follow(reply, NOTE_V1)
        self.assertEqual(self._live().version, 3)

    def test_same_text_landed_as_a_later_version(self):
        """After a withdrawal: this capture stakes version 2, other text
        takes that number, and a capture of the same text lands version 3."""
        self._fresh()
        self._save(NOTE_V1)
        self._end_pointer()

        def others():
            self.assertEqual(self._lands(NOTE_V3), 2)
            self.assertEqual(self._lands(NOTE_V2), 3)

        with self._meanwhile("record_intent", self._once(others)):
            reply = self._save(NOTE_V2)
        self.assertEqual((reply["pointer"]["status"], reply["journal_state"]),
                         ("cas_stale", "applied"))
        self.assertEqual(reply.get("next_actions"), [self.AGAIN])
        again = self._save(NOTE_V2)
        self.assertEqual((again["pointer"]["status"], again["version"]),
                         ("noop", 3))
        self._follow(reply, NOTE_V2)

    def test_stale_stake_of_an_unfinished_capture_names_a_step(self):
        """The fixed stake is kept, and a retry cannot land it."""
        self._fresh()
        row_id = self._save(NOTE_V1)["pointer"]["row_id"]
        self._stopped_before_link(NOTE_V2)
        other = prepare_document("notes", "run-notes", NOTE_V3)
        store_knowledge.link_pointer(
            self.conn, namespace="user:global", target="notes",
            key="run-notes", version=2, full_sha256=other.digest,
            summary="s", locator=other.locator, expected_row_id=row_id)
        reply = self._save(NOTE_V2)
        self.assertEqual((reply["pointer"]["status"], reply["journal_state"]),
                         ("cas_stale", "quarantined"))
        self.assertEqual(self._intent()["expected_row_id"], row_id)
        self.assertFalse(self._run(workflow.retry)["ok"])
        self.assertEqual(reply.get("next_actions"), [self.LIVE])
        self._follow(reply, NOTE_V2)
        self.assertEqual(self._live().version, 3)

    def test_same_text_staked_again_before_a_restore(self):
        """Both captures saw the withdrawal, and the other one wrote the
        stake again.  Each reply names a step that the journal accepts."""
        def event():
            self._stopped_before_link(NOTE_V2)
            self._link_as_other(NOTE_V1, 1)

        self._fresh()
        self._save(NOTE_V1)
        self._end_pointer()
        times = ("2027-01-01T00:00:%02dZ" % n for n in range(60))
        with mock.patch("knowledge.delivery._utc_now", lambda: next(times)):
            with self._meanwhile("link_pointer", self._once(event)):
                reply = self._save(NOTE_V2)
            self.assertEqual(reply["pointer"]["status"], "cas_stale")
            self.assertEqual(reply["journal_state"], "pointer_queued")
            self.assertIn("another capture", reply["warning"])
            self.assertEqual(reply["next_actions"], ["repeat this capture"])
            again = self._save(NOTE_V2)
        self.assertEqual((again["pointer"]["status"], again["journal_state"]),
                         ("cas_stale", "quarantined"))
        self.assertEqual(again["next_actions"], [self.LIVE])
        self.assertTrue(self._save(NOTE_V1)["ok"])
        self.assertEqual(self._lands(NOTE_V2), 2)

    # The steps of a reply, as the user reads them.
    OTHER = "if the other capture of this note is unfinished, repeat it"
    REPEAT = "repeat this capture"
    AGAIN = ("capture this text again if it must still replace the note")
    LIVE = ("capture the text of the live version under this key, then "
            "repeat this capture")
    MOVE = "move the edited file to another name; it keeps the edit"
    CHANGED = ("if the withdrawn text is still needed after that: capture a "
               "changed text under this key")

    def _lands(self, text):
        reply = self._save(text)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(self._live().full_sha256, self._digest(text))
        return reply["version"]

    def test_record_of_another_capture_is_kept(self):
        """A repeated capture has a terminal entry, so another text can start
        next to it.  The stake of that one must survive each reply."""
        def withdraw():
            self._end_pointer()
            self._stopped_before_link(NOTE_V2)

        def conflict():
            self._stopped_before_link(NOTE_V2)
            raise store_knowledge.KnowledgePointerConflict("test")

        for status, event, steps in (
                ("noop", lambda: self._stopped_before_link(NOTE_V2),
                 [self.OTHER]),
                ("cas_stale", lambda: self._save(NOTE_V2), [self.AGAIN]),
                ("retired", withdraw, [self.OTHER, self.CHANGED]),
                ("conflict", conflict, [self.OTHER, self.AGAIN])):
            with self.subTest(status=status):
                self._fresh()
                first = self._save(NOTE_V1)
                self.env.vault.joinpath(
                    *first["locator"].split("/")).unlink()
                kept = []

                def run():
                    try:
                        event()
                    finally:
                        kept.append(self._intent())

                with self._meanwhile("link_pointer", self._once(run)):
                    reply = self._save(NOTE_V1)
                self.assertEqual(kept[0]["digest"], self._digest(NOTE_V2))
                self.assertEqual(self._intent(), kept[0],
                                 "the record was replaced")
                self.assertEqual(reply["pointer"]["status"], status)
                self.assertIs(reply["ok"], status == "noop")
                self.assertIsNone(reply["journal_state"])
                self.assertIn("another capture", reply["warning"])
                self.assertEqual(reply["next_actions"], steps)
                # Each step works: the other capture has its own stake.
                self.assertEqual(self._lands(NOTE_V2), 2)
                if status == "retired":
                    self.assertEqual(self._lands(NOTE_V3), 3)
                elif len(steps) > 1 or status == "cas_stale":
                    self.assertEqual(self._lands(NOTE_V1), 3)

    def test_other_text_starts_between_two_journal_records(self):
        """The entry of a repeated text has ended, so the other capture can
        record its own one at any moment.  The live pointer is reported."""
        for state in ("doc_verified", "pointer_queued", "applied"):
            with self.subTest(before=state):
                self._fresh()
                self._note_path(self._save(NOTE_V1)).unlink()
                event = self._once(
                    lambda: self._stopped_before_link(NOTE_V2))
                mark = self.env.journal.mark

                def late(_state=state, _event=event, _mark=mark, **kwargs):
                    if kwargs["state"] == _state:
                        _event()
                    return _mark(**kwargs)

                with mock.patch.object(self.env.journal, "mark", late):
                    reply = self._save(NOTE_V1)
                self.assertEqual((reply["ok"], reply["pointer"]["status"]),
                                 (True, "noop"), reply)
                self.assertIsNone(reply["journal_state"])
                self.assertEqual(reply["next_actions"], [self.OTHER])
                self.assertEqual(self._latest().state, "pointer_queued")
                self.assertEqual(self._lands(NOTE_V2), 2)

    def test_ended_entry_of_this_text_is_not_passed_over(self):
        """An entry that somebody quarantined during the capture stops it,
        also when other text was recorded after that."""
        for then_other_text in (False, True):
            with self.subTest(then_other_text=then_other_text):
                self._fresh()

                def event(_other=then_other_text):
                    self.env.journal.mark(
                        **self.WHO, namespace="user:global",
                        state="quarantined")
                    if _other:
                        self._stopped_before_link(NOTE_V2)

                mark, event = workflow._journal_mark, self._once(event)

                def late(*args, _mark=mark, _event=event, **kwargs):
                    _event()
                    return _mark(*args, **kwargs)

                with mock.patch.object(workflow, "_journal_mark", late), \
                        self.assertRaises(workflow.WorkflowError):
                    self._save(NOTE_V1)
                self.assertIsNone(self._live(), "a stopped text was linked")

    def test_record_of_another_capture_after_the_link_landed(self):
        """The same text landed first, and then another text started."""
        def land_then_stake():
            self._save(NOTE_V1)
            self._stopped_before_link(NOTE_V2)

        self._fresh()
        with self._meanwhile("link_pointer", self._once(land_then_stake)):
            reply = self._save(NOTE_V1)
        self.assertTrue(reply["ok"], reply)
        self.assertIs(reply["pointer"]["reconciled_after_cas_stale"], True)
        self.assertIsNone(reply["journal_state"])
        self.assertIn("another capture", reply["warning"])
        other = self._save(NOTE_V2)
        self.assertEqual((other["ok"], other["version"]), (True, 2), other)

    def _note_path(self, reply):
        return self.env.vault.joinpath(*reply["locator"].split("/"))

    def test_steps_after_an_outside_edit_next_to_another_capture(self):
        """A second capture of the same text ends on the edit.  So a capture
        of the edited text can start before the first one looks."""
        for ended in (False, True):
            with self.subTest(ended=ended):
                self._fresh()
                path = self._note_path(self._save(NOTE_V1))
                kept = []

                def ends_on_an_edit(text, found, _path=path):
                    with self._meanwhile(
                            "prepare_link_pointer_embedding", self._once(
                                lambda: _path.write_bytes(found.encode()))):
                        self.assertEqual(
                            self._save(text)["pointer"]["status"], "conflict")

                def event(_ended=ended, _kept=kept):
                    ends_on_an_edit(NOTE_V2, NOTE_V3)
                    if _ended:
                        ends_on_an_edit(NOTE_V3, NOTE_V3 + "typed later\n")
                    else:
                        self._stopped_before_link(NOTE_V3)
                    _kept.append(self._intent())

                with self._meanwhile("prepare_link_pointer_embedding",
                                     self._once(event)):
                    reply = self._save(NOTE_V2)
                self.assertEqual(reply["pointer"]["status"], "conflict")
                self.assertEqual(kept[0]["digest"], self._digest(NOTE_V3))
                self.assertEqual(self._intent(), kept[0],
                                 "the record was replaced")
                self.assertIn("another capture", reply["warning"])
                self.assertIsNone(reply["journal_state"])
                aside = path.with_name("my-edit.md")
                if ended:
                    self.assertEqual(reply["next_actions"], [
                        "to keep the edit or a merge: save the wanted text in "
                        "the edited file, then capture that text under this "
                        "key",
                        "to keep the pending version: move the edited file to "
                        "another name, then repeat this capture"])
                    os.replace(path, aside)
                    self.assertEqual(self._lands(NOTE_V2), 2)
                else:
                    self.assertEqual(reply["next_actions"],
                                     [self.MOVE, self.OTHER, self.REPEAT])
                    os.replace(path, aside)
                    self.assertEqual(self._lands(NOTE_V3), 2)
                    self.assertEqual(self._lands(NOTE_V2), 3)

    def test_steps_when_the_edit_blocks_both_captures(self):
        """The other capture is refused too while the edited file is there,
        so its step cannot be the first one."""
        self._fresh()
        path = self._note_path(self._save(NOTE_V1))
        self._stopped_before_link(NOTE_V3)
        path.write_bytes(b"typed in an editor\n")
        for text, state in ((NOTE_V3, "pointer_queued"), (NOTE_V2, None)):
            reply = self._save(text)
            self.assertEqual((reply["pointer"]["status"],
                              reply["journal_state"]), ("conflict", state))
        self.assertEqual(reply["next_actions"],
                         [self.MOVE, self.OTHER, self.REPEAT])
        os.replace(path, path.with_name("my-edit.md"))
        self.assertEqual(self._lands(NOTE_V3), 2)
        self.assertEqual(self._lands(NOTE_V2), 3)

    def _restore(self):
        """``knowledge reconcile``: the preview, and then its token."""
        def run(**confirm):
            return workflow.reconcile(
                **self.WHO, conn=self.conn, config=self.env.config(),
                **confirm)

        sidecars = Path(self.env.tmp) / "knowledge"
        with mock.patch.object(workflow, "default_journal_path",
                               lambda: sidecars / "journal.json"), \
                mock.patch("knowledge.delivery.default_delivery_path",
                           lambda: sidecars / "delivery.json"):
            reply = run(confirm=run()["confirm"], apply=True)
        self.assertEqual((reply["ok"], reply["state"]), (True, "restored"),
                         reply)

    def _move_to_another_namespace(self):
        self.conn.execute(
            "UPDATE memory SET namespace='project:elsewhere' WHERE id=?",
            (self._live().row_id,))
        self.conn.commit()

    def test_steps_after_a_restore_next_to_another_capture(self):
        """The repeated text has a finished journal entry, so the owner can
        restore the withdrawn one, and then other text can start."""
        for started in (False, True):
            with self.subTest(started=started):
                self._fresh()
                self._save(NOTE_V1)
                self._end_pointer()
                self._save(NOTE_V2)
                self._move_to_another_namespace()
                kept = []

                def event(_started=started, _kept=kept):
                    self._restore()
                    if _started:
                        self._stopped_before_link(NOTE_V3)
                    _kept.append(self._intent())

                with self._meanwhile("link_pointer", self._once(event)):
                    reply = self._save(NOTE_V2)
                self.assertEqual(reply["pointer"]["status"], "cas_stale")
                self.assertEqual(self._live().full_sha256,
                                 self._digest(NOTE_V1), "the restore was lost")
                self.assertEqual(self._intent(), kept[0],
                                 "the record was replaced")
                self.assertIn("another capture", reply["warning"])
                self.assertEqual(
                    reply["next_actions"],
                    [self.OTHER, self.AGAIN] if started else [self.AGAIN])
                if started:
                    self.assertEqual(self._lands(NOTE_V3), 2)
                self.assertEqual(self._lands(NOTE_V2), 3 if started else 2)

    # -- knowledge retry

    def _quarantined_stake(self):
        """NOTE_V1 is live, and NOTE_V2 waits for ``knowledge retry``."""
        def lose_the_race():
            raise store_knowledge.KnowledgePointerCasError("lost")

        self._fresh()
        self._save(NOTE_V1)
        with self._meanwhile("link_pointer", lose_the_race):
            return self._save(NOTE_V2)

    def test_retry_reports_an_outside_edit_of_its_own_file(self):
        recorded = NOTE_V2.encode("utf-8")
        for name, found in (
                ("oversized", b"x" * (MAX_CONTENT_BYTES + 1)),
                ("edited", b"typed in an editor\n"),
                ("line ends", recorded.replace(b"\n", b"\r\n"))):
            with self.subTest(name):
                pending = self._quarantined_stake()
                path = self._note_path(pending)
                path.write_bytes(found)
                before = self._records()
                reply = self._run(workflow.retry)
                self.assertIs(reply["ok"], False)
                self.assertEqual(
                    (reply.get("pointer") or {}).get("status"), "conflict",
                    reply)
                self.assertEqual(reply["pointer"]["reason"], "external-edit")
                digest = self._digest(NOTE_V2)
                self.assertEqual(reply["conflict"], {
                    "locator": pending["locator"],
                    "expected_digest": digest,
                    "actual_digest": (None if name == "oversized"
                                      else content_digest(found)),
                    "pending": {"locator": pending["locator"],
                                "digest": digest, "version": 2}})
                self.assertEqual(
                    reply["next_actions"][-1],
                    "to keep the pending version: move the edited file to "
                    "another name, then put the recorded text in its place "
                    "and run knowledge retry again")
                # A change of line ends has no text to keep.
                self.assertEqual(len(reply["next_actions"]),
                                 1 if name == "line ends" else 2)
                self.assertEqual(self._records(), before, "a refusal wrote")
                os.replace(path, path.with_name("my-edit.md"))
                path.write_bytes(recorded)
                self.assertTrue(self._run(workflow.retry)["ok"])

    def test_retry_of_an_oversized_note_at_another_kind_of_target(self):
        """Only a file in a vault can be edited outside zmem."""
        def too_large(_locator):
            raise OversizedError("test")

        self._quarantined_stake()
        with mock.patch.object(
                workflow, "_require_target",
                lambda *_args: SimpleNamespace(kind="http")), \
                mock.patch("knowledge.documents.open_target",
                           lambda *_args: SimpleNamespace(read=too_large)):
            reply = self._run(workflow.retry)
        self.assertIs(reply["ok"], False)
        self.assertIn("could not be read back", reply["error"])
        self.assertNotIn("conflict", reply)

    def test_retry_reports_that_another_capture_owns_the_record(self):
        """Other text can start at any moment: the entry that the retry uses
        has ended.  The link is live, and the other stake survives."""
        for stopped_once in (False, True):
            for window in ("link_pointer", "record_retry"):
                with self.subTest(stopped_once=stopped_once, window=window):
                    self._quarantined_stake()
                    if stopped_once:
                        link = store_knowledge.link_pointer

                        def stop_after(*args, _link=link, **kwargs):
                            _link(*args, **kwargs)
                            raise self._Stop

                        with mock.patch.object(
                                store_knowledge, "link_pointer",
                                stop_after), self.assertRaises(self._Stop):
                            self._run(workflow.retry)
                    kept = []

                    def event(_kept=kept):
                        self._stopped_before_link(NOTE_V3)
                        _kept.append(self._intent())

                    owner = (self.env.journal if window == "record_retry"
                             else store_knowledge)
                    event, original = self._once(event), getattr(owner, window)

                    def late(*args, _event=event, _original=original,
                             **kwargs):
                        _event()
                        return _original(*args, **kwargs)

                    with mock.patch.object(owner, window, late):
                        reply = self._run(workflow.retry)
                    self.assertEqual(
                        (reply["ok"], reply["pointer"]["status"],
                         reply["journal_state"]),
                        (True, "noop" if stopped_once else "applied",
                         "applied"), reply)
                    self.assertEqual(self._live().full_sha256,
                                     self._digest(NOTE_V2))
                    self.assertEqual(self._intent(), kept[0],
                                     "the record was replaced")
                    self.assertIn("another capture", reply.get("warning", ""))
                    self.assertEqual(reply["next_actions"], [self.OTHER])
                    self._follow(self._save(NOTE_V3), NOTE_V3)
                    self.assertEqual(self._live().version, 3)

    def test_moved_pointer_is_not_called_withdrawn(self):
        """A namespace move takes the live row away.  The older withdrawal
        that it uncovers did not happen during this capture."""
        self._fresh()
        self._save(NOTE_V1)
        self._end_pointer()
        self._save(NOTE_V2)

        def move():
            self.conn.execute(
                "UPDATE memory SET namespace='project:elsewhere' "
                "WHERE id=?", (self._live().row_id,))
            self.conn.commit()

        with self._meanwhile("record_intent", move):
            reply = self._save(NOTE_V2)
        self.assertEqual(reply["pointer"]["status"], "cas_stale", reply)
        self.assertIn("namespace move", reply["pointer"]["detail"])
        self.assertEqual(reply["next_actions"], ["repeat this capture"])
        landed = self._save(NOTE_V2)
        self.assertEqual((landed["pointer"]["status"], landed["version"]),
                         ("created", 2))


class RemoteModeLawTests(unittest.TestCase):
    def test_old_hub_no_enqueue_no_local_store(self):
        env = _Env()
        result = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=_UnsupportedHub())
        # Honesty law: the version IS published, but the WORKFLOW is not
        # complete — ok/completed stay false for a pending pointer.
        self.assertFalse(result["ok"])
        self.assertFalse(result["completed"])
        self.assertTrue(result["doc_published"])
        self.assertEqual(result["pointer"]["status"], "pending")
        self.assertEqual(result["pointer"]["reason"], "hub-unsupported")
        self.assertFalse(result["pointer"]["enqueued"])
        # Capability BEFORE queue: nothing was enqueued.
        self.assertEqual(env.delivery.pending(), [])
        # The target-side publication happened (immutable version exists).
        self.assertTrue(list(env.vault.rglob("*.md")))
        # Journal holds the in-flight attempt at doc_verified.
        self.assertEqual(
            env.journal.entry_for("notes", "run-notes",
                                  namespace="user:global").state,
            "doc_verified")
        # MODE LAW: no local store file was created by the remote capture.
        # (env.store_path exists because _Env initialized it for OTHER
        # tests' isolation; remote capture itself never opened it — pinned
        # by the CLI test below against a clean data dir.)

    def test_unreachable_hub_pending(self):
        env = _Env()
        result = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=_UnreachableHub())
        self.assertFalse(result["ok"])
        self.assertFalse(result["completed"])
        self.assertTrue(result["doc_published"])
        self.assertEqual(result["pointer"]["status"], "pending")
        self.assertEqual(result["pointer"]["reason"], "hub-unreachable")
        self.assertEqual(env.delivery.pending(), [])


class CliContractTests(unittest.TestCase):
    """The real store.py subprocess against a scratch data dir + vault."""

    def _run(self, tmp: str, *argv: str, stdin: str | None = None):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ZMEM_")}
        env.update({
            "ZMEM_HOME": str(REPO_ROOT),
            "ZMEM_STORE": os.path.join(tmp, "store.sqlite"),
            "ZMEM_DATA": tmp,
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONIOENCODING": "utf-8",
        })
        return subprocess.run(
            [sys.executable, str(STORE_PY), "knowledge", *argv],
            capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            timeout=180,
            input=stdin)

    def test_end_to_end_cli(self):
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-cli-")
        vault = Path(tmp) / "vault"
        vault.mkdir()
        (Path(tmp) / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                "notes": {"kind": "markdown", "root": str(vault)},
            }},
        }), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(STORE_PY), "init"],
            capture_output=True, text=True,
            env={**{k: v for k, v in os.environ.items()
                    if not k.startswith("ZMEM_")},
                 "ZMEM_HOME": str(REPO_ROOT),
                 "ZMEM_STORE": os.path.join(tmp, "store.sqlite"),
                 "ZMEM_DATA": tmp, "ZMEM_MODEL_AUTODOWNLOAD": "0",
                 "PYTHONIOENCODING": "utf-8"},
            cwd=str(REPO_ROOT), timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])

        cap = self._run(tmp, "capture", "--target", "notes",
                        "--key", "run-notes", "--content", NOTE_V1.strip(),
                        "--json")
        self.assertEqual(cap.returncode, 0, cap.stderr[-400:])
        lines = [ln for ln in cap.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1,
                         "capture --json stdout must be exactly one JSON "
                         "line (human progress goes to stderr): %r"
                         % cap.stdout)
        payload = json.loads(lines[0])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["pointer"]["status"], "created")

        read = self._run(tmp, "read", "--target", "notes",
                         "--key", "run-notes")
        self.assertEqual(read.returncode, 0, read.stderr[-400:])
        self.assertEqual(read.stdout, NOTE_V1.rstrip("\n") + "\n")

        check = self._run(tmp, "check", "--target", "notes",
                          "--key", "run-notes", "--json")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertTrue(json.loads(check.stdout)["matches"])

        again = self._run(tmp, "capture", "--target", "notes",
                          "--key", "run-notes", "--content", NOTE_V1.strip(),
                          "--json")
        self.assertEqual(again.returncode, 0)
        self.assertEqual(json.loads(
            again.stdout.splitlines()[0])["pointer"]["status"], "noop")

        status = self._run(tmp, "status", "--json")
        self.assertEqual(status.returncode, 0)
        doc = json.loads(status.stdout)
        self.assertEqual(doc["mode"], "local")
        self.assertEqual(doc["journal"][0]["state"], "applied")
        self.assertEqual(doc["pointers"][0]["pointer"]["version"], 1)
        # The hub's knowledge_pointer tool wraps exactly this surface
        # (status --target --key --json): the CURRENT pointer row carries
        # the FULL digest, unredacted, so a remote stake/read can compare.
        scoped = self._run(tmp, "status", "--target", "notes",
                           "--key", "run-notes", "--json")
        self.assertEqual(scoped.returncode, 0)
        row = json.loads(scoped.stdout)["pointers"][0]
        self.assertEqual((row["target"], row["key"]), ("notes", "run-notes"))
        self.assertEqual(row["pointer"]["full_sha256"], payload["digest"])
        self.assertEqual(row["pointer"]["locator"], payload["locator"])

    def test_remote_mode_never_creates_local_store(self):
        """In remote mode (ZMEM_REMOTE_URL) the knowledge command runs as
        a helper sidecar and must not create/open store.sqlite."""
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-rmt-")
        vault = Path(tmp) / "vault"
        vault.mkdir()
        (Path(tmp) / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                "notes": {"kind": "markdown", "root": str(vault)},
            }},
        }), encoding="utf-8")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ZMEM_")}
        env.update({
            "ZMEM_HOME": str(REPO_ROOT),
            "ZMEM_DATA": tmp,  # data dir only: sidecars live here
            "ZMEM_REMOTE_URL": "http://127.0.0.1:9/",  # nothing listens
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONIOENCODING": "utf-8",
        })
        proc = subprocess.run(
            [sys.executable, str(STORE_PY), "knowledge", "capture",
             "--target", "notes", "--key", "run-notes",
             "--content", "remote note body", "--json"],
            capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            timeout=180)
        # The version IS published, but the pointer is pending: the CLI
        # maps that to the DISTINCT exit 3 (not success, not failure=1).
        self.assertEqual(proc.returncode, 3,
                         "remote capture with a pending pointer must exit "
                         "3: %r %r" % (proc.stdout[-300:],
                                       proc.stderr[-300:]))
        payload = json.loads(proc.stdout.splitlines()[0])
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["completed"])
        self.assertTrue(payload["doc_published"])
        self.assertEqual(payload["pointer"]["status"], "pending")
        self.assertEqual(payload["pointer"]["reason"], "hub-unreachable")
        # PENDING advice: nothing was enqueued, so 'knowledge flush' is
        # NOT advised (re-capture with the same screened input is).
        self.assertNotIn("knowledge flush", proc.stderr)
        self.assertNotIn("knowledge flush", proc.stdout)
        self.assertFalse(
            (Path(tmp) / "store.sqlite").exists(),
            "remote mode must never create a local store")
        # The immutable version WAS published to the vault target.
        self.assertTrue(list(vault.rglob("*.md")))
        # No core op queue was created for the knowledge capture.
        self.assertFalse((Path(tmp) / "ops.jsonl").exists())

    def test_cli_json_failure_is_json(self):
        """Under --json even a hard failure prints ONE JSON error object
        to stdout (an unknown target), never an empty stdout."""
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-jerr-")
        vault = Path(tmp) / "vault"
        vault.mkdir()
        (Path(tmp) / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                "notes": {"kind": "markdown", "root": str(vault)},
            }},
        }), encoding="utf-8")
        proc = self._run(tmp, "capture", "--target", "ghost", "--key", "k",
                         "--content", "x", "--json")
        self.assertEqual(proc.returncode, 2)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1,
                         "the JSON error contract is one stdout line: %r"
                         % proc.stdout)
        payload = json.loads(lines[0])
        self.assertFalse(payload["ok"])
        self.assertIn("ghost", payload["error"])

    def test_cli_flush_pending_exit_3(self):
        """Local flush with undrained remote-mode leftovers exits 3
        (pending — distinct from success 0 and failure 1)."""
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-flh-")
        (Path(tmp) / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                "notes": {"kind": "markdown", "root": tmp},
            }},
        }), encoding="utf-8")
        (Path(tmp) / "knowledge").mkdir()
        (Path(tmp) / "knowledge" / "delivery.json").write_text(json.dumps({
            "version": 1,
            "queue": [{
                "op_id": "kl-fixed", "namespace": "user:global",
                "target": "notes", "key": "run-notes", "version": 1,
                "locator": "run-notes/x.md",
                "fullhash": ["aaaaaaaa"] * 8, "summary": "s",
                "date": "2026-11-13T00:00:00Z",
                "expected_row_id": None,
                "enqueued_at": "2026-11-13T00:00:00Z",
                "attempts": 0, "last_error": None, "status": "queued"}],
            "receipts": {}, "intents": {}}), encoding="utf-8")
        proc = self._run(tmp, "flush", "--json")
        self.assertEqual(proc.returncode, 3,
                         "undrained entries are pending: distinct exit 3 "
                         "(%r %r)" % (proc.stdout[-200:], proc.stderr[-200:]))
        payload = json.loads(proc.stdout.splitlines()[0])
        self.assertEqual(payload["pending"], 1)

    def test_cli_oversized_summary_is_clean_exit_2(self):
        """The cap refusal through the CLI: exit 2 with ONE JSON error
        line under --json and no traceback anywhere."""
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-cap-")
        vault = Path(tmp) / "vault"
        vault.mkdir()
        (Path(tmp) / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                "notes": {"kind": "markdown", "root": str(vault)},
            }},
        }), encoding="utf-8")
        init = subprocess.run(
            [sys.executable, str(STORE_PY), "init"],
            capture_output=True, text=True,
            env={**{k: v for k, v in os.environ.items()
                    if not k.startswith("ZMEM_")},
                 "ZMEM_HOME": str(REPO_ROOT),
                 "ZMEM_STORE": os.path.join(tmp, "store.sqlite"),
                 "ZMEM_DATA": tmp, "ZMEM_MODEL_AUTODOWNLOAD": "0",
                 "PYTHONIOENCODING": "utf-8"},
            cwd=str(REPO_ROOT), timeout=180)
        self.assertEqual(init.returncode, 0, init.stderr[-400:])
        proc = self._run(tmp, "capture", "--target", "notes",
                         "--key", "k", "--content", "x",
                         "--summary", "word " * 200, "--json")
        self.assertEqual(proc.returncode, 2,
                         "%r %r" % (proc.stdout[-200:], proc.stderr[-200:]))
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertFalse(payload["ok"])
        self.assertIn("at most", payload["error"])
        self.assertNotIn("Traceback", proc.stderr)

    def test_cli_read_unknown_target_is_clean_json(self):
        """The read-only surfaces fail fast on an unknown target too —
        before the store connect can mask it with a store error."""
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-rderr-")
        vault = Path(tmp) / "vault"
        vault.mkdir()
        (Path(tmp) / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                "notes": {"kind": "markdown", "root": str(vault)},
            }},
        }), encoding="utf-8")
        proc = self._run(tmp, "read", "--target", "ghost", "--key", "k",
                         "--json")
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout.splitlines()[0])
        self.assertFalse(payload["ok"])
        self.assertIn("ghost", payload["error"])
        self.assertNotIn("Traceback", proc.stderr)

    def test_cli_corrupt_delivery_sidecar_is_clean_json(self):
        """A corrupt sidecar is an operator-facing exit 2 with one JSON
        error object — never a traceback (remote mode: no store needed)."""
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-corrupt-")
        vault = Path(tmp) / "vault"
        vault.mkdir()
        (Path(tmp) / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                "notes": {"kind": "markdown", "root": str(vault)},
            }},
        }), encoding="utf-8")
        (Path(tmp) / "knowledge").mkdir()
        (Path(tmp) / "knowledge" / "delivery.json").write_text(
            "{definitely not json", encoding="utf-8")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ZMEM_")}
        env.update({
            "ZMEM_HOME": str(REPO_ROOT),
            "ZMEM_DATA": tmp,  # data dir only (remote mode: no ZMEM_STORE)
            "ZMEM_REMOTE_URL": "http://127.0.0.1:9/",
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONIOENCODING": "utf-8",
        })
        proc = subprocess.run(
            [sys.executable, str(STORE_PY), "knowledge", "status",
             "--json"],
            capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            timeout=180)
        self.assertEqual(proc.returncode, 2,
                         "%r %r" % (proc.stdout[-200:], proc.stderr[-200:]))
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, proc.stdout)
        payload = json.loads(lines[0])
        self.assertFalse(payload["ok"])
        self.assertIn("delivery sidecar", payload["error"])
        self.assertNotIn("Traceback", proc.stderr)


class _PointerHub:
    """A capable hub WITH the authoritative pointer read route.

    A MOCK of the transport's knowledge_pointer wrapper over the hub tool
    (hello advertises knowledge_link_v1; knowledge_pointer returns the
    scripted authoritative row) — live-hub transport tests are a separate
    later pass and are NOT claimed here."""

    def __init__(self, pointer=None, *, apply_ok=True):
        self.pointer = pointer          # the authoritative row, or None
        self.apply_ok = apply_ok
        self.ops_seen: list[list[dict]] = []
        self.pointer_reads = 0

    def hello(self):
        return {"protocol": 1,
                "capabilities": ["apply-ops", "knowledge_link_v1"],
                "zmem_version": "test-hub"}

    def knowledge_pointer(self, target, key, *, namespace=None, **_kw):
        self.pointer_reads += 1
        return {"ok": True, "namespace": namespace or "",
                "target": target, "key": key, "pointer": self.pointer}

    def apply_knowledge_ops(self, ops, principal="", **_kw):
        self.ops_seen.append([dict(op) for op in ops])
        if not self.apply_ok:
            return {"ok": False, "reason": "hub-unreachable"}
        return {"ok": True, "receipts": [
            {"op_id": op["op_id"], "status": "committed",
             "link_status": "advanced", "canonical_id": "row-2"}
            for op in ops]}


class _EnginePointerHub:
    """A fake hub whose apply lane runs the REAL ops engine on a scratch
    store AND whose pointer read is backed by that same store — a mock
    transport surface over the real engine/store (live-hub transport
    tests remain a separate pass and are NOT claimed here)."""

    def __init__(self, store_path: str, *, apply_ok: bool = True):
        self.store_path = store_path
        self.apply_ok = apply_ok

    def hello(self):
        return {"protocol": 1,
                "capabilities": ["apply-ops", "knowledge_link_v1"],
                "zmem_version": "test-hub"}

    def knowledge_pointer(self, target, key, *, namespace=None, **_kw):
        conn = _open_rw(self.store_path)
        try:
            pointer = store_knowledge.get_pointer(
                conn, namespace or "user:global", target, key)
        finally:
            conn.close()
        if pointer is None:
            return {"ok": True, "pointer": None}
        return {"ok": True, "pointer": {
            "row_id": pointer.row_id, "version": pointer.version,
            "locator": pointer.locator, "full_sha256": pointer.full_sha256,
            "summary": pointer.summary}}

    def apply_knowledge_ops(self, ops, principal="", **_kw):
        if not self.apply_ok:
            return {"ok": False, "reason": "hub-unreachable"}
        import copy as _copy

        from storelib import ops as opslib
        from storelib.ops import LegacyPrincipal

        conn = _open_rw(self.store_path)
        try:
            return opslib.apply_ops(
                conn, _copy.deepcopy(list(ops)), principal=principal,
                default_principal=LegacyPrincipal())
        finally:
            conn.close()


class FlushReconcileTests(unittest.TestCase):
    """Reviewer regression pair: flush must reconcile BOTH recovery
    records (journal AND delivery intent with the hub receipt's
    row_id/version), and a rejected attempt must quarantine its journal
    entry (terminal) so new content recovers."""

    def test_queued_flush_applies_reconciles_intent_then_v2(self):
        env = _Env()
        hub = _EnginePointerHub(env.store_path, apply_ok=False)
        first = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertEqual(first["pointer"]["status"], "queued")
        self.assertFalse(first["ok"])
        self.assertTrue(first["doc_published"])
        # The hub heals: flush drains the queue through the REAL engine.
        hub.apply_ok = True
        flush = workflow.flush(journal=env.journal, delivery=env.delivery,
                               http=hub)
        self.assertTrue(flush["ok"], flush)
        self.assertEqual(flush["pending"], 0)
        self.assertEqual(len(flush["applied"]), 1)
        # Journal reconciled to applied ...
        self.assertEqual(env.journal.entry_for(
            "notes", "run-notes", namespace="user:global").state,
            "applied")
        # ... AND the delivery intent carries the hub receipt's row id /
        # version / applied state (the next capture stakes what the hub
        # holds even if the authoritative read route were unavailable).
        intent = env.delivery.get_intent("knowledge:notes:run-notes",
                                         namespace="user:global")
        self.assertEqual(intent["state"], "applied")
        receipt = env.delivery.receipts().get(flush["applied"][0])
        self.assertEqual(intent["row_id"], receipt.get("row_id"))
        self.assertEqual(intent["version"], receipt.get("version"))
        # v2 captures cleanly on top of the reconciled state.
        second = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V2,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["version"], 2)
        self.assertEqual(second["pointer"]["status"], "applied")
        conn = _open_rw(env.store_path)
        try:
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.full_sha256, second["digest"])
            self.assertEqual(pointer.version, 2)
        finally:
            conn.close()

    def test_cas_rejection_quarantines_then_new_content_recovers(self):
        env = _Env()
        hub = _EnginePointerHub(env.store_path)
        first = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertTrue(first["ok"], first)
        # A STALE v2 op (bogus stake) is enqueued directly; the hub's real
        # engine rejects it on flush.
        doc2 = prepare_document("notes", "run-notes", NOTE_V2)
        env.journal.record_intent(
            target_id="notes", logical_key="run-notes",
            locator=doc2.locator, digest=doc2.digest,
            namespace="user:global")
        env.journal.mark(target_id="notes", logical_key="run-notes",
                         state="doc_verified", namespace="user:global")
        env.journal.mark(target_id="notes", logical_key="run-notes",
                         state="pointer_queued", namespace="user:global")
        env.delivery.enqueue({
            "namespace": "user:global", "target": "notes",
            "key": "run-notes", "version": 2, "locator": doc2.locator,
            "fullhash": [doc2.digest[i * 8:(i + 1) * 8] for i in range(8)],
            "summary": "stale stake", "date": "2026-11-13T00:00:00Z",
            "expected_row_id": "bogus-stale-row"})
        flush = workflow.flush(journal=env.journal, delivery=env.delivery,
                               http=hub)
        self.assertFalse(flush["ok"])
        self.assertEqual(len(flush["rejected"]), 1)
        receipt = flush["rejected"][0]
        self.assertIn(receipt.get("error"),
                      ("pointer_cas_stale", "pointer_conflict"))
        # The rejected attempt's journal entry is QUARANTINED (terminal):
        # the identity is not stuck ACTIVE forever.
        self.assertEqual(flush.get("journal_quarantined"),
                         [receipt["op_id"]])
        self.assertEqual(env.journal.entry_for(
            "notes", "run-notes", namespace="user:global").state,
            "quarantined")
        # The intent KEEPS the prior APPLIED record (the last pointer row
        # this host knows landed): the directly-enqueued stale op never
        # owned the intent, and a rejection must not clobber an applied
        # stake.
        intent = env.delivery.get_intent("knowledge:notes:run-notes",
                                         namespace="user:global")
        self.assertEqual(intent["state"], "applied")
        self.assertEqual(intent["digest"], first["digest"])
        self.assertEqual(intent["op_id"], first["pointer"]["op_id"])
        self.assertIsNotNone(intent["row_id"])
        self.assertNotEqual(intent["expected_row_id"], "bogus-stale-row")
        # NEW content (different digest) recovers: fresh journal entry,
        # fresh stake, applied — history retained (one quarantined).
        third = workflow.capture(
            target_id="notes", logical_key="run-notes",
            text="recovered v2 body\n", mode="remote",
            config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertTrue(third["ok"], third)
        self.assertEqual(third["version"], 2)
        states = [e.state for e in env.journal.entries()]
        self.assertEqual(states.count("quarantined"), 1)
        self.assertEqual(env.journal.entry_for(
            "notes", "run-notes", namespace="user:global").state,
            "applied")


class _RejectingHub(_PointerHub):
    """A capable hub whose apply lane REJECTS every knowledge_link op."""

    def apply_knowledge_ops(self, ops, principal="", **_kw):
        self.ops_seen.append([dict(op) for op in ops])
        return {"ok": True, "receipts": [
            {"op_id": op["op_id"], "status": "rejected",
             "error": "pointer_cas_stale"} for op in ops]}


class _DeniedHub(_PointerHub):
    """A capable hub whose pointer read is DENIED (namespace guard)."""

    def knowledge_pointer(self, target, key, *, namespace=None, **_kw):
        self.pointer_reads += 1
        return {"ok": False, "reason": "namespace_not_allowed"}


class RejectionTerminalTests(unittest.TestCase):
    """A rejection is TERMINAL for its attempt wherever it is observed —
    capture-time (queue entry already removed by the inner flush) and
    flush-time — and the recovery records keep the prior applied stake."""

    def test_capture_rejected_quarantines_and_recovers(self):
        env = _Env()
        hub = _RejectingHub(pointer=None)
        first = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertFalse(first["ok"])
        self.assertEqual(first["pointer"]["status"], "rejected")
        self.assertEqual(first["pointer"]["receipt"]["error"],
                         "pointer_cas_stale")
        # The journal entry is TERMINAL here — a later flush can never
        # quarantine it (the queue entry left with its receipt).
        self.assertEqual(first["journal_state"], "quarantined")
        self.assertEqual(env.journal.pending(), ())
        self.assertEqual(env.delivery.pending(), [])
        intent = env.delivery.get_intent("knowledge:notes:run-notes",
                                         namespace="user:global")
        # FB-017: a pointer_cas_stale rejection records the RETRYABLE
        # cas_stale intent state (knowledge retry re-enqueues the stake).
        self.assertEqual(intent["state"], "cas_stale")
        self.assertEqual(intent["op_id"], first["pointer"]["op_id"])
        # NEW content recovers once the hub accepts: fresh entry, applied.
        healed = _PointerHub(pointer=None)
        second = workflow.capture(
            target_id="notes", logical_key="run-notes",
            text="recovered body\n", mode="remote", config=env.config(),
            journal=env.journal, delivery=env.delivery, http=healed)
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["journal_state"], "applied")
        states = [e.state for e in env.journal.entries()]
        self.assertEqual(states.count("quarantined"), 1)

    def test_flush_rejection_owned_intent_records_rejected(self):
        """A rejection of an attempt that OWNS the intent (queued by
        capture, verdict at flush) records state rejected with the stake
        kept verbatim — and new content recovers on the hub's live row."""
        env = _Env()
        hub = _EnginePointerHub(env.store_path, apply_ok=False)
        first = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertEqual(first["pointer"]["status"], "queued")
        # Another writer lands ITS v1 through the real engine while ours
        # sits queued — our no-stake op becomes an honest cas_stale.
        other = prepare_document("notes", "run-notes", "other host v1\n")
        conn = _open_rw(env.store_path)
        try:
            store_knowledge.link_pointer(
                conn, namespace="user:global", target="notes",
                key="run-notes", version=1, full_sha256=other.digest,
                summary="o", locator=other.locator, expected_row_id=None)
            live_row = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes").row_id
        finally:
            conn.close()
        hub.apply_ok = True
        flush = workflow.flush(journal=env.journal, delivery=env.delivery,
                               http=hub)
        self.assertFalse(flush["ok"])
        self.assertEqual(len(flush["rejected"]), 1)
        self.assertEqual(flush["rejected"][0]["error"], "pointer_cas_stale")
        self.assertEqual(flush.get("journal_quarantined"),
                         [flush["rejected"][0]["op_id"]])
        intent = env.delivery.get_intent("knowledge:notes:run-notes",
                                         namespace="user:global")
        # FB-017: a pointer_cas_stale rejection records the RETRYABLE
        # cas_stale intent state (the stake is still kept verbatim).
        self.assertEqual(intent["state"], "cas_stale")
        self.assertEqual(intent["op_id"], first["pointer"]["op_id"])
        self.assertIsNone(intent["expected_row_id"])  # stake kept verbatim
        # New content stakes the hub's LIVE row and advances.
        third = workflow.capture(
            target_id="notes", logical_key="run-notes",
            text="recovered v2 body\n", mode="remote", config=env.config(),
            journal=env.journal, delivery=env.delivery, http=hub)
        self.assertTrue(third["ok"], third)
        self.assertEqual(third["version"], 2)
        self.assertEqual(third["pointer"]["status"], "applied")
        sent = hub  # engine hub: verify the stake reached the engine
        conn = _open_rw(env.store_path)
        try:
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.version, 2)
        finally:
            conn.close()
        self.assertTrue(live_row)


class SummaryScreenTests(unittest.TestCase):
    """A user-supplied summary is screened BEFORE the journal intent, the
    create and the queue (it rides the pointer row and the sidecar
    verbatim); a benign path snippet in prose is legal everywhere."""

    def test_user_summary_secret_rejected_before_any_write(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            # Fake scanner-shaped value, built from parts so the source
            # (and any log line) never carries the literal shape.
            bad = "deploy %s=%s" % ("pass" + "word", "0f1e" * 7)
            with self.assertRaises(workflow.WorkflowError) as ctx:
                workflow.capture(
                    target_id="notes", logical_key="run-notes",
                    text=NOTE_V1, summary=bad, mode="local", conn=conn,
                    config=env.config(), journal=env.journal,
                    delivery=env.delivery)
            self.assertIn("summary rejected", str(ctx.exception))
            self.assertIn("secret-like", str(ctx.exception))
            self.assertNotIn("0f1e", str(ctx.exception))  # count only
            self.assertIsNone(env.journal.entry_for(
                "notes", "run-notes", namespace="user:global"))
            self.assertEqual(list(env.vault.rglob("*.md")), [])
            n = conn.execute(
                "SELECT count(*) c FROM memory WHERE source_ref LIKE "
                "'knowledge:%'").fetchone()
            self.assertEqual(n["c"], 0)
            self.assertEqual(env.delivery.pending(), [])
        finally:
            conn.close()

    def test_summary_over_cap_rejected_before_any_write(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            from storelib import knowledge as _sk
            cap = _sk.MAX_SUMMARY_CHARS
            # Scanner-safe padding (no long alnum run): only the LENGTH
            # trips, so the refusal under test is the cap, not the secret
            # screen.
            long_summary = ("word " * ((cap // 5) + 2))[:cap + 1]
            self.assertEqual(len(long_summary), cap + 1)
            with self.assertRaises(workflow.WorkflowError) as ctx:
                workflow.capture(
                    target_id="notes", logical_key="run-notes",
                    text=NOTE_V1, summary=long_summary, mode="local",
                    conn=conn, config=env.config(), journal=env.journal,
                    delivery=env.delivery)
            self.assertIn("at most %d characters" % cap,
                          str(ctx.exception))
            self.assertIsNone(env.journal.entry_for(
                "notes", "run-notes", namespace="user:global"))
            self.assertEqual(list(env.vault.rglob("*.md")), [])
        finally:
            conn.close()

    def test_summary_path_snippet_parity_local_and_remote(self):
        benign = "see C:\\runbooks\\deploy.md for the rollback steps"
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            local = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                summary=benign, mode="local", conn=conn,
                config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertTrue(local["ok"], local)
        finally:
            conn.close()
        # The same authored summary survives the REAL engine admission
        # remotely (summary is prose, not a routing field).
        hub = _EnginePointerHub(env.store_path)
        remote = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V2,
            summary=benign + " (v2)", mode="remote",
            config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertTrue(remote["ok"], remote)
        conn = _open_rw(env.store_path)
        try:
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.summary, benign + " (v2)")
        finally:
            conn.close()


class RemoteReadTests(unittest.TestCase):
    """A remote reader resolves the CURRENT version through the hub's
    AUTHORITATIVE knowledge_pointer read — a second host with empty local
    sidecars reads what host A published; a denied read never falls back,
    an unavailable one falls back to local state labeled stale."""

    @staticmethod
    def _vault_with(env, document):
        rel = document.locator.split("/")
        note_dir = env.vault.joinpath(*rel[:-1])
        note_dir.mkdir(parents=True, exist_ok=True)
        note_dir.joinpath(rel[-1]).write_bytes(document.content)

    def test_second_host_reads_and_checks_hub_pointer(self):
        host_b = _Env()  # EMPTY journal/delivery: host A published
        doc = prepare_document("notes", "run-notes", NOTE_V1)
        self._vault_with(host_b, doc)
        hub = _PointerHub(pointer={
            "row_id": "row-9", "version": 1, "locator": doc.locator,
            "full_sha256": doc.digest, "summary": "s"})
        read = workflow.read(
            target_id="notes", logical_key="run-notes", mode="remote",
            config=host_b.config(), journal=host_b.journal,
            delivery=host_b.delivery, http=hub)
        self.assertEqual(read["content"],
                         NOTE_V1.rstrip("\n") + "\n")
        self.assertEqual(read["provenance"], "hub-pointer")
        self.assertEqual(read["locator"], doc.locator)
        check = workflow.check(
            target_id="notes", logical_key="run-notes", mode="remote",
            config=host_b.config(), journal=host_b.journal,
            delivery=host_b.delivery, http=hub)
        self.assertTrue(check["matches"], check)
        self.assertEqual(check["provenance"], "hub-pointer")
        self.assertEqual(hub.pointer_reads, 2)

    def test_hub_unavailable_with_empty_locals_is_honest_error(self):
        host_b = _Env()
        with self.assertRaises(workflow.WorkflowError) as ctx:
            workflow.read(
                target_id="notes", logical_key="run-notes",
                mode="remote", config=host_b.config(),
                journal=host_b.journal, delivery=host_b.delivery,
                http=_UnreachableHub())
        self.assertIn("no version recorded", str(ctx.exception))

    def test_hub_unavailable_falls_back_to_local_labeled_stale(self):
        env = _Env()
        doc = prepare_document("notes", "run-notes", NOTE_V1)
        self._vault_with(env, doc)
        env.delivery.set_intent(
            ref="knowledge:notes:run-notes", namespace="user:global",
            fields={"target": "notes", "key": "run-notes",
                    "namespace": "user:global", "digest": doc.digest,
                    "locator": doc.locator, "version": 1,
                    "expected_row_id": None, "row_id": None,
                    "state": "queued", "op_id": "kl-q", "staked": True})
        read = workflow.read(
            target_id="notes", logical_key="run-notes", mode="remote",
            config=env.config(), journal=env.journal,
            delivery=env.delivery, http=_UnreachableHub())
        self.assertEqual(read["provenance"], "intent-stale")
        self.assertEqual(read["content"], NOTE_V1.rstrip("\n") + "\n")

    def test_generic_pool_failure_is_not_a_refusal(self):
        """The exact-reason rule: a generic transport failure reason (the
        pre-fix empty-pool auth-bypass shape) stays an unavailable read —
        fallback labeled stale, never misclassified as a denial."""
        class _PoolFailHub(_PointerHub):
            def knowledge_pointer(self, target, key, *, namespace=None,
                                  **_kw):
                self.pointer_reads += 1
                return {"ok": False, "reason": "empty-pool"}

        env = _Env()
        doc = prepare_document("notes", "run-notes", NOTE_V1)
        self._vault_with(env, doc)
        env.delivery.set_intent(
            ref="knowledge:notes:run-notes", namespace="user:global",
            fields={"target": "notes", "key": "run-notes",
                    "namespace": "user:global", "digest": doc.digest,
                    "locator": doc.locator, "version": 1,
                    "expected_row_id": None, "row_id": None,
                    "state": "queued", "op_id": "kl-q", "staked": True})
        read = workflow.read(
            target_id="notes", logical_key="run-notes", mode="remote",
            config=env.config(), journal=env.journal,
            delivery=env.delivery, http=_PoolFailHub(pointer=None))
        self.assertEqual(read["provenance"], "intent-stale")

    def test_hub_denied_read_never_falls_back(self):
        env = _Env()
        doc = prepare_document("notes", "run-notes", NOTE_V1)
        self._vault_with(env, doc)
        env.delivery.set_intent(
            ref="knowledge:notes:run-notes", namespace="user:global",
            fields={"target": "notes", "key": "run-notes",
                    "namespace": "user:global", "digest": doc.digest,
                    "locator": doc.locator, "version": 1,
                    "expected_row_id": None, "row_id": None,
                    "state": "queued", "op_id": "kl-q", "staked": True})
        hub = _DeniedHub(pointer=None)
        with self.assertRaises(workflow.WorkflowError) as ctx:
            workflow.read(
                target_id="notes", logical_key="run-notes",
                mode="remote", config=env.config(), journal=env.journal,
                delivery=env.delivery, http=hub)
        self.assertIn("refused", str(ctx.exception))
        self.assertEqual(hub.pointer_reads, 1)


class WireShapeTests(unittest.TestCase):
    """Malformed wire shapes return None, never a traceback (the sidecar
    and hub answers are untrusted input)."""

    def test_digest_chunks_malformed_shapes_return_none(self):
        for malformed in (
                [12345678] * 8,            # non-str scalars (no TypeError)
                [None] * 8,
                ["aaaaaaaa"] * 7,          # wrong chunk count
                ["aaaaaaaa" * 2] * 8,      # wrong chunk length
                ["gggggggg"] * 8,          # non-hex
                {"not": "a list"},
                "aaaaaaaaaaaaaaaa",        # not a list at all
        ):
            self.assertIsNone(workflow._digest_from_chunks(malformed),
                              "shape %r must validate to None" %
                              type(malformed).__name__)
        good = ["0f1e0f1e"] * 8
        self.assertEqual(workflow._digest_from_chunks(good),
                         "0f1e0f1e" * 8)


def _rival_stake(env):
    """A local capture of other text stakes at this moment."""
    other = prepare_document("notes", "run-notes", NOTE_V2)
    return env.delivery.set_intent(
        ref="knowledge:notes:run-notes", namespace="user:global", fields={
            "target": "notes", "key": "run-notes", "digest": other.digest,
            "locator": other.locator, "version": 4,
            "expected_row_id": "local-row-3", "row_id": None,
            "state": "staked", "op_id": None, "staked": True})


class CaptureDrainTests(unittest.TestCase):
    """The capture-time best-effort flush uses the SHARED reconciliation:
    entries queued by EARLIER captures drain and reconcile too, and a
    whole-call hub denial is terminal (receipt + quarantine) everywhere
    it is observed."""

    def test_capture_drain_reconciles_earlier_queued_entries(self):
        env = _Env()
        hub = _EnginePointerHub(env.store_path, apply_ok=False)
        early = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertEqual(early["pointer"]["status"], "queued")
        self.assertEqual(env.journal.entry_for(
            "notes", "run-notes", namespace="user:global").state,
            "pointer_queued")
        # The hub heals; a DIFFERENT identity's capture drains BOTH.
        hub.apply_ok = True
        later = workflow.capture(
            target_id="notes", logical_key="other-notes",
            text="other identity body\n", mode="remote",
            config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertTrue(later["ok"], later)
        self.assertEqual(env.delivery.pending(), [])
        # The EARLIER entry was reconciled by the drain — not left ACTIVE
        # pointer_queued forever.
        self.assertEqual(env.journal.entry_for(
            "notes", "run-notes", namespace="user:global").state,
            "applied")
        early_intent = env.delivery.get_intent(
            "knowledge:notes:run-notes", namespace="user:global")
        self.assertEqual(early_intent["state"], "applied")
        self.assertIsNotNone(early_intent["row_id"])
        # ... and the earlier content is now readable as the current
        # version through the authoritative hub pointer.
        read = workflow.read(
            target_id="notes", logical_key="run-notes", mode="remote",
            config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertEqual(read["content"], NOTE_V1.rstrip("\n") + "\n")

    def test_entry_ended_by_another_capture_is_not_marked(self):
        """#632: a local capture of new text can end the entry of a remote
        capture that still runs.  The hub has the pointer, so the reply is a
        success, and the entry of the other text stays as it is."""
        other = prepare_document("notes", "run-notes", NOTE_V2)
        mine = prepare_document("notes", "run-notes", NOTE_V1)
        who = {"target_id": "notes", "logical_key": "run-notes",
               "namespace": "user:global"}

        def end_entry(journal, record_other):
            journal.mark(state="quarantined", **who)
            if record_other:
                journal.record_intent(locator=other.locator,
                                      digest=other.digest, **who)
                journal.mark(state="doc_verified", **who)
                journal.mark(state="pointer_queued", **who)

        for step, record_other in (("enqueue", True), ("apply", True),
                                   ("apply", False)):
            with self.subTest(step=step, record_other=record_other):
                env = _Env()
                hub = _PointerHub()
                owner, name = ((env.delivery, "enqueue")
                               if step == "enqueue"
                               else (hub, "apply_knowledge_ops"))
                original = getattr(owner, name)

                def meanwhile(*args, _run=original, _env=env,
                              _other=record_other, **kwargs):
                    answer = _run(*args, **kwargs)
                    end_entry(_env.journal, _other)
                    return answer

                with mock.patch.object(owner, name, meanwhile):
                    result = workflow.capture(
                        target_id="notes", logical_key="run-notes",
                        text=NOTE_V1, mode="remote", config=env.config(),
                        journal=env.journal, delivery=env.delivery, http=hub)
                latest = env.journal.entry_for("notes", "run-notes",
                                               namespace="user:global")
                self.assertEqual(
                    (latest.digest, latest.state),
                    (other.digest, "pointer_queued") if record_other
                    else (mine.digest, "quarantined"))
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["pointer"]["status"], "applied")
                self.assertEqual(result["journal_state"],
                                 None if record_other else "quarantined")
                # Delivered once, and the receipt is kept.
                self.assertEqual(env.delivery.pending(), [])
                self.assertEqual(len(hub.ops_seen), 1)
                self.assertIn(result["pointer"]["op_id"],
                              env.delivery.receipts())

    def test_stake_of_another_capture_is_not_replaced(self):
        """#632: a local capture of new text stakes while a remote capture
        still runs, and has not touched the journal yet.  Its stake stays; the
        remote reply still tells what happened to its own op."""
        ref = "knowledge:notes:run-notes"
        for step, hub, status in (
                ("mark", _UnsupportedHub(), "pending"),
                ("enqueue", _PointerHub(), "applied"),
                ("apply", _PointerHub(), "applied"),
                ("apply", _PointerHub(apply_ok=False), "queued"),
                ("apply", _RejectingHub(), "rejected"),
                ("flush", _PointerHub(), "applied"),
                ("flush", _RejectingHub(), "rejected")):
            with self.subTest(step=step, status=status):
                env = _Env()
                owner, name = {
                    "mark": (env.journal, "mark"),
                    "enqueue": (env.delivery, "enqueue"),
                    "apply": (hub, "apply_knowledge_ops"),
                    "flush": (workflow, "flush")}[step]
                original = getattr(owner, name)
                stakes = []

                def rival_stakes(*args, _run=original, _env=env,
                                 _stakes=stakes, **kwargs):
                    answer = _run(*args, **kwargs)
                    if not _stakes:
                        _stakes.append(_rival_stake(_env))
                    return answer

                with mock.patch.object(owner, name, rival_stakes):
                    result = workflow.capture(
                        target_id="notes", logical_key="run-notes",
                        text=NOTE_V1, mode="remote", config=env.config(),
                        journal=env.journal, delivery=env.delivery, http=hub)
                self.assertEqual(
                    env.delivery.get_intent(ref, namespace="user:global"),
                    stakes[0])
                self.assertEqual(result["pointer"]["status"], status)
                self.assertEqual(result["ok"], status == "applied", result)
                self.assertIn("another capture", result["warning"])
                self.assertTrue(result["next_actions"])

    def test_pending_reply_has_no_state_of_another_text(self):
        """A repeated text has an ended entry, so other text can be recorded
        next to it.  The pending reply must not show the state of that one."""
        env, other = _Env(), prepare_document("notes", "run-notes", NOTE_V2)

        def save(hub):
            return workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="remote", config=env.config(), journal=env.journal,
                delivery=env.delivery, http=hub)

        self.assertEqual(save(_PointerHub())["journal_state"], "applied")
        mark = env.journal.mark

        def late(**kwargs):
            env.journal.record_intent(
                target_id="notes", logical_key="run-notes",
                locator=other.locator, digest=other.digest,
                namespace="user:global")
            return mark(**kwargs)

        with mock.patch.object(env.journal, "mark", late):
            reply = save(_UnsupportedHub())
        self.assertEqual(reply["pointer"]["status"], "pending")
        self.assertIsNone(reply["journal_state"])
        latest = env.journal.entry_for("notes", "run-notes",
                                       namespace="user:global")
        self.assertEqual((latest.digest, latest.state),
                         (other.digest, "doc_pending"))

    def test_stake_taken_during_the_hub_read_refuses(self):
        """#632: another capture stakes before this one does.  Nothing is
        published over it, and this capture can be repeated."""
        env = _Env()
        hub = _PointerHub()
        read = hub.knowledge_pointer
        stakes = []

        def rival_stakes(*args, **kwargs):
            stakes.append(_rival_stake(env))
            return read(*args, **kwargs)

        def save():
            return workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="remote", config=env.config(), journal=env.journal,
                delivery=env.delivery, http=hub)

        with mock.patch.object(hub, "knowledge_pointer", rival_stakes), \
                self.assertRaisesRegex(workflow.WorkflowError, "repeat"):
            save()
        self.assertEqual(
            env.delivery.get_intent("knowledge:notes:run-notes",
                                    namespace="user:global"), stakes[0])
        self.assertEqual([p for p in env.vault.rglob("*") if p.is_file()],
                         [])
        self.assertEqual(hub.ops_seen, [])
        self.assertTrue(save()["ok"])

    def test_remote_capture_records_its_own_op(self):
        """The record of the command's own op is replaced at each step, also
        after the inner flush wrote it, and there is no warning."""
        for hub, status, row_id in (
                (_PointerHub(), "applied", "row-2"),
                (_PointerHub(apply_ok=False), "queued", None),
                (_RejectingHub(), "cas_stale", None)):
            with self.subTest(status=status):
                env = _Env()
                result = workflow.capture(
                    target_id="notes", logical_key="run-notes", text=NOTE_V1,
                    mode="remote", config=env.config(), journal=env.journal,
                    delivery=env.delivery, http=hub)
                record = env.delivery.get_intent(
                    "knowledge:notes:run-notes", namespace="user:global")
                self.assertEqual(
                    {name: record[name] for name in (
                        "state", "row_id", "version", "op_id", "digest")},
                    {"state": status, "row_id": row_id, "version": 1,
                     "op_id": result["pointer"]["op_id"],
                     "digest": result["digest"]})
                self.assertNotIn("warning", result)

    def test_rejection_of_an_entry_ended_meanwhile(self):
        """#632: the hub rejects an op, and another worker ends its journal
        entry before the quarantine.  The flush goes on, and reports only a
        quarantine of this text."""
        other = prepare_document("notes", "run-notes", NOTE_V2)
        who = {"target_id": "notes", "logical_key": "run-notes",
               "namespace": "user:global"}
        for ended, latest_state in (("applied", "applied"),
                                    ("other text", "quarantined")):
            with self.subTest(ended=ended):
                env = _Env()
                queued = workflow.capture(
                    text=NOTE_V1, mode="remote", config=env.config(),
                    journal=env.journal, delivery=env.delivery,
                    http=_PointerHub(apply_ok=False), **who)
                self.assertEqual(queued["pointer"]["status"], "queued")
                mark = env.journal.mark

                def rival_ends(_mark=mark, _env=env, _ended=ended, **kwargs):
                    if _ended == "applied":
                        _mark(**{**kwargs, "state": "applied"})
                    else:
                        _mark(state="quarantined", **who)
                        _env.journal.record_intent(
                            locator=other.locator, digest=other.digest, **who)
                        _mark(state="quarantined", **who)
                    return _mark(**kwargs)

                with mock.patch.object(env.journal, "mark", rival_ends):
                    result = workflow.flush(
                        journal=env.journal, delivery=env.delivery,
                        http=_RejectingHub())
                self.assertEqual(
                    [row["op_id"] for row in result["rejected"]],
                    [queued["pointer"]["op_id"]])
                self.assertEqual(result["journal_quarantined"], [])
                self.assertEqual(env.delivery.pending(), [])
                self.assertEqual(
                    env.journal.entry_for("notes", "run-notes",
                                          namespace="user:global").state,
                    latest_state)

    def test_capture_whole_call_denial_is_terminal(self):
        from knowledge.delivery import (
            NONRETRYABLE_DENIAL_REASONS as _DENIALS)

        self.assertIn("namespace_not_allowed", _DENIALS)

        class _DenyApplyHub(_PointerHub):
            def apply_knowledge_ops(self, ops, principal="", **_kw):
                self.ops_seen.append([dict(op) for op in ops])
                return {"ok": False, "reason": "namespace_not_allowed"}

        env = _Env()
        hub = _DenyApplyHub(pointer=None)
        result = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertFalse(result["ok"])
        self.assertEqual(result["pointer"]["status"], "rejected")
        self.assertEqual(result["pointer"]["receipt"]["error"],
                         "namespace_not_allowed")
        # Terminal everywhere: queue drained, journal quarantined.
        self.assertEqual(result["journal_state"], "quarantined")
        self.assertEqual(env.delivery.pending(), [])
        self.assertEqual(env.journal.pending(), ())


class CrashWindowReconcileTests(unittest.TestCase):
    """The probe's crash window in every variant: the pointer commit
    LANDED but the verdict never reached the delivery intent (and in one
    variant not even the journal).  A retry must reconcile against the
    AUTHORITATIVE pointer — exact version + FULL digest + locator — and
    succeed (noop); a pointer another writer moved (different or newer)
    stays an honest cas_stale with nothing written."""

    def _seed_advance_window(self, env, conn, *, journal_applied):
        """v1 landed cleanly; the v2 attempt committed its advance, then
        crashed before recording the verdict (intent still staked)."""
        first = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="local", conn=conn, config=env.config(),
            journal=env.journal, delivery=env.delivery)
        self.assertTrue(first["ok"], first)
        row_one = first["pointer"]["row_id"]
        doc2 = prepare_document("notes", "run-notes", NOTE_V2)
        env.journal.record_intent(
            target_id="notes", logical_key="run-notes",
            locator=doc2.locator, digest=doc2.digest,
            namespace="user:global")
        for state in ("doc_verified", "pointer_queued"):
            env.journal.mark(target_id="notes", logical_key="run-notes",
                             state=state, namespace="user:global")
        if journal_applied:
            env.journal.mark(target_id="notes", logical_key="run-notes",
                             state="applied", namespace="user:global")
        env.delivery.set_intent(
            ref="knowledge:notes:run-notes", namespace="user:global",
            fields={"target": "notes", "key": "run-notes",
                    "namespace": "user:global", "digest": doc2.digest,
                    "locator": doc2.locator, "version": 2,
                    "expected_row_id": row_one, "row_id": None,
                    "state": "staked", "op_id": None, "staked": True})
        # The crash-window commit itself: the v2 advance landed.
        store_knowledge.link_pointer(
            conn, namespace="user:global", target="notes",
            key="run-notes", version=2, full_sha256=doc2.digest,
            summary="v2", locator=doc2.locator, expected_row_id=row_one)
        return doc2

    def test_advance_crash_window_retries_reconcile(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            doc2 = self._seed_advance_window(env, conn,
                                             journal_applied=False)
            for attempt in (1, 2):
                retry = workflow.capture(
                    target_id="notes", logical_key="run-notes",
                    text=NOTE_V2, mode="local", conn=conn,
                    config=env.config(), journal=env.journal,
                    delivery=env.delivery)
                self.assertTrue(retry["ok"], "retry %d: %r"
                                % (attempt, retry))
                self.assertEqual(retry["pointer"]["status"], "noop")
                self.assertEqual(retry["journal_state"], "applied")
            rows = conn.execute(
                "SELECT count(*) c FROM memory WHERE source_ref LIKE "
                "'knowledge:%' AND superseded_at IS NULL").fetchone()
            self.assertEqual(rows["c"], 1)
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.full_sha256, doc2.digest)
            self.assertEqual(pointer.version, 2)
        finally:
            conn.close()

    def test_advance_crash_window_journal_applied_still_reconciles(self):
        """Even when the journal DID reach applied before the crash, the
        staked sidecar is preserved (never silently re-observed) and the
        retry reconciles through the exact-match cas_stale path."""
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            self._seed_advance_window(env, conn, journal_applied=True)
            retry = workflow.capture(
                target_id="notes", logical_key="run-notes",
                text=NOTE_V2, mode="local", conn=conn,
                config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertTrue(retry["ok"], retry)
            self.assertEqual(retry["pointer"]["status"], "noop")
            self.assertEqual(retry["journal_state"], "applied")
            rows = conn.execute(
                "SELECT count(*) c FROM memory WHERE source_ref LIKE "
                "'knowledge:%' AND superseded_at IS NULL").fetchone()
            self.assertEqual(rows["c"], 1)
        finally:
            conn.close()

    def test_advance_crash_window_other_writer_stays_stale(self):
        """The critic's negative: another writer's different/newer pointer
        is NOT ours — the retry stays cas_stale, nothing is written."""
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            self._seed_advance_window(env, conn, journal_applied=False)
            row_two = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes").row_id
            other = prepare_document("notes", "run-notes",
                                     "writer B v3 wins\n")
            store_knowledge.link_pointer(
                conn, namespace="user:global", target="notes",
                key="run-notes", version=3, full_sha256=other.digest,
                summary="v3", locator=other.locator,
                expected_row_id=row_two)
            retry = workflow.capture(
                target_id="notes", logical_key="run-notes",
                text=NOTE_V2, mode="local", conn=conn,
                config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertFalse(retry["ok"])
            self.assertEqual(retry["pointer"]["status"], "cas_stale")
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.full_sha256, other.digest)
            rows = conn.execute(
                "SELECT count(*) c FROM memory WHERE source_ref LIKE "
                "'knowledge:%' AND superseded_at IS NULL").fetchone()
            self.assertEqual(rows["c"], 1)  # exactly one live row: B's
        finally:
            conn.close()

    def _seed_remote_window(self, env, hub, *, landed):
        """Remote: v1 applied through the engine; the v2 op committed (or,
        for landed=False, never did), the flush crashed before the verdict
        reached journal/intent — queue empty, intent still queued."""
        first = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertTrue(first["ok"], first)
        conn = _open_rw(env.store_path)
        try:
            row_one = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes").row_id
            doc2 = prepare_document("notes", "run-notes", NOTE_V2)
            env.journal.record_intent(
                target_id="notes", logical_key="run-notes",
                locator=doc2.locator, digest=doc2.digest,
                namespace="user:global")
            for state in ("doc_verified", "pointer_queued"):
                env.journal.mark(target_id="notes", logical_key="run-notes",
                                 state=state, namespace="user:global")
            env.delivery.set_intent(
                ref="knowledge:notes:run-notes", namespace="user:global",
                fields={"target": "notes", "key": "run-notes",
                        "namespace": "user:global", "digest": doc2.digest,
                        "locator": doc2.locator, "version": 2,
                        "expected_row_id": row_one, "row_id": None,
                        "state": "queued", "op_id": "kl-crash",
                        "staked": True})
            if landed:
                store_knowledge.link_pointer(
                    conn, namespace="user:global", target="notes",
                    key="run-notes", version=2, full_sha256=doc2.digest,
                    summary="v2", locator=doc2.locator,
                    expected_row_id=row_one)
            return doc2
        finally:
            conn.close()

    def test_remote_crash_window_reconciles_from_hub_read(self):
        """Remote equivalent: the cas-stale retry proves the landed
        pointer through the AUTHORITATIVE hub read (never the sidecar)
        and reconciles to applied."""
        env = _Env()
        hub = _EnginePointerHub(env.store_path)
        doc2 = self._seed_remote_window(env, hub, landed=True)
        retry = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V2,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertTrue(retry["ok"], retry)
        self.assertEqual(retry["pointer"]["status"], "applied")
        self.assertEqual(retry["journal_state"], "applied")
        conn = _open_rw(env.store_path)
        try:
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.full_sha256, doc2.digest)
            rows = conn.execute(
                "SELECT count(*) c FROM memory WHERE source_ref LIKE "
                "'knowledge:%' AND superseded_at IS NULL").fetchone()
            self.assertEqual(rows["c"], 1)
        finally:
            conn.close()
        intent = env.delivery.get_intent("knowledge:notes:run-notes",
                                         namespace="user:global")
        self.assertEqual(intent["state"], "applied")
        self.assertIsNotNone(intent["row_id"])

    def test_remote_crash_window_other_writer_stays_rejected(self):
        env = _Env()
        hub = _EnginePointerHub(env.store_path)
        self._seed_remote_window(env, hub, landed=False)
        # Another writer lands ITS v2 while our queued op is in flight.
        conn = _open_rw(env.store_path)
        try:
            row_one = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes").row_id
            other = prepare_document("notes", "run-notes",
                                     "writer B v2 wins\n")
            store_knowledge.link_pointer(
                conn, namespace="user:global", target="notes",
                key="run-notes", version=2, full_sha256=other.digest,
                summary="b", locator=other.locator,
                expected_row_id=row_one)
        finally:
            conn.close()
        retry = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V2,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertFalse(retry["ok"])
        self.assertEqual(retry["pointer"]["status"], "rejected")
        self.assertEqual(retry["journal_state"], "quarantined")
        conn = _open_rw(env.store_path)
        try:
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.full_sha256, other.digest)
        finally:
            conn.close()


class FlushRestartRecoveryTests(unittest.TestCase):
    """A flush that crashed AFTER its receipts were persisted and its
    entries removed, but BEFORE the journal/intent reconciliation: the
    next flush must recover from the persisted receipt + queued-state
    intent — not report a clean no-op while the journal stays ACTIVE."""

    def test_applied_receipt_orphan_recovers(self):
        from knowledge.delivery import flush_to_hub

        env = _Env()
        hub = _EnginePointerHub(env.store_path, apply_ok=False)
        first = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertEqual(first["pointer"]["status"], "queued")
        # The crash: the drain persists receipts + empties the queue, but
        # the reconciliation never runs.
        hub.apply_ok = True
        raw = flush_to_hub(env.delivery, hub)
        self.assertEqual(raw["applied"], [first["pointer"]["op_id"]])
        self.assertEqual(env.delivery.pending(), [])
        self.assertEqual(env.journal.entry_for(
            "notes", "run-notes", namespace="user:global").state,
            "pointer_queued")
        # The restarted flush recovers from the persisted receipt.
        result = workflow.flush(journal=env.journal, delivery=env.delivery,
                                http=hub)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["recovered_from_receipts"], 1)
        self.assertEqual(env.journal.entry_for(
            "notes", "run-notes", namespace="user:global").state,
            "applied")
        intent = env.delivery.get_intent("knowledge:notes:run-notes",
                                         namespace="user:global")
        self.assertEqual(intent["state"], "applied")
        self.assertIsNotNone(intent["row_id"])

    def test_rejected_receipt_orphan_recovers_terminal(self):
        from knowledge.delivery import flush_to_hub

        env = _Env()
        hub = _EnginePointerHub(env.store_path)
        first = workflow.capture(
            target_id="notes", logical_key="run-notes", text=NOTE_V1,
            mode="remote", config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertTrue(first["ok"], first)
        conn = _open_rw(env.store_path)
        try:
            row_one = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes").row_id
        finally:
            conn.close()
        # A stale v2 attempt whose verdict (rejection) persisted while the
        # reconciliation crashed.
        doc2 = prepare_document("notes", "run-notes", NOTE_V2)
        env.journal.record_intent(
            target_id="notes", logical_key="run-notes",
            locator=doc2.locator, digest=doc2.digest,
            namespace="user:global")
        for state in ("doc_verified", "pointer_queued"):
            env.journal.mark(target_id="notes", logical_key="run-notes",
                             state=state, namespace="user:global")
        env.delivery.set_intent(
            ref="knowledge:notes:run-notes", namespace="user:global",
            fields={"target": "notes", "key": "run-notes",
                    "namespace": "user:global", "digest": doc2.digest,
                    "locator": doc2.locator, "version": 2,
                    "expected_row_id": "bogus-stale-row", "row_id": None,
                    "state": "queued", "op_id": "kl-orphan",
                    "staked": True})
        env.delivery.enqueue({
            "namespace": "user:global", "target": "notes",
            "key": "run-notes", "version": 2, "locator": doc2.locator,
            "fullhash": [doc2.digest[i * 8:(i + 1) * 8] for i in range(8)],
            "summary": "stale", "date": "2026-11-13T00:00:00Z",
            "expected_row_id": "bogus-stale-row", "op_id": "kl-orphan"})
        raw = flush_to_hub(env.delivery, hub)
        self.assertEqual(len(raw["rejected"]), 1)
        self.assertEqual(raw["rejected"][0]["op_id"], "kl-orphan")
        self.assertEqual(env.journal.entry_for(
            "notes", "run-notes", namespace="user:global").state,
            "pointer_queued")
        result = workflow.flush(journal=env.journal, delivery=env.delivery,
                                http=hub)
        self.assertFalse(result["ok"])
        self.assertEqual(result["recovered_from_receipts"], 1)
        self.assertEqual(env.journal.entry_for(
            "notes", "run-notes", namespace="user:global").state,
            "quarantined")
        intent = env.delivery.get_intent("knowledge:notes:run-notes",
                                         namespace="user:global")
        # FB-017: the pointer_cas_stale rejection records the RETRYABLE
        # cas_stale intent state in the restart-recovery lane too.
        self.assertEqual(intent["state"], "cas_stale")


class CreateFailureTests(unittest.TestCase):
    """FB-007 (workflow side): a typed create failure leaves the journal
    intent at doc_pending — no advance to doc_verified, no pointer queue
    transition — and surfaces a clean, content-free WorkflowError.
    FB-021: an unreadable note at the READ surface is likewise typed —
    the workflow never lets a raw OSError escape as a traceback."""

    def test_unreadable_note_read_surfaces_typed_workflow_error(self):
        """The CLI's read path catches only WorkflowError (cli.py) and
        _read_current catches only (TargetError, ValueError): the
        MarkdownStore read must convert an OSError itself (FB-021), so
        the workflow surface stays a clean, content-free error."""
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            with mock.patch("knowledge.documents._read_bounded",
                            side_effect=PermissionError("denied")):
                with self.assertRaises(workflow.WorkflowError) as ctx:
                    workflow.read(
                        target_id="notes", logical_key="run-notes",
                        mode="local", conn=conn, config=env.config(),
                        journal=env.journal, delivery=env.delivery)
            self.assertIn("PermissionError", str(ctx.exception))
            self.assertNotIsInstance(ctx.exception, OSError)
        finally:
            conn.close()

    def test_create_failure_keeps_doc_pending_and_recovers(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            def broken_link(src, dst, **_kw):
                raise OSError("simulated publish failure")

            with mock.patch("os.link", broken_link):
                with self.assertRaises(workflow.WorkflowError) as ctx:
                    workflow.capture(
                        target_id="notes", logical_key="run-notes",
                        text=NOTE_V1, mode="local", conn=conn,
                        config=env.config(), journal=env.journal,
                        delivery=env.delivery)
            self.assertNotIn("Pipefail", str(ctx.exception),
                             "the error must stay content-free")
            # The intent stays doc_pending: no doc_verified advance, no
            # pointer_queued transition, nothing enqueued.
            entry = env.journal.entry_for(
                "notes", "run-notes", namespace="user:global")
            self.assertEqual(entry.state, "doc_pending")
            self.assertEqual(env.delivery.pending(), [])
            intent = env.delivery.get_intent(
                "knowledge:notes:run-notes", namespace="user:global")
            self.assertEqual(intent["state"], "staked")
            self.assertIsNone(store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes"))
            self.assertEqual(list(env.vault.rglob("*.md")), [],
                             "no partial final was published")
            # The retry with a healthy link completes end to end.
            result = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["journal_state"], "applied")
        finally:
            conn.close()


class FlushSnapshotCostTests(unittest.TestCase):
    """FB-013: one workflow flush takes exactly ONE delivery sidecar
    snapshot for the whole restart-recovery pass (the per-receipt re-read
    made flush cost quadratic in persisted receipts)."""

    def test_exactly_one_snapshot_per_flush(self):
        env = _Env()
        delivery = env.delivery
        # Two orphan receipts (entries long gone from the queue, intents
        # still naming the ops) drive the recovery pass.
        for index in (1, 2):
            key = "run/orphan-%d" % index
            doc = prepare_document("notes", key, "orphan body %d\n" % index)
            delivery.set_intent(
                ref="knowledge:notes:%s" % key, namespace="user:global",
                fields={"target": "notes", "key": key,
                        "namespace": "user:global", "digest": doc.digest,
                        "locator": doc.locator, "version": 1,
                        "expected_row_id": None, "row_id": None,
                        "state": "queued", "op_id": "kl-orphan-%d" % index,
                        "staked": True})
            delivery.record_receipt({
                "op_id": "kl-orphan-%d" % index, "target": "notes",
                "key": key, "status": "committed",
                "link_status": "created", "version": 1,
                "row_id": "row-%d" % index, "error": None})
        calls = {"snapshot": 0}
        real_snapshot = delivery.snapshot

        def counting_snapshot():
            calls["snapshot"] += 1
            return real_snapshot()

        with mock.patch.object(delivery, "snapshot", counting_snapshot):
            result = workflow.flush(journal=env.journal,
                                    delivery=delivery, http=None)
        self.assertEqual(result["recovered_from_receipts"], 2, result)
        self.assertEqual(calls["snapshot"], 1,
                         "exactly one sidecar snapshot per flush")
        for index in (1, 2):
            intent = delivery.get_intent(
                "knowledge:notes:run/orphan-%d" % index,
                namespace="user:global")
            self.assertEqual(intent["state"], "applied")


class JournalFreshParentTests(unittest.TestCase):
    """A DIRECT constructor against a fresh nested path works: the lock
    file's parent is created before the lock is opened (no caller-side
    mkdir workaround required)."""

    def test_direct_constructor_nested_tmp(self):
        nested = (Path(tempfile.mkdtemp(prefix="zmem-knwf-jrn-"))
                  / "deep" / "nested" / "journal.json")
        self.assertFalse(nested.parent.exists())
        journal = KnowledgeJournal(nested)
        doc = prepare_document("notes", "fresh", "fresh parent body\n")
        entry = journal.record_intent(
            target_id="notes", logical_key="fresh", locator=doc.locator,
            digest=doc.digest, namespace="user:global")
        self.assertEqual(entry.state, "doc_pending")
        self.assertTrue(nested.exists())
        marked = journal.mark(target_id="notes", logical_key="fresh",
                              state="doc_verified", namespace="user:global")
        self.assertEqual(marked.state, "doc_verified")


class RemoteStakeTests(unittest.TestCase):
    """The remote predecessor is the AUTHORITATIVE hub pointer (the
    capability-gated knowledge_pointer read), so a SECOND host can stake
    and advance a pointer it never captured locally."""

    def test_second_host_stakes_hub_pointer(self):
        env = _Env()
        existing = prepare_document("notes", "run-notes",
                                    "first host body\n")
        hub = _PointerHub(pointer={
            "row_id": "row-1", "version": 1, "locator": existing.locator,
            "full_sha256": existing.digest, "summary": "s"})
        result = workflow.capture(
            target_id="notes", logical_key="run-notes",
            text="second host newer body\n", mode="remote",
            config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["completed"])
        self.assertEqual(result["version"], 2)
        self.assertEqual(hub.pointer_reads, 1)
        sent = hub.ops_seen[-1][0]["args"]
        self.assertEqual(sent["expected_row_id"], "row-1")
        self.assertEqual(sent["version"], 2)
        self.assertEqual(sent["namespace"], "user:global")

    def test_crash_retry_reuses_fixed_stake_not_newer_pointer(self):
        env = _Env()
        first = prepare_document("notes", "run-notes", "first body\n")
        hub = _PointerHub(pointer={
            "row_id": "row-1", "version": 1, "locator": first.locator,
            "full_sha256": first.digest, "summary": "s"}, apply_ok=False)
        staked = workflow.capture(
            target_id="notes", logical_key="run-notes",
            text="staked body\n", mode="remote", config=env.config(),
            journal=env.journal, delivery=env.delivery, http=hub)
        self.assertEqual(staked["pointer"]["status"], "queued")
        self.assertFalse(staked["ok"])
        self.assertFalse(staked["completed"])
        self.assertTrue(staked["doc_published"])
        # Another host advances the hub pointer while ours sits queued.
        other = prepare_document("notes", "run-notes", "other host v2\n")
        hub.pointer = {"row_id": "row-2", "version": 2,
                       "locator": other.locator,
                       "full_sha256": other.digest, "summary": "o"}
        retry = workflow.capture(
            target_id="notes", logical_key="run-notes",
            text="staked body\n", mode="remote", config=env.config(),
            journal=env.journal, delivery=env.delivery, http=hub)
        # The FIXED stake is reused: the queued op still carries row-1/v2
        # — never silently refreshed to the newer pointer row-2.
        self.assertEqual(retry["pointer"]["status"], "queued")
        pending = env.delivery.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["expected_row_id"], "row-1")
        self.assertEqual(pending[0]["version"], 2)
        sent = hub.ops_seen[-1][0]["args"]
        self.assertEqual(sent["expected_row_id"], "row-1")
        intent = env.delivery.get_intent("knowledge:notes:run-notes",
                                         namespace="user:global")
        self.assertEqual(intent["expected_row_id"], "row-1")


class StakeLawTests(unittest.TestCase):
    """The stake is durable BEFORE the create and FIXED across retries: a
    crash-retry against a pointer another writer advanced is an honest
    cas_stale, never a silent supersede."""

    def test_local_retry_fixed_stale_stake_is_cas_stale(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            first = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertTrue(first["ok"])
            row_one = first["pointer"]["row_id"]
            # Host A staked row_one for its v2 durably, then crashed.
            doc2 = prepare_document("notes", "run-notes", NOTE_V2)
            env.journal.record_intent(
                target_id="notes", logical_key="run-notes",
                locator=doc2.locator, digest=doc2.digest,
                namespace="user:global")
            env.delivery.set_intent(
                ref="knowledge:notes:run-notes", namespace="user:global",
                fields={"target": "notes", "key": "run-notes",
                        "namespace": "user:global", "digest": doc2.digest,
                        "locator": doc2.locator, "version": 2,
                        "expected_row_id": row_one, "row_id": None,
                        "state": "staked", "op_id": None, "staked": True})
            # Host B advances the pointer to ITS v2 while A is down.
            other = prepare_document("notes", "run-notes", "host B wins\n")
            store_knowledge.link_pointer(
                conn, namespace="user:global", target="notes",
                key="run-notes", version=2, full_sha256=other.digest,
                summary="b", locator=other.locator,
                expected_row_id=row_one)
            # A retries the SAME screened content: the fixed stake is NOT
            # refreshed to B's row — honest cas_stale; B's pointer lives.
            retry = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V2,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertFalse(retry["ok"])
            self.assertFalse(retry["completed"])
            self.assertTrue(retry["doc_published"])
            self.assertEqual(retry["pointer"]["status"], "cas_stale")
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.full_sha256, other.digest)
            # The stale attempt is TERMINAL (quarantined), not ACTIVE
            # forever, and its fixed stake is kept on the record.
            self.assertEqual(retry["journal_state"], "quarantined")
            self.assertEqual(env.journal.entry_for(
                "notes", "run-notes", namespace="user:global").state,
                "quarantined")
            self.assertEqual(env.journal.pending(), ())
            intent = env.delivery.get_intent("knowledge:notes:run-notes",
                                             namespace="user:global")
            self.assertEqual(intent["state"], "cas_stale")
            self.assertEqual(intent["expected_row_id"], row_one)
            # NEW content recovers on top of B's pointer: fresh journal
            # entry, fresh observation, advanced.
            recovered = workflow.capture(
                target_id="notes", logical_key="run-notes",
                text="host A recovers\n", mode="local", conn=conn,
                config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertTrue(recovered["ok"], recovered)
            self.assertEqual(recovered["pointer"]["status"], "advanced")
            self.assertEqual(recovered["version"], 3)
            self.assertEqual(recovered["journal_state"], "applied")
            states = [e.state for e in env.journal.entries()]
            self.assertEqual(states.count("quarantined"), 1)
        finally:
            conn.close()

    def test_cas_loser_never_clobbers_entry_another_writer_applied(self):
        """The quarantine guard: when the SAME screened content already
        landed through another writer (shared journal entry driven to
        applied), a stale-stake retry reports cas_stale but leaves the
        applied journal entry untouched."""
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            first = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            row_one = first["pointer"]["row_id"]
            doc2 = prepare_document("notes", "run-notes", NOTE_V2)
            # This host's v2 attempt reached pointer_queued with a stake on
            # row_one ...
            env.journal.record_intent(
                target_id="notes", logical_key="run-notes",
                locator=doc2.locator, digest=doc2.digest,
                namespace="user:global")
            env.delivery.set_intent(
                ref="knowledge:notes:run-notes", namespace="user:global",
                fields={"target": "notes", "key": "run-notes",
                        "namespace": "user:global", "digest": doc2.digest,
                        "locator": doc2.locator, "version": 2,
                        "expected_row_id": row_one, "row_id": None,
                        "state": "staked", "op_id": None, "staked": True})
            # ... while another writer landed v2 and then a v3 on top, and
            # drove the SHARED v2 journal entry to applied.
            store_knowledge.link_pointer(
                conn, namespace="user:global", target="notes",
                key="run-notes", version=2, full_sha256=doc2.digest,
                summary="v2", locator=doc2.locator,
                expected_row_id=row_one)
            for state in ("doc_verified", "pointer_queued", "applied"):
                env.journal.mark(target_id="notes", logical_key="run-notes",
                                 state=state, namespace="user:global")
            row_two = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes").row_id
            v3 = prepare_document("notes", "run-notes", "writer B v3\n")
            store_knowledge.link_pointer(
                conn, namespace="user:global", target="notes",
                key="run-notes", version=3, full_sha256=v3.digest,
                summary="v3", locator=v3.locator, expected_row_id=row_two)
            retry = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V2,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertFalse(retry["ok"])
            self.assertEqual(retry["pointer"]["status"], "cas_stale")
            # The applied record survives — never rewritten to quarantined.
            self.assertEqual(retry["journal_state"], "applied")
            self.assertEqual([e.state for e in env.journal.entries()],
                             ["applied", "applied"])
        finally:
            conn.close()


class NamespaceIdentityTests(unittest.TestCase):
    """Full identity = (namespace, target, key): no cross-namespace
    crosstalk in stakes, intents, journal entries, pointers or the queue."""

    def test_two_namespaces_same_target_key_stay_separate(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            a = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                namespace="user:global", mode="local", conn=conn,
                config=env.config(), journal=env.journal,
                delivery=env.delivery)
            b = workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                namespace="project:alpha", mode="local", conn=conn,
                config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertTrue(a["ok"])
            self.assertTrue(b["ok"])
            # Two distinct pointer rows, both v1, same digest.
            pa = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            pb = store_knowledge.get_pointer(
                conn, "project:alpha", "notes", "run-notes")
            self.assertIsNotNone(pa)
            self.assertIsNotNone(pb)
            self.assertEqual(pa.version, 1)
            self.assertEqual(pb.version, 1)
            self.assertNotEqual(pa.row_id, pb.row_id)
            # Two distinct journal entries, both applied.
            self.assertEqual(env.journal.entry_for(
                "notes", "run-notes", namespace="user:global").state,
                "applied")
            self.assertEqual(env.journal.entry_for(
                "notes", "run-notes", namespace="project:alpha").state,
                "applied")
            # Two distinct intent records keyed by the FULL identity.
            ia = env.delivery.get_intent("knowledge:notes:run-notes",
                                         namespace="user:global")
            ib = env.delivery.get_intent("knowledge:notes:run-notes",
                                         namespace="project:alpha")
            self.assertIsNotNone(ia)
            self.assertIsNotNone(ib)
            self.assertEqual(ia["namespace"], "user:global")
            self.assertEqual(ib["namespace"], "project:alpha")
        finally:
            conn.close()

    def test_queue_dedup_includes_namespace(self):
        env = _Env()
        base = {"target": "notes", "key": "run-notes", "version": 1,
                "locator": "run-notes/x.md", "fullhash": ["aaaaaaaa"] * 8,
                "summary": "s", "date": "2026-11-13T00:00:00Z",
                "expected_row_id": None}
        env.delivery.enqueue(dict(base, namespace="user:global"))
        env.delivery.enqueue(dict(base, namespace="project:alpha"))
        env.delivery.enqueue(dict(base, namespace="user:global"))
        pending = env.delivery.pending()
        self.assertEqual(
            len(pending), 2,
            "same target/key/locator in two namespaces are two entries; a "
            "same-namespace retry dedupes to one")


class JournalVisibilityTests(unittest.TestCase):
    """A journal failure is VISIBLE: only a checked identical state may
    reconcile a mark refusal away; nothing claims completion against a
    journal that refused to record it."""

    def test_quarantined_intent_refused_before_create(self):
        env = _Env()
        doc = prepare_document("notes", "run-notes", NOTE_V1)
        env.journal.record_intent(
            target_id="notes", logical_key="run-notes",
            locator=doc.locator, digest=doc.digest,
            namespace="user:global")
        env.journal.mark(target_id="notes", logical_key="run-notes",
                         state="quarantined", namespace="user:global")
        with self.assertRaises(workflow.WorkflowError) as ctx:
            workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="remote", config=env.config(), journal=env.journal,
                delivery=env.delivery, http=_UnsupportedHub())
        self.assertIn("quarantined", str(ctx.exception))
        self.assertEqual(list(env.vault.rglob("*.md")), [],
                         "the refusal precedes the create")

    def test_mark_failure_surfaces_never_swallowed(self):
        env = _Env()

        class _BrokenMark(KnowledgeJournal):
            def mark(self, **_kw):
                raise JournalError("journal disk full")

        doc = prepare_document("notes", "run-notes", NOTE_V1)
        broken = _BrokenMark(Path(env.tmp) / "knowledge" / "journal.json")
        broken.record_intent(target_id="notes", logical_key="run-notes",
                             locator=doc.locator, digest=doc.digest,
                             namespace="user:global")
        with self.assertRaises(workflow.WorkflowError) as ctx:
            workflow._journal_mark(
                broken, target_id="notes", logical_key="run-notes",
                state="doc_verified", namespace="user:global")
        self.assertIn("journal refused", str(ctx.exception))

    def test_identical_terminal_state_reconciles(self):
        env = _Env()
        doc = prepare_document("notes", "run-notes", NOTE_V1)
        env.journal.record_intent(
            target_id="notes", logical_key="run-notes",
            locator=doc.locator, digest=doc.digest,
            namespace="user:global")
        for state in ("doc_verified", "pointer_queued", "applied"):
            env.journal.mark(target_id="notes", logical_key="run-notes",
                             state=state, namespace="user:global")
        # Reconciling an already-applied entry must NOT raise.
        workflow._journal_mark(
            env.journal, target_id="notes", logical_key="run-notes",
            state="applied", namespace="user:global")


class DeliveryLockTests(unittest.TestCase):
    """The sidecar lock is the journal's OS byte lock: a held lock is
    busy (bounded), never deleted, never taken over by age."""

    def test_held_lock_is_busy_and_never_unlinked(self):
        from knowledge.delivery import (  # noqa: PLC0415
            DeliveryError as _DeliveryError, _try_lock_nb, _unlock)

        env = _Env()
        sidecar = Path(env.tmp) / "knowledge" / "other-delivery.json"
        lock = sidecar.with_name(sidecar.name + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        entry = {"namespace": "user:global", "target": "notes",
                 "key": "run-notes", "version": 1,
                 "locator": "run-notes/x.md",
                 "fullhash": ["aaaaaaaa"] * 8, "summary": "s",
                 "date": "2026-11-13T00:00:00Z", "expected_row_id": None}
        fd = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            self.assertTrue(_try_lock_nb(fd))
            tight = KnowledgeDelivery(sidecar, lock_timeout_s=0.3)
            with self.assertRaises(_DeliveryError) as ctx:
                tight.enqueue(dict(entry))
            self.assertIn("lock busy", str(ctx.exception))
            self.assertTrue(lock.exists(),
                            "a live lock is never deleted (no unlink race)")
        finally:
            _unlock(fd)
            os.close(fd)
        # Once the holder releases, the next writer proceeds.
        stored = KnowledgeDelivery(sidecar, lock_timeout_s=2.0).enqueue(
            dict(entry))
        self.assertEqual(stored["status"], "queued")


class ReadIntegrityTests(unittest.TestCase):
    """FB-011 (2026-11-14): `read` VERIFIES — the actual digest of the
    bytes just read is compared with the expected digest BEFORE any
    decode or output.  A mismatch is a refusal with NO content bytes in
    the result envelope or any CLI stream; `check`'s contract (ok:false /
    matches:false / exit 1 / no content) is unchanged."""

    DISTINCT = "ZIRCONIUM-HAMMOCK-CRUCIBLE distinctive first line\n"

    def _captured_env(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            result = workflow.capture(
                target_id="notes", logical_key="run-notes",
                text=NOTE_V1, mode="local", conn=conn,
                config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertTrue(result["ok"], result)
        finally:
            conn.close()
        return env

    @staticmethod
    def _tamper(env):
        note_files = list(env.vault.rglob("*.md"))
        assert len(note_files) == 1
        note_files[0].write_bytes(b"tampered bytes replacing the note\n")

    def test_local_mismatch_refusal_zero_content_anywhere(self):
        env = self._captured_env()
        self._tamper(env)
        conn = _open_rw(env.store_path)
        try:
            result = workflow.read(
                target_id="notes", logical_key="run-notes", mode="local",
                conn=conn, config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertFalse(result["ok"], result)
            self.assertEqual(result["reason"], "digest-mismatch")
            self.assertNotIn("content", result)
            self.assertEqual(len(result["expected_digest"]), 64)
            self.assertEqual(len(result["actual_digest"]), 64)
            self.assertNotEqual(result["expected_digest"],
                                result["actual_digest"])
            # check contract unchanged: REPORTS the drift, no content.
            check = workflow.check(
                target_id="notes", logical_key="run-notes", mode="local",
                conn=conn, config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertFalse(check["ok"])
            self.assertFalse(check["matches"])
            self.assertNotIn("content", check)
        finally:
            conn.close()

    def test_matching_digest_still_returns_content(self):
        env = self._captured_env()
        conn = _open_rw(env.store_path)
        try:
            result = workflow.read(
                target_id="notes", logical_key="run-notes", mode="local",
                conn=conn, config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["content"],
                             NOTE_V1.rstrip("\n") + "\n")
            self.assertEqual(result["expected_digest"],
                             result["actual_digest"])
        finally:
            conn.close()

    def test_remote_mismatch_refusal_no_content(self):
        host_b = _Env()
        doc = prepare_document("notes", "run-notes", NOTE_V1)
        # The hub authoritatively points at doc's locator, but this host's
        # vault holds DIFFERENT bytes at that path.
        rel = doc.locator.split("/")
        note_dir = host_b.vault.joinpath(*rel[:-1])
        note_dir.mkdir(parents=True, exist_ok=True)
        note_dir.joinpath(rel[-1]).write_bytes(b"not the published bytes\n")
        hub = _PointerHub(pointer={
            "row_id": "row-11", "version": 1, "locator": doc.locator,
            "full_sha256": doc.digest, "summary": "s"})
        result = workflow.read(
            target_id="notes", logical_key="run-notes", mode="remote",
            config=host_b.config(), journal=host_b.journal,
            delivery=host_b.delivery, http=hub)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["reason"], "digest-mismatch")
        self.assertNotIn("content", result)
        self.assertEqual(result["provenance"], "hub-pointer")
        check = workflow.check(
            target_id="notes", logical_key="run-notes", mode="remote",
            config=host_b.config(), journal=host_b.journal,
            delivery=host_b.delivery, http=hub)
        self.assertFalse(check["ok"])
        self.assertFalse(check["matches"])
        self.assertNotIn("content", check)

    def test_malformed_locator_is_typed_content_free_error(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            for bad in ("not-a-locator", "run-notes/nothex.md",
                        "run-notes/" + "a" * 64 + ".md", ""):
                with self.subTest(locator=bad):
                    with self.assertRaises(workflow.WorkflowError) as ctx:
                        workflow.read(
                            target_id="notes", logical_key="run-notes",
                            locator=bad, mode="local", conn=conn,
                            config=env.config(), journal=env.journal,
                            delivery=env.delivery)
                    self.assertIn("malformed", str(ctx.exception))
        finally:
            conn.close()

    def test_non_utf8_digest_matching_read_is_typed_error(self):
        """A hand-crafted locator whose digest MATCHES non-UTF-8 bytes: the
        digest comparison passes and the decode failure must surface as a
        typed, content-free WorkflowError (COR-013), never a raw
        UnicodeDecodeError traceback."""
        import hashlib

        from knowledge.documents import version_locator

        env = _Env()
        raw = b"\xff\xfe broken utf8 payload \x81\n"
        digest = hashlib.sha256(raw).hexdigest()
        locator = version_locator("run-notes", digest)
        rel = locator.split("/")
        note_dir = env.vault.joinpath(*rel[:-1])
        note_dir.mkdir(parents=True, exist_ok=True)
        note_dir.joinpath(rel[-1]).write_bytes(raw)
        conn = _open_rw(env.store_path)
        try:
            with self.assertRaises(workflow.WorkflowError) as ctx:
                workflow.read(
                    target_id="notes", logical_key="run-notes",
                    locator=locator, mode="local", conn=conn,
                    config=env.config(), journal=env.journal,
                    delivery=env.delivery)
            self.assertIn("not valid UTF-8", str(ctx.exception))
        finally:
            conn.close()

    def test_cli_mismatch_refusal_no_content_any_stream(self):
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-rdmis-")
        vault = Path(tmp) / "vault"
        vault.mkdir()
        (Path(tmp) / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                "notes": {"kind": "markdown", "root": str(vault)},
            }},
        }), encoding="utf-8")
        init = subprocess.run(
            [sys.executable, str(STORE_PY), "init"], capture_output=True,
            text=True,
            env={**{k: v for k, v in os.environ.items()
                    if not k.startswith("ZMEM_")},
                 "ZMEM_HOME": str(REPO_ROOT),
                 "ZMEM_STORE": os.path.join(tmp, "store.sqlite"),
                 "ZMEM_DATA": tmp, "ZMEM_MODEL_AUTODOWNLOAD": "0",
                 "PYTHONIOENCODING": "utf-8"},
            cwd=str(REPO_ROOT), timeout=180)
        self.assertEqual(init.returncode, 0, init.stderr[-400:])

        def run(*argv):
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("ZMEM_")}
            env.update({
                "ZMEM_HOME": str(REPO_ROOT),
                "ZMEM_STORE": os.path.join(tmp, "store.sqlite"),
                "ZMEM_DATA": tmp, "ZMEM_MODEL_AUTODOWNLOAD": "0",
                "PYTHONIOENCODING": "utf-8",
            })
            return subprocess.run(
                [sys.executable, str(STORE_PY), "knowledge", *argv],
                capture_output=True, text=True, env=env,
                cwd=str(REPO_ROOT), timeout=180)

        secret_body = "TAMPERMARKER-UNIQUE-BODY-7f3a"
        cap = run("capture", "--target", "notes", "--key", "run-notes",
                  "--content", secret_body, "--json")
        self.assertEqual(cap.returncode, 0, cap.stderr[-300:])
        tampered = list(vault.rglob("*.md"))
        self.assertEqual(len(tampered), 1)
        tampered[0].write_text("replaced content\n", encoding="utf-8")

        mis = run("read", "--target", "notes", "--key", "run-notes",
                  "--json")
        self.assertEqual(mis.returncode, 1,
                         "%r %r" % (mis.stdout[-200:], mis.stderr[-200:]))
        payload = json.loads(mis.stdout.splitlines()[0])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["reason"], "digest-mismatch")
        self.assertNotIn("content", payload)
        self.assertNotIn("replaced content", mis.stdout)
        self.assertNotIn(secret_body, mis.stdout + mis.stderr)

        plain = run("read", "--target", "notes", "--key", "run-notes")
        self.assertEqual(plain.returncode, 1)
        self.assertNotIn("replaced content", plain.stdout)
        self.assertEqual(plain.stdout, "")
        self.assertIn("digest-mismatch", plain.stderr)

        check = run("check", "--target", "notes", "--key", "run-notes",
                    "--json")
        self.assertEqual(check.returncode, 1)
        check_payload = json.loads(check.stdout.splitlines()[0])
        self.assertFalse(check_payload["ok"])
        self.assertFalse(check_payload["matches"])
        self.assertNotIn("content", check_payload)

        bad_locator = run("read", "--target", "notes", "--key",
                          "run-notes", "--locator", "nope", "--json")
        self.assertEqual(bad_locator.returncode, 2)
        err = json.loads(bad_locator.stdout.splitlines()[0])
        self.assertFalse(err["ok"])
        self.assertIn("malformed", err["error"])
        self.assertNotIn("Traceback", bad_locator.stderr)


class DefaultSummaryPlaceholderTests(unittest.TestCase):
    """FB-012 (2026-11-14): the default pointer summary is the FIXED
    placeholder `knowledge note <key>` — never derived from the note body.
    An explicit --summary still rides verbatim (and is still screened —
    SummaryScreenTests above)."""

    DISTINCT = "ZIRCONIUM-HAMMOCK-CRUCIBLE distinctive first line"

    def test_default_summary_is_placeholder_never_body(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            result = workflow.capture(
                target_id="notes", logical_key="run-notes",
                text=self.DISTINCT + "\nsecond line\n", mode="local",
                conn=conn, config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertTrue(result["ok"], result)
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.summary, "knowledge note run-notes")
            self.assertNotIn("ZIRCONIUM", pointer.summary)
            self.assertNotIn("first line", pointer.summary)
        finally:
            conn.close()
        # Remote lane: the enqueued op's summary is the same placeholder
        # (the queue entry carries pointer metadata only). _PointerHub
        # records the ops the apply lane received.
        hub = _PointerHub(pointer=None)
        remote = workflow.capture(
            target_id="notes", logical_key="run-notes2",
            text=self.DISTINCT + " two\n", mode="remote",
            config=env.config(), journal=env.journal,
            delivery=env.delivery, http=hub)
        self.assertTrue(remote["ok"], remote)
        seen = [op for batch in hub.ops_seen for op in batch]
        self.assertTrue(seen, "the capable hub saw the enqueued op")
        summaries = {str(op["args"].get("summary")) for op in seen}
        self.assertIn("knowledge note run-notes2", summaries)
        for summary in summaries:
            self.assertNotIn("ZIRCONIUM", summary)

    def test_explicit_summary_still_flows_verbatim(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            result = workflow.capture(
                target_id="notes", logical_key="run-notes",
                text=NOTE_V1, summary="operator authored deploy note",
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertTrue(result["ok"], result)
            pointer = store_knowledge.get_pointer(
                conn, "user:global", "notes", "run-notes")
            self.assertEqual(pointer.summary, "operator authored deploy note")
        finally:
            conn.close()


class StatusCorruptionTests(unittest.TestCase):
    """FB-016 (2026-11-14): duplicate live verified pointer rows are
    REPORTED, not swallowed — status answers ok:false with a structured,
    content-free corruption entry and a nonzero exit; capture against the
    corruption is one clean typed JSON error (never a KnowledgeError
    traceback), leaving the journal at doc_pending."""

    def _corrupted_env(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            result = workflow.capture(
                target_id="notes", logical_key="run-notes",
                text=NOTE_V1, mode="local", conn=conn,
                config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertTrue(result["ok"], result)
            # Store surgery: a SECOND live verified row for the same ref —
            # exactly the corruption get_pointer treats as unrecoverable.
            other = prepare_document("notes", "run-notes",
                                     "other body entirely\n")
            conn.execute(
                "INSERT INTO memory (id, namespace, type, content, tags, "
                "source_ref, source_hash, confidence, signal, valid_from, "
                "superseded_at, ingestion_ts, retrieval_count, "
                "last_retrieved, taint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), "user:global", "fact",
                 store_knowledge.build_payload(
                     target="notes", key="run-notes", version=5,
                     full_sha256=other.digest,
                     summary="corrupt duplicate"),
                 "knowledge", "knowledge:notes:run-notes", "", 0.5, "none",
                 "2026-11-14T00:00:00Z", None, "2026-11-14T00:00:00Z",
                 0, None, "untrusted_tool"))
            conn.commit()
        finally:
            conn.close()
        return env

    def test_status_reports_corruption_structured(self):
        env = self._corrupted_env()
        conn = _open_rw(env.store_path)
        try:
            result = workflow.status(
                target_id="notes", logical_key="run-notes", mode="local",
                conn=conn, config=env.config(), journal=env.journal,
                delivery=env.delivery)
            self.assertFalse(result["ok"], result)
            self.assertEqual(len(result["corruption"]), 1)
            entry = result["corruption"][0]
            self.assertEqual((entry["target"], entry["key"]),
                             ("notes", "run-notes"))
            self.assertEqual(entry["code"], "duplicate-verified-rows")
            self.assertIn("verified", entry["error"])
            # the legitimate journal/queue rows still render
            self.assertTrue(result["journal"])
        finally:
            conn.close()

    def test_status_clean_store_stays_ok(self):
        env = _Env()
        conn = _open_rw(env.store_path)
        try:
            workflow.capture(
                target_id="notes", logical_key="run-notes", text=NOTE_V1,
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            result = workflow.status(
                mode="local", conn=conn, config=env.config(),
                journal=env.journal, delivery=env.delivery)
            self.assertTrue(result["ok"], result)
            self.assertNotIn("corruption", result)
        finally:
            conn.close()

    def test_cli_status_and_capture_under_corruption(self):
        env = self._corrupted_env()

        def run(*argv):
            run_env = {k: v for k, v in os.environ.items()
                       if not k.startswith("ZMEM_")}
            run_env.update({
                "ZMEM_HOME": str(REPO_ROOT),
                "ZMEM_STORE": env.store_path,
                "ZMEM_DATA": env.tmp, "ZMEM_MODEL_AUTODOWNLOAD": "0",
                "PYTHONIOENCODING": "utf-8",
            })
            return subprocess.run(
                [sys.executable, str(STORE_PY), "knowledge", *argv],
                capture_output=True, text=True, env=run_env,
                cwd=str(REPO_ROOT), timeout=180)

        status = run("status", "--target", "notes", "--key", "run-notes",
                     "--json")
        self.assertEqual(status.returncode, 1,
                         "%r %r" % (status.stdout[-300:],
                                    status.stderr[-300:]))
        payload = json.loads(status.stdout.splitlines()[0])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["corruption"][0]["code"],
                         "duplicate-verified-rows")
        self.assertNotIn("Traceback", status.stderr)

        plain = run("status", "--target", "notes", "--key", "run-notes")
        self.assertEqual(plain.returncode, 1)
        self.assertIn("corruption", plain.stderr)

        cap = run("capture", "--target", "notes", "--key", "run-notes",
                  "--content", "changed body under corruption",
                  "--json")
        self.assertEqual(cap.returncode, 2,
                         "%r %r" % (cap.stdout[-300:], cap.stderr[-300:]))
        lines = [ln for ln in cap.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1,
                         "the JSON error contract is one stdout line: %r"
                         % cap.stdout)
        err = json.loads(lines[0])
        self.assertFalse(err["ok"])
        self.assertIn("verified pointer rows", err["error"])
        self.assertNotIn("Traceback", cap.stderr)
        # the attempt's journal entry stays honestly doc_pending
        entry = env.journal.entry_for("notes", "run-notes",
                                      namespace="user:global")
        self.assertEqual(entry.state, "doc_pending")


class CaptureKillSwitchTests(unittest.TestCase):
    """FB-022 code half (2026-11-14): ZMEM_CAPTURE=0 refuses knowledge
    capture AND flush immediately — before sidecar creation, store
    opening, target writes, or network. read/check/status stay available;
    pending queue state is never deleted. Unset or 1 behaves normally."""

    def _run(self, tmp: str, *argv: str, capture_env: str | None = None):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ZMEM_")}
        env.update({
            "ZMEM_HOME": str(REPO_ROOT),
            "ZMEM_STORE": os.path.join(tmp, "store.sqlite"),
            "ZMEM_DATA": tmp,
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONIOENCODING": "utf-8",
        })
        if capture_env is not None:
            env["ZMEM_CAPTURE"] = capture_env
        return subprocess.run(
            [sys.executable, str(STORE_PY), "knowledge", *argv],
            capture_output=True, text=True, env=env, cwd=str(REPO_ROOT),
            timeout=180)

    @staticmethod
    def _enabled_config(tmp: str, vault: Path):
        (Path(tmp) / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                "notes": {"kind": "markdown", "root": str(vault)},
            }},
        }), encoding="utf-8")

    def test_capture_refused_before_any_side_effect(self):
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-kill-")
        vault = Path(tmp) / "vault"
        vault.mkdir()
        self._enabled_config(tmp, vault)
        proc = self._run(tmp, "capture", "--target", "notes",
                         "--key", "run-notes", "--content", NOTE_V1.strip(),
                         "--json", capture_env="0")
        self.assertEqual(proc.returncode, 2,
                         "%r %r" % (proc.stdout[-300:], proc.stderr[-300:]))
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, proc.stdout)
        payload = json.loads(lines[0])
        self.assertFalse(payload["ok"])
        self.assertIn("ZMEM_CAPTURE=0", payload["error"])
        # NOTHING was created or opened: no sidecar dir/journal, no store
        # file, no target write.
        self.assertFalse((Path(tmp) / "knowledge").exists(),
                         "the kill switch fires before default_journal() "
                         "pre-creates the sidecar dir")
        self.assertFalse((Path(tmp) / "store.sqlite").exists(),
                         "the kill switch fires before any store open")
        self.assertEqual(list(vault.rglob("*.md")), [],
                         "no target write happened")

    def test_flush_refused_and_pending_state_preserved(self):
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-killf-")
        (Path(tmp) / "knowledge").mkdir()
        queued_entry = {
            "op_id": "kl-keepme", "namespace": "user:global",
            "target": "notes", "key": "run-notes", "version": 1,
            "locator": "run-notes/x.md",
            "fullhash": ["aaaaaaaa"] * 8, "summary": "s",
            "date": "2026-11-14T00:00:00Z", "expected_row_id": None,
            "enqueued_at": "2026-11-14T00:00:00Z", "attempts": 0,
            "last_error": None, "status": "queued"}
        sidecar = Path(tmp) / "knowledge" / "delivery.json"
        sidecar.write_text(json.dumps({
            "version": 1, "queue": [queued_entry],
            "receipts": {}, "intents": {}}), encoding="utf-8")
        proc = self._run(tmp, "flush", "--json", capture_env="0")
        self.assertEqual(proc.returncode, 2,
                         "%r %r" % (proc.stdout[-300:], proc.stderr[-300:]))
        payload = json.loads(proc.stdout.splitlines()[0])
        self.assertFalse(payload["ok"])
        self.assertIn("ZMEM_CAPTURE=0", payload["error"])
        # pending state preserved verbatim
        after = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(after["queue"], [queued_entry])

    def test_unset_and_one_capture_normally(self):
        for value in (None, "1"):
            with self.subTest(zmem_capture=value):
                tmp = tempfile.mkdtemp(
                    prefix="zmem-knwf-killn%s" % (value or "unset"))
                vault = Path(tmp) / "vault"
                vault.mkdir()
                self._enabled_config(tmp, vault)
                init = subprocess.run(
                    [sys.executable, str(STORE_PY), "init"],
                    capture_output=True, text=True,
                    env={**{k: v for k, v in os.environ.items()
                            if not k.startswith("ZMEM_")},
                         "ZMEM_HOME": str(REPO_ROOT),
                         "ZMEM_STORE": os.path.join(tmp, "store.sqlite"),
                         "ZMEM_DATA": tmp,
                         "ZMEM_MODEL_AUTODOWNLOAD": "0",
                         "PYTHONIOENCODING": "utf-8"},
                    cwd=str(REPO_ROOT), timeout=180)
                self.assertEqual(init.returncode, 0, init.stderr[-400:])
                proc = self._run(tmp, "capture", "--target", "notes",
                                 "--key", "run-notes",
                                 "--content", NOTE_V1.strip(), "--json",
                                 capture_env=value)
                self.assertEqual(proc.returncode, 0,
                                 "%r %r" % (proc.stdout[-300:],
                                            proc.stderr[-300:]))
                self.assertTrue(json.loads(
                    proc.stdout.splitlines()[0])["ok"])

    def test_reads_and_status_available_under_kill_switch(self):
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-killr-")
        vault = Path(tmp) / "vault"
        vault.mkdir()
        self._enabled_config(tmp, vault)
        init = subprocess.run(
            [sys.executable, str(STORE_PY), "init"], capture_output=True,
            text=True,
            env={**{k: v for k, v in os.environ.items()
                    if not k.startswith("ZMEM_")},
                 "ZMEM_HOME": str(REPO_ROOT),
                 "ZMEM_STORE": os.path.join(tmp, "store.sqlite"),
                 "ZMEM_DATA": tmp, "ZMEM_MODEL_AUTODOWNLOAD": "0",
                 "PYTHONIOENCODING": "utf-8"},
            cwd=str(REPO_ROOT), timeout=180)
        self.assertEqual(init.returncode, 0, init.stderr[-400:])
        cap = self._run(tmp, "capture", "--target", "notes",
                        "--key", "run-notes", "--content", NOTE_V1.strip(),
                        "--json")
        self.assertEqual(cap.returncode, 0, cap.stderr[-300:])
        for argv, want_rc in (
                (("read", "--target", "notes", "--key", "run-notes"), 0),
                (("check", "--target", "notes", "--key", "run-notes",
                  "--json"), 0),
                (("status", "--json"), 0)):
            with self.subTest(cmd=argv[0]):
                proc = self._run(tmp, *argv, capture_env="0")
                self.assertEqual(proc.returncode, want_rc,
                                 "%r %r" % (proc.stdout[-300:],
                                            proc.stderr[-300:]))
        read = self._run(tmp, "read", "--target", "notes",
                         "--key", "run-notes", capture_env="0")
        self.assertEqual(read.stdout, NOTE_V1.rstrip("\n") + "\n")

    def test_disabled_config_flush_refuses_and_preserves(self):
        """A disabled knowledge config refuses flush BEFORE any store or
        hub access (INT-004/FB-022 family) and deletes nothing."""
        tmp = tempfile.mkdtemp(prefix="zmem-knwf-killd-")
        (Path(tmp) / "knowledge").mkdir()
        queued_entry = {
            "op_id": "kl-keepme2", "namespace": "user:global",
            "target": "notes", "key": "run-notes", "version": 1,
            "locator": "run-notes/x.md",
            "fullhash": ["bbbbbbbb"] * 8, "summary": "s",
            "date": "2026-11-14T00:00:00Z", "expected_row_id": None,
            "enqueued_at": "2026-11-14T00:00:00Z", "attempts": 0,
            "last_error": None, "status": "queued"}
        sidecar = Path(tmp) / "knowledge" / "delivery.json"
        sidecar.write_text(json.dumps({
            "version": 1, "queue": [queued_entry],
            "receipts": {}, "intents": {}}), encoding="utf-8")
        # config.json WITHOUT a knowledge object (default off)
        (Path(tmp) / "config.json").write_text("{}", encoding="utf-8")
        proc = self._run(tmp, "flush", "--json")
        self.assertEqual(proc.returncode, 2,
                         "%r %r" % (proc.stdout[-300:], proc.stderr[-300:]))
        payload = json.loads(proc.stdout.splitlines()[0])
        self.assertFalse(payload["ok"])
        self.assertIn("disabled", payload["error"])
        after = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(after["queue"], [queued_entry])


def _all_tests():
    return unittest.defaultTestLoader.loadTestsFromModule(
        sys.modules[__name__])


if __name__ == "__main__":
    unittest.main(verbosity=2)
