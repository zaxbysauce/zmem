"""Issue #701: evidence writers follow the provider's own remote mode.

So does the refusal of a credential-shaped namespace in auto-retain (#698).

The real provider file runs with remote mode set in its config file only, or
in the environment only. ``store.py`` is the real one, over a scratch store.

Run: python tests/test_a38_hermes_config_mode.py
"""

from __future__ import annotations

import atexit
import contextlib
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import types
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-701-"))
atexit.register(shutil.rmtree, _SCRATCH, True)
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard-pin.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)

sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT / "tests" / "support")]
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)
import fake_mcp_hub  # noqa: E402

URL = "http://127.0.0.1:9/mcp"
# An empty URL still selects remote mode, so it must still skip.
REMOTE_CONFIGS = ({"url": URL}, {"mode": "mcp", "url": URL}, {"mode": "mcp"})


def _load_provider_module():
    agent = types.ModuleType("agent")
    memory_provider = types.ModuleType("agent.memory_provider")
    memory_provider.MemoryProvider = type("MemoryProvider", (), {})
    agent.memory_provider = memory_provider
    spec = importlib.util.spec_from_file_location(
        "zmem_hermes_701", REPO_ROOT / "hermes-plugin" / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {
            "agent": agent, "agent.memory_provider": memory_provider,
            "zmem_hermes_701": module}):
        spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def _provider(config=None, **extra_env):
    """Yield the module, an initialized provider and its local store path."""
    home = Path(tempfile.mkdtemp(prefix="home-", dir=_SCRATCH))
    data = home / "data"
    data.mkdir()
    if config is not None:
        (home / "zmem").mkdir()
        (home / "zmem" / "config.json").write_text(
            json.dumps(config), encoding="utf-8")
    env = fake_mcp_hub.strip_zmem_env(os.environ)
    env.update({
        "ZMEM_HOME": str(REPO_ROOT),
        "ZMEM_DATA": str(data),
        "ZMEM_MODELS_DIR": str(data / "missing-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        # The operation ring and the training capture are other writers.
        "ZMEM_QUERY_CONTEXT": "0",
        "ZMEM_CAPTURE": "0",
    })
    env.update(extra_env)
    with mock.patch.dict(os.environ, env, clear=True):
        module = _load_provider_module()
        provider = module.ZmemMemoryProvider()
        provider.initialize("parent-701", hermes_home=str(home))
        yield module, provider, data / "store.sqlite"


def _tool_call(module, provider):
    provider.post_tool_call(
        session_id="parent-701", tool_name="terminal", task_id="task-701",
        tool_call_id="call-701", status="ok", duration_ms=5,
        args={"command": "echo hello"},
        result={"output": "hello", "exit_code": 0})
    drained = threading.Thread(
        target=module._NATIVE_EVIDENCE_QUEUE.join, daemon=True)
    drained.start()
    drained.join(60)
    assert not drained.is_alive(), "the evidence queue did not drain"


def _delegation(_module, provider):
    provider.on_delegation("task text", "result text",
                           child_session_id="child-701",
                           parent_session_id="parent-701")


def _kinds(store):
    if not store.exists():
        return None
    conn = sqlite3.connect(store)
    try:
        return [row[0] for row in conn.execute("SELECT kind FROM evidence")]
    finally:
        conn.close()


def _check_skips(write):
    for config in REMOTE_CONFIGS:
        with _provider(config) as (module, provider, store):
            assert provider._remote_active(), config
            write(module, provider)
            assert _kinds(store) is None, (config, _kinds(store))


def test_native_evidence_skips():
    _check_skips(_tool_call)


def test_delegation_evidence_skips():
    _check_skips(_delegation)


def test_environment_mode():
    for name in ("ZMEM_MCP_URL", "ZMEM_REMOTE_URL"):
        with _provider(**{name: URL}) as (module, provider, store):
            _tool_call(module, provider)
            _delegation(module, provider)
            assert _kinds(store) is None, (name, _kinds(store))


def test_local_mode_still_writes():
    with _provider() as (module, provider, store):
        assert not provider._remote_active()
        _tool_call(module, provider)
        _delegation(module, provider)
        assert _kinds(store) == ["tool_call", "delegation"]


def test_retention_refuses_a_credential_namespace():
    body = "a1B2c3D4e5" * 4  # the queue file name writes "ghp_" as "ghp__"
    token_ns = "project:ghp_" + body
    messages = [{"id": "m-1", "timestamp": "2026-10-01T00:00:00Z",
                 "role": "user", "isMeta": False,
                 "content": "remember: use staged deploys"}]
    remote = [(config, {}) for config in REMOTE_CONFIGS] + [
        (None, {"ZMEM_MCP_URL": URL}), (None, {"ZMEM_REMOTE_URL": URL})]
    cases = [(*mode, token_ns, False) for mode in remote] + [
        (*mode, "project:plain", True) for mode in remote] + [
        (None, {}, token_ns, True)]  # local mode keeps its behavior
    for config, extra, namespace, filed in cases:
        with _provider(config, **{"ZMEM_CAPTURE": "1", "ZMEM_AUTO_RETAIN": "1",
                                  **extra}) as (_module, provider, store):
            provider._namespace = namespace
            case = (config, extra, namespace)
            answer = provider.on_pre_compress(messages)
            queues = [path.name for path in store.parent.glob("queue/*.json")]
            if filed:
                assert answer == "Filed 1 retention candidate(s).", (
                    case, answer)
                assert len(queues) == 1, (case, queues)
                continue
            assert (answer, queues) == ("", []), (case, answer, queues)
            try:
                provider.on_pre_compress(messages, require_checkpoint=True)
            except RuntimeError as error:
                assert body not in str(error), case
            else:
                raise AssertionError(("no error for the checkpoint", case))
            found = [path.name for path in store.parent.parent.rglob("*")
                     if body in path.name or path.is_file()
                     and body.encode() in path.read_bytes()]
            assert found == [], (case, found)


def _main():
    for name, check in list(globals().items()):
        if name.startswith("test_") and callable(check):
            check()
            print("PASS", name)


if __name__ == "__main__":
    _main()
