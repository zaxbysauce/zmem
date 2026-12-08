import ctypes
import errno
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
SERVICE = SCRIPTS / "embedding_service.py"
WORKER = SCRIPTS / "embedding_worker.py"


def parent_pid(pid):
    if os.name == "nt":
        class BasicInfo(ctypes.Structure):
            _fields_ = [("exit_status", ctypes.c_void_p), ("peb", ctypes.c_void_p),
                        ("affinity", ctypes.c_void_p), ("priority", ctypes.c_void_p),
                        ("pid", ctypes.c_void_p), ("parent", ctypes.c_void_p)]
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            info = BasicInfo()
            result = ctypes.WinDLL("ntdll").NtQueryInformationProcess(
                ctypes.c_void_p(handle), 0, ctypes.byref(info), ctypes.sizeof(info), None)
            if result:
                raise OSError("NtQueryInformationProcess failed: %s" % result)
            return info.parent
        finally:
            kernel.CloseHandle(handle)
    stat = Path("/proc") / str(pid) / "stat"
    if stat.exists():
        return int(stat.read_text().rsplit(")", 1)[1].split()[1])
    raise unittest.SkipTest("process parent lookup unavailable on this POSIX platform")


class LifecycleTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zmem-lifecycle-")
        self.addCleanup(self.temp.cleanup)
        self.env = os.environ.copy()
        self.env.update(ZMEM_EMBED_PROFILE="fake", ZMEM_MODEL_AUTODOWNLOAD="0",
                        ZMEM_EMBEDDING_WORKER_DIR=str(Path(self.temp.name) / "runtime"))
        self.supervisor = None
        self.addCleanup(self.cleanup_processes)

    def run_cli(self, script, *args, env=None):
        return subprocess.run([sys.executable, str(script), *args], env=env or self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=10, check=False)

    def status(self, env=None):
        result = self.run_cli(SERVICE, "status", env=env)
        return json.loads(result.stdout)

    def start(self):
        self.supervisor = subprocess.Popen(
            [sys.executable, str(SERVICE), "supervise", "--idle-seconds", "30",
             "--ready-seconds", "5", "--restart-limit", "1"], env=self.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.supervisor.poll() is not None:
                self.fail("supervisor exited before readiness: %s" % self.supervisor.returncode)
            try:
                status = self.status()
                if status.get("status") == "ready":
                    return status
            except (ValueError, KeyError):
                pass
            time.sleep(0.1)
        self.fail("supervisor did not become ready")

    def cleanup_processes(self):
        if self.supervisor is None:
            return
        if self.supervisor.poll() is None:
            try:
                self.run_cli(WORKER, "stop")
                self.supervisor.wait(timeout=8)
            except (subprocess.TimeoutExpired, OSError):
                if self.supervisor.poll() is None:
                    self.supervisor.terminate()
                    try:
                        self.supervisor.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.supervisor.kill()
                        self.supervisor.wait(timeout=5)
        self.wait_for_worker_runtime_release()

    def wait_for_worker_runtime_release(self):
        # Terminating the supervisor closes the worker's lifeline. Give the
        # worker time to drain before TemporaryDirectory removes its lock.
        runtime_dir = runpy.run_path(str(SCRIPTS / "embedding_runtime_dir.py"))["RuntimeDirectory"]
        path = Path(self.env["ZMEM_EMBEDDING_WORKER_DIR"])
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            try:
                with runtime_dir(path, lock_existing=True):
                    return
            except FileNotFoundError:
                return
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK) and getattr(exc, "winerror", None) != 33:
                    raise
            time.sleep(0.05)
        self.fail("worker retained its runtime lock after supervisor exit")


class OwnershipTests(LifecycleTestCase):
    def test_foreground_supervisor_owns_worker_and_reaps_after_stop(self):
        state = self.start()
        self.assertEqual(parent_pid(state["worker_pid"]), self.supervisor.pid)
        status = self.run_cli(WORKER, "status")
        self.assertEqual(status.returncode, 0, status.stderr)
        manifest = json.loads(status.stdout)
        self.assertEqual(manifest["profile"], "fake")
        self.assertEqual(state["manifest"], manifest)
        stopped = self.run_cli(WORKER, "stop")
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertEqual(self.supervisor.wait(timeout=8), 0)
        self.assertFalse((Path(self.env["ZMEM_EMBEDDING_WORKER_DIR"]) / "endpoint.json").exists())


class LifecycleAcceptanceTests(LifecycleTestCase):
    def isolated_scripts(self, backend_source):
        import shutil
        isolated = Path(self.temp.name) / "scripts"
        isolated.mkdir()
        for source in SCRIPTS.glob("*.py"):
            shutil.copyfile(source, isolated / source.name)
        (isolated / "embedding_runtime.py").write_text(backend_source, encoding="utf-8")
        return isolated

    def start_manual(self, scripts, *args):
        process = subprocess.Popen(
            [sys.executable, str(scripts / "embedding_worker.py"), "serve", *args],
            env=self.env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def cleanup():
            if process.poll() is None:
                self.run_cli(scripts / "embedding_worker.py", "stop")
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=5)
        self.addCleanup(cleanup)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail("manual worker exited before readiness")
            if self.run_cli(scripts / "embedding_worker.py", "status").returncode == 0:
                return process
            time.sleep(0.05)
        self.fail("manual worker did not become ready")

    def test_failed_startup_has_bounded_retries_and_backoff(self):
        marker = Path(self.temp.name) / "launches"
        self.env["ZMEM_TEST_LAUNCH_MARKER"] = str(marker)
        scripts = self.isolated_scripts(
            "import os\nfrom pathlib import Path\n"
            "def load_backend():\n"
            "    with Path(os.environ['ZMEM_TEST_LAUNCH_MARKER']).open('a') as out:\n"
            "        out.write('launch\\n')\n"
            "    raise RuntimeError('fixture startup failure')\n")
        started = time.monotonic()
        result = self.run_cli(scripts / "embedding_service.py", "supervise",
                              "--idle-seconds", "30", "--ready-seconds", "1",
                              "--restart-limit", "2")
        elapsed = time.monotonic() - started
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(marker.read_text().splitlines(), ["launch"] * 3)
        self.assertGreaterEqual(elapsed, 0.2, "restarts need a backoff")
        self.assertLess(elapsed, 10)

    def test_owner_death_releases_worker_while_backend_is_blocked(self):
        import socket

        scripts = self.isolated_scripts(
            "import os, socket, time\n"
            "def load_backend():\n"
            "    port = int(os.environ['ZMEM_TEST_BACKEND_PORT'])\n"
            "    with socket.create_connection(('127.0.0.1', port), timeout=3) as peer:\n"
            "        peer.sendall(b'1')\n"
            "        time.sleep(25)\n"
            "    raise RuntimeError('fixture backend finished unexpectedly')\n")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            probe.listen(1)
            probe.settimeout(8)
            env = dict(self.env, ZMEM_TEST_BACKEND_PORT=str(probe.getsockname()[1]))
            supervisor = subprocess.Popen(
                [sys.executable, str(scripts / "embedding_service.py"), "supervise",
                 "--idle-seconds", "30", "--ready-seconds", "20", "--restart-limit", "0"],
                env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                peer, _ = probe.accept()
                with peer:
                    peer.settimeout(7)
                    self.assertEqual(peer.recv(1), b"1")
                    supervisor.terminate()
                    supervisor.wait(timeout=5)
                    try:
                        closed = peer.recv(1)
                    except ConnectionResetError:
                        # Windows can reset a socket closed by process teardown.
                        closed = b""
                    self.assertEqual(closed, b"", "owned worker outlived EOF grace")
                runtime = Path(self.env["ZMEM_EMBEDDING_WORKER_DIR"])
                self.assertFalse((runtime / "endpoint.json").exists())
            finally:
                if supervisor.poll() is None:
                    supervisor.terminate()
                    supervisor.wait(timeout=5)

    def test_idle_ignores_status_and_unauthenticated_traffic(self):
        import socket
        worker = self.start_manual(SCRIPTS, "--idle-seconds", "1")
        runtime_dir = runpy.run_path(str(SCRIPTS / "embedding_runtime_dir.py"))["RuntimeDirectory"]
        with runtime_dir(Path(self.env["ZMEM_EMBEDDING_WORKER_DIR"])) as runtime:
            port = runtime.read()["port"]
        deadline = time.monotonic() + 5
        while worker.poll() is None and time.monotonic() < deadline:
            self.run_cli(WORKER, "status")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2) as peer:
                    peer.sendall(b"unauthenticated\n")
            except OSError:
                pass
            time.sleep(0.08)
        self.assertIsNotNone(worker.poll(), "status or unauthenticated traffic extended idle")
        self.assertEqual(worker.returncode, 0)

    def test_legacy_manual_serve_does_not_idle_exit(self):
        worker = self.start_manual(SCRIPTS)
        time.sleep(1.5)
        self.assertIsNone(worker.poll())

    def test_idle_waits_for_admitted_inference_to_finish(self):
        marker = Path(self.temp.name)
        self.env["ZMEM_TEST_MARKERS"] = str(marker)
        scripts = self.isolated_scripts(
            "import os, platform, time\nfrom pathlib import Path\n"
            "from embedding_identity import expected_manifest\n"
            "from embed_profiles import fake_embed\n"
            "def load_backend():\n"
            "    def infer(text):\n"
            "        root = Path(os.environ['ZMEM_TEST_MARKERS'])\n"
            "        (root / 'entered').write_text('yes')\n"
            "        deadline = time.monotonic() + 8\n"
            "        while not (root / 'release').exists() and time.monotonic() < deadline:\n"
            "            time.sleep(0.02)\n"
            "        if not (root / 'release').exists():\n"
            "            raise RuntimeError('fixture release timed out')\n"
            "        (root / 'completed').write_text('yes')\n"
            "        return fake_embed(text)\n"
            "    return {**expected_manifest('fake'), 'runtime': platform.python_version()}, infer\n")
        worker = self.start_manual(scripts, "--idle-seconds", "1")
        env = dict(self.env, PYTHONPATH=str(scripts))
        query = subprocess.Popen(
            [sys.executable, "-c", "import embedding_client; embedding_client.request('embed', 'test')"],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def cleanup_query():
            (marker / "release").write_text("yes")
            try:
                query.wait(timeout=5)
            except subprocess.TimeoutExpired:
                query.terminate()
                query.wait(timeout=5)
        self.addCleanup(cleanup_query)
        deadline = time.monotonic() + 4
        while not (marker / "entered").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue((marker / "entered").exists(), "inference was not admitted")
        time.sleep(1.5)
        self.assertIsNone(worker.poll(), "worker exited while inference was running")
        (marker / "release").write_text("yes")
        worker.wait(timeout=6)
        self.assertEqual(worker.returncode, 0)
        self.assertTrue((marker / "completed").exists())

    def test_uninstall_stops_owned_worker_and_preserves_user_data(self):
        root = Path(self.temp.name)
        paths = [root / "profile.json", root / "store.sqlite", root / "models" / "model.bin"]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"user-data-sentinel")
        self.env.update(ZMEM_DATA=str(root), ZMEM_STORE=str(paths[1]), ZMEM_MODELS_DIR=str(paths[2].parent))
        self.start()
        for _ in range(2):
            result = self.run_cli(SERVICE, "uninstall")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.supervisor.wait(timeout=8), 0)
        self.assertFalse((Path(self.env["ZMEM_EMBEDDING_WORKER_DIR"]) / "endpoint.json").exists())
        for path in paths:
            self.assertEqual(path.read_bytes(), b"user-data-sentinel")


if __name__ == "__main__":
    unittest.main()
