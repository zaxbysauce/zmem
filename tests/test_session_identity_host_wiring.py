"""Host-level identity registration wiring (PR #607 re-review RR-01/RR-02/RR-03).

The closeout gate refuses an id that is absent from `ops/sessions.jsonl`. That
only works if each host writes the registry from an event the HOST fires, not
from a tool the model has to choose to call — a model-invoked writer makes the
registry an assertion by the agent under audit, and a session that never calls
the tool is refused with a remedy ("restart") that produces a new id and can
never clear the old one.

These are STRUCTURAL guards. Driving the real plugins needs their host SDKs
(@opencode-ai/plugin, the Hermes provider runtime), which the test matrix does
not install, so each test pins the source shape a regression would delete:
that a HOST-fired handler owns a registration call, that it precedes the kill
switch, that no model-supplied id reaches the write, and that the write is
deduped and bounded. A model-invoked tool may register too (it is idempotent),
but it must never be the only writer — that is what these guards fail on.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

OPENCODE = (REPO / "opencode-plugin" / "index.mjs").read_text(encoding="utf-8")
DEEPSEEK = (REPO / "deepseek-plugin" / "index.mjs").read_text(encoding="utf-8")
HERMES = (REPO / "hermes-plugin" / "__init__.py").read_text(encoding="utf-8")


def _hermes_method(name: str) -> str:
    """The text of one Hermes provider method, up to the next same-indent def."""
    start = HERMES.index(f"    def {name}(")
    end = HERMES.index("\n    def ", start + 1)
    return HERMES[start:end]


def test_opencode_registers_from_the_host_transform_hook():
    hook = OPENCODE.index('"experimental.chat.system.transform"')
    tool = OPENCODE.index("zmem_session_start: tool({")
    call = OPENCODE.index("registerSession(sessionId, bridgeEnv());")
    assert hook < call < tool, (
        "opencode must register from experimental.chat.system.transform (a hook "
        "the host fires on every chat request), not from the model-invoked "
        "zmem_session_start tool"
    )


def test_opencode_registration_uses_the_host_observed_id():
    assert "registerSession(sessionId, bridgeEnv());" in OPENCODE, (
        "the transform hook must register the host-observed id"
    )
    # The tool call site may also register (idempotent via the dedupe), but
    # only with the runtime's own ctx id — never the args override.
    assert "registerSession((ctx && ctx.sessionID)" in OPENCODE, (
        "the tool call site must pass the runtime ctx id, not args"
    )
    for wrong in ("registerSession(args.session_id",
                  "registerSession(args.sessionId",
                  "registerSession((ctx && ctx.sessionID) || args"):
        assert wrong not in OPENCODE, (
            "a model-supplied id must never reach the registry write: "
            + wrong
        )


def _opencode_identity_helper() -> str:
    helper = OPENCODE[OPENCODE.index("function registerSession("):]
    return helper[: helper.index("\n}\n") + 3]


def test_opencode_spawn_is_bounded_and_does_not_pin_the_host():
    helper = _opencode_identity_helper()
    # Exact receivers: a bare "unref" token is satisfied by any of the three
    # unrefs in this helper, so deleting the one that unpins the host (the
    # child) or the piped stdout would otherwise stay green.
    assert "child.unref()" in helper, (
        "the identity child itself must be unref'd, otherwise the opencode "
        "host process cannot exit until the python child does"
    )
    assert "child.stdout.unref" in helper, (
        "unref'ing the child does not release a piped stdio handle"
    )
    assert "deadline.unref()" in helper
    assert "IDENTITY_WRITE_TIMEOUT_MS" in helper
    callback = helper[helper.index("setTimeout"):]
    callback = callback[: callback.index("IDENTITY_WRITE_TIMEOUT_MS);")]
    assert "child.kill()" in callback, (
        "the kill must sit inside the deadline callback body, not merely "
        "appear after setTimeout on the same line or later"
    )


def test_opencode_reads_the_receipt_after_stdio_closes():
    helper = _opencode_identity_helper()
    assert 'child.on("close"' in helper, (
        "the receipt must be parsed on `close`; `exit` can fire before "
        "stdout drains, which un-latches a successful write"
    )


def test_hermes_latch_is_bounded():
    assert "len(_REGISTERED_SESSION_IDS) > 512" in HERMES, (
        "a long-lived gateway registers one id per session; the latch must "
        "be bounded or it grows for the process lifetime"
    )


def test_registration_is_deduped_per_session():
    # A failed write must un-latch: the verb answers rc 0 even when it did
    # not write, so the latch keys on its parsed `registered` answer.
    assert "JSON.parse(stdout.trim()).registered === true" in OPENCODE, (
        "opencode must latch only on a confirmed write, not on exit status"
    )
    assert "registeredSessionIds.has(sessionId)" in OPENCODE, (
        "the transform hook fires per chat request; without a dedupe the "
        "registry grows one line per prompt"
    )
    assert "_REGISTERED_SESSION_IDS" in HERMES, (
        "hermes registers from a per-LLM-call hook and needs the same dedupe"
    )


def test_hermes_registers_before_the_inject_kill_switch():
    body = _hermes_method("pre_llm_call")
    register = body.index("_register_session_identity(raw_session_id)")
    gate = body.index("if _inject_disabled():")
    assert register < gate, (
        "identity is not injection: ZMEM_INJECT=0 must not disable the registry "
        "write, exactly as the SessionStart payload registers before its gate"
    )


def test_hermes_registers_the_untruncated_host_id():
    # The recall path bounds the id for display; the registry must hold the
    # string the host will ack with, or a >128-char id can never verify.
    body = _hermes_method("pre_llm_call")
    assert "raw_session_id = str(" in body
    register = body.index("_register_session_identity(raw_session_id)")
    truncate = body.index("raw_session_id[:_PROVIDER_SESSION_ID_MAX_CHARS]")
    assert truncate > register, (
        "the registered value must be the raw id, not the recall-truncated one"
    )


def test_deepseek_registers_before_the_capture_kill_switch():
    handler = DEEPSEEK.index('ctx.on("agent/created"')
    register = DEEPSEEK.index('"session-register"', handler)
    gate = DEEPSEEK.index("if (CAPTURE_OFF()) return;", handler)
    assert register < gate, (
        "identity is not capture: ZMEM_CAPTURE=0 must not disable the registry "
        "write"
    )


def test_deepseek_registration_does_not_delay_session_start():
    handler = DEEPSEEK.index('ctx.on("agent/created"')
    register = DEEPSEEK.index('"session-register"', handler)
    moment = DEEPSEEK.index('runMoment("session_start"', handler)
    assert moment > register
    # Scan BACKWARDS from the literal: the awaited form puts `await`
    # before it, so a window that starts at the literal can never see it.
    prefix = DEEPSEEK[max(handler, register - 40):register]
    assert "await" not in prefix, (
        "registration must not be awaited ahead of runMoment: an extra "
        "interpreter boot on the session-start injection path delays "
        f"recall (prefix was {prefix!r})"
    )
    assert "Promise.resolve(backend.runTool" in DEEPSEEK, (
        "registration should be fire-and-forget with a .catch"
    )
    assert "if (registryIdent.session" in DEEPSEEK, (
        "an empty host id must not be registered: session_verified(file, " "''"
        ") would then match a blank record"
    )


if __name__ == "__main__":
    # CI runs every tests/test_*.py with `python <file>` (ci.yml), so a module
    # with only pytest-style functions executes ZERO assertions there and exits
    # 0 — the silent no-op this workflow's zero-tests gate exists for. This
    # runner makes the file test its guards in that lane too; pytest still
    # collects the same functions by their global names.
    import sys
    import unittest

    _module = sys.modules[__name__]
    _suite = unittest.TestSuite()
    for _name in sorted(dir(_module)):
        if _name.startswith("test_") and callable(getattr(_module, _name)):
            _suite.addTest(unittest.FunctionTestCase(getattr(_module, _name)))
    _result = unittest.TextTestRunner(verbosity=2).run(_suite)
    raise SystemExit(0 if _result.wasSuccessful() else 1)
