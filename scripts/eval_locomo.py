"""Run isolated lexical and entity retrieval on official LoCoMo."""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from pathlib import Path
from tempfile import NamedTemporaryFile

if __package__:
    from .eval_adapters import convert_locomo_official
    from .eval_locomo_store import retrieve
else:
    from eval_adapters import convert_locomo_official
    from eval_locomo_store import retrieve


_METRICS = (
    "evidence_any", "evidence_all_known", "evidence_all",
    "answer_correct", "abstained", "abstention_correct",
)
_PAIRED = (
    "evidence_any", "evidence_all_known", "evidence_all",
    "answer_correct", "abstention_correct",
)
_SCORING = {
    "answer": "exact match after Unicode NFKC, casefold, and whitespace collapse",
    "abstention": "explicit JSON null; omitted answer is unscored",
    "category_5": "count correct abstentions and false answers separately",
    "evidence_all": "exclude questions with empty or unresolved evidence annotations",
    "evidence_any_and_all_known": "score against the resolvable evidence subset",
    "injection_filtered": "recall filter omissions summed across queries; turns can recur",
    "upstream_score_compatible": False,
}


def _by_id(rows: list[dict], description: str) -> dict[str, dict]:
    indexed = {}
    for row in rows:
        item = row.get("id") if isinstance(row, dict) else None
        if not isinstance(item, str) or not item.strip() or item in indexed:
            raise ValueError(f"invalid or duplicate {description} ID: {item!r}")
        indexed[item] = row
    return indexed


def _normalized_answer(value: str | int) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value)).casefold().split())


def _counts(items: list[dict]) -> dict:
    counts = {}
    for metric in _METRICS:
        known = [row[metric] for row in items if row[metric] is not None]
        counts[metric] = {
            "true": sum(known), "scored": len(known), "excluded": len(items) - len(known),
        }
    return counts


def score_run(questions: list[dict], answers: list[dict], observations: list[dict]) -> dict:
    """Score ranks and recorded responses independently for each question."""
    keys = _by_id(questions, "question")
    gold = _by_id(answers, "answer-key")
    observed = _by_id(observations, "observation")
    if gold.keys() != keys.keys() or not observed.keys() <= keys.keys():
        raise ValueError("answer keys must match questions and observations must use known IDs")
    items = []
    for item_id, q in keys.items():
        row = observed.get(item_id, {})
        retrieved = row.get("retrieved_ids")
        injection_filtered = row.get("injection_filtered", 0)
        relevant = set(q["evidence_ids"])
        missing = q["missing_evidence_ids"]
        if retrieved is not None and (not isinstance(retrieved, list)
                                     or any(not isinstance(r, str) for r in retrieved)):
            raise ValueError(f"{item_id}: retrieved_ids must be an array of strings")
        if type(injection_filtered) is not int or injection_filtered < 0:
            raise ValueError(f"{item_id}: injection_filtered must be a non-negative integer")
        if relevant and retrieved is not None:
            any_hit = bool(relevant.intersection(retrieved))
            all_known = relevant.issubset(retrieved)
        else:
            any_hit = all_known = None
        abstained = (row["answer"] is None) if "answer" in row else None
        answer_correct = abstention_correct = None
        expected = gold[item_id]["answer"]
        if abstained is not None:
            response = row["answer"]
            if response is not None and type(response) not in (str, int):
                raise ValueError(f"{item_id}: answer must be a string, integer or null")
            if q["category"] == 5:
                abstention_correct = abstained
            elif expected is not None:
                answer_correct = not abstained and (
                    _normalized_answer(response) == _normalized_answer(expected)
                )
        items.append({
            "id": item_id, "category": q["category"], "retrieved_ids": retrieved,
            "evidence_any": any_hit, "evidence_all_known": all_known,
            "evidence_all": None if missing else all_known,
            "missing_evidence_ids": missing,
            "injection_filtered": injection_filtered,
            "answer_correct": answer_correct, "abstained": abstained,
            "abstention_correct": abstention_correct,
        })
    categories = sorted({row["category"] for row in items})
    return {
        "items": items, "counts": _counts(items),
        "injection_filtered": sum(row["injection_filtered"] for row in items),
        "categories": {
            str(category): _counts([row for row in items if row["category"] == category])
            for category in categories
        },
    }


def paired_flips(reference_items: list[dict], candidate_items: list[dict]) -> dict:
    """Compare outcomes by question ID, preserving adverse and beneficial flips."""
    reference = _by_id(reference_items, "reference")
    candidate = _by_id(candidate_items, "candidate")
    if reference.keys() != candidate.keys():
        raise ValueError("paired reports must contain the same question IDs")
    result = {}
    for metric in _PAIRED:
        beneficial, harmful = [], []
        compared = 0
        for item_id, row in candidate.items():
            before, after = reference[item_id].get(metric), row.get(metric)
            if type(before) is not bool or type(after) is not bool:
                continue
            compared += 1
            if not before and after:
                beneficial.append(item_id)
            elif before and not after:
                harmful.append(item_id)
        result[metric] = {
            "beneficial": len(beneficial), "harmful": len(harmful),
            "beneficial_ids": beneficial, "harmful_ids": harmful, "compared": compared,
        }
    return result


def _read_responses(path: Path) -> dict[str, dict]:
    with path.open(encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh if line.strip()]
    indexed = _by_id(rows, "response")
    if any("answer" not in row for row in indexed.values()):
        raise ValueError("each response must include answer; use null for abstention")
    return indexed


def _write_report(path: Path, report: dict, force: bool) -> None:
    data = (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not force:
        with path.open("xb") as fh:
            fh.write(data)
        return

    # Replace the destination entry instead of modifying its inode in place.
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as fh:
            temporary = Path(fh.name)
            fh.write(data)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="official locomo10.json")
    parser.add_argument("--out", type=Path, required=True, help="evaluation report JSON")
    parser.add_argument("--force", action="store_true", help="replace an existing report")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--max-items", type=int, help="evaluate only the first N questions")
    parser.add_argument("--responses", type=Path, help="optional JSONL rows with id and answer")
    parser.add_argument("--baseline", type=Path, help="optional prior evaluation report")
    args = parser.parse_args()
    if not 1 <= args.top_k <= 50:
        parser.error("--top-k must be between 1 and 50")
    out = args.out.absolute()
    retrieval = {"mode": "lexical+entity", "top_k": args.top_k, "scope": "sample"}
    try:
        resolved_out = out.resolve()
        if any(path is not None and (path.resolve() == resolved_out
                                    or (path.exists() and out.exists() and path.samefile(out)))
               for path in (args.input, args.responses, args.baseline)):
            raise ValueError("--out must not overwrite an input file")
        if not args.force and (out.exists() or out.is_symlink()):
            raise ValueError("--out already exists; use --force to replace it")
        converted = convert_locomo_official(args.input, args.max_items)
        questions = converted["questions"]
        if not questions:
            raise ValueError("no scoreable questions in input")
        responses = _read_responses(args.responses) if args.responses else {}
        if responses.keys() - {q["id"] for q in questions}:
            raise ValueError("responses include unknown or unevaluated question IDs")
        baseline = None
        if args.baseline is not None:
            baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
            if not isinstance(baseline, dict):
                raise ValueError("baseline must be an evaluation report object")
            baseline_retrieval = baseline.get("retrieval")
            if baseline_retrieval != retrieval or type(baseline_retrieval["top_k"]) is not int:
                raise ValueError("baseline must use the same retrieval mode, top-k and scope")
            if (
                baseline["corpus"]["source_sha256"] != converted["report"]["source_sha256"]
                or baseline["scoring"] != _SCORING
                or _by_id(baseline["items"], "baseline").keys() != _by_id(questions, "question").keys()
            ):
                raise ValueError("baseline must use the same corpus, questions and scoring policy")

        queries = [{key: q[key] for key in ("id", "namespace", "question")} for q in questions]
        observations = retrieve(converted["history"], queries, args.top_k)
        for row in observations:
            if row["id"] in responses:
                row["answer"] = responses[row["id"]]["answer"]
        report = score_run(questions, converted["answers"], observations)
        report.update(corpus=converted["report"], scoring=_SCORING, retrieval=retrieval)
        if baseline is not None:
            report["paired"] = paired_flips(baseline["items"], report["items"])
        _write_report(out, report, args.force)
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        print(f"[eval-locomo] {exc}", file=sys.stderr)
        return 2
    print(f"[eval-locomo] evaluated {len(questions)} questions; wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
