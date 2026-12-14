"""TCP-free AC2 fixture for the #620 remote CLI response emitter.

This invokes storelib.remote_gate._route_read directly with only its fleet
imports, hub factory, and offline provider replaced by bounded test doubles.
It captures the final UTF-8 stdout bytes after the CLI formatter, including
the newline and any legacy pending overlay. No MCP server, network, or child
process is started here.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
from typing import Any, Mapping


ROOT = Path(__file__).resolve().parents[1]
REMOTE_GATE_PATH = (
    ROOT / "skills" / "memory" / "scripts" / "storelib" / "remote_gate.py"
)
BYTE_CEILING = 4500
MULTIBYTE_MARKER = "東京"


class _OpQueue:
    def __init__(self, overlay: str):
        self.overlay = overlay
        self.render_calls: list[tuple[Any, ...]] = []
        self.flush_calls: list[tuple[Any, ...]] = []

    def render_pending(self, *args, **kwargs) -> str:
        self.render_calls.append((args, kwargs))
        return self.overlay

    def flush(self, *args, **kwargs) -> None:
        self.flush_calls.append((args, kwargs))


class _Transport:
    @staticmethod
    def resolve_deadline_s(_env: dict[str, str]) -> float:
        return 2.0


class _Hub:
    def __init__(
        self,
        result: Mapping[str, Any],
        *,
        response_mutator=None,
    ):
        self.result = dict(result)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.responses: list[dict[str, Any]] = []
        self.response_mutator = response_mutator

    def _page(self, kwargs: Mapping[str, Any]) -> dict[str, Any]:
        response = dict(self.result)
        rows = response.get("results")
        row_cap = kwargs.get("max_total_rows")
        if isinstance(rows, list) and type(row_cap) is int:
            cursor = kwargs.get("cursor")
            if cursor is None:
                offset = 0
            elif cursor == "opaque-cursor":
                offset = 1
            elif isinstance(cursor, str) and cursor.startswith("offset:"):
                offset = int(cursor.removeprefix("offset:"))
            else:
                raise AssertionError(f"unexpected fixture cursor: {cursor!r}")
            assert 0 <= offset <= len(rows)
            selected = rows[offset:offset + row_cap]
            omitted = len(rows) - offset - len(selected)
            response["results"] = selected
            response["omitted_count"] = omitted
            response["next_cursor"] = (
                f"offset:{offset + len(selected)}" if omitted else None
            )
        if kwargs.get("ids_only"):
            response["results"] = [
                {"id": row["id"], "evidence_available": True}
                for row in response.get("results", [])
            ]
        if self.response_mutator is not None:
            self.response_mutator(len(self.responses), response)
        self.responses.append(response)
        return response

    def list_memories(self, **kwargs) -> dict[str, Any]:
        self.calls.append(("list_memories", dict(kwargs)))
        return self._page(kwargs)

    def recall(self, query: str, **kwargs) -> dict[str, Any]:
        self.calls.append(("recall", {"query": query, **kwargs}))
        return self._page(kwargs)


def _load_remote_gate():
    """Load the pure remote gate by path without importing storelib state."""
    spec = importlib.util.spec_from_file_location(
        "zmem_product_budget_remote_gate", REMOTE_GATE_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _CappedBuffer(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > 64 * 1024:
            raise AssertionError("remote emitter exceeded the fixture output ceiling")
        return super().write(data)


def _capture_stdout_bytes(call) -> tuple[int, bytes, bytes]:
    """Capture Python's UTF-8 stdout/stderr text layer as platform bytes."""
    stdout_buffer = _CappedBuffer()
    stderr_buffer = _CappedBuffer()
    stdout = io.TextIOWrapper(
        stdout_buffer, encoding="utf-8", errors="strict", newline=None,
        write_through=True,
    )
    stderr = io.TextIOWrapper(
        stderr_buffer, encoding="utf-8", errors="replace", newline=None,
        write_through=True,
    )
    exit_code = 0
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            call()
        except SystemExit as exc:
            exit_code = int(exc.code or 0)
        finally:
            stdout.flush()
            stderr.flush()
    return exit_code, stdout_buffer.getvalue(), stderr_buffer.getvalue()


def _read_args(
    *,
    cmd: str = "list",
    query: str | None = None,
    max_response_bytes: int | None = None,
    max_total_rows: int | None = None,
    max_render_tokens: int | None = None,
    ids_only: bool = False,
    cursor: str | None = None,
) -> argparse.Namespace:
    values: dict[str, Any] = {
        "cmd": cmd,
        "namespace": "project:budget-remote",
        "limit": 4,
        "include_superseded": False,
    }
    if query is not None:
        values["query"] = query
    if max_response_bytes is not None:
        values["max_response_bytes"] = max_response_bytes
    if max_total_rows is not None:
        values["max_total_rows"] = max_total_rows
    if max_render_tokens is not None:
        values["max_render_tokens"] = max_render_tokens
    if ids_only:
        values["ids_only"] = True
    if cursor is not None:
        values["cursor"] = cursor
    return argparse.Namespace(**values)


def _install_doubles(
    gate: Any,
    *,
    hub: _Hub,
    overlay: str,
    offline_result: Mapping[str, Any] | None = None,
):
    queue = _OpQueue(overlay)
    transport = _Transport()
    offline_calls: list[tuple[Any, ...]] = []

    def offline(cmd, args):
        offline_calls.append((cmd, args))
        if offline_result is None:
            return None
        return dict(offline_result)

    originals = (
        gate._import_fleet,
        gate._hub,
        gate._offline_read,
    )
    gate._import_fleet = lambda: (queue, transport)
    gate._hub = lambda _transport: hub
    gate._offline_read = offline

    def restore():
        gate._import_fleet, gate._hub, gate._offline_read = originals

    return queue, offline_calls, restore


def assert_remote_cli_emitter_cases(gate: Any | None = None) -> None:
    """Pin opt-in remote formatting, no offline/overlay leakage, and legacy default.

    The opt-in dummy is a valid projected application envelope. Its response
    is deliberately larger than BYTE_CEILING and contains multibyte previews,
    so passing requires the actual remote final emitter to apply its requested
    total-row/render/byte bounds after the hub response arrives. The test also
    pins every option forwarded to the fake hub.

    Bounded mode does not use the offline snapshot: if its requested operation
    cannot be served, it must emit a bounded, explicitly unsupported refusal.
    A pending queue overlay may not be appended as plain text or inserted into
    results as though it were live evidence. The no-option control preserves
    today's JSON-plus-overlay output exactly.
    """
    gate = gate or _load_remote_gate()
    marker = MULTIBYTE_MARKER
    pending = "[PENDING] queue-only marker; never a live memory"

    rows = [
        {
            "id": f"row-{index}",
            "namespace": "project:budget-remote",
            "type": "fact",
            "preview": f"{marker} evidence row {index}: " + ("x" * 120),
            # This retained provenance is part of the application payload but
            # not token text. Removing one row must make the first page fit.
            "provenance": "p" * 900,
        }
        for index in range(4)
    ]
    initial_page = {
        "results": rows[1:3],
        "revision": "revision-remote-1",
        "omitted_count": 1,
        "next_cursor": "offset:3",
        "provenance": "",
    }
    initial_page_bytes = len((
        json.dumps(initial_page, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8"))
    assert initial_page_bytes < 5000
    projected = {
        "results": rows,
        "revision": "revision-remote-1",
        "omitted_count": 0,
        "next_cursor": None,
        "provenance": "p" * (5000 - initial_page_bytes),
    }
    hub = _Hub(projected)
    queue, offline_calls, restore = _install_doubles(
        gate, hub=hub, overlay="",
        offline_result={
            "results": [{"id": "offline-substitute", "preview": marker}],
            "revision": "offline-revision",
            "omitted_count": 0,
        },
    )
    old_remote_url = os.environ.get("ZMEM_REMOTE_URL")
    os.environ["ZMEM_REMOTE_URL"] = "http://test-double.invalid/mcp"
    try:
        args = _read_args(
            cmd="recall",
            query="preserved focus query",
            max_response_bytes=BYTE_CEILING,
            max_total_rows=2,
            max_render_tokens=512,
            cursor="opaque-cursor",
        )
        code, stdout, stderr = _capture_stdout_bytes(
            lambda: gate._route_read("recall", args)
        )
        assert code == 0, (
            "reachable bounded remote read should use final emitter: "
            + stderr.decode("utf-8", errors="replace")
        )
        assert len(stdout) <= BYTE_CEILING, (
            f"complete bounded remote stdout was {len(stdout)} bytes, "
            f"ceiling={BYTE_CEILING}"
        )
        assert stdout.endswith(b"\n")
        assert marker.encode("utf-8") in stdout
        assert pending.encode("utf-8") not in stdout, (
            "bounded mode must not append the queue overlay as live output"
        )
        doc = json.loads(stdout.decode("utf-8"))
        assert isinstance(doc, dict)
        assert doc.get("revision") == "revision-remote-1"
        assert [row["id"] for row in doc.get("results", [])] == ["row-1"]
        assert doc.get("omitted_count") == 2
        assert doc.get("next_cursor") == "offset:2"
        assert sum(len(row.get("preview", ""))
                   for row in doc.get("results", [])) // 4 <= 512
        assert all(pending not in row.get("preview", "")
                   for row in doc.get("results", []))
        assert len(hub.calls) == 2
        assert len(hub.responses) == 2
        initial, retry = hub.responses
        def serialize(value: Mapping[str, Any]) -> bytes:
            return (json.dumps(
                value, ensure_ascii=False, separators=(",", ":")
            ) + "\n").encode("utf-8")

        assert len(serialize(initial)) == 5000
        assert len(serialize(initial)) > BYTE_CEILING
        assert len(initial["results"]) == 2
        rendered = "\n".join(
            "\n".join(
                row[key] for key in ("content", "preview", "source_ref")
                if isinstance(row.get(key), str) and row[key]
            )
            for row in initial["results"]
        )
        assert len(rendered) // 4 <= 512
        assert initial["revision"] == retry["revision"] == "revision-remote-1"
        assert initial["next_cursor"] == "offset:3" and initial["omitted_count"] == 1
        assert retry["results"] == initial["results"][:1]
        assert len(retry["results"]) == 1
        assert retry["omitted_count"] == initial["omitted_count"] + 1
        from product_budget_wire_cases import assert_remote_final_budget
        assert_remote_final_budget(
            stdout, byte_ceiling=BYTE_CEILING, expected_payload=retry,
        )
        assert [row["max_total_rows"] for _, row in hub.calls] == [2, 1]
        for method, forwarded in hub.calls:
            assert method == "recall"
            assert forwarded.get("query") == "preserved focus query"
            assert forwarded.get("namespace") == "project:budget-remote"
            assert forwarded.get("limit") == 4
            assert forwarded.get("max_response_bytes") == BYTE_CEILING
            assert forwarded.get("max_render_tokens") == 512
            assert not forwarded.get("ids_only", False)
            assert forwarded.get("cursor") == "opaque-cursor"
        assert offline_calls == [], "bounded reachable read must not use offline data"
        assert queue.render_calls, "remote read must inspect pending overlay state"

        # Malformed hub revisions fail closed before emitting any page.
        def malformed_revision(index, response):
            if index == 0:
                response["revision"] = None

        malformed_hub = _Hub(projected, response_mutator=malformed_revision)
        _, malformed_offline, restore_malformed = _install_doubles(
            gate, hub=malformed_hub, overlay="",
        )
        try:
            malformed_code, malformed_out, malformed_err = _capture_stdout_bytes(
                lambda: gate._route_read("recall", args)
            )
            malformed_doc = json.loads(malformed_out.decode("utf-8"))
            assert malformed_code != 0
            assert malformed_doc.get("code") == "bounded_page_unsupported"
            assert len(malformed_hub.calls) == 1
            assert malformed_offline == []
            assert len(malformed_out) + len(malformed_err) <= BYTE_CEILING
        finally:
            restore_malformed()

        # A revision change during the one-step thin-page retry is stale, not
        # authority to combine rows from different hub snapshots.
        def changed_revision(index, response):
            if index == 1:
                response["revision"] = "revision-remote-2"

        changed_hub = _Hub(projected, response_mutator=changed_revision)
        _, changed_offline, restore_changed = _install_doubles(
            gate, hub=changed_hub, overlay="",
        )
        try:
            changed_code, changed_out, changed_err = _capture_stdout_bytes(
                lambda: gate._route_read("recall", args)
            )
            changed_doc = json.loads(changed_out.decode("utf-8"))
            assert changed_code != 0
            assert changed_doc.get("code") == "stale_cursor"
            assert changed_doc.get("action") == "restart"
            assert [row["max_total_rows"] for _, row in changed_hub.calls] == [2, 1]
            assert changed_offline == []
            assert len(changed_out) + len(changed_err) <= BYTE_CEILING
        finally:
            restore_changed()

        _, overlay_calls, restore_pending = _install_doubles(gate, hub=_Hub(projected), overlay=pending)
        try:
            pending_code, pending_out, pending_err = _capture_stdout_bytes(
                lambda: gate._route_read("list", args)
            )
            assert pending_code != 0
            assert len(pending_out) + len(pending_err) <= BYTE_CEILING
            pending_error = (pending_out + pending_err).decode("utf-8", errors="replace").lower()
            assert "overlay" in pending_error and "unsupported" in pending_error
            assert pending not in pending_error
            assert not overlay_calls
        finally:
            restore_pending()

        # Reachability failure with a bounded request: the offline provider
        # returns a plausible legacy snapshot, but bounded mode must refuse
        # explicitly instead of substituting it for the requested live result.
        offline_hub = _Hub({"ok": False, "reason": "hub-unreachable"})
        q2, offline2, restore2 = _install_doubles(
            gate, hub=offline_hub, overlay="",
            offline_result={
                "results": [{"id": "offline-substitute", "preview": marker}],
                "revision": "offline-revision",
                "omitted_count": 0,
            },
        )
        fail_code, fail_out, fail_err = _capture_stdout_bytes(
            lambda: gate._route_read(
                "list",
                _read_args(
                    max_response_bytes=BYTE_CEILING,
                    max_total_rows=3,
                    max_render_tokens=512,
                    ids_only=False,
                    cursor="opaque-cursor",
                ),
            )
        )
        assert offline2 == [], "bounded mode must not consult offline snapshot"
        assert len(fail_out) + len(fail_err) <= BYTE_CEILING
        assert fail_code == 2
        assert not fail_err
        assert json.loads(fail_out) == {
            "error": "bounded_page_unavailable",
            "code": "bounded_page_unavailable",
            "action": "retry",
        }

        for hub_reply, expected_code, expected_action in (
            ({"ok": False, "reason": "bounded-page-unsupported"},
             "bounded_page_unsupported", "use_a_supported_hub"),
            ({"code": "deadline_exceeded", "error": "deadline_exceeded"},
             "deadline_exceeded", "retry"),
            ({"error": "deadline_exceeded", "deadline_exceeded": True},
             "deadline_exceeded", "retry"),
            ({"error": "protocol_incompatible", "client_protocol": -1},
             "protocol_incompatible", "use_a_supported_hub"),
        ):
            _, offline_calls, undo = _install_doubles(
                gate, hub=_Hub(hub_reply), overlay="",
            )
            try:
                code, out, err = _capture_stdout_bytes(
                    lambda: gate._route_read("list", args)
                )
                assert code == 2 and not err
                assert json.loads(out) == {
                    "error": expected_code, "code": expected_code,
                    "action": expected_action,
                }
                assert not offline_calls
            finally:
                undo()

        # Default remote calls retain today's full legacy formatter, including
        # its separately printed pending overlay.
        legacy_payload = {
            "namespace": "project:budget-remote",
            "count": 1,
            "memories": [{
                "id": "legacy-row",
                "namespace": "project:budget-remote",
                "type": "fact",
                "preview": "legacy result",
            }],
        }
        legacy_hub = _Hub(legacy_payload)
        q3, _offline3, restore3 = _install_doubles(
            gate, hub=legacy_hub, overlay=pending,
        )
        default_args = _read_args()
        legacy_code, legacy_stdout, legacy_stderr = _capture_stdout_bytes(
            lambda: gate._route_read("list", default_args)
        )
        assert legacy_code == 0, legacy_stderr.decode("utf-8", errors="replace")
        expected_legacy = (
            json.dumps(legacy_payload, indent=2) + "\n" + pending + "\n"
        ).encode("utf-8")
        assert legacy_stdout.replace(b"\r\n", b"\n") == expected_legacy

        restore3()
        restore2()
    finally:
        restore()
        if old_remote_url is None:
            os.environ.pop("ZMEM_REMOTE_URL", None)
        else:
            os.environ["ZMEM_REMOTE_URL"] = old_remote_url
