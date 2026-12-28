"""Delivery lifecycle acceptance checks for issue #614.

The broker tests exercise its public hook entry point with a deterministic
transport. They establish broker and authority behavior, not host-side hook
ingestion; the doctor report must state that limit for unobserved hosts.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

import _store_guard  # noqa: F401  (issue #244 isolation guard)

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from fleet import broker  # noqa: E402
from fleet import broker_cli  # noqa: E402
from fleet import delivery_status  # noqa: E402
from fleet import snapshot  # noqa: E402
import doctor  # noqa: E402


class FakeTransport:
    """Small authority fixture using the hub's reservation ACK response shape."""

    def __init__(self, *, expired: bool = False, no_reservation: bool = False,
                 unavailable: bool = False) -> None:
        self.expired = expired
        self.no_reservation = no_reservation
        self.unavailable = unavailable
        self.ack_attempts: list[str] = []
        self.credits: set[str] = set()

    def prefetch(self, query: str, **kwargs: object) -> dict[str, object]:
        if self.unavailable:
            raise OSError("fixture authority unavailable")
        envelope: dict[str, object] = {
            "rendered": "fixture memory body",
            "reason": "selected",
        }
        if self.no_reservation:
            return envelope
        envelope["reservation"] = "delivery-reservation"
        return envelope

    def prefetch_ack(self, reservation: str, **kwargs: object) -> dict[str, object]:
        self.ack_attempts.append(reservation)
        if self.expired:
            return {"committed": [], "duplicate": False, "expired": True}
        if reservation in self.credits:
            return {"committed": [], "duplicate": True, "expired": False}
        self.credits.add(reservation)
        return {"committed": ["fixture-row"], "duplicate": False,
                "expired": False}


def _assert_ack_requires_positive_committed_rows_for_credit() -> None:
    class AckTransport:
        def __init__(self, response: dict[str, object]) -> None:
            self.response = response

        def prefetch_ack(self, reservation: str, **kwargs: object) -> dict[str, object]:
            return self.response

    cases = (
        ({"committed": ["row-1"], "duplicate": False, "expired": False}, "committed"),
        ({"committed": [], "duplicate": True, "expired": False}, "duplicate"),
        ({"committed": [], "duplicate": False, "expired": True}, "expired"),
        ({"committed": [], "duplicate": False, "expired": False}, "unknown"),
        ({"committed": [], "duplicate": False, "expired": False,
          "status": "committed"}, "unknown"),
        ({"committed": ["row-1"], "duplicate": True, "expired": False}, "duplicate"),
        ({"committed": ["row-1"], "duplicate": True, "expired": True}, "expired"),
        ({"committed": ["row-1"], "status": "committed"}, "committed"),
        ({"committed": [], "status": "duplicate"}, "unknown"),
        ({"status": "duplicate"}, "duplicate"),
        ({"status": "expired"}, "expired"),
        ({"status": "committed"}, "committed"),
        ({"committed": [], "duplicate": "true", "expired": False}, "unknown"),
        ({"committed": ["row-1"], "duplicate": None}, "unknown"),
    )
    with mock.patch.object(broker, "_remaining_ms", return_value=1000):
        for response, expected in cases:
            actual = broker._ack_reservation(
                AckTransport(response), {}, {"reservation": "fixture-reservation"}, 0.0
            )
            assert actual == expected, (response, actual, expected)


def _event(transport: FakeTransport, output_callback: object) -> dict[str, str]:
    env = {
        **os.environ,
        "ZMEM_DATA": os.environ["ZMEM_DATA"],
        "ZMEM_STORE": os.environ["ZMEM_STORE"],
        "ZMEM_MODE": "remote",
        "ZMEM_REMOTE_URL": "http://127.0.0.1:1",
        "ZMEM_HOST": "claude",
        "ZMEM_NAMESPACE": "project:delivery-test",
        "ZMEM_SESSION_ID": "delivery-session",
        "ZMEM_INJECT": "1",
    }
    with (
        mock.patch.object(broker, "_http", return_value=transport),
        mock.patch.object(broker, "pending_overlay", return_value=""),
        mock.patch.object(broker, "_flush_queue", return_value=None),
        mock.patch.object(snapshot, "_start_refresh", return_value=None) as start,
    ):
        result = broker.handle_event(
            "UserPromptSubmit",
            {"session_id": "delivery-session", "prompt": "private prompt body"},
            env=env,
            output_callback=output_callback,
        )
    start.assert_not_called()  # only a caller that defers the observation
    return result


def _doctor_receipt(host: str = "claude") -> dict[str, object]:
    stdout = io.StringIO()
    argv = ["--delivery", "--delivery-host", host, "--format", "json"]
    with contextlib.redirect_stdout(stdout):
        result = doctor.main(argv)
    assert result == 0
    assert len(stdout.getvalue()) <= 4096
    return json.loads(stdout.getvalue())


def test_states() -> None:
    """Unknown/unobserved hosts stay unknown and diagnostics stay content-free."""
    with tempfile.TemporaryDirectory(prefix="zmem-delivery-states-") as scratch:
        with mock.patch.dict(
            os.environ,
            {
                "ZMEM_DATA": scratch,
                "ZMEM_STORE": str(Path(scratch) / "store.sqlite"),
                "ZMEM_HOST": "claude",
            },
        ):
            receipt = _doctor_receipt("zcode")
        encoded = json.dumps(receipt, sort_keys=True)
        assert receipt["version"] == 1
        assert receipt["host"] == "zcode"
        assert receipt["stage"] == "unobserved"
        assert receipt["observed_at"] is None
        assert receipt["freshness"] == "unknown"
        assert receipt.get("reason")
        assert receipt.get("remedy")
        assert "private prompt body" not in encoded
        assert "fixture memory body" not in encoded


def test_confirm() -> None:
    """An absent output confirmation cannot ACK or earn authority credit."""
    with tempfile.TemporaryDirectory(prefix="zmem-delivery-negative-") as scratch:
        with mock.patch.dict(
            os.environ,
            {
                "ZMEM_DATA": scratch,
                "ZMEM_STORE": str(Path(scratch) / "store.sqlite"),
                "ZMEM_HOST": "claude",
            },
        ):
            transport = FakeTransport()
            output = _event(transport, lambda envelope: False)
            receipt = _doctor_receipt()
        assert output == {"additionalContext": "fixture memory body"}
        assert transport.ack_attempts == []
        assert transport.credits == set()
        assert receipt["stage"] == "offered"
        assert receipt.get("reason")


def test_explain() -> None:
    _assert_ack_requires_positive_committed_rows_for_credit()
    """Confirmed output ACKs through the authority path; replay earns no second credit."""
    with tempfile.TemporaryDirectory(prefix="zmem-delivery-positive-") as scratch:
        with mock.patch.dict(
            os.environ,
            {
                "ZMEM_DATA": scratch,
                "ZMEM_STORE": str(Path(scratch) / "store.sqlite"),
                "ZMEM_HOST": "claude",
            },
        ):
            transport = FakeTransport()
            first = _event(transport, lambda envelope: True)
            first_receipt = _doctor_receipt()
            replay = _event(transport, lambda envelope: True)
            receipt = _doctor_receipt()
            path = Path(scratch) / "delivery-claude.json"
            persisted_replay = json.loads(path.read_text(encoding="utf8"))
            assert persisted_replay["stage"] == "confirmed"
            assert persisted_replay["ack_outcome"] == "duplicate"
            assert receipt["freshness"] == "fresh"
            assert isinstance(receipt["observed_at"], str)
            assert receipt["observed_at"].endswith("Z")
            with mock.patch.object(delivery_status.json, "loads", side_effect=RecursionError):
                assert delivery_status.read("claude")["stage"] == "unobserved"
            legacy = {key: value for key, value in receipt.items()
                      if key not in {"observed_at", "freshness"}}
            path.write_text(json.dumps(legacy), encoding="utf8")
            legacy_read = delivery_status.read("claude")
            assert legacy_read["stage"] == "confirmed"
            assert legacy_read["ack_outcome"] == "duplicate"
            assert legacy_read["freshness"] == "unknown"
            old_credited_duplicate = {
                **first_receipt,
                "stage": "credited",
                "reason": "authority-acknowledged",
                "ack_outcome": "duplicate",
            }
            path.write_text(json.dumps(old_credited_duplicate), encoding="utf8")
            normalized_duplicate = delivery_status.read("claude")
            assert normalized_duplicate["stage"] == "confirmed"
            assert normalized_duplicate["reason"] == "authority-outcome-unconfirmed"
            assert normalized_duplicate["ack_outcome"] == "duplicate"
            assert "credited" not in normalized_duplicate["stages"]
            stale = {**receipt, "observed_at": "2000-01-01T00:00:00Z"}
            path.write_text(json.dumps(stale), encoding="utf8")
            assert delivery_status.read("claude")["freshness"] == "stale"
            malformed_version = {**receipt, "version": True}
            path.write_text(json.dumps(malformed_version), encoding="utf8")
            assert delivery_status.read("claude")["stage"] == "unobserved"
            malformed_elapsed = {**receipt, "elapsed_ms": True}
            path.write_text(json.dumps(malformed_elapsed), encoding="utf8")
            assert delivery_status.read("claude")["stage"] == "unobserved"
            corrupted = {**receipt, "ack_outcome": "committed"}
            path.write_text(json.dumps(corrupted), encoding="utf8")
            assert _doctor_receipt()["stage"] == "unobserved"
            expired = FakeTransport(expired=True)
            _event(expired, lambda envelope: True)
            expired_receipt = _doctor_receipt()
            assert expired_receipt["stage"] == "confirmed"
            assert expired_receipt["ack_outcome"] == "expired"
            assert expired.ack_attempts == ["delivery-reservation"]
            assert expired.credits == set()
            no_reservation = FakeTransport(no_reservation=True)
            _event(no_reservation, lambda envelope: True)
            no_reservation_receipt = _doctor_receipt()
            assert no_reservation.ack_attempts == []
            assert no_reservation_receipt["stage"] == "offered"
            assert no_reservation_receipt["selected"] is True
            unavailable = FakeTransport(unavailable=True)
            _event(unavailable, lambda envelope: True)
            unavailable_receipt = _doctor_receipt()
            assert unavailable.ack_attempts == []
            assert unavailable_receipt["stage"] == "unobserved"
            assert unavailable_receipt["reason"] == "provider-unavailable"
            assert unavailable_receipt["selected"] is True
        assert first == replay == {"additionalContext": "fixture memory body"}
        assert transport.ack_attempts == [
            "delivery-reservation",
            "delivery-reservation",
        ]
        assert transport.credits == {"delivery-reservation"}
        assert receipt["version"] == 1
        assert receipt["host"] == "claude"
        assert receipt["event"] == "UserPromptSubmit"
        assert first_receipt["stage"] == "credited"
        assert first_receipt["ack_outcome"] == "committed"
        assert receipt["stage"] == "confirmed"
        assert receipt["ack_outcome"] == "duplicate"
        assert receipt["selected"] is True
        for field in ("package_version", "transport", "reason", "support", "remedy"):
            assert isinstance(receipt.get(field), str)
            assert len(receipt[field]) <= 240
        assert isinstance(receipt.get("elapsed_ms"), (int, float))
        assert 0 <= receipt["elapsed_ms"] <= 60_000
        assert set(receipt["timings_ms"]) == {"offer_ms", "callback_ms", "ack_ms"}
        assert all(0 <= elapsed <= 60_000 for elapsed in receipt["timings_ms"].values())
        encoded = json.dumps(receipt, sort_keys=True)
        assert "private prompt body" not in encoded
        assert "fixture memory body" not in encoded

    output = io.StringIO()
    recorded_after_output = []

    def read_with_observation(event, payload, *, output_callback, defer_observation):
        def persist():
            recorded_after_output.append(output.getvalue())

        defer_observation(persist)
        # No reservation, so the hook envelope is returned instead of going
        # through the ACK confirmation callback.
        return {"additionalContext": "fixture memory body"}

    with (
        io.TextIOWrapper(io.BytesIO(b"{}"), encoding="utf8") as stdin,
        mock.patch.object(sys, "stdin", stdin),
        mock.patch.object(broker, "handle_event", side_effect=read_with_observation),
        contextlib.redirect_stdout(output),
    ):
        assert broker_cli.main(["broker_cli.py", "UserPromptSubmit"]) == 0
    assert recorded_after_output == [output.getvalue()]
    assert "fixture memory body" in recorded_after_output[0]


def test_delivery_cli_validation_and_missing_support() -> None:
    """The CLI validates host selection and degrades cleanly without fleet."""
    for argv in (
        ["--delivery-host", "claude"],
        ["--delivery", "--delivery-host", ""],
        ["--delivery", "--delivery-host", "untrusted-host-value"],
    ):
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                doctor.main(argv)
            except SystemExit as exc:
                assert exc.code == 2
            else:
                raise AssertionError(f"invalid delivery CLI arguments were accepted: {argv!r}")

    stdout = io.StringIO()
    with (
        mock.patch.dict(sys.modules, {"fleet": None}),
        mock.patch.dict(os.environ, {"ZMEM_HOST": "untrusted-host-value"}),
        contextlib.redirect_stdout(stdout),
    ):
        result = doctor.main(["--delivery", "--format", "json"])
    assert result == 1
    report = json.loads(stdout.getvalue())
    assert report["stage"] == "unobserved"
    assert report["host"] == "unknown"
    assert report["reason"] == "diagnostic-unavailable"
    assert report["freshness"] == "unknown"
