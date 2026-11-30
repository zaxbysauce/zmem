"""Default selection and opt-in receipt controls for issue #515."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import _store_guard  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/memory/scripts"
sys.path.insert(0, str(SCRIPTS))
from storelib import delivery_ledger  # noqa: E402
from storelib.inject import (  # noqa: E402
    _apply_passive_priority,
    _receipt_priority,
    apply_score_margin,
)


class PassiveSelectionControls(unittest.TestCase):
    def test_receipt_weighting_preserves_the_real_project_result_limit(self):
        namespace = "project:receipt-limit-control"
        with tempfile.TemporaryDirectory(prefix="zmem-receipt-limit-") as folder:
            data = Path(folder)
            env = {key: value for key, value in os.environ.items() if not key.startswith("ZMEM_")}
            env.update(ZMEM_DATA=folder, ZMEM_STORE=str(data / "store.sqlite"),
                       ZMEM_MODELS_DIR=str(data / "models"), ZMEM_MODEL_AUTODOWNLOAD="0",
                       ZMEM_EMBED_PROFILE="fake", ZMEM_AUTO_REKEY="0", PYTHONUTF8="1")

            def cli(*args, **knobs):
                result = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "store.py"), *args],
                    env={**env, **knobs}, cwd=ROOT, capture_output=True, text=True, timeout=25,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)

            def selected(suffix, **knobs):
                envelope = cli("prefetch", "--query", "release flambeau coordination",
                               "--namespace", namespace, "--session-id", suffix,
                               "--moment", "user_prompt", "--for-injection", "--json",
                               "--limit", "3", "--global-limit", "0", "--budget-tokens", "2200",
                               **knobs)
                return [(row["id"], row["type"]) for row in envelope["results"]]

            for condition in (
                "rotate signing certificates before filing the approval memo",
                "reconcile inventory numbers against the fulfillment dashboard",
                "retain transit invoices for the quarterly accounting close",
                "alert on-call responders when network latency doubles",
                "rehearse database snapshots in the isolated staging cluster",
                "confirm all shipping labels match the warehouse destination",
            ):
                cli("add", "--namespace", namespace, "--type", "constraint",
                    "--content", f"release flambeau coordination must {condition}",
                    "--signal", "test", "--confidence", "0.99", "--json")
            voted = cli("add", "--namespace", namespace, "--type", "fact",
                        "--content", "the blue bicycle weighs eleven kilograms",
                        "--signal", "test", "--confidence", "0.5", "--json")["id"]

            baseline = selected("limit-default")
            self.assertEqual([kind for _, kind in baseline], ["constraint"] * 3)
            delivery_ledger.record(folder, "receipt-source", [{"id": voted}], "user_prompt", now=1.0)
            transcript = data / "assistant.jsonl"
            transcript.write_text(json.dumps({
                "type": "message", "session_id": "receipt-source", "timestamp": 2.0,
                "role": "assistant", "text": voted,
            }) + "\n", encoding="utf8")
            receipt = delivery_ledger.end_delivery_state(
                folder, "receipt-source", receipt_namespace=namespace, transcript_path=str(transcript),
            )
            self.assertEqual(receipt["cited_ids"], [voted])
            self.assertEqual(selected("limit-disabled", ZMEM_INJECT_RECEIPT_WEIGHTING="0"), baseline)
            weighted = selected("limit-enabled", ZMEM_INJECT_RECEIPT_WEIGHTING="1")
            self.assertEqual([kind for _, kind in weighted], ["constraint"] * 3)

    def test_additive_weighting_is_bounded_and_local(self):
        self.assertEqual(_receipt_priority(0.75, 0), 0.75)
        self.assertAlmostEqual(_receipt_priority(0.75, 1), 0.81)
        self.assertAlmostEqual(_receipt_priority(0.75, 3), 0.93)
        self.assertAlmostEqual(_receipt_priority(0.75, 200), 0.95)

        namespace = "project:passive-control"
        protected = {"id": "constraint", "type": "constraint", "namespace": namespace}
        lead = {"id": "lead", "type": "fact", "namespace": namespace, "_score": 0.93}
        cited = {"id": "cited", "type": "fact", "namespace": namespace, "_score": 0.8}
        foreign = {"id": "foreign", "type": "fact", "namespace": "project:foreign"}
        rows = [protected, lead, cited, foreign]

        self.assertListEqual(_apply_passive_priority(rows, {}, namespace, 1), rows)
        result = _apply_passive_priority(
            rows, {"cited": 3, "foreign": 100, "ineligible": 100}, namespace, 2
        )
        self.assertEqual([row["id"] for row in result], ["constraint", "cited", "foreign"])
        self.assertNotIn("_delivery_priority", foreign)
        self.assertEqual(cited["_score"], 0.8)
        self.assertNotIn("_delivery_priority", cited)
        self.assertEqual(result[1]["_score"], 0.8)

    def test_abstention_only_changes_ambiguous_ordinary_rows(self):
        guard = {"type": "constraint", "_score": 0.95}
        first = {"type": "fact", "_score": 0.8}
        tied = {"type": "fact", "_score": 0.79}
        low = {"type": "fact", "_score": 0.4}
        with patch.dict(os.environ, {"ZMEM_INJECT_ABSTAIN": "true"}):
            kept, _, dropped = apply_score_margin([first, tied], margin=0.05)
            self.assertEqual(kept, [first])
            self.assertEqual(dropped, [tied])
        with patch.dict(os.environ, {"ZMEM_INJECT_ABSTAIN": "1"}):
            kept, _, dropped = apply_score_margin([guard, first, tied], margin=0.05)
            self.assertEqual(kept, [guard])
            self.assertEqual(dropped, [first, tied])
            self.assertEqual(apply_score_margin([first, low], margin=0.05)[0], [first, low])
            self.assertEqual(apply_score_margin([guard, first], margin=0.05)[0],
                             [guard, first])
            self.assertEqual(apply_score_margin([first, tied], margin=0.0)[0], [first, tied])


if __name__ == "__main__":
    unittest.main()
