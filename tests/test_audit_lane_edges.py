"""Issue #505 AC22 acceptance check: the DERIVED-lane edges.

AC22 (``test_virtual_taint_and_associations``) -- #505 AC4 through the REAL
``store.py`` CLI, with the SAME trust / expiry / taint fixtures the frozen
lanes use.  (a) VIRTUAL BELIEF-HEAD EXPIRY: a page must not present a
belief head whose SOURCE rows are expired (nor the expired row's content),
while a head whose sources are all live is still presented.  (b) TAINTED
PAGES: a TAINTED row (``untrusted_web``, the value the frozen check uses)
must not be presented as a page source, while an ``untrusted_tool`` row
(which the shared predicate must ALLOW) still is.  (c) TAINTED
PROMOTE-STORE: ``promote-store`` must not carry a tainted row into the
destination, nor the tainted row's ``episode_memory`` membership or
``memory_link`` edges, while the eligible row is carried.  (d) DRY-RUN
TALLIES: ``promote-store --dry-run`` must project the SAME exclusions: only
the eligible row is a would-copy, and no link/membership copy count may
include an edge that touches a dropped id (here the edges among carried
rows are 0).  (e) PACK SELECTION ON A LARGE NAMESPACE: 3 000 EXPIRED
high-confidence rows ahead of one eligible lower-confidence row plus 50
live ordinary rows -- ``export-pack --project-limit 1`` must return the
ELIGIBLE row as the first project bullet, exit 0, and finish well inside
60 seconds; the minimum limit selects nothing; a namespace with ONLY
withheld rows still renders the withhold markers.  (a)-(e) are RED at base
except the withheld-marker sub-leg of (e).

Run: python -X utf8 tests/test_audit_lane_edges.py
"""
from __future__ import annotations

import atexit
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
PY = sys.executable
NS = "project:audit505-lane-edges"
NS_WITHHELD = "project:audit505-lane-edges-withheld"
# The row contents share ONLY the query token: the add lane auto-links
# lexically similar rows, and a linked pair collapses into ONE head.
EXPIRED_CONTENT = "AC22LANE zebra expired quokka source"
LIVE1_CONTENT = "AC22LANE narwhal live badger signal"
LIVE2_CONTENT = "AC22LANE okapi live caracal manual"
LIVE3_CONTENT = "AC22LANE lemur live dingo numbat"
TAINTED_CONTENT = "AC22LANE tamarin tainted mongoose source"
TOOL_CONTENT = "AC22LANE wombat untrusted tool kookaburra"
ELIGIBLE_CONTENT = "AC22LANE xerus eligible pack quoll"
PACK_EXPIRED_CONTENT = "AC22LANE yak expired pack zebu"
PACK_LIVE_CONTENT = "AC22LANE gaur live pack saiga"
WITHHELD_TOKEN = "AKIAIOSFODNN7EXAMPLE"
WITHHELD_CONTENT = "AC22LANE deploy note api_key=%s rotate quarterly" % WITHHELD_TOKEN
WITHHELD_MARKER = "[WITHHELD: SECRET]"
PACK_LIMIT_SECONDS = 60.0

# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import); the shared helper restores the originals.
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-505-lane-edges-"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402  (shared pin/restore helper)

_PINNED_KEYS = ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_BACKUP_DIR",
                "ZMEM_MODELS_DIR", "ZMEM_MODEL_AUTODOWNLOAD",
                "PYTHONIOENCODING", "ZMEM_SESSION", "ZMEM_SESSION_ID",
                "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON")
_ENV_TOKEN = _store_env_pin.acquire(_PINNED_KEYS)


def tearDownModule():  # noqa: N802 - unittest hook
    _store_env_pin.release(_ENV_TOKEN)


@atexit.register
def _release_env_at_exit():
    _store_env_pin.release(_ENV_TOKEN)


atexit.register(shutil.rmtree, _SCRATCH, ignore_errors=True)


os.environ.update({"ZMEM_STORE": str(_SCRATCH / "store.sqlite"),
                   "ZMEM_DATA": str(_SCRATCH),
                   "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"),
                   "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"),
                   "ZMEM_MODEL_AUTODOWNLOAD": "0",
                   "PYTHONIOENCODING": "utf-8"})
for _k in ("ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS",
           "ZMEM_PYTHON"):
    os.environ.pop(_k, None)
sys.path.insert(0, str(SCRIPTS_DIR))
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard; the
#                      wiring census requires it after the env pin)

_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR",
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
    "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET", "ZMEM_MODEL_AUTODOWNLOAD",
    "ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE", "ZMEM_QUERY_CONTEXT",
    "ZMEM_TRANSCRIPT", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON",
    "ZMEM_CROSS_PROJECT", "ZMEM_REMOTE_URL", "ZMEM_CROSS_ENCODER",
    "ZMEM_BACKUP_DIR", "ZMEM_PROMOTION_REVIEW_DIR",)


def _child_env(tmp: Path) -> dict:
    """A clean child environment pinned at THIS leg's throwaway store."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({"ZMEM_STORE": str(tmp / "store.sqlite"), "ZMEM_DATA": str(tmp),
                "ZMEM_BACKUP_DIR": str(tmp / "backups"),
                "ZMEM_MODELS_DIR": str(tmp / "no-models"),
                "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    return env


def _json_out(stdout: str):
    """Parse the JSON document a command printed on stdout (the LAST LINE is
    not the document when it is pretty-printed)."""
    text = (stdout or "").strip()
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0] or [-1])
    if start < 0:
        raise ValueError("no JSON document in %r" % (stdout,))
    return json.loads(text[start:])


def _row(mid: str, type_: str, content: str, confidence: float, **over) -> dict:
    """One JSONL memory row (the shape the ingest lane accepts)."""
    row = {"kind": "memory", "id": mid, "namespace": NS, "type": type_,
           "content": content, "tags": "", "source_ref": "",
           "confidence": confidence, "signal": "test", "valid_from": "",
           "valid_until": "", "update_of": "", "taint": "trusted_internal",
           "ingestion_ts": "2026-11-01T00:00:00Z", "superseded_at": "",
           "supersede_reason": "", "merged_from": "", "trust_score": 1.0,
           "applied_count": 0, "violated_count": 0, "links": []}
    row.update(over)
    return row


class _LaneEdgeCase(unittest.TestCase):
    __test__ = False

    """AC22 -- the derived-lane edges."""

    maxDiff = None
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit505-lane-edges-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _run(self, tmp, *args, stdin=None):
        return subprocess.run(
            [PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT),
            capture_output=True, text=True, input=stdin,
            env=_child_env(tmp), timeout=600)

    def _init(self, tmp):
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _q(self, tmp, sql, params=()):
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _evidence(self, tmp, tag):
        payload = {"session_id": "audit505-" + tag, "lane": "claude",
                   "moment": "user_prompt", "kind": "test_result",
                   "ts": "2026-11-01T08:00:00Z", "ref_offset": 0,
                   "excerpt": "audit505 evidence " + tag,
                   "ref_path": "audit505://" + tag}
        r = self._run(tmp, "evidence", "write", stdin=json.dumps(payload))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout.strip().splitlines()[-1].strip()

    def _add(self, tmp, type_, content, confidence=0.9, taint=None,
             expired=False, evidence=None, inject_until=None):
        argv = ["add", "--namespace", NS, "--type", type_, "--content", content,
                "--signal", "test", "--confidence", str(confidence), "--json"]
        if taint:
            argv += ["--taint", taint]
        if expired or inject_until is not None:
            argv += ["--expiry-class", "setting",
                     "--inject-until", inject_until or "2020-01-01T00:00:00Z"]
        if evidence:
            argv += ["--evidence", evidence]
        r = self._run(tmp, *argv)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return _json_out(r.stdout)["id"]

    def _link(self, tmp, a, b):
        r = self._run(tmp, "links", "--add", "--id", a, "--id", b,
                      "--relation", "related")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
    def _heads(self, tmp):
        """{head_id: [source ids]} for every belief head in the store."""
        heads = {}
        for head_id, source_id in self._q(
                tmp, "SELECT head_id, source_id FROM belief_head_source"):
            heads.setdefault(head_id, []).append(source_id)
        return heads

    def _assert_page(self, pages, absent_id, absent_content, present_ids, tag):
        """Neither the refreshed nor the published page may carry the absent
        id (directly or through a belief head) or its content; the present
        ids must still be page sources."""
        for label, page in (("refresh", pages[0]), ("read", pages[1])):
            sources = list(page.get("source_ids") or [])
            content = str(page.get("content") or "")
            self.assertNotIn(
                absent_id, sources,
                "AC22 %s, %s: the page must not carry the row as a source "
                "(directly or through a belief head); it reported %r"
                % (tag, label, sources))
            self.assertNotIn(
                absent_content, content,
                "AC22 %s, %s: the page must not render the row's content; it "
                "rendered %r" % (tag, label, content[:200]))
            for present in present_ids:
                self.assertIn(
                    present, sources,
                    "AC22 %s, %s: %s must still be a page source; it reported "
                    "%r" % (tag, label, present, sources))

    def _page(self, tmp, page_id="audit505-page"):
        r = self._run(tmp, "page", "refresh", "--id", page_id, "--query",
                      "AC22LANE", "--namespace", NS)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        refreshed = _json_out(r.stdout)
        read = self._run(tmp, "page", "read", "--id", page_id)
        self.assertEqual(read.returncode, 0, read.stdout + read.stderr)
        return refreshed, _json_out(read.stdout)

    def _promote_store_source(self, tmp):
        """A source store with an eligible row and a tainted row that is
        linked to it and a member of an episode."""
        self._init(tmp)
        eligible = self._add(tmp, "lesson", ELIGIBLE_CONTENT, confidence=0.9)
        tainted = self._add(tmp, "lesson", TAINTED_CONTENT, confidence=0.9,
                            taint="untrusted_web")
        self._link(tmp, tainted, eligible)
        ep = self._run(tmp, "episode-open", "--namespace", NS, "--json")
        self.assertEqual(ep.returncode, 0, ep.stdout + ep.stderr)
        episode_id = _json_out(ep.stdout)["id"]
        add = self._run(tmp, "episode-add", "--episode", episode_id,
                        "--memory", tainted, "--json")
        self.assertEqual(add.returncode, 0, add.stdout + add.stderr)
        return eligible, tainted

    def test_expired_source_row_is_not_presented_by_a_belief_head(self):
        """A belief head whose source rows are expired must not ground a
        page; a head whose sources are all live still does."""
        tmp = self.dir / "belief"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        expired = self._add(tmp, "state", EXPIRED_CONTENT, confidence=0.95,
                            expired=True, evidence=self._evidence(tmp, "expired"))
        live1 = self._add(tmp, "lesson", LIVE1_CONTENT, confidence=0.9,
                          evidence=self._evidence(tmp, "live"))
        live2 = self._add(tmp, "lesson", LIVE2_CONTENT, confidence=0.9,
                          evidence=self._evidence(tmp, "live2"))
        live3 = self._add(tmp, "lesson", LIVE3_CONTENT, confidence=0.9,
                          evidence=self._evidence(tmp, "live3"))
        # Two disjoint topics: expired+live1, and the all-live live2+live3.
        self._link(tmp, expired, live1)
        self._link(tmp, live2, live3)
        r = self._run(tmp, "organize", "--belief-heads", "--force")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        heads = self._heads(tmp)
        mixed = [h for h, src in heads.items() if expired in src]
        all_live = [h for h, src in heads.items() if set(src) == {live2, live3}]
        self.assertTrue(mixed and all_live,
                        "AC22 (a): the fixture must produce a head over the "
                        "expired row AND a head over live rows only; the "
                        "heads are %r" % (heads,))
        self._assert_page(self._page(tmp), expired, EXPIRED_CONTENT,
                          ["belief:" + all_live[0]], "(a)")

    def test_tainted_row_is_not_presented_as_a_page_source(self):
        """A TAINTED (untrusted_web) row must not be a page source; an
        untrusted_tool row (which the shared predicate must allow) still is."""
        tmp = self.dir / "tainted-page"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        tainted = self._add(tmp, "lesson", TAINTED_CONTENT, confidence=0.9,
                            taint="untrusted_web",
                            evidence=self._evidence(tmp, "tainted"))
        tool = self._add(tmp, "lesson", TOOL_CONTENT, confidence=0.9,
                         taint="untrusted_tool",
                         evidence=self._evidence(tmp, "tool"))
        live = self._add(tmp, "lesson", LIVE1_CONTENT, confidence=0.9,
                         evidence=self._evidence(tmp, "live"))
        self._assert_page(self._page(tmp, page_id="audit505-tainted-page"),
                          tainted, TAINTED_CONTENT, [live, tool], "(b)")

    def test_historical_page_snapshot_uses_its_expiry_clock(self):
        tmp = self.dir / "historical-page"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        historical_expired = self._add(
            tmp, "state", "AC22LANE historically expired source",
            evidence=self._evidence(tmp, "historical-expired"),
            inject_until="2099-01-01T00:00:00Z")
        historical_live = self._add(
            tmp, "lesson", LIVE1_CONTENT,
            evidence=self._evidence(tmp, "historical-live"))
        self._link(tmp, historical_expired, historical_live)
        organized = self._run(tmp, "organize", "--belief-heads", "--force")
        self.assertEqual(organized.returncode, 0, organized.stdout + organized.stderr)
        historical_heads = [
            "belief:" + head_id
            for head_id, source_ids in self._heads(tmp).items()
            if historical_expired in source_ids
        ]
        self.assertTrue(historical_heads, "the fixture must produce a derived head")
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        conn.row_factory = sqlite3.Row
        try:
            from storelib.pages import _source_rows
            rows = _source_rows(
                conn, query="AC22LANE", namespace=NS, tags=(),
                as_of="2100-01-01T00:00:00Z", data_dir=str(tmp),
                now="2100-01-01T00:00:00Z")
        finally:
            conn.close()
        source_ids = {row["id"] for row in rows}
        self.assertIn(historical_live, source_ids)
        self.assertNotIn(historical_expired, source_ids)
        self.assertTrue(set(historical_heads).isdisjoint(source_ids))

    # -- (c) tainted promote-store ---------------------------------------
    def test_promote_store_drops_the_tainted_row_and_its_associations(self):
        """A tainted row is not carried into the destination, and neither
        are its episode membership or link edges."""
        src, dst = self.dir / "ps-src", self.dir / "ps-dst"
        src.mkdir(parents=True, exist_ok=True)
        dst.mkdir(parents=True, exist_ok=True)
        eligible, tainted = self._promote_store_source(src)
        self._init(dst)
        r = self._run(dst, "promote-store", "--from", str(src / "store.sqlite"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(
            self._q(dst, "SELECT id FROM memory WHERE id=?", (tainted,)), [],
            "AC22 (c): a TAINTED row must not be carried into the destination "
            "by promote-store")
        self.assertEqual(
            len(self._q(dst, "SELECT id FROM memory WHERE id=?", (eligible,))), 1,
            "AC22 (c): the ELIGIBLE row must still be carried into the "
            "destination")
        self.assertEqual(
            self._q(dst, "SELECT episode_id FROM episode_memory WHERE memory_id=?",
                    (tainted,)), [],
            "AC22 (c): no episode_memory row may reference the dropped id")
        self.assertEqual(
            self._q(dst, "SELECT src_id FROM memory_link WHERE src_id=? OR dst_id=?",
                    (tainted, tainted)), [],
            "AC22 (c): no memory_link row may reference the dropped id")

    # -- (d) dry-run association tallies ----------------------------------
    def test_promote_store_dry_run_projects_the_same_exclusions(self):
        """The dry run must project the SAME exclusion: only the eligible
        row is a would-copy and no link/membership copy count may include an
        edge that touches a dropped id."""
        src, dst = self.dir / "ps-src-dry", self.dir / "ps-dst-dry"
        src.mkdir(parents=True, exist_ok=True)
        dst.mkdir(parents=True, exist_ok=True)
        eligible, tainted = self._promote_store_source(src)
        expired = self._add(src, "state", EXPIRED_CONTENT, confidence=0.95,
                            expired=True)
        self._link(src, expired, eligible)
        self._init(dst)
        dry = self._run(dst, "promote-store", "--from",
                        str(src / "store.sqlite"), "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        summary = dry.stdout.strip().splitlines()[-1]
        tallies = {}
        for key, value in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=(\d+)", summary):
            tallies[key] = tallies.get(key, 0) + int(value)
        self.assertEqual(
            tallies.get("would_promote"), 1,
            "AC22 (d): the dry run must project the SAME exclusion the real "
            "promote applies -- only the ELIGIBLE row may be copied; the "
            "summary was %r" % (summary,))
        for table in ("memory_link", "episode_memory"):
            copies = {k: v for k, v in tallies.items()
                      if k.split("_would")[0] == table and "skip" not in k}
            for key, value in copies.items():
                self.assertEqual(
                    value, 0,
                    "AC22 (d): the dry run must not report copying the "
                    "dropped rows' associations -- the %s counter %s is %r; "
                    "the edges among carried rows are 0; the summary was %r"
                    % (table, key, value, summary))

    # -- (e) pack selection on a large namespace -------------------------
    def test_pack_selection_is_bounded_and_correct_on_a_large_namespace(self):
        """3 000 expired high-confidence rows must not starve the one
        eligible lower-confidence row."""
        tmp = self.dir / "pack"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        rows, expiries = [], []
        for index in range(3000):
            mid = "d5000000-0000-4000-8000-%012d" % index
            rows.append(_row(mid, "state",
                             "%s %d" % (PACK_EXPIRED_CONTENT, index), 0.95))
            expiries.append({"kind": "memory_expiry", "memory_id": mid,
                             "inject_until": "2020-01-01T00:00:00Z",
                             "expiry_class": "setting"})
        for index in range(50):
            rows.append(_row("e5000000-0000-4000-8000-%012d" % index, "lesson",
                             "%s %d" % (PACK_LIVE_CONTENT, index), 0.6))
        rows.append(_row("f5000000-0000-4000-8000-000000000001", "lesson",
                         ELIGIBLE_CONTENT, 0.62,
                         ingestion_ts="2026-11-02T00:00:00Z"))
        seed = tmp / "seed.jsonl"
        with open(seed, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("".join(json.dumps(r, ensure_ascii=False) + "\n"
                                 for r in rows + expiries))
        r = self._run(tmp, "ingest-jsonl", "--in", str(seed), "--strict")
        self.assertEqual(r.returncode, 0, r.stdout[-400:] + r.stderr[-400:])
        self.assertEqual(
            len(self._q(tmp, "SELECT id FROM memory")), 3051,
            "AC22 (e): the fixture must hold 3 051 rows (3 000 expired + 50 "
            "live + 1 eligible)")
        started = time.monotonic()
        pack = self._run(tmp, "export-pack", "--namespace", NS,
                         "--project-limit", "1")
        elapsed = time.monotonic() - started
        self.assertEqual(
            pack.returncode, 0,
            "AC22 (e): export-pack must exit 0 for the large namespace; "
            "rc=%r stdout=%r stderr=%r" % (pack.returncode, pack.stdout[:200],
                                            pack.stderr[:200]))
        self.assertLess(
            elapsed, PACK_LIMIT_SECONDS,
            "AC22 (e): export-pack must finish within %.0f seconds on a "
            "3 000-row namespace; it took %.1f seconds"
            % (PACK_LIMIT_SECONDS, elapsed))
        bullets = [line for line in pack.stdout.splitlines()
                   if line.startswith("- **[")]
        self.assertTrue(
            bullets, "AC22 (e): the pack must render a project bullet; the "
                     "pack was %r" % (pack.stdout[:400],))
        self.assertIn(
            ELIGIBLE_CONTENT, bullets[0],
            "AC22 (e): the FIRST project bullet must be the ELIGIBLE row -- "
            "the expired rows outrank it on confidence and must be excluded "
            "BEFORE the selection; the first bullet was %r" % (bullets[0],))
        self.assertNotIn(PACK_EXPIRED_CONTENT, pack.stdout,
                         "AC22 (e): an EXPIRED row must never reach the pack")
        # The minimum limit selects nothing (a limit of 0 renders no bullet).
        minimum = self._run(tmp, "export-pack", "--namespace", NS,
                            "--project-limit", "0")
        self.assertIn(
            minimum.returncode, (0, 2),
            "AC22 (e): the minimum limit must render an empty pack or refuse "
            "with the empty-pack exit code; rc=%r stdout=%r"
            % (minimum.returncode, minimum.stdout[:200]))
        self.assertNotIn(
            "- **[", minimum.stdout,
            "AC22 (e): a limit of 0 must select no row at all; the pack was %r"
            % (minimum.stdout[:300],))
        # A namespace with ONLY withheld rows still renders the markers.
        self._init(tmp)
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            conn.execute("INSERT INTO memory (id, namespace, type, content, "
                         "tags, source_ref, confidence, signal, ingestion_ts) "
                         "VALUES (?, ?, 'fact', ?, '', '', 0.9, 'none', "
                         "datetime('now'))",
                         ("a5000000-0000-4000-8000-000000000001", NS_WITHHELD,
                          WITHHELD_CONTENT))
            conn.commit()
        finally:
            conn.close()
        withheld = self._run(tmp, "export-pack", "--namespace", NS_WITHHELD)
        self.assertEqual(
            withheld.returncode, 0,
            "AC22 (e): a namespace with ONLY withheld rows must still render "
            "its pack; rc=%r stdout=%r" % (withheld.returncode,
                                            withheld.stdout[:200]))
        self.assertIn(
            WITHHELD_MARKER, withheld.stdout,
            "AC22 (e): the withheld row must still carry the withhold marker; "
            "the pack was %r" % (withheld.stdout[:200],))
        self.assertNotIn(
            WITHHELD_TOKEN, withheld.stdout,
            "AC22 (e): the withheld row's credential material must never "
            "reach the pack; the pack was %r" % (withheld.stdout[:200],))


# Published pytest entry point (flat node id) + the direct-run entry.
def _run_cases(cases) -> None:
    """Run every (case_cls, method) pair and surface ALL failures together."""
    chunks, failures = [], 0
    for case_cls, method in cases:
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
            unittest.TestSuite([case_cls(method)]))
        if not result.wasSuccessful():
            failures += 1
            chunks.append("%s.%s:\n%s" % (case_cls.__name__, method,
                                          stream.getvalue()))
    if failures:
        raise AssertionError("%d acceptance leg(s) failed on this tree:\n%s"
                             % (failures, "\n".join(chunks)))


def test_virtual_taint_and_associations():
    """AC22 (#505) pytest entry point; the spec lives on the _LaneEdgeCase
    legs (virtual belief-head expiry, tainted pages, tainted promote-store,
    dry-run association tallies, large-namespace pack selection).  RED at
    base except the withheld-marker sub-leg of (e)."""
    _run_cases([
        (_LaneEdgeCase,
         "test_expired_source_row_is_not_presented_by_a_belief_head"),
        (_LaneEdgeCase, "test_tainted_row_is_not_presented_as_a_page_source"),
        (_LaneEdgeCase, "test_historical_page_snapshot_uses_its_expiry_clock"),
        (_LaneEdgeCase,
         "test_promote_store_drops_the_tainted_row_and_its_associations"),
        (_LaneEdgeCase,
         "test_promote_store_dry_run_projects_the_same_exclusions"),
        (_LaneEdgeCase,
         "test_pack_selection_is_bounded_and_correct_on_a_large_namespace"),
    ])


if __name__ == "__main__":
    unittest.main()
