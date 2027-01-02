"""Repeated knowledge publication next to a local editor (issue #632).

test_conflict   an outside edit before, during and after a publication
test_unchanged  a repeated capture is skipped only when file, pointer row,
                version and digest all still match
test_retired    absent, retired, interrupted and restored are different
                states; a retirement is reversed only with a matching token
test_withdrawn  only a secret rescan withdraws a pointer
test_restore    a fault at each step of a restore can be repaired

Every case drives the real ``store.py`` command in a subprocess.  A small
driver can edit the note file, or stop the command, at a named boundary.
Expected digests come from the test's own text, never from a reply.

Run: python tests/test_product_journal.py
"""

from __future__ import annotations

import os
import tempfile

# Scratch store BEFORE the isolation guard import.
_TMP = tempfile.mkdtemp(prefix="zmem-pjournal-")
os.environ["ZMEM_STORE"] = os.path.join(_TMP, "store.sqlite")
os.environ.setdefault("ZMEM_MODEL_AUTODOWNLOAD", "0")

import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)

import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
sys.path.insert(0, str(SCRIPTS_DIR))

from storelib import knowledge as store_knowledge  # noqa: E402

TARGET = "vault"
NAMESPACE = "user:global"
DRIVER_STOP = 9

# action: [boundary, "edit", path, text], [boundary, "stop"],
# [boundary, "fail"], [boundary, "intent", key, text] or [boundary, "rival",
# arguments]: another command that stops just before its own link; with
# [..., path, text] an edit follows it.  "name#2" is the second time that the
# command reaches the boundary.
_DRIVER = r'''
import json, os, runpy, sqlite3, subprocess, sys
from pathlib import Path

scripts, action = sys.argv[1], json.loads(sys.argv[2])
sys.argv = [os.path.join(scripts, "store.py")] + sys.argv[3:]
sys.path.insert(0, scripts)

from knowledge import delivery, documents, journal
from knowledge.locking import LockError
from storelib import knowledge as store_knowledge

seen = {}


def reach(boundary):
    seen[boundary] = seen.get(boundary, 0) + 1
    if action[0] not in (boundary, "%s#%d" % (boundary, seen[boundary])):
        return
    action[0] = None
    if action[1] == "stop":
        raise SystemExit(9)
    if action[1] == "fail":
        if "intent" in boundary:
            raise delivery.DeliveryError("injected")
        if "pointer" in boundary:
            raise sqlite3.OperationalError("injected")
        raise LockError("injected")
    if action[1] == "rival":
        proc = subprocess.run(
            [sys.executable, __file__, scripts,
             json.dumps(["before-pointer", "stop"]), *action[2]],
            capture_output=True, timeout=120)
        assert proc.returncode == 9, proc.stderr
        del action[1:3]
        if not action[1:]:
            return
        action.insert(1, "edit")
    if action[1] == "retire":
        conn = sqlite3.connect(os.environ["ZMEM_STORE"], timeout=10.0)
        conn.row_factory = sqlite3.Row
        pointer = store_knowledge.get_pointer(
            conn, "user:global", "vault", action[2])
        conn.execute("BEGIN IMMEDIATE")
        assert store_knowledge.quarantine_pointer_row(
            conn, pointer.row_id, reason="test retire")
        conn.commit()
        conn.close()
        return
    if action[1] == "intent":
        from knowledge import workflow
        note = documents.prepare_document("vault", action[2], action[3])
        workflow.default_journal().record_intent(
            target_id="vault", logical_key=action[2], locator=note.locator,
            digest=note.digest, namespace="user:global")
        return
    path = Path(action[2])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(action[3].encode("utf-8"))


def around(owner, name, before, after):
    original = getattr(owner, name)

    def hooked(*args, **kwargs):
        reach(before)
        result = original(*args, **kwargs)
        reach(after)
        return result

    setattr(owner, name, hooked)


around(documents.MarkdownStore, "create", "before-create", "after-create")
around(documents.MarkdownStore, "read", "before-read", "after-read")
around(os, "link", "before-file-link", "after-file-link")
around(store_knowledge, "link_pointer", "before-pointer", "after-pointer")
around(store_knowledge, "prepare_link_pointer_embedding",
       "before-embedding", "after-embedding")
around(journal.KnowledgeJournal, "record_intent", "before-record",
       "after-record")
around(journal.KnowledgeJournal, "record_retry", "before-entry",
       "after-entry")
around(journal.KnowledgeJournal, "mark", "before-mark", "after-mark")
around(delivery.KnowledgeDelivery, "set_intent", "before-intent",
       "after-intent")
runpy.run_path(sys.argv[0], run_name="__main__")
'''


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Reply:
    def __init__(self, proc) -> None:
        self.code = proc.returncode
        self.out = proc.stdout.decode("utf-8", "replace")
        self.err = proc.stderr.decode("utf-8", "replace")

    @property
    def body(self) -> dict:
        assert self.out.strip(), (self.code, self.err[-1500:])
        return json.loads(self.out)

    def hides(self, *texts: str) -> None:
        for text in texts:
            assert text.strip() not in self.out + self.err, \
                "note text in a reply"


class _World:
    """One scratch store and one Markdown vault."""

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="zmem-pjournal-"))
        self.vault = self.root / "vault"
        self.vault.mkdir()
        (self.root / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                TARGET: {"kind": "markdown", "root": str(self.vault)}}},
        }), encoding="utf-8")
        self.driver = self.root / "driver.py"
        self.driver.write_text(_DRIVER, encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("ZMEM_")}
        self.env.update({
            "ZMEM_HOME": str(REPO_ROOT),
            "ZMEM_STORE": str(self.root / "store.sqlite"),
            "ZMEM_DATA": str(self.root),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONIOENCODING": "utf-8",
        })
        proc = self._run([str(STORE_PY), "init"])
        assert proc.code == 0, proc.err[-500:]

    def _run(self, argv, env=None) -> _Reply:
        return _Reply(subprocess.run(
            [sys.executable, *argv], capture_output=True,
            env={**self.env, **(env or {})}, cwd=str(REPO_ROOT),
            timeout=180))

    def knowledge(self, command: str, key: str, *extra, action=None,
                  env=None) -> _Reply:
        head = ([str(self.driver), str(SCRIPTS_DIR), json.dumps(action)]
                if action else [str(STORE_PY)])
        return self._run([*head, "knowledge", command, "--target", TARGET,
                          "--key", key, *extra, "--json"], env)

    def capture(self, key: str, text: str, *, action=None) -> _Reply:
        return self.knowledge("capture", key, "--content", text,
                              action=action)

    def batch_status(self, key: str, namespace: str = NAMESPACE) -> str:
        """What ``read-many`` says about one note."""
        reply = self._run([str(STORE_PY), "knowledge", "read-many", "--note",
                           "%s:%s" % (TARGET, key), "--namespace", namespace,
                           "--json"])
        return reply.body["entries"][0]["status"]

    def publish(self, key: str, text: str, status: str = "created") -> dict:
        reply = self.capture(key, text)
        assert reply.code == 0, (reply.out, reply.err[-1500:])
        assert reply.body["pointer"]["status"] == status, reply.body
        assert reply.body["digest"] == _sha(text)
        return reply.body

    def path(self, body: dict) -> Path:
        return self.vault.joinpath(*body["locator"].split("/"))

    def files(self) -> dict[str, bytes]:
        return {p.relative_to(self.vault).as_posix(): p.read_bytes()
                for p in self.vault.rglob("*") if p.is_file()}

    def snapshot(self) -> dict[str, bytes]:
        """Every byte that a command could change: store, sidecars, vault."""
        return {p.relative_to(self.root).as_posix(): p.read_bytes()
                for p in self.root.rglob("*") if p.is_file()}

    def records(self) -> tuple:
        """The same for a command that opens the store for writing: the
        rows stand for the store file, which a checkpoint can rewrite."""
        conn = self._open()
        try:
            rows = [tuple(r) for r in conn.execute(
                "SELECT * FROM memory ORDER BY id")]
        finally:
            conn.close()
        sidecars = {p.name: p.read_bytes()
                    for p in (self.root / "knowledge").glob("*.json")}
        return rows, sidecars, self.files()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.env["ZMEM_STORE"], timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def pointer(self, key: str):
        conn = self._open()
        try:
            return store_knowledge.get_pointer(conn, NAMESPACE, TARGET, key)
        finally:
            conn.close()

    def retire(self, key: str) -> str:
        """The product's own retirement path (the secret rescan uses it)."""
        conn = self._open()
        try:
            pointer = store_knowledge.get_pointer(
                conn, NAMESPACE, TARGET, key)
            conn.execute("BEGIN IMMEDIATE")
            assert store_knowledge.quarantine_pointer_row(
                conn, pointer.row_id, reason="test retire")
            conn.commit()
            return pointer.row_id
        finally:
            conn.close()

    def journal(self, key: str) -> list[tuple]:
        data = json.loads((self.root / "knowledge" / "journal.json")
                          .read_text(encoding="utf-8"))
        return [(e["seq"], e["state"], e["digest"]) for e in data["entries"]
                if e["logical_key"] == key]

    def intent(self, key: str) -> dict:
        data = json.loads((self.root / "knowledge" / "delivery.json")
                          .read_text(encoding="utf-8"))
        return data["intents"]["%s|knowledge:%s:%s" % (
            NAMESPACE, TARGET, key)]

    def state(self, key: str) -> dict:
        """The preview, which must not change one byte."""
        before = self.snapshot()
        reply = self.knowledge("reconcile", key)
        assert reply.code == 0, (reply.out, reply.err[-1500:])
        assert self.snapshot() == before, "a preview wrote something"
        assert reply.body["applied"] is False
        return reply.body

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


V1 = "first published text\n"
V2 = "second published text\n"
EDIT = "text typed in the local editor\n"


def _assert_conflict(reply: _Reply, *, note: dict, expected: str,
                     found: str, pending: str, version: int,
                     published: bool) -> None:
    assert reply.code == 1, (reply.code, reply.out, reply.err[-1500:])
    body = reply.body
    assert body["ok"] is False and body["completed"] is False
    assert body["pointer"]["status"] == "conflict", body["pointer"]
    conflict = body["conflict"]
    assert conflict["locator"] == note["locator"]
    assert conflict["expected_digest"] == _sha(expected)
    assert conflict["actual_digest"] == _sha(found)
    assert conflict["pending"]["digest"] == _sha(pending)
    assert conflict["pending"]["version"] == version
    assert body.get("doc_published", published) is published
    assert body["next_actions"]
    reply.hides(expected, found, pending)


def _conflict_before(world: _World) -> None:
    note = world.publish("before", V1)
    path = world.path(note)
    path.write_bytes(EDIT.encode("utf-8"))
    before = world.records()
    reply = world.capture("before", V2)
    _assert_conflict(reply, note=note, expected=V1, found=EDIT, pending=V2,
                     version=2, published=False)
    assert world.records() == before, "a refused publication wrote something"

    # Safe action 1: publish the edited text.
    kept = world.publish("before", EDIT, "advanced")
    assert kept["version"] == 2
    assert path.read_bytes() == EDIT.encode("utf-8")
    assert world.state("before")["state"] == "current"

    # Safe action 2: move the edited file away, then repeat the capture.
    note = world.publish("move-away", V1)
    path = world.path(note)
    path.write_bytes(EDIT.encode("utf-8"))
    assert world.capture("move-away", V2).code == 1
    aside = path.with_name("my-edit.md")
    os.replace(path, aside)
    moved = world.publish("move-away", V2, "advanced")
    assert moved["previous_note"] == "absent"
    assert aside.read_bytes() == EDIT.encode("utf-8")

    # Negative controls: no edit, and an edit of line ends only.
    world.publish("control", V1)
    clean = world.publish("control", V2, "advanced")
    assert "conflict" not in clean and clean["previous_note"] == "current"
    world.path(clean).write_bytes(V2.replace("\n", "\r\n").encode("utf-8"))
    assert world.publish("control", V1, "advanced")["version"] == 3


def _conflict_during(world: _World) -> None:
    for boundary in ("before-create", "after-create"):
        key = "during-" + boundary
        note = world.publish(key, V1)
        path = world.path(note)
        reply = world.capture(
            key, V2, action=[boundary, "edit", str(path), EDIT])
        _assert_conflict(reply, note=note, expected=V1, found=EDIT,
                         pending=V2, version=2, published=True)
        assert path.read_bytes() == EDIT.encode("utf-8")
        assert world.path(reply.body).read_bytes() == V2.encode("utf-8")
        assert world.pointer(key).version == 1
        assert world.journal(key)[-1][1] == "quarantined"

        # The pending version stays pending while the edit is there.
        before = world.records()
        for command in ("retry", "capture"):
            extra = ("--content", V2) if command == "capture" else ()
            again = world.knowledge(command, key, *extra)
            _assert_conflict(again, note=note, expected=V1, found=EDIT,
                             pending=V2, version=2, published=True)
            assert "knowledge retry" in again.body["next_actions"][-1]
        assert world.records() == before

        if boundary == "before-create":  # the other safe action
            assert world.publish(key, EDIT, "advanced")["version"] == 2
            assert path.read_bytes() == EDIT.encode("utf-8")
            continue
        os.replace(path, path.with_name("my-edit.md"))

        # The retry landed, but stopped before its records.  In the next one
        # the new note is edited after it was read back.
        assert world.knowledge("retry", key, action=[
            "after-pointer", "stop"]).code == DRIVER_STOP
        path = world.path(reply.body)
        again = world.knowledge("retry", key, action=[
            "after-read#1", "edit", str(path), EDIT])
        _assert_conflict(again, note=reply.body, expected=V2, found=EDIT,
                         pending=V2, version=2, published=True)
        assert "put the recorded text" in again.body["next_actions"][-1]
        os.replace(path, path.with_name("my-edit.md"))
        path.write_bytes(V2.encode("utf-8"))

        landed = world.knowledge("retry", key)
        assert landed.code == 0, (landed.out, landed.err[-1500:])
        assert world.pointer(key).full_sha256 == _sha(V2)

    # Another writer takes the place of the new file at the last moment.
    probe = world.publish("taken-probe", V1)
    name = probe["locator"].split("/")[-1]
    path = world.vault / "taken" / name
    reply = world.capture(
        "taken", V1, action=["before-file-link", "edit", str(path), EDIT])
    assert path.read_bytes() == EDIT.encode("utf-8"), "bytes were replaced"
    _assert_conflict(reply, note={"locator": "taken/" + name}, expected=V1,
                     found=EDIT, pending=V1, version=1, published=False)
    assert world.pointer("taken") is None
    os.replace(path, path.with_name("my-edit.md"))
    world.publish("taken", V1)


def _retry_next_to_a_capture(world: _World) -> None:
    """Without --json too, a retry that lands says that another capture owns
    the delivery record."""
    path = world.path(world.publish("retry-rival", V1))
    world.capture("retry-rival", V2,
                  action=["after-create", "edit", str(path), EDIT])
    os.replace(path, path.with_name("my-edit.md"))
    other = ["knowledge", "capture", "--target", TARGET, "--key",
             "retry-rival", "--content", "text of another capture\n", "--json"]
    reply = world._run([
        str(world.driver), str(SCRIPTS_DIR),
        json.dumps(["before-pointer", "rival", other]), "knowledge", "retry",
        "--target", TARGET, "--key", "retry-rival"])
    assert reply.code == 0, (reply.out, reply.err[-1500:])
    assert world.pointer("retry-rival").full_sha256 == _sha(V2)
    for text in ("belongs to another capture", "next: if the other capture"):
        assert text in reply.err, reply.err[-1500:]


def _conflict_after(world: _World) -> None:
    note = world.publish("after", V1)
    path = world.path(note)
    path.write_bytes(EDIT.encode("utf-8"))
    before = world.records()
    reply = world.capture("after", V1)
    _assert_conflict(reply, note=note, expected=V1, found=EDIT, pending=V1,
                     version=1, published=False)
    assert world.records() == before

    # The pointer already has this text: an edit between the create and the
    # link is a conflict too, with the recorded stake and with a new one.
    for key in ("same-text", "same-text-resumed"):
        if key == "same-text":
            note = world.publish(key, V1)
            world.path(note).unlink()
        else:
            world.capture(key, V1, action=["after-pointer", "stop"])
        path = world.vault / key / note["locator"].split("/")[-1]
        reply = world.capture(
            key, V1, action=["after-create", "edit", str(path), EDIT])
        _assert_conflict(
            reply, note={"locator": "%s/%s" % (key, path.name)}, expected=V1,
            found=EDIT, pending=V1, version=1, published=False)
        # What the create found, not a fixed value.
        assert reply.body["existed_match"] is (key == "same-text-resumed")
        assert path.read_bytes() == EDIT.encode("utf-8")
        os.replace(path, path.with_name("my-edit.md"))
        world.publish(key, V1, "noop")
        assert world.publish(key, V1, "noop").get("unchanged") is True

    # Documented window: an edit after the last compare is kept, and a
    # check of that version reports it.
    note = world.publish("window", V1)
    path = world.path(note)
    reply = world.capture(
        "window", V2, action=["before-pointer", "edit", str(path), EDIT])
    assert reply.code == 0, (reply.out, reply.err[-1500:])
    assert path.read_bytes() == EDIT.encode("utf-8")
    check = world.knowledge("check", "window", "--locator", note["locator"])
    assert check.code == 1 and check.body["actual_digest"] == _sha(EDIT)

    # A file that cannot be checked is a refusal, not an absent file.
    note = world.publish("blocked", V1)
    path = world.path(note)
    path.unlink()
    path.mkdir()
    before = world.records()
    for reply in (world.capture("blocked", V2),
                  world.knowledge("reconcile", "blocked")):
        assert reply.code == 2, (reply.code, reply.out)
        assert "absent" not in reply.out
    assert world.records() == before


BOM = "\ufeff"


def _only_a_mark(world: _World) -> None:
    """A save that only adds or removes a byte order mark has no new text.
    The same holds for a save that only changes line ends."""
    for number, (recorded, same) in enumerate((
            (V1, BOM + V1), (V1, V1.replace("\n", "\r\n")),
            (V1, BOM + V1.replace("\n", "\r\n")),
            (BOM + V1, V1), (BOM + V1, V1.replace("\n", "\r\n")))):
        key = "mark-%d" % number
        note = world.publish(key, recorded)
        world.path(note).write_bytes(same.encode("utf-8"))
        report = world.state(key)
        assert (report["state"], report["note"]) == ("edited", "edited")
        before = world.records()
        reply = world.capture(key, recorded)
        _assert_conflict(reply, note=note, expected=recorded, found=same,
                         pending=recorded, version=1, published=False)
        assert world.records() == before, "a refusal wrote something"
        for actions in (report["next_actions"], reply.body["next_actions"]):
            assert len(actions) == 1 and "to keep the edit" not in actions[0]
        assert world.publish(key, V2, "advanced")["version"] == 2

    # With a real edit too, the text can be captured with or without it.
    for number, (saved, text) in enumerate((
            (BOM + EDIT, BOM + EDIT), (BOM + EDIT, EDIT),
            (EDIT, BOM + EDIT))):
        key = "mark-edit-%d" % number
        note = world.publish(key, V1)
        world.path(note).write_bytes(saved.encode("utf-8"))
        before = world.records()
        assert world.capture(key, V2).code == 1
        assert world.records() == before, "a refusal wrote something"
        assert world.publish(key, text, "advanced")["version"] == 2


def _oversized_edit(world: _World) -> None:
    """An edited file above the size limit is an edit, not a failed check."""
    big = b"x" * (4 * 1024 * 1024 + 1)

    def refused(reply: _Reply, locator: str, pending: str,
                open_entry: bool = False) -> None:
        assert reply.code == 1, (reply.code, reply.out, reply.err[-1500:])
        body = reply.body
        assert body["pointer"]["status"] == "conflict", body["pointer"]
        assert "larger than" in body["pointer"]["detail"]
        assert body["conflict"]["locator"] == locator
        assert body["conflict"]["actual_digest"] is None
        assert body["conflict"]["pending"]["digest"] == _sha(pending)
        # An unfinished publication must end before other text is captured.
        assert ("shorten" in body["next_actions"][0]) is not open_entry, body

    note = world.publish("big", V1)
    path = world.path(note)
    path.write_bytes(big)
    before = world.records()
    for text in (V1, V2):
        refused(world.capture("big", text), note["locator"], text)
    report = world.state("big")
    assert (report["state"], report["note"]) == ("edited", "edited")
    assert report["pointer"]["actual_digest"] is None
    assert "shorten" in report["next_actions"][0]
    assert world.knowledge("check", "big").code == 2
    assert world.records() == before
    path.write_bytes(EDIT.encode("utf-8"))
    assert world.publish("big", EDIT, "advanced")["version"] == 2

    # The file is in the place of a version that is not published yet.
    name = world.publish("big-probe", V1)["locator"].split("/")[-1]
    path = world.vault / "big-taken" / name
    path.parent.mkdir()
    path.write_bytes(big)
    refused(world.capture("big-taken", V1), "big-taken/" + name, V1, True)
    os.replace(path, path.with_name("my-edit.md"))
    world.publish("big-taken", V1)


def test_conflict():
    world = _World()
    try:
        _conflict_before(world)
        _conflict_during(world)
        _conflict_after(world)
        _retry_next_to_a_capture(world)
        _all_cases(("mark", lambda: _only_a_mark(world)),
                   ("size", lambda: _oversized_edit(world)))
    finally:
        world.close()


def test_unchanged():
    world = _World()
    try:
        first = world.publish("note", V1)
        path = world.path(first)
        journal = world.journal("note")
        assert [e[1:] for e in journal] == [("applied", _sha(V1))]
        row = world.pointer("note").row_id

        before = world.records()
        body = world.publish("note", V1, "noop")
        assert world.records() == before, "an unchanged repeat wrote a record"
        assert body.get("unchanged") is True, body
        assert body["existed_match"] is True and body["version"] == 1
        assert body["pointer"]["row_id"] == row

        # Same length, other bytes, same modification time.
        stat = path.stat()
        edited = V1.replace("first", "FIRST")
        path.write_bytes(edited.encode("utf-8"))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert path.stat().st_size == stat.st_size
        before = world.records()
        reply = world.capture("note", V1)
        _assert_conflict(reply, note=first, expected=V1, found=edited,
                         pending=V1, version=1, published=False)
        assert world.records() == before

        # Renamed: the version is put back, and the renamed file stays.
        path.write_bytes(V1.encode("utf-8"))
        renamed = path.with_name("renamed.md")
        os.replace(path, renamed)
        body = world.publish("note", V1, "noop")
        assert "unchanged" not in body, body
        assert body["existed_match"] is False
        assert body["previous_note"] == "absent"
        assert path.read_bytes() == renamed.read_bytes() == V1.encode("utf-8")
        assert world.journal("note") == journal, "journal identity changed"
        assert world.pointer("note").row_id == row

        # The same digest at another generation is a new publication.
        world.publish("note", V2, "advanced")
        body = world.publish("note", V1, "advanced")
        assert "unchanged" not in body and body["version"] == 3
        assert world.publish("note", V1, "noop").get("unchanged") is True

        # Same digest and version, but the recorded row is not the live row
        # (the sidecar came from a backup).
        sidecar = world.root / "knowledge" / "delivery.json"
        saved = sidecar.read_bytes()
        row = world.retire("note")
        token = world.state("note")["confirm"]
        assert world.knowledge("reconcile", "note", "--confirm",
                               token).code == 0
        sidecar.write_bytes(saved)
        body = world.publish("note", V1, "noop")
        assert "unchanged" not in body, body
        assert body["pointer"]["row_id"] == world.pointer("note").row_id != row

        # A publication that stopped after the link is completed first.
        reply = world.capture("crash", V1, action=["after-pointer", "stop"])
        assert reply.code == DRIVER_STOP, (reply.code, reply.err[-1500:])
        assert "unchanged" not in world.publish("crash", V1, "noop")
        assert world.journal("crash")[-1][1] == "applied"
        assert world.publish("crash", V1, "noop").get("unchanged") is True
    finally:
        world.close()


def _expect(world: _World, event: str, key: str, state: str, note) -> dict:
    report = world.state(key)
    assert (report["state"], report["note"]) == (state, note), (event, report)
    assert (report["confirm"] is not None) is (
        state == "retired" and note == "current"), (event, report)
    return report


def _lifecycle_events(world: _World) -> None:
    """The twelve events of one note.  The issue gives only the number."""
    assert world.state("life")["state"] == "unlinked"
    first = world.publish("life", V1)
    _expect(world, "1 published", "life", "current", "current")
    world.publish("life", V1, "noop")
    _expect(world, "2 repeated", "life", "current", "current")
    second = world.publish("life", V2, "advanced")
    report = _expect(world, "3 advanced", "life", "current", "current")
    assert report["pointer"]["version"] == 2

    path = world.path(second)
    path.write_bytes(EDIT.encode("utf-8"))
    report = _expect(world, "4 edited", "life", "edited", "edited")
    assert report["pointer"]["actual_digest"] == _sha(EDIT)
    path.write_bytes(V2.encode("utf-8"))
    renamed = path.with_name("renamed.md")
    os.replace(path, renamed)
    report = _expect(world, "5 renamed", "life", "absent", "absent")
    assert report["pointer"]["live"] is True
    os.replace(renamed, path)
    _expect(world, "6 put back", "life", "current", "current")
    path.unlink()
    _expect(world, "7 deleted", "life", "absent", "absent")
    status = world.knowledge("status", "life").body["pointers"][0]
    assert status["pointer"] is not None and status["retired"] is False

    for event, boundary in (("8 stopped before the file", "before-create"),
                            ("9 stopped before the pointer",
                             "before-pointer")):
        reply = world.capture("stopped", V1, action=[boundary, "stop"])
        assert reply.code == DRIVER_STOP, (reply.code, reply.err[-1500:])
        _expect(world, event, "stopped", "interrupted", None)
        assert world.pointer("stopped") is None
    world.publish("stopped", V1)
    _expect(world, "10 resumed", "stopped", "current", "current")

    world.publish("life", V2, "noop")
    world.retire("life")
    report = _expect(world, "11 retired", "life", "retired", "current")
    assert report["pointer"]["live"] is False
    status = world.knowledge("status", "life").body["pointers"][0]
    assert status["pointer"] is None and status["retired"] is True
    reply = world.knowledge("reconcile", "life", "--confirm",
                            report["confirm"])
    assert reply.code == 0, (reply.out, reply.err[-1500:])
    _expect(world, "12 restored", "life", "restored", "current")
    assert world.path(first).read_bytes() == V1.encode("utf-8")


def _confirmation(world: _World) -> None:
    note = world.publish("token", V1)
    path = world.path(note)
    world.publish("other", V1)
    world.retire("other")
    other = world.state("other")["confirm"]
    retired_row = world.retire("token")
    token = world.state("token")["confirm"]
    assert token != other

    def refused(value: str, *, env=None, code: int = 1) -> _Reply:
        before = world.snapshot()
        reply = world.knowledge("reconcile", "token", "--confirm", value,
                                env=env)
        assert reply.code == code, (value, reply.code, reply.out)
        assert reply.body["ok"] is False
        assert world.snapshot() == before, "a refused token wrote something"
        return reply

    for value in ("", "wrong", other, token[:-1]):
        assert refused(value).body["error"] == "stale_confirmation"
        assert world.pointer("token") is None

    # The file changed after the preview, then it came back.
    path.write_bytes(EDIT.encode("utf-8"))
    assert refused(token).body["error"] == "stale_confirmation"
    assert world.state("token")["note"] == "edited"
    path.unlink()
    assert refused(token).body["error"] == "stale_confirmation"
    assert (world.state("token")["state"],
            world.state("token")["note"]) == ("retired", "absent")
    path.write_bytes(V1.encode("utf-8"))

    refused(token, env={"ZMEM_CAPTURE": "0"}, code=2)
    assert world.knowledge("reconcile", "token",
                           env={"ZMEM_CAPTURE": "0"}).code == 0

    files, stat = world.files(), path.stat()
    reply = world.knowledge("reconcile", "token", "--confirm", token)
    assert reply.code == 0, (reply.out, reply.err[-1500:])
    body = reply.body
    assert body["applied"] is True and body["state"] == "restored"
    assert world.files() == files, "a note file changed"
    assert path.stat().st_mtime_ns == stat.st_mtime_ns
    live = world.pointer("token")
    assert live.row_id == body["pointer"]["row_id"] != retired_row
    assert (live.version, live.full_sha256) == (1, _sha(V1))
    assert world.publish("token", V1, "noop").get("unchanged") is True

    assert refused(token).body["error"] == "stale_confirmation"
    world.retire("token")
    assert refused(token).body["error"] == "stale_confirmation"
    assert world.state("token")["confirm"] not in (None, token)


def _rescanned_summary(world: _World, key: str, leaked: str) -> None:
    """A retirement for a secret-like summary never brings the summary back."""
    world.publish(key, V1)
    row = world.retire(key)
    conn = world._open()
    try:
        content = json.loads(conn.execute(
            "SELECT content FROM memory WHERE id=?", (row,)).fetchone()[0])
        content["summary"] = leaked
        conn.execute("UPDATE memory SET content=? WHERE id=?",
                     (json.dumps(content), row))
        conn.commit()
    finally:
        conn.close()
    token = world.state(key)["confirm"]
    reply = world.knowledge("reconcile", key, "--confirm", token)
    assert reply.code == 0, (reply.out, reply.err[-1500:])
    reply.hides(leaked)
    assert world.pointer(key).summary == "knowledge note " + key


def _remote_refusal(world: _World) -> None:
    del world.env["ZMEM_STORE"]  # remote mode refuses a local store path
    remote = {"ZMEM_REMOTE_URL": "http://127.0.0.1:9/mcp"}
    before = world.snapshot()
    reply = world.knowledge("reconcile", "life", env=remote)
    assert reply.code == 2 and "local store only" in reply.body["error"]
    name = "project:ghp_" + "Ab3" * 12
    reply = world.knowledge("reconcile", "life", "--namespace", name,
                            env=remote)
    assert reply.code == 2, (reply.code, reply.out)
    assert "namespace_secret_like" in reply.body["error"]
    reply.hides(name)
    assert world.snapshot() == before


def _tombstone(world: _World, key: str) -> None:
    """Withdraw the live row the way an advance or a relink does."""
    row = world.pointer(key).row_id
    conn = world._open()
    try:
        conn.execute("UPDATE memory SET superseded_at=?, valid_until=?, "
                     "supersede_reason=? WHERE id=?",
                     ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
                      store_knowledge._SUPERSEDE_REASON_ADVANCE, row))
        conn.commit()
    finally:
        conn.close()


def _orphan_row(world: _World) -> None:
    """A dead row that no rescan withdrew: a capture links the text again."""
    world.publish("orphan", V1)
    _tombstone(world, "orphan")
    assert world.state("orphan")["state"] == "unlinked"
    world.publish("orphan", V1)
    assert world.state("orphan")["state"] == "current"


def _moved_rows(world: _World) -> None:
    """The same for the rows that a namespace move leaves behind."""
    old, new = "project:alpha-one", "project:beta-two"
    for text in (V1, V2):
        reply = world.knowledge("capture", "moved", "--content", text,
                                "--namespace", old)
        assert reply.code == 0, (reply.out, reply.err[-1500:])
    reply = world._run([str(STORE_PY), "rekey-namespace", "--from", old,
                        "--to", new, "--confirm"])
    assert reply.code == 0, (reply.out, reply.err[-1500:])
    report = world.knowledge("reconcile", "moved", "--namespace", old)
    assert report.body["state"] == "unlinked", report.body
    assert world.batch_status("moved", old) == "missing"
    reply = world.knowledge("capture", "moved", "--content", V1,
                            "--namespace", old)
    assert reply.code == 0, (reply.out, reply.err[-1500:])
    assert reply.body["pointer"]["status"] == "created", reply.body


def _unverified_copy(world: _World) -> None:
    """A live imported copy does not hide a retirement."""
    world.publish("copied", V1)
    row = world.retire("copied")
    conn = world._open()
    try:
        copy = dict(conn.execute("SELECT * FROM memory WHERE id=?",
                                 (row,)).fetchone())
        content = json.loads(copy["content"])
        content["verified"] = False
        copy.update(id="copied-row", content=json.dumps(content),
                    superseded_at=None, valid_until="",
                    supersede_reason=None)
        conn.execute("INSERT INTO memory (%s) VALUES (%s)" % (
            ",".join(copy), ",".join("?" * len(copy))), tuple(copy.values()))
        conn.commit()
    finally:
        conn.close()
    reply = world.capture("copied", V1)
    assert world.pointer("copied") is None, "the retirement was reversed"
    assert reply.body["pointer"]["status"] == "retired", reply.body
    report = world.state("copied")
    assert report["state"] == "retired"
    assert world.batch_status("copied") == "retired"
    reply = world.knowledge("reconcile", "copied", "--confirm",
                            report["confirm"])
    assert reply.code == 0, (reply.out, reply.err[-1500:])
    assert world.pointer("copied").version == 1


REFUSED = "api_key=abcdEFGH1234 in the text\n"


def _retire_refused(world: _World, key: str) -> None:
    """Retire ``key`` as a note whose TEXT fails the screen today: the row,
    the file and the journal get the digest of such a text."""
    text = REFUSED
    row, sha = world.retire(key), _sha(text)
    locator = "%s/%s.md" % (key, "-".join(
        sha[i:i + 16] for i in range(0, 64, 16)))
    world.vault.joinpath(*locator.split("/")).write_bytes(
        text.encode("utf-8"))
    conn = world._open()
    try:
        content = json.loads(conn.execute(
            "SELECT content FROM memory WHERE id=?", (row,)).fetchone()[0])
        content.update(locator=locator, fullhash=[
            sha[i:i + 8] for i in range(0, 64, 8)])
        conn.execute("UPDATE memory SET content=? WHERE id=?",
                     (json.dumps(content), row))
        conn.commit()
    finally:
        conn.close()
    sidecar = world.root / "knowledge" / "journal.json"
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    for entry in data["entries"]:
        if entry["logical_key"] == key:
            entry.update(locator=locator, digest=sha)
    sidecar.write_text(json.dumps(data), encoding="utf-8")


def _refused_text(world: _World) -> None:
    """A note whose TEXT fails the screen today is not brought back."""
    world.publish("refused", V1)
    _retire_refused(world, "refused")
    reply = world.knowledge("reconcile", "refused")
    body = reply.body
    assert (body["state"], body["note"]) == ("retired", "current"), body
    assert body["confirm"] is None and body["action"] is None, body
    assert "cannot be brought back" in body["next_actions"][0]
    reply.hides(REFUSED)


def _withdrawn_note(world: _World, key: str) -> Path:
    """A retired V1 whose newest journal entry is a quarantined attempt."""
    note = world.publish(key, V1)
    path = world.path(note)
    assert world.capture(key, V2, action=[
        "after-create", "edit", str(path), EDIT]).code == 1
    path.write_bytes(V1.encode("utf-8"))
    world.retire(key)
    assert world.journal(key)[-1][1] == "quarantined"
    return path


def _unblocked(world: _World, key: str, old: str) -> None:
    """New text is published over an unfinished entry of a retired text."""
    assert world.journal(key)[-1][1:] == ("pointer_queued", _sha(old))
    assert world.publish(key, V2)["version"] == 2
    assert [e[1:] for e in world.journal(key)[-2:]] == [
        ("quarantined", _sha(old)), ("applied", _sha(V2))]
    assert world.publish(key, V2, "noop").get("unchanged") is True


def _stopped_capture(world: _World) -> None:
    key = "stopped-capture"
    assert world.capture(
        key, V1, action=["after-pointer", "stop"]).code == DRIVER_STOP
    world.retire(key)
    _unblocked(world, key, V1)


def _stopped_refused(world: _World) -> None:
    """The same when no command can complete the retired text any more."""
    key = "stopped-refused"
    assert world.capture(
        key, V1, action=["after-pointer", "stop"]).code == DRIVER_STOP
    _retire_refused(world, key)
    assert world.capture(key, REFUSED).code == 2
    assert world.state(key)["confirm"] is None
    _unblocked(world, key, REFUSED)


def _stopped_restore(world: _World) -> None:
    key = "stopped-restore"
    _withdrawn_note(world, key)
    assert world.knowledge(
        "reconcile", key, "--confirm", world.state(key)["confirm"],
        action=["after-intent#1", "stop"]).code == DRIVER_STOP
    _unblocked(world, key, V1)


def _put_back(world: _World) -> None:
    """The advice for an absent file is true every time."""
    path = _withdrawn_note(world, "put-back")
    for _ in range(2):
        path.unlink()
        entries = world.journal("put-back")
        report = world.state("put-back")
        assert (report["state"], report["note"]) == ("retired", "absent")
        reply = world.capture("put-back", V1)
        assert reply.code == 1, (reply.code, reply.out)
        assert reply.body["pointer"]["status"] == "retired"
        assert path.read_bytes() == V1.encode("utf-8")
        assert world.journal("put-back") == entries, "a stray intent"
    assert world.knowledge("reconcile", "put-back", "--confirm",
                           world.state("put-back")["confirm"]).code == 0


def _retired_meanwhile(world: _World) -> None:
    """The pointer is withdrawn while a capture runs."""
    key = "meanwhile"
    world.publish(key, V1)
    reply = world.capture(key, V1, action=["before-record", "retire", key])
    assert world.pointer(key) is None, "the withdrawn text is live"
    assert reply.code == 1, (reply.code, reply.out)
    assert reply.body["pointer"]["status"] == "retired", reply.out
    token = world.state(key)["confirm"]
    assert world.knowledge("reconcile", key, "--confirm", token).code == 0
    assert world.publish(key, V1, "noop")["version"] == 1

    reply = world.capture(key, V2, action=["before-record", "retire", key])
    assert world.pointer(key) is None, "the version number restarted"
    assert reply.code == 1, (reply.code, reply.out)
    assert reply.body["next_actions"] == ["run knowledge retry"]
    landed = world.knowledge("retry", key)
    assert landed.code == 0, (landed.out, landed.err[-1500:])
    assert world.pointer(key).version == 2
    assert world.pointer(key).full_sha256 == _sha(V2)


def _older_version(world: _World) -> None:
    """Two versions were withdrawn.  The older one stays withdrawn, and the
    newer one can still be restored."""
    key = "older"
    world.publish(key, V1)
    world.retire(key)
    assert world.publish(key, V2)["version"] == 2
    world.retire(key)
    before = world.records()
    reply = world.capture(key, V1)
    assert world.pointer(key) is None, "an older withdrawn text is live"
    assert reply.code == 1, (reply.code, reply.out)
    assert reply.body["pointer"]["status"] == "retired", reply.body
    assert "reconcile" not in reply.body["next_actions"][0]
    assert world.records() == before
    token = world.state(key)["confirm"]
    assert world.knowledge("reconcile", key, "--confirm", token).code == 0
    assert world.pointer(key).full_sha256 == _sha(V2)
    assert world.publish(key, EDIT, "advanced")["version"] == 3


def _guide_steps() -> str:
    guide = (REPO_ROOT / "docs" / "KNOWLEDGE-COMPANION.md").read_text(
        encoding="utf-8")
    heading = "### When the text of a stopped publication is lost\n"
    assert heading in guide, "the guide has no steps"
    return guide.split(heading)[1].split("\n## ")[0]


def _steps_name_the_namespace(_world: _World) -> None:
    """Without the option these commands look at ``user:global``."""
    commands = [" ".join(text.split()) for text in re.findall(
        r"`(knowledge (?:status|reconcile|read)\s[^`]+)`", _guide_steps())]
    assert {c.split()[1] for c in commands} == {"status", "reconcile", "read"}
    for command in commands:
        assert "--namespace <namespace>" in command, command


def _documented_steps(world: _World, key: str, *, store_dir=None,
                      namespace: str = NAMESPACE, digest=None) -> _Reply:
    """Run the snippet of the companion guide as it is printed there.  Its
    first step reads the digest from the preview."""
    digest = digest or world.state(key)["journal"]["digest"]
    code = _guide_steps().split("```python\n")[1].split("```")[0]
    for name, value in (("<scripts-dir>", str(SCRIPTS_DIR)),
                        ("<store-dir>", str(store_dir or world.root)),
                        ("<target>", TARGET), ("<key>", key),
                        ("<namespace>", namespace), ("<digest>", digest)):
        assert name in code, name
        code = code.replace(name, value)
    script = world.root / "free_key.py"
    script.write_text(code, encoding="utf-8")
    return world._run([str(script)])


def _wrong_names(world: _World) -> None:
    """A wrong name or folder: a clear sentence, and nothing is written."""
    key = "lost-wrong"
    assert world.capture(
        key, V1, action=["before-create", "stop"]).code == DRIVER_STOP
    empty = world.root / "other"
    empty.mkdir()
    before = world.snapshot()
    failures = []
    for wrong, said in (({"namespace": "project:other"}, "no journal entry"),
                        ({"digest": _sha(V2)}, "for another text"),
                        ({"store_dir": empty}, "no journal file")):
        reply = _documented_steps(world, key, **wrong)
        (world.root / "free_key.py").unlink()
        if (reply.code != 1 or said not in reply.err
                or "Traceback" in reply.err):
            failures.append("%s: %s" % (said, reply.err.strip()[-90:]))
        if world.snapshot() != before or list(empty.iterdir()):
            failures.append("%s: something was written" % said)
    assert not failures, failures


def _lost_text(world: _World) -> None:
    """A publication stopped and nobody has its text."""
    key = "lost"
    assert world.capture(
        key, V1, action=["before-create", "stop"]).code == DRIVER_STOP
    assert world.capture(key, V2).code == 2, "the key was not blocked"
    report = world.state(key)
    assert report["state"] == "interrupted"
    assert "text is lost" in report["next_actions"][-1]
    # The file is not there, so the text cannot be read back.
    locator = report["journal"]["locator"]
    assert world.knowledge("read", key, "--locator", locator).code == 2
    freed = _documented_steps(world, key)
    assert freed.code == 0, freed.err[-1500:]
    assert world.journal(key)[-1][1:] == ("quarantined", _sha(V1))
    # The lost text turns up: it has to wait for another text.
    assert world.capture(key, V1).code == 2
    assert world.knowledge("retry", key).code == 1
    world.publish(key, V2)
    assert world.state(key)["state"] == "current"
    # A second run changes nothing: the newest entry is complete.
    before = world.records()
    assert _documented_steps(world, key).code != 0
    assert world.records() == before
    world.publish(key, V1, "advanced")

    # The file is there: its text completes the stopped publication.
    key = "lost-not"
    assert world.capture(
        key, V1, action=["before-pointer", "stop"]).code == DRIVER_STOP
    locator = world.state(key)["journal"]["locator"]
    found = world.knowledge("read", key, "--locator", locator)
    assert found.code == 0, (found.out, found.err[-1500:])
    world.publish(key, found.body["content"])
    assert world.state(key)["state"] == "current"


def _all_cases(*cases) -> None:
    """Run every ``(label, call)`` and report all failures together."""
    failures = []
    for label, call in cases:
        try:
            call()
        except AssertionError as exc:
            failures.append("case %s: %.300s" % (label, exc))
    assert not failures, "\n".join(failures)


def test_withdrawn():
    world = _World()
    try:
        _all_cases(*((case.__name__, lambda case=case: case(world))
                     for case in (_orphan_row, _moved_rows, _unverified_copy,
                                  _refused_text, _stopped_capture,
                                  _stopped_refused, _stopped_restore,
                                  _put_back, _retired_meanwhile,
                                  _older_version, _steps_name_the_namespace,
                                  _wrong_names, _lost_text)))
    finally:
        world.close()


# boundary, action, and whether the pointer is live afterwards
_RESTORE_FAULTS = (
    ("before-entry", "stop", False),
    ("after-entry", "stop", False),
    ("after-intent#1", "stop", False),
    ("after-pointer", "stop", True),
    ("after-mark", "stop", True),
    ("after-intent#2", "stop", True),
    ("before-pointer", "fail", False),
    ("before-mark", "fail", True),
    ("before-intent#2", "fail", True),
)


def _restore_fault(world: _World, key: str, boundary: str, kind: str,
                   live: bool) -> None:
    path = _withdrawn_note(world, key)
    token = world.state(key)["confirm"]
    reply = world.knowledge("reconcile", key, "--confirm", token,
                            action=[boundary, kind])
    assert (world.pointer(key) is not None) is live, (boundary, kind)
    if kind == "stop":
        assert reply.code == DRIVER_STOP, (boundary, reply.code, reply.out)
    elif live:
        assert reply.code == 0, (boundary, reply.code, reply.out)
        assert reply.body["applied"] is True and "warning" in reply.body
        assert "capture" in reply.body["next_actions"][0]
        # The reply names the state that the journal has.
        assert reply.body["journal"]["state"] == (
            "applied" if "intent" in boundary else None), reply.out
    else:
        assert reply.code == 2, (boundary, reply.code, reply.out)
        assert reply.body["ok"] is False

    # One more command repairs the records.
    if not live:
        token = world.state(key)["confirm"]
        assert token, "no token for a second attempt"
        again = world.knowledge("reconcile", key, "--confirm", token)
        assert again.code == 0, (boundary, again.out, again.err[-1500:])
    else:
        world.publish(key, V1, "noop")
    assert world.journal(key)[-1][1:] == ("applied", _sha(V1)), boundary
    assert world.publish(key, V1, "noop").get("unchanged") is True, boundary
    assert world.state(key)["state"] == "restored", boundary
    assert path.read_bytes() == V1.encode("utf-8")


def _late_edit(world: _World) -> None:
    """The file is edited after the token was checked."""
    path = _withdrawn_note(world, "late-edit")
    token = world.state("late-edit")["confirm"]
    reply = world.knowledge(
        "reconcile", "late-edit", "--confirm", token,
        action=["before-embedding", "edit", str(path), EDIT])
    assert path.read_bytes() == EDIT.encode("utf-8")
    assert world.pointer("late-edit") is None, "a pointer to an edited file"
    assert reply.code == 2, (reply.code, reply.out)
    # The refused attempt is quarantined with the retired text.  The capture
    # that puts the file back must work all the same.
    assert world.journal("late-edit")[-1][1:] == ("quarantined", _sha(V1))
    os.replace(path, path.with_name("my-edit.md"))
    reply = world.capture("late-edit", V1)
    assert reply.code == 1, (reply.code, reply.out)
    assert reply.body["pointer"]["status"] == "retired", reply.body
    assert path.read_bytes() == V1.encode("utf-8")
    assert world.knowledge("retry", "late-edit").code != 0
    assert world.pointer("late-edit") is None, "a retry needed no token"
    token = world.state("late-edit")["confirm"]
    assert world.knowledge("reconcile", "late-edit", "--confirm",
                           token).code == 0


def _rival_intent(world: _World) -> None:
    """Another capture records its intent after the token was checked."""
    other = "text of another capture\n"
    _withdrawn_note(world, "rival")
    token = world.state("rival")["confirm"]
    reply = world.knowledge(
        "reconcile", "rival", "--confirm", token,
        action=["before-entry", "intent", "rival", other])
    assert world.journal("rival")[-1][1:] == ("doc_pending", _sha(other)), \
        "the other intent was buried"
    assert world.pointer("rival") is None and reply.code == 2, reply.out
    world.publish("rival", other)


def _rival_capture(world: _World, key: str, boundary: str, edit: bool,
                   live: bool) -> None:
    """Another capture ends the entry of a restore that is still running, and
    stops before its own link.  Its entry and its stake must survive, also
    when the restore is refused."""
    other = "text of another capture\n"
    path = world.path(world.publish(key, V1))
    world.retire(key)
    reply = world.knowledge(
        "reconcile", key, "--confirm", world.state(key)["confirm"],
        action=[boundary, "rival", [
            "knowledge", "capture", "--target", TARGET, "--key", key,
            "--content", other, "--json"], *([str(path), EDIT] * edit)])
    assert world.journal(key)[-1][1:] == ("pointer_queued", _sha(other)), \
        "the other entry was marked"
    intent = world.intent(key)
    assert (intent["digest"], intent["state"], intent["staked"],
            intent["expected_row_id"]) == (
                _sha(other), "staked", True, None), \
        "the other stake was replaced by %r" % intent["state"]
    assert (world.pointer(key) is not None) is live
    if live:
        assert reply.code == 0 and "warning" in reply.body, reply.out
        assert world.pointer(key).full_sha256 == _sha(V1)
    else:
        assert reply.code == 2 and reply.body["ok"] is False, reply.out


def test_restore():
    world = _World()
    try:
        _all_cases(
            *(("%s %s" % (kind, boundary),
               lambda n=number, b=boundary, k=kind, v=live:
               _restore_fault(world, "fault-%d" % n, b, k, v))
              for number, (boundary, kind, live)
              in enumerate(_RESTORE_FAULTS)),
            ("late edit", lambda: _late_edit(world)),
            ("rival intent", lambda: _rival_intent(world)),
            # The restore wins, loses after its stake, loses before its stake.
            ("rival 1", lambda: _rival_capture(
                world, "rival-1", "before-pointer", False, True)),
            ("rival 2", lambda: _rival_capture(
                world, "rival-2", "after-intent#1", True, False)),
            ("rival 3", lambda: _rival_capture(
                world, "rival-3", "after-entry", False, False)))
    finally:
        world.close()


def test_retired():
    world = _World()
    try:
        # A repeated capture must not reverse a retirement silently.
        note = world.publish("silent", V1)
        path = world.path(note)
        world.retire("silent")
        reply = world.capture("silent", V1)
        assert world.pointer("silent") is None, \
            "a repeated capture reversed the retirement"
        assert reply.code == 1, (reply.code, reply.out)
        assert reply.body["pointer"]["status"] == "retired"
        path.unlink()
        assert world.capture("silent", V1).body["pointer"]["status"] == \
            "retired"
        assert path.read_bytes() == V1.encode("utf-8")
        assert "reconcile" in reply.body["next_actions"][0]
        # Control: new text for a retired key is an ordinary publication.
        # A version number stays bound to one digest.
        fresh = world.publish("silent", V2)
        assert fresh["previous_note"] == "retired" and fresh["version"] == 2

        _lifecycle_events(world)
        _confirmation(world)
        _rescanned_summary(world, "rescan", "api_key=abcdEFGH1234 leaked")
        # A shape that cannot be redacted, only refused.
        _rescanned_summary(world, "rescan-sudo",
                           "runs sudo -S dnf install x for the update")
        _remote_refusal(world)
    finally:
        world.close()


if __name__ == "__main__":
    _failed = 0
    _cases = (test_conflict, test_unchanged, test_retired, test_withdrawn,
              test_restore)
    for _case in _cases:
        try:
            _case()
        except Exception:  # noqa: BLE001 - report every node
            import traceback

            traceback.print_exc()
            _failed += 1
            print("FAIL %s" % _case.__name__)
        else:
            print("ok   %s" % _case.__name__)
    shutil.rmtree(_TMP, ignore_errors=True)
    print("Ran %d tests, %d failed" % (len(_cases), _failed))
    sys.exit(1 if _failed else 0)
