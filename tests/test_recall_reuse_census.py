#!/usr/bin/env python
"""Issue #474 supplementary guardrails (plan 4.2 predicates 1/3/5):

- P1: every ONNX InferenceSession construction site in the production tree
  passes an explicit bounded SessionOptions (or an explicitly-recorded
  unsupported-runtime fallback branch beside it).
- P3: every writer of a recall-read table in the recall path maps to the
  mutation-generation census (bumped) or a written disposition
  (telemetry-only / wholesale-replacement rotation / additive DDL).
- P5 (the fingerprint completeness mechanism, plan R2-3): every ZMEM_* env
  read reachable from the recall path maps to a recall_reuse.CONFIG_KNOBS
  entry or carries an explicit no-effect disposition below — a knob added
  to the recall path without extending the fingerprint fails this census.

Run:  python tests/test_recall_reuse_census.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import re
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import storelib.recall_reuse as rr  # noqa: E402

# Env reads that do not require a separate key in the recall reuse fingerprint:
#   ZMEM_TEST_NOW        — test clock injection (test-only; deterministic
#                          offsets, not selection)
#   ZMEM_DATA/ZMEM_STORE — store identity resolution (already a key
#                          component via the resolved store path)
#   ZMEM_MODELS_DIR      — artifact location only; the profile identity is
#                          keyed and a model swap changes the generation
#                          through reembed, not mid-recall selection
#   ZMEM_CROSS_ENCODER_MODEL_URL / ZMEM_CROSS_ENCODER_CE_DEBUG_TRACEBACK /
#   ZMEM_CE_DEBUG_TRACEBACK — download source / debug traceback only
#   ZMEM_FENCE_OPEN/ZMEM_FENCE_CLOSE — render markers... NO: fence width
#      changes output bytes, so they ARE keyed (kept in CONFIG_KNOBS).
NO_EFFECT_DISPOSITIONS = {
    # The reuse seam only handles requests that skip the diagnostics read.
    "ZMEM_MCP_RESTRICT_RECALL_DIAGNOSTICS": "diagnostic recall bypasses reuse",
    "ZMEM_TEST_NOW": "test clock injection (deterministic offsets)",
    "ZMEM_DATA": "store identity resolution (keyed via store path)",
    "ZMEM_STORE": "store identity resolution (keyed via store path)",
    "ZMEM_MODELS_DIR": "artifact location; profile identity is keyed",
    "ZMEM_CROSS_ENCODER_MODEL_URL": "download source only (autodownload off)",
    "ZMEM_CROSS_ENCODER_CE_DEBUG_TRACEBACK": "debug traceback only",
    "ZMEM_CE_DEBUG_TRACEBACK": "debug traceback only",
    "ZMEM_ORT_INTRA_THREADS": "resource policy, not selection (issue #473)",
    "ZMEM_ORT_INTER_THREADS": "resource policy, not selection (issue #473)",
    "ZMEM_ORT_DISABLE_SPIN": "resource policy, not selection (issue #473)",
    "ZMEM_DEDUP_THRESHOLD": "write-path only",
    "ZMEM_LINK_THRESHOLD": "write-path only",
    "ZMEM_MODEL_AUTODOWNLOAD": "download gate; observation forces it off",
    "ZMEM_UNFOLD_TOP_K_DEFAULT": "constant name fragment, not an env read",
    "ZMEM_ARM_CAP_": "prefix fragment (per-arm loop key), each full name keyed",
    "ZMEM_RECALL_REUSE": "reuse-layer self-control (serving gate)",
    "ZMEM_RECALL_REUSE_OBSERVE": "reuse-layer self-control",
    "ZMEM_RECALL_REUSE_TTL_S": "reuse-layer self-control",
    "ZMEM_RECALL_REUSE_REFRESH": "reuse-layer self-control",
    "ZMEM_SESSION": "session token feeds the keyed session component",
    "ZMEM_SESSION_ID": "session token feeds the keyed session component",
    "ZMEM_MODEL_URL": "download source only (autodownload off on reads)",
    "ZMEM_ENTITY_LLM": "write-path entity classification only",
    "ZMEM_CARD_MIN_MENTIONS": "write-path card minting only",
    "ZMEM_CARD_TOP_N": "write-path card minting only",
    "ZMEM_LINK_LLM": "write-path link classification only",
    "ZMEM_BELIEF_ADAPTER_ACTIONS": "maintenance adapter (write path) only",
}

RECALL_PATH_MODULES = [
    "storelib/recall.py",
    "storelib/recall_reuse.py",
    "storelib/inject.py",
    "storelib/cross_encoder.py",
    "embeddings.py",
    "storelib/generation.py",
    "storelib/entity.py",
    "storelib/links.py",
    "storelib/beliefs.py",
    "storelib/evidence.py",
    "storelib/cross_project.py",
]


class CensusGuardrails(unittest.TestCase):
    def test_p1_every_session_construction_passes_options(self):
        # Whole-production-tree scan (review finding 4): the guardrail
        # must fail on a NEW unbounded site ANYWHERE under skills/, not
        # only in the two loader modules.
        hits = []
        for path in SCRIPTS.rglob("*.py"):
            if "__pycache__" in str(path):
                continue
            rel = path.relative_to(SCRIPTS).as_posix()
            text = path.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r"InferenceSession\(", text):
                line_no = text[:m.start()].count("\n") + 1
                context = text[max(0, m.start() - 300):m.start()]
                if "sess_options=" in text[m.start():m.start() + 200]:
                    continue  # the bounded branch itself
                if "_sess_opts is None" in context or \
                        "_resource_options" in context:
                    continue  # the guarded fallback branch beside it
                hits.append("%s:%d" % (rel, line_no))
        self.assertEqual(hits, [],
                         "unbounded InferenceSession construction sites: "
                         "%s" % hits)
    def test_p3_recall_path_writers_map_to_census(self):
        # recall.py's own memory-table writes, classified by the FUNCTION
        # each site lives in (review TF-005: line-range predicates accepted
        # the unbumped flagless backfill as covered). The behavioral law:
        # every non-telemetry write site's enclosing function must call
        # bump_mutation_generation before its commit; the telemetry writes
        # must stay inside _bump_telemetry (no-bump disposition).
        import ast as _ast
        path = SCRIPTS / "storelib/recall.py"
        text = path.read_text(encoding="utf-8")
        tree = _ast.parse(text)
        lines = text.split("\n")
        write_pat = re.compile(
            r"(INSERT INTO memory\b|UPDATE memory\b|DELETE FROM memory\b)")

        # enclosing top-level function for a 1-based line number
        func_spans = []  # (name, start, end)
        for node in tree.body:
            if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                func_spans.append((node.name, node.lineno, node.end_lineno))

        def enclosing(lineno):
            for name, start, end in func_spans:
                if start <= lineno <= end:
                    return name
            return "<module>"

        sites = []
        for i, line in enumerate(lines):
            if write_pat.search(line):
                sites.append((i + 1, enclosing(i + 1)))

        telemetry = [s for s in sites if s[1] == "_bump_telemetry"]
        self.assertEqual(len(telemetry), 2,
                         "the telemetry writes must stay inside "
                         "_bump_telemetry (no-bump disposition): %s" % sites)
        non_telemetry = [s for s in sites if s[1] != "_bump_telemetry"]
        self.assertTrue(non_telemetry,
                        "expected the reembed-apply write sites")
        # Reembed now routes both flagless backfill and --all through one
        # staged apply transaction. Pin that common invariant directly: the
        # generation bump is inside the guarded mutation path, after the
        # writer reservation and before its commit.
        staged_end = next(end for name, _s, end in func_spans
                          if name == "_reembed_staged")
        staged = "\n".join(lines[:staged_end])
        writer = staged.find('conn.execute("BEGIN IMMEDIATE")')
        bump = staged.find("_store_generation.bump_mutation_generation(conn)")
        commit = staged.find('conn.execute("COMMIT")', writer)
        self.assertGreater(writer, 0, "staged writer reservation missing")
        self.assertGreater(bump, writer,
                           "staged writes must reserve before generation bump")
        self.assertGreater(commit, bump,
                           "staged generation bump must precede commit")
        mutation_guard = staged.rfind("if rebuild_all or embed_count or vec_count:",
                                      writer, bump)
        self.assertGreater(mutation_guard, writer,
                           "generation must advance when staged data changed")
        self.assertLess(mutation_guard, bump)
        for lineno, fname in non_telemetry:
            self.assertEqual(fname, "_reembed_staged",
                             "recall memory writes must remain in the staged writer")
            site = sum(len(line) + 1 for line in lines[:lineno - 1])
            self.assertLess(writer, site,
                            "memory/vector write must follow BEGIN IMMEDIATE")
            self.assertLess(site, commit,
                            "memory/vector write must precede common COMMIT")
        # and the per-function law still holds for every writer function
        for lineno, fname in non_telemetry:
            fn_start = next(start for name, start, _ in func_spans
                            if name == fname)
            f_end = next(end for name, _s, end in func_spans if name == fname)
            fn_body2 = "\n".join(lines[fn_start - 1:f_end])
            self.assertIn(
                "_store_generation.bump_mutation_generation(conn)", fn_body2,
                "recall.py:%d writes inside %s but the function never "
                "bumps the mutation generation" % (lineno, fname))

    def test_diagnostic_recall_bypasses_reuse(self):
        from storelib import recall

        fresh_result = [{"id": "fresh"}]
        reused_result = [{"id": "reused"}]
        with (
            mock.patch.object(recall, "_recall_memory_uncached", return_value=fresh_result) as fresh,
            mock.patch.object(recall._reuse_mod, "recall_with_reuse", return_value=reused_result) as reuse,
        ):
            self.assertEqual(
                recall.recall_memory(None, query="recall", as_json=True, diagnostics=True),
                fresh_result,
            )
            reuse.assert_not_called()
            self.assertIs(fresh.call_args.kwargs["diagnostics"], True)
            self.assertEqual(recall.recall_memory(None, query="recall", as_json=True), reused_result)
            reuse.assert_called_once()
            fresh.assert_called_once()

    def test_p5_env_reads_covered_by_fingerprint_or_disposition(self):
        knobs = {name for name, _lane in rr.CONFIG_KNOBS}
        knobs |= {rr.HAZARD_ENV}
        uncovered = []
        for mod in RECALL_PATH_MODULES:
            path = SCRIPTS / mod
            if not path.exists():
                continue
            text = path.read_text(encoding="utf-8")
            for m in re.finditer(r"ZMEM_[A-Z_0-9]+", text):
                name = m.group(0)
                if name in knobs or name in NO_EFFECT_DISPOSITIONS:
                    continue
                if name.endswith(("_DEFAULT", "_ENV")):
                    continue  # constant-name fragments, not reads
                if name not in uncovered:
                    uncovered.append(name)
        self.assertEqual(
            uncovered, [],
            "recall-path env reads not in the reuse fingerprint census "
            "and carrying no no-effect disposition — extend "
            "recall_reuse.CONFIG_KNOBS or record a disposition: %s"
            % uncovered)


if __name__ == "__main__":
    unittest.main(verbosity=2)
