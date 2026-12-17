"""Offline INJECTION eval runner for the zmem memory store (issue #111).

The precision gold that runs the REAL inject gate and token budget and scores
the rendered set — Workstream B, PR 3 of 4. Where ``scripts/eval_runner.py``
measures raw recall on a narrowed pipeline (issue #64), this runner drives
the hook's actual injection lane for every gold item:

    user-prompt  -> recall_memory(..., limit=k, include_global=True,
                                  global_limit=3, for_injection=True)
                    (MMR on, default link expansion; ops items compose via
                    the SAME compose_inject_query the hook and the legacy
                    harness use)
    pretool      -> same recall flags, query = the item's ops-token string
                    (what the hook derives from the in-flight command)
    subagent     -> same recall flags, query = task text truncated to the
                    hook's 500-char cap
    precompact   -> recent_memory(limit=3, min_confidence=0.5,
                                  include_global=True, global_limit=2,
                                  for_injection=True)

Every call runs ``as_json=True`` (the harness scores the same envelope the
hook parses: reason / candidate_ids / tokens_used / tokens_budget) and
``no_telemetry=True`` (zero-write read). Metrics are computed from the
rendered rows after verifying they appear in the rendered fence text, and
the lane's gate/budget invariants are re-derived from pure primitives —
a stubbed gate or token budget makes the harness REFUSE (exit 2), never
silently score.

Metrics (all from the rendered set, reported overall and per moment):
hit_at_k, precision_at_k, false_injection_rate, empty_pool_rate, mrr —
side by side, per issue #111.

Isolation + determinism contract (mirrors scripts/eval_runner.py):
* ``--store`` is REQUIRED — the operator home store is never touched.
* A missing store is built at the exact --store path by
  ``tests/fixtures/eval_store.py`` (the same deterministic corpus the
  recall gold uses — 82 rows since the issue #234 type-boost reseed;
  the four moments are different queries against the SAME store).
* The fixture BASE_ENV determinism pins (fake embedder, no model
  downloads) are forced BEFORE storelib is imported; ZMEM_TEST_NOW is
  pinned to the corpus sentinel.
* Record-only by default: exit 0 on a completed run REGARDLESS of scores;
  exit 1 only on an explicit ratchet flag breach (--fail-under-precision,
  --fail-under-false-injection, or a --compare-baseline delta); exit 2 on
  operational errors (missing --store value, invalid gold, unbuildable
  store, a bypass-invariant violation, an unreadable baseline).

Provenance note (issue #111 scope 2): the 102 labeled positives (100 pre-#234 + the 2 type-boost items) and the
negative-control seed in ``eval/injection_gold.jsonl`` are committed,
deterministic fixtures. The maintainer's REAL prompt log window is operator
content and stays uncommitted (same convention as ``self-corpus-results.json``
in .gitignore); pass ``--gold <local labeled jsonl>`` to evaluate it with
zero code changes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__:
    from . import eval_scorecard
else:
    # File-based loaders do not add this script's directory to sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import eval_scorecard
    finally:
        sys.path.pop(0)

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
DEFAULT_GOLD = REPO_ROOT / "eval" / "injection_gold.jsonl"
DEFAULT_BASELINE = REPO_ROOT / "eval" / "baseline-injection.json"

# The rate keys compared against a baseline (and gated by the ratchet
# flags). Deterministic floats in [0, 1].
BASELINE_RATE_KEYS = (
    "hit_at_k",
    "precision_at_k",
    "false_injection_rate",
    "empty_pool_rate",
    "mrr",
)


def _bootstrap_env(store: str) -> None:
    """Force the model-absent/deterministic env BEFORE storelib is imported
    (identical contract to scripts/eval_runner.py: storelib freezes
    STORE_PATH and env-derived tunables at import time). The determinism
    pins come from the fixture's own BASE_ENV — ONE source of truth shared
    with the corpus builder — and are OVERWRITTEN, not setdefault: an
    ambient ZMEM_MODELS_DIR / ZMEM_LINK_THRESHOLD must not leak into an
    eval run."""
    os.environ["ZMEM_STORE"] = store
    sys.path.insert(0, str(FIXTURES_DIR))
    from eval_store import BASE_ENV, EVAL_PIN_TS  # noqa: E402

    for key, value in BASE_ENV.items():
        os.environ[key] = value
    os.environ["ZMEM_EMBED_PROFILE"] = "fake"
    os.environ["ZMEM_TEST_NOW"] = EVAL_PIN_TS
    os.environ.setdefault("PYTHONUTF8", "1")


def _ensure_store(store: str) -> None:
    """Build the deterministic corpus at `store` when it does not exist."""
    if Path(store).exists():
        return
    from eval_store import build_eval_store  # noqa: E402  (path set above)

    print(
        f"[eval] store not found; building deterministic eval corpus at {store}",
        file=sys.stderr,
    )
    try:
        build_eval_store(store)
    except Exception as exc:
        print(
            f"[eval] cannot build eval store at {store}: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        sys.exit(2)


def _load_baseline(path: str) -> dict:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[eval] cannot read baseline {path}: {exc}", file=sys.stderr)
        sys.exit(2)
    metrics = doc.get("metrics") if isinstance(doc, dict) else None
    if not isinstance(metrics, dict):
        print(f"[eval] baseline {path} has no metrics object", file=sys.stderr)
        sys.exit(2)
    missing = [k for k in BASELINE_RATE_KEYS if k not in metrics]
    if missing:
        print(
            f"[eval] baseline {path} metrics missing keys: " + ", ".join(missing),
            file=sys.stderr,
        )
        sys.exit(2)
    for key in BASELINE_RATE_KEYS:
        value = metrics[key]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            print(
                f"[eval] baseline {path} metric {key} is not numeric: " f"{value!r}",
                file=sys.stderr,
            )
            sys.exit(2)
    return doc


def _compare_baseline(metrics: dict, baseline_path: str) -> int:
    """Print per-metric deltas against the baseline. Exit 1 when any shared
    rate differs — this flag IS the future one-flag CI ratchet."""
    doc = _load_baseline(baseline_path)
    baseline = doc["metrics"]
    drift = []
    for key in BASELINE_RATE_KEYS:
        base_v = float(baseline[key])
        cur_v = float(metrics[key])
        if base_v != cur_v:
            drift.append((key, base_v, cur_v))
    if not drift:
        print(
            f"[eval] baseline match: all {len(BASELINE_RATE_KEYS)} metrics "
            f"equal {baseline_path}",
            file=sys.stderr,
        )
        return 0
    for key, base_v, cur_v in drift:
        print(
            f"[eval] DELTA {key}: baseline={base_v:.6f} current={cur_v:.6f} "
            f"delta={cur_v - base_v:+.6f}",
            file=sys.stderr,
        )
    print(
        f"[eval] baseline drift: {len(drift)}/{len(BASELINE_RATE_KEYS)} "
        f"metrics differ from {baseline_path}",
        file=sys.stderr,
    )
    return 1


def _git_commit_sha() -> str:
    """40-lowercase-hex HEAD of this repository (issue #126 provenance)."""
    import subprocess

    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
    except Exception as exc:  # noqa: BLE001 - diagnostic provenance path
        print(f"[eval] cannot read commit: {exc}", file=sys.stderr)
        raise SystemExit(2)
    sha = out.stdout.strip()
    if len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha):
        print(
            f"[eval] cannot read commit: unexpected git output {sha!r}", file=sys.stderr
        )
        raise SystemExit(2)
    return sha


def _apply_baseline_deltas(per_moment: dict, baseline_path: str) -> dict:
    """Issue #126: attach precision/false-injection deltas vs the SAME moment
    in the committed baseline to every per_moment block. The baseline is read
    on EVERY report run (a new operational dependency); an unreadable
    baseline or a missing per-moment key is a deterministic exit 2, never a
    NaN delta. Baseline moments absent from the run are simply ignored.
    """
    doc = _load_baseline(baseline_path)
    base_pm = doc.get("per_moment") if isinstance(doc, dict) else None
    if not isinstance(base_pm, dict):
        print(
            f"[eval] baseline {baseline_path} has no per_moment object", file=sys.stderr
        )
        sys.exit(2)
    for moment, block in per_moment.items():
        base_block = base_pm.get(moment)
        if not isinstance(base_block, dict):
            print(
                f"[eval] baseline {baseline_path} per_moment missing "
                f"moment {moment}",
                file=sys.stderr,
            )
            sys.exit(2)
        block["precision_delta"] = float(block["precision_at_k"]) - float(
            base_block["precision_at_k"]
        )
        block["false_injection_delta"] = float(block["false_injection_rate"]) - float(
            base_block["false_injection_rate"]
        )
    return per_moment


def _validity(conn, identifiers):
    """Reuse the validity interval from recall: [valid_from, valid_until)."""
    ids = sorted(identifiers)
    results = {}
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        marks = ", ".join("?" for _ in batch)
        results.update({
            row["id"]: row
            for row in conn.execute(
                f"SELECT id, namespace, ingestion_ts, valid_from, valid_until, superseded_at "
                f"FROM memory WHERE id IN ({marks})", batch,
            )
        })
    return results


def _instant(value):
    if not value:
        return None
    try:
        raw = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    except (AttributeError, ValueError, OverflowError):
        return None


def _temporal_evidence(reference, cutoff):
    if cutoff is None:
        return "expired_reference" if reference["superseded_at"] else None
    ingestion = _instant(reference["ingestion_ts"])
    lower = _instant(reference["valid_from"])
    upper = _instant(reference["valid_until"])
    if ingestion is None or (reference["valid_from"] and lower is None) or (reference["valid_until"] and upper is None):
        return "unknown_reference_time"
    if ingestion > cutoff or (lower is not None and lower > cutoff):
        return "future_reference"
    if upper is not None and upper <= cutoff:
        return "expired_reference"
    return None


def _scorecard(conn, args, items, rows, gold_sha, store_sha):
    from storelib.inject import (
        _gate_constants, _inject_abstain_enabled, _lane_floors, _trust_floor, _user_global_floor,
        inject_recent_floor, inject_score_margin,
    )
    from storelib.recall import _expand_namespace_aliases
    from storelib.schema import GLOBAL_NAMESPACE
    evidence = dict.fromkeys((
        "any_hits", "partial_hits", "full_support", "misses", "false_injections",
        "justified_silence", "forbidden_evidence",
    ), 0)
    reasons = dict.fromkeys((
        "missing_reference", "future_reference", "expired_reference", "unknown_reference_time",
        "out_of_scope", "unlabeled",
    ), 0)
    rendering = {"tokens_used": 0, "tokens_budget": 0}
    eligible = set()
    positive = negative = 0
    precision_total = 0.0
    measured_budgets = []
    for item, row in zip(items, rows, strict=True):
        required = set(item.must_include_ids)
        rendered = set(row["rendered_ids"])
        cutoff = _instant(row["as_of"])
        if row["as_of"] and cutoff is None:
            raise eval_scorecard.ScorecardError("unknown_decision_time")
        validity = _validity(conn, required | rendered)
        scoped = _expand_namespace_aliases(conn, item.namespace) if item.namespace else None
        allowed = (set(scoped) | set(_expand_namespace_aliases(conn, GLOBAL_NAMESPACE))) if scoped else None
        temporal = {mid: _temporal_evidence(reference, cutoff) for mid, reference in validity.items()}
        if any(temporal.get(mid) == "future_reference" for mid in rendered):
            raise eval_scorecard.ScorecardError("future_evidence_leak")
        if cutoff is not None and any(temporal.get(mid) == "unknown_reference_time" for mid in rendered):
            raise eval_scorecard.ScorecardError("unknown_rendered_evidence_time")
        if required - validity.keys():
            reason = "missing_reference"
        elif allowed is not None and any(validity[mid]["namespace"] not in allowed for mid in required):
            reason = "out_of_scope"
        elif item.expect == "inject" and not required:
            reason = "unlabeled"
        else:
            observed = {temporal[mid] for mid in required}
            reason = next((key for key in (
                "future_reference", "unknown_reference_time", "expired_reference",
            ) if key in observed), None)
        if reason is not None:
            reasons[reason] += 1
        else:
            eligible.add(item.id)
            rendering["tokens_used"] += row["tokens_used"]
            rendering["tokens_budget"] += row["tokens_budget"]
            measured_budgets.append((item.id, row["tokens_budget"]))
            if item.expect == "silent":
                negative += 1
                evidence["false_injections"] += bool(rendered)
                evidence["justified_silence"] += not rendered
            else:
                positive += 1
                hits = required & rendered
                forbidden = bool(set(item.must_exclude_ids) & rendered)
                incomplete = bool(required.intersection(row["incomplete_delivery_ids"]))
                full = hits == required and not forbidden and not incomplete
                precision_total += row["precision"]
                evidence["any_hits"] += bool(hits)
                evidence["full_support"] += full
                evidence["partial_hits"] += bool(hits) and not full
                evidence["misses"] += not hits
                evidence["forbidden_evidence"] += forbidden
    missing = reasons["missing_reference"] + reasons["unknown_reference_time"]
    metrics = {
        "hit_at_k": eval_scorecard.rate(evidence["any_hits"], positive),
        "precision_at_k": eval_scorecard.rate(precision_total, positive),
        "full_support_rate": eval_scorecard.rate(evidence["full_support"], positive),
        "false_injection_rate": eval_scorecard.rate(evidence["false_injections"], negative),
    }
    provenance = {
        "corpus_sha256": gold_sha,
        "source_sha256": store_sha,
        "build": eval_scorecard.build_id(REPO_ROOT),
        "profile": "fake (model-absent)",
    }
    try:
        vector_engine = conn.execute("SELECT vec_version()").fetchone()[0]
    except sqlite3.OperationalError:
        vector_engine = None
    prompt_floor, ungrounded_floor, _ = _gate_constants()
    lexical_floor, cosine_floor, entity_floor, graph_floor = _lane_floors()
    card = eval_scorecard.receipt(
        kind="injection", provenance=provenance,
        cohort={
            "total": len(items), "eligible": len(eligible), "missing": missing,
            "excluded": len(items) - len(eligible) - missing,
        },
        eligible=eligible, denominators={"positive": positive, "negative": negative},
        metrics=metrics, reasons=reasons, evidence=evidence, rendering=rendering,
        settings={
            "k": args.k, "clock": os.environ.get("ZMEM_TEST_NOW"), "vector_engine": vector_engine,
            "moment_weights": "neutral" if args.moment_weights_neutral else "configured",
            "admission_floors": {
                "prompt": prompt_floor, "ungrounded": ungrounded_floor,
                "lexical": lexical_floor, "cosine": cosine_floor,
                "entity": entity_floor, "graph": graph_floor,
                "trust": _trust_floor(), "user_global": _user_global_floor(),
                "recent": inject_recent_floor(), "score_margin": inject_score_margin(),
                "abstain": _inject_abstain_enabled(),
            },
            "render_budget_sha256": eval_scorecard.digest_json(sorted(measured_budgets)),
        },
    )
    eval_scorecard.bind_optional_inputs(card, eligible, args)
    return card


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="eval_inject_runner.py",
        description="Run the injection-direction precision gold through the "
        "REAL inject gate + token budget (rendered-set scoring; "
        "JSON report on stdout)",
    )
    ap.add_argument(
        "--store",
        required=True,
        help="path to the eval store. REQUIRED — the runner never "
        "touches the default home store. A missing store is "
        "built as the deterministic eval corpus at this path.",
    )
    ap.add_argument(
        "--gold",
        default=str(DEFAULT_GOLD),
        help="injection gold JSONL path "
        f"(default: {DEFAULT_GOLD}); point it at a local "
        "decision-log-derived labeled file to evaluate the "
        "real prompt log window without code changes",
    )
    ap.add_argument(
        "--k",
        type=int,
        default=5,
        help="default top-k cut for the query lanes (default 5; "
        "the hook's UserPromptSubmit/PreToolUse/Subagent "
        "limit; a gold item may override with its own 'k')",
    )
    ap.add_argument(
        "--fail-under-precision",
        type=float,
        default=None,
        help="OPTIONAL ratchet: exit 1 when precision@k falls "
        "below this value. Off by default and OFF in CI.",
    )
    ap.add_argument(
        "--fail-under-false-injection",
        type=float,
        default=None,
        help="OPTIONAL ratchet: exit 1 when the negative-control "
        "false-injection rate rises above this value. Off by "
        "default and OFF in CI.",
    )
    ap.add_argument(
        "--compare-baseline",
        default=None,
        help="OPTIONAL: compare the run's metrics against the "
        "committed baseline (exit 1 on any delta, exit 2 on "
        "an unreadable baseline). Off by default and OFF in "
        "CI; this flag is the one-flag ratchet.",
    )
    ap.add_argument(
        "--json-out",
        default=None,
        help="also write the JSON report to this path (CI uploads "
        "it as a workflow artifact)",
    )
    ap.add_argument(
        "--profile-json-out",
        dest="profile_json_out",
        type=str,
        default=None,
        help="write the stable issue-126 report projection to " "this path",
    )
    ap.add_argument(
        "--moment-weights-neutral",
        dest="moment_weights_neutral",
        action="store_true",
        help="AUTHORING-ONLY (issue #234 baseline measurement): pin "
        "storelib.recall.type_preference to a neutral 1.0 multiplier for "
        "this run so the report's per-moment metrics measure the lane "
        "WITHOUT the per-moment type profiles. Refuses --profile-json-out "
        "and the ratchet flags so a neutral run can never be pinned as a "
        "fixture or serve as a scoring gate run; stamps the report "
        "moment_weights=neutral.",
    )
    eval_scorecard.add_arguments(ap)
    args = ap.parse_args()
    eval_scorecard.validate_flags(ap, args)
    if args.moment_weights_neutral:
        if args.profile_json_out:
            ap.error(
                "--moment-weights-neutral refuses --profile-json-out: a "
                "weights-neutral run is a baseline-authoring measurement, "
                "never a pinnable projection"
            )
        if args.compare_baseline:
            ap.error(
                "--moment-weights-neutral refuses --compare-baseline: a "
                "weights-neutral run cannot serve as the drift ratchet"
            )
        if (
            args.fail_under_precision is not None
            or args.fail_under_false_injection is not None
        ):
            ap.error(
                "--moment-weights-neutral refuses the ratchet flags: a "
                "weights-neutral run cannot produce a gate verdict"
            )
    if args.k < 1:
        ap.error(f"--k must be a positive integer, got {args.k}")
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass

    if not args.scorecard:
        return _run(args)
    try:
        args.store = str(Path(args.store).expanduser())
        if args.compare_baseline:
            args.compare_baseline = str(Path(args.compare_baseline).expanduser())
        eval_scorecard.validate_paths(
            args, (args.store, args.gold, args.compare_baseline, DEFAULT_BASELINE),
            extra_output_attrs=("profile_json_out",),
        )
        with TemporaryDirectory(prefix="zmem-injection-scorecard-") as raw:
            return _run(args, Path(raw))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[eval] scorecard: {exc}", file=sys.stderr)
        return 2


def _run(args, scratch=None):
    _bootstrap_env(args.store)
    if scratch is None:
        _ensure_store(args.store)
    elif not Path(args.store).exists():
        # Seeding imports storelib to verify its fixture. Keep that import
        # out of this process so it cannot pin STORE_PATH to the original.
        import subprocess

        try:
            subprocess.run(
                [sys.executable, str(FIXTURES_DIR / "eval_store.py"), args.store],
                stdout=subprocess.DEVNULL, timeout=150, check=True,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise eval_scorecard.ScorecardError("cannot seed scorecard fixture") from exc
    gold_path = args.gold
    gold_sha = store_sha = None
    if scratch is not None:
        gold_bytes = eval_scorecard.read_limited(args.gold)
        gold_sha = hashlib.sha256(gold_bytes).hexdigest()
        gold_path = str(scratch / "gold.jsonl")
        Path(gold_path).write_bytes(gold_bytes)
        store = scratch / "store.sqlite"
        store_sha = eval_scorecard.stage_store(args.store, store)
        os.environ["ZMEM_STORE"] = str(store)

    sys.path.insert(0, str(SCRIPTS_DIR))
    from storelib.eval_gold import (  # noqa: E402
        INJECTION_PER_ITEM_REPORT_KEYS,
        BypassError,
        GoldError,
        evaluate_injection_items,
        injection_per_moment,
        load_gold,
    )
    from storelib.schema import connect  # noqa: E402

    if args.moment_weights_neutral:
        # Issue #234 authoring mode: both type_preference call sites resolve
        # the name through storelib.recall's module globals at call time, so
        # this pin (and ONLY this pin) makes the whole run weights-neutral
        # without touching the production ranking code.
        import storelib.recall as _recall_mod  # noqa: E402

        _recall_mod.type_preference = (
            lambda *a, **k: 1.0  # noqa: E731 - authoring-mode neutral pin
        )
        print(
            "[eval] WEIGHTS-NEUTRAL authoring run (issue #234): "
            "type_preference pinned to 1.0; not a scoring run",
            file=sys.stderr,
        )

    try:
        items = load_gold(gold_path, allow_empty=args.scorecard)
    except GoldError as exc:
        print(f"[eval] invalid gold set: {exc}", file=sys.stderr)
        return 2

    try:
        conn = connect()
        try:
            per_item, metrics = evaluate_injection_items(conn, items, k_default=args.k)
            card = _scorecard(conn, args, items, per_item, gold_sha, store_sha) if args.scorecard else None
        finally:
            conn.close()
    except BypassError as exc:
        print(f"[eval] BYPASS INVARIANT FAILED: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"[eval] evaluation failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    per_moment = _apply_baseline_deltas(
        injection_per_moment(per_item), str(DEFAULT_BASELINE)
    )
    try:
        commit_sha = _git_commit_sha() if card is None or (REPO_ROOT / ".git").exists() else None
    except SystemExit as exc:
        return int(exc.code or 0)
    from storelib.eval_gold import GOLD_MOMENT_TO_RUNTIME
    from storelib.recall import PER_LANE_TYPE_WEIGHTS, PER_MOMENT_TYPE_WEIGHTS

    report = {
        "runner": "scripts/eval_inject_runner.py",
        "gold_path": args.gold,
        "store": args.store,
        "k": args.k,
        "profile": "fake (model-absent)",
        "clock": os.environ.get("ZMEM_TEST_NOW"),
        "lane": "for-injection",
        "gold_sha256": gold_sha or hashlib.sha256(Path(args.gold).read_bytes()).hexdigest(),
        "commit": commit_sha,
        "profiles": {
            "per_moment": PER_MOMENT_TYPE_WEIGHTS,
            "per_lane": PER_LANE_TYPE_WEIGHTS,
        },
        "metrics": metrics,
        "per_moment": per_moment,
        "per_item": [
            {key: it[key] for key in INJECTION_PER_ITEM_REPORT_KEYS} for it in per_item
        ],
    }
    if args.moment_weights_neutral:
        # Issue #234: only neutral authoring runs carry the stamp, so normal
        # reports keep the pre-#234 report key set (metrics values still
        # change with the reseed, as intended).
        report["moment_weights"] = "neutral"
    if card is not None:
        report["scorecard"] = card
    text = json.dumps(report, ensure_ascii=False, indent=2)
    # Same line-terminator escaping sync.py's export applies (U+2028/2029/0085
    # are not escaped by json.dumps but terminate lines for splitlines-based
    # artifact consumers).
    text = (
        text.replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
        .replace("\u0085", "\\u0085")
    )
    print(text)
    if not args.scorecard and args.json_out:
        try:
            out = Path(args.json_out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text + "\n", encoding="utf-8", newline="\n")
        except OSError as exc:
            print(
                f"[eval] cannot write --json-out {args.json_out}: {exc}",
                file=sys.stderr,
            )
            return 2
    profile_text = None
    if args.profile_json_out:
        # Issue #126: the stable projection — exactly this key set, UTF-8,
        # two-space indent, one final LF. Deterministic content only (no
        # memory text rides in it), so the line-terminator escaping the
        # report path applies is unnecessary here.
        projection = {
            "gold_sha256": report["gold_sha256"],
            "profile": report["profile"],
            "clock": report["clock"],
            "lane": report["lane"],
            "runtime_moments": GOLD_MOMENT_TO_RUNTIME,
            "profiles": report["profiles"],
            "metrics": report["metrics"],
            "per_moment": report["per_moment"],
        }
        profile_text = json.dumps(projection, ensure_ascii=False, indent=2) + "\n"
    if not args.scorecard and profile_text is not None:
        try:
            pout = Path(args.profile_json_out)
            pout.parent.mkdir(parents=True, exist_ok=True)
            pout.write_text(profile_text, encoding="utf-8", newline="\n")
        except OSError as exc:
            print(
                f"[eval] cannot write --profile-json-out "
                f"{args.profile_json_out}: {exc}",
                file=sys.stderr,
            )
            return 2

    exit_code = 0
    unavailable_gate = args.scorecard and (
        (args.require_evidence and card["status"] == "insufficient_evidence")
        or (args.fail_under_precision is not None and not card["denominators"]["positive"])
        or (args.fail_under_false_injection is not None and not card["denominators"]["negative"])
    )
    if unavailable_gate:
        print("[eval] scorecard: insufficient_evidence", file=sys.stderr)
        exit_code = 1
    if args.compare_baseline:
        try:
            drift = _compare_baseline(metrics, args.compare_baseline)
        except SystemExit as exc:
            return int(exc.code or 0)
        exit_code = max(exit_code, drift)
    gate_metrics = card["metrics"] if card is not None else metrics
    precision = gate_metrics["precision_at_k"]
    false_injection = gate_metrics["false_injection_rate"]
    if (
        args.fail_under_precision is not None
        and precision is not None and precision < args.fail_under_precision
    ):
        print(
            f"[eval] FAIL: precision@k={precision:.4f} "
            f"below --fail-under-precision {args.fail_under_precision}",
            file=sys.stderr,
        )
        exit_code = 1
    if (
        args.fail_under_false_injection is not None
        and false_injection is not None and false_injection > args.fail_under_false_injection
    ):
        print(
            f"[eval] FAIL: false_injection_rate="
            f"{false_injection:.4f} above "
            f"--fail-under-false-injection "
            f"{args.fail_under_false_injection}",
            file=sys.stderr,
        )
        exit_code = 1
    if card is not None:
        outputs = []
        if args.scorecard_row_out:
            outputs.append(eval_scorecard.OutputFile(Path(args.scorecard_row_out), eval_scorecard.row_bytes(card)))
        if args.json_out:
            outputs.append(
                eval_scorecard.OutputFile(Path(args.json_out), (text + "\n").encode("utf-8"), create_parents=True, retain_mode=True)
            )
        if profile_text is not None:
            outputs.append(
                eval_scorecard.OutputFile(Path(args.profile_json_out), profile_text.encode("utf-8"), create_parents=True, retain_mode=True)
            )
        eval_scorecard.publish_outputs(outputs)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
