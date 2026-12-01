"""Public capture regressions for correction admission and project scope."""
import _store_guard  # noqa: F401

import json
import os
from pathlib import Path
import subprocess
import sys
import shutil


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import correction_queue as cq  # noqa: E402


def _capture(tmp_path, namespace, text="No, always use the project-specific setting."):
    env = os.environ.copy()
    env.update(ZMEM_STORE=str(tmp_path / "store.sqlite"), ZMEM_DATA=str(tmp_path))
    env.pop("ZMEM_REMOTE_URL", None)
    payload = {"kind": "correction", "text": text, "session": "audit"}
    if namespace is not None:
        payload["namespace"] = namespace
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(ROOT / "hooks/lib/zmem-capture-entry.py")],
        input=json.dumps(payload), text=True, capture_output=True, env=env, timeout=40,
    )
    assert proc.returncode == 0
    return json.loads(proc.stdout or "{}")


def test_queue_contention_and_capacity(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:audit-capacity"
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    ordinary = [{"id": f"ordinary-{i}", "message": "ordinary", "timestamp": "2020-01-01T00:00:00Z"} for i in range(cq.MAX_QUEUE_SIZE)]
    path.write_text(json.dumps(ordinary), encoding="utf-8")
    result = _capture(tmp_path, namespace)
    assert result.get("ok") is True
    assert result.get("evicted_id") == "ordinary-0"
    entries = json.loads(path.read_text(encoding="utf-8"))
    assert any(e.get("message", "").startswith("No, always") for e in entries)

def test_full_explicit_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:audit-capacity"
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    explicit = [{"id": f"explicit-{i}", "message": f"Never use option {i}", "explicit_correction": True, "timestamp": "2020-01-01T00:00:00Z"} for i in range(cq.MAX_QUEUE_SIZE)]
    path.write_text(json.dumps(explicit), encoding="utf-8")
    result = _capture(tmp_path, namespace, "No, always preserve every existing correction.")
    assert result.get("ok") is False and result.get("retryable") is True
    assert json.loads(path.read_text(encoding="utf-8")) == explicit

def test_lock_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = "project:audit-lock"
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.write_text("held", encoding="utf-8")
    result = _capture(tmp_path, namespace)
    assert result.get("ok") is False and result.get("retryable") is True
    assert lock.exists() and not path.exists()
    lock.unlink()
    assert _capture(tmp_path, namespace).get("ok") is True
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 1


def test_namespace_and_intent(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    result = _capture(tmp_path, None)
    assert result.get("ok") is False and result.get("retryable") is True
    assert not cq.queue_path_for("user:global").exists()


def test_project_isolation_and_quoted_example(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    assert _capture(tmp_path, "project:one").get("ok") is True
    assert _capture(tmp_path, "project:two", "No, always use a different project setting.").get("ok") is True
    first = json.loads(cq.queue_path_for("project:one").read_text(encoding="utf-8"))
    second = json.loads(cq.queue_path_for("project:two").read_text(encoding="utf-8"))
    assert len(first) == len(second) == 1
    assert first[0]["namespace"] == "project:one"
    assert second[0]["namespace"] == "project:two"
    _capture(tmp_path, "project:one", 'The documentation quotes "Never use option X" as an example.')
    assert len(json.loads(cq.queue_path_for("project:one").read_text(encoding="utf-8"))) == 1


def test_history_mining_preserves_origin(tmp_path, monkeypatch):
    import host
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    env = os.environ.copy()
    env.pop("ZMEM_REMOTE_URL", None)
    archive = tmp_path / "archive"
    projects = [tmp_path / "project-one", tmp_path / "project-two"]
    for index, project in enumerate(projects):
        project.mkdir()
        folder = archive / f"archive-{index}"
        folder.mkdir(parents=True)
        record = {"type": "user", "cwd": str(project), "message": {"role": "user", "content": [{"type": "text", "text": f"No, always use project option {index}."}]}}
        (folder / "session.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(archive), "--all-projects", "--queue"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    for index, project in enumerate(projects):
        namespace = host.resolve_namespace(project)
        entries = json.loads(cq.queue_path_for(namespace).read_text(encoding="utf-8"))
        assert len(entries) == 1 and f"option {index}" in entries[0]["message"]
        assert entries[0]["namespace"] == namespace


def test_history_mining_refuses_missing_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    archive = tmp_path / "archive" / "unknown"
    archive.mkdir(parents=True)
    record = {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "No, always use the safe option."}]}}
    (archive / "session.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(archive.parent), "--all-projects", "--queue"], cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "namespace" in proc.stderr.lower()
    assert not list((tmp_path / "queue").glob("*.json"))


def test_history_mining_refuses_relative_origin(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    archive = tmp_path / "archive" / "unknown"
    archive.mkdir(parents=True)
    record = {"type": "user", "cwd": "relative-project", "message": {"role": "user", "content": [{"type": "text", "text": "No, always use the safe option."}]}}
    (archive / "session.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(archive.parent), "--all-projects", "--queue"], cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "namespace" in proc.stderr.lower()
    assert not list((tmp_path / "queue").glob("*.json"))


def test_history_mining_refuses_failed_project_lookup(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    archive = tmp_path / "archive" / "unknown"
    archive.mkdir(parents=True)
    record = {"type": "user", "cwd": str(tmp_path / "missing-project"), "message": {"role": "user", "content": [{"type": "text", "text": "No, always use the safe option."}]}}
    (archive / "session.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--transcript-dir", str(archive.parent), "--all-projects", "--queue"], cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "namespace" in proc.stderr.lower()
    assert not list((tmp_path / "queue").glob("*.json"))


def test_retain_cli_respects_project_and_shared_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    env = os.environ.copy()
    env.update(ZMEM_AUTO_RETAIN="1", ZMEM_CAPTURE="1")
    namespace = "project:retain-audit"
    row = {"evidence_id": "audit-1", "text": "Remember: use the correct deployment setting", "timestamp": "2026-09-10T10:00:00Z", "session": "s", "namespace": namespace, "host": "claude", "kind": "explicit"}
    cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "retain", "--namespace", namespace, "--session", "s", "--host", "claude"]
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.write_text("held", encoding="utf-8")
    held = subprocess.run(cmd, input=json.dumps(row) + "\n", env=env, capture_output=True, text=True, timeout=30)
    assert held.returncode == 0 and not path.exists() and lock.exists()
    lock.unlink()
    retry = subprocess.run(cmd, input=json.dumps(row) + "\n", env=env, capture_output=True, text=True, timeout=30)
    assert retry.returncode == 0, retry.stderr
    entries = json.loads(path.read_text(encoding="utf-8"))
    assert len(entries) == 1 and entries[0]["namespace"] == namespace


def test_launcher_reports_lock_contention(tmp_path, monkeypatch):
    import host
    node = shutil.which("node")
    assert node
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    namespace = host.resolve_namespace(project)
    path = cq.queue_path_for(namespace)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.write_text("held", encoding="utf-8")
    env = os.environ.copy()
    env.update(ZMEM_CAPTURE="1", ZMEM_ROOT=str(ROOT))
    cmd = [node, str(ROOT / "hooks" / "zmem-launch.js"), "capture-correction"]
    proc = subprocess.run(cmd, input=json.dumps({"prompt": "No, always use the project setting.", "cwd": str(project), "session_id": "audit"}), env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0
    assert "retry" in proc.stdout.lower() and not path.exists() and lock.exists()
    lock.unlink()
    retry = subprocess.run(cmd, input=json.dumps({"prompt": "No, always use the project setting.", "cwd": str(project), "session_id": "audit"}), env=env, capture_output=True, text=True, timeout=30)
    assert retry.returncode == 0
    assert len(json.loads(path.read_text(encoding="utf-8"))) == 1


def test_launcher_refuses_failed_project_lookup(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    env = os.environ.copy()
    env.update(ZMEM_CAPTURE="1", ZMEM_ROOT=str(ROOT))
    cmd = [shutil.which("node"), str(ROOT / "hooks" / "zmem-launch.js"), "capture-correction"]
    proc = subprocess.run(cmd, input=json.dumps({"prompt": "No, always use the project setting.", "cwd": str(tmp_path / "missing-project"), "session_id": "audit"}), env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0 and "retry" in proc.stdout.lower()
    assert not cq.queue_path_for("user:global").exists()


def test_retain_rejects_foreign_project_row(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    env = os.environ.copy()
    env.update(ZMEM_AUTO_RETAIN="1", ZMEM_CAPTURE="1")
    row = {"evidence_id": "foreign", "text": "Remember: use the other project setting", "timestamp": "2026-09-10T10:00:00Z", "session": "s", "namespace": "project:other", "host": "claude", "kind": "explicit"}
    cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "retain", "--namespace", "project:current", "--session", "s", "--host", "claude"]
    proc = subprocess.run(cmd, input=json.dumps(row) + "\n", env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0 or json.loads(proc.stdout).get("ok") is False
    assert not cq.queue_path_for("project:current").exists()
    assert not cq.queue_path_for("project:other").exists()


def test_deepseek_adapter_reports_refusal_and_redacts(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    node = shutil.which("node")
    assert node
    module = (ROOT / "deepseek-plugin" / "launcher.mjs").as_uri()
    script = "import(process.argv[1]).then(async m => console.log(JSON.stringify((await m.runCapture('correction', process.argv[2], {session:'s', namespace:process.argv[3]})).result)))"
    secret = "AKIA" + "Z" * 20
    text = "No, never use credential " + secret
    def run(namespace):
        proc = subprocess.run([node, "-e", script, module, text, namespace], env=os.environ.copy(), capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)
    assert run("")["reason"] == "namespace_unresolved"
    path = cq.queue_path_for("project:deepseek-audit")
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    lock.write_text("held", encoding="utf-8")
    assert run("project:deepseek-audit")["retryable"] is True
    lock.unlink()
    accepted = run("project:deepseek-audit")
    assert accepted["ok"] is True and accepted["id"]
    assert secret not in accepted["text"] and "REDACTED" in accepted["text"]


def test_deepseek_adapter_resolves_project_cwd(tmp_path, monkeypatch):
    import host
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    monkeypatch.delenv("ZMEM_NAMESPACE", raising=False)
    monkeypatch.delenv("ZMEM_REMOTE_URL", raising=False)
    project = tmp_path / "project"
    project.mkdir()
    node = shutil.which("node")
    assert node
    module = (ROOT / "deepseek-plugin" / "launcher.mjs").as_uri()
    script = "import(process.argv[1]).then(async m => console.log(JSON.stringify((await m.runCapture('correction', 'No, always use this project setting.', {session:'s', cwd:process.argv[2]})).result)))"
    def run(cwd):
        proc = subprocess.run([node, "-e", script, module, cwd], env=os.environ.copy(), capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)
    accepted = run(str(project))
    namespace = host.resolve_namespace(project)
    assert accepted["ok"] is True and accepted["namespace"] == namespace
    assert len(json.loads(cq.queue_path_for(namespace).read_text(encoding="utf-8"))) == 1
    assert run(str(tmp_path / "missing"))["reason"] == "namespace_unresolved"
    assert run("relative-project")["reason"] == "namespace_unresolved"
    assert not cq.queue_path_for("user:global").exists()
    explicit = _capture(tmp_path, "user:global", "No, always use the explicitly global setting.")
    assert explicit["ok"] is True and explicit["namespace"] == "user:global"


def test_deepseek_plugin_passes_project_cwd(tmp_path, monkeypatch):
    import host
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    monkeypatch.delenv("ZMEM_NAMESPACE", raising=False)
    monkeypatch.delenv("ZMEM_REMOTE_URL", raising=False)
    monkeypatch.setenv("ZMEM_CAPTURE", "1")
    monkeypatch.setenv("ZMEM_INJECT", "1")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("ZMEM_CWD", str(project))
    node = shutil.which("node")
    assert node
    stub = tmp_path / "dsh-stub.mjs"
    stub.write_text("export function createUserMessage(init) { return init; }\n", encoding="utf-8")
    loader = tmp_path / "loader.mjs"
    loader.write_text("export async function resolve(s,c,n) { if (s === '@deepseek-ai/dsh-llm') return {url:process.env.DSH_STUB, shortCircuit:true}; return n(s,c); }\n", encoding="utf-8")
    env = os.environ.copy()
    env["DSH_STUB"] = stub.as_uri()
    script = """
const handlers = {};
const ctx = {on: (n, f) => { (handlers[n] ??= []).push(f); }, tools: {register: () => {}}};
const m = await import(process.argv[1]);
await m.plugin(ctx);
const agent = {id:'audit'};
await handlers['agent/pre-step'][0]({agent, messages:[]}, async () => ({kind:'enter', messages:[{source:{kind:'user'}, content:[{type:'text', text:'No, always use the project setting.'}]}]}));
handlers['tools/result'][0]({agent}, {isError:true, error:{message:'connection refused'}});
const until = Date.now() + 15000;
while (globalThis.__zmemDsPluginState.captureQueue.length < 2 && Date.now() < until) await new Promise(r => setTimeout(r, 50));
process.env.ZMEM_CWD = process.argv[2];
handlers['tools/result'][0]({agent}, {isError:true, error:{message:'connection refused for missing project'}});
while (!globalThis.__zmemDsPluginState.lastCaptureResult && Date.now() < until) await new Promise(r => setTimeout(r, 50));
console.log(JSON.stringify({entries:globalThis.__zmemDsPluginState.captureQueue, refusal:globalThis.__zmemDsPluginState.lastCaptureResult}));
"""
    proc = subprocess.run([node, "--experimental-loader", loader.as_uri(), "--input-type=module", "-e", script, (ROOT / "deepseek-plugin/index.mjs").as_uri(), str(tmp_path / "missing-project")], env=env, cwd=project, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    entries = result["entries"]
    namespace = host.resolve_namespace(project)
    assert {entry["kind"] for entry in entries} == {"correction", "failure"}
    assert all(entry["namespace"] == namespace for entry in entries)
    assert len(json.loads(cq.queue_path_for(namespace).read_text(encoding="utf-8"))) == 2
    assert result["refusal"]["retryable"] is True
    assert result["refusal"]["reason"] == "namespace_unresolved"


def test_codex_history_without_origin_is_report_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    memory = tmp_path / "MEMORY.md"
    memory.write_text("## User preferences\n- prefer the project setting\n", encoding="utf-8")
    cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--source", "codex", "--transcript-dir", str(memory)]
    report = subprocess.run(cmd + ["--json"], env=os.environ.copy(), capture_output=True, text=True, timeout=30)
    assert report.returncode == 0 and len(json.loads(report.stdout)["candidates"]) == 1
    queued = subprocess.run(cmd + ["--queue"], env=os.environ.copy(), capture_output=True, text=True, timeout=30)
    assert queued.returncode != 0 and "origin" in queued.stderr.lower()
    assert not list((tmp_path / "queue").glob("*.json"))


def test_opencode_history_routes_each_workdir(tmp_path, monkeypatch):
    import host
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    archive = tmp_path / "opencode"
    archive.mkdir()
    projects = [tmp_path / "one", tmp_path / "two"]
    rows = []
    for i, project in enumerate(projects):
        project.mkdir()
        rows.append({"harness": "opencode", "session_id": f"s{i}", "workdir": str(project), "role": "user", "blocks": [{"type": "text", "text": f"No, use project option {i} instead."}]})
    (archive / "session.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
    cmd = [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "mine-history", "--source", "opencode", "--transcript-dir", str(archive), "--queue"]
    result = subprocess.run(cmd, cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    for i, project in enumerate(projects):
        namespace = host.resolve_namespace(project)
        entries = json.loads(cq.queue_path_for(namespace).read_text(encoding="utf-8"))
        assert len(entries) == 1 and f"option {i}" in entries[0]["message"]


def test_remote_capture_capacity_is_retryable(tmp_path):
    env = os.environ.copy()
    env.update(ZMEM_STORE=str(tmp_path / "store.sqlite"), ZMEM_DATA=str(tmp_path),
               ZMEM_REMOTE_URL="http://invalid.local", ZMEM_OPQUEUE_MAX_BYTES="1")
    payload = {"kind": "correction", "text": "No, always use the project setting.", "session": "s", "namespace": "project:remote"}
    proc = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "hooks/lib/zmem-capture-entry.py")], input=json.dumps(payload), env=env, capture_output=True, text=True, timeout=30)
    result = json.loads(proc.stdout)
    assert proc.returncode == 0 and result["ok"] is False and result["retryable"] is True
    assert not list((tmp_path / "queue").glob("*.json"))
