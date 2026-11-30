"""Acceptance checks for the public LoCoMo evaluation adapter."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def official_fixture():
    return [
        {
            "sample_id": "conversation-alpha",
            "conversation": {
                "speaker_a": "Casey",
                "speaker_b": "Jordan",
                "session_10": [
                    {"dia_id": "D10:1", "speaker": "Casey", "text": "I brought the lantern."},
                ],
                "session_2_date_time": "1:00 pm on 2 May, 2023",
                "session_2": [
                    {"dia_id": "D2:1", "speaker": "Jordan", "text": "I packed the compass."},
                ],
            },
            "qa": [
                {
                    "question": "What did Jordan pack?",
                    "category": 1,
                    "answer": "alpha-answer-key-only",
                    "evidence": ["D2:1", "D99:1"],
                },
                {
                    "question": "What did Casey bring?",
                    "category": 2,
                    "answer": "alpha-second-key-only",
                    "evidence": ["D10:1"],
                },
            ],
        },
        {
            "sample_id": "conversation-beta",
            "conversation": {
                "speaker_a": "Morgan",
                "speaker_b": "Riley",
                "session_2": [
                    {"dia_id": "D2:1", "speaker": "Morgan", "text": "I mailed the postcard."},
                ],
            },
            "qa": [
                {
                    "question": "What did Morgan mail?",
                    "category": 1,
                    "answer": "beta-answer-key-only",
                    "evidence": ["D2:1"],
                },
            ],
        },
    ]


def write_source(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class OfficialLoCoMoTest(unittest.TestCase):
    def test_conversion_keeps_history_and_question_alignment(self):
        from scripts.eval_adapters import convert_locomo_official

        with tempfile.TemporaryDirectory(prefix="zmem-locomo-official-") as tmp:
            source = Path(tmp) / "source.json"
            data = official_fixture()
            write_source(source, data)
            original = convert_locomo_official(source)

            conv = data[0]["conversation"]
            data[0]["conversation"] = dict(reversed(list(conv.items())))
            write_source(source, data)
            reordered = convert_locomo_official(source)
            limited = convert_locomo_official(source, max_items=1)

        self.assertEqual(reordered["history"], original["history"])
        self.assertEqual(reordered["questions"], original["questions"])
        self.assertEqual(reordered["answers"], original["answers"])
        self.assertEqual(limited["questions"], original["questions"][:1])
        self.assertEqual(limited["answers"], original["answers"][:1])

        history = original["history"]
        questions = original["questions"]
        self.assertEqual([turn["dia_id"] for turn in history], ["D2:1", "D10:1", "D2:1"])
        self.assertEqual(len({turn["id"] for turn in history}), 3)
        self.assertEqual(len({question["id"] for question in questions}), 3)
        self.assertEqual([row["id"] for row in original["answers"]], [row["id"] for row in questions])
        self.assertEqual([turn["speaker"] for turn in history], ["Jordan", "Casey", "Morgan"])
        self.assertEqual([question["category"] for question in questions], [1, 2, 1])
        self.assertEqual(history[0]["namespace"], questions[0]["namespace"])
        self.assertEqual(history[2]["namespace"], questions[2]["namespace"])
        self.assertNotEqual(history[0]["namespace"], history[2]["namespace"])
        self.assertEqual(
            [question["evidence_ids"] for question in questions],
            [[turn["id"]] for turn in history],
        )
        self.assertEqual(len(questions[0]["missing_evidence_ids"]), 1)
        self.assertTrue(questions[0]["missing_evidence_ids"][0].endswith("D99:1"))
        self.assertEqual(questions[1]["missing_evidence_ids"], [])
        self.assertEqual(questions[2]["missing_evidence_ids"], [])
        indexed_payload = json.dumps([history, questions])
        for key in original["answers"]:
            self.assertNotIn(key["answer"], indexed_payload)
        self.assertIsInstance(original["report"], dict)

    def test_public_cli_writes_answer_keys_separately(self):
        with tempfile.TemporaryDirectory(prefix="zmem-locomo-cli-") as tmp:
            directory = Path(tmp)
            source = directory / "source.json"
            questions = directory / "questions.jsonl"
            history = directory / "history.jsonl"
            answers = directory / "answers.jsonl"
            report = directory / "report.json"
            write_source(source, official_fixture())
            command = [
                sys.executable, "-X", "utf8", str(ROOT / "scripts" / "eval_adapters.py"),
                "--adapter", "locomo-official", "--input", str(source),
                "--out", str(questions), "--history-out", str(history),
                "--answers-out", str(answers), "--report-out", str(report),
                "--max-items", "1",
            ]
            # Adapter status and logs are small, but the checked output files
            # are the public contract. Unlike answer keys, they are indexable.
            completed = subprocess.run(
                command, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                check=False, timeout=30,
            )
            self.assertEqual(completed.returncode, 0)
            self.assertEqual(len(read_jsonl(questions)), 1)
            self.assertEqual(len(read_jsonl(answers)), 1)
            self.assertEqual(read_jsonl(answers)[0]["id"], read_jsonl(questions)[0]["id"])
            self.assertEqual(read_jsonl(answers)[0]["answer"], "alpha-answer-key-only")
            self.assertNotIn("alpha-answer-key-only", history.read_text(encoding="utf-8"))
            self.assertNotIn("alpha-answer-key-only", questions.read_text(encoding="utf-8"))
            self.assertIsInstance(json.loads(report.read_text(encoding="utf-8")), dict)


if __name__ == "__main__":
    unittest.main()
