import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest

from test_embedding_worker_lifecycle import LifecycleTestCase, SCRIPTS, parent_pid


class SharingTests(LifecycleTestCase):
    def test_concurrent_supervisor_waits_for_owner_readiness(self):
        root = Path(self.temp.name)
        scripts = root / "delayed-owner"
        scripts.mkdir()
        for source in SCRIPTS.glob("*.py"):
            shutil.copyfile(source, scripts / source.name)
        owner_loading = root / "owner-loading"
        release_owner = root / "release-owner"
        contender_waiting = root / "contender-waiting"
        (scripts / "embedding_runtime.py").write_text(
            "import os, time\n"
            "from pathlib import Path\n"
            "import embed_profiles, embedding_identity\n"
            "def load_backend():\n"
            "    loading, release = map(Path, (os.environ['ZMEM_TEST_LOADING'], os.environ['ZMEM_TEST_RELEASE']))\n"
            "    loading.touch()\n"
            "    deadline = time.monotonic() + 12\n"
            "    while not release.exists():\n"
            "        if time.monotonic() >= deadline:\n"
            "            raise RuntimeError('test owner release timed out')\n"
            "        time.sleep(0.02)\n"
            "    manifest = embedding_identity.expected_manifest('fake')\n"
            "    return {**manifest, 'runtime': 'test'}, embed_profiles.fake_embed\n",
            encoding="utf-8",
        )
        owner_env = dict(self.env, ZMEM_TEST_LOADING=str(owner_loading),
                         ZMEM_TEST_RELEASE=str(release_owner))
        owner_service = scripts / "embedding_service.py"
        self.supervisor = subprocess.Popen(
            [sys.executable, str(owner_service), "supervise", "--ready-seconds", "12",
             "--idle-seconds", "30", "--restart-limit", "0"],
            env=owner_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(release_owner.touch)
        self.wait_for_marker(owner_loading, self.supervisor)
        contender_program = (
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import embedding_service as svc\n"
            "original_status = svc.status\n"
            "def status(*args, **kwargs):\n"
            "    state = original_status(*args, **kwargs)\n"
            "    if state['status'] == 'unavailable':\n"
            "        Path(sys.argv[2]).touch()\n"
            "    return state\n"
            "svc.status = status\n"
            "raise SystemExit(svc.main(['supervise', '--ready-seconds', '5']))\n"
        )
        with subprocess.Popen(
            [sys.executable, "-c", contender_program, str(SCRIPTS), str(contender_waiting)],
            env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        ) as contender:
            try:
                self.wait_for_marker(contender_waiting, contender)
                release_owner.touch()
                stdout, stderr = contender.communicate(timeout=8)
                self.assertEqual(contender.returncode, 0, stderr)
                result = json.loads(stdout)
                self.assertEqual(result["status"], "already-running")
                current = self.status()
                self.assertEqual(result["worker_pid"], current["worker_pid"])
                self.assertEqual(result["generation"], current["generation"])
                self.assertEqual(parent_pid(current["worker_pid"]), self.supervisor.pid)
            finally:
                if contender.poll() is None:
                    contender.kill()
                    contender.wait(timeout=5)

    def wait_for_marker(self, marker, process):
        deadline = time.monotonic() + 6
        while not marker.is_file() and time.monotonic() < deadline:
            if process.poll() is not None:
                break
            time.sleep(0.02)
        self.assertTrue(marker.is_file(), f"process did not reach {marker.name}")

    def test_compatible_supervisor_reuses_endpoint_and_incompatible_cannot_stop_it(self):
        other_home = Path(self.temp.name) / "other-home"
        other_scripts = other_home / "cache" / "skills" / "memory" / "scripts"
        other_scripts.mkdir(parents=True)
        for source in SCRIPTS.glob("*.py"):
            shutil.copyfile(source, other_scripts / source.name)
        other_service = other_scripts / "embedding_service.py"
        other_env = dict(self.env, HOME=str(other_home), USERPROFILE=str(other_home))
        initial = self.start()
        self.assertTrue(initial["generation"])
        alternate_status = self.run_cli(other_service, "status", env=other_env)
        self.assertEqual(alternate_status.returncode, 0, alternate_status.stderr)
        observed = json.loads(alternate_status.stdout)
        self.assertEqual(observed["status"], "ready")
        self.assertEqual(observed["worker_pid"], initial["worker_pid"])
        self.assertEqual(observed["generation"], initial["generation"])
        duplicate = self.run_cli(other_service, "supervise", "--idle-seconds", "30",
                                 "--ready-seconds", "5", "--restart-limit", "1",
                                 env=other_env)
        self.assertEqual(duplicate.returncode, 0, duplicate.stderr)
        self.assertIn("already-running", duplicate.stdout)
        reused = json.loads(self.run_cli(other_service, "status", env=other_env).stdout)
        self.assertEqual(reused["status"], "ready")
        self.assertEqual(reused["worker_pid"], initial["worker_pid"])
        self.assertEqual(reused["generation"], initial["generation"])
        incompatible_env = dict(other_env, ZMEM_EMBED_PROFILE="minilm")
        incompatible_status = self.run_cli(other_service, "status", env=incompatible_env)
        self.assertEqual(json.loads(incompatible_status.stdout)["status"], "incompatible")
        incompatible = self.run_cli(other_service, "supervise", "--idle-seconds", "30",
                                    "--ready-seconds", "5", "--restart-limit", "1",
                                    env=incompatible_env)
        self.assertEqual(incompatible.returncode, 1)
        self.assertEqual(incompatible.stderr.strip(), "[zmem] embedding-service=incompatible")
        after = json.loads(self.run_cli(other_service, "status", env=other_env).stdout)
        self.assertEqual(after["status"], "ready")
        self.assertEqual(after["worker_pid"], initial["worker_pid"])
        self.assertEqual(after["generation"], initial["generation"])
        self.assertIsNone(self.supervisor.poll())


if __name__ == "__main__":
    unittest.main()
