"""Issue #731: an unusable embedding lease folder is a permanent, named error."""
import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import _store_guard  # noqa: F401

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from embedding_runtime_dir import RuntimeDirectory  # noqa: E402
from storelib import prepared_embedding as prepared  # noqa: E402

# Runs the real CLI. The absent-model probe is disabled so the write reaches the
# lease on hosts without model files; the lease fails before any model loads.
CHILD = """
import os, pathlib, runpy, sys
scripts = sys.argv[1]
sys.path.insert(0, scripts)
from storelib import prepared_embedding as prepared
lease = pathlib.Path(os.environ['ZMEM_TEST_LEASE_PATH'])
prepared._lease_path = lambda: lease
prepared._local_absence = lambda module: None
prepared._LocalInferenceLease.__init__.__defaults__ = (0.3,)
stub = os.environ.get('ZMEM_TEST_STUB')
if stub:
    # Reach each command's own handler without its data preconditions.
    import types
    from storelib import cli, episodes, recall
    def take_lease(*args, **kwargs):
        with prepared._LocalInferenceLease():
            pass
    if stub == 'entity-card':
        cli.cmd_entity_card = take_lease
    elif stub == 'episode-close':
        episodes.episode_close = take_lease
    elif stub == 'reembed':
        recall._embeddings = types.SimpleNamespace()
sys.argv = ['store.py'] + sys.argv[2:]
runpy.run_path(os.path.join(scripts, 'store.py'), run_name='__main__')
"""


def _env(tmp_path, lease):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ZMEM_", "CLAUDE_PLUGIN", "ZCODE_PLUGIN"))}
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    env.update(ZMEM_DATA=str(data), ZMEM_STORE=str(data / "store.sqlite"),
               ZMEM_TEST_LEASE_PATH=str(lease), PYTHONIOENCODING="utf-8")
    return env


def _run(env, *args):
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", CHILD, str(SCRIPTS), *args],
        env=env, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=90)


def _add(env, content="a lease permission probe row"):
    return _run(env, "add", "--namespace", "user:global", "--type", "fact",
                "--content", content, "--capture-mode", "manual", "--json")


def _insecure_folder(tmp_path):
    """An ordinary mkdir: inherited ACL on Windows, mode 0755 on POSIX."""
    lease = tmp_path / "lease"
    os.mkdir(lease)
    os.chmod(lease, 0o755)
    return lease


def _assert_permanent(result, lease):
    assert result.returncode == 77, (result.returncode, result.stderr)
    assert "vector_preparation_retry" not in result.stderr, result.stderr
    assert "embedding_lease_denied" in result.stderr, result.stderr
    assert str(lease) in result.stderr, result.stderr
    assert "PermissionError" in result.stderr, result.stderr
    # An elevated Windows account can fail the owner test before the DACL test.
    causes = (("unprotected DACL", "wrong owner") if os.name == "nt"
              else ("insecure runtime object",))
    assert any(cause in result.stderr for cause in causes), result.stderr


def test_permission_error_is_permanent(tmp_path):
    lease = _insecure_folder(tmp_path)
    _assert_permanent(_add(_env(tmp_path, lease)), lease)


def test_update_and_ingest_name_the_folder(tmp_path):
    """The sibling commands share the same handler."""
    env = _env(tmp_path, tmp_path / "good-lease")
    home = tmp_path / "home"
    home.mkdir()
    # Seed with the unpatched CLI. A private home keeps any lease it takes out
    # of the real one.
    seeded = subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"), "add",
         "--namespace", "user:global", "--type", "fact", "--content",
         "seed row for update", "--capture-mode", "manual", "--json"],
        env={**env, "HOME": str(home), "USERPROFILE": str(home)},
        stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=90)
    assert seeded.returncode == 0, seeded.stderr
    memory_id = json.loads(seeded.stdout.strip().splitlines()[-1])["id"]
    export = tmp_path / "rows.jsonl"
    exported = _run(env, "export-jsonl", "--out", str(export))
    assert exported.returncode == 0, exported.stderr

    lease = _insecure_folder(tmp_path)
    denied = _env(tmp_path, lease)
    _assert_permanent(
        _run(denied, "update", "--id", memory_id, "--content", "new text"), lease)

    other = tmp_path / "other"
    other.mkdir()
    target = dict(denied, ZMEM_DATA=str(other),
                  ZMEM_STORE=str(other / "store.sqlite"))
    _assert_permanent(_run(target, "ingest-jsonl", "--in", str(export)), lease)


def test_contention_is_retryable(tmp_path):
    lease = tmp_path / "lease"
    with RuntimeDirectory(lease, create=True):
        result = _add(_env(tmp_path, lease))
    assert result.returncode == 75, (result.returncode, result.stderr)
    assert "vector_preparation_retry: retry the add" in result.stderr, result.stderr


@pytest.mark.parametrize("command,args", [
    ("entity-card", ["entity-card", "build", "station"]),
    ("episode-close", ["episode-close", "--episode", "e1", "--summary"]),
])
def test_other_handlers_exit_77(tmp_path, command, args):
    lease = _insecure_folder(tmp_path)
    env = dict(_env(tmp_path, lease), ZMEM_TEST_STUB=command)
    _assert_permanent(_run(env, *args), lease)


def test_reembed_does_not_say_retry(tmp_path):
    lease = _insecure_folder(tmp_path)
    env = dict(_env(tmp_path, lease), ZMEM_TEST_STUB="reembed")
    result = _run(env, "reembed", "--all", "--confirm")
    assert result.returncode == 1, (result.returncode, result.stderr)
    assert str(lease) in result.stderr, result.stderr
    assert "; retry" not in result.stderr, result.stderr


def test_a_file_in_place_of_the_folder_is_permanent(tmp_path):
    lease = tmp_path / "lease"
    lease.write_text("not a folder", encoding="utf-8")
    result = _add(_env(tmp_path, lease))
    assert result.returncode == 77, (result.returncode, result.stderr)
    assert str(lease) in result.stderr, result.stderr


@pytest.mark.parametrize("code,denied", [
    (errno.EROFS, True), (errno.ENOTDIR, True), (errno.ELOOP, True),
    (errno.EIO, False),
])
def test_errno_classification(tmp_path, monkeypatch, code, denied):
    def fail(self):
        raise OSError(code, "injected")

    monkeypatch.setattr(prepared, "_lease_path", lambda: tmp_path / "lease")
    monkeypatch.setattr(prepared.RuntimeDirectory, "__enter__", fail)
    with pytest.raises(prepared.VectorPreparationUnavailable) as caught:
        prepared._LocalInferenceLease(timeout=0.1).__enter__()
    assert isinstance(caught.value, prepared.EmbeddingLeaseDenied) is denied


@pytest.mark.parametrize("winerror,denied", [
    (5, True), (19, True), (21, False), (23, False), (31, False),
])
def test_a_windows_drive_fault_is_retryable(tmp_path, monkeypatch, winerror, denied):
    def fail(self):
        exc = PermissionError(errno.EACCES, "injected")
        exc.winerror = winerror
        raise exc

    monkeypatch.setattr(prepared, "_lease_path", lambda: tmp_path / "lease")
    monkeypatch.setattr(prepared.RuntimeDirectory, "__enter__", fail)
    with pytest.raises(prepared.VectorPreparationUnavailable) as caught:
        prepared._LocalInferenceLease(timeout=0.1).__enter__()
    assert isinstance(caught.value, prepared.EmbeddingLeaseDenied) is denied


def test_the_refusing_parent_is_named(tmp_path, monkeypatch):
    parent = tmp_path / "shared"
    parent.mkdir()
    leaf = parent / "lease"
    if os.name == "nt":
        from embedding_runtime_dir import _WindowsDirectory

        # Inject a refusal at the parent while the real traversal runs.
        open_component = _WindowsDirectory._open

        def normalize(path):
            return os.path.normcase(os.path.abspath(path))

        parent_key = normalize(parent)
        refused = []
        opened = []

        def refuse_parent(runtime, path, /, *args, **kwargs):
            if normalize(path) == parent_key:
                refused.append(path)
                raise PermissionError(errno.EACCES, "injected parent refusal")
            handle = open_component(runtime, path, *args, **kwargs)
            opened.append(path)
            return handle

        monkeypatch.setattr(_WindowsDirectory, "_open", refuse_parent)
    else:
        os.chmod(parent, 0o777)
    monkeypatch.setattr(prepared, "_lease_path", lambda: leaf)
    with pytest.raises(prepared.EmbeddingLeaseDenied) as caught:
        prepared._LocalInferenceLease(timeout=0.1).__enter__()
    assert str(caught.value.path) == str(parent), "LEASE_PARENT_PATH"
    if os.name == "nt":
        assert caught.value.path != leaf
        assert "injected parent refusal" in str(caught.value)
        assert len(refused) == 1
        assert any(path in parent.parents for path in opened)
        assert not leaf.exists()
    else:
        assert "writable runtime ancestor" in str(caught.value)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
