"""#727: read-only list of the memories that carry a tag since a start time."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

import _store_guard  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS / "store.py"
sys.path.insert(0, str(SCRIPTS))

from storelib import schema

SINCE = "2026-03-01T00:00:00Z"
EXPECTED = ["at-start", "replaced", "replacement", "web", "absorbed", "keeper"]


def _env(data, **extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_REMOTE_URL")}
    env.update(ZMEM_DATA=str(data), ZMEM_MODELS_DIR=str(Path(data) / "missing"),
               ZMEM_MODEL_AUTODOWNLOAD="0", **extra)
    return env


def _run(data, *argv, **extra):
    return subprocess.run(
        [sys.executable, str(STORE_PY), *argv], env=_env(data, **extra),
        text=True, encoding="utf-8", capture_output=True, timeout=120)


def _query(data, *extra):
    return _run(data, "writes-by-tag", "--tag", "host:a", "--since", SINCE, *extra)


def _add(conn, mid, *, tags="host:a", created="2026-03-02T00:00:00Z",
         namespace="project:alpha", taint="untrusted_tool", superseded=None,
         update_of="", merged_from=None):
    conn.execute(
        "INSERT INTO memory(id,namespace,type,content,tags,taint,ingestion_ts,"
        "superseded_at,update_of,merged_from) "
        "VALUES (?,?,'fact','secret body',?,?,?,?,?,?)",
        (mid, namespace, tags, taint, created, superseded, update_of, merged_from))


def _connect(data):
    conn = sqlite3.connect(Path(data) / "store.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


@contextlib.contextmanager
def _store():
    with tempfile.TemporaryDirectory() as temp:
        data = Path(temp).resolve()
        with contextlib.closing(_connect(data)) as conn:
            schema.init_db(conn)
            schema.migrate(conn)
            _add(conn, "at-start", created=SINCE, taint="trusted_internal")
            _add(conn, "replaced", created="2026-03-03T00:00:00Z",
                 superseded="2026-03-04T00:00:00Z")
            _add(conn, "replacement", created="2026-03-04T00:00:00Z", update_of="replaced")
            _add(conn, "web", tags="x, host:a ,y", taint="untrusted_web",
                 created="2026-03-05T00:00:00Z")
            _add(conn, "absorbed", created="2026-03-06T00:00:00Z",
                 superseded="2026-03-07T00:00:00Z")
            _add(conn, "keeper", created="2026-03-07T00:00:00Z",
                 merged_from="zzz,absorbed:truncated")
            _add(conn, "too-old", created="2026-02-28T23:59:59Z")
            _add(conn, "longer-tag", tags="host:ab")
            _add(conn, "other-case", tags="Host:a")
            conn.commit()
        yield data


def test_lists_rows():
    with _store() as data:
        result = _query(data, "--json")
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["ids"] == EXPECTED, payload
        rows = {row["id"]: row for row in payload["rows"]}
        assert rows["at-start"]["state"] == "live"
        assert rows["at-start"]["tainted"] is False
        assert rows["web"]["tainted"] is True
        assert rows["web"]["taint"] == "untrusted_web"
        assert rows["web"]["namespace"] == "project:alpha"
        assert rows["replaced"]["state"] == "superseded"
        assert rows["replaced"]["successor"] == "replacement"
        assert rows["absorbed"]["successor"] == "keeper"
        assert rows["replacement"]["successor"] is None
        assert "secret body" not in result.stdout
        text = _query(data)
        assert text.returncode == 0, text.stderr
        assert "TAINTED:untrusted_web" in text.stdout
        ids = text.stdout.split("IDs:\n", 1)[1].split()
        assert ids == EXPECTED, text.stdout
        # Each printed id is accepted by an existing command.
        for mid in ids:
            got = _run(data, "get", "--id", mid)
            assert got.returncode == 0, got.stderr


def test_disclaimer():
    with _store() as data:
        for since in (SINCE, "2030-01-01T00:00:00Z"):
            argv = ("writes-by-tag", "--tag", "host:a", "--since", since)
            text = _run(data, *argv)
            assert "claims by the writer, not proof" in text.stdout, text.stderr
            payload = json.loads(_run(data, *argv, "--json").stdout)
            assert "claims by the writer, not proof" in payload["disclaimer"]
            for said in (payload["disclaimer"], text.stdout):
                assert "can be incomplete" in said
                assert "no host or agent tag" in said
                assert "keep the tags of the row it replaced" in said


def test_bad_arguments_are_refused():
    with tempfile.TemporaryDirectory() as temp:
        data = Path(temp) / "absent"
        for since in ("2026-03-01", "2026-3-1T0:00:00Z", "2026-03-01T00:00:00",
                      "2026-03-01T00:00:00+00:00", "2026-02-30T00:00:00Z", "yesterday"):
            result = _run(data, "writes-by-tag", "--tag", "host:a", "--since", since)
            assert result.returncode == 2, (since, result.stderr)
            assert "YYYY-MM-DDTHH:MM:SSZ" in result.stderr, result.stderr
        for tag in ("", "a,b", "a;b"):
            result = _run(data, "writes-by-tag", "--tag", tag, "--since", SINCE)
            assert result.returncode == 2, (tag, result.stderr)
            assert "one tag" in result.stderr, result.stderr
        assert not data.exists()


def test_control_characters_are_escaped():
    with _store() as data:
        with contextlib.closing(_connect(data)) as conn:
            _add(conn, "evil\x1b]0;x\x07", namespace="project:\u202ealpha\nforged")
            conn.commit()
        text = _query(data)
        assert text.returncode == 0, text.stderr
        for raw in ("\x1b", "\x07", "\u202e", "\nforged"):
            assert raw not in text.stdout, repr(raw)
        assert "evil\\x1b" in text.stdout
        encoded = _query(data, "--json")
        assert encoded.stdout.isascii()
        assert "evil\x1b]0;x\x07" in json.loads(encoded.stdout)["ids"]


def test_credential_in_a_namespace_is_masked():
    """Issue #758 AC10."""
    body = "a1b2c3d4e5" * 4
    token, run = "ghp" + "_" + body, "0f1e2d3c" * 5
    with _store() as data:
        with contextlib.closing(_connect(data)) as conn:
            _add(conn, "token-row", namespace="project:github.com/acme/" + token)
            _add(conn, "coded-row", namespace="project:github.com/acme/ghp%5F" + body)
            _add(conn, "label-row", namespace="project:git.test/token/" + run + "/x")
            conn.commit()
        encoded, text = _query(data, "--json"), _query(data)
        shown = {row["id"]: row["namespace"]
                 for row in json.loads(encoded.stdout)["rows"]}
        masked = "project:github.com/acme/[REDACTED_SECRET]"
        assert shown["token-row"] == masked, shown
        assert shown["coded-row"] == masked, shown
        assert shown["label-row"] == "project:git.test/token/[REDACTED_SECRET]/x", shown
        assert shown["web"] == "project:alpha", shown
        for result in (encoded, text):
            assert result.returncode == 0, result.stderr
            for value in (body, run):
                assert value not in result.stdout + result.stderr
        assert "token-row\t" + masked + "\t" in text.stdout, text.stdout
        assert "token-row" in text.stdout.split("IDs:\n", 1)[1].split()


def test_unreadable_created_time_is_listed():
    with _store() as data:
        with contextlib.closing(_connect(data)) as conn:
            _add(conn, "no-time", created="not a time")
            _add(conn, "offset-early", created="2026-03-01T01:00:00+02:00")
            conn.commit()
        payload = json.loads(_query(data, "--json").stdout)
        assert "no-time" in payload["ids"]
        assert "offset-early" not in payload["ids"]


def _listing(data):
    return {p.name: p.read_bytes() for p in sorted(data.iterdir()) if p.is_file()}, \
        sorted(p.name for p in data.iterdir())


def test_read_only():
    with _store() as data:
        before = _listing(data)
        assert _query(data).returncode == 0
        assert _listing(data) == before

        # A live writer with committed rows still in the WAL.
        with contextlib.closing(_connect(data)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            _add(writer, "in-wal", created="2026-03-09T00:00:00Z")
            writer.commit()
            names = sorted(p.name for p in data.iterdir())
            main = (data / "store.sqlite").read_bytes()
            wal = (data / "store.sqlite-wal").read_bytes()
            result = _query(data, "--json")
            assert result.returncode == 0, result.stderr
            assert "in-wal" in json.loads(result.stdout)["ids"]
            assert sorted(p.name for p in data.iterdir()) == names
            assert (data / "store.sqlite").read_bytes() == main
            assert (data / "store.sqlite-wal").read_bytes() == wal

    with tempfile.TemporaryDirectory() as temp:
        data = Path(temp) / "absent"
        result = _query(data)
        assert result.returncode == 2, result.stdout
        assert "store not found" in result.stderr, result.stderr
        assert not data.exists()


def test_a_topic_summary_is_not_a_successor():
    with _store() as data:
        with contextlib.closing(_connect(data)) as conn:
            _add(conn, "member", created="2026-03-08T00:00:00Z",
                 superseded="2026-03-09T00:00:00Z")
            # organize lists topic members (they stay live) in merged_from.
            _add(conn, "summary", tags="summary,topic", created="2026-03-10T00:00:00Z",
                 merged_from="member,absorbed")
            conn.execute("UPDATE memory SET source_ref='organize:member' WHERE id='summary'")
            conn.commit()
        payload = json.loads(_query(data, "--json").stdout)
        rows = {row["id"]: row for row in payload["rows"]}
        assert rows["member"]["successor"] is None, rows["member"]
        assert rows["absorbed"]["successor"] == "keeper", rows["absorbed"]


def test_queued_writes_and_host_tags():
    """The two gaps the disclaimer names, through apply-ops as host b."""
    with _store() as data:
        tokens = data / "tokens.json"
        tokens.write_text(json.dumps({"t": {
            "principal": "pb", "capabilities": ["write", "mutate"],
            "namespaces": ["project:alpha"], "host": "b", "harness": "hb"}}),
            encoding="utf-8")
        batch = [
            {"op_id": "q-add", "op": "add", "args": {
                "namespace": "project:alpha", "type": "fact", "tags": "host:b",
                "content": "queued add from host b about widgets"}},
            {"op_id": "q-update", "op": "update", "args": {
                "id": "at-start", "content": "replacement sent by host b"}},
        ]
        result = subprocess.run(
            [sys.executable, str(STORE_PY), "apply-ops", "--in", "-", "--json",
             "--principal", "pb"],
            env=_env(data, ZMEM_MCP_TOKENS_FILE=str(tokens)),
            input="".join(json.dumps(op) + "\n" for op in batch),
            text=True, encoding="utf-8", capture_output=True, timeout=120)
        assert result.returncode == 0, result.stderr
        add, update = json.loads(result.stdout)["receipts"]
        assert add["status"] == update["status"] == "committed", result.stdout
        by_b = json.loads(_run(data, "writes-by-tag", "--tag", "host:b", "--since",
                               SINCE, "--json").stdout)["ids"]
        assert by_b == [], by_b
        assert update["canonical_id"] in json.loads(_query(data, "--json").stdout)["ids"]


def test_newer_schema_is_refused():
    with _store() as data:
        with contextlib.closing(_connect(data)) as conn:
            conn.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
            conn.commit()
        result = _query(data)
        assert result.returncode == 2 and not result.stdout, result.stdout
        assert "schema_version" in result.stderr, result.stderr


def test_old_store_asks_for_an_upgrade():
    with tempfile.TemporaryDirectory() as temp:
        data = Path(temp)
        with contextlib.closing(_connect(data)) as conn:
            conn.executescript(
                "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);"
                "INSERT INTO meta VALUES ('schema_version','5');"
                "CREATE TABLE memory(id TEXT, namespace TEXT, tags TEXT,"
                " ingestion_ts TEXT, superseded_at TEXT);")
        result = _query(data)
        assert result.returncode == 2, result.stdout
        assert "upgrade" in result.stderr, result.stderr


def test_expired_state_row_is_not_live():
    with _store() as data:
        with contextlib.closing(_connect(data)) as conn:
            for mid, until in (("lapsed", "2026-03-03T00:00:00Z"),
                               ("current", "2999-01-01T00:00:00Z")):
                _add(conn, mid, tags="host:s")
                conn.execute(
                    "INSERT INTO memory_expiry(memory_id, expiry_class, inject_until) "
                    "VALUES (?, 'setting', ?)", (mid, until))
            conn.commit()
        payload = json.loads(_run(data, "writes-by-tag", "--tag", "host:s", "--since",
                                  SINCE, "--json").stdout)
        states = {row["id"]: row["state"] for row in payload["rows"]}
        assert states == {"lapsed": "expired", "current": "live"}, states


def test_remote_mode_refuses():
    with _store() as data:
        before = _listing(data)
        result = _run(data, "writes-by-tag", "--tag", "host:a", "--since", SINCE,
                      ZMEM_REMOTE_URL="http://127.0.0.1:9")
        assert result.returncode == 2, result.stdout
        assert "at-start" not in result.stdout + result.stderr
        assert "runs on the hub" in result.stderr, result.stderr
        assert _listing(data) == before


if __name__ == "__main__":
    for _name, _test in list(globals().items()):
        if _name.startswith("test_") and callable(_test):
            _test()
            print(f"ok {_name}")
