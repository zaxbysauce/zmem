from __future__ import annotations

import io
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from fleet import broker, broker_cli, snapshot  # noqa: E402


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
    monkeypatch.setattr(snapshot, "_maybe_refresh", lambda *_args, **_kwargs: None)


def test_reserved_read_emits_final_context_before_ack_and_skips_empty(monkeypatch):
    events: list[tuple[str, object]] = []
    _patch_read(monkeypatch, events, "memory text")
    env = {broker.REMOTE_URL_ENV: "http://hub"}

    result = broker.handle_event(
        "SessionStart",
        {"session_id": "session-1"},
        env,
        output_callback=lambda envelope: events.append(
            ("write", envelope["additionalContext"])),
    )

    final_context = "Tier 0\n\nmemory text"
    assert result == {"additionalContext": final_context}
    assert events == [("write", final_context), ("ack", "reservation-1")]

    events.clear()
    _patch_read(monkeypatch, events, "", overlay="local overlay")
    result = broker.handle_event(
        "SessionStart",
        {"session_id": "session-1"},
        env,
        output_callback=lambda envelope: events.append(
            ("write", envelope["additionalContext"])),
    )
    assert result == {"additionalContext": "Tier 0\n\nlocal overlay"}
    assert events == []


def test_broker_cli_does_not_write_callback_output_twice(monkeypatch):
    expected = {"additionalContext": "rendered"}
    stdout = io.StringIO()
    monkeypatch.setattr(broker_cli.sys, "stdin", SimpleNamespace(
        buffer=io.BytesIO(b"{}")))
    monkeypatch.setattr(broker_cli.sys, "stdout", stdout)

    def handle_event(_event, _payload, *, output_callback):
        output_callback(expected)
        return expected

    monkeypatch.setattr(broker_cli.broker, "handle_event", handle_event)
    assert broker_cli.main(["broker_cli", "UserPromptSubmit"]) == 0
    assert stdout.getvalue().count("<<<ZMEM_JSON>>>") == 1
    assert '"additionalContext": "rendered"' in stdout.getvalue()
