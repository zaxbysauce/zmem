"""Issue #769: the hub ``recall`` tool takes ``global_limit``.

The real hub tools, store child, client transport and OpenCode bridge run. Only
the MCP SDK is a stand-in (tests/support/fake_mcp_hub.py). Like FastMCP, it
drops an argument that a tool does not take.

Run: python tests/test_mcp_recall.py
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-769-"))
atexit.register(shutil.rmtree, _SCRATCH, True)
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard-pin.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)

sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT / "tests" / "support"),
                str(SCRIPTS_DIR)]
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)
import fake_mcp_hub  # noqa: E402
import opencode_bridge  # noqa: E402
from fleet import transport  # noqa: E402
from storelib import beliefs  # noqa: E402

TOKEN = "tok-" + "Z9y8X7w6" * 5
PROJECT = "project:alpha"
GLOBAL = "user:global"
QUERY = "quokka ledger"
NOW = "2026-12-01T00:00:00Z"
# Shaped like a credential, so the store withholds the text of the row.
SHAPED = "ghp_" + "a1B2c3D4e5" * 4


def _add(conn, mid, namespace, content, **fields):
    row = {
        "id": mid, "namespace": namespace, "type": "fact", "content": content,
        "tags": "", "source_ref": "", "confidence": 0.9, "signal": "test",
        "valid_from": "", "valid_until": "", "update_of": "",
        "ingestion_ts": NOW, "superseded_at": None,
        "content_norm": " ".join(content.lower().split()),
        "taint": "trusted_internal", **fields}
    conn.execute(
        "INSERT INTO memory (%s) VALUES (%s)"
        % (", ".join(row), ", ".join("?" * len(row))), list(row.values()))


def _seed_card(conn, sources):
    """A global entity card that stands for the ``sources`` rows."""
    conn.execute(
        "INSERT INTO entity (id, kind, canonical_name, created_at, updated_at)"
        " VALUES ('ent-1', 'project', 'Quokka', ?, ?)", (NOW, NOW))
    conn.execute("INSERT INTO entity_alias (entity_id, alias_norm)"
                 " VALUES ('ent-1', 'quokka')")
    _add(conn, "g-card", GLOBAL, "quokka ledger card", type="entity_card",
         source_ref="card:ent-1")
    for mid in ("g-card", *sources):
        conn.execute("INSERT INTO memory_entity (memory_id, entity_id)"
                     " VALUES (?, 'ent-1')", (mid,))


def _seed_projects(conn):
    _add(conn, "p0", PROJECT, "quokka ledger totals close every friday")
    _add(conn, "p1", PROJECT,
         "the quokka team moved its ledger export to the billing service")
    _add(conn, "p2", PROJECT,
         "a longer note that says who may read the ledger when the quokka "
         "report is late and the finance desk has already left the office")


def _seed_crowd(conn):
    """Project rows under more and stronger global rows of every kind."""
    _seed_projects(conn)
    for i in range(20):
        _add(conn, "g%02d" % i, GLOBAL, "quokka ledger rule%02d" % i)
    _seed_card(conn, ["p0", "p1", "p2"])
    for i in range(3):
        _add(conn, "g-topic%d" % i, GLOBAL,
             "quokka ledger topic note number %d" % i, tags="quokka-topic")
    beliefs.refresh_belief_heads(
        conn, topic_ids=["g-topic0", "g-topic1", "g-topic2"], now=NOW)
    conn.execute("INSERT INTO memory_link VALUES ('p0', 'g19', 'related',"
                 " 0.9, ?)", (NOW,))


@contextlib.contextmanager
def _hub(seed):
    data = Path(tempfile.mkdtemp(prefix="hub-", dir=_SCRATCH))
    with fake_mcp_hub.fake_hub(data, TOKEN) as hub:
        subprocess.run([sys.executable, str(STORE_PY), "init"], check=True,
                       capture_output=True, timeout=120)
        with contextlib.closing(sqlite3.connect(hub.store)) as conn:
            conn.row_factory = sqlite3.Row
            seed(conn)
            conn.commit()
        yield hub


def _ask(hub, **args):
    """One recall over the real client; a hub refusal raises."""
    return hub.http()._run_tool("recall", {"query": QUERY, **args})


def _ids(answer):
    return [row["id"] for row in answer["results"]]


def _global_ids(answer):
    return [row["id"] for row in answer["results"]
            if row["namespace"] == GLOBAL]


def _counted(hub):
    with contextlib.closing(sqlite3.connect(hub.store)) as conn:
        return {row[0] for row in conn.execute(
            "SELECT id FROM memory WHERE retrieval_count > 0")}


def _argv(hub, tools=None, **args):
    """(store argv or None, answer) of one recall with a store stand-in."""
    seen = []

    async def spy(argv, **_kwargs):
        seen.append(list(argv))
        return {"ok": True, "returncode": 0, "stdout": '{"results": []}',
                "stderr": ""}

    call = tools["recall"] if tools else (
        lambda **kwargs: hub.call("recall", **kwargs))
    with mock.patch.object(hub.module, "_run_store_async", spy):
        answer = asyncio.run(call(query=QUERY, **args))
    return (seen[0] if seen else None), answer


class _Argv(Exception):
    pass


def _preview(hub, **args):
    """One page of the store for the argv that ``recall_preview`` builds.

    The hub measures a page with the real MCP SDK, which is absent here.
    """
    async def stop(argv, **_kwargs):
        raise _Argv(argv)

    with mock.patch.object(hub.module, "_run_store_async", stop):
        try:
            answer = asyncio.run(hub.call("recall_preview", query=QUERY, **args))
        except _Argv as seen:
            argv = seen.args[0]
        else:
            raise AssertionError(answer)
    done = subprocess.run([sys.executable, str(STORE_PY), *argv], text=True,
                          capture_output=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout)


def _nothing(_conn):
    pass


def test_without_the_argument_the_store_call_is_unchanged():
    with _hub(_nothing) as hub:
        head = ["recall", *hub.module._query_args(QUERY), "--include-global",
                "--limit", "5", "--global-limit", "3", "--json"]
        for args, tail in (
                ({}, ["--legacy-unscoped"]),
                ({"namespace": "*"}, ["--legacy-unscoped"]),
                ({"namespace": PROJECT}, ["--namespace", PROJECT]),
                ({"namespace": GLOBAL}, ["--namespace", GLOBAL])):
            assert _argv(hub, **args)[0] == head + tail, args


def test_zero_selects_no_card_and_the_project_rows_stay():
    def seed(conn):
        _seed_projects(conn)
        _seed_card(conn, ["p0", "p1", "p2"])

    with _hub(seed) as hub:
        plain = _ids(_ask(hub, namespace=PROJECT))
        assert plain == ["g-card"], "the card hides its rows: %s" % plain
        for namespace in (PROJECT, "*"):
            answer = _ask(hub, namespace=namespace, global_limit=0)
            assert sorted(_ids(answer)) == ["p0", "p1", "p2"], (
                namespace, _ids(answer))


def test_project_search_takes_the_limit_in_both_directions():
    with _hub(_seed_crowd) as hub:
        for cap in (1, 5):
            answer = _ask(hub, namespace=PROJECT, global_limit=cap)
            assert len(_global_ids(answer)) == cap, _ids(answer)


def test_all_namespaces_with_zero_equals_a_project_search():
    with _hub(_seed_crowd) as hub:
        plain = _ask(hub, namespace="*", limit=1)
        assert _global_ids(plain), "the global rows must rank first here"
        for limit in (1, 3):
            want = _ask(hub, namespace=PROJECT, limit=limit, global_limit=0)
            assert len(want["results"]) == limit, _ids(want)
            for args in ({"namespace": "*"}, {}):
                got = _ask(hub, limit=limit, global_limit=0, **args)
                assert _ids(got) == _ids(want), (_ids(got), _ids(want))
                # No card, linked row or belief head of user:global either.
                assert GLOBAL not in json.dumps(got["results"])


def test_all_namespaces_bounds_the_global_rows_inside_the_limit():
    def seed(conn):
        _seed_projects(conn)
        for i in range(20):
            _add(conn, "g%02d" % i, GLOBAL, "quokka ledger rule%02d" % i)

    with _hub(seed) as hub:
        plain = _ids(_ask(hub, namespace="*", limit=5))
        assert plain[0][0] == "g" and "p0" not in plain, plain
        for cap in (1, 2, 4):
            answer = _ask(hub, namespace="*", limit=5, global_limit=cap)
            # The best global rows stay, and project rows fill the rest.
            assert _global_ids(answer) == plain[:cap], (cap, _ids(answer))
            assert len(answer["results"]) == cap + min(3, 5 - cap), (
                cap, _ids(answer))
        assert _counted(hub) <= {*plain, "p0", "p1", "p2"}


def test_a_bounded_list_keeps_the_order_of_one_scale():
    def seed(conn):
        _seed_projects(conn)
        for i in range(20):
            _add(conn, "g%02d" % i, GLOBAL, "quokka ledger rule%02d" % i)

    with _hub(seed) as hub:
        plain = _ids(_ask(hub, namespace="*", limit=5))
        assert all(mid[0] == "g" for mid in plain), plain
        answer = _ids(_ask(hub, namespace="*", limit=5, global_limit=2))
        # The project rows match worse, so they follow the global rows.
        assert answer[:2] == plain[:2] and len(answer) == 5, answer

    def seed_strong(conn):
        seed(conn)
        _add(conn, "p-top", PROJECT, "quokka ledger")

    with _hub(seed_strong) as hub:
        plain = _ids(_ask(hub, namespace="*", limit=5))
        assert plain[0] == "p-top" and plain[2][0] == "g", plain
        answer = _ids(_ask(hub, namespace="*", limit=5, global_limit=1))
        assert answer[:2] == plain[:2] and len(answer) == 5, answer


def test_a_larger_bound_does_not_narrow_the_search_of_the_others():
    def seed(conn):
        for i in range(20):
            _add(conn, "g%02d" % i, GLOBAL, "quokka ledger rule%02d" % i)
        # The best project row is not among the first text matches.
        for i in range(8):
            _add(conn, "p%d" % i, PROJECT, "quokka ledger draft note%d" % i,
                 confidence=0.3)
        _add(conn, "p-best", PROJECT, "quokka ledger closes every friday",
             confidence=1.0)

    with _hub(seed) as hub:
        for cap in (0, 1, 4):
            answer = _ask(hub, namespace="*", limit=5, global_limit=cap)
            others = [mid for mid in _ids(answer) if mid[0] == "p"]
            assert len(others) == 5 - cap, (cap, _ids(answer))
            assert others[0] == "p-best", (cap, _ids(answer))


def test_a_preview_bounds_its_candidates():
    def seed(conn):
        _seed_projects(conn)
        for i in range(20):
            _add(conn, "g%02d" % i, GLOBAL, "quokka ledger rule%02d" % i)

    with _hub(seed) as hub:
        for namespace in (PROJECT, "*"):
            for cap in (0, 2):
                pages, cursor = [], None
                while not pages or cursor:
                    page = _preview(hub, namespace=namespace, global_limit=cap,
                                    max_total_rows=2, cursor=cursor)
                    pages.append(_ids(page))
                    cursor = page["next_cursor"]
                    assert len(pages) <= 3, pages
                # The bound is for all pages together, not for each page.
                assert sorted(sum(pages, []))[-3:] == ["p0", "p1", "p2"], pages
                assert sum(map(len, pages)) == 3 + cap, (namespace, cap, pages)
        assert _counted(hub) == set()


def test_an_older_store_gives_a_clear_error():
    async def old_store(argv, **_kwargs):
        return {"ok": False, "returncode": 2, "stdout": "",
                "stderr": "usage: store.py [-h]\nstore.py: error: "
                          "unrecognized arguments: " + " ".join(argv[-2:])}

    with _hub(_nothing) as hub, mock.patch.object(
            hub.module, "_run_store_async", old_store):
        answer = asyncio.run(hub.call(
            "recall", query=QUERY, namespace="*", global_limit=0))
    assert set(answer) == {"error"}, answer
    assert "ZMEM_HOME predates this server" in answer["error"], answer


def test_a_bound_that_is_not_reached_does_not_change_the_ranking():
    with _hub(_seed_crowd) as hub:
        for limit in (1, 2, 4):
            plain = _ids(_ask(hub, namespace="*", limit=limit))
            answer = _ids(_ask(hub, namespace="*", limit=limit,
                               global_limit=50))
            # Only linked rows and belief heads of user:global are left out.
            assert answer == plain[:len(answer)], (limit, answer, plain)
            assert "g19" not in answer and len(answer) == limit, answer


def test_a_card_below_the_limit_hides_no_project_row():
    def seed(conn):
        _add(conn, "p0", PROJECT, "quokka ledger")
        _seed_card(conn, ["p0"])
        conn.execute("UPDATE memory SET confidence=0.4 WHERE id='g-card'")

    with _hub(seed) as hub:
        answer = _ask(hub, namespace="*", limit=1, global_limit=1)
        assert _ids(answer) == ["p0"], _ids(answer)


def test_a_store_with_global_rows_only_stays_empty_at_zero():
    def seed(conn):
        _add(conn, "g0", GLOBAL, "quokka ledger rule")
        _add(conn, "g1", GLOBAL, "quokka ledger rule two")

    with _hub(seed) as hub:
        assert _ids(_ask(hub, namespace="*", global_limit=0)) == []
        assert _counted(hub) == set()


def test_only_returned_rows_are_counted():
    with _hub(_seed_crowd) as hub:
        answer = _ask(hub, namespace="*", limit=2, global_limit=0)
        assert len(answer["results"]) == 2, _ids(answer)
        assert _counted(hub) == set(_ids(answer)), _counted(hub)


def test_a_row_that_a_belief_head_replaces_is_not_counted():
    def seed(conn):
        for i in range(3):
            _add(conn, "p%d" % i, PROJECT,
                 "quokka ledger topic note number %d" % i, tags="quokka-topic")
        _add(conn, "p9", PROJECT, "quokka ledger totals close every friday")
        beliefs.refresh_belief_heads(
            conn, topic_ids=["p0", "p1", "p2"], now=NOW)

    with _hub(seed) as hub:
        answer = _ask(hub, namespace="*", global_limit=0)
        ids = _ids(answer)
        assert "p9" in ids and "p0" not in ids, ids
        assert [r for r in answer["results"] if r["type"] == "belief_head"]
        assert _counted(hub) == {"p9"}, _counted(hub)


def test_bad_values_are_refused():
    with _hub(_nothing) as hub:
        for bad in (-1, 51, True, "2", 1.5):
            for namespace in (PROJECT, "*"):
                argv, answer = _argv(hub, namespace=namespace,
                                     global_limit=bad)
                assert argv is None, "the store ran for %r" % (bad,)
                # The words that prefetch uses for ``limit``.
                want = ("global_limit must be between 0 and 50"
                        if bad in (-1, 51) else
                        "global_limit must be an integer between 0 and 50")
                assert answer == {"error": want}, answer


def test_a_scoped_token_gets_no_wider_view():
    with _hub(_nothing) as hub:
        token_file = hub.store.parent / "token.json"
        token_file.write_text(json.dumps(
            {"token": TOKEN, "namespaces": [PROJECT]}), encoding="utf-8")
        env = {"ZMEM_MCP_TOKEN": "", "ZMEM_MCP_TOKEN_FILE": str(token_file)}
        with mock.patch.dict(os.environ, env):
            tools = hub.module.build_server(
                host="127.0.0.1", port=0, use_tls=False).tools
            argv, _ = _argv(hub, tools, namespace=PROJECT, global_limit=50)
            assert "--include-global" not in argv, argv
            for args in ({"namespace": "*"}, {}, {"namespace": GLOBAL}):
                argv, answer = _argv(hub, tools, global_limit=50, **args)
                assert argv is None, args
                assert answer["error"] == "namespace_not_allowed", answer


def test_the_store_flag_needs_an_all_namespace_search():
    with _hub(_seed_crowd) as hub:
        def run(*args):
            return subprocess.run(
                [sys.executable, str(STORE_PY), "recall", "--query", QUERY,
                 "--unscoped-global-limit", "0", *args], text=True,
                capture_output=True, encoding="utf-8", timeout=120)

        for args in ((), ("--legacy-unscoped", "--namespace", PROJECT),
                     ("--legacy-unscoped", "--for-injection"),
                     ("--legacy-unscoped", "--explain")):
            done = run(*args)
            assert done.returncode == 2, (args, done.stdout, done.stderr)
            assert "--unscoped-global-limit requires" in done.stderr
        page = run("--legacy-unscoped", "--json", "--max-response-bytes",
                   "65536")
        assert page.returncode == 0, page.stdout + page.stderr
        rows = json.loads(page.stdout)["results"]
        assert sorted(row["id"] for row in rows) == ["p0", "p1", "p2"], rows


@contextlib.contextmanager
def _bridge():
    """``_recall_remote`` against the hub, without its short time limit."""
    def ask(**args):
        return opencode_bridge._recall_remote(**{
            "query": QUERY, "namespace": "*", "limit": 5, "global_limit": None,
            "budget_tokens": 6000, **args})

    with mock.patch.dict(os.environ, {"ZMEM_MCP_URL": "http://hub.invalid"}), \
            mock.patch.object(transport, "resolve_deadline_s",
                              lambda env=None: 90.0):
        yield ask


def test_the_opencode_bridge_uses_the_limit_of_the_hub():
    with _hub(_seed_crowd) as hub, _bridge() as ask:
        for namespace in (PROJECT, "*"):
            out = ask(namespace=namespace, limit=2, global_limit=0)
            assert out["reason"] == "ok", out
            assert set(_ids(out)) <= {"p0", "p1", "p2"}, _ids(out)
            assert out["count"] == 2
            for key in ("message", "global_rows_removed"):
                assert key not in out, out
            assert _counted(hub) == set(_ids(out)), _counted(hub)
        many = ask(namespace=PROJECT, global_limit=6)
        assert len(_global_ids(many)) == 6, _ids(many)
        assert "global_limit_applied" not in many


def test_two_withheld_versions_of_a_kept_row_are_both_returned():
    def seed(conn):
        _add(conn, "p0", PROJECT, "quokka ledger", update_of="p0-a")
        _add(conn, "p0-a", PROJECT, SHAPED + " a", superseded_at=NOW,
             update_of="p0-b")
        _add(conn, "p0-b", PROJECT, SHAPED + " b", superseded_at=NOW)
        _add(conn, "p1", PROJECT, "a ledger note that names no animal at all")

    with _hub(seed), _bridge() as ask:
        out = ask(query="what changed about quokka ledger", limit=1,
                  global_limit=0)
        assert _ids(out) == ["p0", "p0-a", "p0-b"], _ids(out)
        for row in out["results"][1:]:
            assert row["withheld_for_secret"] and row["unfold_hop"], row
        assert "message" not in out, out


def test_the_client_probes_the_recall_schema_before_the_call():
    calls = []

    async def handler(_token, tool, arguments):
        calls.append((tool, "global_limit" in arguments))
        return {"results": []}

    async def ask(**args):
        call = transport._load_mcp_call()
        return await call("http://hub.invalid", TOKEN, "recall",
                          {"query": QUERY, "limit": 5, **args})

    for offered, works in (({"recall": ("query", "limit")}, False),
                           ({"prefetch": ("global_limit",)}, False),
                           ({"recall": ("query", "global_limit")}, True)):
        handler.offered = lambda tools=offered: tools
        with fake_mcp_hub.fake_client(handler):
            calls.clear()
            asyncio.run(ask())
            assert calls == [("recall", False)], "a plain call needs no probe"
            calls.clear()
            try:
                asyncio.run(ask(global_limit=0))
            except RuntimeError as exc:
                assert getattr(exc, "prefetch_bounds_unsupported", False), exc
                assert not works and not calls, (offered, calls)
            else:
                assert works and calls == [("recall", True)], (offered, calls)


def _main():
    checks = [(name, check) for name, check in list(globals().items())
              if name.startswith("test_") and callable(check)]
    failed = 0
    for name, check in checks:
        try:
            check()
            print("PASS", name, flush=True)
        except Exception:  # noqa: BLE001 - report every case
            failed += 1
            print("FAIL", name, flush=True)
            traceback.print_exc()
    print("Ran %d tests, %d failed" % (len(checks), failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())
