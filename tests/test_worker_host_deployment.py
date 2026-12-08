"""Lifecycle deployment through the three transactional refresh adapters.

The shared refresh fixture contains eight release-version manifests; only
Codex, Claude and ZCode have transactional refresh adapters. All destinations
and runtime directories here are temporary.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest import mock

import _store_guard  # noqa: F401
from test_refresh_hosts import (
    HOSTS, REPO_ROOT, VERSION, _RefreshFixtureMixin, _commit, _json_bytes,
    _write, aggregate, refresh_hosts, tree_hashes,
)


RUNTIME_FILES = (
    "embedding_service.py", "embedding_worker.py", "embedding_client.py",
    "embedding_runtime_dir.py", "embedding_identity.py", "embedding_runtime.py",
    "embedding_protocol.py", "embed_profiles.py", "schema_meta.py",
)
RUNTIME_DIR = Path("skills/memory/scripts")


class WorkerHostDeploymentTest(_RefreshFixtureMixin, unittest.TestCase):
    def setUp(self):
        self._fixture()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for name in RUNTIME_FILES:
            _write(self.checkout / RUNTIME_DIR / name,
                   (REPO_ROOT / RUNTIME_DIR / name).read_bytes())
        files = tree_hashes(self.checkout)
        _write(self.checkout / "release-manifest.json", _json_bytes({
            "version": VERSION, "algorithm": "sha256-crlf-norm",
            "files": files, "digest": aggregate(files),
        }))
        _commit(self.checkout)

    def _check_installed_runtime(self, report):
        self.assertEqual({row["host"] for row in report["hosts"]}, set(HOSTS))
        manifest = json.loads((self.checkout / "release-manifest.json").read_text())
        for name in RUNTIME_FILES:
            self.assertIn((RUNTIME_DIR / name).as_posix(), manifest["files"])
        for row in report["hosts"]:
            with self.subTest(host=row["host"]):
                installed = Path(row["cacheRoot"]) / RUNTIME_DIR
                for name in RUNTIME_FILES:
                    self.assertEqual((installed / name).read_bytes(),
                                     (self.checkout / RUNTIME_DIR / name).read_bytes())
                env = {key: value for key, value in os.environ.items()
                       if not key.startswith("ZMEM_") and key != "PYTHONPATH"}
                env["ZMEM_EMBEDDING_WORKER_DIR"] = str(self.tmp / (row["host"] + "-runtime"))
                env["HOME"] = str(self.home)
                env["USERPROFILE"] = str(self.home)
                cli = subprocess.run(
                    [sys.executable, str(installed / "embedding_service.py"), "status"],
                    cwd=self.tmp, env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(cli.returncode, 0, cli.stderr)
                self.assertIn(json.loads(cli.stdout)["status"], {"manual", "unavailable"})
                client = subprocess.run(
                    [sys.executable, "-c",
                     "import json,sys; sys.path.insert(0,sys.argv[1]); "
                     "import embedding_client as c; "
                     "print(json.dumps({'file':c.__file__, 'path':str(c.runtime_path()), "
                     "'available':c.availability_status()['available']}))", str(installed)],
                    cwd=self.tmp, env=env, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(client.returncode, 0, client.stderr)
                result = json.loads(client.stdout)
                self.assertEqual(Path(result["file"]).resolve(), (installed / "embedding_client.py").resolve())
                self.assertEqual(Path(result["path"]), Path(env["ZMEM_EMBEDDING_WORKER_DIR"]))
                self.assertFalse(result["available"])

    def test_refresh_installs_manifest_bound_runtime_and_executable_clients(self):
        self.assertEqual(self._main_status(*self._refresh_args()), 0)
        self._check_installed_runtime(self._report())

    def test_failed_later_cache_commit_rolls_back_every_host_runtime(self):
        self.assertEqual(self._main_status(*self._refresh_args()), 0)
        report = self._report()
        for row in report["hosts"]:
            (Path(row["cacheRoot"]) / RUNTIME_DIR / "embedding_client.py").write_bytes(b"# old client\n")
        before = self._state(report)
        before_tree = {str(p.relative_to(self.home)): ("dir", None) if p.is_dir()
                       else ("file", p.read_bytes()) for p in self.home.rglob("*")}
        claude = Path(next(row["cacheRoot"] for row in report["hosts"]
                           if row["host"] == "claude")).resolve()
        codex = Path(next(row["cacheRoot"] for row in report["hosts"]
                          if row["host"] == "codex")).resolve()
        replace = os.replace
        committed_codex = False
        fault_fired = False

        def fail_claude(src, dst):
            nonlocal committed_codex, fault_fired
            if Path(dst).resolve() == codex and Path(src).name.startswith(".zmem-refresh-codex-cache-"):
                result = replace(src, dst)
                committed_codex = True
                return result
            if (not fault_fired and Path(dst).resolve() == claude
                    and Path(src).name.startswith(".zmem-refresh-claude-cache-")):
                self.assertTrue(committed_codex, "Codex must commit before the injected failure")
                fault_fired = True
                raise OSError("injected lifecycle cache replacement failure")
            return replace(src, dst)

        with mock.patch.object(refresh_hosts.os, "replace", side_effect=fail_claude):
            self.assertNotEqual(self._main_status(*self._refresh_args()), 0)
        self.assertTrue(fault_fired, "the staged Claude commit must reach the injector")
        self.assertFalse(self._report()["ok"])
        self.assertEqual(self._state(report), before)
        after_tree = {str(p.relative_to(self.home)): ("dir", None) if p.is_dir()
                      else ("file", p.read_bytes()) for p in self.home.rglob("*")}
        self.assertEqual(after_tree, before_tree)


if __name__ == "__main__":
    unittest.main()
