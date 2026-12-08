"""Process-tree acceptance for the foreground embedding supervisor.

A disposable hook subtree exercises the exported launcher watchdog and its
native process-tree termination branches.
"""
import ctypes
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import time
import unittest

from test_embedding_worker_lifecycle import LifecycleTestCase, parent_pid


class WatchdogIsolationTests(LifecycleTestCase):
    def assert_owner_unchanged(self, original):
        current = self.status()
        self.assertEqual(current["status"], "ready")
        self.assertEqual(current["worker_pid"], original["worker_pid"])
        self.assertEqual(current["generation"], original["generation"])
        self.assertIsNone(self.supervisor.poll())
        self.assertEqual(parent_pid(current["worker_pid"]), self.supervisor.pid)

    def test_hook_tree_force_kill_does_not_kill_foreground_worker(self):
        owner = self.start()
        marker = Path(self.temp.name) / "hook-child.json"
        # The fixture writes its child's identity only after Popen succeeds.
        program = (
            "import json, pathlib, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "marker = pathlib.Path(sys.argv[1])\n"
            "temporary = marker.with_suffix('.tmp')\n"
            "temporary.write_text(json.dumps({'pid': child.pid}))\n"
            "temporary.replace(marker)\n"
            "child.wait()\n"
        )
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        hook = subprocess.Popen([sys.executable, "-c", program, str(marker)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, **options)
        killed = False
        child_handle = None
        kernel = None
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                self.assertIsNone(hook.poll(), "hook fixture exited before starting child")
                time.sleep(0.02)
            self.assertTrue(marker.exists(), "hook child did not start")
            child_pid = json.loads(marker.read_text())["pid"]
            self.assertEqual(parent_pid(child_pid), hook.pid)
            if os.name == "nt":
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
                kernel.OpenProcess.restype = ctypes.c_void_p
                kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
                kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
                child_handle = kernel.OpenProcess(0x100000, False, child_pid)
                self.assertTrue(child_handle, "could not retain owned child handle")
            else:
                self.assertEqual(os.getpgid(hook.pid), hook.pid)

            node = shutil.which("node")
            self.assertIsNotNone(node, "watchdog acceptance requires Node")
            launcher = Path(__file__).resolve().parents[1] / "hooks" / "zmem-launch.js"
            start_watchdog = (
                "const {startWatchdog} = require(process.argv[1]); "
                "startWatchdog({pid: Number(process.argv[2])}, 10, undefined, "
                "() => process.stdout.write('fired'));"
            )
            result = subprocess.run(
                [node, "-e", start_watchdog, str(launcher), str(hook.pid)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=8, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, b"fired")
            killed = True
            hook.wait(timeout=8)
            if os.name == "nt":
                self.assertEqual(kernel.WaitForSingleObject(child_handle, 8000), 0,
                                 "hook child survived taskkill /T")
            else:
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    try:
                        stat = (Path("/proc") / str(child_pid) / "stat").read_text()
                    except FileNotFoundError:
                        break
                    if stat.rsplit(")", 1)[1].split()[0] == "Z":
                        break
                    time.sleep(0.02)
                else:
                    self.fail("hook child survived killpg")
            self.assert_owner_unchanged(owner)
        finally:
            if not killed and hook.poll() is None:
                if os.name == "nt":
                    subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"),
                                    "/PID", str(hook.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=8, check=False)
                else:
                    os.killpg(hook.pid, signal.SIGKILL)
            if hook.poll() is None:
                hook.wait(timeout=8)
            if child_handle:
                kernel.CloseHandle(child_handle)

    def test_normal_hook_parent_exit_preserves_foreground_worker(self):
        owner = self.start()
        hook = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertEqual(hook.wait(timeout=5), 0)
            self.assert_owner_unchanged(owner)
        finally:
            if hook.poll() is None:
                hook.terminate()
                hook.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
