#!/usr/bin/env python
"""SessionStart payload builder with a subprocess-only Tier-2 lane.

Tier 0 is emitted before the store call. The store subprocess returns the
canonical rendered fence; this adapter never imports or renders memory rows.

Args (all optional beyond 1, IndexError-tolerant):
  1 core.md path          2 AGENTS.md path       3 store.py path
  4 data dir (native)     5 project dir          6 data dir (bash-resolved)
  7 namespace             8 ctx budget           9 host
 10 settings dir         11 nudge marker        12 session id
 13 drift JSON           14 session source (issue #118)
 15 validated host lane (issue #153, optional)

Decision lines carry the optional issue #153 suffix ``lane``, ``ver``, and
``t_ms`` after ``moment`` when the host lane and release manifest validate;
otherwise the complete legacy line is retained.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import subprocess
import sys
import time

_SENTINEL_START = "<<<ZMEM_JSON>>>"
_SENTINEL_END = "<<<END>>>"
_NEUTRALIZE = (
    ("<<<ZMEM_JSON>>>", "<<<ZMEM_JSON_NEUTRALIZED>>>"),
    ("<<<END>>>", "<<<END_NEUTRALIZED>>>"),
    ("<<<ZMEM_UNTRUSTED_FENCE>>>", "<<<ZMEM_UNTRUSTED_FENCE_NEUTRALIZED>>>"),
    ("<<<END_ZMEM_UNTRUSTED_FENCE>>>", "<<<END_ZMEM_UNTRUSTED_FENCE_NEUTRALIZED>>>"),
)

# Issue #153: decision-line attribution fails closed to the legacy line
# shape.  The lane vocabulary is the same closed set the store selector
# validates (``--lane``) and matches ``_lane`` below.
_ATTR_LANES = ("claude", "codex", "zcode", "hermes-provider", "hermes-compat")
_ATTR_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def _validated_attribution_lane(host):
    """Return a closed-set host lane, or ``None`` for legacy output."""
    if not isinstance(host, str):
        return None
    value = host.strip()
    return value if value in _ATTR_LANES else None


def _release_version():
    """Read the served tree semver; malformed manifests retain legacy lines."""
    try:
        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        candidates = [os.path.join(root, "release-manifest.json")]
        home = os.environ.get("ZMEM_HOME", "").strip()
        if home:
            candidates.append(os.path.join(os.path.expanduser(home),
                                           "release-manifest.json"))
        for path in candidates:
            try:
                with open(path, encoding="utf-8") as fh:
                    value = json.load(fh).get("version")
                if isinstance(value, str) and _ATTR_VERSION_RE.fullmatch(value):
                    return value
            except (OSError, ValueError, TypeError):
                continue
    except Exception:
        pass
    return None


def _rounded_elapsed_ms(started):
    """Return a nonnegative rounded duration for one store attempt."""
    try:
        return max(0, int(round((time.perf_counter() - started) * 1000)))
    except Exception:
        return 0


def _format_attribution(lane, version, t_ms):
    """Serialize validated issue #153 attribution fields, or nothing."""
    if ((lane is None or lane in _ATTR_LANES)
            and isinstance(version, str)
            and _ATTR_VERSION_RE.fullmatch(version)
            and isinstance(t_ms, int) and not isinstance(t_ms, bool)
            and t_ms >= 0):
        lane_field = " lane=%s" % lane if lane is not None else ""
        return "%s ver=%s t_ms=%d" % (lane_field, version, t_ms)
    return ""


def _emit(payload):
    text = json.dumps(payload, ensure_ascii=False) if payload else "{}"
    for marker, replacement in _NEUTRALIZE:
        text = text.replace(marker, replacement)
    sys.stdout.write(_SENTINEL_START + text + _SENTINEL_END + "\n")
    sys.stdout.flush()


def _budget_default_s(key, fallback_s):
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            os.pardir, "timeout-budget.json")
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle).get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value / 1000.0
    except Exception:
        pass
    return fallback_s


_store_timeout_warned = False


def _store_timeout_s():
    global _store_timeout_warned
    raw = os.environ.get("ZMEM_STORE_RECALL_TIMEOUT_S", "")
    value = _budget_default_s("store_recall_ms", 8.0)
    warned = False
    if raw.strip():
        try:
            value = float(raw)
        except ValueError:
            value, warned = 8.0, True
        if not math.isfinite(value) or value <= 0 or value > 8.0:
            value, warned = 8.0, True
    if warned and not _store_timeout_warned:
        _store_timeout_warned = True
        try:
            sys.stderr.write("zmem: invalid ZMEM_STORE_RECALL_TIMEOUT_S=%r; using 8.0\n" % raw)
        except Exception:
            pass
    return value


def _data_dir():
    store = os.environ.get("ZMEM_STORE", "")
    if store and os.path.dirname(store):
        return os.path.expanduser(os.path.dirname(store))
    for key in ("ZMEM_DATA", "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA"):
        value = os.environ.get(key, "")
        if value:
            return os.path.expanduser(value)
    return os.path.join(os.path.expanduser("~"), ".zmem")


def _safe_sid(value):
    return re.sub(r"[^A-Za-z0-9._-]", "_", value or "")[:128] or "unknown"


def _safe_label(value, cap=128):
    """Keep audit-list values on one parseable decision-log line."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(value or ""))[:cap] or "unknown"


def _excluded_count(value):
    """Accept the selector's ID list and legacy numeric envelopes."""
    try:
        return len(value) if isinstance(value, list) else int(value or 0)
    except (TypeError, ValueError):
        return 0


def _anonymous_session_id():
    """Isolate manual/legacy invocations that have no host session id."""
    return "anonymous-%d-%d" % (os.getpid(), time.time_ns())


def _rotate_log(path):
    """Rotate before append through the stdlib-only hook adapter."""
    try:
        rotator = os.path.join(os.path.dirname(__file__), "zmem-log-rotate.py")
        subprocess.run([sys.executable, rotator, path],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=2, check=False)
    except Exception:
        pass


def _load_session_registry(store_py):
    """Import the shared identity-registry module from the store.py tree.

    ONE append implementation, shared with every host plugin and verified by
    ``closeout-ack`` (FC-1): a writer that disagreed with the verifier would
    either refuse every closeout or verify none of them. The payload must
    not import the storelib PACKAGE — that is the store boundary (selection,
    SQLite, rendering) — so the storelib DIRECTORY goes on ``sys.path`` and
    the stdlib-only registry module is imported on its own.

    Returns None when the module is unavailable; the caller then keeps a
    minimal inline append, because payload delivery must never depend on it.
    """
    if not store_py:
        return None
    try:
        scripts_dir = os.path.dirname(os.path.abspath(store_py))
        module_dir = os.path.join(scripts_dir, "storelib")
        if not os.path.isfile(os.path.join(module_dir, "session_registry.py")):
            return None
        if module_dir not in sys.path:
            sys.path.insert(0, module_dir)
        import session_registry
        return session_registry
    except Exception:
        return None


def _registry_data_dir(store_py, data_dir=""):
    """Resolve the ops root through the SAME chain the gate's reader uses.

    The reader derives its directory from the store resolver
    (``_injection_data_dir`` -> ``_resolve_store_path().parent``, which
    delegates to ``host.resolve_store_path()``). In the launched hook path the
    launcher has already exported ``ZMEM_DATA``, and the resolver honours it,
    so writer and verifier agree on that value and the env branch below is the
    one that runs. The ``host`` branch therefore covers the launcher-less case
    (a direct payload invocation with no ``ZMEM_*`` set): without it that path
    would fall back to ``~/.zmem`` while the verifier could resolve a legacy
    ``~/.zcode/memory``, and the write would land where the gate never looks.
    ``host`` is a top-level module beside ``store.py`` — not the storelib
    package, which the payload must not import.
    When the environment names a data dir, that answer is authoritative and is
    what the reader sees too. Otherwise the host resolver is consulted last, so
    a legacy box with no ``ZMEM_*`` at all still lands where the reader looks.
    """
    configured = any(os.environ.get(key, "") for key in
                     ("ZMEM_STORE", "ZMEM_DATA", "CLAUDE_PLUGIN_DATA",
                      "ZCODE_PLUGIN_DATA"))
    if configured:
        return _data_dir()
    if data_dir:
        # The caller pinned the directory (the hook wrapper's argv data dir);
        # honour it rather than second-guessing the caller.
        return os.path.expanduser(data_dir)
    if store_py:
        try:
            scripts_dir = os.path.dirname(os.path.abspath(store_py))
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import host
            return os.path.dirname(str(host.resolve_store_path()))
        except Exception:
            pass
    return _data_dir()


def _write_session_registry(session_id, host, anonymous, data_dir="",
                            store_py=""):
    """Append the resolved SessionStart identity to ops/sessions.jsonl.

    Registry writes are best-effort: SessionStart payload delivery must not
    depend on the local ops directory being writable. The append itself is
    the shared implementation (see ``_load_session_registry``); the inline
    append below is a fail-open fallback, never a second copy of the
    verification logic.
    """
    try:
        registry = _load_session_registry(store_py)
        record = {
            "session_id": session_id,
            "ts": time.time(),
            "host": str(host or ""),
            "anonymous": bool(anonymous),
        }
        for root in _registry_roots(store_py, data_dir):
            ops_dir = os.path.join(root, "ops")
            try:
                if registry is not None:
                    written = registry.register_session(
                        ops_dir, session_id, host,
                        anonymous=bool(anonymous))
                    if not written:
                        _record_registry_failure(session_id, host, data_dir)
                    continue
                os.makedirs(ops_dir, exist_ok=True)
                path = os.path.join(ops_dir, "sessions.jsonl")
                with open(path, "a+b") as handle:
                    # Boundary repair, shared with the storelib writer: a
                    # torn predecessor without its newline must not fuse
                    # with this record (never truncate - a complete
                    # predecessor record would be lost).
                    handle.seek(0, os.SEEK_END)
                    if handle.tell():
                        handle.seek(-1, os.SEEK_END)
                        if handle.read(1) != b"\n":
                            handle.write(b"\n")
                    handle.write(
                        (json.dumps(record, separators=(",", ":"))
                         + "\n").encode("utf-8"))
            except Exception:
                _record_registry_failure(session_id, host, data_dir)
                continue
    except Exception:
        pass


def _registry_roots(store_py, data_dir=""):
    """Every ops root the verifier might read this session's record from.

    A plugin ``storeDirectory`` is exported to the HOOK env only
    (``hooks/zmem-launch.js`` sets ``childEnv.ZMEM_DATA``). The closeout skill
    then runs ``closeout-ack`` from the agent's own shell, where no ``ZMEM_*``
    is set and ``_injection_data_dir`` falls back to ``~/.zmem``. Resolving one
    root here therefore produced exactly the unclearable refusal this change
    exists to remove: the hook wrote to the custom dir while the CLI read the
    default one. Writing the record into both roots makes it findable from
    either environment; the presence check tolerates the duplicate, and every
    write is independently best-effort.
    """
    primary = _registry_data_dir(store_py, data_dir)
    roots = [primary]
    default_root = os.path.join(os.path.expanduser("~"), ".zmem")
    try:
        if os.path.abspath(default_root) != os.path.abspath(primary):
            roots.append(default_root)
    except OSError:
        pass
    return roots


def _write_decision_line(text, data_dir=""):
    """Append a SessionStart decision line, fail-open.

    The audit tail carries a sanitized ``sid=`` value; host events without a
    session id are represented as ``sid=unknown``.
    """
    try:
        # The environment is canonical in launched hooks.  The argv data-dir
        # remains the back-compat fallback for direct payload invocations where
        # no host resolver exported a data location.
        configured = any(os.environ.get(key, "") for key in
                         ("ZMEM_STORE", "ZMEM_DATA", "CLAUDE_PLUGIN_DATA",
                          "ZCODE_PLUGIN_DATA"))
        log_dir = _data_dir() if configured else (os.path.expanduser(data_dir)
                                                   if data_dir else _data_dir())
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, "zmem-decisions.log")
        _rotate_log(path)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)
        return True
    except Exception:
        return False


def _record_registry_failure(session_id, host, data_dir=""):
    """Record a failed registry append; stderr when the log is unwritable.

    Best-effort by contract: never raises and never changes the host's
    session-start result.
    """
    line = ("[%d] zmem-hook status=silent reason=registry-write-failed "
            "registry=failed sid=%s moment=session_start host=%s\n"
            % (int(time.time()), _safe_sid(session_id),
               _safe_label(host or "", 32)))
    if _write_decision_line(line, data_dir):
        return
    try:
        sys.stderr.write(line)
    except Exception:
        pass


def _read_file(path):
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _soft_trim(text: str, budget: int) -> str:
    if not text or budget <= 0 or len(text) <= budget:
        return text
    # Issue #511: genuine fence closers carry a per-render token, so a
    # literal probe can no longer find them. Close the fence with the
    # CURRENT render closer - structurally, the LAST fence-close marker
    # in the text (canonical or token form) - so a trimmed payload never
    # delivers an unclosed fence.
    # PR #534 feedback H1/CS-04: the closer must belong to the OPENER
    # that survives the cut (the per-render tokens differ, so the LAST
    # closer in the text can belong to a DIFFERENT fence), and the trim
    # must not cut INSIDE a fence: when the budget cannot hold the
    # content AND the fence shell, the fence closure wins and the shell
    # may exceed the budget (the shell is not content — the injection
    # admission reserves FENCE_SHELL_ALLOWANCE for it).
    tail = "\n[recall truncated]"
    reserve = len(tail) + 1
    head_budget = max(0, budget - reserve)
    head = _head_never_splitting_an_opener(text, head_budget)
    closer = _fence_closer_for(head)
    if closer:
        want = max(0, budget - reserve - len(closer))
        if want < len(head):
            smaller = _head_never_splitting_an_opener(text, want)
            smaller_closer = _fence_closer_for(smaller)
            if smaller_closer:
                head, closer = smaller, smaller_closer
            # else: the shrink left no complete opener — keep the head
            # and the closer that matches IT (the fence stays closed).
    if closer:
        return head + "\n" + closer + tail
    # No opener survived: keep the pre-#511 shape (the last closer in
    # the text) so the payload still carries a fence close marker.
    fallback = _last_fence_closer(text)
    if fallback:
        return head + "\n" + fallback + tail
    ctx_tail = "\n[context truncated]"
    return text[:max(0, budget - len(ctx_tail))].rstrip() + ctx_tail


_FENCE_CLOSER_RE = re.compile(
    r"<<<END_ZMEM_UNTRUSTED_FENCE(?::[0-9A-Za-z]{1,32})?(_NEUTRALIZED)?>>>")

_FENCE_OPEN_RE = re.compile(
    r"<<<ZMEM_UNTRUSTED_FENCE(?::(?P<tok>[0-9A-Za-z]{1,32}))?(_NEUTRALIZED)?>>>")

# The longest closer the renderer can mint: the literal plus the widest
# token the mint accepts.
_FENCE_CLOSER_MAX = len("<<<END_ZMEM_UNTRUSTED_FENCE:") + 32 + len(">>>")


def _head_never_splitting_an_opener(text: str, head_budget: int) -> str:
    """The head slice, extended to an opener's end when the cut landed
    inside one — a trimmed payload must never deliver half an opener
    (the fence could not be closed)."""
    head = text[:max(0, head_budget)].rstrip()
    cut = max(0, head_budget)
    for m in _FENCE_OPEN_RE.finditer(text):
        if m.start() < cut < m.end():
            return text[:m.end()].rstrip()
    return head


def _fence_closer_for(head: str) -> str:
    """The closer that belongs to the LAST opener surviving in ``head``.

    The opener's token is carried into the closer, so an appended closer
    always matches the opener that is still in the payload. A neutralized
    opener gets the neutralized closer.
    """
    opens = list(_FENCE_OPEN_RE.finditer(head))
    if not opens:
        return ""
    last = opens[-1]
    token = last.group("tok")
    if last.group(2):
        return "<<<END_ZMEM_UNTRUSTED_FENCE_NEUTRALIZED>>>"
    if token:
        return "<<<END_ZMEM_UNTRUSTED_FENCE:%s>>>" % token
    return "<<<END_ZMEM_UNTRUSTED_FENCE>>>"


def _last_fence_closer(text: str) -> str:
    """The last fence-close marker in the text, canonical or token form."""
    matches = list(_FENCE_CLOSER_RE.finditer(text))
    if not matches:
        return ""
    return matches[-1].group(0)


def build_tier0_context(core, agents, host):
    parts = []
    core_text = _read_file(core)
    if core_text:
        parts.append("# Loaded from memory (Tier 0 — core.md, user-level):\n\n" + core_text)
    if host != "claude":
        agents_text = _read_file(agents)
        if agents_text:
            parts.append("# Loaded from memory (Tier 0 — AGENTS.md, project-level):\n\n" + agents_text)
    return "\n\n".join(parts)


def _native_nudge(host, settings_dir, marker):
    if host != "claude" or not marker:
        return ""
    try:
        already = os.path.isfile(marker)
        disabled = bool(os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY"))
        if not disabled and settings_dir:
            for name in ("settings.json", "settings.local.json"):
                try:
                    with open(os.path.join(settings_dir, name), encoding="utf-8") as handle:
                        if json.load(handle).get("autoMemoryEnabled") is False:
                            disabled = True
                            break
                except (OSError, ValueError, AttributeError):
                    pass
        if already or disabled:
            return ""
        try:
            os.makedirs(os.path.dirname(marker), exist_ok=True)
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, b"shown\n")
            finally:
                os.close(fd)
        except FileExistsError:
            return ""
        except OSError:
            pass
        return ("# ZMem notice (one-time): Claude Code native memory still looks enabled. "
                "ZMem is replacing it as your sole memory system - add "
                '\"autoMemoryEnabled\": false to ~/.claude/settings.json so the two '
                "systems do not double-run (a plugin cannot set this for you).")
    except Exception:
        return ""


def _closeout_reminder(data_dir, session_id):
    """Issue #398 delivery leg (PR #407 review blocker 3): the session-end
    reminder is emitted in a shape hosts ignore at SessionEnd (no live model
    turn), so the reminder is re-surfaced HERE — at SessionStart, which the
    launcher translates into model-visible context. Exactly-once per session
    via the ``<sha256(sid)[:32]>.nudged`` ops marker; silenced by a recorded
    closeout (``.closeout``, written by ``store.py closeout-ack``). Fail-open
    in every path."""
    if not data_dir or not session_id:
        return ""
    try:
        import hashlib as _hashlib
        stem = _hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
        ops = os.path.join(data_dir, "ops")
        wrote = os.path.join(ops, stem + ".wrote")
        closeout = os.path.join(ops, stem + ".closeout")
        nudged = os.path.join(ops, stem + ".nudged")
        if not os.path.isfile(wrote) or os.path.isfile(closeout) \
                or os.path.isfile(nudged):
            return ""
        try:
            os.makedirs(ops, exist_ok=True)
            fd = os.open(nudged, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, b"nudged\n")
            finally:
                os.close(fd)
        except FileExistsError:
            return ""
        except OSError:
            pass
        return ("# ZMem closeout reminder: the previous session with this id "
                "wrote memory rows but no closeout was recorded. Run the "
                "closeout skill workflow for session " + session_id + " — "
                "the fail-closed `store.py closeout-ack --session-id "
                + session_id + "` refuses until every required step has a "
                "fresh closeout-step receipt and every session row carries "
                "a closeout-review verdict (closeout-status reports the "
                "gap).")
    except Exception:
        return ""


def _lane(host):
    return {"claude": "claude", "codex": "codex", "zcode": "zcode", "deepseek": "deepseek",
            "hermes": "hermes-provider", "hermes-provider": "hermes-provider",
            "hermes-compat": "hermes-compat"}.get((host or "zcode").lower(), "")


def _run_store(store_py, args):
    command = [sys.executable, store_py, *args]
    try:
        raw = subprocess.check_output(command, stderr=subprocess.DEVNULL,
                                      timeout=_store_timeout_s())
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except subprocess.CalledProcessError:
        return {}
    except Exception:
        return {}


def build_tier2_context(store_py, namespace, session_id, budget, *, host="zcode",
                        context_parts=None, data_dir="", log_session_id=None,
                        log_moment="session_start", attribution_lane=None,
                        attribution_version=None):
    """Fetch one store-owned session-start rendered envelope.

    Issue #153: every decision line this adapter writes can carry the
    validated ``lane``/``ver``/``t_ms`` attribution suffix after ``moment``;
    callers resolve the lane/version once per invocation (``main`` below)
    and invalid or absent values keep the complete legacy line.
    """
    _ = context_parts
    audit_sid = session_id if log_session_id is None else log_session_id
    # ``session_start_compact`` is an audit-only label retained for operators
    # who correlate a host compact restart.  The selector itself must use the
    # canonical store moment ``session_start`` (see argv below).
    decision_moment = ("session_start_compact" if log_moment == "session_start_compact"
                       else "session_start")
    attr_no_attempt = _format_attribution(attribution_lane, attribution_version, 0)
    if not store_py or not os.path.isfile(store_py):
        _write_decision_line(
            "[%d] zmem-hook status=silent reason=omitted ids=[] all=[] "
            "exc=0 sid=%s moment=%s%s\n" %
            (int(time.time()), _safe_sid(audit_sid), decision_moment,
             attr_no_attempt), data_dir)
        return ""
    lane = _lane(host)
    if not lane:
        _write_decision_line(
            "[%d] zmem-hook status=silent reason=omitted ids=[] all=[] "
            "exc=0 sid=%s moment=%s%s\n" %
            (int(time.time()), _safe_sid(audit_sid), decision_moment,
             attr_no_attempt), data_dir)
        return ""
    argv = [sys.executable, store_py, "recent", "--namespace", namespace,
            "--limit", "3", "--include-global", "--global-limit", "2",
            "--no-bump", "--for-injection",
            "--json", "--session-id",
            session_id, "--moment", "session_start", "--lane", lane]
    attempt_started = time.perf_counter()
    # Issue #442: track the parse shape so a zero-exit stdout that never
    # parses as a JSON dict (empty, malformed, or a valid non-dict) is a
    # transport failure (envelope-error), never a deliberate skip. The
    # timeout and nonzero-exit arms keep reason=omitted — the filed
    # contract preserved them and the user_prompt ladder's envelope-error
    # token (PR #441) classifies exactly this zero-exit shape.
    envelope = None
    envelope_error = False
    try:
        raw = subprocess.check_output(argv, stderr=subprocess.DEVNULL,
                                      timeout=_store_timeout_s())
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        try:
            envelope = json.loads(raw)
        except Exception:
            envelope_error = True
        if not envelope_error and not isinstance(envelope, dict):
            envelope_error = True
    except subprocess.TimeoutExpired:
        attempt_t_ms = _rounded_elapsed_ms(attempt_started)
        _write_decision_line(
            "[%d] zmem-hook status=silent reason=omitted ids=[] all=[] "
            "exc=0 sid=%s moment=%s%s store_timeout=1\n" %
            (int(time.time()), _safe_sid(audit_sid), decision_moment,
             _format_attribution(attribution_lane, attribution_version,
                                 attempt_t_ms)), data_dir)
        return ""
    except subprocess.CalledProcessError:
        attempt_t_ms = _rounded_elapsed_ms(attempt_started)
        _write_decision_line(
            "[%d] zmem-hook status=silent reason=omitted ids=[] all=[] "
            "exc=0 sid=%s moment=%s%s\n" %
            (int(time.time()), _safe_sid(audit_sid), decision_moment,
             _format_attribution(attribution_lane, attribution_version,
                                 attempt_t_ms)), data_dir)
        return ""
    except Exception:
        attempt_t_ms = _rounded_elapsed_ms(attempt_started)
        _write_decision_line(
            "[%d] zmem-hook status=silent reason=omitted ids=[] all=[] "
            "exc=0 sid=%s moment=%s%s\n" %
            (int(time.time()), _safe_sid(audit_sid), decision_moment,
             _format_attribution(attribution_lane, attribution_version,
                                 attempt_t_ms)), data_dir)
        return ""
    attempt_t_ms = _rounded_elapsed_ms(attempt_started)
    if envelope_error:
        _write_decision_line(
            "[%d] zmem-hook status=silent reason=envelope-error ids=[] "
            "all=[] exc=0 sid=%s moment=%s%s\n" %
            (int(time.time()), _safe_sid(audit_sid), decision_moment,
             _format_attribution(attribution_lane, attribution_version,
                                 attempt_t_ms)), data_dir)
        return ""
    rendered = envelope.get("rendered")
    has_rendered = isinstance(rendered, str) and bool(rendered)
    candidate_ids = envelope.get("candidate_ids")
    if not isinstance(candidate_ids, list):
        candidate_ids = []
    candidate_ids = [str(value) for value in candidate_ids
                     if isinstance(value, str)]
    # Never reconstruct a delivery from raw result rows.  The store's
    # rendered string is the sole context payload consumed by this adapter;
    # IDs are retained solely as decision-log attribution.
    result_rows = envelope.get("results")
    selected_ids = ([row.get("id") for row in result_rows
                     if isinstance(row, dict) and isinstance(row.get("id"), str)]
                    if isinstance(result_rows, list) else [])
    reason = envelope.get("reason")
    if not isinstance(reason, str) or not reason:
        reason = "injected" if has_rendered else "empty-pool"
    status = "injected" if has_rendered else "silent"
    tokens_used = envelope.get("tokens_used")
    tokens_budget = envelope.get("tokens_budget")
    margin = envelope.get("margin")
    if isinstance(margin, bool):
        margin = None
    else:
        try:
            margin = "%.6f" % float(margin)
            if not math.isfinite(float(margin)):
                margin = None
        except (TypeError, ValueError):
            margin = None
    pruned = envelope.get("margin_pruned_ids")
    if not (isinstance(pruned, list)
            and all(isinstance(value, str) for value in pruned)):
        pruned = None
    else:
        pruned = [_safe_label(value, 64) for value in pruned]
    fields = ["[%d] zmem-hook" % int(time.time()),
              "status=%s" % status, "reason=%s" % reason,
              "ids=%s" % selected_ids, "all=%s" % candidate_ids]
    if has_rendered and tokens_used is not None:
        fields.append("tokens=%s/%s" % (tokens_used, tokens_budget
                                        if tokens_budget is not None else "-"))
    fields.extend(("exc=%d" % _excluded_count(envelope.get("excluded", 0)),
               "sid=%s" % _safe_sid(audit_sid),
               "moment=%s" % decision_moment))
    # Issue #153: the attribution suffix is inserted after ``moment`` and
    # before every historical additive tail (margin fields here).
    attr = _format_attribution(attribution_lane, attribution_version,
                               attempt_t_ms)
    if attr:
        fields.append(attr.strip())
    if margin is not None:
        fields.append("margin=" + margin)
    if pruned:
        fields.append("margin_pruned=" + str(pruned))
    _write_decision_line(" ".join(fields) + "\n", data_dir)
    return rendered if isinstance(rendered, str) else ""


def _queue_note(store_py, namespace):
    if not store_py or not os.path.isfile(store_py):
        return ""
    try:
        result = subprocess.run(
            [sys.executable, store_py, "queue-list", "--namespace", namespace, "--json"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if result.returncode != 0:
            return ""
        payload = json.loads(result.stdout)
        count = payload.get("count", 0) if isinstance(payload, dict) else 0
        if isinstance(count, int) and count > 0:
            return ("zmem: %d captured correction candidate(s) pending review — "
                    "run the closeout skill to process." % count)
    except Exception:
        pass
    return ""


def _promotion_note(store_py):
    if not store_py or not os.path.isfile(store_py):
        return ""
    try:
        result = subprocess.run([sys.executable, store_py, "promote", "--dry-run"],
                                capture_output=True, text=True, timeout=5, check=False)
        for line in result.stdout.splitlines():
            if "promotion candidate" in line.lower():
                return line.strip()
    except Exception:
        pass
    return ""


# Knowledge companion (PR2): the shared loader lives beside the store CLI
# (skills/memory/scripts/knowledge/policy.py, stdlib-only, standalone).  A
# bounded spawn keeps a wedged helper (e.g. a config on a dead share) from
# delaying the final payload past this cap; the helper itself resolves the
# client-side config path from the inherited environment.
_KNOWLEDGE_POLICY_TIMEOUT_S = 2.0


def _knowledge_policy_note(store_py):
    """Render the optional knowledge-companion discovery policy (PR2).

    Off by default: the helper prints nothing unless the store config.json
    carries a strict ``knowledge.enabled=true`` object, so a default
    install composes a final payload byte-identical to the pre-knowledge
    one.  This adapter never reads config.json itself (one loader) and
    never gates on ZMEM_INJECT - main() already returned when injection is
    off.  ZMEM_CAPTURE is caller policy: the canonical literal-"0" switch
    selects the helper's read-only variant (reads stay allowed; no write
    invitation).  Fail-open on any spawn failure, timeout, nonzero exit,
    payload sentinel inside the text, or an over-cap (< 200 word) body.
    """
    if not store_py or not os.path.isfile(store_py):
        return ""
    helper = os.path.join(os.path.dirname(os.path.abspath(store_py)),
                          "knowledge", "policy.py")
    if not os.path.isfile(helper):
        return ""
    argv = [sys.executable, helper, "--text"]
    if os.environ.get("ZMEM_CAPTURE", "").strip() == "0":
        argv.append("--no-capture")
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=_KNOWLEDGE_POLICY_TIMEOUT_S,
                              check=False)
    except Exception:
        return ""
    if proc.returncode != 0:
        return ""
    raw = proc.stdout
    text = (raw.decode("utf-8", "replace").strip()
            if isinstance(raw, bytes) else str(raw or "").strip())
    if not text:
        return ""
    for marker, _replacement in _NEUTRALIZE:
        if marker in text:
            return ""
    if len(text.split()) >= 200:
        return ""
    return text


def main():
    core = sys.argv[1] if len(sys.argv) > 1 else ""
    agents = sys.argv[2] if len(sys.argv) > 2 else ""
    store_py = sys.argv[3] if len(sys.argv) > 3 else ""
    project = sys.argv[5] if len(sys.argv) > 5 else ""
    data_dir = sys.argv[6] if len(sys.argv) > 6 else ""
    namespace = sys.argv[7] if len(sys.argv) > 7 else "user:global"
    try:
        budget = int(sys.argv[8]) if len(sys.argv) > 8 else 25000
    except (TypeError, ValueError):
        budget = 25000
    host = sys.argv[9] if len(sys.argv) > 9 else ""
    settings_dir = sys.argv[10] if len(sys.argv) > 10 else ""
    marker = sys.argv[11] if len(sys.argv) > 11 else ""
    session_id = sys.argv[12] if len(sys.argv) > 12 else ""
    log_session_id = session_id
    drift_json = sys.argv[13] if len(sys.argv) > 13 else ""
    source = sys.argv[14] if len(sys.argv) > 14 else ""
    _ = project
    try:
        validated_host_lane = sys.argv[15]
    except IndexError:
        validated_host_lane = host
    if not isinstance(validated_host_lane, str):
        validated_host_lane = host

    # Issue #153: the runtime host name is the local lane identity.  Keep the
    # functional host value untouched (native-memory nudges still depend on
    # it), but only a closed-set value with a valid release semver can opt
    # into enriched decision lines.  An absent argv[15] (direct or legacy
    # invocation) falls back to the host argument itself.
    attribution_lane = _validated_attribution_lane(validated_host_lane)
    attribution_version = _release_version()

    log_moment = "session_start_compact" if source == "compact" else "session_start"
    if not session_id:
        session_id = os.environ.get("ZMEM_SESSION", "") or _anonymous_session_id()
        log_session_id = os.environ.get("ZMEM_SESSION", "")
    _write_session_registry(
        session_id, host, session_id.startswith("anonymous-"), data_dir,
        store_py=store_py)

    drift_message = ""
    try:
        parsed_drift = json.loads(drift_json) if drift_json else {}
        if isinstance(parsed_drift, dict) and parsed_drift.get("status") == "drifted":
            value = parsed_drift.get("system_message")
            if isinstance(value, str):
                drift_message = value
    except (TypeError, ValueError):
        pass

    if os.environ.get("ZMEM_INJECT", "1").strip() == "0":
        _write_decision_line(
            "[%d] zmem-hook status=silent reason=disabled ids=[] all=[] "
            "exc=0 sid=%s moment=%s%s\n" %
            (int(time.time()), _safe_sid(log_session_id), log_moment,
             _format_attribution(attribution_lane, attribution_version, 0)),
            data_dir)
        _emit({"systemMessage": drift_message} if drift_message else {})
        return

    # The host must receive Tier 0 before any store-owned subprocess can block.
    # Keep queue/recent/promotion work on the second emission so a slow or
    # unavailable store never prevents the core memory fast path.
    tier0 = build_tier0_context(core, agents, host)
    store_note = ("# Memory skill: invoke `%s %s <subcommand>` to recall/add/search memories."
                  % (shlex.quote(sys.executable),
                     shlex.quote(store_py))) if store_py and os.path.isfile(store_py) else ""
    identity_note = ""
    if all(value and len(value) <= 256 and value.isprintable() and "`" not in value
           for value in (log_session_id, namespace)):
        identity_note = f"Closeout session: `session_id={log_session_id}` `namespace={namespace}`"
    nudge = _native_nudge(host, settings_dir, marker)
    closeout_reminder = _closeout_reminder(data_dir, session_id)
    first_ctx = _soft_trim("\n\n".join(x for x in
                            (tier0, store_note, identity_note, nudge, closeout_reminder)
                            if x), budget)
    first_payload = {}
    if first_ctx:
        first_payload["additionalContext"] = first_ctx
    if drift_message:
        first_payload["systemMessage"] = drift_message
    _emit(first_payload)

    correction = _queue_note(store_py, namespace)
    tier2 = build_tier2_context(store_py, namespace, session_id, budget,
                                 host=host, data_dir=data_dir,
                                log_session_id=log_session_id,
                                log_moment=log_moment,
                                attribution_lane=attribution_lane,
                                attribution_version=attribution_version)
    promotion = _promotion_note(store_py)
    # Knowledge companion (PR2): append-only to the FINAL payload.  The
    # first Tier 0 fast-path emission above is untouched, and the base
    # context is composed and trimmed exactly as before; the policy is
    # appended whole or not at all (never truncated mid-policy, never
    # displacing memory context), so the pre-knowledge payload is always a
    # byte-identical prefix whenever the policy is absent or over budget.
    knowledge_policy = _knowledge_policy_note(store_py)
    final_base = _soft_trim("\n\n".join(x for x in
                            (correction, tier0, tier2, promotion, store_note,
                             nudge, closeout_reminder)
                            if x), budget)
    if knowledge_policy:
        # The separator only exists between two sections; an empty base
        # needs no headroom for it (store_note always accompanies a
        # spawnable helper, so an empty base is a degenerate edge).
        separator = 2 if final_base else 0
        if (budget <= 0 or len(final_base) + separator
                + len(knowledge_policy) <= budget):
            final_ctx = (final_base + "\n\n" + knowledge_policy
                         if final_base else knowledge_policy)
        else:
            final_ctx = final_base
    else:
        final_ctx = final_base
    payload = {}
    if final_ctx:
        payload["additionalContext"] = final_ctx
    if drift_message:
        payload["systemMessage"] = drift_message
    _emit(payload)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        _emit({})
