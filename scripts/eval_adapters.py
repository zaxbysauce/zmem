"""Public-corpus adapters for the zmem eval gold format (issue #64, 9.3).

The `longmemeval` and toy `locomo` adapters produce gold JSONL for
scripts/eval_runner.py and `store.py tune-weights`:

    python scripts/eval_adapters.py --adapter longmemeval --input <path> --out <path>
    python scripts/eval_adapters.py --adapter locomo     --input <path> --out <path>

The `locomo-official` adapter produces question and dialogue history JSONL,
a separate answer key JSONL, and a conversion report for scripts/eval_locomo.py:

    python scripts/eval_adapters.py --adapter locomo-official --input <path> --out <path> --history-out <path> --answers-out <path> --report-out <path>

SKIP-IF-MISSING contract: when --input does not exist (or is unreadable) the
adapter prints "skipped: ..." to stdout and exits 0. CI never downloads
corpora or Hugging Face datasets; the adapters only run when an operator
points them at an on-disk corpus. No copyrighted eval text is committed —
tests/fixtures/adapters/ ships 3-row SYNTHETIC toy files that prove each
converter's mapping without reproducing any corpus content.

Gold items carry bucket "adapter", assert must_include_text, and validate
through storelib.eval_gold.load_gold. The official LoCoMo files use their own
schema with stable, sample-scoped turn and question IDs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import uuid
from collections import Counter
from itertools import combinations
from pathlib import Path

# Adapter namespaces: converted items are namespaced so loading a converted
# corpus alongside a hand-built store cannot collide with project rows.
_LONGMEMEVAL_NS = "project:eval-corpus-longmemeval"
_LOCOMO_NS = "project:eval-corpus-locomo"


def _gold_item(item_id: str, query: str, answer: str, namespace: str) -> dict:
    """One adapter gold item: assert the expected ANSWER text surfaces for the
    QUESTION (bucket 'adapter'; no ids — they are minted at import time)."""
    return {
        "id": item_id,
        "bucket": "adapter",
        "query": query,
        "namespace": namespace,
        "must_include_text": answer[:200],
    }


def convert_longmemeval(path: str, max_items: int | None) -> list[dict]:
    """LongMemEval-shaped JSONL: one JSON object per line with a question and
    its expected answer. Recognized fields (any alias is accepted):
    question_id|id, question|query, answer|expected_answer."""
    items = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError(
                    f"{path}:{lineno}: longmemeval row must be a JSON object, "
                    f"got {type(obj).__name__}")
            question = obj.get("question") or obj.get("query") or ""
            answer = obj.get("answer") or obj.get("expected_answer") or ""
            if not question or not answer:
                raise ValueError(
                    f"{path}:{lineno}: longmemeval row needs "
                    "'question'+'answer' (or query/expected_answer)")
            # Single prefix, whatever the source provided: a corpus id that
            # already carries "longmemeval-" must not get it twice.
            raw_id = obj.get("question_id") or obj.get("id")
            item_id = f"longmemeval-{raw_id}" if raw_id else f"longmemeval-{lineno}"
            items.append(_gold_item(item_id, question, answer, _LONGMEMEVAL_NS))
            if max_items is not None and len(items) >= max_items:
                break
    return items


def convert_locomo(path: str, max_items: int | None) -> list[dict]:
    """LoCoMo-shaped JSON: a list of conversations, each with a `conversation`
    list of turns carrying `speaker`/`text` (field aliases: role/content).
    Every other turn becomes a gold item asserting its own text surfaces for
    a query built from the turn (a structural round-trip, not a semantic
    benchmark pass)."""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        data = data.get("conversations", [])
    if not isinstance(data, list):
        raise ValueError(f"{path}: locomo corpus must be a list of conversations")
    items = []
    for conv_i, conv in enumerate(data, start=1):
        if not isinstance(conv, dict):
            raise ValueError(
                f"{path}: locomo conversation {conv_i} must be an object, "
                f"got {type(conv).__name__}")
        turns = conv.get("conversation") or conv.get("turns") or []
        if not isinstance(turns, list):
            raise ValueError(
                f"{path}: locomo conversation {conv_i} 'conversation' field "
                f"must be a list, got {type(turns).__name__}")
        for turn_i, turn in enumerate(turns, start=1):
            if not isinstance(turn, dict):
                raise ValueError(
                    f"{path}: locomo c{conv_i} turn {turn_i} must be an "
                    f"object, got {type(turn).__name__}")
            speaker = turn.get("speaker") or turn.get("role") or "speaker"
            text = turn.get("text") or turn.get("content") or ""
            if not text:
                continue
            items.append(_gold_item(
                f"locomo-c{conv_i}-t{turn_i}",
                f"{speaker}: {text[:160]}",
                text,
                _LOCOMO_NS,
            ))
            if max_items is not None and len(items) >= max_items:
                return items
    return items


ADAPTERS = {
    "longmemeval": convert_longmemeval,
    "locomo": convert_locomo,
}

_SESSION = re.compile(r"session_([1-9][0-9]*)")


def _locomo_id(sample: str, kind: str, item: str) -> str:
    name = json.dumps(["locomo", sample, kind, item], ensure_ascii=False)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def convert_locomo_official(path: str | Path, max_items: int | None = None) -> dict:
    """Split the release into scoped history, questions, and answer keys.

    The report covers all samples and turns. Category and evidence counts cover
    the returned questions, whose count is also available as ``questions``.
    """
    if max_items is not None and max_items < 1:
        raise ValueError("max_items must be positive")
    with Path(path).open("rb") as fh:
        raw = fh.read(64 * 1024 * 1024 + 1)
    if len(raw) > 64 * 1024 * 1024:
        raise ValueError("LoCoMo corpus exceeds 64 MiB")
    samples = json.loads(raw)
    if not isinstance(samples, list) or not samples:
        raise ValueError("official LoCoMo corpus must be a nonempty list of samples")
    history, questions, answers = [], [], []
    sample_ids = set()
    unavailable_turns = 0
    for sample in samples:
        if not isinstance(sample, dict):
            raise ValueError("LoCoMo sample must be an object")
        sample_id = sample.get("sample_id")
        if not isinstance(sample_id, str) or not sample_id.strip() or sample_id in sample_ids:
            raise ValueError(f"invalid or duplicate LoCoMo sample_id: {sample_id!r}")
        sample_ids.add(sample_id)
        namespace = f"project:eval-locomo-{_locomo_id(sample_id, 'namespace', '')}"
        conversation, qa = sample.get("conversation"), sample.get("qa")
        if not isinstance(conversation, dict) or not isinstance(qa, list):
            raise ValueError(f"{sample_id}: expected a conversation object and QA list")
        sessions = [(int(m[1]), key) for key in conversation if (m := _SESSION.fullmatch(key))]
        if not sessions:
            raise ValueError(f"{sample_id}: no numbered conversation sessions")
        refs, seen = {}, set()
        for session_num, key in sorted(sessions):
            turns = conversation[key]
            timestamp = conversation.get(key + "_date_time", "")
            if not isinstance(turns, list) or not isinstance(timestamp, str):
                raise ValueError(f"{sample_id}: malformed {key}")
            for turn in turns:
                if not isinstance(turn, dict):
                    raise ValueError(f"{sample_id}: expected a dialogue turn in {key}")
                dia_id, speaker, content = (turn.get(k) for k in ("dia_id", "speaker", "text"))
                caption = turn.get("blip_caption")
                if (not isinstance(dia_id, str) or not dia_id.strip() or dia_id in seen
                        or not isinstance(speaker, str) or not speaker.strip()
                        or not isinstance(content, str)
                        or (caption is not None and not isinstance(caption, str))):
                    raise ValueError(f"{sample_id}: malformed or duplicate dialogue {dia_id!r}")
                seen.add(dia_id)
                if not content.strip() and not (caption or "").strip():
                    unavailable_turns += 1
                    continue
                stable_id = _locomo_id(sample_id, "turn", dia_id)
                refs[dia_id] = stable_id
                history.append({
                    "id": stable_id, "namespace": namespace, "dia_id": dia_id,
                    "speaker": speaker, "text": content, "session": session_num,
                    "session_date_time": timestamp, "image_caption": caption,
                })
        for index, row in enumerate(qa):
            if not isinstance(row, dict):
                raise ValueError(f"{sample_id}: QA entry {index} must be an object")
            question, category = row.get("question"), row.get("category")
            evidence, answer = row.get("evidence", []), row.get("answer")
            if (not isinstance(question, str) or not question.strip()
                    or type(category) is not int or category not in range(1, 6)
                    or not isinstance(evidence, list)
                    or any(not isinstance(ref, str) or not ref.strip() for ref in evidence)
                    or (answer is not None and type(answer) not in (str, int))):
                raise ValueError(f"{sample_id}: malformed QA entry {index}")
            evidence = list(dict.fromkeys(evidence))
            item_id = _locomo_id(sample_id, "qa", str(index))
            questions.append({
                "id": item_id, "namespace": namespace, "question": question,
                "category": category, "evidence_ids": [refs[ref] for ref in evidence if ref in refs],
                "missing_evidence_ids": [ref for ref in evidence if ref not in refs],
            })
            answers.append({"id": item_id, "answer": answer})
    total_questions = len(questions)
    questions, answers = questions[:max_items], answers[:max_items]
    report = {
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "samples": len(sample_ids), "history_turns": len(history),
        "unavailable_turns": unavailable_turns,
        "captioned_turns": sum(bool((r["image_caption"] or "").strip()) for r in history),
        "questions": len(questions),
        "total_questions": total_questions,
        "evaluated_questions": len(questions),
        "max_items": max_items,
        "truncated": len(questions) < total_questions,
        "categories": dict(sorted(Counter(str(q["category"]) for q in questions).items())),
        "questions_with_missing_evidence": sum(bool(q["missing_evidence_ids"]) for q in questions),
        "unresolved_references": sum(len(q["missing_evidence_ids"]) for q in questions),
        "questions_without_evidence": sum(
            not (q["evidence_ids"] or q["missing_evidence_ids"]) for q in questions
        ),
    }
    return {"history": history, "questions": questions, "answers": answers, "report": report}


def _jsonl_line(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False) + "\n"


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(_jsonl_line(row))


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="eval_adapters.py",
        description="Convert a local corpus to zmem gold JSONL or official LoCoMo files "
                    "(skips cleanly when the corpus is not on disk)")
    ap.add_argument("--adapter", required=True, choices=sorted([*ADAPTERS, "locomo-official"]),
                    help="which corpus format to convert")
    ap.add_argument("--input", required=True,
                    help="path to the on-disk corpus file (never downloaded; "
                         "a missing path prints 'skipped' and exits 0)")
    ap.add_argument("--out", required=True,
                    help="path of the converted gold or official question JSONL")
    ap.add_argument("--history-out", type=Path, help="official dialogue history JSONL")
    ap.add_argument("--answers-out", type=Path, help="official answer key JSONL")
    ap.add_argument("--report-out", type=Path, help="official conversion report JSON")
    ap.add_argument("--max-items", type=int, default=None,
                    help="optional positive cap on gold items or official LoCoMo questions "
                         "and answer keys; official dialogue history stays complete")
    args = ap.parse_args()

    if args.max_items is not None and args.max_items < 1:
        ap.error(f"--max-items must be a positive integer, got {args.max_items}")

    src = Path(args.input)
    if not src.is_file():
        print(f"skipped: {args.adapter} corpus not found at {args.input}")
        return 0

    official = args.adapter == "locomo-official"
    sidecars = (args.history_out, args.answers_out, args.report_out)
    if official:
        if any(path is None for path in sidecars):
            ap.error("locomo-official requires --history-out, --answers-out and --report-out")
        paths = (src, Path(args.out), *sidecars)
        if any(a.resolve() == b.resolve() or (a.exists() and b.exists() and a.samefile(b))
               for a, b in combinations(paths, 2)):
            ap.error("official corpus input and outputs must all be distinct files")
    elif any(path is not None for path in sidecars):
        ap.error("output sidecars require --adapter locomo-official")

    try:
        if official:
            converted = convert_locomo_official(src, args.max_items)
            items = converted["questions"]
            # JSON accepts escaped lone surrogates that cannot be written as
            # UTF-8. Check every JSONL row before opening any destination.
            for rows in (items, converted["history"], converted["answers"]):
                for row in rows:
                    _jsonl_line(row).encode("utf-8")
        else:
            items = ADAPTERS[args.adapter](str(src), args.max_items)
    except (ValueError, RecursionError) as exc:
        print(f"[eval] adapter {args.adapter}: cannot convert {args.input}: "
              f"{exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        # The skip-if-missing contract covers unreadable corpora too: an
        # on-disk path that cannot be opened (permissions, share violation)
        # is the same operator situation as a corpus that was never fetched.
        print(f"skipped: {args.adapter} corpus not readable at {args.input} "
              f"({exc})")
        return 0

    if not items:
        # An empty gold file would be reported as success here and then
        # rejected by the runner's loader — refuse it at the source instead.
        print(f"[eval] adapter {args.adapter}: {args.input} produced no "
              f"convertible items", file=sys.stderr)
        return 2

    out = Path(args.out)
    _write_jsonl(out, items)
    if official:
        _write_jsonl(args.history_out, converted["history"])
        _write_jsonl(args.answers_out, converted["answers"])
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(json.dumps(converted["report"], indent=2) + "\n", encoding="utf-8")
    item_label = "question(s)" if official else "gold item(s)"
    print(f"[eval] adapter {args.adapter}: wrote {len(items)} {item_label} "
          f"to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
