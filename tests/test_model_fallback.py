"""Tests for Phase 10 (PLAN.md §7-P10): model out of git + graceful degradation.

Covers:
  - `embeddings.verify_checksum` / `_try_download_model`: checksum-verified
    lazy download, using a `file://` URL against a small local fixture — NEVER
    a real network fetch of the 90MB model. Confirms fail-open (no exception,
    no partial file left behind) on both a mismatched checksum and an
    unreachable URL.
  - `store.py`'s lexical (Jaccard) token-overlap helpers used by `consolidate`
    when embeddings are unavailable.
  - End-to-end model-absent behavior via the REAL store.py CLI: with
    ZMEM_MODELS_DIR pointed at an empty temp dir (no minilm.onnx) and
    ZMEM_MODEL_AUTODOWNLOAD=0 (no network), `recall` still returns rows via
    FTS5 and `consolidate` still merges near-duplicates via the lexical
    fallback — neither crashes.

Drives the REAL store.py CLI via subprocess against throwaway temp stores —
never the box store — and imports embeddings.py directly for the unit-level
checksum/download tests.

Run: python tests/test_model_fallback.py   (no pytest required — repo convention)
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STORE_PY = REPO_ROOT / "skills" / "memory" / "scripts" / "store.py"
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
PYTHON = sys.executable

sys.path.insert(0, str(SCRIPTS_DIR))
# Issue #125: pin the store/isolation env BEFORE importing store -- storelib
# freezes ZMEM_STORE at first import from the ambient env, so a module-top
# import could point an accidental connect() at the operator's ~/.zmem
# (issue #125 Tests contract: "Move the module's store import below the
# required isolation-variable setup").
_ISO_SCRATCH = tempfile.mkdtemp(prefix="zmem-fallback-iso-")
os.environ["ZMEM_STORE"] = os.path.join(_ISO_SCRATCH, "store.sqlite")
os.environ["ZMEM_DATA"] = _ISO_SCRATCH
os.environ["ZMEM_MODELS_DIR"] = os.path.join(_ISO_SCRATCH, "missing-models")
os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
import embeddings  # noqa: E402
import store  # noqa: E402


# Whether THIS interpreter has the embedding runtime installed. CI runs in a
# bare Python 3.11 without onnxruntime/tokenizers/numpy (the whole point of the
# degraded-mode suite), so tests that assert the file-level availability reasons
# ('ok' / 'model_file_missing' / 'tokenizer_missing') are only meaningful when
# the deps import — otherwise availability_status short-circuits to
# 'imports_missing' before the file checks. Behavior tests (the degraded warning,
# stats, doctor) accept either reason, since the degraded state is valid via
# both triggers (issue #22).
def _check_embedding_deps_importable() -> bool:
    for _mod in ("onnxruntime", "tokenizers", "numpy"):
        try:
            __import__(_mod)
        except Exception:
            return False
    return True


_EMBEDDING_DEPS_IMPORTABLE = _check_embedding_deps_importable()


def _run(args, env):
    return subprocess.run(
        [PYTHON, str(STORE_PY), *args],
        capture_output=True, text=True, env=env,
    )


class ChecksumAndDownloadTests(unittest.TestCase):
    """Unit tests for the lazy-download + checksum-verify helper. No network."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fixture = Path(self.tmp) / "fake_model_source.bin"
        self.fixture.write_bytes(b"not a real onnx model, just fixture bytes\x00" * 100)
        self.fixture_sha256 = embeddings._sha256_file(self.fixture)

    def test_verify_checksum_match(self):
        self.assertTrue(embeddings.verify_checksum(self.fixture, self.fixture_sha256))

    def test_verify_checksum_mismatch(self):
        self.assertFalse(embeddings.verify_checksum(self.fixture, "0" * 64))

    def test_verify_checksum_missing_file(self):
        missing = Path(self.tmp) / "does_not_exist.bin"
        self.assertFalse(embeddings.verify_checksum(missing, self.fixture_sha256))

    def test_download_succeeds_and_verifies_with_matching_checksum(self):
        """file:// URL stands in for the network — no real HTTP fetch."""
        dest = Path(self.tmp) / "downloaded" / "minilm.onnx"
        url = self.fixture.as_uri()
        ok = embeddings._try_download_model(dest, url=url, expected_sha256=self.fixture_sha256)
        self.assertTrue(ok)
        self.assertTrue(dest.is_file())
        self.assertEqual(embeddings._sha256_file(dest), self.fixture_sha256)
        # No leftover partial file.
        self.assertFalse(dest.with_suffix(dest.suffix + ".part").exists())

    def test_download_fails_open_on_checksum_mismatch(self):
        """A byte-for-byte different source must NOT be adopted, and must not
        raise or leave a partial/corrupt file at the destination."""
        other = Path(self.tmp) / "different_bytes.bin"
        other.write_bytes(b"totally different content" * 50)
        dest = Path(self.tmp) / "downloaded2" / "minilm.onnx"
        dest.parent.mkdir(parents=True)
        url = other.as_uri()
        # `other`'s bytes don't match `self.fixture_sha256` -> must fail open.
        ok = embeddings._try_download_model(dest, url=url, expected_sha256=self.fixture_sha256)
        self.assertFalse(ok)
        self.assertFalse(dest.is_file())
        self.assertFalse(dest.with_suffix(dest.suffix + ".part").exists())

    def test_download_fails_open_on_unreachable_url(self):
        dest = Path(self.tmp) / "downloaded3" / "minilm.onnx"
        ok = embeddings._try_download_model(dest, url="file:///no/such/path/model.onnx")
        self.assertFalse(ok)
        self.assertFalse(dest.is_file())

    def test_checksum_mismatch_prints_actionable_message(self):
        """On checksum mismatch the degrade path must explain WHY, not just
        silently return False (finding #2: honest/actionable failure mode)."""
        other = Path(self.tmp) / "different_bytes2.bin"
        other.write_bytes(b"totally different content" * 50)
        dest = Path(self.tmp) / "downloaded4" / "minilm.onnx"
        dest.parent.mkdir(parents=True)
        url = other.as_uri()

        import io
        from contextlib import redirect_stderr

        captured = io.StringIO()
        with redirect_stderr(captured):
            ok = embeddings._try_download_model(dest, url=url, expected_sha256=self.fixture_sha256)
        self.assertFalse(ok)
        message = captured.getvalue().lower()
        # The mismatch is announced as a failed checksum verification (the
        # message was made louder/more actionable in #37 L14: it now leads with
        # "WARNING: zmem embedding model unavailable" and names the expected
        # sha256 + the PLAN.md known-gap reference).
        self.assertIn("checksum verification", message)
        self.assertIn("no-embeddings", message)
        # Actionable: Tells the user how to fix it.
        self.assertIn("zmem_model_url", message)
        # The expected sha256 is surfaced so the operator can verify a replacement.
        self.assertIn(self.fixture_sha256, message)

    def test_redact_url_for_logging_strips_userinfo_and_query_values(self):
        """Unit-level: ZMEM_MODEL_URL can legitimately carry credentials
        (https://user:token@host/path) or presigned-style query tokens
        (?sig=...), and neither may ever reach a printed/logged message.
        Tests the helper directly (no network, no _try_download_model
        involved) since the URL below is not resolvable and must never
        actually be fetched."""
        secret_url = "https://user:secrettoken@example.com/model.onnx?sig=abc123"
        safe = embeddings._redact_url_for_logging(secret_url)
        self.assertNotIn("secrettoken", safe)
        self.assertNotIn("abc123", safe)
        # Stays actionable: scheme + host + path survive.
        self.assertIn("example.com", safe)
        self.assertIn("model.onnx", safe)

    def test_checksum_mismatch_message_redacts_url_credentials(self):
        """finding: the checksum-mismatch message must never leak credentials
        or query-string tokens from a hostile-looking ZMEM_MODEL_URL, when
        the real download-and-verify path (_try_download_model) hits a
        checksum mismatch. `https://user:token@host/...?sig=...` isn't a
        fetchable `file://` fixture, so urllib.request.urlopen is patched to
        serve fixture bytes regardless of the requested URL -- never a real
        network fetch, per repo convention -- while the credentialed/
        presigned URL string itself still flows through unchanged to the
        message-building code, exercising the exact path that runs in
        production."""
        dest = Path(self.tmp) / "downloaded_redact" / "minilm.onnx"
        other = Path(self.tmp) / "different_bytes3.bin"
        other.write_bytes(b"totally different content" * 50)  # mismatches self.fixture_sha256

        secret_url = "https://user:secrettoken@example.com/model.onnx?sig=abc123"

        import io
        import unittest.mock
        from contextlib import redirect_stderr

        class _FakeResponse:
            def __enter__(self):
                self._f = open(other, "rb")
                return self._f
            def __exit__(self, *a):
                self._f.close()

        captured = io.StringIO()
        with redirect_stderr(captured):
            with unittest.mock.patch("urllib.request.urlopen", return_value=_FakeResponse()):
                ok = embeddings._try_download_model(dest, url=secret_url, expected_sha256=self.fixture_sha256)
        self.assertFalse(ok)
        message = captured.getvalue()
        self.assertNotIn("secrettoken", message)
        self.assertNotIn("abc123", message)
        # Still actionable (message wording updated in #37 L14 to lead with
        # "WARNING: zmem embedding model unavailable" + "failed checksum
        # verification" rather than "checksum mismatch").
        self.assertIn("checksum verification", message.lower())
        self.assertIn("no-embeddings", message.lower())
        self.assertIn("zmem_model_url", message.lower())

    def test_concurrent_download_attempts_use_distinct_temp_files(self):
        """Two 'concurrent' download attempts (simulated sequentially here,
        per repo convention of never doing real network I/O) must not share
        the same intermediate .part path (finding #3)."""
        dest = Path(self.tmp) / "downloaded5" / "minilm.onnx"
        url = self.fixture.as_uri()

        seen_tmp_paths = []
        real_open = open

        def spy_open(path, *args, **kwargs):
            p = str(path)
            if p.endswith(".part") or ".part" in Path(p).name:
                seen_tmp_paths.append(p)
            return real_open(path, *args, **kwargs)

        import builtins

        orig_open = builtins.open
        builtins.open = spy_open
        try:
            ok1 = embeddings._try_download_model(dest, url=url, expected_sha256=self.fixture_sha256)
        finally:
            builtins.open = orig_open
        self.assertTrue(ok1)

        # Remove the result so a second attempt downloads again into a fresh
        # temp file, letting us compare the two temp paths used.
        dest.unlink()
        builtins.open = spy_open
        try:
            ok2 = embeddings._try_download_model(dest, url=url, expected_sha256=self.fixture_sha256)
        finally:
            builtins.open = orig_open
        self.assertTrue(ok2)

        # Each attempt opens its .part path twice (write, then checksum
        # read) -- dedupe to the distinct paths used per attempt.
        unique_paths = sorted(set(seen_tmp_paths))
        self.assertEqual(len(unique_paths), 2)
        # Both should embed the pid, proving uniqueness isn't purely random-luck.
        self.assertIn(str(os.getpid()), unique_paths[0])
        self.assertIn(str(os.getpid()), unique_paths[1])

    def test_second_download_skips_rename_if_already_present(self):
        """If a concurrent attempt already placed a verified-correct file at
        model_path, a later attempt must not error and must leave the
        already-correct file in place (finding #3's race-harmlessly clause)."""
        dest = Path(self.tmp) / "downloaded6" / "minilm.onnx"
        url = self.fixture.as_uri()
        ok1 = embeddings._try_download_model(dest, url=url, expected_sha256=self.fixture_sha256)
        self.assertTrue(ok1)
        mtime_before = dest.stat().st_mtime_ns

        ok2 = embeddings._try_download_model(dest, url=url, expected_sha256=self.fixture_sha256)
        self.assertTrue(ok2)
        self.assertEqual(embeddings._sha256_file(dest), self.fixture_sha256)
        # File wasn't churned (same underlying inode/mtime) since it already
        # existed and was correct.
        self.assertEqual(dest.stat().st_mtime_ns, mtime_before)


class AutodownloadDefaultTests(unittest.TestCase):
    """Finding #1: autodownload must be opt-in (default off), never
    opt-out, so ordinary store operations never make an unsolicited network
    call. Drives the real CLI so ZMEM_MODEL_AUTODOWNLOAD is genuinely unset,
    with the download target patched to a file:// fixture -- if the code
    attempted a download at all (even one that would 404/fail), a marker
    file gets written, so its absence proves no attempt was made."""

    def test_no_download_attempted_when_env_var_unset(self):
        tmp = tempfile.mkdtemp()
        models_dir = os.path.join(tmp, "no_model_here")
        os.makedirs(models_dir, exist_ok=True)
        marker = os.path.join(tmp, "download_attempted.marker")

        script = f'''
import sys
sys.path.insert(0, {str(SCRIPTS_DIR)!r})
import embeddings

_orig = embeddings._try_download_model
def _spy(*a, **k):
    open({marker!r}, "w").close()
    return _orig(*a, **k)
embeddings._try_download_model = _spy
embeddings._resolve_models_dir = lambda: __import__("pathlib").Path({models_dir!r})
embeddings._check_available()
'''
        env = {**os.environ}
        env.pop("ZMEM_MODEL_AUTODOWNLOAD", None)  # ensure genuinely unset
        r = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(
            os.path.exists(marker),
            "embeddings._check_available() attempted a download with "
            "ZMEM_MODEL_AUTODOWNLOAD unset -- autodownload must be opt-in, "
            "not opt-out (finding #1).",
        )


class LoadPathChecksumTests(unittest.TestCase):
    """#36 M15: the LOAD path (not just the download path) must verify the
    model's checksum before onnxruntime executes it. An attacker able to write
    to ZMEM_MODELS_DIR could otherwise swap in an arbitrary ONNX binary. A
    mismatch must fail OPEN to the degraded no-embeddings path, never execute
    the unverified model."""

    def setUp(self):
        if not _EMBEDDING_DEPS_IMPORTABLE:
            self.skipTest("embedding deps not installed (CI) — load-path gate "
                          "needs importable onnxruntime to be meaningful")
        self.tmp = tempfile.mkdtemp()

    def test_tampered_model_degrades_and_does_not_load(self):
        """A model file present but with the WRONG checksum must NOT be loaded
        by _ensure_loaded; _model_available flips to False and embed_text
        returns None (degraded), never executing the tampered binary."""
        d = Path(self.tmp) / "tampered"
        d.mkdir()
        # A model file that exists but does NOT match the pinned checksum.
        (d / "minilm.onnx").write_bytes(b"tampered model bytes that are wrong" * 50)
        # tokenizer.json present so _check_available's is_file() passes (the
        # gate we are testing is the checksum, set in _ensure_loaded).
        (d / "tokenizer.json").write_bytes(b"{}")
        env = {**os.environ, "ZMEM_MODELS_DIR": str(d),
               "ZMEM_MODEL_AUTODOWNLOAD": "0"}
        script = (
            "import sys\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import embeddings\n"
            "import onnxruntime  # ensure load is attempted\n"
            # _check_available sets _model_available=True (both files present);
            # the LOAD-path gate must then reject it on checksum mismatch.
            "print('available_before=', embeddings._check_available())\n"
            "embeddings._ensure_loaded()\n"
            "print('session=', embeddings._session)\n"
            "print('available_after=', embeddings._model_available)\n"
        )
        r = subprocess.run([PYTHON, "-c", script], capture_output=True,
                           text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        # The tampered model must NOT have been loaded into a session.
        self.assertIn("session= None", r.stdout, r.stdout + r.stderr)
        # And availability must have flipped to False (degraded).
        self.assertIn("available_after= False", r.stdout, r.stdout + r.stderr)

    def test_correct_checksum_model_loads(self):
        """A model file matching the pinned checksum IS loaded (the gate must
        not false-positive on a legitimate file). Only meaningful if the real
        minilm.onnx is present AND matches the pin; otherwise skip."""
        real_models = SCRIPTS_DIR.parent / "models"
        real_model = real_models / "minilm.onnx"
        if not real_model.is_file():
            self.skipTest("no real minilm.onnx on this box — skipping the "
                          "positive-load-path test")
        if not embeddings.verify_checksum(real_model):
            self.skipTest("on-disk minilm.onnx does not match the pinned "
                          "checksum (known: default builds differ) — the "
                          "positive path is exercised on the reference box")
        env = {**os.environ, "ZMEM_MODEL_AUTODOWNLOAD": "0"}
        # This child must resolve the real bundled/shared model, so scrub any
        # inherited ZMEM_MODELS_DIR (e.g. a module-scope pin leaked by another
        # suite under a single-process runner): if one leaked through, the child
        # would point at that dir and fail to load.
        env.pop("ZMEM_MODELS_DIR", None)
        script = (
            "import sys\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import embeddings\n"
            "embeddings._ensure_loaded()\n"
            "print('session_loaded=', embeddings._session is not None)\n"
        )
        r = subprocess.run([PYTHON, "-c", script], capture_output=True,
                           text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("session_loaded= True", r.stdout, r.stdout + r.stderr)

    def test_corrupt_tokenizer_fails_open_not_raises(self):
        """A load failure AFTER the checksum gate passes (e.g. onnxruntime
        can't parse a garbage model, or a corrupt tokenizer.json) must NOT
        raise through _ensure_loaded — it must fail OPEN to the degraded path,
        and availability_status must NOT report the model as healthy (cubic-1/2,
        reviewer NEEDS_REVISION).

        This genuinely exercises the post-checksum try/except: we write a fake
        model whose sha256 we patch into _MODEL_SHA256 (so the checksum gate
        PASSES), but whose bytes are garbage so InferenceSession raises → the
        new except branch fires."""
        d = Path(self.tmp) / "corrupttok"
        d.mkdir()
        fake_model = b"not a real onnx model " * 50
        tok_bytes = b"{}"  # present so _check_available passes
        (d / "minilm.onnx").write_bytes(fake_model)
        (d / "tokenizer.json").write_bytes(tok_bytes)
        fake_sha = embeddings._sha256_file(d / "minilm.onnx")
        fake_tok_sha = embeddings._sha256_file(d / "tokenizer.json")
        env = {**os.environ, "ZMEM_MODELS_DIR": str(d),
               "ZMEM_MODEL_AUTODOWNLOAD": "0"}
        # Patch _MODEL_SHA256 (and, since #418, _TOKENIZER_SHA256) so BOTH
        # checksum gates PASS on the fake bytes — forcing execution to reach
        # the InferenceSession load (which fails).
        script = (
            "import sys\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import embeddings\n"
            "import onnxruntime  # present so _check_available passes the import gate\n"
            f"embeddings._MODEL_SHA256 = {fake_sha!r}\n"  # checksum gate now passes
            f"embeddings._TOKENIZER_SHA256 = {fake_tok_sha!r}\n"  # #418 tokenizer gate passes
            "embeddings._ensure_loaded()\n"
            "print('raised= False')\n"
            "print('session=', embeddings._session)\n"
            "print('checksum_ok=', embeddings._model_checksum_ok)\n"
            "print('load_failed=', embeddings._model_load_failed)\n"
            "st = embeddings.availability_status()\n"
            "print('avail_reason=', st['reason'])\n"
            "print('avail_available=', st['available'])\n"
            "print('avail_checksum_ok=', st['checksum_ok'])\n"
            "print('avail_load_failed=', st['load_failed'])\n"
        )
        r = subprocess.run([PYTHON, "-c", script], capture_output=True,
                           text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("raised= False", r.stdout, r.stdout + r.stderr)
        # The load failed (garbage model) → session not loaded.
        self.assertIn("session= None", r.stdout, r.stdout + r.stderr)
        # Checksum gate PASSED (so checksum_ok is None — never set True because
        # the load threw before that line) but load_failed is True. availability
        # must report the distinct model_load_failed reason, NOT ok.
        self.assertIn("load_failed= True", r.stdout, r.stdout + r.stderr)
        self.assertIn("avail_available= False", r.stdout, r.stdout + r.stderr)
        self.assertIn("avail_reason= model_load_failed", r.stdout,
                      r.stdout + r.stderr)
        self.assertNotIn("avail_reason= ok", r.stdout,
                         "load-failed model must not report reason=ok")


class AvailabilityChecksumBoundaryTests(unittest.TestCase):
    """#39 E6 (test gap G-05): pin the boundary between the AVAILABILITY probe
    (presence-only, `_check_available`/`is_available`/`availability_status`) and
    the TRUSTWORTHINESS gate (checksum, enforced only in `_ensure_loaded`).

    The load-path checksum rejection is covered by LoadPathChecksumTests above.
    What is NOT pinned there: availability_status() reports a pre-existing model
    file as `available=True` with `checksum_ok=None` (not yet checked) — even
    when the file is tampered. This is a deliberate two-layer design: a short-
    lived CLI process that never embeds must not pay the checksum cost, and must
    not false-negative a legitimate-but-unchecked file. A future refactor that
    collapses the layers (checksum-gating availability, or reporting checksum_ok
    before any load) would break this invariant, so we pin it here."""

    def setUp(self):
        if not _EMBEDDING_DEPS_IMPORTABLE:
            self.skipTest("embedding deps not installed (CI) — the availability/"
                          "checksum boundary needs importable onnxruntime to reach "
                          "the file-existence checks")
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_model_files(self, model_bytes: bytes) -> Path:
        d = Path(self.tmp) / "models"
        d.mkdir(exist_ok=True)
        (d / "minilm.onnx").write_bytes(model_bytes)
        (d / "tokenizer.json").write_bytes(b"{}")
        return d

    def _availability_in_subprocess(self, models_dir: Path) -> dict:
        """Probe availability_status() in a FRESH interpreter so the module-level
        state (_model_checksum_ok=None, _model_load_failed=False, _model_available=None)
        is exactly what a short-lived CLI process sees before any embed."""
        script = (
            "import sys\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import embeddings\n"
            "import onnxruntime  # present so the import gate passes\n"
            "st = embeddings.availability_status()\n"
            "import json\n"
            "print('JSON=' + json.dumps(st))\n"
        )
        env = {**os.environ, "ZMEM_MODELS_DIR": str(models_dir),
               "ZMEM_MODEL_AUTODOWNLOAD": "0"}
        r = subprocess.run([PYTHON, "-c", script], capture_output=True,
                           text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        for line in r.stdout.splitlines():
            if line.startswith("JSON="):
                import json
                return json.loads(line[len("JSON="):])
        self.fail(f"no JSON= line in subprocess output: {r.stdout!r} / {r.stderr!r}")

    def test_availability_is_presence_only_before_any_load(self):
        """A pre-existing, UNTAMPERED-looking model file (correct shape, both
        files present, deps importable) is reported available=True with
        checksum_ok=None — the availability probe does NOT checksum."""
        d = self._write_model_files(b"fake-but-present model bytes" * 50)
        st = self._availability_in_subprocess(d)
        self.assertTrue(st["available"], f"expected available=True, got {st}")
        self.assertEqual(st["reason"], "ok", st)
        self.assertTrue(st["model_file"], st)
        self.assertTrue(st["tokenizer_file"], st)
        # The key invariant: availability does NOT checksum before any load.
        self.assertIsNone(st["checksum_ok"],
                          "checksum_ok must be None before any load attempt — "
                          "availability is presence-only (G-05 boundary)")
        self.assertFalse(st["load_failed"], st)

    def test_availability_reports_tampered_file_as_present_before_load(self):
        """The boundary invariant, stressed: a TAMPERED model file (wrong
        checksum) is STILL reported available=True / model_file=True /
        checksum_ok=None by the availability probe, because availability only
        checks file existence. The checksum gate fires separately on the load
        path (tested in LoadPathChecksumTests). Pinning this prevents a refactor
        that collapses availability and trustworthiness."""
        d = self._write_model_files(b"tampered model bytes that are wrong" * 50)
        st = self._availability_in_subprocess(d)
        # File exists → availability reports present, even though checksum is wrong.
        self.assertTrue(st["model_file"], st)
        # Before any load, availability has not checksummed → still 'ok' shape.
        self.assertTrue(st["available"],
                        "availability is presence-only: a tampered-but-present "
                        f"file is available=True before any load. got {st}")
        self.assertEqual(st["reason"], "ok", st)
        # checksum_ok is None (not False) because NO load has run in this fresh
        # process. _ensure_loaded is what would flip it to False.
        self.assertIsNone(st["checksum_ok"], st)


class AvailabilityChecksumBoundaryDepsAbsentTests(unittest.TestCase):
    """#39 E6 / PRR-007: a CI-RUNNABLE (deps-absent) pin for the
    availability/checksum boundary. When embedding deps are NOT importable
    (the CI state), availability_status() short-circuits to
    reason='imports_missing' / available=False — but the key boundary
    invariant still holds: checksum_ok is None (availability NEVER checksums,
    even in the degraded state). This runs in CI (no skip), complementing the
    deps-present tests above which only run on a dev box."""

    def test_checksum_ok_is_none_when_deps_absent(self):
        """availability_status() must report checksum_ok=None when deps are
        absent — the availability probe never checksums, so the two-layer
        boundary holds even in the imports-missing state. available=False
        because imports are missing (NOT because of a checksum)."""
        st = embeddings.availability_status()
        # The boundary invariant: availability does not checksum.
        self.assertIsNone(st["checksum_ok"],
                          "checksum_ok must be None — availability is presence-"
                          "only and never checksums, even when deps are absent")
        # When deps are absent, the reason is imports_missing (not a checksum
        # or file problem). This is the deps-absent shape.
        if not _EMBEDDING_DEPS_IMPORTABLE:
            self.assertFalse(st["available"], st)
            self.assertEqual(st["reason"], "imports_missing", st)


class LexicalHelperTests(unittest.TestCase):
    """Unit tests for store.py's Jaccard token-overlap clustering helpers."""

    def test_tokenize_drops_stopwords_and_short_tokens(self):
        toks = store._lexical_tokens("The build is a fast one, and it is on time")
        self.assertNotIn("the", toks)
        self.assertNotIn("is", toks)
        self.assertNotIn("a", toks)
        self.assertIn("build", toks)
        self.assertIn("fast", toks)
        self.assertIn("time", toks)

    def test_similarity_identical_high(self):
        a = store._lexical_tokens("pytest tracebacks concise flag build pipeline")
        b = store._lexical_tokens("pytest tracebacks concise flag build pipeline")
        self.assertEqual(store._lexical_similarity(a, b), 1.0)

    def test_similarity_unrelated_low(self):
        a = store._lexical_tokens("pytest tracebacks concise flag build pipeline")
        b = store._lexical_tokens("database indexing strategies query planner")
        self.assertEqual(store._lexical_similarity(a, b), 0.0)

    def test_similarity_empty_is_zero(self):
        self.assertEqual(store._lexical_similarity(set(), {"x"}), 0.0)
        self.assertEqual(store._lexical_similarity(set(), set()), 0.0)


class ModelAbsentEndToEndTests(unittest.TestCase):
    """Drives the real CLI with the model path forced absent (ZMEM_MODELS_DIR
    pointed at an empty temp dir) and network downloads disabled. Confirms the
    Phase-10 guarantee: recall (FTS5) and consolidate (lexical fallback) both
    keep working, no crash, no embeddings involved."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store_path = os.path.join(self.tmp, "store.sqlite")
        self.empty_models_dir = os.path.join(self.tmp, "no_model_here")
        os.makedirs(self.empty_models_dir, exist_ok=True)
        self.env = {
            **os.environ,
            "ZMEM_STORE": self.store_path,
            "ZMEM_MODELS_DIR": self.empty_models_dir,
            "ZMEM_MODEL_AUTODOWNLOAD": "0",  # never hit the network in tests
        }
        r = _run(["init"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def _add(self, content, confidence="0.9"):
        r = _run(
            ["add", "--namespace", "project:modelfallbacktest", "--type", "fact",
             "--content", content, "--signal", "test", "--confidence", confidence],
            self.env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def test_recall_works_without_model(self):
        self._add("Always run pytest with the --tb=short flag for concise tracebacks")
        r = _run(
            ["recall", "--query", "pytest tracebacks", "--namespace", "project:modelfallbacktest", "--json"],
            self.env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        parsed = json.loads(r.stdout)
        # v13 (issue #65, 10.8): read --json emits the envelope.
        results = parsed["results"] if isinstance(parsed, dict) else parsed
        self.assertTrue(len(results) >= 1, f"expected FTS5 recall hit, got: {r.stdout}")
        self.assertIn("tb=short", results[0]["content"])
        # Sanity: added row was never embedded (no model to embed with).
        self.assertNotIn("embedded", r.stderr + r.stdout)

    def test_consolidate_merges_via_lexical_fallback_without_model(self):
        self._add("The build pipeline uses pytest with the --tb=short flag for concise tracebacks")
        self._add("The build pipeline uses pytest with the --tb=short flag for concise output", "0.85")
        self._add("Completely unrelated memory about database indexing strategies", "0.7")

        r = _run(["consolidate", "--namespace", "project:modelfallbacktest"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lexical", r.stderr.lower())
        self.assertIn("merged 1", r.stdout)

        r = _run(["list", "--namespace", "project:modelfallbacktest"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        # 3 added, 1 absorbed -> 2 live.
        live_lines = [l for l in r.stdout.splitlines() if l.startswith("[") and " live " in l]
        self.assertEqual(len(live_lines), 2, r.stdout)

    def test_no_crash_and_no_download_attempted(self):
        """With autodownload disabled and no model file, embeddings.is_available()
        must be False and nothing should attempt a network call (verified
        indirectly: the add/recall/consolidate calls above all return 0 with
        ZMEM_MODEL_AUTODOWNLOAD=0 and no model present)."""
        r = _run(
            ["add", "--namespace", "project:modelfallbacktest", "--type", "fact",
             "--content", "sanity check row", "--signal", "test"],
            self.env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)


class AvailabilityStatusTests(unittest.TestCase):
    """Unit tests for embeddings.availability_status() — the structured,
    shallow, never-raising diagnostic added for issue #22. Drives the function
    directly (no CLI, no network) with temp dirs + import monkeypatching."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _status_with(self, models_dir, fake_imports_ok=True):
        """Probe availability_status against a controlled models_dir, optionally
        simulating missing imports by monkeypatching __import__."""
        env = {**os.environ, "ZMEM_MODELS_DIR": models_dir}
        script = (
            "import sys, os, json\n"
            f"os.environ.update({env!r})\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import embeddings\n"
            f"print(json.dumps(embeddings.availability_status()))\n"
        )
        if not fake_imports_ok:
            # Force the three embedding imports to fail inside the child process
            # by inserting a blocking meta_path finder BEFORE probing, so the
            # 'imports_missing' reason is exercised without uninstalling the
            # real packages from this interpreter.
            script = (
                "import sys, importlib.abc, importlib.machinery\n"
                "class _Block(importlib.abc.MetaPathFinder):\n"
                "    def find_spec(self, fullname, path, target=None):\n"
                "        if fullname in ('onnxruntime','tokenizers','numpy'):\n"
                "            raise ImportError('blocked for test')\n"
                "        return None\n"
                "sys.meta_path.insert(0, _Block())\n"
            ) + script
        r = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip())

    def test_status_reports_ok_when_model_and_tokenizer_present(self):
        """A dir with both files + importable deps reports reason='ok'."""
        if not _EMBEDDING_DEPS_IMPORTABLE:
            self.skipTest("embedding deps not installed in this interpreter "
                          "(CI runs without them) — file-level 'ok' reason "
                          "requires importable deps")
        d = Path(self.tmp) / "full"
        d.mkdir()
        (d / "minilm.onnx").write_bytes(b"x")
        (d / "tokenizer.json").write_bytes(b"x")
        st = self._status_with(str(d))
        self.assertTrue(st["available"])
        self.assertEqual(st["reason"], "ok")
        self.assertEqual(st["missing_imports"], [])
        self.assertTrue(st["model_file"])
        self.assertTrue(st["tokenizer_file"])
        self.assertTrue(st["models_dir"])

    def test_status_reports_model_file_missing(self):
        """Tokenizer present, model absent -> reason='model_file_missing'
        (only reachable when the deps ARE importable; in a bare CI interpreter
        the imports_missing reason short-circuits first)."""
        if not _EMBEDDING_DEPS_IMPORTABLE:
            self.skipTest("embedding deps not installed in this interpreter "
                          "(CI runs without them) — the file-level reasons are "
                          "unreachable until imports succeed")
        d = Path(self.tmp) / "notok"
        d.mkdir()
        (d / "tokenizer.json").write_bytes(b"x")
        st = self._status_with(str(d))
        self.assertFalse(st["available"])
        self.assertEqual(st["reason"], "model_file_missing")
        self.assertFalse(st["model_file"])
        self.assertTrue(st["tokenizer_file"])

    def test_status_reports_tokenizer_missing(self):
        """Model present, tokenizer absent -> reason='tokenizer_missing'
        (deps must be importable; see test_status_reports_model_file_missing)."""
        if not _EMBEDDING_DEPS_IMPORTABLE:
            self.skipTest("embedding deps not installed in this interpreter "
                          "(CI runs without them) — the file-level reasons are "
                          "unreachable until imports succeed")
        d = Path(self.tmp) / "notok2"
        d.mkdir()
        (d / "minilm.onnx").write_bytes(b"x")
        st = self._status_with(str(d))
        self.assertFalse(st["available"])
        self.assertEqual(st["reason"], "tokenizer_missing")
        self.assertTrue(st["model_file"])
        self.assertFalse(st["tokenizer_file"])

    def test_status_reports_imports_missing_with_list(self):
        """When the runtime deps can't import, reason='imports_missing' and
        missing_imports lists which of onnxruntime/tokenizers/numpy failed.
        This case is the CI/bare-interpreter default and one of issue #22's
        two triggers — so it MUST be exercised regardless of whether the host
        interpreter has the deps."""
        d = Path(self.tmp) / "imports"
        d.mkdir()
        (d / "minilm.onnx").write_bytes(b"x")
        (d / "tokenizer.json").write_bytes(b"x")
        st = self._status_with(str(d), fake_imports_ok=False)
        self.assertFalse(st["available"])
        self.assertEqual(st["reason"], "imports_missing")
        self.assertEqual(
            sorted(st["missing_imports"]), ["numpy", "onnxruntime", "tokenizers"]
        )
        # Files are still reported as present even when imports fail — status is
        # an honest snapshot of both axes, not a single collapsed bool.
        self.assertTrue(st["model_file"])

    def test_status_unavailable_when_deps_absent(self):
        """In a bare interpreter (e.g. CI) the status must report unavailable
        with reason='imports_missing', naming the missing modules — this is the
        default CI outcome and one of issue #22's triggers. On equipped hosts
        run this exact test in a bare interpreter, keeping the in-process probe.

        Does NOT hard-code the full set of three: a partial install (e.g. only
        numpy missing, which also breaks onnxruntime's import) reports a subset.
        Asserts the reason is imports_missing, at least one module is reported,
        and every reported module is one of the three candidates."""
        if _EMBEDDING_DEPS_IMPORTABLE:
            self.assertFalse(sys.flags.no_site, "bare Python still imports embedding dependencies")
            child = subprocess.run(
                [sys.executable, "-E", "-S", "-X", "utf8", __file__, "-v",
                 f"{type(self).__name__}.{self._testMethodName}"],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertIn("Ran 1 test in ", child.stderr)
            self.assertEqual(child.stderr.strip().splitlines()[-1], "OK", child.stderr)
            return
        d = Path(self.tmp) / "bare"
        d.mkdir()
        os.environ["ZMEM_MODELS_DIR"] = str(d)
        try:
            st = embeddings.availability_status()
        finally:
            os.environ.pop("ZMEM_MODELS_DIR", None)
        self.assertFalse(st["available"])
        self.assertEqual(st["reason"], "imports_missing")
        candidates = {"numpy", "onnxruntime", "tokenizers"}
        reported = set(st["missing_imports"])
        self.assertTrue(
            reported,
            "missing_imports should name at least one module when "
            "reason=imports_missing",
        )
        self.assertTrue(
            reported.issubset(candidates),
            f"reported modules {reported} should be a subset of the three "
            f"embedding candidates {candidates}",
        )

    def test_status_never_raises_on_bad_models_dir(self):
        """availability_status must never raise — point it at a path that does
        not exist; it should report unavailable, not crash. The reason depends
        on whether deps import (imports_missing in a bare interpreter, else a
        file reason)."""
        st = self._status_with(os.path.join(self.tmp, "does_not_exist"))
        self.assertFalse(st["available"])
        self.assertIn(st["reason"],
                      ("imports_missing", "model_file_missing", "tokenizer_missing"))
        self.assertFalse(st["model_file"])


class DegradedAddWarningTests(unittest.TestCase):
    """Issue #22: a degraded `add` (no model / no imports) must emit a
    one-time-per-process, actionable stderr warning naming the reason and the
    resolved models_dir. Drives the real CLI in a subprocess with the model
    forced absent, per repo convention."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store_path = os.path.join(self.tmp, "store.sqlite")
        self.empty_models_dir = os.path.join(self.tmp, "no_model_here")
        os.makedirs(self.empty_models_dir, exist_ok=True)
        self.env = {
            **os.environ,
            "ZMEM_STORE": self.store_path,
            "ZMEM_MODELS_DIR": self.empty_models_dir,
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            # PR #306 hermeticity: an ambient ZMEM_EMBED_PROFILE (e.g. `fake`
            # exported in a developer shell) makes the lane NON-degraded and
            # silently flips this whole class's premise. Pin the default
            # profile the way the canary's build_child_env does — precedent:
            # tests/test_doctor.py's _report pops ZMEM_EMBED_PROFILE.
            "ZMEM_EMBED_PROFILE": "minilm",
        }
        r = _run(["init"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def _add(self, content):
        return _run(
            ["add", "--namespace", "project:degradedwarn", "--type", "fact",
             "--content", content, "--signal", "test"],
            self.env,
        )

    def test_degraded_add_emits_actionable_warning(self):
        r = self._add("a live lesson that should have been embedded")
        self.assertEqual(r.returncode, 0, r.stderr)
        err = r.stderr.lower()
        self.assertIn("warning", err)
        self.assertIn("without an embedding", err)
        # Names a reason — either trigger is valid (issue #22 has TWO:
        # missing model file when deps are present, OR missing imports in a bare
        # interpreter like CI). The point is the warning names A reason.
        self.assertTrue(
            "model_file_missing" in err or "imports_missing" in err
            or "tokenizer_missing" in err,
            f"warning should name an availability reason, got: {r.stderr}",
        )
        # Names the resolved models dir (the empty temp dir).
        self.assertIn(self.empty_models_dir.lower(), err)
        # Actionable: points at a remedy.
        self.assertTrue(
            "zmem_model_url" in err or "reembed" in err or "minilm.onnx" in err,
            f"warning should be actionable, got: {r.stderr}",
        )
        # The add still succeeded (degraded is a supported state).
        self.assertIn("[zmem] added memory", r.stdout)

    def test_missing_runtime_add_warns_and_health_counts_row(self):
        env = {
            **self.env,
            "ZMEM_DATA": self.tmp,
            "ZMEM_WRITE_EMBEDDING_WORKER": "0",
        }
        # Exercise the real local absence probe even on hosts with ONNX installed.
        driver = (
            "import sys\n"
            "sys.modules['onnxruntime'] = None\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import store\n"
            "store.main()\n"
        )
        result = subprocess.run(
            [PYTHON, "-c", driver, "add", "--namespace", "project:degradedwarn",
             "--type", "fact", "--content", "an assetless warning regression",
             "--signal", "test", "--json"],
            env=env, text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        added = json.loads(result.stdout)
        self.assertIn(
            ("embedding_unavailable", "imports_missing"),
            [(warning.get("type"), warning.get("reason")) for warning in added["warnings"]],
        )
        health = _run(["embedding-health", "--json"], env)
        self.assertEqual(health.returncode, 0, health.stderr)
        self.assertEqual(json.loads(health.stdout)["unembedded_backlog"], 1)

    def test_missing_embeddings_module_warns_on_add_and_update(self):
        env = {**self.env, "ZMEM_DATA": self.tmp, "ZMEM_WRITE_EMBEDDING_WORKER": "0"}
        driver = (
            "import sys\n"
            "sys.modules['embeddings'] = None\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import store\n"
            "store.main()\n"
        )

        def run(*args):
            result = subprocess.run(
                [PYTHON, "-c", driver, *args, "--json"], env=env, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        add_args = ("add", "--namespace", "project:degradedwarn", "--type", "fact",
                    "--content", "a local note without the embedding module", "--signal", "test")
        added = run(*add_args)
        duplicate = run(*add_args)
        updated = run("update", "--id", added["id"], "--content", "a revised note", "--no-dedup")
        self.assertEqual(duplicate["id"], added["id"])
        self.assertTrue(updated["created_new"])
        self.assertNotEqual(updated["id"], added["id"])
        for result, reasons in [(added, ["imports_missing"]), (duplicate, []), (updated, ["imports_missing"])]:
            self.assertEqual([w["reason"] for w in result["warnings"] if w["type"] == "embedding_unavailable"],
                             reasons)

    def test_embedding_warning_reason_and_recovery_contract(self):
        from storelib.prepared_embedding import PreparedEmbedding
        from storelib.write import _append_embedding_unavailable

        cases = {
            "minilm": ("imports_missing", "model_file_missing", "tokenizer_missing", "model_checksum_mismatch"),
            "managed": ("managed_provider_unavailable", "local_inference_lease_unavailable", "imports_missing"),
        }
        for profile, reasons in cases.items():
            for reason in reasons:
                with self.subTest(profile=profile, reason=reason):
                    prepared = PreparedEmbedding("test note", "test note", profile, None,
                                                 {"available": False, "reason": reason})
                    warnings = []
                    _append_embedding_unavailable(warnings, prepared)
                    self.assertEqual([(w["type"], w["reason"]) for w in warnings],
                                     [("embedding_unavailable", reason)])
                    command = ("reembed --all --profile managed --confirm" if profile == "managed"
                               else "reembed to backfill")
                    self.assertIn(command, warnings[0]["message"])
                    if profile == "managed" and reason == "imports_missing":
                        self.assertIn(
                            "Managed inference was skipped because the embeddings module could not be imported.",
                            warnings[0]["message"],
                        )

        warnings = []
        deferred = PreparedEmbedding("test note", "test note", "managed", None,
                                     {"available": False, "reason": "managed_ingest"})
        _append_embedding_unavailable(warnings, deferred)
        self.assertEqual(warnings, [])

    def test_warning_fires_once_per_process(self):
        """Two adds in ONE store.py invocation must warn exactly once. The CLI
        services one add per process, so we run a small in-process driver that
        calls add_memory() twice (the real insert path that fires the insert-site
        guard) and counts warnings on stderr."""
        script = (
            "import sys, os, sqlite3\n"
            f"os.environ.update({self.env!r})\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import store\n"
            "import storelib\n"
            f"conn = sqlite3.connect({self.store_path!r})\n"
            "conn.row_factory = sqlite3.Row\n"
            "storelib.write._degraded_embedding_warned = False\n"
            "store.add_memory(conn, namespace='project:oncewarn', type_='fact', "
            "content='first live content here', signal='test')\n"
            "store.add_memory(conn, namespace='project:oncewarn', type_='fact', "
            "content='second live content here distinct', signal='test')\n"
        )
        r = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        # Exactly one warning line for two inserts.
        self.assertEqual(r.stderr.count("WARNING: memory stored without an embedding"), 1)

    def test_duplicate_add_does_not_consume_warning(self):
        """A duplicate add (exact-match dedup hit) inserts NO new row, so it must
        NOT consume the one-time-per-process warning — the next genuinely new
        unembedded row in the same process must still be surfaced. Regression
        guard for the fix that moved the warning from _detect_duplicate (which
        runs before dedup resolution) to the live-row insert sites.

        Discriminating sequence (fails on the pre-fix buggy code): PRE-SEED row A
        in a separate process, then in a FRESH process do add(A) [dup, must NOT
        warn] followed by add(B) [new, MUST warn]. Pre-fix, the dup-first add
        warned inside _detect_duplicate and consumed the flag, so add(B) was
        silent. Post-fix, the dup emits no warning and add(B) warns. The decisive
        assertion is that the dup add alone leaves the flag False (proven by the
        DUP_CONSUMED_FLAG marker) — which only holds post-fix."""
        # Pre-seed row A in its own process (it warns there, then the process
        # exits — irrelevant to the flag in the next process).
        self._add("a duplicate candidate row")
        # Fresh process: dup-first, then a genuinely new row. Emit a marker
        # AFTER the dup add (before the new add) showing whether the flag was set.
        script = (
            "import sys, os, sqlite3\n"
            f"os.environ.update({self.env!r})\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import store\n"
            "import storelib\n"
            f"conn = sqlite3.connect({self.store_path!r})\n"
            "conn.row_factory = sqlite3.Row\n"
            "storelib.write._degraded_embedding_warned = False\n"
            "# Duplicate of the pre-seeded row — inserts nothing, must NOT warn.\n"
            "store.add_memory(conn, namespace='project:degradedwarn', type_='fact', "
            "content='a duplicate candidate row', signal='test')\n"
            "# Probe the flag RIGHT AFTER the dup add, before the new add.\n"
            "sys.stderr.write('DUP_CONSUMED_FLAG=' + "
            "str(storelib.write._degraded_embedding_warned) + chr(10))\n"
            "# Genuinely new row — must still warn (flag was not consumed by the dup).\n"
            "store.add_memory(conn, namespace='project:degradedwarn', type_='fact', "
            "content='a genuinely new distinct row', signal='test')\n"
        )
        r = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        # The duplicate add must NOT have consumed the flag. Pre-fix, the dup
        # would have set the flag in _detect_duplicate (DUP_CONSUMED_FLAG=True),
        # and the new row B would be silent. Post-fix the flag stays False after
        # the dup, so B warns.
        self.assertIn(
            "DUP_CONSUMED_FLAG=False", r.stderr,
            "the duplicate add consumed the warning flag — pre-fix bug. "
            f"stderr: {r.stderr}",
        )
        # Exactly one warning total, attributable to row B's insert (not the dup).
        self.assertEqual(
            r.stderr.count("WARNING: memory stored without an embedding"), 1,
            f"expected exactly one warning (from the new row insert), got: {r.stderr}",
        )

    def test_empty_content_add_does_not_warn(self):
        """Empty/whitespace content produces no embedding by design (embed_text
        short-circuits) and must NOT trip the degradation warning."""
        r = self._add("   ")
        # The store rejects empty content, but either way the degradation
        # warning must not appear.
        self.assertNotIn("without an embedding", r.stderr.lower())

    def test_warning_does_not_trigger_download(self):
        """The warning path reads availability_status() (presence-only) and must
        not cause a network download attempt (autodownload stays opt-in).
        Exercises the real insert path (add_memory) that fires the warning."""
        marker = os.path.join(self.tmp, "download_attempted.marker")
        script = (
            "import sys, os\n"
            f"os.environ.update({self.env!r})\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import embeddings, store\n"
            "_orig = embeddings._try_download_model\n"
            f"def _spy(*a, **k):\n"
            f"    open({marker!r}, 'w').close()\n"
            "    return _orig(*a, **k)\n"
            "embeddings._try_download_model = _spy\n"
            "import sqlite3\n"
            f"conn = sqlite3.connect({self.store_path!r})\n"
            "conn.row_factory = sqlite3.Row\n"
            "store.add_memory(conn, namespace='project:dltest', type_='fact', "
            "content='content that lands unembedded', signal='test')\n"
        )
        r = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(
            os.path.exists(marker),
            "the degraded-warning path triggered a download attempt — "
            "availability_status() must be presence-only.",
        )

    # ------------------------------------------------------------------
    # Issue #131: the once-per-data-dir embedding-degradation sentinel.
    # Every test below pins ZMEM_STORE+ZMEM_DATA+ZMEM_MODELS_DIR+
    # ZMEM_MODEL_AUTODOWNLOAD on its own throwaway scratch — never the box
    # store — per the suite's isolation contract.
    # ------------------------------------------------------------------

    def _notice_path(self, data_dir):
        return Path(data_dir) / embeddings.DEGRADED_NOTICE_NAME

    def _assert_canonical_notice(self, raw: bytes, reason: str):
        """The sentinel's byte contract: exactly the canonical 4 lines, LF
        only (no CRLF ever — the writer passes O_BINARY on Windows)."""
        self.assertNotIn(b"\r", raw, "notice must be LF-only bytes")
        lines = raw.decode("utf-8").split("\n")
        self.assertEqual(lines[-1], "", "notice must end with a newline")
        self.assertEqual(len(lines), 5, f"exactly 4 newline-terminated lines, got {raw!r}")
        self.assertEqual(lines[0], f"reason={reason}")
        self.assertTrue(lines[1].startswith("models_dir="), raw)
        self.assertEqual(lines[2], "profile=minilm")
        self.assertTrue(lines[3].startswith("timestamp="), raw)

    def test_checksum_mismatch_notice_is_once_only(self):
        """#131: a TAMPERED model (present, wrong checksum) makes the first
        live `add` create the once-per-data-dir sentinel with
        reason=model_checksum_mismatch; the second add leaves the bytes
        byte-identical (O_CREAT|O_EXCL — never rewritten); one later
        `embedding-health --json` run reports the operator stderr line once
        and the notice-present/notice-false JSON shape; FTS recall keeps
        returning the seeded row (degraded is a supported state)."""
        if not _EMBEDDING_DEPS_IMPORTABLE:
            self.skipTest("embedding deps not installed (CI) — the checksum "
                          "gate in _ensure_loaded needs importable "
                          "onnxruntime to report model_checksum_mismatch")
        models = Path(self.tmp) / "tampered-models"
        models.mkdir()
        # Byte-exact fixture bytes (tests/fixtures/embedding_health/ pins the
        # same shapes; rebuilt inline so the test is self-contained).
        (models / "minilm.onnx").write_bytes(b"not-a-model\n")
        (models / "tokenizer.json").write_bytes(b"{}")
        env = {**self.env,
               "ZMEM_DATA": self.tmp,
               "ZMEM_MODELS_DIR": str(models)}
        notice = self._notice_path(self.tmp)

        content = ("run pytest with the --tb=short flag so tracebacks stay "
                   "concise in the build pipeline")
        add_argv = ["add", "--namespace", "project:fixture-131", "--type",
                    "fact", "--content", content, "--signal", "test", "--json"]
        r1 = _run(add_argv, env)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        add_obj = json.loads(r1.stdout)
        self.assertIn(
            ("embedding_unavailable", "model_checksum_mismatch"),
            [(warning.get("type"), warning.get("reason")) for warning in add_obj["warnings"]],
        )
        self.assertTrue(notice.is_file(),
                        "the first live add under a tampered model must "
                        "create the sentinel")
        raw = notice.read_bytes()
        self._assert_canonical_notice(raw, "model_checksum_mismatch")
        self.assertIn(str(models), raw.decode("utf-8"))

        before = notice.read_bytes()
        mtime_before = notice.stat().st_mtime_ns
        r2 = _run(add_argv, env)  # duplicate content: dedup, no new row
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(notice.read_bytes(), before,
                         "the sentinel is once-per-data-dir: a second add "
                         "must leave the bytes unchanged")
        self.assertEqual(notice.stat().st_mtime_ns, mtime_before,
                         "the sentinel must not be rewritten (O_EXCL)")

        # One health run: exactly one operator stderr line, one JSON stdout
        # line, notice present but NOT created by THIS process.
        health = subprocess.run(
            [PYTHON, str(STORE_PY), "embedding-health", "--json"],
            capture_output=True, env=env)
        self.assertEqual(health.returncode, 0,
                         health.stderr.decode("utf-8", "replace"))
        self.assertEqual(
            health.stderr.decode("utf-8", "replace").count(
                "vector lane: degraded (model_checksum_mismatch)"), 1)
        out_lines = health.stdout.decode("utf-8").splitlines()
        self.assertEqual(len(out_lines), 1,
                         "exactly one stdout line, got %r" % health.stdout)
        health_obj = json.loads(out_lines[0])
        self.assertTrue(health_obj["notice_present"])
        self.assertFalse(health_obj["notice_created"],
                         "the add path already created the notice")
        # Field-by-field pins for this run's shape (degraded checksum case).
        self.assertEqual(health_obj["reason"], "model_checksum_mismatch")
        self.assertEqual(health_obj["vector_status"], "degraded")
        self.assertEqual(health_obj["profile"], "minilm")
        self.assertIsNone(health_obj["last_successful_embed"])
        self.assertIsNone(health_obj["last_successful_index"])
        self.assertEqual(health_obj["unembedded_backlog"], 1,
                         "exactly ONE live unembedded row was seeded")

        # The frozen fixture: the SAME degraded case with a FRESH data dir
        # (no notice yet) must print the pinned JSON byte-for-byte. The
        # fixture pins `models_dir` as the literal `fixture-models`; the
        # runtime command prints the RESOLVED dir, so that ONE field is
        # rewritten before the byte comparison. The fixture pins
        # `notice_created:false` because it matches the runtime by design:
        # for a tampered model the command's FORCED _ensure_loaded() runs
        # first and its own _maybe_notice_degraded() seam is the process's
        # first notice creator — the explicit degraded_notice() call in
        # cmd_embedding_health then loses the O_EXCL race and reports
        # created:false while notice_present stays true (every field is
        # byte-pinned by the committed file, digest-pinned below).
        fixture = (REPO_ROOT / "tests" / "fixtures" / "embedding_health"
                   / "expected-degraded.json")
        fixture_raw = fixture.read_bytes()
        import hashlib
        self.assertEqual(
            hashlib.sha256(fixture_raw).hexdigest(),
            "e1e7f9c17cb91ff4a664131a101cefc33216c340d52798480ef41c102d3dc71c",
            "expected-degraded.json drifted — regenerate via "
            "tests/fixtures/embedding_health/build_fixtures.py and update "
            "the pinned digest deliberately")
        notice.unlink()
        fresh = subprocess.run(
            [PYTHON, str(STORE_PY), "embedding-health", "--json"],
            capture_output=True, env=env)
        self.assertEqual(fresh.returncode, 0,
                         fresh.stderr.decode("utf-8", "replace"))
        expected_obj = json.loads(fixture_raw)
        expected_obj["models_dir"] = health_obj["models_dir"]
        expected_line = (json.dumps(expected_obj, sort_keys=True,
                                    separators=(",", ":")) + "\n").encode("utf-8")
        self.assertEqual(fresh.stdout, expected_line,
                         "fresh-notice health output must match the pinned "
                         f"fixture byte-for-byte: got {fresh.stdout!r}")
        self.assertTrue(notice.is_file(),
                        "the fresh health run re-created the sentinel")
        fresh_obj = json.loads(fresh.stdout.decode("utf-8"))
        self.assertTrue(fresh_obj["notice_present"])

        # Degraded is a supported state: FTS recall still returns the seeded
        # row (lexically rich query — short prompts fail the #113 floor).
        rec = _run(
            ["recall", "--query",
             "pytest tracebacks concise flag build pipeline",
             "--namespace", "project:fixture-131", "--no-bump", "--json"],
            env,
        )
        self.assertEqual(rec.returncode, 0, rec.stderr)
        parsed = json.loads(rec.stdout)
        results = parsed["results"] if isinstance(parsed, dict) else parsed
        self.assertTrue(results, f"expected FTS recall hit, got {rec.stdout}")
        self.assertIn("tb=short", results[0]["content"])

    def test_missing_model_first_capture_notices_once(self):
        """#131: a MISSING models dir — the first live capture (the write
        path's degraded warning, which owns presence-level reasons because
        ``add_memory``'s availability gate short-circuits before the load
        stack) creates the sentinel with reason=model_file_missing; a second
        add leaves the bytes identical, and a later health probe reports
        notice_present without creating a second sentinel."""
        if not _EMBEDDING_DEPS_IMPORTABLE:
            self.skipTest("embedding deps not installed (CI) — the "
                          "model_file_missing reason short-circuits to "
                          "imports_missing in a bare interpreter")
        missing = os.path.join(self.tmp, "absent-models")  # never created
        env = {**self.env,
               "ZMEM_DATA": self.tmp,
               "ZMEM_MODELS_DIR": missing}
        notice = self._notice_path(self.tmp)
        content = "a first live lesson captured with no model present"
        add_argv = ["add", "--namespace", "project:fixture-131-missing",
                    "--type", "fact", "--content", content,
                    "--signal", "test"]
        r1 = _run(add_argv, env)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        # First-live-capture pin: the write path's degraded warning creates
        # the once-per-data-dir sentinel on the very first unembedded add.
        self.assertTrue(notice.is_file(),
                        "the first live capture must create the sentinel "
                        "for a MISSING model (write-path warning hook)")
        first_bytes = notice.read_bytes()
        self._assert_canonical_notice(first_bytes, "model_file_missing")
        self.assertIn(missing, first_bytes.decode("utf-8"))
        health = subprocess.run(
            [PYTHON, str(STORE_PY), "embedding-health", "--json"],
            capture_output=True, env=env)
        self.assertEqual(health.returncode, 0,
                         health.stderr.decode("utf-8", "replace"))
        obj = json.loads(health.stdout.decode("utf-8"))
        self.assertEqual(obj["reason"], "model_file_missing")
        self.assertFalse(obj["notice_created"],
                         "the write path already created the sentinel; the "
                         "health probe must not create a second one")
        self.assertTrue(obj["notice_present"])
        r2 = _run(add_argv, env)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(notice.read_bytes(), first_bytes)

    def test_all_six_degraded_reasons_write_canonical_notice(self):
        """#131 unit battery: every one of the six degradation slugs writes
        the canonical 4-line sentinel exactly once (True then False); an
        unknown reason raises ValueError BEFORE any filesystem access; and
        the data-dir precedence is data_dir arg > ZMEM_DATA > store parent
        (with divergent ZMEM_STORE/ZMEM_DATA the notice lands in ZMEM_DATA)."""
        six = {
            "model_file_missing", "model_checksum_mismatch",
            "model_load_failed", "imports_missing", "tokenizer_missing",
            "unknown_profile",
        }
        self.assertEqual(set(embeddings._DEGRADED_REASONS), six)
        for slug in sorted(six):
            with self.subTest(reason=slug):
                fresh = Path(tempfile.mkdtemp(prefix="zmem-notice-131-"))
                self.assertTrue(
                    embeddings.degraded_notice(
                        slug, data_dir=fresh, now="2026-09-10T00:00:00Z"))
                expected = (
                    f"reason={slug}\n"
                    f"models_dir={embeddings._resolve_models_dir()}\n"
                    f"profile={embeddings.current_profile_name() or 'unknown'}\n"
                    "timestamp=2026-09-10T00:00:00Z\n"
                ).encode("utf-8")
                notice = fresh / embeddings.DEGRADED_NOTICE_NAME
                self.assertEqual(notice.read_bytes(), expected)
                # Once-per-data-dir: the repeat is a no-op that returns False.
                self.assertFalse(
                    embeddings.degraded_notice(
                        slug, data_dir=fresh, now="2026-09-10T00:00:00Z"))
                self.assertEqual(notice.read_bytes(), expected)

        # ValueError BEFORE fs access: a bogus reason never creates the data
        # dir (mkdir happens only after validation), let alone the file.
        untouched = Path(self.tmp) / "never-touched-131"
        with self.assertRaises(ValueError):
            embeddings.degraded_notice("bogus_reason", data_dir=untouched)
        self.assertFalse(untouched.exists(),
                         "validation must precede any filesystem access")

        # Divergent precedence: ZMEM_STORE=<a>/store.sqlite, ZMEM_DATA=<b>
        # (a != b) -> the notice lands in <b>. The sub-block runs IN-PROCESS
        # (os.environ, not a subprocess env dict), so it must also pin the
        # two model knobs the notice writer reads at call time: an ambient
        # ZMEM_EMBED_PROFILE would change the profile line, and an unpinned
        # ZMEM_MODELS_DIR could resolve toward the operator's shared cache
        # (PR #306 hermeticity — the subprocess side is pinned in setUp).
        base = Path(tempfile.mkdtemp(prefix="zmem-notice-prec-"))
        a = base / "a"
        b = base / "b"
        a.mkdir()
        b.mkdir()
        pinned_models = base / "pinned-models"
        saved = {k: os.environ.get(k) for k in (
            "ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE")}
        try:
            os.environ["ZMEM_STORE"] = str(a / "store.sqlite")
            os.environ["ZMEM_DATA"] = str(b)
            os.environ["ZMEM_MODELS_DIR"] = str(pinned_models)
            os.environ.pop("ZMEM_EMBED_PROFILE", None)
            self.assertTrue(embeddings.degraded_notice("model_file_missing"))
            self.assertTrue(
                (b / embeddings.DEGRADED_NOTICE_NAME).is_file(),
                "ZMEM_DATA outranks the store's parent dir")
            self.assertFalse(
                (a / embeddings.DEGRADED_NOTICE_NAME).exists(),
                "the notice must NOT land beside a divergent ZMEM_STORE")
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_notice_failure_does_not_break_fts_recall(self):
        """#131 fail-open pin: when the sentinel write itself fails
        (os.open raises), degraded_notice returns False, _maybe_notice_
        degraded never raises, and BOTH the live write path and recall keep
        working — no exception escapes to the caller."""
        env = {**self.env,
               "ZMEM_DATA": self.tmp,
               "ZMEM_MODELS_DIR": os.path.join(self.tmp, "absent-models-2")}
        notice = self._notice_path(self.tmp)
        content = ("the degraded lane recall lesson about pytest tracebacks "
                   "and concise build pipeline flags")
        # os.open is patched ONLY for the notice path (a blanket OSError
        # side_effect would also hit storelib's quarantine/ledger writers,
        # which are unrelated to this contract); embeddings.degraded_notice
        # always opens the notice filename, so it always sees the failure.
        script = (
            "import sys, os, sqlite3\n"
            f"os.environ.update({env!r})\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import unittest.mock\n"
            "import embeddings\n"
            "import store\n"
            "_real_open = os.open\n"
            "def _fail_notice(path, *a, **k):\n"
            "    if str(path).endswith(embeddings.DEGRADED_NOTICE_NAME):\n"
            "        raise OSError('notice write refused (fixture)')\n"
            "    return _real_open(path, *a, **k)\n"
            "with unittest.mock.patch('embeddings.os.open', side_effect=_fail_notice):\n"
            "    created = embeddings.degraded_notice('model_file_missing')\n"
            "    sys.stderr.write('NOTICE_CREATED=' + str(created) + chr(10))\n"
            f"    conn = sqlite3.connect({self.store_path!r})\n"
            "    conn.row_factory = sqlite3.Row\n"
            "    store.add_memory(conn, namespace='project:noticefail', "
            f"type_='fact', content={content!r}, signal='test')\n"
            "    rows = store.recall_memory(conn, query="
            "'pytest tracebacks concise build pipeline flags', "
            "namespace='project:noticefail', no_bump=True)\n"
            "    sys.stderr.write('RECALL_ROWS=' + str(len(rows)) + chr(10))\n"
        )
        r = subprocess.run([PYTHON, "-c", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0,
                         "a failing notice write must never raise through "
                         f"the write/recall path: {r.stderr}")
        self.assertIn("NOTICE_CREATED=False", r.stderr)
        self.assertIn("RECALL_ROWS=1", r.stderr,
                      "recall must still return the seeded row")
        self.assertFalse(notice.exists(),
                         "the patched os.open must have blocked the write")


class StatsEmbeddingCoverageTests(unittest.TestCase):
    """Issue #22: `stats` must report live embedding coverage + availability."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store_path = os.path.join(self.tmp, "store.sqlite")
        self.empty_models_dir = os.path.join(self.tmp, "no_model_here")
        os.makedirs(self.empty_models_dir, exist_ok=True)
        self.env = {
            **os.environ,
            "ZMEM_STORE": self.store_path,
            "ZMEM_MODELS_DIR": self.empty_models_dir,
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        }
        r = _run(["init"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = _run(
            ["add", "--namespace", "project:statscov", "--type", "fact",
             "--content", "an unembedded row for stats coverage", "--signal", "test"],
            self.env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_stats_reports_coverage_and_availability(self):
        r = _run(["stats"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        # Coverage block present with live counts.
        self.assertIn("embedding coverage (live):", out)
        self.assertIn("with_embedding=0", out)
        self.assertIn("without_embedding=1", out)
        # Availability + resolved models dir.
        self.assertIn("embeddings=unavailable", out)
        self.assertIn(self.empty_models_dir, out)
        # Names A reason — either trigger is valid (missing model file when deps
        # are present, OR missing imports in a bare CI interpreter).
        self.assertTrue(
            "reason=model_file_missing" in out
            or "reason=imports_missing" in out
            or "reason=tokenizer_missing" in out,
            f"stats should name an availability reason, got: {out}",
        )
        # Existing fields are still present (appended, not replaced).
        self.assertIn("by namespace (live):", out)
        self.assertIn("by signal (live):", out)


class DoctorEmbeddingsTests(unittest.TestCase):
    """Issue #22: doctor must report embedding availability (warn, not fail),
    the resolved interpreter, and must not flip top-level ok for a degraded
    install. Drives the real doctor.py CLI against an isolated store so the
    box store's schema version doesn't influence the result."""

    def test_doctor_reports_embeddings_warn_not_fail(self):
        """The embeddings check reports `warn` (NOT `fail`) when unavailable,
        names a reason + the resolved interpreter, and does not itself
        contribute to the fail count. We do NOT assert the overall returncode,
        because other env-specific checks (host surfaces, codex config) may
        legitimately fail in a bare CI box — the contract this test guards is
        that a degraded EMBEDDINGS state is advisory, not blocking."""
        tmp = tempfile.mkdtemp()
        # Point the store at a non-existent path so the schema-version check
        # reports `warn` (no store yet) rather than tripping the pre-existing
        # store.py(v7) vs doctor.py(v5) schema-version drift on an init'd store.
        store_path = os.path.join(tmp, "fresh_store.sqlite")
        models_dir = os.path.join(tmp, "nomodel")
        os.makedirs(models_dir, exist_ok=True)
        env = {k: v for k, v in os.environ.items()
               if k != "CLAUDE_CONFIG_DIR"}
        env.update({
            "ZMEM_STORE": store_path,
            "ZMEM_MODELS_DIR": models_dir,
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })
        doctor_py = REPO_ROOT / "skills" / "memory" / "scripts" / "doctor.py"
        r = subprocess.run(
            [PYTHON, str(doctor_py), "--project", str(REPO_ROOT), "--format", "json"],
            capture_output=True, text=True, env=env, timeout=120,
        )
        # Doctor prints the JSON report regardless of overall ok/fail (other
        # env-specific checks may legitimately fail in a bare CI box). We parse
        # the report and assert about the EMBEDDINGS check specifically.
        self.assertTrue(r.stdout.strip(), f"doctor produced no JSON output: {r.stderr}")
        report = json.loads(r.stdout)
        emb = next(c for c in report["checks"] if c["id"] == "embeddings")
        # Degraded embeddings are advisory, never a hard failure.
        self.assertEqual(emb["status"], "warn")
        self.assertIn(emb["details"]["reason"],
                      ("model_file_missing", "tokenizer_missing", "imports_missing"))
        # The python check now reports the resolved interpreter (multi-Python
        # diagnosability).
        py = next(c for c in report["checks"] if c["id"] == "python")
        self.assertTrue(py["details"].get("interpreter"))

    def test_doctor_embeddings_check_does_not_fail_when_unavailable(self):
        """The embeddings check must be status `warn`, never `fail`, so a
        degraded install is not reported as broken. Run the embeddings check
        directly (in-process) so we isolate it from other env-specific checks
        that may legitimately fail in CI."""
        models_dir = os.path.join(tempfile.mkdtemp(), "nomodel")
        os.makedirs(models_dir, exist_ok=True)
        scripts_dir = str(REPO_ROOT / "skills" / "memory" / "scripts")
        lines = [
            "import sys, os, json",
            f"os.environ['ZMEM_MODELS_DIR'] = {models_dir!r}",
            "os.environ['ZMEM_MODEL_AUTODOWNLOAD'] = '0'",
            f"sys.path.insert(0, {scripts_dir!r})",
            "import doctor",
            "print(json.dumps(doctor._check_embeddings()))",
        ]
        r = subprocess.run([PYTHON, "-c", "\n".join(lines)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        check = json.loads(r.stdout.strip())
        self.assertNotEqual(check["status"], "fail",
                            f"embeddings check must not be 'fail' when unavailable "
                            f"(degraded is supported): {check}")
        self.assertIn(check["status"], ("warn", "pass"))


class IngestJsonlWarningTests(unittest.TestCase):
    """Issue #22: the ingest-jsonl path shares _detect_duplicate, so a live
    imported row must warn when embeddings are unavailable; a tombstoned
    history row (which deliberately bypasses _detect_duplicate) must NOT."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store_path = os.path.join(self.tmp, "store.sqlite")
        self.empty_models_dir = os.path.join(self.tmp, "no_model_here")
        os.makedirs(self.empty_models_dir, exist_ok=True)
        self.env = {
            **os.environ,
            "ZMEM_STORE": self.store_path,
            "ZMEM_MODELS_DIR": self.empty_models_dir,
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        }
        r = _run(["init"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def _ingest(self, rows, allow_tombstones=False):
        import uuid as _uuid
        path = os.path.join(self.tmp, "sync.jsonl")
        with open(path, "w") as f:
            for row in rows:
                row = {
                    "id": str(_uuid.uuid4()),
                    "namespace": "project:ingestwarn",
                    "type": "fact",
                    "content": "live imported lesson for ingest warning",
                    "tags": "",
                    "source_ref": "",
                    "source_hash": "",
                    "confidence": 0.8,
                    "signal": "test",
                    "valid_from": "2026-01-01T00:00:00Z",
                    "ingestion_ts": "2026-01-01T00:00:00Z",
                    "retrieval_count": 0,
                    **row,
                }
                f.write(json.dumps(row) + "\n")
        args = ["ingest-jsonl", "--in", path, "--source-ref", "test-sync"]
        if allow_tombstones:
            args.append("--allow-tombstones")
        return _run(args, self.env)

    def test_live_ingested_row_warns_when_unembedded(self):
        r = self._ingest([{}])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("without an embedding", r.stderr.lower())

    def test_tombstoned_history_row_does_not_warn(self):
        """A row that arrives already-superseded is inserted as history via the
        direct path (no _detect_duplicate), so it must not trip the live-row
        degradation warning."""
        r = self._ingest(
            [{"superseded_at": "2026-01-02T00:00:00Z",
              "supersede_reason": "imported tombstone"}],
            allow_tombstones=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("without an embedding", r.stderr.lower())


class ResolveModelsDirTests(unittest.TestCase):
    """Unit tests for models-dir resolution fallback: ZMEM_MODELS_DIR
    precedence, bundled-dir preference, and fallback to the shared store-dir
    models cache when the bundled dir lacks the model. Drives
    `_resolve_models_dir()` directly with monkeypatched env, constants, and a
    fake `host` — no real model, no store, no network. The whole point is that
    a fresh checkout with no model file keeps working because the resolver
    finds the box-wide shared cache (host's `<store>/../models`)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._env = dict(os.environ)
        self._saved_bundled = embeddings._BUNDLED_MODELS_DIR
        self._saved_host = sys.modules.get("host")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        embeddings._BUNDLED_MODELS_DIR = self._saved_bundled
        if self._saved_host is None:
            sys.modules.pop("host", None)
        else:
            sys.modules["host"] = self._saved_host

    def _make_dir_with_model(self, name):
        d = Path(self.tmp) / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "minilm.onnx").write_bytes(b"x")
        return d

    def _fake_host_returning_store(self, store_sqlite):
        import types
        fake = types.ModuleType("host")
        fake.resolve_store_path = lambda: store_sqlite
        sys.modules["host"] = fake
        return fake

    def _unset_override(self):
        os.environ.pop("ZMEM_MODELS_DIR", None)

    def test_models_dir_usable_predicate(self):
        present = self._make_dir_with_model("present")
        self.assertTrue(embeddings._models_dir_usable(present))
        absent = Path(self.tmp) / "absent"
        absent.mkdir()
        self.assertFalse(embeddings._models_dir_usable(absent))
        self.assertFalse(embeddings._models_dir_usable(None))

    def test_override_takes_precedence_over_everything(self):
        override = Path(self.tmp) / "override"
        override.mkdir()
        # Both the bundled dir and the shared cache have a model; the override
        # must still win.
        embeddings._BUNDLED_MODELS_DIR = self._make_dir_with_model("bundled")
        self._fake_host_returning_store(
            self._make_dir_with_model("models").parent / "store.sqlite"
        )
        os.environ["ZMEM_MODELS_DIR"] = str(override)
        self.assertEqual(embeddings._resolve_models_dir(), override)

    def test_bundled_dir_preferred_when_it_has_the_model(self):
        bundled = self._make_dir_with_model("bundled")
        embeddings._BUNDLED_MODELS_DIR = bundled
        self._unset_override()
        # host must NOT be consulted when the bundled dir already has a model:
        # evict it from sys.modules and prove the resolver never re-imports it.
        sys.modules.pop("host", None)
        self.assertEqual(embeddings._resolve_models_dir(), bundled)
        self.assertNotIn("host", sys.modules)

    def test_falls_back_to_shared_cache_when_bundled_lacks_model(self):
        bundled = Path(self.tmp) / "bundled_no_model"
        bundled.mkdir()
        shared = self._make_dir_with_model("models")  # resolves to <tmp>/models
        self._fake_host_returning_store(Path(self.tmp) / "store.sqlite")
        embeddings._BUNDLED_MODELS_DIR = bundled
        self._unset_override()
        self.assertEqual(embeddings._resolve_models_dir(), shared)

    def test_returns_bundled_when_neither_has_model(self):
        # Neither the bundled dir nor an absent shared cache carries the model:
        # resolver falls back to the bundled default (no raise), preserving the
        # old model_file_missing reporting path.
        bundled = Path(self.tmp) / "bundled_no_model"
        bundled.mkdir()
        self._fake_host_returning_store(Path(self.tmp) / "store.sqlite")
        embeddings._BUNDLED_MODELS_DIR = bundled
        self._unset_override()
        self.assertEqual(embeddings._resolve_models_dir(), bundled)

    def test_returns_bundled_when_host_unavailable(self):
        bundled = Path(self.tmp) / "bundled_no_model"
        bundled.mkdir()
        embeddings._BUNDLED_MODELS_DIR = bundled
        self._unset_override()
        # Fake host whose resolve_store_path raises — the resolver must swallow
        # it and return the bundled default rather than propagate.
        self._fake_host_returning_store(
            Path(self.tmp) / "store.sqlite"
        ).resolve_store_path = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        self.assertEqual(embeddings._resolve_models_dir(), bundled)


PROFILE_SHA256_FB = (
    "be30078bc29868074ddb09c8eefc8170594368fc82908d63988dd9e226c26993")


class CrossEncoderFallbackTests(unittest.TestCase):
    """Issue #125 AC2/AC6: the profile download seam never installs an
    unverified model, never leaves a .part sibling, degrades the recall CLI
    to exit 0 with exactly one bounded reason, and parses
    ZMEM_MODEL_AUTODOWNLOAD with exact-"1" semantics at call time."""

    def _scratch(self):
        scratch = Path(tempfile.mkdtemp(prefix="zmem-ce-fallback-"))
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        return scratch

    def _seed_and_recall(self, scratch, env_extra, expect_rc=0):
        """Seed two query-matching rows via the CLI, then run recall with
        the given env overlay; return (rc, stdout, stderr, rows)."""
        env = dict(os.environ)
        env.update({
            "ZMEM_STORE": str(scratch / "store.sqlite"),
            "ZMEM_DATA": str(scratch),
            "ZMEM_MODELS_DIR": str(scratch / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "ZMEM_EMBED_PROFILE": "fake",
        })
        env.pop("ZMEM_CROSS_ENCODER_MODEL", None)
        env.pop("ZMEM_CROSS_ENCODER_MODEL_URL", None)
        env.pop("ZMEM_CROSS_ENCODER_BUDGET_MS", None)
        env.update(env_extra)
        # A None overlay value means "unset" for this run; subprocess env
        # values must all be strings.
        env = {k: v for k, v in env.items() if v is not None}
        add_argv = [
            PYTHON, str(STORE_PY), "add", "--namespace", "user:issue-125",
            "--type", "fact", "--content",
            "fallback probe row alpha receiver", "--confidence", "0.9"]
        subprocess.run(add_argv, env=env, capture_output=True, check=True)
        add_argv[-3] = "fallback probe row bravo receiver"
        subprocess.run(add_argv, env=env, capture_output=True, check=True)
        recall_argv = [
            PYTHON, str(STORE_PY), "recall", "--query", "receiver",
            "--namespace", "user:issue-125", "--json"]
        proc = subprocess.run(recall_argv, env=env, capture_output=True)
        rows = []
        try:
            payload = json.loads(proc.stdout.decode("utf-8"))
            rows = (payload.get("results") if isinstance(payload, dict)
                    else payload) or []
        except Exception:
            pass
        return (proc.returncode,
                proc.stdout.decode("utf-8", "replace"),
                proc.stderr.decode("utf-8", "replace"), rows)

    def test_missing_model_returns_input_order(self):
        scratch = self._scratch()
        rc, _out, err, rows = self._seed_and_recall(scratch, {
            "ZMEM_CROSS_ENCODER": "1",
        })
        self.assertEqual(rc, 0)
        self.assertEqual(len(rows), 2)
        self.assertIn("[zmem] cross-encoder state=autodownload-disabled", err)
        self.assertIn("[zmem] cross-encoder reason=missing-model", err)
        self.assertTrue(all("score" not in r for r in rows))

    def test_empty_url_returns_input_order(self):
        scratch = self._scratch()
        rc, _out, err, rows = self._seed_and_recall(scratch, {
            "ZMEM_CROSS_ENCODER": "1",
            "ZMEM_CROSS_ENCODER_MODEL_URL": "",
            "ZMEM_MODEL_AUTODOWNLOAD": "1",
        })
        self.assertEqual(rc, 0)
        self.assertEqual(len(rows), 2)
        self.assertIn("[zmem] cross-encoder reason=missing-model", err)

    def test_url_failure_returns_input_order(self):
        scratch = self._scratch()
        bogus = (Path(scratch) / "no-such-model.bin").as_uri()
        rc, _out, err, rows = self._seed_and_recall(scratch, {
            "ZMEM_CROSS_ENCODER": "1",
            "ZMEM_CROSS_ENCODER_MODEL_URL": bogus,
            "ZMEM_MODEL_AUTODOWNLOAD": "1",
        })
        self.assertEqual(rc, 0)
        self.assertEqual(len(rows), 2)
        self.assertIn("[zmem] cross-encoder reason=load-error", err)
        parts = list((scratch / "missing-models").glob("*.part"))
        self.assertEqual(parts, [], "URL failure left a .part sibling")
        self.assertFalse((scratch / "missing-models"
                          / "mini_pair_scorer.onnx").exists())

    def test_part_file_removed_after_failure(self):
        scratch = self._scratch()
        # KNOWN FLAKE (~1/30 runs on Windows): the prod .part cleanup's
        # finally-unlink can transiently lose an AV/indexer lock race,
        # leaving a stale .part that fails the assertion below. Fail-open
        # by design (recall still exits 0); disclosed in PR #228's body.
        # A real file whose digest CANNOT match the profile pin: the repo's
        # tokenizer fixture served over file://.
        wrong_bytes = (REPO_ROOT / "tests" / "fixtures" / "cross_encoder"
                       / "tokenizer.json").as_uri()
        rc, _out, err, _rows = self._seed_and_recall(scratch, {
            "ZMEM_CROSS_ENCODER": "1",
            "ZMEM_CROSS_ENCODER_MODEL_URL": wrong_bytes,
            "ZMEM_MODEL_AUTODOWNLOAD": "1",
        })
        self.assertEqual(rc, 0)
        self.assertIn("[zmem] cross-encoder reason=load-error", err)
        models = scratch / "missing-models"
        parts = list(models.glob("*.part")) if models.is_dir() else []
        self.assertEqual(parts, [], "checksum mismatch left a .part sibling")
        self.assertFalse((models / "mini_pair_scorer.onnx").exists(),
                         "unverified bytes must never be installed")

    def test_call_time_autodownload_parsing(self):
        scratch = self._scratch()
        fixture_uri = (REPO_ROOT / "tests" / "fixtures" / "cross_encoder"
                       / "mini_pair_scorer.onnx").as_uri()
        # Non-"1" values never download; the disabled state is observable.
        for value in (None, "0", "yes"):
            env_extra = {"ZMEM_CROSS_ENCODER": "1",
                         "ZMEM_CROSS_ENCODER_MODEL_URL": fixture_uri}
            if value is None:
                env_extra["ZMEM_MODEL_AUTODOWNLOAD"] = None
            else:
                env_extra["ZMEM_MODEL_AUTODOWNLOAD"] = value
            rc, _out, err, _rows = self._seed_and_recall(scratch, env_extra)
            self.assertEqual(rc, 0)
            self.assertIn(
                "[zmem] cross-encoder state=autodownload-disabled", err)
            self.assertFalse((scratch / "missing-models"
                              / "mini_pair_scorer.onnx").exists())
        # Exactly "1" installs the digest-verified file once.
        rc, _out, err, _rows = self._seed_and_recall(scratch, {
            "ZMEM_CROSS_ENCODER": "1",
            "ZMEM_CROSS_ENCODER_MODEL_URL": fixture_uri,
            "ZMEM_MODEL_AUTODOWNLOAD": "1",
        })
        self.assertEqual(rc, 0)
        dest = scratch / "missing-models" / "mini_pair_scorer.onnx"
        self.assertTrue(dest.exists(), "exact-1 must install the fixture")
        import hashlib as _hashlib
        self.assertEqual(
            _hashlib.sha256(dest.read_bytes()).hexdigest(),
            PROFILE_SHA256_FB)
        parts = list((scratch / "missing-models").glob("*.part"))
        self.assertEqual(parts, [])


if __name__ == "__main__":
    unittest.main()
