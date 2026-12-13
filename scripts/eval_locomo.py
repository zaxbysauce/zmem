"""Run isolated lexical and entity retrieval on official LoCoMo."""

from __future__ import annotations

import argparse
import json
import math
import sys
import unicodedata
from pathlib import Path
from tempfile import NamedTemporaryFile

if __package__:
    from .eval_adapters import convert_locomo_official
    from .eval_locomo_store import retrieve, retrieve_comparison_arm
else:
    from eval_adapters import convert_locomo_official
    from eval_locomo_store import retrieve, retrieve_comparison_arm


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
_COMPARISON_ARMS = ("lexical", "hybrid", "matched", "multihop")
_COMPARISON_NONLEXICAL = ("hybrid", "matched", "multihop")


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


def _percentile(samples: list[float], percentile: float) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    index = max(0, min(len(ordered) - 1, math.ceil(percentile * len(ordered)) - 1))
    return ordered[index]


def _comparison_report(
    history: list[dict], questions: list[dict], answers: list[dict], queries: list[dict], *,
    top_k: int, token_budget: int, responses: dict[str, dict],
    model_dir: Path | None, embedding_profile: str | None = None,
    rerank: bool = False,
) -> tuple[dict, dict, dict]:
    """Run isolated arms and score candidate, top-k, and rendered evidence."""
    reports: dict[str, dict] = {}
    arm_outputs: dict[str, dict] = {}
    for name in _COMPARISON_ARMS:
        result = retrieve_comparison_arm(
            # Every worker reimports the identical history into a private store.
            history,
            queries,
            top_k,
            token_budget,
            arm=name,
            model_dir=str(model_dir) if model_dir is not None else None,
            embedding_profile=embedding_profile,
            rerank=rerank,
        )
        status = result.get("status", "available")
        if status not in {"available", "unavailable"}:
            raise RuntimeError(f"LoCoMo {name} worker returned status {status!r}")
        rows_by_id = {
            row.get("id"): row for row in result.get("observations", [])
            if isinstance(row, dict) and isinstance(row.get("id"), str)
        }
        expected_ids = {query["id"] for query in queries}
        if status == "available" and rows_by_id.keys() != expected_ids:
            raise RuntimeError(f"LoCoMo {name} worker did not return the same question IDs")

        candidate_observations = []
        top_k_observations = []
        rendered_observations = []
        for query in queries:
            row = rows_by_id.get(query["id"], {})
            answer = responses.get(query["id"])
            candidate = {
                "id": query["id"],
                "retrieved_ids": row.get("candidate_ids", []) if status == "available" else [],
                "injection_filtered": row.get("injection_filtered", 0),
            }
            top = {
                "id": query["id"],
                "retrieved_ids": row.get("retrieved_ids", []) if status == "available" else [],
                "injection_filtered": row.get("injection_filtered", 0),
            }
            rendered = {
                "id": query["id"],
                "retrieved_ids": row.get("rendered_ids", []) if status == "available" else [],
                "injection_filtered": row.get("injection_filtered", 0),
            }
            if answer is not None:
                candidate["answer"] = answer["answer"]
                top["answer"] = answer["answer"]
                rendered["answer"] = answer["answer"]
            candidate_observations.append(candidate)
            top_k_observations.append(top)
            rendered_observations.append(rendered)

        candidate_report = score_run(questions, answers, candidate_observations)
        top_k_report = score_run(questions, answers, top_k_observations)
        rendered_report = score_run(questions, answers, rendered_observations)
        # Issue #558 AC3 (owner in-scope ruling): the reranked ordering is a
        # distinct comparison outcome — scored by the same scorer over the
        # same tasks/budget whenever the rerank lane actually executed;
        # explicitly null otherwise (never a silent copy of the rendered
        # report).
        rerank_executed = (status == "available"
                           and result.get("rerank_status") == "executed")
        reranked_observations = []
        for query in queries:
            row = rows_by_id.get(query["id"], {})
            reranked_obs = {
                "id": query["id"],
                "retrieved_ids": (row.get("reranked_ids", [])
                                  if rerank_executed else []),
                "injection_filtered": row.get("injection_filtered", 0),
            }
            answer = responses.get(query["id"])
            if answer is not None:
                reranked_obs["answer"] = answer["answer"]
            reranked_observations.append(reranked_obs)
        reranked_report = (score_run(questions, answers, reranked_observations)
                           if rerank_executed else None)
        reports[name] = {
            "candidate": candidate_report,
            "top_k": top_k_report,
            "rendered": rendered_report,
        }
        arm = {
            "top_k": top_k,
            "token_budget": token_budget,
            # Issue #558 (C3/PC-2): the identity and cost facts the child
            # executed — set by the worker from the env it pinned, so the
            # report can never name a provider the arm did not run.
            "embedding_profile": result.get("embedding_profile"),
            "semantic": result.get("semantic"),
            "space_marker": result.get("space_marker"),
            "rerank_requested": result.get("rerank_requested"),
            "rerank_enabled": result.get("rerank_enabled"),
            "rerank_status": result.get("rerank_status"),
            "rerank_reason": result.get("rerank_reason"),
            "rerank_query_reasons": result.get("rerank_query_reasons"),
            "rerank_covered_queries": result.get("rerank_covered_queries"),
            "rerank_total_queries": result.get("rerank_total_queries"),
            "reranker": result.get("reranker"),
            "reranker_configured": result.get("reranker_configured"),
            "rerank_scored": result.get("rerank_scored"),
            "rerank_latency_samples_ms": result.get("rerank_latency_samples_ms"),
            "peak_rss_mb": result.get("peak_rss_mb"),
            "ingest_bytes": result.get("ingest_bytes"),
            "setup_bytes": result.get("setup_bytes"),
            "counts": top_k_report["counts"],
            "categories": top_k_report["categories"],
            "candidate_counts": candidate_report["counts"],
            "top_k_counts": top_k_report["counts"],
            "rendered_counts": rendered_report["counts"],
            "reranked_counts": (reranked_report or {}).get("counts"),
            "candidate_complete": candidate_report["counts"]["evidence_all"],
            "top_k_complete": top_k_report["counts"]["evidence_all"],
            "rendered_complete": rendered_report["counts"]["evidence_all"],
            "reranked": reranked_report,
            "latency_ms": {"p50": None, "p95": None},
            # R9 (round 9): the definition describes the MEASURED samples —
            # whenever the rerank lane ran (executed OR partial), its
            # attempted scoring time is inside the samples, executed or not.
            "latency_definition": (
                "passive for-injection recall plus production gate and budget admission; "
                "excludes indexing and the active candidate/top-k pass"
                + ("; includes the reranker scoring call"
                   if result.get("rerank_latency_samples_ms") else "")
            ),
            "status": status,
        }
        if status == "unavailable":
            reason = result.get("unavailable_reason")
            if not isinstance(reason, str) or not reason.strip():
                raise RuntimeError(f"LoCoMo {name} unavailable arm omitted its reason")
            arm["unavailable_reason"] = reason
        else:
            resources = result.get("resources")
            if not isinstance(resources, dict):
                raise RuntimeError(f"LoCoMo {name} worker omitted resource measurements")
            arm["resources"] = resources
            samples = result.get("latency_samples_ms", [])
            if not isinstance(samples, list) or any(
                type(sample) not in (int, float) or not math.isfinite(sample) or sample < 0
                for sample in samples
            ):
                raise RuntimeError(f"LoCoMo {name} worker returned invalid latency samples")
            arm["latency_ms"] = {
                "p50": _percentile(samples, 0.50),
                "p95": _percentile(samples, 0.95),
            }
        arm_outputs[name] = arm

    lexical_items = reports["lexical"]["top_k"]["items"]
    for name in _COMPARISON_NONLEXICAL:
        if arm_outputs[name]["status"] == "available":
            arm_outputs[name]["paired_vs_lexical"] = paired_flips(
                lexical_items, reports[name]["top_k"]["items"],
            )
            arm_outputs[name]["paired_rendered_vs_lexical"] = paired_flips(
                reports["lexical"]["rendered"]["items"], reports[name]["rendered"]["items"],
            )
            if (arm_outputs[name].get("rerank_status") == "executed"
                    and arm_outputs[name].get("reranked") is not None):
                # Issue #558 AC3: the reranked ordering compared pair-wise
                # against the production rendered ordering.
                arm_outputs[name]["paired_reranked_vs_rendered"] = paired_flips(
                    reports[name]["rendered"]["items"],
                    arm_outputs[name]["reranked"]["items"],
                )

    paired_by_category = {}
    categories = sorted({row["category"] for row in lexical_items})
    for category in categories:
        reference = [row for row in lexical_items if row["category"] == category]
        comparisons = {}
        for name in _COMPARISON_NONLEXICAL:
            if arm_outputs[name]["status"] == "unavailable":
                comparisons[name] = {}
            else:
                candidate = [
                    row for row in reports[name]["top_k"]["items"]
                    if row["category"] == category
                ]
                comparisons[name] = paired_flips(reference, candidate)
        paired_by_category[str(category)] = comparisons
    return reports["lexical"]["top_k"], arm_outputs, paired_by_category


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="official locomo10.json")
    parser.add_argument("--out", type=Path, required=True, help="evaluation report JSON")
    parser.add_argument("--force", action="store_true", help="replace an existing report")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--max-items", type=int, help="evaluate only the first N questions")
    parser.add_argument("--responses", type=Path, help="optional JSONL rows with id and answer")
    parser.add_argument("--baseline", type=Path, help="optional prior evaluation report")
    parser.add_argument(
        "--compare-multihop", action="store_true",
        help="compare isolated lexical, hybrid, matched and multi-hop retrieval arms",
    )
    parser.add_argument(
        "--token-budget", type=int, default=512,
        help="shared whole-row render budget for --compare-multihop (default: 512)",
    )
    parser.add_argument(
        "--model-dir", type=Path,
        help="read-only directory with a preinstalled minilm model for the hybrid arm",
    )
    parser.add_argument(
        "--embedding-profile", dest="embedding_profile",
        help="embedding profile for the hybrid comparison arm "
             "(default: minilm with --model-dir, otherwise the artifact-free "
             "fake profile; issue #558 provider-parameterized comparison)",
    )
    parser.add_argument(
        "--rerank", action="store_true",
        help="score the hybrid arm's rendered final set through the "
             "configured reranker in shadow mode (issue #558 AC3, owner "
             "in-scope ruling); the arm record carries the executed reranker "
             "identity and the scored-row count",
    )
    args = parser.parse_args()
    if not 1 <= args.top_k <= 50:
        parser.error("--top-k must be between 1 and 50")
    if args.compare_multihop and not 1 <= args.token_budget <= 6000:
        parser.error("--token-budget must be between 1 and 6000")
    out = args.out.absolute()
    retrieval = {"mode": "lexical+entity", "top_k": args.top_k, "scope": "sample"}
    try:
        resolved_out = out.resolve()
        if args.model_dir is not None:
            model_root = args.model_dir.expanduser().resolve()
            if resolved_out == model_root or model_root in resolved_out.parents:
                raise ValueError("--out must not be inside --model-dir")
        if any(path is not None and (path.resolve() == resolved_out
                                    or (path.exists() and out.exists() and path.samefile(out)))
               for path in (args.input, args.responses, args.baseline)):
            raise ValueError("--out must not overwrite an input file")
        if not args.force and (out.exists() or out.is_symlink()):
            raise ValueError("--out already exists; use --force to replace it")
        if not args.compare_multihop and (args.rerank or args.embedding_profile):
            raise ValueError(
                "--rerank and --embedding-profile require --compare-multihop"
            )
        if args.embedding_profile is not None and args.embedding_profile not in (
                "fake", "managed"):
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                                   / "skills" / "memory" / "scripts"))
            try:
                from embed_profiles import profile_names

                known = profile_names()
            finally:
                sys.path.pop(0)
            if args.embedding_profile not in known:
                raise ValueError(
                    f"unknown embedding profile: {args.embedding_profile}")
        if args.compare_multihop and args.responses is not None:
            raise ValueError(
                "--responses cannot be used with --compare-multihop; "
                "comparison responses must be keyed by arm"
            )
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
        if args.compare_multihop:
            report, arms, paired_by_category = _comparison_report(
                converted["history"], questions, converted["answers"], queries,
                top_k=args.top_k, token_budget=args.token_budget,
                responses=responses, model_dir=args.model_dir,
                rerank=args.rerank,
                embedding_profile=args.embedding_profile,
            )
            report.update(
                arms=arms,
                paired_by_category=paired_by_category,
                top_k=args.top_k,
                token_budget=args.token_budget,
            )
        else:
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
