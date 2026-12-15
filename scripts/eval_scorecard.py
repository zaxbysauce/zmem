"""Versioned evidence receipts shared by the offline evaluation runners."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

SCHEMA_VERSION = 1
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_STORE_BYTES = 512 * 1024 * 1024


class ScorecardError(ValueError):
    """The scorecard cannot safely measure or compare the supplied inputs."""


def add_arguments(parser):
    parser.add_argument("--scorecard", action="store_true", help="include the v1 evidence scorecard")
    parser.add_argument("--require-evidence", action="store_true", help="fail if there is insufficient evidence")
    parser.add_argument("--scorecard-baseline", help="compare with a compatible v1 report")
    parser.add_argument("--scorecard-paired", help="import paired boolean outcomes for eligible case IDs")
    parser.add_argument("--scorecard-row-out", help="write the dated scorecard object to a local JSON file")


def validate_flags(parser, args):
    if not args.scorecard and (
        args.require_evidence or args.scorecard_baseline or args.scorecard_paired or args.scorecard_row_out
    ):
        parser.error("scorecard options require --scorecard")


def _same_file(first, second):
    if os.path.normcase(str(first.resolve())) == os.path.normcase(str(second.resolve())):
        return True
    try:
        return first.samefile(second)
    except FileNotFoundError:
        return False


def validate_paths(args, inputs, *, extra_output_attrs=()):
    protected = [Path(path).expanduser() for path in inputs if path]
    protected.extend(Path(path).expanduser() for path in (args.scorecard_paired, args.scorecard_baseline) if path)
    for attr in ("json_out", "scorecard_row_out", *extra_output_attrs):
        raw = getattr(args, attr)
        if not raw:
            continue
        output = Path(raw).expanduser()
        if any(_same_file(output, other) for other in protected):
            raise ScorecardError("scorecard output must be distinct from inputs and other outputs")
        protected.append(output)
        setattr(args, attr, str(output))


def read_limited(path, limit=MAX_JSON_BYTES):
    source = Path(path).expanduser()
    if not source.is_file():
        raise ScorecardError("scorecard input must be a regular file")
    with source.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ScorecardError("scorecard input exceeds the byte limit")
    return data


def _strict_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ScorecardError("scorecard input contains a duplicate object key")
        obj[key] = value
    return obj


def _read_json(path):
    try:
        return json.loads(read_limited(path), object_pairs_hook=_strict_pairs)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ScorecardError("invalid scorecard JSON") from exc


def digest_json(value):
    data = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def stage_store(original, destination):
    """Read a coherent SQLite snapshot and hash the exact staged bytes."""
    original = Path(original).resolve()
    if not original.is_file():
        raise ScorecardError("scorecard store must be a regular file")
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(original) + suffix)
        if sidecar.is_file() and sidecar.stat().st_size:
            raise ScorecardError("scorecard requires a standalone SQLite snapshot")
    deadline = time.monotonic() + 20

    def check_progress(_status, remaining, total):
        if time.monotonic() >= deadline or total * page_size > MAX_STORE_BYTES:
            raise ScorecardError("scorecard snapshot exceeded the staging limit")

    try:
        with closing(sqlite3.connect(original.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as source:
            with closing(sqlite3.connect(destination)) as target:
                source.execute("BEGIN")
                page_size = source.execute("PRAGMA page_size").fetchone()[0]
                page_count = source.execute("PRAGMA page_count").fetchone()[0]
                if page_size * page_count > MAX_STORE_BYTES:
                    raise ScorecardError("scorecard SQLite snapshot exceeds the byte limit")
                source.backup(target, pages=128, progress=check_progress, sleep=0.02)
    except sqlite3.Error as exc:
        raise ScorecardError("cannot stage a consistent SQLite snapshot") from exc
    digest = hashlib.sha256()
    with destination.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def build_id(root):
    """Content identity of the evaluator and its Python runtime sources."""
    runtime = root / "skills" / "memory" / "scripts"
    paths = sorted(runtime.rglob("*.py"))
    paths.extend(root / "scripts" / name for name in (
        "eval_inject_runner.py", "eval_replay.py", "eval_scorecard.py",
    ))
    paths.append(root / "tests" / "fixtures" / "eval_store.py")
    return digest_json({
        path.relative_to(root).as_posix(): hashlib.sha256(read_limited(path).replace(b"\r\n", b"\n")).hexdigest()
        for path in paths
    })


def rate(numerator, denominator):
    return numerator / denominator if denominator else None


def receipt(*, kind, provenance, cohort, eligible, denominators, metrics, reasons, settings,
            evidence=None, rendering=None, generated_at=None):
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "status": "usable" if eligible else "insufficient_evidence",
        "generated_at": generated_at or datetime.now(timezone.utc).date().isoformat(),
        "cohort": cohort,
        "denominators": denominators,
        "metrics": metrics,
        "evidence": evidence,
        "rendering": rendering,
        "reason_counts": reasons,
        "provenance": provenance,
        "comparability": {
            "eligible_sha256": digest_json(sorted(eligible)),
            "settings": settings,
            "runtime": {"python": list(sys.version_info[:3]), "sqlite": sqlite3.sqlite_version},
        },
    }


def _paired(path, eligible):
    expected = {"id", "baseline_passed", "candidate_passed"}
    data = _read_json(path)
    if (not isinstance(data, dict) or set(data) != {"schema_version", "pairs"}
            or type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION
            or not isinstance(data["pairs"], list)):
        raise ScorecardError("invalid paired outcome schema")
    seen = set()
    wins = losses = ties = 0
    for item in data["pairs"]:
        if (not isinstance(item, dict) or set(item) != expected
                or not isinstance(item["id"], str)
                or type(item["baseline_passed"]) is not bool or type(item["candidate_passed"]) is not bool):
            raise ScorecardError("invalid paired outcome row")
        identifier = item["id"]
        if identifier in seen:
            raise ScorecardError("duplicate paired case ID")
        if identifier not in eligible:
            raise ScorecardError("paired case ID is outside the eligible cohort")
        seen.add(identifier)
        difference = int(item["candidate_passed"]) - int(item["baseline_passed"])
        wins += difference == 1
        losses += difference == -1
        ties += difference == 0
    return {"pairs": len(seen), "wins": wins, "losses": losses, "ties": ties}


def _compare(card, path):
    doc = _read_json(path)
    baseline = doc.get("scorecard") if isinstance(doc, dict) and "scorecard" in doc else doc
    if (not isinstance(baseline, dict) or type(baseline.get("schema_version")) is not int
            or baseline["schema_version"] != SCHEMA_VERSION):
        raise ScorecardError("incompatible scorecard baseline schema")
    if baseline.get("status") != "usable" or card["status"] != "usable":
        raise ScorecardError("incompatible scorecard baseline: insufficient evidence")
    fields = ("kind", "cohort", "comparability", "denominators")
    if any(digest_json(baseline.get(key)) != digest_json(card[key]) for key in fields):
        raise ScorecardError("incompatible scorecard baseline: evaluation cohort or settings differ")
    previous = baseline.get("provenance")
    if not isinstance(previous, dict):
        raise ScorecardError("incompatible scorecard baseline provenance")
    for key in ("corpus_sha256", "source_sha256", "profile"):
        if previous.get(key) != card["provenance"][key]:
            raise ScorecardError(f"incompatible scorecard baseline: {key} differs")
    previous_build = previous.get("build")
    if not isinstance(previous_build, str) or not re.fullmatch(r"[a-f0-9]{64}", previous_build):
        raise ScorecardError("incompatible scorecard baseline build")
    original_metrics = baseline.get("metrics")
    if not isinstance(original_metrics, dict) or original_metrics.keys() != card["metrics"].keys():
        raise ScorecardError("incompatible scorecard baseline metrics")
    deltas = {}
    for key, current in card["metrics"].items():
        original = original_metrics[key]
        if original is not None and (type(original) not in (int, float) or not 0 <= original <= 1):
            raise ScorecardError("invalid scorecard baseline metric")
        if (original is None) != (current is None):
            raise ScorecardError("incompatible scorecard baseline metric availability")
        deltas[key] = None if original is None else current - original
    return {"baseline_build": previous_build, "metric_deltas": deltas}


def bind_optional_inputs(card, eligible, args):
    if args.scorecard_paired:
        card["paired"] = _paired(args.scorecard_paired, eligible)
    if args.scorecard_baseline:
        card["comparison"] = _compare(card, args.scorecard_baseline)


def write_row(path, card):
    destination = Path(path).expanduser()
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                dir=destination.parent, prefix=f".{destination.name}.", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(card, stream, indent=2, ensure_ascii=True, allow_nan=False)
            stream.write("\n")
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
