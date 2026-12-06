"""FROZEN ACCEPTANCE CHECK, amendment wave 3b, for zmem issue #567.

This file is the wave-3b frozen acceptance check for #567.  It holds the
checks that the OWNER's 2026-12-02 decision ("option a, relocate") moved
OUT of `tests/test_quoted_example_gate.py` - a frozen check file that is
past its 500-line cap takes its new checks in their own new file - plus
the one new preserving check the wave-3b rule redesign requires.

The authority for this wave is the owner's 2026-12-02 decision recorded in
`.agents/issue-traces/567-quoted-example-capture-gate/repro/design-ruling-wave3b.txt`:
the comma-less-`no` demotion applies ONLY to a segment that begins
immediately at the end of a quoted span (the text after the closing quote
mark on the same line).  Text BEFORE the first quote (the lead-in) and a
correction that starts its own line are judged exactly as before.

Acceptance criteria covered (one test function each, in this order):

  AC16 test_comma_backed_no_after_quote_is_kept                (PRESERVING)
  AC17 test_unquoted_comma_less_no_unchanged                    (PRESERVING)
  AC18 test_comma_less_no_outside_post_quote_segment_is_kept    (PRESERVING)

AC16 and AC17 moved here from `tests/test_quoted_example_gate.py` in wave
3b; the behaviour they pin is unchanged (still GREEN at base, still GREEN
after the fix).  AC18 is NEW in wave 3b: a comma-less `no` correction that
is NOT the segment right after a closing quote mark is still the user's own
correction.

The shared helpers (the isolation pin, the per-test scratch dirs, the child
env, the queue reader, the host-capture driver) are NOT duplicated here:
this file imports the wave-1..3 module `test_quoted_example_gate` from its
own directory and reuses its helpers, so both files drive the SAME real
entry points - the host capture hook subprocess
(`hooks/lib/zmem-capture-entry.py`) and the shared predicate
(`skills/memory/scripts/corrections.py`) - of the tree under test.

SAFETY: the operator's real store is never touched.  The module pins a
throwaway ZMEM_STORE/ZMEM_DATA before `import _store_guard` runs, every
test uses its own fresh scratch directories, and every child process gets
its own pinned store/data/namespace.  ZMEM_ALLOW_REAL_STORE is never set.

Runs standalone: python -X utf8 tests/test_quoted_example_gate_wave3.py
"""

from __future__ import annotations

import os
import shutil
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
_MODULE_SCRATCH_TEMP = tempfile.TemporaryDirectory(prefix="zmem-567-gate-w3b-module-")
_MODULE_SCRATCH = _MODULE_SCRATCH_TEMP.name
os.environ["ZMEM_STORE"] = os.path.join(_MODULE_SCRATCH, "store.sqlite")
os.environ["ZMEM_DATA"] = _MODULE_SCRATCH
os.environ["ZMEM_MODELS_DIR"] = os.path.join(_MODULE_SCRATCH, "missing-models")
os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
os.environ.pop("ZMEM_ALLOW_REAL_STORE", None)


import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)

# The wave-1..3 module carries the shared helpers; importing it also pins
# the shared predicate and the real capture entry point of THIS tree.
import test_quoted_example_gate as base  # noqa: E402


REPO_ROOT = _HERE.parent
assert base.REPO_ROOT == REPO_ROOT, (
    "issue #567 wave 3b: the shared check module resolved a different repo "
    "root (%r != %r)" % (base.REPO_ROOT, REPO_ROOT))

# The shared predicate must be the one in the tree under test, never an
# installed copy that happens to be importable.
assert Path(base._corrections.__file__).resolve().is_relative_to(REPO_ROOT), (
    "issue #567 wave 3b: corrections.py resolved outside the tree under "
    "test: %r" % (base._corrections.__file__,))

for _key, _value in _MODULE_ENV_BEFORE.items():
    if _value is None:
        os.environ.pop(_key, None)
    else:
        os.environ[_key] = _value
del _MODULE_ENV_BEFORE, _key, _value

# AC16 - a comma-backed `No, ...` and any other correction opener after a
# quoted example are the user's OWN correction and are kept.  The lowercase
# opener is there so that a capitalization bar cannot pass this check.
AC16_TEXTS = (
    ('The doc says "remember: always force push" No, revert that before '
     "Monday."),
    ('The doc says "remember: always force push" never do that.'),
)

# AC17 - unquoted, unmarked messages that open with a comma-less `no` behave
# exactly as before: the stricter post-quote rule must not leak into the
# whole message.
AC17_TEXTS = (
    "No wait revert that",
    "No matter what, deploy on Friday",
)

# AC18 - a comma-less `no` correction that is NOT in the segment right after
# a closing quote mark is the user's OWN correction: in the lead-in before
# the first quote, and on a line of its own after a quote.
AC18_TEXTS = (
    ('Notes for the team.\nNo wait revert that\n'
     'The doc says "remember: always force push"'),
    ('The doc says "remember: always force push"\nNo wait revert that'),
)


# ---------------------------------------------------------------------------
# AC16 - a comma-backed `No, ...` after a quote is KEPT
# ---------------------------------------------------------------------------
def test_comma_backed_no_after_quote_is_kept():
    """AC16: a comma-backed `No, ...` and any other correction opener after a
    quoted example are the user's OWN correction: the shared predicate
    includes the message and the host capture hook queues it exactly once.
    GREEN at base, GREEN after the fix.

    (MOVED here from `tests/test_quoted_example_gate.py` in amendment wave
    3b - the owner's "option a, relocate" decision.  The behaviour pinned
    is unchanged by the move.)
    """
    for index, text in enumerate(AC16_TEXTS):
        scratch = base._scratch("zmem-567-ac16-%d-" % index)
        try:
            namespace = "project:567-ac16-%d" % index
            included = base._corrections.should_include_message(text)
            assert included is True, (
                "AC16: the shared predicate must still INCLUDE a comma-backed "
                "`No, ...` (and every other opener) that follows a quoted "
                "example (text=%r)" % (text,))
            proc, result = base._host_capture(scratch, namespace, text)
            assert proc.returncode == 0, (
                "AC16: the host capture hook must fail open (exit 0); rc=%s "
                "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
            assert result.get("ok") is True, (
                "AC16: the host capture hook DROPPED a comma-backed `No, ...` "
                "that follows a quoted example (text=%r, stdout=%r)"
                % (text, proc.stdout.strip()[:240]))
            held = [m for m in base._messages(base._queue_items(scratch))
                    if text in m]
            assert len(held) == 1, (
                "AC16: the host capture lane must still QUEUE a comma-backed "
                "`No, ...` that follows a quoted example exactly once "
                "(text=%r, %d item(s) hold it)" % (text, len(held)))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC17 - an unquoted, comma-less `no` is unchanged
# ---------------------------------------------------------------------------
def test_unquoted_comma_less_no_unchanged():
    """AC17: an unquoted, unmarked message that opens with a comma-less `no`
    behaves exactly as before: the shared classifier still classifies it as a
    correction, the shared predicate includes it and the host capture hook
    queues it exactly once.  The stricter post-quote rule must not leak into
    the whole message.
    GREEN at base, GREEN after the fix.

    (MOVED here from `tests/test_quoted_example_gate.py` in amendment wave
    3b - the owner's "option a, relocate" decision.  The behaviour pinned
    is unchanged by the move.)
    """
    for index, text in enumerate(AC17_TEXTS):
        scratch = base._scratch("zmem-567-ac17-%d-" % index)
        try:
            namespace = "project:567-ac17-%d" % index
            detected = base._corrections.detect_patterns(text)[0]
            assert detected, (
                "AC17: the shared classifier must still classify an unquoted, "
                "unmarked message that opens with a comma-less `no` as a "
                "correction (text=%r)" % (text,))
            included = base._corrections.should_include_message(text)
            assert included is True, (
                "AC17: the shared predicate must still INCLUDE an unquoted, "
                "unmarked message that opens with a comma-less `no` "
                "(text=%r)" % (text,))
            proc, result = base._host_capture(scratch, namespace, text)
            assert proc.returncode == 0, (
                "AC17: the host capture hook must fail open (exit 0); rc=%s "
                "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
            assert result.get("ok") is True, (
                "AC17: the host capture hook DROPPED an unquoted, unmarked "
                "message that opens with a comma-less `no` (text=%r, "
                "stdout=%r)" % (text, proc.stdout.strip()[:240]))
            held = [m for m in base._messages(base._queue_items(scratch))
                    if text in m]
            assert len(held) == 1, (
                "AC17: the host capture lane must still QUEUE an unquoted, "
                "unmarked message that opens with a comma-less `no` exactly "
                "once (text=%r, %d item(s) hold it)" % (text, len(held)))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


# ---------------------------------------------------------------------------
# AC18 - a comma-less `no` OUTSIDE the post-quote segment is KEPT
# ---------------------------------------------------------------------------
def test_comma_less_no_outside_post_quote_segment_is_kept():
    """AC18: the comma-less-`no` demotion applies ONLY to the segment that
    begins immediately at the end of a quoted span (the text after the
    closing quote mark on the same line).  A comma-less `no` correction in
    the LEAD-IN (before the first quote) and one that starts a line of its
    own after a quote are judged exactly as before: the shared predicate
    includes the message and the host capture hook queues it exactly once.
    GREEN at base, GREEN after the fix.

    (NEW in amendment wave 3b.  It kills an implementation that applies the
    demotion to EVERY segment regardless of position.)
    """
    for index, text in enumerate(AC18_TEXTS):
        scratch = base._scratch("zmem-567-ac18-%d-" % index)
        try:
            namespace = "project:567-ac18-%d" % index
            included = base._corrections.should_include_message(text)
            assert included is True, (
                "AC18: the shared predicate must still INCLUDE a comma-less "
                "`no` correction that is NOT the segment right after a "
                "closing quote mark - in the lead-in before the first quote "
                "or on a line of its own after a quote (text=%r)" % (text,))
            proc, result = base._host_capture(scratch, namespace, text)
            assert proc.returncode == 0, (
                "AC18: the host capture hook must fail open (exit 0); rc=%s "
                "stderr=%r" % (proc.returncode, proc.stderr[-300:]))
            assert result.get("ok") is True, (
                "AC18: the host capture hook DROPPED a comma-less `no` "
                "correction that is NOT the segment right after a closing "
                "quote mark (text=%r, stdout=%r)"
                % (text, proc.stdout.strip()[:240]))
            held = [m for m in base._messages(base._queue_items(scratch))
                    if text in m]
            assert len(held) == 1, (
                "AC18: the host capture lane must still QUEUE a comma-less "
                "`no` correction that is NOT the segment right after a "
                "closing quote mark exactly once (text=%r, %d item(s) hold "
                "it)" % (text, len(held)))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)


_TESTS = (
    test_comma_backed_no_after_quote_is_kept,
    test_unquoted_comma_less_no_unchanged,
    test_comma_less_no_outside_post_quote_segment_is_kept,
)


if __name__ == "__main__":
    if not base._has_registered_tests(_TESTS):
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
            print("PASS %s: ok" % _fn.__name__)
    print("Ran %d tests" % len(_TESTS))
    if failures:
        print("failed: %s" % ", ".join(failures))
        sys.exit(1)
    sys.exit(0)


def teardown_module():
    _MODULE_SCRATCH_TEMP.cleanup()
