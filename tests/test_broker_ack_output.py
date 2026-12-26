from __future__ import annotations

import io
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from fleet import broker, broker_cli, delivery_status, snapshot  # noqa: E402


class _ReservedRead:
    def __init__(self, events: list[tuple[str, object]], rendered: str) -> None:
        self.events = events
        self.rendered = rendered

    def prefetch(self, *_args, **_kwargs):
        return {
            "rendered": self.rendered,
            "reservation": "reservation-1",
        }

    def session_start(self, *_args, **_kwargs):
        return {
            "rendered": self.rendered,
            "reservation": "reservation-1",
        }

    def prefetch_ack(self, reservation: str, **_kwargs):
        self.events.append(("ack", reservation))
        return {"ok": True}


def _patch_read(monkeypatch, events: list[tuple[str, object]], rendered: str,
                overlay: str = ""):
    http = _ReservedRead(events, rendered)
    monkeypatch.setattr(broker, "_http", lambda _env: http)
    monkeypatch.setattr(broker, "_namespace", lambda _payload, _env: "user:global")
    monkeypatch.setattr(broker, "pending_overlay", lambda *_args: overlay)
    monkeypatch.setattr(broker, "_flush_queue", lambda *_args: None)
    monkeypatch.setattr(broker, "_tier0_section", lambda *_args: "Tier 0")
    monkeypatch.setattr(snapshot, "_start_refresh", lambda *_args, **_kwargs: None)


def test_reserved_read_emits_final_context_before_ack_and_skips_empty(monkeypatch):
    events: list[tuple[str, object]] = []
    _patch_read(monkeypatch, events, "memory text")
    env = {broker.REMOTE_URL_ENV: "http://hub"}

    def confirm(envelope):
        events.append(("write", envelope["additionalContext"]))
        return True

    result = broker.handle_event(
        "SessionStart",
        {"session_id": "session-1"},
        env,
        output_callback=confirm,
    )

    final_context = "Tier 0\n\nmemory text"
    assert result == {"additionalContext": final_context}
    assert events == [("write", final_context), ("ack", "reservation-1")]

    events.clear()
    assert broker.handle_event("SessionStart", {"session_id": "session-2"}, env) == result
    assert events == []

    events.clear()
    _patch_read(monkeypatch, events, "", overlay="local overlay")
    result = broker.handle_event(
        "SessionStart",
        {"session_id": "session-1"},
        env,
        output_callback=confirm,
    )
    assert result == {"additionalContext": "Tier 0\n\nlocal overlay"}
    assert events == []


def test_callback_exception_preserves_rendered_context_without_ack(monkeypatch):
    events: list[tuple[str, object]] = []
    _patch_read(monkeypatch, events, "memory text")

    calls: list[dict[str, str]] = []

    def fail(envelope):
        calls.append(envelope)
        raise OSError("host output failed")

    result = broker.handle_event(
        "SessionStart", {"session_id": "session-1"},
        {broker.REMOTE_URL_ENV: "http://hub"}, output_callback=fail,
    )
    assert result == {"additionalContext": "Tier 0\n\nmemory text"}
    assert calls == [result]
    assert events == []


def test_broker_cli_does_not_write_callback_output_twice(monkeypatch):
    expected = {"additionalContext": "rendered"}
    stdout = io.StringIO()
    monkeypatch.setattr(broker_cli.sys, "stdin", SimpleNamespace(
        buffer=io.BytesIO(b"{}")))
    monkeypatch.setattr(broker_cli.sys, "stdout", stdout)

    def handle_event(_event, _payload, *, output_callback, defer_observation):
        output_callback(expected)
        return expected

    monkeypatch.setattr(broker_cli.broker, "handle_event", handle_event)
    assert broker_cli.main(["broker_cli", "UserPromptSubmit"]) == 0
    assert stdout.getvalue().count("<<<ZMEM_JSON>>>") == 1
    assert '"additionalContext": "rendered"' in stdout.getvalue()


def test_broker_cli_skips_observation_when_envelope_flush_fails(monkeypatch):
    events: list[tuple[str, object]] = []
    _patch_read(monkeypatch, events, "memory text")
    monkeypatch.setenv(broker.REMOTE_URL_ENV, "http://hub")
    payload = b'{"session_id":"session-1"}'
    observed = []

    class FailedFlush(io.StringIO):
        def flush(self):
            raise OSError("host output failed")

    stdout = FailedFlush()
    monkeypatch.setattr(broker_cli.sys, "stdin", SimpleNamespace(
        buffer=io.BytesIO(str(len(payload)).encode() + b"\n" + payload + b"1")))
    monkeypatch.setattr(broker_cli.sys, "stdout", stdout)
    monkeypatch.setattr(delivery_status, "write", lambda *args, **kwargs: observed.append(args))

    assert broker_cli.main(["broker_cli", "UserPromptSubmit", "--await-delivery"]) == 0
    assert "memory text" in stdout.getvalue()
    assert observed == []
    assert events == []


@pytest.mark.parametrize("answer", [b"1", b"0", b""])
def test_framed_launcher_confirmation_controls_ack(monkeypatch, answer):
    events: list[tuple[str, object]] = []
    _patch_read(monkeypatch, events, "memory text")
    monkeypatch.setenv(broker.REMOTE_URL_ENV, "http://hub")
    payload = b'{"session_id":"session-1", "prompt":"\xc3\xa9"}'

    observations = []

    class LauncherPipe(io.BytesIO):
        def read(self, size=-1):
            if size == 1:
                observations.append(("memory text" in stdout.getvalue(), list(events)))
            return super().read(size)

    stdout = io.StringIO()
    monkeypatch.setattr(broker_cli.sys, "stdin", SimpleNamespace(
        buffer=LauncherPipe(str(len(payload)).encode() + b"\n" + payload + answer)))
    monkeypatch.setattr(broker_cli.sys, "stdout", stdout)
    assert broker_cli.main(["broker_cli", "UserPromptSubmit", "--await-delivery"]) == 0
    assert stdout.getvalue().count("<<<ZMEM_JSON>>>") == 1
    assert observations == [(True, [])]
    assert events == ([("ack", "reservation-1")] if answer == b"1" else [])
