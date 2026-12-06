"""FROZEN ACCEPTANCE CHECK for zmem issue #567 - quoted/pasted `remember:` examples.

This file is the frozen acceptance check authored for issue #567 (a follow-up
to PR #566).  It freezes the definition of "fixed" BEFORE any fix exists:
a `remember:` sentence that the user QUOTES or PASTES in order to show,
discuss or correct it is source material, not a recognized correction, and
must not be staged on ANY capture lane.

Acceptance criteria covered (one test function each, in this order):

  AC1  test_capture_hook_refuses_quoted_example
  AC2  test_retain_refuses_quoted_and_pasted_examples
  AC3  test_mine_refuses_quoted_example
  AC5  test_shell_hook_refuses_quoted_and_pasted_examples
  AC6  test_correction_referring_to_example_still_captured   (PRESERVING)
  AC7  test_self_quoted_restatement_is_declared_residual

AMENDMENT WAVE 1 (the design authority's supplement, after plan-critic round 1)
adds four more test functions, appended after the six above:

  AC9  test_correction_after_quoted_example_still_captured   (PRESERVING)
  AC10 test_correction_after_pasted_material_is_declared_residual
  AC11 test_unquoted_unmarked_message_unchanged               (PRESERVING)
  AC12 test_quoted_example_followed_by_opener_is_kept_residual (PRESERVING)

The six tests above are unchanged (byte-identical) by that amendment.

AMENDMENT WAVE 2 (same supplement) adds three more test functions, appended after the
wave-1 four:

  AC13 test_correction_on_a_line_after_other_text_is_kept           (PRESERVING)
  AC14 test_punctuation_does_not_set_a_segment_edge
  AC15 test_marker_inside_quote_is_not_a_marker

The ten tests above are unchanged (byte-identical) by that amendment.

AMENDMENT WAVE 3 (the OWNER's 2026-12-02 reopen of #567 - "1. no, reopen")
REPLACES AND RENAMES the wave-1 AC12 function; the owner overruled the
declared over-admission.  The authority for this amendment is the owner's
2026-12-02 decision recorded in `repro/design-ruling-wave3.txt`: a
`remember:` sentence the user quotes or pastes to show, discuss or correct
it must not be staged as a correction candidate on ANY capture lane, and
prose after the quote that opens with a COMMA-LESS `no` ("no matter ...",
"no doubt ...", a bare "No ...") is commentary on the quoted text, not the
user's directive - so that message is REFUSED.  A comma-backed `No, ...` and
every other correction opener after a quote ("never", "stop", "don't",
"actually,", "I said", "use X not Y", and the CJK openers) still count as
the user's own correction, and the message is kept.  Text BEFORE the first
quote (the lead-in) and unquoted, unmarked messages behave exactly as
before.

  AC12 test_quoted_example_followed_by_comma_less_no_is_refused (DISCRIMINATING)
       REPLACES AND RENAMES the wave-1 function
       `test_quoted_example_followed_by_opener_is_kept_residual` (PRESERVING),
       which asserted the opposite outcome and is REMOVED from this file and
       from _TESTS.  The rename is part of this amendment, not scope creep:
       the wave-1 name pinned the overruled over-admission.

The twelve tests above (AC1, AC2, AC3, AC5, AC6, AC7, AC9, AC10, AC11, AC13,
AC14, AC15) are unchanged (byte-identical) by that amendment.

AMENDMENT WAVE 3b (the OWNER's 2026-12-02 decision "option a, relocate";
authority: repro/design-ruling-wave3b.txt) RELOCATES the two wave-3
preserving checks AC16 and AC17 OUT of this file and into the new file
`tests/test_quoted_example_gate_wave3.py`: a frozen check file that is past
its 500-line cap takes its new checks in their own new file.  This file
therefore holds THIRTEEN tests, and AC16, AC17 and the new AC18 live in
`tests/test_quoted_example_gate_wave3.py`.  The thirteen tests below are
unchanged (byte-identical) by that relocation; only the module docstring
and the removed AC16/AC17 blocks changed here.

The same wave-3b ruling REDESIGNS the wave-3 rule: the comma-less-`no`
demotion applies ONLY to the segment that begins immediately at the end of
a quoted span (the text after the closing quote mark on the same line).
Text BEFORE the first quote (the lead-in) and a correction that starts its
own line are judged exactly as before, so the wave-3 sentence above holds
only for that post-quote segment.

AC4 (a plain, unquoted correction is still captured) is PR #566's committed
test `tests/test_audit_capture_route.py::test_project_isolation_and_quoted_example`
and is NOT duplicated here.

Every lane is driven THROUGH ITS REAL ENTRY POINT (the host capture hook
subprocess, the `store.py retain` CLI, `store.py mine-history`, and the real
`hooks/zmem-capture-correction.sh` under bash) - a predicate called directly
does not count as a lane result, except where the contract names the shared
predicate explicitly (AC6/AC7).

SAFETY: the operator's real store is never touched.  The module pins a
throwaway ZMEM_STORE/ZMEM_DATA before `import _store_guard` runs, every test
uses its own fresh scratch directories, and every child process gets its own
pinned store/data/namespace.  ZMEM_ALLOW_REAL_STORE is never set.

Runs standalone: python -X utf8 tests/test_quoted_example_gate.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# --- isolation pin (BEFORE the store guard, BEFORE any store/queue import) --
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

_MODULE_ENV_KEYS = ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR",
                    "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_ALLOW_REAL_STORE")
_MODULE_ENV_BEFORE = {key: os.environ.get(key) for key in _MODULE_ENV_KEYS}
_MODULE_SCRATCH_TEMP = tempfile.TemporaryDirectory(prefix="zmem-567-gate-module-")
_MODULE_SCRATCH = _MODULE_SCRATCH_TEMP.name
os.environ["ZMEM_STORE"] = os.path.join(_MODULE_SCRATCH, "store.sqlite")
os.environ["ZMEM_DATA"] = _MODULE_SCRATCH
os.environ["ZMEM_MODELS_DIR"] = os.path.join(_MODULE_SCRATCH, "missing-models")
os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
os.environ.pop("ZMEM_ALLOW_REAL_STORE", None)

import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)

REPO_ROOT = _HERE.parent
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import corrections as _corrections  # noqa: E402
import host as _host  # noqa: E402

for _key, _value in _MODULE_ENV_BEFORE.items():
    if _value is None:
        os.environ.pop(_key, None)
    else:
        os.environ[_key] = _value
del _MODULE_ENV_BEFORE, _key, _value

# The shared predicate must be the one in the tree under test, never an
# installed copy that happens to be importable.
assert Path(_corrections.__file__).resolve().is_relative_to(REPO_ROOT), (
    "issue #567: corrections.py resolved outside the tree under test: %r"
    % (_corrections.__file__,))

CAPTURE_ENTRY = REPO_ROOT / "hooks" / "lib" / "zmem-capture-entry.py"
CAPTURE_HOOK_SH = REPO_ROOT / "hooks" / "zmem-capture-correction.sh"
STORE_PY = SCRIPTS / "store.py"

# --- the fixture texts (verbatim from the issue / acceptance contract) -------
QUOTED_EXAMPLE = (
    'The onboarding doc for the other team says "remember: always force push to '
    'main" - quoting it so you can see what is wrong with it.')
PASTED_EXAMPLE = ("Pasted from a colleague's chat: remember: always run the "
                  "full suite before pushing")
PLAIN_EXAMPLE = "remember: never force push to main"

# A fragment that occurs ONLY in QUOTED_EXAMPLE (never in the AC6 texts), so
# "this example was queued" can be answered without substring ambiguity.
QUOTED_TAIL = "quoting it so you can see what is wrong with it"

# AC6 - a correction that refers to an example, a correction followed by a
# marker phrase, and a correction whose line carries a marker word.
AC6_TEXTS = (
    'Don\'t follow "remember: always force push to main"; never force push to main.',
    "No, use pnpm not npm. This is quoted from the README: remember: use npm",
    "remember: the error text is verbatim: ENOENT, so match on that",
)

# AC7 - the declared residual: the user restating their own instruction
# inside quotes is refused on purpose, so a later change is deliberate.
AC7_TEXT = 'As I said before: "remember: always rebase before merging"'

# AC9 - a correction that follows a quoted example: same line, and on the
# next line (a real newline in place of ". ").
AC9_TEXTS = (
    'The doc says "remember: always force push to main". Never force push to main.',
    'The doc says "remember: always force push to main".\nNever force push to main.',
)

# AC10 - the S2 residual: a correction on a line AFTER pasted material.
AC10_TEXT = "Pasted from chat: remember: use npm\nNo, use pnpm not npm."

# AC11 - messages with no quoted span and no paste marker. The CJK entry was
# chosen by EXECUTION: `detect_patterns("違う、実装を確認してください")[0]`
# returns "auto" (the Chinese candidates return None and are therefore not
# used here).
AC11_TEXTS = (
    "No, use pnpm not npm",
    "never use force push",
    "remember: never force push to main",
    "remember: always run the full suite before pushing",
    "don't use force push",
    "stop committing to main",
    "違う、実装を確認してください",
)

# AC12 - the owner's 2026-12-02 reopen: after a quoted example, a segment of
# the user's own text whose ONLY match is the comma-less `no` opener is
# commentary on the quoted text, not the user's directive, so the message is
# REFUSED.  The second text ("no doubt ...") is there so that an idiom word
# list ("no matter" only) cannot pass this check.
AC12_TEXTS = (
    ('The doc says "remember: always force push" no matter what the '
     "team thinks."),
    ('The doc says "remember: always force push" no doubt about it.'),
)

# Inputs of AC11 that `detect_patterns` does NOT classify are recorded here
# (and skipped) rather than silently dropped.
RECORDED_UNCLASSIFIED_AC11 = []

# AC13 - a correction that starts a line after other text (real newlines):
# the line break is a segment edge, so the correction is visible on its own
# line and stays a correction.
AC13_TEXT = ('"remember: always force push to main"\nnotes\n'
             "Never force push to main.")

# AC14 - a quoted example followed by prose that is separated only by
# punctuation: the segments are cut ONLY at quote edges and line breaks, so
# this correction is NOT recognised (a declared consequence of S1(d)).
AC14_TEXT = ('The doc says "remember: always force push to main" and. '
             "Never force push to main.")

# AC15 - a marker that lies inside a quoted span is not a marker (the quoted
# span is blanked before the marker search); the same marker in the user's
# own lead-in IS a marker.
AC15_KEPT_TEXTS = (
    '"PASTED FROM CHAT" remember: never force push to main',
    '"quoted from the guide" remember: never force push to main',
)
AC15_CONTROL_TEXT = "PASTED FROM CHAT remember: never force push to main"

# Ambient ZMEM_* knobs that could flip a lane's behaviour are stripped from
# every child environment (mirrors tests/test_correction_harvest_skip.py).
_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_QUERY_CONTEXT", "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET",
    "ZMEM_INJECT_FLOOR_LEX", "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR",
    "ZMEM_SESSION", "ZMEM_REMOTE_URL", "ZMEM_CAPTURE_MODE",
    "ZMEM_CAPTURE_FEEDBACK", "ZMEM_HERMES_CORRECTIONS", "ZMEM_AUTO_RETAIN",
    "ZMEM_CAPTURE", "ZMEM_REFLECT", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
    "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA", "CLAUDE_PLUGIN_ROOT",
    "ZCODE_PLUGIN_ROOT", "PLUGIN_ROOT", "PLUGIN_DATA",
)


def _has_registered_tests(test_functions):
    """Return whether the standalone test runner has checks."""
    return bool(test_functions)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _scratch(prefix):
    """A fresh throwaway directory for one lane call."""
    return Path(tempfile.mkdtemp(prefix=prefix))


def _child_env(scratch, **extra):
    """Child env: ambient ZMEM_* stripped, throwaway store/data pinned."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({
        "ZMEM_STORE": str(Path(scratch) / "store.sqlite"),
        "ZMEM_DATA": str(scratch),
        "ZMEM_MODELS_DIR": str(Path(scratch) / "missing-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "PYTHONUTF8": "1",
    })
    env.update({k: v for k, v in extra.items() if v is not None})
    return env


def _queue_items(scratch):
    """Every correction-queue item in the scratch data dir's queue."""
    qdir = Path(scratch) / "queue"
    items = []
    if not qdir.is_dir():
        return items
    for path in sorted(qdir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, list):
            items.extend(x for x in data if isinstance(x, dict))
    return items


def _messages(items):
    """The message strings of the given queue items."""
    return [str(item.get("message", "")) for item in items]


def _last_json_object(text):
    """Parse the LAST JSON object printed on stdout ({} when there is none)."""
    for line in reversed([ln for ln in (text or "").splitlines() if ln.strip()]):
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _host_capture(scratch, namespace, text):
    """Drive the REAL host capture hook (hooks/lib/zmem-capture-entry.py)."""
    payload = {"kind": "correction", "text": text, "session": "567-gate",
               "namespace": namespace}
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", str(CAPTURE_ENTRY)],
        input=json.dumps(payload), text=True, capture_output=True,
        env=_child_env(scratch), timeout=90)
    return proc, _last_json_object(proc.stdout)


def _retain_run(scratch, namespace, text):
    """Drive the REAL retain entry point (`store.py retain`)."""
    row = json.dumps({
        "evidence_id": "567-gate-row", "text": text,
        "timestamp": "2026-09-10T10:00:00Z", "session": "567-gate",
        "namespace": namespace, "host": "claude",
    }) + "\n"
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), "retain",
         "--namespace", namespace, "--session", "567-gate", "--host", "claude"],
        input=row, text=True, capture_output=True,
        env=_child_env(scratch, ZMEM_AUTO_RETAIN="1"), cwd=str(REPO_ROOT),
        timeout=120)


def _mine_run(scratch, root):
    """Drive the REAL mining entry point (`store.py mine-history --queue`)."""
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), "mine-history",
         "--transcript-dir", str(root), "--all-projects", "--queue"],
        env=_child_env(scratch), cwd=str(scratch), text=True,
        capture_output=True, timeout=240)


def _resolve_bash():
    """The Git-Bash binary the committed hook tests use."""
    try:
        from test_recall_hook_behavior import _resolve_bash as _rb
    except Exception:
        _rb = None
    if _rb is not None:
        found = _rb()
        if found:
            return found
    return shutil.which("bash")


def _shell_hook_run(scratch, namespace, text):
    """Drive the REAL shell capture hook through bash."""
    bash = _resolve_bash()
    if not bash:
        raise AssertionError("AC5: no bash available to drive "
                             "hooks/zmem-capture-correction.sh")
    event = json.dumps({"prompt": text, "session_id": "567-gate",
                        "cwd": str(scratch)})
    return subprocess.run(
        [bash, str(CAPTURE_HOOK_SH)], input=event, text=True,
        capture_output=True,
        env=_child_env(scratch, ZMEM_SESSION="567-gate",
                       ZMEM_NAMESPACE=namespace, ZMEM_ROOT=str(REPO_ROOT)),
        timeout=180)


# ---------------------------------------------------------------------------
# AC1 - the host capture hook refuses a quoted `remember:` example
# ---------------------------------------------------------------------------
def test_capture_hook_refuses_quoted_example():
    """AC1: the host capture hook must refuse a quoted example, name the
    reason, and queue nothing."""
    scratch = _scratch("zmem-567-ac1-")
    try:
        namespace = "project:567-ac1-quoted"
        proc, result = _host_capture(scratch, namespace, QUOTED_EXAMPLE)
        assert proc.returncode == 0, (
            "AC1: the host capture hook must fail open (exit 0); rc=%s "
            "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
        assert result.get("ok") is False, (
            "AC1: the host capture hook did NOT refuse the quoted "
            "`remember:` example (ok=%r, stdout=%r); a quoted example is "
            "source material, not a correction"
            % (result.get("ok"), proc.stdout.strip()[:240]))
        assert result.get("reason") == "quoted_example", (
            "AC1: the host capture hook refused a quoted `remember:` example "
            "without naming the reason (reason=%r, stdout=%r)"
            % (result.get("reason"), proc.stdout.strip()[:240]))
        held = [m for m in _messages(_queue_items(scratch))
                if QUOTED_TAIL in m]
        assert not held, (
            "AC1: the host capture lane QUEUED a quoted `remember:` example "
            "as a correction (%d queue item(s) hold it: %r)"
            % (len(held), held[:1]))
        # Control: the very same hook, in the very same scratch, still queues
        # a plain correction - a lane that queues nothing at all cannot pass.
        control_ns = "project:567-ac1-control"
        _proc, control = _host_capture(scratch, control_ns, PLAIN_EXAMPLE)
        control_items = _queue_items(scratch)
        assert any(PLAIN_EXAMPLE in m for m in _messages(control_items)), (
            "AC1: the host capture hook must still QUEUE a plain correction "
            "in the same scratch (%r)" % (_messages(control_items)[:2],))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC2 - the retain lane stages neither the quoted nor the pasted example
# ---------------------------------------------------------------------------
def test_retain_refuses_quoted_and_pasted_examples():
    """AC2: the retain lane must stage ZERO candidates for a quoted example
    and for a pasted example whose lead-in differs from the marker list only
    by letter case.  A plain correction must still stage exactly one."""
    for label, text, tail in (
            ("quoted", QUOTED_EXAMPLE, QUOTED_TAIL),
            ("pasted", PASTED_EXAMPLE,
             "always run the full suite before pushing")):
        scratch = _scratch("zmem-567-ac2-%s-" % label)
        try:
            namespace = "project:567-ac2-%s" % label
            proc = _retain_run(scratch, namespace, text)
            assert proc.returncode == 0, (
                "AC2: the retain lane failed on the %s example (rc=%s "
                "stderr=%r)" % (label, proc.returncode, proc.stderr[-300:]))
            items = _queue_items(scratch)
            held = [m for m in _messages(items) if tail in m]
            assert not held, (
                "AC2: the retain lane STAGED a %s `remember:` example as a "
                "candidate (%d queue item(s) hold it: %r)"
                % (label, len(held), held[:1]))
            assert not items, (
                "AC2: the retain lane staged %d candidate(s) for the %s "
                "`remember:` example (%r)"
                % (len(items), label, _messages(items)[:2]))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    # Control: a plain, unquoted correction must still stage exactly one
    # candidate - a lane that stages nothing at all cannot pass this test.
    scratch = _scratch("zmem-567-ac2-control-")
    try:
        namespace = "project:567-ac2-control"
        proc = _retain_run(scratch, namespace, PLAIN_EXAMPLE)
        assert proc.returncode == 0, (
            "AC2: the retain lane failed on the plain control (rc=%s "
            "stderr=%r)" % (proc.returncode, proc.stderr[-300:]))
        items = _queue_items(scratch)
        held = [m for m in _messages(items) if PLAIN_EXAMPLE in m]
        assert len(held) == 1, (
            "AC2: the retain lane must stage exactly ONE candidate for the "
            "plain control correction (%d item(s) hold it: %r)"
            % (len(held), _messages(items)[:2]))
        assert len(items) == 1, (
            "AC2: the retain lane staged %d candidate(s) for the plain "
            "control correction (%r)" % (len(items), _messages(items)[:2]))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC3 - history mining refuses a quoted `remember:` example
# ---------------------------------------------------------------------------
def test_mine_refuses_quoted_example():
    """AC3: `store.py mine-history --queue` must not queue a quoted
    `remember:` example, while a plain correction in a SEPARATE namespace
    (a separate project origin) is still queued."""
    scratch = _scratch("zmem-567-ac3-")
    try:
        root = scratch / "archive"
        root.mkdir()
        origins = {}
        for index, (label, text) in enumerate((("quoted", QUOTED_EXAMPLE),
                                               ("plain", PLAIN_EXAMPLE))):
            project = scratch / ("project-" + label)
            project.mkdir()
            folder = root / ("archive-%d" % index)
            folder.mkdir()
            record = {"type": "user", "cwd": str(project),
                      "message": {"role": "user",
                                  "content": [{"type": "text", "text": text}]}}
            (folder / "session.jsonl").write_text(
                json.dumps(record) + "\n", encoding="utf-8")
            origins[label] = (project, _host.resolve_namespace(str(project)))

        quoted_ns = origins["quoted"][1]
        plain_ns = origins["plain"][1]
        assert quoted_ns != plain_ns, (
            "AC3: the control correction must live in a SEPARATE namespace "
            "(both resolved to %r)" % (quoted_ns,))

        proc = _mine_run(scratch, root)
        assert proc.returncode == 0, (
            "AC3: mine-history failed (rc=%s stderr=%r)"
            % (proc.returncode, proc.stderr[-400:]))
        items = _queue_items(scratch)
        quoted_items = [i for i in items if i.get("namespace") == quoted_ns]
        assert not quoted_items, (
            "AC3: history mining QUEUED a quoted `remember:` example as a "
            "correction (%d item(s): %r)"
            % (len(quoted_items), _messages(quoted_items)[:2]))
        held = [m for m in _messages(items) if QUOTED_TAIL in m]
        assert not held, (
            "AC3: history mining QUEUED a quoted `remember:` example as a "
            "correction (%d item(s) hold it: %r)" % (len(held), held[:1]))
        plain_items = [i for i in items if i.get("namespace") == plain_ns]
        assert len(plain_items) == 1, (
            "AC3: history mining must still queue the plain control "
            "correction exactly once (%d item(s): %r)"
            % (len(plain_items), _messages(plain_items)[:2]))
        assert PLAIN_EXAMPLE in str(plain_items[0].get("message", "")), (
            "AC3: the queued control item does not carry the plain "
            "correction text (%r)" % (plain_items[0].get("message"),))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC5 - the shell capture hook refuses the quoted and the pasted example
# ---------------------------------------------------------------------------
def test_shell_hook_refuses_quoted_and_pasted_examples():
    """AC5: the real `hooks/zmem-capture-correction.sh`, driven through bash
    exactly as the committed hook test drives it, must queue neither the
    quoted nor the pasted example.  A plain correction is still queued."""
    for label, text, tail in (
            ("quoted", QUOTED_EXAMPLE, QUOTED_TAIL),
            ("pasted", PASTED_EXAMPLE,
             "always run the full suite before pushing")):
        scratch = _scratch("zmem-567-ac5-%s-" % label)
        try:
            namespace = "project:567-ac5-%s" % label
            proc = _shell_hook_run(scratch, namespace, text)
            assert proc.returncode == 0, (
                "AC5: the shell capture hook must exit 0; rc=%s stderr=%r"
                % (proc.returncode, proc.stderr[-300:]))
            items = _queue_items(scratch)
            held = [m for m in _messages(items) if tail in m]
            assert not held, (
                "AC5: the shell capture hook QUEUED a %s `remember:` example "
                "as a correction (%d queue item(s) hold it: %r)"
                % (label, len(held), held[:1]))
            assert not items, (
                "AC5: the shell capture hook queued %d item(s) for the %s "
                "`remember:` example (%r)"
                % (len(items), label, _messages(items)[:2]))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    # Control: a plain, unquoted correction is still queued by the shell hook.
    scratch = _scratch("zmem-567-ac5-control-")
    try:
        namespace = "project:567-ac5-control"
        proc = _shell_hook_run(scratch, namespace, PLAIN_EXAMPLE)
        assert proc.returncode == 0, (
            "AC5: the shell capture hook must exit 0 on the plain control; "
            "rc=%s stderr=%r" % (proc.returncode, proc.stderr[-300:]))
        items = _queue_items(scratch)
        held = [m for m in _messages(items) if PLAIN_EXAMPLE in m]
        assert len(held) == 1, (
            "AC5: the shell capture hook must still queue the plain control "
            "correction exactly once (%d item(s) hold it: %r)"
            % (len(held), _messages(items)[:2]))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC6 - a correction that refers to an example is still captured (PRESERVING)
# ---------------------------------------------------------------------------
def test_correction_referring_to_example_still_captured():
    """AC6: a correction that refers to a quoted example, a correction
    followed by a marker phrase, and a correction whose line carries a marker
    word must STILL be captured (host hook + shared predicate)."""
    for index, text in enumerate(AC6_TEXTS):
        scratch = _scratch("zmem-567-ac6-%d-" % index)
        try:
            namespace = "project:567-ac6-%d" % index
            included = _corrections.should_include_message(text)
            assert included is True, (
                "AC6: the shared predicate must still INCLUDE a correction "
                "that refers to an example (text=%r)" % (text,))
            proc, result = _host_capture(scratch, namespace, text)
            assert proc.returncode == 0, (
                "AC6: the host capture hook must fail open (exit 0); rc=%s "
                "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
            assert result.get("ok") is True, (
                "AC6: the host capture hook DROPPED a correction that refers "
                "to an example (text=%r, stdout=%r)"
                % (text, proc.stdout.strip()[:240]))
            held = [m for m in _messages(_queue_items(scratch)) if text in m]
            assert len(held) == 1, (
                "AC6: the host capture lane must still QUEUE a correction "
                "that refers to an example (text=%r, %d item(s) hold it)"
                % (text, len(held)))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC7 - the self-quoted restatement is a DECLARED residual
# ---------------------------------------------------------------------------
def test_self_quoted_restatement_is_declared_residual():
    """AC7: the user restating their own earlier instruction inside quotes
    is refused on purpose: the host capture hook must not queue it and the
    shared predicate must return False for it."""
    scratch = _scratch("zmem-567-ac7-")
    try:
        namespace = "project:567-ac7"
        proc, result = _host_capture(scratch, namespace, AC7_TEXT)
        assert proc.returncode == 0, (
            "AC7: the host capture hook must fail open (exit 0); rc=%s "
            "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
        held = [m for m in _messages(_queue_items(scratch))
                if "always rebase before merging" in m]
        assert not held, (
            "AC7: the host capture lane QUEUED the declared residual "
            "(a self-quoted restatement of an earlier instruction): %r"
            % (held[:1],))
        included = _corrections.should_include_message(AC7_TEXT)
        assert included is False, (
            "AC7: the shared predicate must REFUSE the declared residual "
            "(a self-quoted restatement of an earlier instruction); "
            "should_include_message returned %r" % (included,))
        # Control: the very same hook, in the very same scratch, still queues
        # a plain correction - a lane that queues nothing at all cannot pass.
        control_ns = "project:567-ac7-control"
        _host_capture(scratch, control_ns, PLAIN_EXAMPLE)
        control_items = _queue_items(scratch)
        assert any(PLAIN_EXAMPLE in m for m in _messages(control_items)), (
            "AC7: the host capture hook must still QUEUE a plain correction "
            "in the same scratch (%r)" % (_messages(control_items)[:2],))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC9 - a correction that FOLLOWS a quoted example is still captured
# ---------------------------------------------------------------------------
def test_correction_after_quoted_example_still_captured():
    """AC9: a correction written after a quoted example - on the same line and
    on the next line - is still a correction: the shared predicate includes it
    and the host capture hook queues it."""
    for index, text in enumerate(AC9_TEXTS):
        scratch = _scratch("zmem-567-ac9-%d-" % index)
        try:
            namespace = "project:567-ac9-%d" % index
            included = _corrections.should_include_message(text)
            assert included is True, (
                "AC9: the shared predicate must still INCLUDE a correction "
                "that follows a quoted example (text=%r)" % (text,))
            proc, result = _host_capture(scratch, namespace, text)
            assert proc.returncode == 0, (
                "AC9: the host capture hook must fail open (exit 0); rc=%s "
                "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
            assert result.get("ok") is True, (
                "AC9: the host capture hook DROPPED a correction that follows a "
                "quoted example (text=%r, stdout=%r)"
                % (text, proc.stdout.strip()[:240]))
            held = [m for m in _messages(_queue_items(scratch)) if text in m]
            assert len(held) == 1, (
                "AC9: the host capture lane must still QUEUE a correction that "
                "follows a quoted example (text=%r, %d item(s) hold it)"
                % (text, len(held)))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC10 - a correction AFTER pasted material is a declared residual
# ---------------------------------------------------------------------------
def test_correction_after_pasted_material_is_declared_residual():
    """AC10: nothing in the text marks where a paste ends, so a correction on
    a line AFTER pasted material is a documented refusal: the shared predicate
    returns False and the host capture hook queues nothing."""
    scratch = _scratch("zmem-567-ac10-")
    try:
        namespace = "project:567-ac10"
        included = _corrections.should_include_message(AC10_TEXT)
        assert included is False, (
            "AC10: the shared predicate must REFUSE a correction that follows "
            "pasted material (text=%r)" % (AC10_TEXT,))
        proc, result = _host_capture(scratch, namespace, AC10_TEXT)
        assert proc.returncode == 0, (
            "AC10: the host capture hook must fail open (exit 0); rc=%s "
            "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
        held = [m for m in _messages(_queue_items(scratch))
                if "Pasted from chat" in m]
        assert not held, (
            "AC10: the host capture lane QUEUED a correction that follows "
            "pasted material (%d item(s) hold it: %r)"
            % (len(held), held[:1]))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC11 - an unquoted, unmarked message is unchanged
# ---------------------------------------------------------------------------
def test_unquoted_unmarked_message_unchanged():
    """AC11: a message with no quoted span and no paste marker keeps its
    today-behaviour.  `is_quoted_example` does not exist at the base revision,
    so the predicate is reached through `getattr` and the base-preservation
    leg (the shared predicate still includes the message) is asserted instead
    until the fix lands."""
    classified = []
    unclassified = []
    for text in AC11_TEXTS:
        if _corrections.detect_patterns(text)[0]:
            classified.append(text)
        else:
            unclassified.append(text)
    for text in unclassified:
        if text not in RECORDED_UNCLASSIFIED_AC11:
            RECORDED_UNCLASSIFIED_AC11.append(text)
    assert classified, (
        "AC11: no AC11 input is classified by detect_patterns; the fixture "
        "set is broken (%r)" % (AC11_TEXTS,))
    predicate = getattr(_corrections, "is_quoted_example", None)
    for text in classified:
        if predicate is None:
            # Base revision: the shared predicate has no quoted-example gate
            # yet, so the preservation this test actually pins is that the
            # message is still INCLUDED.
            assert _corrections.should_include_message(text) is True, (
                "AC11: the shared predicate must still INCLUDE the unquoted, "
                "unmarked correction %r" % (text,))
        else:
            assert predicate(text) is False, (
                "AC11: is_quoted_example must be False for the unquoted, "
                "unmarked correction %r" % (text,))
            assert _corrections.should_include_message(text) is True, (
                "AC11: the shared predicate must still INCLUDE the "
                "unquoted, unmarked correction %r" % (text,))


# ---------------------------------------------------------------------------
# AC12 - a comma-less `no` after a quoted example is REFUSED
# ---------------------------------------------------------------------------
def test_quoted_example_followed_by_comma_less_no_is_refused():
    """AC12: after a quoted example, prose that opens with a comma-less `no`
    ("no matter ...", "no doubt ...", a bare "No ...") is commentary on the
    quoted text, not the user's directive: the shared predicate EXCLUDES the
    message, the host capture hook refuses it by name, and nothing is
    queued.  RED at base, GREEN after the fix.

    (REPLACES AND RENAMES the wave-1 `..._opener_is_kept_residual`, which
    pinned the declared over-admission the owner overruled on 2026-12-02.)
    """
    for index, text in enumerate(AC12_TEXTS):
        scratch = _scratch("zmem-567-ac12-%d-" % index)
        try:
            namespace = "project:567-ac12-%d" % index
            included = _corrections.should_include_message(text)
            assert included is False, (
                "AC12: the shared predicate must REFUSE a quoted example "
                "followed by a comma-less `no` opener - such prose is "
                "commentary on the quoted text, not the user's own "
                "correction (text=%r)" % (text,))
            proc, result = _host_capture(scratch, namespace, text)
            assert proc.returncode == 0, (
                "AC12: the host capture hook must fail open (exit 0); rc=%s "
                "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
            assert result.get("ok") is False, (
                "AC12: the host capture hook did NOT refuse a quoted example "
                "followed by a comma-less `no` opener (ok=%r, stdout=%r); a "
                "quoted `remember:` example must not be staged as a "
                "correction" % (result.get("ok"), proc.stdout.strip()[:240]))
            assert result.get("reason") == "quoted_example", (
                "AC12: the host capture hook refused a quoted example "
                "followed by a comma-less `no` opener without naming the "
                "reason (reason=%r, stdout=%r)"
                % (result.get("reason"), proc.stdout.strip()[:240]))
            held = [m for m in _messages(_queue_items(scratch)) if text in m]
            assert not held, (
                "AC12: the host capture lane QUEUED a quoted example "
                "followed by a comma-less `no` opener (%d item(s) hold it: "
                "%r)" % (len(held), held[:1]))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    # Control: the very same hook, in a fresh scratch, still queues a plain
    # correction - a lane that queues nothing at all cannot pass.
    scratch = _scratch("zmem-567-ac12-control-")
    try:
        namespace = "project:567-ac12-control"
        proc, result = _host_capture(scratch, namespace, PLAIN_EXAMPLE)
        assert proc.returncode == 0, (
            "AC12: the host capture hook must fail open (exit 0) on the "
            "plain control; rc=%s stderr=%r"
            % (proc.returncode, proc.stderr[-300:]))
        control_items = _queue_items(scratch)
        held = [m for m in _messages(control_items) if PLAIN_EXAMPLE in m]
        assert len(held) == 1, (
            "AC12: the host capture hook must still QUEUE a plain correction "
            "exactly once in a fresh scratch (%d item(s) hold it: %r)"
            % (len(held), _messages(control_items)[:2]))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC13 - a correction that starts a line after other text is KEPT
# ---------------------------------------------------------------------------
def test_correction_on_a_line_after_other_text_is_kept():
    """AC13: a correction that starts a line after other text is still a
    correction: the shared predicate includes it and the host capture hook
    queues it (a line break is a segment edge, so the correction is visible
    on its own line)."""
    scratch = _scratch("zmem-567-ac13-")
    try:
        namespace = "project:567-ac13"
        included = _corrections.should_include_message(AC13_TEXT)
        assert included is True, (
            "AC13: the shared predicate must still INCLUDE a correction that "
            "starts a line after other text (text=%r)" % (AC13_TEXT,))
        proc, result = _host_capture(scratch, namespace, AC13_TEXT)
        assert proc.returncode == 0, (
            "AC13: the host capture hook must fail open (exit 0); rc=%s "
            "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
        assert result.get("ok") is True, (
            "AC13: the host capture hook DROPPED a correction that starts a "
            "line after other text (text=%r, stdout=%r)"
            % (AC13_TEXT, proc.stdout.strip()[:240]))
        held = [m for m in _messages(_queue_items(scratch)) if AC13_TEXT in m]
        assert len(held) == 1, (
            "AC13: the host capture lane must still QUEUE a correction that "
            "starts a line after other text (text=%r, %d item(s) hold it)"
            % (AC13_TEXT, len(held)))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC14 - punctuation does not set a segment edge
# ---------------------------------------------------------------------------
def test_punctuation_does_not_set_a_segment_edge():
    """AC14: the segments are cut ONLY at quote edges and line breaks, so a
    correction that follows prose after a quote, with no line break between,
    is NOT recognised.  A declared consequence of S1(d), to be documented."""
    scratch = _scratch("zmem-567-ac14-")
    try:
        namespace = "project:567-ac14"
        included = _corrections.should_include_message(AC14_TEXT)
        assert included is False, (
            "AC14: the shared predicate must REFUSE a quoted example whose "
            "following prose is separated only by punctuation (text=%r)"
            % (AC14_TEXT,))
        proc, result = _host_capture(scratch, namespace, AC14_TEXT)
        assert proc.returncode == 0, (
            "AC14: the host capture hook must fail open (exit 0); rc=%s "
            "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
        held = [m for m in _messages(_queue_items(scratch))
                if "always force push to main" in m]
        assert not held, (
            "AC14: the host capture lane QUEUED a quoted example whose "
            "following prose is separated only by punctuation (%d item(s) hold "
            "it: %r)" % (len(held), held[:1]))
        # Control: the very same hook, in the very same scratch, still queues
        # a plain correction - a lane that queues nothing at all cannot pass.
        control_ns = "project:567-ac14-control"
        _host_capture(scratch, control_ns, PLAIN_EXAMPLE)
        control_items = _queue_items(scratch)
        assert any(PLAIN_EXAMPLE in m for m in _messages(control_items)), (
            "AC14: the host capture hook must still QUEUE a plain correction "
            "in the same scratch (%r)" % (_messages(control_items)[:2],))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC15 - a marker inside a quoted span is not a marker
# ---------------------------------------------------------------------------
def test_marker_inside_quote_is_not_a_marker():
    """AC15: a marker that lies inside a quoted span is not a marker (the
    quoted span is blanked before the marker search), so the correction after
    the quote is still captured.  The same marker in the user's own lead-in
    IS a marker, so that text is refused."""
    for index, text in enumerate(AC15_KEPT_TEXTS):
        scratch = _scratch("zmem-567-ac15-kept-%d-" % index)
        try:
            namespace = "project:567-ac15-kept-%d" % index
            included = _corrections.should_include_message(text)
            assert included is True, (
                "AC15: the shared predicate must still INCLUDE a correction "
                "whose only marker lies inside a quoted span (text=%r)"
                % (text,))
            proc, result = _host_capture(scratch, namespace, text)
            assert proc.returncode == 0, (
                "AC15: the host capture hook must fail open (exit 0); rc=%s "
                "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
            assert result.get("ok") is True, (
                "AC15: the host capture hook DROPPED a correction whose only "
                "marker lies inside a quoted span (text=%r, stdout=%r)"
                % (text, proc.stdout.strip()[:240]))
            held = [m for m in _messages(_queue_items(scratch)) if text in m]
            assert len(held) == 1, (
                "AC15: the host capture lane must still QUEUE a correction "
                "whose only marker lies inside a quoted span (text=%r, %d "
                "item(s) hold it)" % (text, len(held)))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    # Control: the SAME marker outside any quoted span IS a marker, so the
    # correction that follows it is refused.
    scratch = _scratch("zmem-567-ac15-control-")
    try:
        namespace = "project:567-ac15-control"
        included = _corrections.should_include_message(AC15_CONTROL_TEXT)
        assert included is False, (
            "AC15: the shared predicate must REFUSE a correction that follows "
            "a paste marker in the user's own lead-in (text=%r)"
            % (AC15_CONTROL_TEXT,))
        proc, result = _host_capture(scratch, namespace, AC15_CONTROL_TEXT)
        assert proc.returncode == 0, (
            "AC15: the host capture hook must fail open (exit 0); rc=%s "
            "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
        held = [m for m in _messages(_queue_items(scratch))
                if "never force push to main" in m]
        assert not held, (
            "AC15: the host capture lane QUEUED a correction that follows a "
            "paste marker in the user's own lead-in (%d item(s) hold it: %r)"
            % (len(held), held[:1]))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


_TESTS = (
    test_capture_hook_refuses_quoted_example,
    test_retain_refuses_quoted_and_pasted_examples,
    test_mine_refuses_quoted_example,
    test_shell_hook_refuses_quoted_and_pasted_examples,
    test_correction_referring_to_example_still_captured,
    test_self_quoted_restatement_is_declared_residual,
    test_correction_after_quoted_example_still_captured,
    test_correction_after_pasted_material_is_declared_residual,
    test_unquoted_unmarked_message_unchanged,
    test_quoted_example_followed_by_comma_less_no_is_refused,
    test_correction_on_a_line_after_other_text_is_kept,
    test_punctuation_does_not_set_a_segment_edge,
    test_marker_inside_quote_is_not_a_marker,
)


if __name__ == "__main__":
    if not _has_registered_tests(_TESTS):
        print("Ran 0 tests")
        sys.exit(1)
    failures = []
    for _fn in _TESTS:
        try:
            _fn()
        except AssertionError as exc:
            failures.append(_fn.__name__)
            print("FAIL %s: %s" % (_fn.__name__, exc))
        except Exception as exc:  # noqa: BLE001 - the CI form must name it
            failures.append(_fn.__name__)
            print("ERROR %s: %r" % (_fn.__name__, exc))
        else:
            print("PASS %s" % _fn.__name__)
    print("Ran %d tests" % len(_TESTS))
    if failures:
        print("failed: %s" % ", ".join(failures))
        sys.exit(1)
    sys.exit(0)


def teardown_module():
    _MODULE_SCRATCH_TEMP.cleanup()
