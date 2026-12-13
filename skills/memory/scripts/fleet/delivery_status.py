"""Bounded, content-free observations of broker delivery."""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOSTS = frozenset({"claude", "codex", "opencode", "zcode", "deepseek", "hermes"})
REASONS = {
    "unobserved": "no-context-observed",
    "offered": "confirmation-unobserved",
    "confirmed": "authority-outcome-unconfirmed",
    "credited": "authority-acknowledged",
}
OBSERVATION_REASONS = frozenset({"empty-retrieval", "provider-unavailable"})
FRESHNESS_WINDOW = timedelta(hours=24)


def _package_version() -> str:
    try:
        path = Path(__file__).resolve().parents[4] / ".claude-plugin" / "plugin.json"
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            return "unknown"
        version = json.loads(raw).get("version")
        if isinstance(version, str) and len(version) <= 64 and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            return version
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        pass
    return "unknown"


def _host(value: str) -> str:
    value = value.strip().lower()
    return value if value in HOSTS else "zcode"


def _path(host: str, env=None) -> Path:
    import host as host_config
    if env is not None:
        explicit = env.get("ZMEM_STORE", "").strip()
        if explicit:
            return Path(explicit).expanduser().parent / ("delivery-" + _host(host) + ".json")
        for key in ("ZMEM_DATA", "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA"):
            value = env.get(key, "").strip()
            if value:
                directory = Path(value).expanduser()
                if directory.is_file():
                    raise ValueError("store data path is a file")
                return directory / ("delivery-" + _host(host) + ".json")
    return Path(host_config.resolve_store_path()).expanduser().parent / ("delivery-" + _host(host) + ".json")


def unobserved(host: str) -> dict:
    return {"version": 1, "host": _host(host), "event": "unknown", "package_version": _package_version(),
            "transport": "unknown", "stage": "unobserved", "reason": "no-observation",
            "support": "unobserved", "remedy": "Run a supported host delivery with confirmation.",
            "elapsed_ms": 0, "observed_at": None, "freshness": "unknown"}


def read(host: str, env=None) -> dict:
    result = unobserved(host)
    try:
        path = _path(host, env)
        if path.is_symlink() or not path.is_file():
            return result
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return result
            raw = stream.read(4097)
        if len(raw) > 4096:
            return result
        data = json.loads(raw.decode("utf-8"))
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1 or data.get("host") != _host(host)):
            return result
        if data.get("stage") not in {"offered", "confirmed", "credited", "unobserved"}:
            return result
        if data.get("event") not in {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolBatch", "SubagentStart", "PreCompact"}:
            return result
        if data.get("transport") != "remote" or data.get("support") != "channel-confirmation":
            return result
        valid_reasons = {REASONS[data["stage"]]}
        if data["stage"] == "unobserved":
            valid_reasons.update(OBSERVATION_REASONS)
        if data.get("reason") not in valid_reasons or data.get("remedy") != "Inspect authority acknowledgement when available.":
            return result
        if (not isinstance(data.get("package_version"), str)
                or len(data["package_version"]) > 64
                or not re.fullmatch(r"(?:unknown|[0-9]+\.[0-9]+\.[0-9]+)", data["package_version"])):
            return result
        if type(data.get("elapsed_ms")) is not int or not 0 <= data["elapsed_ms"] <= 60000:
            return result
        observed_at = data.get("observed_at")
        freshness = "unknown"
        if observed_at is not None:
            if (not isinstance(observed_at, str)
                    or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", observed_at)):
                return result
            try:
                observed_time = datetime.strptime(observed_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            except ValueError:
                return result
            age = datetime.now(timezone.utc) - observed_time
            if age >= timedelta(0):
                freshness = "fresh" if age <= FRESHNESS_WINDOW else "stale"
        if set(data) - set(result) - {"ack_outcome", "attempt_id", "stages", "selected", "timings_ms"}:
            return result
        if not isinstance(data.get("selected"), bool):
            return result
        expected_stages = ["configured", "loaded"]
        if data["selected"]:
            expected_stages.append("selected")
        if data["stage"] in {"offered", "confirmed", "credited"}:
            expected_stages.append("offered")
        if data["stage"] in {"confirmed", "credited"}:
            expected_stages.append("confirmed")
        if data["stage"] == "credited":
            expected_stages.append("credited")
        if data.get("stages") != expected_stages:
            return result
        if not isinstance(data.get("attempt_id"), str) or not re.fullmatch(r"[0-9a-f]{32}", data["attempt_id"]):
            return result
        outcome = data.get("ack_outcome")
        if data["stage"] == "credited" and outcome not in {"committed", "duplicate"}:
            return result
        if data["stage"] == "confirmed" and outcome not in {
                "duplicate", "expired", "unknown"}:
            return result
        if data["stage"] in {"offered", "unobserved"} and outcome is not None:
            return result
        timings = data.get("timings_ms")
        if not isinstance(timings, dict) or set(timings) - {"offer_ms", "callback_ms", "ack_ms"}:
            return result
        if any(type(value) is not int or not 0 <= value <= 60000 for value in timings.values()):
            return result
        # Older receipts treated every idempotent duplicate as newly credited.
        # The authority also reports duplicate when it admitted no rows, so
        # retain the outcome but expose the weaker, truthful stage on read.
        if data["stage"] == "credited" and outcome == "duplicate":
            data["stage"] = "confirmed"
            data["reason"] = REASONS["confirmed"]
            data["stages"] = [
                stage for stage in data["stages"] if stage != "credited"
            ]
        data["remedy"] = "Inspect authority acknowledgement when available."
        data["observed_at"] = observed_at
        data["freshness"] = freshness
        return data
    except (OSError, ValueError, TypeError, RecursionError):
        return result


def write(host: str, event: str, stage: str, outcome: str, elapsed_ms: int, env=None,
          observation_reason: str | None = None, selected: bool = False,
          timings: dict[str, int] | None = None) -> None:
    if event not in {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolBatch", "SubagentStart", "PreCompact"}:
        return
    data = unobserved(host)
    if stage not in REASONS:
        return
    data.update(event=event, transport="remote", stage=stage, reason=REASONS[stage], support="channel-confirmation", remedy="Inspect authority acknowledgement when available.", elapsed_ms=min(60000, max(0, int(elapsed_ms))))
    data["observed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data["freshness"] = "fresh"
    if stage == "unobserved" and observation_reason in OBSERVATION_REASONS:
        data["reason"] = observation_reason
    data["stages"] = ["configured", "loaded"]
    data["selected"] = selected
    if selected:
        data["stages"].append("selected")
    if stage in {"offered", "confirmed", "credited"}:
        data["stages"].append("offered")
    if stage in {"confirmed", "credited"}:
        data["stages"].append("confirmed")
    if stage == "credited":
        data["stages"].append("credited")
    data["attempt_id"] = uuid.uuid4().hex
    if stage in {"confirmed", "credited"}:
        data["ack_outcome"] = outcome
    data["timings_ms"] = {
        key: min(60000, max(0, value))
        for key, value in (timings or {}).items()
        if key in {"offer_ms", "callback_ms", "ack_ms"} and type(value) is int
    }
    temp = None
    try:
        path = _path(host, env)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            return
        fd, temp = tempfile.mkstemp(prefix=".delivery-", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, separators=(",", ":"))
        os.replace(temp, path)
        temp = None
    except (OSError, ValueError):
        pass
    finally:
        if temp:
            try:
                os.unlink(temp)
            except OSError:
                pass
