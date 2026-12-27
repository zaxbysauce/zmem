"""Issue #718: the DeepSeek plugin's turn-stopping handler runs auto-retain.

Drives the real deepseek-plugin/index.mjs under node. Only the pinned
``@deepseek-ai/dsh-llm`` package is stubbed (the plugin is copied beside the
stub), so the handler, launcher, retention driver and store CLI are real.
"""
from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STORE_PY = REPO_ROOT / "skills" / "memory" / "scripts" / "store.py"
CORRECTION = "Remember: use staged deploys"
PROJECT_NS = "project:github.com/example/a12-wiring"
NODE = shutil.which("node")

_DRIVER = """
import path from "node:path";
import { pathToFileURL } from "node:url";
let raw = ""; process.stdin.setEncoding("utf8");
for await (const c of process.stdin) raw += c;
const spec = JSON.parse(raw);
const { plugin } = await import(pathToFileURL(
  path.join(spec.plugin, "index.mjs")).href);
const handlers = {};
plugin({ on: (name, fn) => { handlers[name] = fn; } });
const events = spec.events;
const session = spec.mode === "fallback"
  ? { header: { parentSession: "p" }, inheritedEventCount: spec.inherited,
      snapshotEvents: (from = 0) => events.slice(from) }
  : { header: {}, snapshotEvents: () => events,
      ownEvents: () => events.slice(spec.inherited) };
if (spec.failure) {
  handlers["tools/result"]({ agent: { id: "s-wiring" } },
    { isError: true, error: { message: spec.failure } });
}
const abort = new AbortController();
if (spec.abort) abort.abort();
// "broken" is a host whose Session has none of the read methods.
for (let turn = 1; turn <= spec.turns; turn++) {
  await handlers["agent/turn-stopping"]({
    agent: { id: "s-wiring", session: spec.mode === "broken" ? {} : session },
    turn, signal: abort.signal });
}
process.exit(0);
"""


def _event(seq, text):
    return {"type": "user/message", "seq": seq, "time": 1792852455208 + seq,
            "data": {"source": {"kind": "user"},
                     "content": [{"type": "text", "text": text}]}}


def _scratch():
    scratch = Path(tempfile.mkdtemp(prefix="zmem-a12-wiring-"))
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)
    plugin = scratch / "plugin"
    plugin.mkdir()
    for module in (REPO_ROOT / "deepseek-plugin").glob("*.[cm]js"):
        shutil.copy(module, plugin / module.name)
    stub = scratch / "node_modules" / "@deepseek-ai" / "dsh-llm"
    stub.mkdir(parents=True)
    (stub / "package.json").write_text(json.dumps({
        "name": "@deepseek-ai/dsh-llm", "type": "module",
        "exports": "./index.mjs"}), encoding="utf-8")
    (stub / "index.mjs").write_text(
        "export const createUserMessage = (m) => m;\n", encoding="utf-8")
    project = scratch / "project"
    project.mkdir()
    for args in (["init", "-q"], ["remote", "add", "origin",
                                  "https://github.com/example/a12-wiring.git"]):
        subprocess.run(["git", "-C", str(project)] + args, check=True,
                       capture_output=True, timeout=30,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                       stdin=subprocess.DEVNULL)
    return scratch


def _env(scratch, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("ZMEM_", "CLAUDE_PLUGIN", "ZCODE_PLUGIN"))}
    data = scratch / "data"
    data.mkdir(exist_ok=True)
    env.update(
        ZMEM_DATA=str(data), ZMEM_STORE=str(data / "store.sqlite"),
        ZMEM_MODELS_DIR=str(scratch / "no-models"),
        ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_AUTO_RETAIN="1",
        ZMEM_ROOT=str(REPO_ROOT),
        ZMEM_DEEPSEEK_STATE=str(scratch / "state.json"))
    env.update(extra)
    return env


def _node(script, env, stdin=""):
    return subprocess.run(
        [NODE, "--input-type=module", "-e", script], input=stdin,
        capture_output=True, text=True, encoding="utf-8", env=env,
        timeout=60, check=False)


def _stop_turn(scratch, env, events, *, inherited=0, mode="own", abort=False,
               failure="", turns=1):
    result = _node(_DRIVER, env, json.dumps({
        "plugin": str(scratch / "plugin"), "events": events,
        "inherited": inherited, "mode": mode, "abort": abort,
        "failure": failure, "turns": turns}))
    assert result.returncode == 0, result.stderr
    return result


def _queued(env, namespace):
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), "queue-list",
         "--namespace", namespace, "--json"],
        capture_output=True, text=True, encoding="utf-8", env=env,
        timeout=60, check=True)
    return [i["message"] for i in json.loads(result.stdout)["items"]]


def _skip():
    if NODE is None:
        print("SKIP: node is absent")
    return NODE is None


def test_project_cwd_decides_the_namespace():
    if _skip():
        return
    scratch = _scratch()
    env = _env(scratch, ZMEM_CWD=str(scratch / "project"))
    _stop_turn(scratch, env, [_event(1, CORRECTION)])
    assert _queued(env, PROJECT_NS) == [CORRECTION]
    assert _queued(env, "user:global") == []


def test_explicit_namespace_wins():
    if _skip():
        return
    scratch = _scratch()
    env = _env(scratch, ZMEM_NAMESPACE="project:explicit",
               ZMEM_CWD=str(scratch / "project"))
    _stop_turn(scratch, env, [_event(1, CORRECTION)])
    assert _queued(env, "project:explicit") == [CORRECTION]


def test_unresolved_namespace_skips_with_a_reason():
    if _skip():
        return
    scratch = _scratch()
    env = _env(scratch)
    _stop_turn(scratch, env, [_event(1, CORRECTION)])
    assert _queued(env, "user:global") == []
    state = json.loads((scratch / "state.json").read_text(encoding="utf-8"))
    assert state["lastRetainResult"]["reason"] == "namespace_unresolved", state
    assert list((scratch / "data").glob("queue/*.json")) == []


def test_oversized_record_is_counted_not_called_unreadable():
    if _skip():
        return
    scratch = _scratch()
    env = _env(scratch, ZMEM_NAMESPACE="project:big")
    _stop_turn(scratch, env,
               [_event(1, "Remember: " + "x" * (2 * 1024 * 1024))])
    state = json.loads((scratch / "state.json").read_text(encoding="utf-8"))
    result = state["lastRetainResult"]
    assert result["reason"] == "records_too_large", result
    assert result["dropped"] == 1, result


def _driver(scratch, env, namespace, cwd=""):
    """The retention driver with one DeepSeek correction on stdin."""
    result = subprocess.run(
        [sys.executable, "-X", "utf8",
         str(REPO_ROOT / "hooks" / "lib" / "zmem-retain-process.py"),
         "--host", "deepseek", "--session", "s", "--namespace", namespace,
         "--cwd", cwd, "--transcript", "-"],
        input=json.dumps({"messages": [_event(1, CORRECTION)]}),
        capture_output=True, text=True, encoding="utf-8", env=env,
        timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_driver_trims_the_namespace():
    scratch = _scratch()
    env = _env(scratch)
    assert _driver(scratch, env, "  project:padded ")["count"] == 1
    assert _queued(env, "project:padded") == [CORRECTION]


def test_driver_refuses_user_global_when_git_fails():
    scratch = _scratch()
    no_git = scratch / "empty-path"
    no_git.mkdir()
    env = _env(scratch)
    result = _driver(scratch, dict(env, PATH=str(no_git)), "",
                     str(scratch / "project"))
    assert result["reason"] == "namespace_unresolved", result
    assert _queued(env, "user:global") == []


def test_nudge_reflect_does_not_retain_again():
    if _skip():
        return
    scratch = _scratch()
    transcript = scratch / "transcript.jsonl"
    transcript.write_text(json.dumps(_event(9, CORRECTION)) + "\n",
                          encoding="utf-8")
    env = _env(scratch, ZMEM_NAMESPACE="project:nudge",
               ZMEM_TRANSCRIPT=str(transcript))
    _stop_turn(scratch, env, [],
               failure="connection refused while running the probe")
    state = json.loads((scratch / "state.json").read_text(encoding="utf-8"))
    assert state["reflectHookRan"] is True, state
    queued = _queued(env, "project:nudge")
    assert queued and CORRECTION not in queued, queued


def test_broken_session_api_is_reported_once():
    if _skip():
        return
    scratch = _scratch()
    result = _stop_turn(scratch, _env(scratch), [_event(1, CORRECTION)],
                        mode="broken", turns=2)
    state = json.loads((scratch / "state.json").read_text(encoding="utf-8"))
    assert state["lastRetainResult"] == {
        "ok": False, "count": 0, "reason": "retain_error:TypeError"}, state
    assert result.stderr.count("[zmem] auto-retain failed") == 1, result.stderr
    assert CORRECTION not in result.stderr, result.stderr


def test_driver_without_a_result_is_reported():
    if _skip():
        return
    scratch = _scratch()
    empty = scratch / "empty-path"
    empty.mkdir()
    env = dict(_env(scratch), PATH=str(empty))  # the driver cannot start
    result = _stop_turn(scratch, env, [_event(1, CORRECTION)])
    state = json.loads((scratch / "state.json").read_text(encoding="utf-8"))
    assert state["lastRetainResult"] == {
        "ok": False, "count": 0, "reason": "retain_error:no_result"}, state
    assert result.stderr.count("[zmem] auto-retain failed") == 1, result.stderr


def test_records_past_the_newest_are_counted():
    if _skip():
        return
    scratch = _scratch()
    env = _env(scratch, ZMEM_NAMESPACE="project:many")
    _stop_turn(scratch, env,
               [_event(n, "plain note %d" % n) for n in range(1, 206)])
    state = json.loads((scratch / "state.json").read_text(encoding="utf-8"))
    assert state["lastRetainResult"]["trimmed"] == 5, state


def _bash():
    """A working bash by full path. Windows resolves a bare "bash" to the
    System32 WSL stub first, so that one is never used."""
    for cand in (os.environ.get("ZMEM_TEST_BASH"), shutil.which("bash"),
                 r"C:\Program Files\Git\usr\bin\bash.exe",
                 r"C:\Program Files\Git\bin\bash.exe"):
        if cand and "system32" not in cand.lower() and os.path.isfile(cand):
            return cand
    return None


def test_capture_hook_trims_the_namespace():
    bash = _bash()
    if bash is None:
        print("SKIP: bash is absent")
        return
    scratch = _scratch()
    env = _env(scratch, ZMEM_NAMESPACE="  project:hook ",
               ZMEM_ROOT=str(REPO_ROOT), ZMEM_SESSION="s")
    result = subprocess.run(
        [bash, str(REPO_ROOT / "hooks" / "zmem-capture-correction.sh")],
        input=json.dumps({"prompt": CORRECTION}), capture_output=True,
        text=True, encoding="utf-8", env=env, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert _queued(env, "project:hook") == [CORRECTION], result.stdout


def test_fork_offers_only_its_own_events():
    if _skip():
        return
    events = [_event(1, "Remember: the parent rule"), _event(2, CORRECTION)]
    for mode in ("own", "fallback"):
        scratch = _scratch()
        env = _env(scratch, ZMEM_NAMESPACE="project:fork")
        _stop_turn(scratch, env, events, inherited=1, mode=mode)
        assert _queued(env, "project:fork") == [CORRECTION], mode


def test_gates_and_cancel_queue_nothing():
    if _skip():
        return
    for extra, abort in (({"ZMEM_CAPTURE": " 0 "}, False),
                         ({"ZMEM_REFLECT": "0"}, False),
                         ({"ZMEM_AUTO_RETAIN": "0"}, False),
                         ({}, True)):
        scratch = _scratch()
        env = _env(scratch, ZMEM_NAMESPACE="project:gated", **extra)
        _stop_turn(scratch, env, [_event(1, CORRECTION)], abort=abort)
        assert list((scratch / "data").glob("queue/*.json")) == [], (
            extra, abort)


def _module_script(name, body):
    url = (REPO_ROOT / "deepseek-plugin" / name).as_uri()
    return "const m = await import(%s);\n%s" % (json.dumps(url), body)


def test_child_that_ignores_stdin_does_not_crash_the_host():
    if _skip():
        return
    script = _module_script("launcher.mjs", (
        "for (let i = 0; i < 3; i++) await m.run([%s, '-c', 'pass'], "
        "{ stdin: 'x'.repeat(8 << 20) });\n"
        "await new Promise((r) => setTimeout(r, 500));\n"
        "process.stdout.write('alive');") % json.dumps(sys.executable))
    result = _node(script, _env(_scratch()))
    assert result.returncode == 0 and result.stdout == "alive", result.stderr


def test_cancel_settles_a_running_child():
    if _skip():
        return
    script = _module_script("launcher.mjs", (
        "const a = new AbortController(); setTimeout(() => a.abort(), 200);\n"
        "const t = Date.now();\n"
        "await m.run([%s, '-c', 'import time; time.sleep(30)'], "
        "{ signal: a.signal });\n"
        "process.stdout.write(String(Date.now() - t)); process.exit(0);")
        % json.dumps(sys.executable))
    result = _node(script, _env(_scratch()))
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) < 8000, result.stdout


def test_payload_is_capped_and_keeps_the_newest():
    if _skip():
        return
    script = _module_script("capture.mjs", (
        "const ev = (seq, n) => ({ type: 'user/message', seq, time: 1, data: "
        "{ source: { kind: 'user' }, content: [{ type: 'text', "
        "text: 'x'.repeat(n) }] } });\n"
        "const events = [ev(1, 400000), ev(2, 400000), ev(3, 400000), "
        "ev(4, 2000000), ev(5, 10)];\n"
        "const out = m.retainPayload('s', events);\n"
        "process.stdout.write(JSON.stringify([out.length <= "
        "m.RETAIN_MAX_BYTES, JSON.parse(out).messages.map((e) => e.seq)]));\n"
        "process.exit(0);"))
    result = _node(script, _env(_scratch()))
    assert result.returncode == 0, result.stderr
    # 4 alone exceeds the cap and is skipped; 1 no longer fits.
    assert json.loads(result.stdout) == [True, [2, 3, 5]], result.stdout


def test_events_of_an_older_session_object():
    if _skip():
        return
    script = _module_script("capture.mjs", (
        "const snap = () => ['all'];\n"
        "process.stdout.write(JSON.stringify([\n"
        "  m.ownSessionEvents({ header: {}, snapshotEvents: snap }),\n"
        "  m.ownSessionEvents({ header: { parentSession: 'p' }, "
        "snapshotEvents: snap })]));\n"
        "process.exit(0);"))
    result = _node(script, _env(_scratch()))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [["all"], []], result.stdout


def test_returned_failure_is_noted_once():
    if _skip():
        return
    scratch = _scratch()
    result = _stop_turn(scratch, _env(scratch), [_event(1, CORRECTION)],
                        turns=2)
    state = json.loads((scratch / "state.json").read_text(encoding="utf-8"))
    assert state["lastRetainResult"] == {
        "ok": False, "count": 0, "reason": "namespace_unresolved"}, state
    assert result.stderr.count("[zmem] auto-retain failed") == 1, (
        "returned failure is silent", result.stderr)
    assert "reason=namespace_unresolved" in result.stderr, result.stderr
    assert CORRECTION not in result.stderr, result.stderr


def _config(directory, enabled, encoding="utf-8"):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "config.json").write_text(
        json.dumps({"auto_retain": enabled}), encoding=encoding)


def _config_env(scratch, **extra):
    """No ZMEM_AUTO_RETAIN: config.json decides."""
    env = _env(scratch, ZMEM_NAMESPACE="project:config", **extra)
    del env["ZMEM_AUTO_RETAIN"]
    return env


def test_tilde_path_finds_its_config():
    if _skip():
        return
    for name, value in (("ZMEM_STORE", "~/custom/store.sqlite"),
                        ("ZMEM_DATA", "~/custom")):
        scratch = _scratch()
        home = scratch / "home"
        _config(home / "custom", True)
        env = _config_env(scratch, HOME=str(home), USERPROFILE=str(home))
        del env["ZMEM_STORE"], env["ZMEM_DATA"]
        env[name] = value
        _stop_turn(scratch, env, [_event(1, CORRECTION)])
        assert _queued(env, "project:config") == [CORRECTION], (
            "tilde path is not expanded", name)


def test_config_with_a_bom_is_read():
    if _skip():
        return
    scratch = _scratch()
    env = _config_env(scratch)
    _config(scratch / "data", True, "utf-8-sig")
    _stop_turn(scratch, env, [_event(1, CORRECTION)])
    assert _queued(env, "project:config") == [CORRECTION], (
        "config with a BOM is ignored")


def test_remote_mode_reads_the_config_the_driver_reads():
    """The launcher drops ZMEM_STORE in remote mode; ZMEM_DATA decides."""
    if _skip():
        return
    for data_enabled in (True, False):
        scratch = _scratch()
        env = _config_env(scratch, ZMEM_REMOTE_URL="http://127.0.0.1:9",
                          ZMEM_STORE=str(scratch / "other" / "store.sqlite"))
        _config(scratch / "data", data_enabled)
        _config(scratch / "other", not data_enabled)
        _stop_turn(scratch, env, [_event(1, CORRECTION)])
        state = json.loads(
            (scratch / "state.json").read_text(encoding="utf-8"))
        assert state["autoRetainEffective"] is data_enabled, (
            "plugin and driver read different configs", data_enabled)
        local = {k: v for k, v in env.items()
                 if k not in ("ZMEM_STORE", "ZMEM_REMOTE_URL")}
        assert _queued(local, "project:config") == (
            [CORRECTION] if data_enabled else []), data_enabled


if __name__ == "__main__":
    for _name, _test in list(globals().items()):
        if _name.startswith("test_") and callable(_test):
            _test()
            print("ok", _name)
