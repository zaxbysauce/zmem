"""Acceptance checks for the public LoCoMo evaluation adapter."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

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


def official_cli_args(source, questions, history, answers, report):
    return [
        "--adapter", "locomo-official", "--input", str(source),
        "--out", str(questions), "--history-out", str(history),
        "--answers-out", str(answers), "--report-out", str(report),
    ]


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

    def test_report_separates_corpus_totals_from_selected_question_counts(self):
        from scripts.eval_adapters import convert_locomo_official

        data = official_fixture()
        data[0]["conversation"]["session_2"].extend([
            {"dia_id": "D2:2", "speaker": "Casey", "text": "", "blip_caption": "A pine tree"},
            {"dia_id": "D2:3", "speaker": "Jordan", "text": ""},
        ])
        data[0]["qa"][0]["evidence"].extend(["D99:1", "D2:3"])
        data[1]["qa"].append({"question": "Who sent a parcel?", "category": 5, "evidence": []})
        with tempfile.TemporaryDirectory(prefix="zmem-locomo-report-") as tmp:
            source = Path(tmp) / "source.json"
            write_source(source, data)
            full = convert_locomo_official(source)["report"]
            limited = convert_locomo_official(source, max_items=1)["report"]

        for report in (full, limited):
            self.assertEqual(report["samples"], 2)
            self.assertEqual(report["history_turns"], 4)
            self.assertEqual(report["unavailable_turns"], 1)
            self.assertEqual(report["captioned_turns"], 1)
            self.assertEqual(report["total_questions"], 4)
            self.assertEqual(report["questions_with_missing_evidence"], 1)
            self.assertEqual(report["unresolved_references"], 2)
        self.assertEqual(full["evaluated_questions"], 4)
        self.assertEqual(full["questions"], 4)
        self.assertIsNone(full["max_items"])
        self.assertFalse(full["truncated"])
        self.assertEqual(full["categories"], {"1": 2, "2": 1, "5": 1})
        self.assertEqual(full["questions_without_evidence"], 1)
        self.assertEqual(limited["evaluated_questions"], 1)
        self.assertEqual(limited["questions"], 1)
        self.assertEqual(limited["max_items"], 1)
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["categories"], {"1": 1})
        self.assertEqual(limited["questions_without_evidence"], 0)

    def test_rejects_invalid_official_data(self):
        from scripts.eval_adapters import convert_locomo_official

        duplicate_sample = official_fixture()
        duplicate_sample[1]["sample_id"] = duplicate_sample[0]["sample_id"]
        duplicate_turn = official_fixture()
        duplicate_turn[0]["conversation"]["session_10"][0]["dia_id"] = "D2:1"
        invalid_qa = official_fixture()
        invalid_qa[0]["qa"][0] = "not a question object"
        category_out_of_range = official_fixture()
        category_out_of_range[0]["qa"][0]["category"] = 6
        category_bool = official_fixture()
        category_bool[0]["qa"][0]["category"] = True
        with tempfile.TemporaryDirectory(prefix="zmem-locomo-invalid-") as tmp:
            source = Path(tmp) / "source.json"
            for data, message in (
                (duplicate_sample, "duplicate LoCoMo sample_id"),
                (duplicate_turn, "duplicate dialogue"),
                (invalid_qa, "QA entry 0 must be an object"),
                (category_out_of_range, "malformed QA entry 0"),
                (category_bool, "malformed QA entry 0"),
            ):
                with self.subTest(message=message):
                    write_source(source, data)
                    with self.assertRaisesRegex(ValueError, message):
                        convert_locomo_official(source)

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
                *official_cli_args(source, questions, history, answers, report),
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

    def test_cli_rejects_aliases_without_modifying_source_or_writing_sidecars(self):
        from scripts.eval_adapters import main

        with tempfile.TemporaryDirectory(prefix="zmem-locomo-alias-") as tmp:
            directory = Path(tmp)
            source = directory / "source.json"
            alias = directory / "source-alias.json"
            questions, history, answers, report = (
                directory / name for name in ("questions", "history", "answers", "report")
            )
            write_source(source, official_fixture())
            alias.hardlink_to(source)
            original = source.read_bytes()
            for outputs in ((alias, history, answers, report), (questions, questions, answers, report)):
                stderr = io.StringIO()
                argv = ["eval_adapters.py", *official_cli_args(source, *outputs)]
                with (
                    self.subTest(outputs=outputs),
                    patch.object(sys, "argv", argv),
                    redirect_stderr(stderr),
                ):
                    with self.assertRaises(SystemExit) as failure:
                        main()
                    self.assertEqual(failure.exception.code, 2)
                    self.assertIn("must all be distinct files", stderr.getvalue())
                    self.assertEqual(source.read_bytes(), original)
                    self.assertEqual(alias.read_bytes(), original)
                    self.assertFalse(any(path.exists() for path in (questions, history, answers, report)))

    def test_cli_rejects_unencodable_official_rows_before_creating_outputs(self):
        from scripts.eval_adapters import main

        with tempfile.TemporaryDirectory(prefix="zmem-locomo-surrogate-") as tmp:
            directory = Path(tmp)
            source = directory / "source.json"
            output_dir = directory / "output"
            outputs = tuple(output_dir / name for name in ("questions", "history", "answers", "report"))
            argv = ["eval_adapters.py", *official_cli_args(source, *outputs)]
            for field in ("question", "text", "answer", "evidence"):
                data = official_fixture()
                if field == "text":
                    data[0]["conversation"]["session_2"][0][field] = "\ud800"
                elif field == "evidence":
                    data[0]["qa"][0][field] = ["\ud800"]
                else:
                    data[0]["qa"][0][field] = "\ud800"
                write_source(source, data)
                stderr = io.StringIO()
                with self.subTest(field=field), patch.object(sys, "argv", argv), redirect_stderr(stderr):
                    self.assertEqual(main(), 2)
                    self.assertIn("cannot convert", stderr.getvalue())
                    self.assertIn("surrogates not allowed", stderr.getvalue())
                    self.assertFalse(output_dir.exists())


if __name__ == "__main__":
    unittest.main()
