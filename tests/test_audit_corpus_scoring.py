"""Acceptance checks for independent answer and evidence scoring."""

from __future__ import annotations

import sys
from pathlib import Path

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
    assert flips["evidence_all"]["beneficial"] == 1
    assert flips["evidence_all"]["harmful"] == 1
    assert flips["answer_correct"]["beneficial"] == 1
    assert flips["answer_correct"]["harmful"] == 1


def test_exclusions_and_adversarial_abstention():
    from scripts.eval_locomo import score_run

    questions = [
        {"id": "partial", "category": 1, "evidence_ids": ["d1"], "missing_evidence_ids": ["d2"]},
        {"id": "abstained", "category": 5, "evidence_ids": [], "missing_evidence_ids": []},
        {"id": "text-only", "category": 5, "evidence_ids": [], "missing_evidence_ids": []},
        {"id": "unrecorded", "category": 5, "evidence_ids": [], "missing_evidence_ids": []},
    ]
    answers = [{"id": q["id"], "answer": "CAFE\u0301" if q["id"] == "partial" else None}
               for q in questions]
    report = score_run(questions, answers, [
        {"id": "partial", "retrieved_ids": ["d1"], "answer": "  café  "},
        {"id": "abstained", "retrieved_ids": [], "answer": None},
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


if __name__ == "__main__":
    test_evidence_vs_answer()
    test_exclusions_and_adversarial_abstention()
