"""Guard request identity across interrupted closeout releases."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os as _os
from pathlib import Path
import sys as _sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
with tempfile.TemporaryDirectory(prefix="zmem-closeout-state-guard-") as guard_dir:
    with patch.dict(_os.environ, {"ZMEM_STORE": str(Path(guard_dir) / "guard.sqlite")}):
        import _store_guard  # noqa: F401  (issue #244 isolation guard)

_sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"))
import closeout_request as request


class RequestIdentityTest(unittest.TestCase):
    session_id = "closeout-request-identity"

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        env = patch.dict(_os.environ, {
            "ZMEM_STORE": str(Path(scratch.name) / "store.sqlite"),
            "ZMEM_SESSION": self.session_id,
        })
        env.start()
        self.addCleanup(env.stop)
        self.paths = request.ops_paths(self.session_id)
        self.paths["ops"].mkdir()
        self.paths["wrote"].write_text("1\n", encoding="utf-8")

    def test_interrupted_release_cannot_block_or_clear_a_later_arm(self):
        self.assertTrue(request.arm_request(self.session_id, "Please run the closeout"))
        previous = request.read_request(self.session_id)
        self.assertIsNotNone(previous)
        original_unlink = Path.unlink

        def interrupt_release(path, *args, **kwargs):
            if path == self.paths["requested"]:
                raise OSError("interrupted after recording the disposition")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", interrupt_release):
            with self.assertRaisesRegex(OSError, "interrupted"):
                request.release(self.session_id)

        self.assertTrue(self.paths["requested"].exists())
        self.assertIsNone(request.read_request(self.session_id))
        self.assertEqual(request.disposition(self.session_id), "not_requested")
        self.assertTrue(request.arm_request(self.session_id, "Please run the closeout"))
        current = request.read_request(self.session_id)
        self.assertIsNotNone(current)
        self.assertNotEqual(current.nonce, previous.nonce)
        self.assertIsNone(request.increment_blocks(self.session_id, previous.nonce))
        self.assertFalse(request.clear_if_matches(self.session_id, previous.nonce))
        self.assertEqual(request.read_request(self.session_id), current)
        self.assertIsNone(request.disposition(self.session_id))

    def test_invalid_disposition_cannot_disarm_a_valid_request(self):
        invalid = (b"\xff", b"[" * 2000 + b"]" * 2000)
        for body in invalid:
            with self.subTest(size=len(body)):
                self.assertTrue(request.arm_request(self.session_id, "closeout now"))
                active = request.read_request(self.session_id)
                self.paths["disposition"].write_bytes(body)

                self.assertIsNone(request.disposition(self.session_id))
                self.assertEqual(request.read_request(self.session_id), active)
                self.assertTrue(request.release(self.session_id))
                self.assertEqual(request.disposition(self.session_id), "not_requested")
                self.assertIsNone(request.read_request(self.session_id))

    def test_ordinary_prompts_keep_the_gate_inert_and_explicit_requests_arm(self):
        for prompt in (
            "What's the closeout skill?",
            "Don't run a closeout yet",
            "> closeout",
            "```text\ncloseout\n```",
            "Closeout status explains the remaining steps",
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(request.arm_request(self.session_id, prompt))
                self.assertIsNone(request.read_request(self.session_id))

        for prompt in ("closeout", "Could you run a closeout?", "wrap-up", "end of session"):
            with self.subTest(prompt=prompt):
                self.assertTrue(request.arm_request(self.session_id, prompt))
                active = request.read_request(self.session_id)
                self.assertIsNotNone(active)
                self.assertTrue(request.clear_if_matches(self.session_id, active.nonce))

    def test_conversational_explicit_requests_arm_without_matching_tickets(self):
        positives = (
            "closeout now",
            "Great work. Please run the closeout now.",
            "Let's do the closeout.",
            "Thanks. Also closeout this session before stopping.",
        )
        for prompt in positives:
            with self.subTest(prompt=prompt):
                self.assertTrue(request.arm_request(self.session_id, prompt))
                active = request.read_request(self.session_id)
                self.assertIsNotNone(active)
                self.assertTrue(request.clear_if_matches(self.session_id, active.nonce))
        for prompt in (
            "Ticket text: closeout now",
            "Can you explain why the ticket says closeout now?",
            "```text\ncloseout now\n```",
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(request.arm_request(self.session_id, prompt))
                self.assertIsNone(request.read_request(self.session_id))

    def test_malformed_and_oversize_markers_stay_armed_until_release(self):
        invalid = (b"not an armed marker\n", b"armed\n" + b"x" * 20000, b"\xff",
                   b"armed\nblocks:" + b"9" * 4300)
        for body in invalid:
            with self.subTest(size=len(body)):
                self.paths["requested"].write_bytes(body)
                state = request.read_request(self.session_id)
                self.assertIsNotNone(state)
                self.assertFalse(state.editable)
                self.assertEqual(request.increment_blocks(self.session_id, state.nonce), 1)
                canonical = request.read_request(self.session_id)
                self.assertIsNotNone(canonical)
                self.assertTrue(canonical.editable)
                self.assertEqual(canonical.blocks, 1)
                for expected in range(2, 7):
                    self.assertEqual(
                        request.increment_blocks(self.session_id, canonical.nonce), expected
                    )
                self.assertTrue(request.release(self.session_id))
                self.assertIsNone(request.read_request(self.session_id))

    def test_legacy_raw_bytes_rearm_after_release(self):
        legacy = "armed\nblocks:2\n"
        self.paths["requested"].write_text(legacy, encoding="utf-8")
        old = time.time() - 60
        _os.utime(self.paths["requested"], (old, old))
        before = request.read_request(self.session_id)
        self.assertIsNotNone(before)
        self.assertTrue(before.legacy)
        self.assertTrue(request.release(self.session_id))
        # Repeated legacy bytes represent a new arm, not the terminal release
        # of the previous raw marker.
        self.paths["requested"].write_text(legacy, encoding="utf-8")
        rearmed = request.read_request(self.session_id)
        self.assertIsNotNone(rearmed)
        self.assertTrue(rearmed.legacy)
        self.assertNotEqual(rearmed.nonce, before.nonce)
        self.assertFalse(request.clear_if_matches(self.session_id, before.nonce))
        self.assertIsNone(request.increment_blocks(self.session_id, before.nonce))
        self.assertEqual(request.read_request(self.session_id), rearmed)

    def test_old_terminal_hash_cannot_suppress_or_sweep_a_new_raw_arm(self):
        legacy = "armed\nblocks:2\n"
        self.paths["requested"].write_text(legacy, encoding="utf-8")
        original = request.read_request(self.session_id)
        self.assertTrue(original.legacy)
        historical_nonce = "legacy-" + hashlib.sha256(legacy.encode("utf-8")).hexdigest()
        self.paths["disposition"].write_text(
            json.dumps({"version": 1, "nonce": historical_nonce,
                        "disposition": "not_requested"}), encoding="utf-8",
        )
        old = time.time() - 90000
        _os.utime(self.paths["disposition"], (old, old))

        self.assertTrue(request.arm_request(self.session_id, "closeout now"))
        self.assertEqual(request.read_request(self.session_id), original)
        self.assertTrue(request.clear_if_matches(self.session_id, original.nonce))
        self.paths["requested"].write_text(legacy, encoding="utf-8")
        current = request.read_request(self.session_id)
        self.assertEqual(request.increment_blocks(self.session_id, current.nonce), 3)
        self.assertNotEqual(request.read_request(self.session_id).nonce, current.nonce)
        self.paths["requested"].write_text(legacy, encoding="utf-8")
        current = request.read_request(self.session_id)
        self.assertEqual(request.sweep_terminal_disposition(
            self.paths["ops"], self.paths["disposition"], time.time() - 1, False,
        ), 1)
        self.assertEqual(request.read_request(self.session_id), current)

    def test_concurrent_rearm_waits_for_release_then_gets_a_new_nonce(self):
        self.assertTrue(request.arm_request(self.session_id, "closeout now"))
        previous = request.read_request(self.session_id)
        release_holds_lock = threading.Event()
        rearm_waits_for_lock = threading.Event()
        finish_release = threading.Event()
        unlink = request._unlink
        try_lock = request.try_lock_nb

        def pause_before_marker_removal(path, **kwargs):
            if path == self.paths["requested"]:
                release_holds_lock.set()
                if not finish_release.wait(5):
                    raise TimeoutError("test did not release the closeout writer")
            return unlink(path, **kwargs)

        def observe_contention(fd):
            acquired = try_lock(fd)
            if not acquired:
                rearm_waits_for_lock.set()
            return acquired

        with (patch.object(request, "_unlink", pause_before_marker_removal),
              patch.object(request, "try_lock_nb", observe_contention),
              ThreadPoolExecutor(max_workers=2) as pool):
            released = pool.submit(request.release, self.session_id)
            try:
                self.assertTrue(release_holds_lock.wait(5))
                rearmed = pool.submit(request.arm_request, self.session_id, "closeout now")
                self.assertTrue(rearm_waits_for_lock.wait(5))
            finally:
                finish_release.set()
            self.assertTrue(released.result(timeout=5))
            self.assertTrue(rearmed.result(timeout=5))

        self.assertNotEqual(request.read_request(self.session_id).nonce, previous.nonce)
        self.assertIsNone(request.disposition(self.session_id))

    def test_unlink_sharing_violation_retries_with_a_finite_budget(self):
        self.assertTrue(request.arm_request(self.session_id, "closeout now"))
        active = request.read_request(self.session_id)
        self.assertIsNotNone(active)
        original = Path.unlink
        attempts = 0

        def busy_then_remove(path, *args, **kwargs):
            nonlocal attempts
            if path == self.paths["requested"] and attempts < 2:
                attempts += 1
                exc = PermissionError("sharing violation")
                exc.winerror = 32
                raise exc
            return original(path, *args, **kwargs)

        with patch.object(Path, "unlink", busy_then_remove):
            self.assertTrue(request.clear_if_matches(self.session_id, active.nonce))
        self.assertEqual(attempts, 2)

    def test_closeout_locks_are_bounded_and_terminal_sweep_cannot_revive_release(self):
        # Import after setUp has pinned ZMEM_STORE to this case's scratch path;
        # backup resolves STORE_PATH during import.
        from storelib import backup

        locks = {request.ops_paths(f"session-{number}")["lock"].name for number in range(512)}
        self.assertLessEqual(len(locks), 16)
        nonce = "a" * 32
        self.paths["requested"].write_text(
            f"armed\nnonce:{nonce}\nblocks:0\n", encoding="utf-8"
        )
        self.paths["disposition"].write_text(
            json.dumps({"version": 1, "nonce": nonce, "disposition": "not_requested"}),
            encoding="utf-8",
        )
        old = time.time() - 90000
        _os.utime(self.paths["disposition"], (old, old))
        removed = backup._sweep_closeout_disposition(
            self.paths["ops"], self.paths["disposition"], time.time() - 1, False
        )
        self.assertEqual(removed, 2)
        self.assertFalse(self.paths["requested"].exists())
        self.assertFalse(self.paths["disposition"].exists())


if __name__ == "__main__":
    unittest.main()
