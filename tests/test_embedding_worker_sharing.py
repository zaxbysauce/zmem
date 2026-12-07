import json
from pathlib import Path
import shutil
import unittest

from test_embedding_worker_lifecycle import LifecycleTestCase, SCRIPTS


class SharingTests(LifecycleTestCase):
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
        self.assertNotEqual(incompatible.returncode, 0)
        after = json.loads(self.run_cli(other_service, "status", env=other_env).stdout)
        self.assertEqual(after["status"], "ready")
        self.assertEqual(after["worker_pid"], initial["worker_pid"])
        self.assertEqual(after["generation"], initial["generation"])
        self.assertIsNone(self.supervisor.poll())


if __name__ == "__main__":
    unittest.main()
