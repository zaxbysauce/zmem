"""Issue #618: the OpenCode plugin loads, and a user turn has one memory text.

tests/_product_opencode_host.mjs plays OpenCode 1.18.3: it loads the shipped
package and runs the hooks in the order of the host. The plugin, the bridge,
the transport, the selector and the delivery ledger are the real ones. The MCP
wire call and the two host packages are stand-ins, so this is no proof of a run
in a real OpenCode or over a network. A cancel after the hub selected the rows
is not covered: the hub counts them as delivered.

Run: python tests/test_product_opencode.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
os.environ["ZMEM_STORE"] = os.path.join(  # never opened, for the guard only
    tempfile.gettempdir(), "zmem-618-guard", "store.sqlite")
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "skills" / "memory" / "scripts")]
import _store_guard  # noqa: E402,F401

HOST = ROOT / "tests" / "_product_opencode_host.mjs"
NOTICE = "postgres-reservation-required"


def run(scenario: str) -> dict:
    """One scenario in a new node process with an empty home folder."""
    node = shutil.which("node")
    assert node, "node is required: this file tests a node plugin"
    with tempfile.TemporaryDirectory(
            prefix="zmem-618-", ignore_cleanup_errors=True) as home:
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("ZMEM_", "A12_"))}
        env.update(HOME=home, USERPROFILE=home, TMPDIR=home, TEMP=home,
                   TMP=home, ZMEM_PYTHON=sys.executable)
        done = subprocess.run(
            [node, str(HOST), scenario], env=env, cwd=home, timeout=280,
            capture_output=True, text=True, encoding="utf-8", errors="replace")
    lines = [line[len("RESULT "):] for line in done.stdout.splitlines()
             if line.startswith("RESULT ")]
    assert done.returncode == 0 and len(lines) == 1, (
        f"scenario {scenario}: exit {done.returncode}\n"
        + done.stdout[-800:] + done.stderr[-2000:])
    return json.loads(lines[0])


def only(system: list, *markers: str) -> str:
    """The one memory block of a request, with these markers and no others."""
    assert len(system) == 1, f"expected one memory block, got {system!r}"
    text = system[0]
    assert text.startswith("<<<ZMEM_UNTRUSTED_FENCE:"), text[:80]
    assert text.count("<<<END_ZMEM_UNTRUSTED_FENCE:") == 1, text
    found = {word for word in text.replace("\n", " ").split(" ")
             if word.startswith("MARKER-")}
    assert found == set(markers), f"expected {markers}, got {found}"
    assert len(text) // 4 <= 1500, "the block is larger than its token budget"
    return text


def test_load() -> None:
    version = json.loads((ROOT / "opencode-plugin" / "package.json").read_text(
        encoding="utf-8"))["version"]
    for _restart in range(2):
        out = run("load")
        for spec in ("folder", "file"):
            loaded = out[spec]
            assert "error" not in loaded, f"{spec}: {loaded}"
            assert loaded["plugins"] == 1, loaded
            assert {"experimental.chat.system.transform", "chat.message",
                    "experimental.chat.messages.transform", "tool",
                    "dispose"} <= set(loaded["hooks"]), loaded
        only(out["first"], "MARKER-LOAD")
    # Control: without the entry the loader refuses the module.
    assert "Plugin export is not a function" in out["direct"], out["direct"]
    messages = [log["message"] for log in out["logs"]]
    line = "ZMem %s loaded, configured transport: %s (store.py doctor checks it)"
    assert messages[-1] == line % (version, "local"), messages
    assert line % (version, "mcp") in messages, messages

    import doctor

    clean = {key: value for key, value in os.environ.items()
             if not key.startswith("ZMEM_")}
    for extra, transport in (
            ({}, "local"),
            ({"ZMEM_MCP_URL": "http://fake-hub.invalid/mcp"}, "mcp"),
            ({"ZMEM_REMOTE_URL": "http://fake-hub.invalid/mcp"}, "mcp"),
            ({"ZMEM_HERMES_MODE": "other"}, "unavailable")):
        with mock.patch.dict(os.environ, {**clean, **extra}, clear=True):
            check = doctor._check_opencode_adapter(
                ROOT, host_binary="zmem-618-no-such-program")
        assert check["status"] == "not_applicable", check
        assert check["details"]["opencode"]["version"] == version, check
        assert check["details"]["opencode"]["transport"] == transport, check
        assert version in check["summary"] and transport in check["summary"]
        with mock.patch.dict(os.environ, {**clean, **extra}, clear=True):
            check = doctor._check_opencode_adapter(
                ROOT, host_binary=sys.executable)
        assert check["status"] == "pass", check
        assert version in check["summary"] and transport in check["summary"]


def check_turn(out: dict, hub: bool) -> None:
    text = only(out["step1"], "MARKER-ONE")
    for request in ("step2", "providerRetry", "lateTitle", "afterCompaction"):
        assert out[request] == [text], f"{request}: {out[request]!r}"
    assert out["earlyTitle"] == [], "a title before the first step has memory"
    assert out["compaction"]["system"] == out["compaction"]["retry"] == []
    assert out["prompt2"] == out["prompt2Again"]
    if not hub:  # local mode has no delivery ledger: each turn repeats rows
        only(out["compaction"]["context"], "MARKER-ONE", "MARKER-TWO")
        only(out["prompt2"], "MARKER-ONE", "MARKER-TWO")
        assert out["callsEnd"] == 0
        return
    only(out["compaction"]["context"], "MARKER-TWO")
    only(out["prompt2"], "MARKER-TWO")
    assert out["callsAfterTitle"] == 0, "the title request took the rows"
    assert out["calls"] == 1, "one turn asks the hub once"
    assert out["credit1"] == [out["one"]]
    assert out["compactionCall"]["arguments"]["moment"] == "precompact"
    assert out["compactionCall"]["arguments"]["reserve"] is True
    assert out["credit2"] == [out["one"]], "the compaction took credit"
    assert out["callsBeforePrompt2"] == 2
    assert out["callsEnd"] == 3, "a new prompt asks the hub once"
    assert sorted(out["credit3"]) == sorted([out["one"], out["two"]])


def test_context() -> None:
    check_turn(run("turn"), hub=True)
    check_turn(run("local"), hub=False)

    out = run("failure")
    assert out["down"] == []
    text = only(out["back"], "MARKER-ONE")
    assert out["again"] == [text]
    assert out["shortCalls"] == 2
    assert out["dead"] == [[]] * 5
    assert out["deadCalls"] == 2, "a dead hub delays a turn two times at most"
    only(out["nextPrompt"], "MARKER-ONE")

    out = run("refusal")
    assert out["steps"][0] == [], "the early title request has the notice"
    for step in out["steps"][1:]:
        assert len(step) == 1 and NOTICE in step[0], step
    assert out["toasts"] == 1 and out["calls"] == 2, out

    out = run("otherHosts")
    assert out["noStep"][0] == []
    text = only(out["noStep"][1], "MARKER-ONE")
    assert out["noStep"][2] == [text] and out["noStepCalls"] == 1, out
    text = only(out["noPrompt"][0], "MARKER-ONE")
    assert out["noPrompt"][1] == [text]
    only(out["neither"], "MARKER-ONE")
    assert out["nameless"] == []


def test_lifetime() -> None:
    out = run("sessions")
    alpha = only(out["a1"], "MARKER-ALPHA")
    beta = only(out["b1"], "MARKER-BETA")
    assert out["a2"] == [alpha] and out["b2"] == out["b3"] == [beta]
    assert out["calls"] == ["s-a", "s-b"]
    assert out["lateTitle"] == [] and out["callsAfterTitle"] == 2
    only(out["a3"], "MARKER-BETA")  # the purged row ends with its turn

    out = run("replaced")
    first = only(out["first"], "MARKER-ONE")
    assert out["stepOfFirst"] == out["beforeStored"] == [first], out
    assert out["afterContinue"] == [first], "a message of OpenCode is no prompt"
    second = only(out["second"], "MARKER-TWO")
    assert out["secondAgain"] == [second], "a late idle event ended the turn"
    assert out["calls"] == 2
    only(out["third"], "MARKER-THREE")

    out = run("competing")
    assert out["first"] == [], out
    text = only(out["second"], "MARKER-ONE")
    assert out["again"] == [text]
    assert out["calls"] == 2 and out["credit"] == [out["one"]], out

    out = run("evicted")
    assert out["memory"] == [] and out["credit"] == [], out
    assert out["releasedMs"] < 3000, "the call of a removed session goes on"

    out = run("cancelled")
    assert out["cancelled"] == []
    assert out["releasedMs"] < 3000, "the cancelled call was not released"
    assert out["creditAfterCancel"] == []
    text = only(out["retry"], "MARKER-ONE")
    assert out["retryAgain"] == [text]
    assert out["credit"] == [out["one"]]

    out = run("reservation")
    only(out["context"], "MARKER-ONE")
    assert out["held"] == 1, "the compaction made no reservation"
    assert out["ack"]["expired"] is True and not out["ack"].get("committed"), out
    assert out["credit"] == []
    only(out["step"], "MARKER-ONE")
    assert out["creditAfterStep"] == [out["one"]]

    out = run("removed")
    only(out["before"], "MARKER-ONE")
    assert out["deleted"] == []
    only(out["live"], "MARKER-ONE")
    assert out["disposed"] == [[], []] and out["disposedCompaction"] == []
    assert out["callsAfter"] == out["calls"] == 2, "a call after dispose"

    out = run("disposing")
    for request in ("compaction", "noPrompt"):
        assert out[request]["memory"] == [], f"{request}: memory after dispose"
        assert out[request]["releasedMs"] < 3000, f"{request}: not released"

    out = run("bounded")
    assert out["inside"] == 1, "a running turn lost its text inside the limit"
    assert out["outside"] == 2, "the number of held sessions has no limit"
    assert out["evictedTitle"] == [] and out["callsAfterTitle"] == 2, out


if __name__ == "__main__":
    TESTS = [test_load, test_context, test_lifetime]
    failed = 0
    for test in TESTS:
        try:
            test()
            print(f"PASS {test.__name__}", flush=True)
        except AssertionError:
            failed += 1
            print(f"FAIL {test.__name__}: {traceback.format_exc()}", flush=True)
    print(f"Ran {len(TESTS)} tests, {failed} failed")
    sys.exit(1 if failed else 0)
