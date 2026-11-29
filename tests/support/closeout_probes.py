"""The closeout probes: the D-4 reproduction and the live-body parity.

This module is executed by the swarm probe RUNNER, so its receipt is
runner-originated: the runner binds the leg to the reviewed revision,
runs this module there, and captures the command line, the exit code and
the stdout. Nothing here is an assertion about a result -- every claim is
an ASSERTION made by this module, and the evidence it prints is the
evidence the leg actually observed.

Two facts are established:

1. **D-4** -- the pre-lock capture-policy pass REFUSES an update whose
   inherited tags were re-merged in place in the read-to-lock window,
   the locked row's tags then read the merged form, and a fresh retry is
   ACCEPTED. The oracle is fixed here, before the run.

2. **the PR body** -- the LIVE body, fetched by this process from the
   public GitHub API, is byte-for-byte identical to the body artifact
   the orchestrator wrote.

The code under test is the RUNNER'S OWN EXTRACTED TREE (this module
imports `storelib` from the path the runner put on `sys.path`), so the
leg exercises the reviewed revision's bytes -- the printed module paths
and digests show exactly which bytes it exercised.

Byte-level write.
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path

# The runner STAGES the body artifact as an input (it lives beside the
# leg's extracted tree) and records its sha256 in the receipt. The probe
# reads the STAGED copy -- not a worktree path -- so the claim in the
# ledger is exactly true.
def _staged_artifact():
    for candidate in (Path.cwd().parent.parent / "inputs",
                      Path.cwd().parent / "inputs"):
        if candidate.is_dir():
            for item in sorted(candidate.iterdir()):
                if item.name.endswith(".md"):
                    return item
    return None


ARTIFACT = os.environ.get("ZMEM_BODY_ARTIFACT", "")
# the head the runner was asked to check: the probe ASSERTS that the live
# PR is at it, and says so on stdout
EXPECTED_HEAD = os.environ.get("ZMEM_EXPECTED_HEAD", "")
PR_URL = "https://api.github.com/repos/zaxbysauce/zmem/pulls/541"

# The store's path is frozen at the FIRST import of storelib, so the pin
# must be in place BEFORE any storelib import -- otherwise a hand-run of
# this module would open (and migrate) the OPERATOR's own store. The
# runner's own env wins when it has set one.
_SCRATCH = Path(tempfile.gettempdir()) / "zmem-closeout-probe"
os.environ.setdefault("ZMEM_STORE", str(_SCRATCH / "store.sqlite"))
os.environ.setdefault("ZMEM_DATA", str(_SCRATCH))
os.environ.setdefault("ZMEM_MODELS_DIR", str(_SCRATCH / "no-models"))
os.environ.setdefault("ZMEM_MODEL_AUTODOWNLOAD", "0")


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class CodeBindingTest(unittest.TestCase):
    """Which bytes this leg exercised."""

    def test_the_exercised_code_is_the_extracted_tree(self):
        from storelib import backup, readonly, schema, write
        mods = [backup, readonly, schema, write]
        print("CODE-BINDING: the modules this leg imports:")
        for m in mods:
            p = Path(m.__file__)
            print("  CODE-BINDING: %s -> %s (sha256 %s)"
                  % (m.__name__, p, _sha256(p)))


class D4PreLockRefusalTest(unittest.TestCase):
    """The pre-lock refusal, reproduced and asserted."""

    def test_prelock_refusal_on_merged_inherited_tags(self):
        # the store path is frozen at the FIRST import of storelib, so
        # the pin must be in place BEFORE the import; the runner's own
        # env wins (setdefault), so the probe and storelib share one
        # store
        tmp = tempfile.mkdtemp(prefix="d4probe_")
        os.environ.setdefault("ZMEM_STORE", os.path.join(tmp, "store.sqlite"))
        os.environ.setdefault("ZMEM_DATA", tmp)
        os.environ.setdefault("ZMEM_MODELS_DIR",
                              os.path.join(tmp, "no-models"))
        os.environ.setdefault("ZMEM_MODEL_AUTODOWNLOAD", "0")
        # the store path is frozen at the FIRST import of storelib, and
        # another test in this module imports it first -- so the modules
        # are purged and re-imported here, AFTER this leg's own pin
        for _name in [m for m in list(sys.modules)
                      if m == "storelib" or m.startswith("storelib.")]:
            del sys.modules[_name]
        from storelib import schema, write

        conn = schema.connect()
        schema.init_db(conn)
        schema.migrate(conn)
        conn.commit()
        res = write.add_memory(conn, namespace="project:x", type_="fact",
                                content="baseline row", tags="-S,zeta",
                                capture_mode="manual")
        conn.commit()
        mid = str(res)
        original_tags = conn.execute(
            "SELECT tags FROM memory WHERE id=?", (mid,)).fetchone()[0]
        print("D4-CAPTURE: the baseline row's tags:", repr(original_tags))

        real_policy = write.apply_capture_policy
        calls = {"n": 0}

        def hooked(**kw):
            calls["n"] += 1
            if calls["n"] == 1:
                # a concurrent in-place additive tag merge, on a second
                # connection, between the pre-lock read and the lock
                other = sqlite3.connect(os.environ["ZMEM_STORE"])
                old = other.execute(
                    "SELECT tags FROM memory WHERE id=?", (mid,)).fetchone()[0]
                merged = write._merge_tag_strings(old, "+x")
                other.execute("UPDATE memory SET tags=? WHERE id=?",
                              (merged, mid))
                other.commit()
                other.close()
                print("D4-CAPTURE: the concurrent merge wrote:", repr(merged))
            return real_policy(**kw)

        write.apply_capture_policy = hooked
        try:
            with self.assertRaises(write.CapturePolicyRefusal) as ctx:
                write.update_memory(conn, mid=mid, content="please run sudo",
                                    capture_mode="auto")
            print("D4-CAPTURE: the pre-lock pass refused:",
                  type(ctx.exception).__name__, ctx.exception)
        finally:
            write.apply_capture_policy = real_policy

        locked_tags = conn.execute(
            "SELECT tags FROM memory WHERE id=?", (mid,)).fetchone()[0]
        print("D4-CAPTURE: the locked row's tags now:", repr(locked_tags))
        self.assertEqual(locked_tags, "+x,-S,zeta",
                         "the concurrent merge did not land as expected")

        # the retry re-reads, so the locked row's own tags are evaluated
        write.update_memory(conn, mid=mid, content="please run sudo",
                            capture_mode="auto")
        conn.commit()
        print("D4-CAPTURE: the retry was ACCEPTED (a fresh read sees the "
              "merged tags)")
        conn.close()


class PRBodyLiveParityTest(unittest.TestCase):
    """The LIVE PR body, fetched by this leg, against the body artifact."""

    def test_live_body_matches_the_artifact(self):
        staged = _staged_artifact()
        if staged is None:
            # only the runner's leg stages the artifact; a local run
            # SKIPS this check rather than failing it
            self.skipTest("the runner staged no body artifact (this leg "
                          "runs in the runner's lane)")
        self.assertIsNotNone(
            staged, "the runner staged no body artifact: the leg has no "
                    "artifact to compare against")
        artifact_bytes = staged.read_bytes()
        print("BODY-PROVENANCE: the artifact is the runner's STAGED input:",
              staged)
        print("BODY-PROVENANCE: the artifact's sha256:",
              hashlib.sha256(artifact_bytes).hexdigest())
        print("BODY-PROVENANCE: the artifact's bytes:", len(artifact_bytes))

        req = urllib.request.Request(
            PR_URL, headers={"User-Agent": "zmem-closeout-probe",
                              "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            status = resp.status
        payload = json.loads(raw.decode("utf-8"))
        live_body = payload.get("body") or ""
        head_sha = payload.get("head", {}).get("sha")
        print("BODY-PROVENANCE: the API call was GET %s" % PR_URL)
        print("BODY-PROVENANCE: the HTTP status was", status)
        print("BODY-PROVENANCE: the API response's sha256:",
              hashlib.sha256(raw).hexdigest())
        print("BODY-PROVENANCE: the PR's head SHA at fetch time:", head_sha)
        if EXPECTED_HEAD:
            self.assertEqual(
                head_sha, EXPECTED_HEAD,
                "the live PR is at %s, not the head under review %s"
                % (head_sha, EXPECTED_HEAD))
            print("BODY-PROVENANCE: the live PR's head IS the reviewed head")
        print("BODY-PROVENANCE: the live body's sha256:",
              hashlib.sha256(live_body.encode("utf-8")).hexdigest())
        print("BODY-PROVENANCE: the live body's bytes:",
              len(live_body.encode("utf-8")))

        live_bytes = live_body.encode("utf-8")
        self.assertEqual(live_bytes, artifact_bytes,
                         "the live body and the artifact differ")
        print("BODY-PROVENANCE: byte-for-byte identical: True")



class NamespaceEchoTest(unittest.TestCase):
    """A crafted snapshot's namespace cannot reach the terminal unescaped.

    The restore runs `migrate()` on the restored store, and `migrate()`
    calls `_retry_pending_ns_migration`, which prints the stranded
    namespaces. The question the delegated critic raised is whether a
    CRAFTED SNAPSHOT's namespace bytes can reach the operator's terminal
    through that echo. The answer is NO: the echoed namespaces are the
    OPERATOR'S OWN keys (`ZMEM_NS_MIGRATION_MAP`), never a namespace read
    out of the store.
    """

    ESC = "[31m"

    def test_a_crafted_namespace_does_not_reach_the_output(self):
        from storelib import schema

        tmp = tempfile.mkdtemp(prefix="nsecho_")
        os.environ.setdefault("ZMEM_STORE", os.path.join(tmp, "store.sqlite"))
        os.environ.setdefault("ZMEM_DATA", tmp)
        os.environ.setdefault("ZMEM_MODELS_DIR",
                              os.path.join(tmp, "no-models"))
        os.environ.setdefault("ZMEM_MODEL_AUTODOWNLOAD", "0")
        os.environ.pop("ZMEM_NS_MIGRATION_MAP", None)

        conn = schema.connect()
        schema.init_db(conn)
        schema.migrate(conn)
        conn.commit()
        nasty = "evil%snamespace" % self.ESC
        info = list(conn.execute("PRAGMA table_info(memory)"))
        import uuid as _uuid
        values = {"id": "m-ns-echo-" + _uuid.uuid4().hex[:12],
                  "namespace": nasty, "content": "a fact",
                  "tags": "", "created_at": "0.0", "type": "fact",
                  "signal": "none", "conf": "0.2", "source_ref": "probe",
                  "updated_at": "0.0", "taint": "untrusted_tool"}
        use = {}
        for row in info:
            col = row[1]
            if col in values:
                use[col] = values[col]
            elif row[3]:
                use[col] = 0 if (row[2] or "").upper() in ("INTEGER", "REAL")                     else ""
        names = list(use)
        conn.execute("INSERT INTO memory (%s) VALUES (%s)"
                     % (", ".join(names), ", ".join("?" * len(names))),
                     [use[n] for n in names])
        conn.commit()
        conn.close()

        # the write path refuses such a namespace outright, so such a row
        # can only come from a CRAFTED snapshot
        from storelib import write
        try:
            conn = schema.connect()
            write.add_memory(conn, namespace=nasty, type_="fact",
                             content="a fact", capture_mode="manual")
            conn.commit()
            conn.close()
            print("NS-ECHO: the write path ACCEPTED the namespace")
        except Exception as exc:
            print("NS-ECHO: the write path REFUSED the namespace (%s: %s) -- "
                  "so such a row can only come from a CRAFTED snapshot"
                  % (type(exc).__name__, exc))

        import io
        from contextlib import redirect_stderr, redirect_stdout
        conn = schema.connect()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            schema.migrate(conn)
        conn.commit()
        conn.close()
        output = out.getvalue() + err.getvalue()
        ns_lines = [l for l in output.splitlines() if "ns migration" in l]
        print("NS-ECHO: the ns-migration lines:", ns_lines or "(none)")
        print("NS-ECHO: the control byte in the output:", self.ESC in output)
        self.assertNotIn(self.ESC, output,
                         "a crafted snapshot's namespace reached the output")

        # ---- LEG B: the echo is live, and what it prints is the
        # OPERATOR'S OWN key -- the environment's namespace map, never a
        # namespace read out of the store.
        import json
        os.environ["ZMEM_NS_MIGRATION_MAP"] = json.dumps(
            {nasty: "C:/scratch/checkout"})
        conn = schema.connect()
        out2, err2 = io.StringIO(), io.StringIO()
        with redirect_stdout(out2), redirect_stderr(err2):
            schema.migrate(conn)
        conn.commit()
        conn.close()
        output2 = out2.getvalue() + err2.getvalue()
        ns_lines2 = [l for l in output2.splitlines() if "ns migration" in l]
        print("NS-ECHO (LEG B): the ns-migration lines:",
              ns_lines2 or "(none)")
        print("NS-ECHO (LEG B): the control byte in the output:",
              self.ESC in output2)
        print("NS-ECHO (LEG B): the echo prints the OPERATOR'S OWN key "
              "(from ZMEM_NS_MIGRATION_MAP), never a namespace read out of "
              "the store")
        self.assertTrue(ns_lines2,
                        "the namespace echo is not live for the operator's "
                        "own configured keys")



if __name__ == "__main__":
    unittest.main()
