"""Issue #712: the hub and the engine must agree about the principal map.

The hub keeps its last good map while the file is unreadable. The engine reads
the same file again for each batch. A file that it cannot use is a retryable
refusal of the whole batch, so the client keeps every op.

    python -X utf8 -m pytest -q tests/test_a12_principal_map_agreement.py
"""

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import a12_hub as a12  # noqa: E402

if str(a12.SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(a12.SCRIPTS_DIR))
from fleet import opqueue  # noqa: E402
from storelib import ops  # noqa: E402

UNAVAILABLE = {"ok": False, "reason": "principal_map_unavailable",
               "retryable": True}
# The client adds its count of expired ops to each answer of the hub.
FLUSH_UNAVAILABLE = {**UNAVAILABLE, "expired_total": 0}
GOOD_MAP = {a12.TOKEN: a12.entry()}


def _rows(store):
    if not Path(store).exists():
        return 0
    conn = sqlite3.connect(str(store))
    try:
        return conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
    finally:
        conn.close()


def _queue_add(client, content):
    return opqueue.enqueue("local", "add", {
        "type": "fact", "content": content, "namespace": a12.NAMESPACE,
    }, env=client)["op_id"]


def _queued(client, op_id):
    """The stored queue entry, with its status and receipt."""
    lines = opqueue.queue_path("local", client).read_text(
        encoding="utf-8").splitlines()
    return next(row for row in map(json.loads, lines)
                if row["op_id"] == op_id)


def _flush(hub, client):
    return opqueue.flush("local", hub.http, env=client, deadline_ms=90_000)


def _apply(env, batch, *args):
    return a12.run_store(
        env, "apply-ops", "--in", "-", "--json", *args,
        stdin="".join(json.dumps(op) + "\n" for op in batch))


def _batch_of_every_kind():
    add = {"type": "fact", "namespace": a12.NAMESPACE}
    return [
        {"op_id": "a12-add", "op": "add",
         "args": {**add, "content": "a12 add of a denied principal"}},
        {"op_id": "a12-capture", "op": "capture",
         "args": {**add, "content": "a12 capture of a denied principal"}},
        {"op_id": "a12-update", "op": "update",
         "args": {"id": "row", "content": "a12 denied update"}},
        {"op_id": "a12-supersede", "op": "supersede", "args": {"id": "row"}},
        {"op_id": "a12-invalidate", "op": "invalidate", "args": {"id": "row"}},
    ]


def _assert_all_rejected(result, errors):
    assert result.returncode == 0, result.stderr[-600:]
    receipts = json.loads(result.stdout)["receipts"]
    assert len(receipts) == 5, receipts
    for receipt in receipts:
        assert receipt["status"] == "rejected", receipt
        assert receipt["error"] in errors, receipt


def test_corrupt_map_keeps_ops_pending():
    """#712 AC1, with the real client queue, transport, hub and engine."""
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        client = {"ZMEM_DATA": str(Path(root) / "client")}
        damage = {
            "corrupt": lambda: a12.write_map(tokens, json.dumps(GOOD_MAP)[:-9]),
            "missing": tokens.unlink,
        }
        with a12.hub(root, str(tokens)) as hub:
            for count, (state, break_map) in enumerate(damage.items()):
                op_id = _queue_add(client, "a12 note while the map is " + state)
                break_map()
                assert "protocol" in hub.http.hello(), (
                    "a read with the same token must work")

                answer = _flush(hub, client)

                assert op_id in [row["op_id"] for row in
                                 opqueue.pending("local", client)], (
                    "map %s: the op is no longer pending: %r"
                    % (state, _queued(client, op_id)))
                assert answer == FLUSH_UNAVAILABLE, answer
                assert _rows(hub.store) == count, "nothing may be applied"

                a12.write_map(tokens, GOOD_MAP)
                answer = _flush(hub, client)
                assert answer["ok"] is True, answer
                assert _queued(client, op_id)["status"] == "committed"
                assert not opqueue.pending("local", client)
                assert _rows(hub.store) == count + 1


OTHER = "project:a12-other"
WIDER_MAP = {a12.TOKEN: a12.entry(namespaces=[a12.NAMESPACE, OTHER])}


def _queue_other(client):
    return opqueue.enqueue("local", "add", {
        "type": "fact", "content": "a12 note outside the loaded scope",
        "namespace": OTHER}, env=client)["op_id"]


def _reload_interval(hub, seconds):
    return patch.object(hub.auth, "_RELOAD_MIN_INTERVAL_S", seconds)


def _check_denied_op_stays_pending(break_map, interval, mixed):
    """An operator widens the scope, and the hub cannot load the new file or
    has not loaded it. ``break_map`` may return a patch for the hub."""
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        client = {"ZMEM_DATA": str(Path(root) / "client")}
        with a12.hub(root, str(tokens)) as hub:
            queued = [_queue_add(client, "a12 note in scope")] if mixed else []
            queued.append(_queue_other(client))
            fault = break_map(hub, tokens) or contextlib.nullcontext()
            with _reload_interval(hub, interval), fault:
                answer = _flush(hub, client)
            assert [row["op_id"] for row in opqueue.pending(
                "local", client)] == queued, _queued(client, queued[-1])
            assert answer == FLUSH_UNAVAILABLE, answer
            assert _rows(hub.store) == 0, "nothing may be applied"

            a12.write_map(tokens, WIDER_MAP)
            with _reload_interval(hub, 0):
                assert _flush(hub, client)["ok"] is True
            for op_id in queued:
                assert _queued(client, op_id)["status"] == "committed"
            assert _rows(hub.store) == len(queued)


def _damaged(_hub, tokens):
    a12.write_map(tokens, json.dumps(WIDER_MAP)[:-9])


def _check_both_batches(break_map, interval):
    for mixed in (False, True):
        _check_denied_op_stays_pending(break_map, interval, mixed)


def test_a_denied_op_stays_pending_after_a_failed_reload():
    _check_both_batches(_damaged, 0)


def test_a_denied_op_stays_pending_before_a_reload_is_tried():
    _check_both_batches(_damaged, 3600)


def test_a_denied_op_stays_pending_while_the_validator_refuses_the_map():
    _check_both_batches(lambda _hub, tokens: a12.write_map(
        tokens, {a12.TOKEN: a12.entry(namespace=[OTHER])}), 0)


def test_a_denied_op_stays_pending_while_the_map_is_missing():
    _check_both_batches(lambda _hub, tokens: tokens.unlink(), 0)


def test_a_denied_op_stays_pending_while_the_map_cannot_be_opened():
    """A lost read permission does not change the mtime."""
    _check_both_batches(lambda hub, _tokens: patch.object(
        hub.auth, "open", create=True, side_effect=PermissionError), 0)


def test_a_denied_op_stays_pending_until_the_hub_loads_a_new_map():
    _check_both_batches(
        lambda _hub, tokens: a12.write_map(tokens, WIDER_MAP), 3600)


def test_a_usable_map_still_denies_finally_without_the_engine():
    """The control: the rule of issue #702 is unchanged."""
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        client = {"ZMEM_DATA": str(Path(root) / "client")}
        with a12.hub(root, str(tokens)) as hub:
            denied = _queue_other(client)
            with patch.object(sys.modules["mcp_server"], "_run_store_async",
                              side_effect=AssertionError("engine call")):
                answer = _flush(hub, client)
            assert answer["ok"] is True, answer
            refused = _queued(client, denied)
            assert refused["status"] == "rejected", refused
            assert refused["receipt"]["error"] == "namespace_not_allowed"

            allowed, denied = _queue_add(client, "a12 allowed"), _queue_other(
                client)
            assert _flush(hub, client)["ok"] is True
            assert _queued(client, allowed)["status"] == "committed"
            assert _queued(client, denied)["status"] == "rejected"
            assert _rows(hub.store) == 1


def _write_dated(path, value, stamp):
    """Two writes in one clock tick would have the same mtime."""
    a12.write_map(path, value)
    os.utime(path, (stamp, stamp))


def _rewrite_during_load(auth, rewrite):
    """Call ``rewrite`` once, after the hub has read the file."""
    parse = auth._parse_principal_map

    def rewrite_then_parse(raw, source):
        auth._parse_principal_map = parse
        rewrite()
        return parse(raw, source)

    auth._parse_principal_map = rewrite_then_parse


def test_a_map_rewritten_while_the_hub_starts_does_not_deny_finally():
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        _write_dated(tokens, GOOD_MAP, 1_000_000_000)
        client = {"ZMEM_DATA": str(Path(root) / "client")}
        with a12.hub(root, str(tokens), prepare=lambda auth:
                     _rewrite_during_load(auth, lambda: _write_dated(
                         tokens, WIDER_MAP, 1_100_000_000))) as hub:
            op_id = _queue_other(client)
            with _reload_interval(hub, 3600):
                answer = _flush(hub, client)
            assert _queued(client, op_id)["status"] == "pending", _queued(
                client, op_id)
            assert answer == FLUSH_UNAVAILABLE, answer
            with _reload_interval(hub, 0):
                assert _flush(hub, client)["ok"] is True
            assert _queued(client, op_id)["status"] == "committed"


def test_a_revocation_during_a_load_is_not_missed():
    """At the start of the hub and on a reload."""
    revoked = {a12.TOKEN: a12.entry(revoked=True)}
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        _write_dated(tokens, GOOD_MAP, 1_000_000_000)
        with a12.hub(root, str(tokens)) as hub, _reload_interval(hub, 0):
            _rewrite_during_load(hub.auth, lambda: _write_dated(
                tokens, revoked, 1_100_000_000))
            loaded = hub.auth.load_principal_map(str(tokens))
            assert loaded.lookup_token(a12.TOKEN) is not None
            loaded.maybe_reload()
            assert loaded.lookup_token(a12.TOKEN) is None, "after the start"

            _write_dated(tokens, GOOD_MAP, 1_200_000_000)
            _rewrite_during_load(hub.auth, lambda: _write_dated(
                tokens, revoked, 1_300_000_000))
            loaded.maybe_reload()
            assert loaded.lookup_token(a12.TOKEN) is not None
            loaded.maybe_reload()
            assert loaded.lookup_token(a12.TOKEN) is None, "after a reload"


def _check_one_log_line(hub, client, log, cause):
    """The fault lasts. Each flush gets the refusal, and one line is logged."""
    def lines():
        return [line for line in log.getvalue().splitlines()
                if "zmem_mcp_principal_map_unavailable" in line]

    for _ in range(3):
        assert _flush(hub, client) == FLUSH_UNAVAILABLE
    assert len(lines()) == 1, log.getvalue()
    assert cause in lines()[0], lines()
    with patch.object(sys.modules["mcp_server"],
                      "_MAP_UNAVAILABLE_LOG_INTERVAL_S", 0):
        _flush(hub, client)
    assert len(lines()) == 2, "the next interval gets a line"
    for text in (a12.TOKEN, a12.PRINCIPAL, a12.NAMESPACE, OTHER, "a12-host",
                 "a12 note", "a12-validator-text", "tokens.json"):
        assert text not in "".join(lines()), text


def test_the_hub_logs_a_lost_read_permission_once_per_interval():
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        client = {"ZMEM_DATA": str(Path(root) / "client")}
        log = io.StringIO()
        with contextlib.redirect_stderr(log), \
                a12.hub(root, str(tokens)) as hub:
            _queue_other(client)
            with patch.object(hub.auth, "open", create=True,
                              side_effect=PermissionError("a12-host")):
                _check_one_log_line(hub, client, log, "PermissionError")


def test_the_hub_logs_a_validator_that_is_damaged_after_the_start():
    for cause, damaged in (("SyntaxError", UNLOADABLE["truncated"]),
                           ("LookupError", RAISES)):
        with a12.scratch() as root:
            home, scripts = _checkout(root, VALIDATOR)
            tokens = Path(root) / "tokens.json"
            a12.write_map(tokens, GOOD_MAP)
            client = {"ZMEM_DATA": str(Path(root) / "client")}
            log = io.StringIO()
            with contextlib.redirect_stderr(log), a12.hub(
                    root, str(tokens), home=home) as hub:
                (scripts / "fleet" / "principal_map.py").write_text(
                    damaged, encoding="utf-8")
                _queue_add(client, "a12 note with a damaged validator")
                _check_one_log_line(hub, client, log, cause)


def test_tilde_path():
    """#712 AC2: hub and engine expand ``~`` in the same way."""
    with a12.scratch() as root:
        a12.write_map(Path(root) / "fleet" / "tokens.json", GOOD_MAP)
        client = {"ZMEM_DATA": str(Path(root) / "client")}
        with a12.hub(root, "~/fleet/tokens.json") as hub:
            op_id = _queue_add(client, "a12 note of a mapped principal")
            _flush(hub, client)
            stored = _queued(client, op_id)
            assert stored["status"] == "committed", stored
            assert _rows(hub.store) == 1


def test_unknown_principal_fails_closed():
    """#712 AC3: a readable map without this principal is a final refusal."""
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        store = Path(root) / "store.sqlite"
        env = a12.clean_env(root, ZMEM_STORE=store, ZMEM_DATA=root,
                            ZMEM_MCP_TOKENS_FILE=tokens)
        _assert_all_rejected(
            _apply(env, _batch_of_every_kind(), "--principal", "a12-ghost"),
            {"unknown_principal", "capability_denied"})
        assert _rows(store) == 0


def test_revoked_principal_is_rejected_for_every_kind():
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, {a12.TOKEN: a12.entry(revoked=True)})
        store = Path(root) / "store.sqlite"
        env = a12.clean_env(root, ZMEM_STORE=store, ZMEM_DATA=root,
                            ZMEM_MCP_TOKENS_FILE=tokens)
        _assert_all_rejected(
            _apply(env, _batch_of_every_kind(), "--principal", a12.PRINCIPAL),
            {"unknown_principal", "capability_denied"})
        assert _rows(store) == 0


def test_engine_refuses_the_batch_without_details():
    """One content-free answer. Callers without a principal are unaffected."""
    with a12.scratch() as root:
        tokens = Path(root) / "secret-place" / "tokens.json"
        a12.write_map(tokens, json.dumps(GOOD_MAP)[:-9])
        store = Path(root) / "store.sqlite"
        env = a12.clean_env(root, ZMEM_STORE=store, ZMEM_DATA=root,
                            ZMEM_MCP_TOKENS_FILE=tokens)
        batch = _batch_of_every_kind()[:1]

        refused = _apply(env, batch, "--principal", a12.PRINCIPAL)
        assert refused.returncode != 0, refused.stdout
        assert json.loads(refused.stdout) == UNAVAILABLE
        for text in ("secret-place", a12.TOKEN, a12.PRINCIPAL):
            assert text not in refused.stdout + refused.stderr
        assert _rows(store) == 0

        legacy = _apply(env, batch)
        assert legacy.returncode == 0, legacy.stderr[-600:]
        assert json.loads(legacy.stdout)["receipts"][0]["status"] == "committed"


def _state(path):
    try:
        lookup = ops.principal_lookup_from_env(
            {"ZMEM_MCP_TOKENS_FILE": str(path)})
    except ops.PrincipalMapUnavailable:
        return "unavailable"
    if lookup is None:
        return "answered as if no map were configured"
    return "usable" if lookup(a12.PRINCIPAL) is not None else "unknown"


def test_a_map_that_the_hub_refuses_is_unavailable():
    """The hub keeps its old map for these files. The engine must not decide
    from the new one: a misspelled ``namespaces`` would remove the scope."""
    twin = {a12.TOKEN: a12.entry(), a12.TOKEN + "-2": a12.entry()}
    refused = {
        "empty file": "", "empty object": {}, "a list": [a12.entry()],
        "a string": '"text"', "too deep": "[" * 200_000,
        "entry is not an object": {a12.TOKEN: "text"},
        "a list below principals": {"principals": [a12.entry()]},
        "misspelled field": {a12.TOKEN: a12.entry(
            namespaces=None, namespace=[a12.NAMESPACE])},
        "no host": {a12.TOKEN: a12.entry(host=None)},
        "duplicate id": twin,
        "empty scope": {a12.TOKEN: a12.entry(namespaces=[])},
        "unknown capability": {a12.TOKEN: a12.entry(capabilities=["root"])},
        "revoked is text": {a12.TOKEN: a12.entry(revoked="false")},
        "revoked is null": json.dumps(
            {a12.TOKEN: {**a12.entry(), "revoked": None}}),
    }
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        with a12.hub(root, str(tokens)) as hub:
            for name, value in refused.items():
                a12.write_map(tokens, value)
                state = _state(tokens)
                assert state == "unavailable", (name, state)
                try:
                    # The hub's own rules, without the shared validator.
                    with patch.object(hub.auth, "_MAP_PROBLEMS", None):
                        hub.auth._parse_principal_map(
                            tokens.read_text(encoding="utf-8"), "probe")
                except SystemExit:
                    continue
                raise AssertionError("the hub accepts: " + name)
            a12.write_map(tokens, GOOD_MAP)
            assert _state(tokens) == "usable"


def test_a_map_that_the_hub_loads_is_usable():
    """The other direction: a stricter engine would stop every write."""
    names = ["  project:%s%02d " % ("b" * 238, n) for n in range(32)]
    accepted = {
        "plain": GOOD_MAP,
        "a token with the text principals": {"principals": a12.entry()},
        "no scope and no capabilities": {a12.TOKEN: a12.entry(
            namespaces=None, capabilities=None)},
        "null scope and capabilities": json.dumps({a12.TOKEN: {
            **a12.entry(), "namespaces": None, "capabilities": None}}),
        "user:global": {a12.TOKEN: a12.entry(namespaces=["user:global"])},
        "not revoked": {a12.TOKEN: a12.entry(revoked=False)},
        "padded fields": {" %s " % a12.TOKEN: a12.entry(
            principal=" %s " % a12.PRINCIPAL, host=" h ", harness=" x ",
            namespaces=[" project:a12 "])},
        "padded names at the byte limit": {a12.TOKEN: a12.entry(
            namespaces=[*names, "project:" + "c" * 200])},
        "padded token at the byte limit": {
            "t" * 4096 + " " * 9: a12.entry()},
    }
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        with a12.hub(root, str(tokens)) as hub:
            for name, value in accepted.items():
                a12.write_map(tokens, value)
                hub.auth._parse_principal_map(
                    tokens.read_text(encoding="utf-8"), "probe")
                assert _state(tokens) == "usable", name


def test_issuer_observes_the_hubs_utf8_limits_on_existing_maps():
    # 32 * 248 + 256 normalized bytes. Padding counts for each individual
    # namespace, but not for their sum or the token key.
    names = ["  project:%s%02d " % ("b" * 238, n) for n in range(32)]
    names.append("project:" + "c" * 248)
    key = "é" * 2048
    issuer = a12.REPO_ROOT / "scripts" / "fleet" / "issue-principal.py"
    cases = [
        ("padded limits", " " + key + " ", names, 0),
        ("token over", key + "x", names, 2),
        ("total over", key, [names[0].strip() + "x", *names[1:]], 2),
        ("single name over", key, [names[-1] + " "], 2),
    ]
    with a12.scratch() as root:
        path = Path(root) / "tokens.json"
        for label, token, namespaces, expected in cases:
            original = a12.entry(namespaces=namespaces)
            a12.write_map(path, {token: original})
            before = path.read_bytes()
            result = _run([str(issuer)], a12.clean_env(root),
                          "--map", str(path), "--principal", "second",
                          "--host", "test", "--harness", "test",
                          "--namespaces", a12.NAMESPACE, "--capabilities", "read")
            assert result.returncode == expected, label
            if expected:
                assert not result.stdout and path.read_bytes() == before, label
            else:
                updated = json.loads(path.read_text(encoding="utf-8"))
                assert len(updated) == 2 and updated[token] == original
                assert _state(path) == "usable"


def test_an_unreadable_file_is_unavailable():
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        state = _state(tokens)
        assert state == "unavailable", ("missing", state)
        assert _state(root) == "unavailable", "a directory"
        tokens.write_bytes(json.dumps(GOOD_MAP).encode("utf-8") + b"\xff")
        assert _state(tokens) == "unavailable", "not UTF-8"
        a12.write_map(tokens, GOOD_MAP)
        with patch.object(Path, "read_text", side_effect=PermissionError):
            assert _state(tokens) == "unavailable", "no permission"
        if hasattr(os, "mkfifo"):
            pipe = Path(root) / "pipe"
            os.mkfifo(pipe)
            assert _state(pipe) == "unavailable", "a pipe must not block"
        assert ops.principal_lookup_from_env({}) is None, "no map is configured"


def test_an_account_without_a_home_can_use_an_absolute_path():
    """A service account can have no home directory."""
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        with patch.dict(sys.modules), patch.object(
                Path, "home", side_effect=RuntimeError("a12: no home")):
            # The import of the validator must run here.
            sys.modules.pop("fleet.principal_map", None)
            assert _state(tokens) == "usable"


def test_the_write_path_does_not_import_doctor():
    """Every module that a mapped ``apply-ops`` process imports."""
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        env = a12.clean_env(root, ZMEM_STORE=Path(root) / "store.sqlite",
                            ZMEM_DATA=root, ZMEM_MCP_TOKENS_FILE=tokens,
                            PYTHONPROFILEIMPORTTIME="1")
        result = _apply(env, _batch_of_every_kind()[:1],
                        "--principal", a12.PRINCIPAL)
        assert result.returncode == 0, result.stderr[-600:]
        receipt = json.loads(result.stdout)["receipts"][0]
        assert receipt["status"] == "committed", receipt
        imported = {line.rpartition("|")[2].strip()
                    for line in result.stderr.splitlines()
                    if line.startswith("import time:")}
        assert "storelib.ops" in imported, "the import list is missing"
        assert "doctor" not in imported, "a write imports doctor.py"
        assert "fleet.principal_map" in imported


def test_doctor_uses_the_shared_validator():
    # A child process: other test files replace these modules.
    code = ("import doctor; from fleet import principal_map as shared; "
            "assert doctor._fleet_principal_map_problems "
            "is shared.principal_map_problems")
    with a12.scratch() as root:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", code],
            env=a12.clean_env(root, PYTHONPATH=a12.SCRIPTS_DIR),
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        assert result.returncode == 0, result.stderr[-600:]


def test_the_hub_loads_no_map_that_the_shared_validator_refuses():
    """The hub never serves a map with which the engine refuses every write."""
    good = json.dumps(GOOD_MAP)
    misspelled = json.dumps({a12.TOKEN: a12.entry(namespace=["project:a12"])})
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        with a12.hub(root, str(tokens)) as hub:

            def loads(raw):
                try:
                    return bool(hub.auth._parse_principal_map(raw, "probe"))
                except SystemExit as exc:
                    assert exc.code == 2, exc.code
                    return False

            shared = getattr(hub.auth, "_MAP_PROBLEMS", None)
            assert shared is not None, "the hub does not load the validator"
            assert (a12.SCRIPTS_DIR / "fleet" / "principal_map.py").samefile(
                shared.__code__.co_filename)
            assert loads(good) and not loads(misspelled)
            with patch.object(hub.auth, "_MAP_PROBLEMS",
                              lambda *_args: (["a12 refusal"], 1)):
                assert not loads(good), "the hub ignores the shared verdict"
            # An older checkout has no shared validator. The hub's own rules
            # stay complete.
            with patch.object(hub.auth, "_MAP_PROBLEMS", None):
                assert loads(good) and not loads(misspelled)


# What a damaged checkout can hold in place of fleet/principal_map.py.
UNLOADABLE = {"missing": None, "truncated": "def principal_map_problems(\n"}
RAISES = ("def principal_map_problems(*_args):\n"
          "    raise LookupError('a12-validator-text')\n")
VALIDATOR = (a12.SCRIPTS_DIR / "fleet" / "principal_map.py").read_text(
    encoding="utf-8")


def _checkout(root, validator):
    """A copy of the store scripts with another ``fleet/principal_map.py``."""
    home = Path(root) / "checkout"
    scripts = home / a12.SCRIPTS_DIR.relative_to(a12.REPO_ROOT)
    shutil.copytree(a12.SCRIPTS_DIR, scripts,
                    ignore=shutil.ignore_patterns("__pycache__"))
    target = scripts / "fleet" / "principal_map.py"
    if validator is None:
        target.unlink()
    else:
        target.write_text(validator, encoding="utf-8")
    return home, scripts


def _run(script, env, *args, stdin=""):
    return subprocess.run(
        [sys.executable, "-X", "utf8", *script, *args], env=env, input=stdin,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120)


def test_the_engine_refuses_the_batch_without_a_usable_validator():
    causes = {"missing": "ModuleNotFoundError", "truncated": "SyntaxError",
              "raises": "LookupError"}
    for state, validator in {**UNLOADABLE, "raises": RAISES}.items():
        with a12.scratch() as root:
            _home, scripts = _checkout(root, validator)
            tokens = Path(root) / "tokens.json"
            a12.write_map(tokens, GOOD_MAP)
            store = Path(root) / "store.sqlite"
            env = a12.clean_env(root, ZMEM_STORE=store, ZMEM_DATA=root,
                                ZMEM_MCP_TOKENS_FILE=tokens)
            result = _run([str(scripts / "store.py")], env, "apply-ops",
                          "--in", "-", "--json", "--principal", a12.PRINCIPAL,
                          stdin=json.dumps(_batch_of_every_kind()[0]) + "\n")
            assert "Traceback" not in result.stderr, (
                state, result.stderr[-300:])
            assert result.returncode == 1, (state, result.returncode)
            assert json.loads(result.stdout) == {
                **UNAVAILABLE, "cause": causes[state]}, state
            assert "a12-validator-text" not in result.stderr, state
            assert _rows(store) == 0, state


def test_ops_stay_pending_while_the_validator_does_not_load():
    """The hub serves the map with its own rules and says so once."""
    for state, validator in UNLOADABLE.items():
        with a12.scratch() as root:
            home, scripts = _checkout(root, validator)
            tokens = Path(root) / "tokens.json"
            a12.write_map(tokens, GOOD_MAP)
            client = {"ZMEM_DATA": str(Path(root) / "client")}
            log = io.StringIO()
            with contextlib.redirect_stderr(log), a12.hub(
                    root, str(tokens), home=home) as hub:
                op_id = _queue_add(client, "a12 note without a validator")
                answer = _flush(hub, client)
                assert answer == FLUSH_UNAVAILABLE, (state, answer)
                assert op_id in [row["op_id"] for row in
                                 opqueue.pending("local", client)], state
                assert _rows(hub.store) == 0, state

                shutil.copy(a12.SCRIPTS_DIR / "fleet" / "principal_map.py",
                            scripts / "fleet" / "principal_map.py")
                assert _flush(hub, client)["ok"] is True, state
                assert _queued(client, op_id)["status"] == "committed", state
            lines = [line for line in log.getvalue().splitlines()
                     if "shared map validator" in line]
            assert len(lines) == 1, (state, lines)
            assert "was not loaded" in lines[0], lines
            assert "the hub uses its own rules" in lines[0], lines
            for text in (a12.TOKEN, a12.PRINCIPAL, a12.NAMESPACE, "a12-host"):
                assert text not in log.getvalue(), (state, text)


def test_a_hub_with_the_validator_does_not_report_its_absence():
    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        log = io.StringIO()
        with contextlib.redirect_stderr(log), a12.hub(root, str(tokens)):
            pass
        assert "shared map validator" not in log.getvalue(), log.getvalue()


def test_a_validator_that_raises_stops_the_hub_start():
    with a12.scratch() as root:
        home, _scripts = _checkout(root, RAISES)
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        log = io.StringIO()
        outcome = "started"
        with contextlib.redirect_stderr(log):
            try:
                with a12.hub(root, str(tokens), home=home):
                    pass
            except (SystemExit, LookupError) as exc:
                outcome = repr(exc)
        assert outcome == "SystemExit(2)", outcome
        assert "the shared map validator failed" in log.getvalue()
        for text in (a12.TOKEN, a12.PRINCIPAL, "a12-validator-text"):
            assert text not in log.getvalue(), text


def test_a_validator_that_raises_keeps_the_loaded_map_on_reload():
    second = {**GOOD_MAP, "a12-second-token": a12.entry(principal="a12-new")}

    def broken(*_args):
        raise LookupError("a12-validator-text")

    with a12.scratch() as root:
        tokens = Path(root) / "tokens.json"
        a12.write_map(tokens, GOOD_MAP)
        with a12.hub(root, str(tokens)) as hub:
            loaded = hub.auth.load_principal_map(str(tokens))
            a12.write_map(tokens, second)
            log = io.StringIO()
            with patch.object(hub.auth, "_MAP_PROBLEMS", broken), \
                    contextlib.redirect_stderr(log):
                assert loaded.force_reload() is False
            assert loaded.lookup_token(a12.TOKEN) is not None
            assert loaded.by_principal_id("a12-new") is None
            assert "the shared map validator failed" in log.getvalue(), (
                log.getvalue())
            assert "keeping previous map" in log.getvalue()
            for text in (a12.TOKEN, "a12-new", "a12-validator-text"):
                assert text not in log.getvalue(), text
            assert loaded.force_reload() is True
            assert loaded.by_principal_id("a12-new") is not None


def test_doctor_reports_an_unchecked_map_not_an_invalid_one():
    code = ("import json, doctor; print(json.dumps([doctor._check_mcp_token(), "
            "doctor._check_fleet_principal(('skip', '', {}))]))")
    # doctor also imports the constants, so only the function may be broken.
    broken = {**UNLOADABLE, "raises": VALIDATOR + "\n\n" + RAISES}
    for state, validator in broken.items():
        with a12.scratch() as root:
            _home, scripts = _checkout(root, validator)
            tokens = Path(root) / "tokens.json"
            a12.write_map(tokens, GOOD_MAP)
            result = _run(["-c", code], a12.clean_env(
                root, PYTHONPATH=scripts, ZMEM_MCP_TOKENS_FILE=tokens))
            assert result.returncode == 0, (state, result.stderr[-400:])
            for check in json.loads(result.stdout):
                summary = check["summary"]
                assert check["status"] == "fail", (state, check)
                assert "cannot be checked" in summary, (state, summary)
                assert "the shared map validator" in summary, (state, summary)
                assert ("LookupError" in summary) == (state == "raises"), (
                    state, summary)
                for text in ("invalid", "exit 2", a12.TOKEN,
                             "a12-validator-text"):
                    assert text not in summary, (state, summary)


if __name__ == "__main__":
    sys.exit(a12.run_module(globals()))
