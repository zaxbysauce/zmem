"""Acceptance checks for independent answer and evidence scoring."""

from __future__ import annotations

import json
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_evidence_vs_answer():
    from scripts.eval_locomo import paired_flips, score_run

    questions = [
        {
            "id": key,
            "question": f"Question {key}?",
            "namespace": "project:locomo-test",
            "category": 1,
            "evidence_ids": evidence,
            "missing_evidence_ids": [],
        }
        for key, evidence in (
            ("a", ["A1", "A2"]),
            ("b", ["B1"]),
            ("c", ["C1", "C2"]),
            ("d", ["D1"]),
        )
    ]
    answers = [
        {"id": key, "answer": value}
        for key, value in (("a", "lantern"), ("b", "compass"), ("c", "postcard"), ("d", "journal"))
    ]
    reference = score_run(questions, answers, [
        {"id": "d", "retrieved_ids": ["D1"], "answer": None},
        {"id": "c", "retrieved_ids": ["C1", "C1"], "answer": "postcard"},
        {"id": "a", "retrieved_ids": ["A2", "A1"], "answer": "ink"},
        {"id": "b", "retrieved_ids": ["unlabeled-turn"], "answer": "compass"},
    ])["items"]
    by_id = {row["id"]: row for row in reference}
    assert len(by_id) == 4
    assert by_id["a"]["evidence_any"] is True
    assert by_id["a"]["evidence_all"] is True
    assert by_id["a"]["answer_correct"] is False
    assert by_id["a"]["abstained"] is False
    assert by_id["b"]["evidence_any"] is False
    assert by_id["b"]["evidence_all"] is False
    assert by_id["b"]["answer_correct"] is True
    assert by_id["c"]["evidence_any"] is True
    assert by_id["c"]["evidence_all"] is False
    assert by_id["d"]["evidence_all"] is True
    assert by_id["d"]["abstained"] is True

    candidate = score_run(questions, answers, [
        {"id": "a", "retrieved_ids": [], "answer": "lantern"},
        {"id": "b", "retrieved_ids": ["B1"], "answer": "ink"},
        {"id": "c", "retrieved_ids": ["C1"], "answer": "postcard"},
        {"id": "d", "retrieved_ids": ["D1"], "answer": None},
    ])["items"]
    flips = paired_flips(reference, list(reversed(candidate)))
    evidence = {"beneficial": 1, "harmful": 1, "beneficial_ids": ["b"],
                "harmful_ids": ["a"], "compared": 4}
    for metric in ("evidence_any", "evidence_all_known", "evidence_all"):
        assert flips[metric] == evidence
    assert flips["answer_correct"] == {
        **evidence, "beneficial_ids": ["a"], "harmful_ids": ["b"],
    }


def test_exclusions_and_adversarial_abstention():
    from scripts.eval_locomo import paired_flips, score_run

    questions = [
        {"id": "partial", "category": 1, "evidence_ids": ["d1"], "missing_evidence_ids": ["d2"]},
        {"id": "abstained", "category": 5, "evidence_ids": [], "missing_evidence_ids": []},
        {"id": "text-only", "category": 5, "evidence_ids": [], "missing_evidence_ids": []},
        {"id": "unrecorded", "category": 5, "evidence_ids": [], "missing_evidence_ids": []},
    ]
    answers = [{"id": q["id"], "answer": "CAFE\u0301" if q["id"] == "partial" else None}
               for q in questions]
    report = score_run(questions, answers, [
        {"id": "partial", "retrieved_ids": ["d1"], "answer": "  café  ",
         "injection_filtered": 2},
        {"id": "abstained", "retrieved_ids": [], "answer": None, "injection_filtered": 1},
        {"id": "text-only", "retrieved_ids": [], "answer": "not mentioned"},
        {"id": "unrecorded", "retrieved_ids": []},
    ])
    partial, abstained, text_only, unrecorded = report["items"]
    assert partial["evidence_any"] is True
    assert partial["evidence_all_known"] is True
    assert partial["evidence_all"] is None
    assert partial["answer_correct"] is True
    assert abstained["abstention_correct"] is True
    assert text_only["abstention_correct"] is False
    assert unrecorded["abstention_correct"] is None
    assert report["counts"]["abstention_correct"] == {"true": 1, "scored": 2, "excluded": 2}
    assert [row["injection_filtered"] for row in report["items"]] == [2, 1, 0, 0]
    assert report["injection_filtered"] == 3

    candidate = score_run(questions, answers, [
        {"id": "partial", "retrieved_ids": [], "answer": "café"},
        {"id": "abstained", "retrieved_ids": [], "answer": "fabricated"},
        {"id": "text-only", "retrieved_ids": [], "answer": None},
        {"id": "unrecorded", "retrieved_ids": [], "answer": None},
    ])
    flips = paired_flips(report["items"], candidate["items"])
    for metric in ("evidence_any", "evidence_all_known"):
        assert flips[metric]["compared"] == 1
        assert flips[metric]["harmful_ids"] == ["partial"]
    assert flips["evidence_all"]["compared"] == 0
    assert flips["abstention_correct"] == {
        "beneficial": 1, "harmful": 1, "beneficial_ids": ["text-only"],
        "harmful_ids": ["abstained"], "compared": 2,
    }


def _run_cli(source, out, *flags):
    from scripts.eval_locomo import main

    args = ["eval_locomo.py", "--input", str(source), "--out", str(out), *flags]
    stderr = StringIO()
    with patch.object(sys, "argv", args), redirect_stdout(StringIO()), redirect_stderr(stderr):
        try:
            status = main()
        except SystemExit as exc:
            status = exc.code
    return status, stderr.getvalue()


def test_report_cli_baseline_and_output_guards(tmp_path):
    from scripts.eval_locomo import convert_locomo_official

    source = tmp_path / "input.json"
    source.write_text(json.dumps([{
        "sample_id": "sample",
        "conversation": {"session_1": [{"dia_id": "D1:1", "speaker": "Ada", "text": "lantern"}]},
        "qa": [
            {"category": 1, "question": "What did Ada bring?", "answer": "lantern",
             "evidence": ["D1:1"]},
            {"category": 5, "question": "Where did Ada buy it?", "evidence": []},
        ],
    }]), encoding="utf-8")
    converted = convert_locomo_official(source)
    factual, adversarial = converted["questions"]
    observations = [{"id": factual["id"], "retrieved_ids": factual["evidence_ids"]},
                    {"id": adversarial["id"], "retrieved_ids": []}]
    responses = tmp_path / "responses.jsonl"
    responses.write_text("".join(json.dumps(row) + "\n" for row in [
        {"id": factual["id"], "answer": "lantern"},
        {"id": adversarial["id"], "answer": None},
    ]), encoding="utf-8")
    baseline = tmp_path / "baseline.json"
    report = tmp_path / "report.json"
    with patch("scripts.eval_locomo.retrieve", side_effect=lambda *_: [r.copy() for r in observations]) as recall:
        assert _run_cli(source, baseline) == (0, "")
        baseline_data = json.loads(baseline.read_bytes())
        assert baseline_data["retrieval"] == {"mode": "lexical+entity", "top_k": 5, "scope": "sample"}
        assert _run_cli(source, report, "--responses", str(responses), "--baseline", str(baseline)) == (0, "")
        data = json.loads(report.read_bytes())
        assert data["counts"]["answer_correct"] == {"true": 1, "scored": 1, "excluded": 1}
        assert data["counts"]["abstention_correct"] == {"true": 1, "scored": 1, "excluded": 1}
        assert data["paired"]["evidence_all"]["compared"] == 1
        assert data["paired"]["answer_correct"]["compared"] == 0

        for top_k in ("0", "51"):
            status, error = _run_cli(source, report, "--force", "--top-k", top_k)
            assert status == 2 and "--top-k must be between 1 and 50" in error
        status, error = _run_cli(source, report, "--force", "--baseline", str(baseline), "--top-k", "3")
        assert status == 2 and "same retrieval mode, top-k and scope" in error
        incompatible_baseline = tmp_path / "incompatible.json"
        for changed in ({"mode": "lexical"}, {"scope": "global"}):
            incompatible_baseline.write_text(json.dumps({
                **baseline_data, "retrieval": {**baseline_data["retrieval"], **changed},
            }), encoding="utf-8")
            status, error = _run_cli(source, report, "--force", "--baseline", str(incompatible_baseline))
            assert status == 2 and "same retrieval mode, top-k and scope" in error

        prior = report.read_bytes()
        status, error = _run_cli(source, report)
        assert status == 2 and "--out already exists" in error
        assert report.read_bytes() == prior
        alias = tmp_path / "hardlinked-input.json"
        os.link(source, alias)
        for protected, flags in (
            (source, ()), (alias, ()), (responses, ("--responses", str(responses))),
            (baseline, ("--baseline", str(baseline))),
        ):
            original = protected.read_bytes()
            status, error = _run_cli(source, protected, "--force", *flags)
            assert status == 2 and "--out must not overwrite an input file" in error
            assert protected.read_bytes() == original
        assert recall.call_count == 2

        assert _run_cli(source, report, "--force") == (0, "")
        assert report.read_bytes() != prior


if __name__ == "__main__":
    from tempfile import TemporaryDirectory

    test_evidence_vs_answer()
    test_exclusions_and_adversarial_abstention()
    with TemporaryDirectory(prefix="zmem-locomo-report-") as tmp:
        test_report_cli_baseline_and_output_guards(Path(tmp))
