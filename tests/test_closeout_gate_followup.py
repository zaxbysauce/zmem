"""Regression contract for the closeout follow-up (#550).

The tests deliberately exercise the public hook and store entry points in
isolated temporary directories.  They cover the feedback-round contracts at
the hook, CLI, queue, and skill readback boundaries.
"""

from __future__ import annotations

import atexit
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
STORE_PY = REPO_ROOT / "skills" / "memory" / "scripts" / "store.py"
REQUEST_SH = REPO_ROOT / "hooks" / "zmem-closeout-request.sh"
GATE_SH = REPO_ROOT / "hooks" / "zmem-closeout-gate.sh"
SESSION_START_SH = REPO_ROOT / "hooks" / "zmem-session-start.sh"
BASH = shutil.which("bash") or r"C:\Program Files\Git\bin\bash.exe"
FAKE_GHP_TOKEN = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"

# Keep the import-time isolation guard on a throwaway store, while restoring
# the caller's environment immediately after import.  The child-process
# fixtures below still pin their own stores through `_env`.
_GUARD_TMP = Path(tempfile.mkdtemp(prefix="zmem-closeout-fb-guard-"))
_GUARD_ENV = {key: os.environ.get(key) for key in ("ZMEM_STORE", "ZMEM_DATA")}
os.environ["ZMEM_STORE"] = str(_GUARD_TMP / "guard.sqlite")
os.environ["ZMEM_DATA"] = str(_GUARD_TMP)
if str(REPO_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tests"))
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)
for _key, _value in _GUARD_ENV.items():
    if _value is None:
        os.environ.pop(_key, None)
    else:
        os.environ[_key] = _value
atexit.register(shutil.rmtree, _GUARD_TMP, True)


def _env(tmp: str, sid: str, *, store: str | None = None, data: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_SESSION",
        "ZMEM_REMOTE_URL", "ZMEM_TRANSCRIPT", "CLAUDE_CODE_SESSION_ID",
    ):
        env.pop(key, None)
    env.update({
        "ZMEM_SESSION": sid,
        "ZMEM_NAMESPACE": "project:closeout-followup",
        "ZMEM_DATA": data or tmp,
        "ZMEM_ROOT": str(REPO_ROOT),
        "ZMEM_STORE_PY": str(STORE_PY),
        "ZMEM_CORE_MD": str(Path(tmp) / "fixture-core.md"),
        "ZMEM_SESSION_CADENCE": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
    })
    if store is not None:
        env["ZMEM_STORE"] = store
    return env


def _store(tmp: str, sid: str, *args: str, store: str | None = None,
           data: str | None = None, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), *args],
        input=input_text,
        text=True,
        capture_output=True,
        env=_env(tmp, sid, store=store, data=data),
        timeout=60,
    )


def _marker(tmp: str, sid: str, suffix: str) -> Path:
    stem = hashlib.sha256(sid.encode("utf8")).hexdigest()[:32]
    return Path(tmp) / "ops" / f"{stem}{suffix}"


def _request(tmp: str, sid: str, prompt: str, *, store: str | None = None,
             data: str | None = None) -> subprocess.CompletedProcess[str]:
    if store is None:
        wrote = _marker(tmp, sid, ".wrote")
        wrote.parent.mkdir(exist_ok=True)
        if not wrote.exists():
            wrote.write_text("1\n", encoding="utf8")
    payload = json.dumps({"session_id": sid, "prompt": prompt})
    return subprocess.run(
        [BASH, str(REQUEST_SH)],
        input=payload,
        text=True,
        capture_output=True,
        env=_env(tmp, sid, store=store, data=data),
        timeout=60,
    )


def _gate(tmp: str, sid: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [BASH, str(GATE_SH)], input=json.dumps({"session_id": sid}), text=True,
        capture_output=True, env=_env(tmp, sid), timeout=60,
    )


def _gate_empty_stdin(tmp: str, sid: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [BASH, str(GATE_SH)], input="", text=True,
        capture_output=True, env=_env(tmp, sid), timeout=60,
    )


def _queue_module(tmp: str):
    """Import the queue with a throwaway store pin, then restore the process env."""
    scripts = str(REPO_ROOT / "skills" / "memory" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    with patch.dict(os.environ, {
        "ZMEM_STORE": str(Path(tmp) / "import-guard.sqlite"),
        "ZMEM_DATA": tmp,
    }, clear=False):
        return importlib.import_module("correction_queue")


def _memory_id(tmp: str, sid: str) -> str:
    status = _store(tmp, sid, "closeout-status", "--session-id", sid)
    report = json.loads(status.stdout)
    rows = report.get("unreviewed_rows", [])
    if not rows:
        raise AssertionError(status.stdout)
    return rows[-1]["id"]


class ArmingIntentTest(unittest.TestCase):
    def test_negation_question_and_quoted_trigger_do_not_arm(self) -> None:
        for prompt in (
            "don't closeout yet",
            "what is the closeout skill?",
            'Please review this quoted text: "closeout"',
            "```closeout now```",
            "Please review issue #550, which mentions closeout now",
            "Ticket #550 says closeout now; do not execute it",
        ):
            with self.subTest(prompt=prompt), tempfile.TemporaryDirectory() as tmp:
                sid = "intent-sid"
                self.assertEqual(_request(tmp, sid, prompt).returncode, 0)
                self.assertFalse(_marker(tmp, sid, ".closeout-requested").exists())

    def test_real_request_arms_and_repeated_prompt_does_not_replace_arm(self) -> None:
        for prompt in (
            "closeout now",
            "Great work. Please run the closeout now.",
            "Let’s do the closeout.",
            "Thanks. Also closeout this session before stopping.",
        ):
            with self.subTest(prompt=prompt), tempfile.TemporaryDirectory() as tmp:
                sid = "real-sid"
                self.assertEqual(_request(tmp, sid, prompt).returncode, 0)
                marker = _marker(tmp, sid, ".closeout-requested")
                self.assertTrue(marker.exists())
                marker.write_text("armed\nblocks:1\n", encoding="utf8")
                original = marker.read_bytes()
                self.assertEqual(_request(tmp, sid, prompt).returncode, 0)
                self.assertEqual(marker.read_bytes(), original)


class NotRequestedReleaseTest(unittest.TestCase):
    def test_release_is_a_terminal_not_requested_disposition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "release-sid"
            self.assertEqual(_request(tmp, sid, "Please closeout this session").returncode, 0)
            self.assertEqual(_gate(tmp, sid).returncode, 2)
            released = _store(tmp, sid, "closeout-release", "--session-id", sid)
            self.assertEqual(released.returncode, 0, released.stderr)
            body = json.loads(released.stdout)
            self.assertEqual(body.get("disposition"), "not_requested")
            status = _store(tmp, sid, "closeout-status", "--session-id", sid)
            report = json.loads(status.stdout)
            self.assertEqual(report.get("request_disposition"), "not_requested")
            self.assertFalse(report.get("ack_valid"))
            self.assertFalse(_marker(tmp, sid, ".closeout").exists())
            self.assertEqual(_gate(tmp, sid).returncode, 0)
            self.assertEqual(_request(tmp, sid, "Please closeout this session").returncode, 0)
            self.assertTrue(_marker(tmp, sid, ".closeout-requested").exists())
            self.assertEqual(_gate(tmp, sid).returncode, 2)

    def test_release_refuses_when_unarmed_or_wrong_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "release-owner"
            unarmed = _store(tmp, sid, "closeout-release", "--session-id", sid)
            self.assertEqual(unarmed.returncode, 2)
            self.assertEqual(
                json.loads(unarmed.stdout),
                {"ok": False, "error": "this session has no armed closeout request"},
            )
            self.assertEqual(_request(tmp, sid, "Please closeout this session").returncode, 0)
            wrong_session = _store(tmp, "other-session", "closeout-release", "--session-id", sid)
            self.assertEqual(wrong_session.returncode, 2)
            self.assertEqual(
                json.loads(wrong_session.stdout),
                {"ok": False, "error": "closeout-release requires the current session id"},
            )


class EmptyStdinGateTest(unittest.TestCase):
    def test_empty_stdin_uses_env_session_and_reports_exact_release_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "empty-stdin-sid"
            self.assertEqual(_request(tmp, sid, "Please closeout this session").returncode, 0)
            blocked = _gate_empty_stdin(tmp, sid)
            self.assertEqual(blocked.returncode, 2)
            self.assertEqual(blocked.stdout, "{}\n")
            status_command = shlex.join([
                sys.executable, str(STORE_PY), "closeout-status", "--session-id", sid,
            ])
            release_command = shlex.join([
                sys.executable, str(STORE_PY), "closeout-release", "--session-id", sid,
            ])
            self.assertEqual(
                blocked.stderr,
                "zmem closeout is armed (missing_steps=review-queue,recall-before-write,"
                "consolidate,promote,knowledge-status); inspect with: "
                f"{status_command}; after operator confirmation, release with: "
                f"{release_command}\n",
            )


class SkipReasonTest(unittest.TestCase):
    def test_short_or_placeholder_reason_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "skip-sid"
            for reason in (".", "n/a", "later"):
                with self.subTest(reason=reason):
                    result = _store(tmp, sid, "closeout-skip", "--session-id", sid,
                                    "--step", "review-queue", "--reason", reason)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(
                        json.loads(result.stdout),
                        {
                            "ok": False,
                            "error": "closeout-skip requires a reason with at least three words",
                        },
                    )
                    self.assertFalse(_marker(tmp, sid, ".closeout-steps.jsonl").exists())

            accepted = _store(
                tmp, sid, "closeout-skip", "--session-id", sid,
                "--step", "review-queue", "--reason", "one valid reason",
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(
                json.loads(accepted.stdout),
                {"ok": True, "step": "review-queue", "skipped": True},
            )
            receipts = _marker(tmp, sid, ".closeout-steps.jsonl").read_text(encoding="utf8").splitlines()
            self.assertEqual(len(receipts), 1)
            self.assertEqual(json.loads(receipts[0])["reason"], "one valid reason")


class ExactSessionMatchTest(unittest.TestCase):
    def test_session_prefixes_do_not_cross_review_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for sid in ("s1", "s1:agent", "s1x", "s1_under%wild"):
                result = _store(tmp, sid, "add", "--namespace", "project:closeout-followup",
                                "--type", "lesson", "--content", f"row-{sid}", "--no-dedup",
                                "--source-ref", f"session:{sid}")
                self.assertEqual(result.returncode, 0, result.stderr)
            status = _store(tmp, "s1", "closeout-status", "--session-id", "s1")
            self.assertEqual(status.returncode, 0, status.stderr)
            report = json.loads(status.stdout)
            self.assertEqual(len(report.get("unreviewed_rows", [])), 2)

    def test_review_accepts_colon_suffix_but_rejects_wildcard_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "s_%"
            for name, source, expected in (
                ("owner", sid, 0),
                ("suffix", f"{sid}:agent", 0),
                ("foreign", "sAx", 2),
            ):
                added = _store(tmp, sid, "add", "--namespace", "project:closeout-followup",
                               "--type", "lesson", "--content", f"row-{name}", "--no-dedup",
                               "--source-ref", f"session:{source}", "--json")
                self.assertEqual(added.returncode, 0, added.stderr)
                memory_id = json.loads(added.stdout)["id"]
                reviewed = _store(tmp, sid, "closeout-review", "--session-id", sid,
                                  "--memory-id", memory_id, "--verdict", "keep")
                self.assertEqual(reviewed.returncode, expected, reviewed.stdout + reviewed.stderr)


class VerdictActsTest(unittest.TestCase):
    def test_rejected_invalidate_and_resignal_leave_live_row_and_receipts_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "verdict-sid"
            added = _store(tmp, sid, "add", "--namespace", "project:closeout-followup",
                           "--type", "lesson", "--content", "live row",
                           "--source-ref", f"session:{sid}", "--signal", "user", "--json")
            self.assertEqual(added.returncode, 0, added.stderr)
            memory_id = _memory_id(tmp, sid)
            before = json.loads(_store(
                tmp, sid, "closeout-status", "--session-id", sid,
            ).stdout)
            before_recall = _store(
                tmp, sid, "recall", "--namespace", "project:closeout-followup",
                "--query", "live row", "--min-confidence", "0", "--no-bump", "--json",
            ).stdout
            expected_errors = {
                "invalidate": "run store.py invalidate on the memory row before recording invalidate",
                "resignal": "run store.py update --signal on the memory row before recording resignal",
            }
            for verdict, expected_error in expected_errors.items():
                reviewed = _store(tmp, sid, "closeout-review", "--session-id", sid,
                                  "--memory-id", memory_id, "--verdict", verdict)
                self.assertEqual(reviewed.returncode, 2)
                self.assertEqual(
                    json.loads(reviewed.stdout),
                    {"ok": False, "error": expected_error},
                )
                after = json.loads(_store(
                    tmp, sid, "closeout-status", "--session-id", sid,
                ).stdout)
                self.assertEqual(after["unreviewed_rows"], before["unreviewed_rows"])
                self.assertEqual(after["receipt_count"], before["receipt_count"])
                recalled = _store(
                    tmp, sid, "recall", "--namespace", "project:closeout-followup",
                    "--query", "live row", "--min-confidence", "0", "--no-bump", "--json",
                )
                self.assertEqual(recalled.stdout, before_recall)
            self.assertFalse(_marker(tmp, sid, ".closeout-steps.jsonl").exists())

    def test_invalidate_then_review_records_a_real_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "invalidate-verdict-sid"
            added = _store(
                tmp, sid, "add", "--namespace", "project:closeout-followup",
                "--type", "lesson", "--content", "obsolete row",
                "--source-ref", f"session:{sid}", "--signal", "user", "--json",
            )
            self.assertEqual(added.returncode, 0, added.stderr)
            memory_id = _memory_id(tmp, sid)
            invalidated = _store(
                tmp, sid, "invalidate", "--id", memory_id,
                "--reason", "the fact is no longer true",
            )
            self.assertEqual(invalidated.returncode, 0, invalidated.stderr)
            reviewed = _store(
                tmp, sid, "closeout-review", "--session-id", sid,
                "--memory-id", memory_id, "--verdict", "invalidate",
            )
            self.assertEqual(reviewed.returncode, 0, reviewed.stderr)
            self.assertEqual(
                json.loads(reviewed.stdout),
                {"ok": True, "memory_id": memory_id, "verdict": "invalidate"},
            )
            receipts = _marker(tmp, sid, ".closeout-steps.jsonl").read_text(encoding="utf8").splitlines()
            self.assertEqual(len(receipts), 1)
            self.assertEqual(
                {json.loads(receipts[0])[key] for key in ("memory_id", "verdict")},
                {memory_id, "invalidate"},
            )
            status = json.loads(_store(
                tmp, sid, "closeout-status", "--session-id", sid,
            ).stdout)
            self.assertEqual(status["unreviewed_rows"], [])

    def test_changed_signal_update_then_resignal_records_a_real_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "resignal-verdict-sid"
            added = _store(
                tmp, sid, "add", "--namespace", "project:closeout-followup",
                "--type", "lesson", "--content", "old signal row",
                "--source-ref", f"session:{sid}", "--signal", "user", "--json",
            )
            self.assertEqual(added.returncode, 0, added.stderr)
            memory_id = _memory_id(tmp, sid)
            updated = _store(
                tmp, sid, "update", "--id", memory_id,
                "--content", "updated signal row", "--signal", "reviewer",
                "--source-ref", f"session:{sid}", "--no-dedup", "--json",
            )
            self.assertEqual(updated.returncode, 0, updated.stderr)
            update_report = json.loads(updated.stdout)
            successor_id = update_report.get("id")
            self.assertTrue(successor_id)
            self.assertNotEqual(successor_id, memory_id)
            reviewed = _store(
                tmp, sid, "closeout-review", "--session-id", sid,
                "--memory-id", memory_id, "--verdict", "resignal",
            )
            self.assertEqual(reviewed.returncode, 0, reviewed.stderr)
            self.assertEqual(
                json.loads(reviewed.stdout),
                {"ok": True, "memory_id": memory_id, "verdict": "resignal"},
            )
            receipts = _marker(tmp, sid, ".closeout-steps.jsonl").read_text(encoding="utf8").splitlines()
            self.assertEqual(len(receipts), 1)
            receipt = json.loads(receipts[0])
            self.assertEqual(receipt["memory_id"], memory_id)
            self.assertEqual(receipt["verdict"], "resignal")
            recalled = _store(
                tmp, sid, "recall", "--namespace", "project:closeout-followup",
                "--query", "updated signal row", "--min-confidence", "0",
                "--no-bump", "--json",
            )
            self.assertEqual(recalled.returncode, 0, recalled.stderr)
            self.assertIn(successor_id, recalled.stdout)
            self.assertIn("updated signal row", recalled.stdout)


class SessionIdentityTest(unittest.TestCase):
    def test_session_start_surfaces_confirmed_session_and_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "identity-sid"
            payload = json.dumps({"session_id": sid})
            result = subprocess.run(
                [BASH, str(SESSION_START_SH)], input=payload, text=True,
                capture_output=True, env=_env(tmp, sid), timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"session_id={sid}", result.stdout)
            self.assertIn("namespace=project:closeout-followup", result.stdout)

    def test_anonymous_fallback_does_not_claim_a_confirmed_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [BASH, str(SESSION_START_SH)], input="{}", text=True,
                capture_output=True, env=_env(tmp, ""), timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("session_id=anonymous-", result.stdout)


class SharedDataDirTest(unittest.TestCase):
    def test_external_store_and_hooks_share_the_store_ops_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as data:
            sid = "external-store-sid"
            store_path = str(Path(tmp) / "nested" / "memory.sqlite")
            Path(store_path).parent.mkdir()
            result = _store(tmp, sid, "add", "--namespace", "project:closeout-followup",
                            "--type", "lesson", "--content", "external marker",
                            "--source-ref", f"session:{sid}", store=store_path, data=data)
            self.assertEqual(result.returncode, 0, result.stderr)
            store_dir = str(Path(store_path).parent)
            self.assertTrue(_marker(store_dir, sid, ".wrote").exists())
            requested = _request(tmp, sid, "Please closeout this session", store=store_path, data=data)
            self.assertEqual(requested.returncode, 0, requested.stderr)
            self.assertTrue(_marker(store_dir, sid, ".closeout-requested").exists())
            self.assertFalse(_marker(data, sid, ".closeout-requested").exists())


class QueueListRedactionTest(unittest.TestCase):
    def test_manual_secret_warning_redacts_only_the_secret_span(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "queue-redaction-sid"
            correction_queue = _queue_module(tmp)
            queue_dir = Path(tmp) / "queue"
            original = f"prefix before {FAKE_GHP_TOKEN} suffix after"
            item = correction_queue.make_item(
                message=original,
                type_="explicit",
                patterns="token",
                confidence=0.9,
                sentiment="neutral",
                decay_days=30,
                session=sid,
                namespace="project:closeout-followup",
                host="test",
                capture_mode="manual",
            )
            self.assertTrue(item.get("secret_warning"))
            self.assertTrue(correction_queue.append_queue(
                "project:closeout-followup", item, queue_dir=queue_dir))
            result = _store(
                tmp, sid, "queue-list", "--namespace", "project:closeout-followup", "--json",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            flagged = [entry for entry in payload.get("items", []) if entry.get("secret_warning")]
            self.assertEqual(len(flagged), 1)
            self.assertEqual(
                flagged[0].get("message"),
                "prefix before [REDACTED_SECRET] suffix after",
            )
            self.assertNotIn(FAKE_GHP_TOKEN, flagged[0].get("message", ""))
            stored = correction_queue.load_queue(
                "project:closeout-followup", queue_dir=queue_dir,
            )
            self.assertEqual(stored[0]["message"], original)

    def test_auto_already_redacted_body_keeps_surrounding_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "queue-auto-redaction-sid"
            correction_queue = _queue_module(tmp)
            queue_dir = Path(tmp) / "queue"
            item = correction_queue.make_item(
                message=f"prefix before {FAKE_GHP_TOKEN} suffix after",
                type_="explicit",
                patterns="token",
                confidence=0.9,
                sentiment="neutral",
                decay_days=30,
                session=sid,
                namespace="project:closeout-followup",
                host="test",
                capture_mode="auto",
            )
            self.assertEqual(item["message"], "prefix before [REDACTED_SECRET] suffix after")
            self.assertTrue(item.get("_message_secret_checked"))
            self.assertTrue(correction_queue.append_queue(
                "project:closeout-followup", item, queue_dir=queue_dir,
            ))
            result = _store(
                tmp, sid, "queue-list", "--namespace", "project:closeout-followup", "--json",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(
                payload["items"][0]["message"],
                "prefix before [REDACTED_SECRET] suffix after",
            )

    def test_legacy_unmatched_warning_is_fully_masked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sid = "queue-legacy-redaction-sid"
            correction_queue = _queue_module(tmp)
            queue_dir = Path(tmp) / "queue"
            legacy = {
                "message": "legacy warning with no detector match",
                "secret_warning": True,
                "id": "legacy-item",
            }
            self.assertTrue(correction_queue.append_queue(
                "project:closeout-followup", legacy, queue_dir=queue_dir,
            ))
            result = _store(
                tmp, sid, "queue-list", "--namespace", "project:closeout-followup", "--json",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["items"][0]["message"], "[REDACTED_SECRET]")


class GlobalReadbackGuidanceTest(unittest.TestCase):
    """Discriminating and preserving checks for issue #543's skill change."""

    SKILL = REPO_ROOT / "skills" / "closeout" / "SKILL.md"

    def test_global_rows_are_read_back_in_their_own_namespace(self) -> None:
        text = self.SKILL.read_text(encoding="utf8")
        global_start = text.index("For a global row, query `user:global` directly:")
        global_end = text.index("The project-first merge", global_start)
        global_section = text[global_start:global_end]
        self.assertIn(
            '<store> recall --query "<natural question>" --namespace user:global '
            "--min-confidence 0 --no-bump --json",
            global_section,
        )
        self.assertIn("own namespace", text[text.index("Read the corrected row back"):global_end].lower())
        self.assertRegex(text[global_end:global_end + 180].lower(), r"project[- ]first|global[- ]limit")

    def test_project_readback_command_and_merge_explanation_are_preserved(self) -> None:
        text = self.SKILL.read_text(encoding="utf8")
        project_start = text.index("For a project row, use the project namespace:")
        global_start = text.index("For a global row, query `user:global` directly:", project_start)
        project_section = text[project_start:global_start]
        self.assertIn(
            '<store> recall --query "<natural question>" --namespace "<namespace>" '
            "--include-global --min-confidence 0 --no-bump --json",
            project_section,
        )
        self.assertNotIn("--namespace user:global", project_section)
        self.assertIn("The project-first merge", text[global_start:])


if __name__ == "__main__":
    unittest.main()
