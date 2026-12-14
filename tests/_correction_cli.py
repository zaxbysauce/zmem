"""Bound synthetic correction CLI subprocesses used by acceptance tests."""
from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "skills" / "memory" / "scripts" / "store.py"
OUTPUT_LIMIT = 1024 * 1024
_DRIVER = r"""
import os
import runpy
import sys

argv = sys.argv[1:]
sys.argv[:] = argv
sys.path.insert(0, os.path.dirname(argv[0]))

def refuse_process_creation(event, args):
    if event in {"subprocess.Popen", "os.system", "os.exec", "os.spawn",
                 "os.posix_spawn", "os.fork", "os.forkpty",
                 "os.startfile", "os.startfile/2", "_winapi.CreateProcess"}:
        raise RuntimeError("correction acceptance CLI must not spawn descendants")

sys.addaudithook(refuse_process_creation)
marker = os.environ.get("CORRECTION_TEST_RECONCILIATION_LOG")
if marker:
    from storelib import procedure_cli

    reconcile = procedure_cli.reconcile_after_source_change

    def observe_reconciliation(conn, memory_id=None):
        if os.environ.get("CORRECTION_TEST_INTERRUPT_RECONCILIATION"):
            raise RuntimeError("interrupted before procedure reconciliation")
        with open(marker, "a", encoding="utf-8") as stream:
            stream.write(memory_id + "\n")
        return reconcile(conn, memory_id)

    procedure_cli.reconcile_after_source_change = observe_reconciliation
runpy.run_path(argv[0], run_name="__main__")
"""


def run_store(env, *args):
    """Limit each producer pipe and reap the child before returning."""
    with subprocess.Popen(
        [sys.executable, "-I", "-X", "utf8", "-c", _DRIVER, str(STORE), *args],
        cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        stdout, stderr = bytearray(), bytearray()

        def drain(pipe, buffer):
            while chunk := pipe.read1(8192):
                if len(buffer) + len(chunk) > OUTPUT_LIMIT:
                    # Both drains can hit the cap together. A kill on an
                    # already-exited process is harmless.
                    overflow.set()
                    process.kill()
                    return
                buffer.extend(chunk)

        overflow = threading.Event()
        readers = [
            threading.Thread(target=drain, args=(process.stdout, stdout), daemon=True),
            threading.Thread(target=drain, args=(process.stderr, stderr), daemon=True),
        ]
        for reader in readers:
            reader.start()
        try:
            process.wait(timeout=180)
        except BaseException:
            process.kill()
            process.wait(timeout=10)
            raise
        finally:
            for reader in readers:
                reader.join(timeout=10)
            assert not any(reader.is_alive() for reader in readers), "CLI output readers did not stop"
        assert not overflow.is_set(), "store CLI exceeded output limit"
        return process.returncode, stdout.decode("utf-8"), stderr.decode("utf-8")
