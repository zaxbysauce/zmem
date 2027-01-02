#!/usr/bin/env python
"""Read-only install diagnostics for ZMem.

This command is deliberately side-effect free:
  - never writes the store or its parent directory
  - never edits host config
  - opens sqlite databases read-only when it inspects them

Usage:
  python doctor.py [--project PATH] [--repo-root PATH] [--format human|json|both]
  python doctor.py --cleanup-training-staging --training-output DIR \
    --confirm-no-training-export
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import shutil
import re
import sqlite3
import stat as _stat
import subprocess
import sys
import time
from functools import cmp_to_key
from pathlib import Path

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - exercised on older Pythons
    _tomllib = None

try:
    import host
except ImportError:
    sys.path.insert(0, os.path.dirname(__file__))
    import host  # type: ignore

# Issue #107: served-code drift detection (content-hash manifest). drift.py is
# stdlib-only and side-effect-free at import (no store access). Both import
# attempts are guarded: a partially refreshed served tree can carry this
# doctor.py without drift.py — doctor must still produce its report (the
# served-drift check degrades to skip), never crash.
try:
    import drift
except ImportError:
    try:
        sys.path.insert(0, os.path.dirname(__file__))
        import drift  # type: ignore
    except ImportError:
        drift = None  # type: ignore


# Single source of truth: import the schema version from schema_meta (the same
# module store.py uses) so doctor and store can never disagree. A stale local
# copy here once made every healthy v7 store FAIL doctor's schema gate (#36 M11).
try:
    from schema_meta import (
        is_valid_namespace,
        SUPPORTED_SCHEMA_VERSION as CURRENT_SCHEMA_VERSION,
        FORWARD_COMPAT_SCHEMA_VERSION as COMPAT_CEILING,
    )
except ImportError:
    sys.path.insert(0, os.path.dirname(__file__))
    from schema_meta import (  # type: ignore
        is_valid_namespace,
        SUPPORTED_SCHEMA_VERSION as CURRENT_SCHEMA_VERSION,
        FORWARD_COMPAT_SCHEMA_VERSION as COMPAT_CEILING,
    )

# The rules for the principal map. The hub and the write engine use the same
# file. Without it (a partial or damaged tree) doctor still reports, and the map
# checks fail: an unchecked map must never read as valid.
_FLEET_MAP_UNCHECKED = (
    "cannot be checked: the shared map validator fleet/principal_map.py is "
    "missing or damaged in this install. The hub checks the map with its own "
    "rules, but the write engine of this install refuses every write of a "
    "mapped principal. Restore the file.")
try:
    from fleet.principal_map import (
        ALLOWED_FIELDS as _FLEET_PRINCIPAL_ALLOWED_FIELDS,
        REQUIRED_FIELDS as _FLEET_PRINCIPAL_REQUIRED_FIELDS,
        MAX_PRINCIPALS as _FLEET_MAX_PRINCIPALS,
        MAX_NAMESPACES as _FLEET_MAX_NAMESPACES,
        MAX_NS_UTF8_BYTES as _FLEET_MAX_NS_UTF8_BYTES,
        MAX_NS_TOTAL_UTF8_BYTES as _FLEET_MAX_NS_TOTAL_UTF8_BYTES,
        PRINCIPAL_ID_RE as _FLEET_PRINCIPAL_ID_RE,
        MAX_PRINCIPAL_ID_CHARS as _FLEET_MAX_PRINCIPAL_ID_CHARS,
        MAX_TAG_VALUE_CHARS as _FLEET_MAX_TAG_VALUE_CHARS,
        ALLOWED_CAPABILITIES as _FLEET_ALLOWED_CAPABILITIES,
        MAX_TOKEN_UTF8_BYTES as _FLEET_MAX_TOKEN_UTF8_BYTES,
        principal_map_problems as _fleet_principal_map_problems,
    )
except Exception:  # noqa: BLE001 - a damaged file must not stop doctor
    _fleet_principal_map_problems = None  # type: ignore[assignment]


def _fleet_map_check_failed(exc: Exception) -> str:
    """Only the class name: the text of the exception can quote the map."""
    return ("cannot be checked: the shared map validator "
            f"fleet/principal_map.py failed ({type(exc).__name__}). The hub "
            "and the write engine of this install refuse the map. Restore the "
            "file.")


try:
    import host_registry
except ImportError:
    # host_registry.py lives in the checkout's scripts/ directory (issue
    # #184), not beside doctor.py. Degrade to skip — doctor must always
    # produce its report, never crash on a partial deployment tree.
    try:
        _repo_scripts = Path(__file__).resolve().parents[3] / "scripts"
        sys.path.insert(0, str(_repo_scripts))
        import host_registry  # type: ignore
    except ImportError:
        host_registry = None  # type: ignore


# Issue #185: host install-skew / native-memory / orphan-store surface.
ZMEM_PLUGIN_NAME = "zmem"
ORPHAN_STORE_FILENAME = "store.sqlite"
# `--expiring` without a value: rows due in 7 days, plus rows that expired in
# the last 30 days (issue #721).
EXPIRING_DEFAULT = "due-and-recent"
ORPHAN_STORE_ENV_VARS = ("ZCODE_PLUGIN_DATA", "CLAUDE_PLUGIN_DATA")
# Hook events Codex must approve before they can run in a session or before
# a tool call: the pair the Codex manifest registers for pre-session/pre-tool
# execution (SessionStart, PreToolUse). Comparing only this subset keeps the
# trust verdict stable as the manifest registers more post-approval events.
CODEX_PRE_APPROVAL_EVENTS = frozenset({"session_start", "pre_tool_use"})

STATUS_ORDER = {"fail": 3, "warn": 2, "pass": 1, "skip": 0}
WINDOWS_BASH_CANDIDATES = (
    Path(r"C:\Program Files\Git\usr\bin\bash.exe"),
    Path(r"C:\Program Files\Git\bin\bash.exe"),
    Path.home() / "AppData" / "Local" / "Programs" / "Git" / "usr" / "bin" / "bash.exe",
    Path.home() / "AppData" / "Local" / "Programs" / "Git" / "bin" / "bash.exe",
    Path(r"C:\Program Files (x86)\Git\usr\bin\bash.exe"),
    Path(r"C:\Program Files (x86)\Git\bin\bash.exe"),
)


def _prefix() -> str:
    """Shell-quoted interpreter + absolute store.py path for operator
    command hints (issue #259 surfacing rule). Lazy import: the storelib
    package path is only guaranteed after doctor's own sys.path setup."""
    from storelib.opcmds import command_prefix
    return command_prefix()


def _norm_path(path: str | Path) -> str:
    return str(Path(os.path.abspath(str(path)))).replace("/", "\\").lower()


def _bool_env(name: str) -> bool:
    value = os.environ.get(name, "")
    return value.strip().lower() not in ("", "0", "false", "no", "off")


def _display_path(value: str | Path | None) -> str | None:
    if value is None:
        return None
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    return text[:220] + "..." if len(text) > 220 else text


def _check(check_id: str, status: str, summary: str, **details) -> dict:
    return {
        "id": check_id,
        "status": status,
        "summary": summary,
        "details": details,
    }


def _run_version(argv: list[str], timeout: int = 5) -> tuple[bool, str]:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        return False, str(exc)
    output = (result.stdout or result.stderr or "").strip()
    return result.returncode == 0, output[:220]


def _load_json(path: Path) -> tuple[dict | None, str | None]:
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None, "missing"
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return data if isinstance(data, dict) else None, None


def _parse_scalar(raw: str):
    value = raw.strip()
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        return value[1:-1]
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return value


def _load_toml_fallback(text: str) -> dict:
    data: dict = {}
    current: dict = data

    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            current = data
            parts: list[str] = []
            buf = []
            in_quote = False
            for ch in section:
                if ch == "'":
                    in_quote = not in_quote
                if ch == "." and not in_quote:
                    parts.append("".join(buf))
                    buf = []
                    continue
                buf.append(ch)
            if buf:
                parts.append("".join(buf))
            for part in parts:
                key = part.strip()
                if key.startswith("'") and key.endswith("'") and len(key) >= 2:
                    key = key[1:-1]
                current = current.setdefault(key, {})
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        current[key.strip()] = _parse_scalar(value)
    return data


def _load_toml(path: Path) -> tuple[dict | None, str | None]:
    """(config, error). A missing file is (None, None). A file that cannot be
    read or parsed is (None, error). Without tomllib, only read errors show."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
        data = (_load_toml_fallback(text) if _tomllib is None
                else _tomllib.loads(text))
        # A check would read a non-table here as "nothing is set" and pass.
        for name in ("features", "memories", "plugins"):
            if not isinstance(data.get(name, {}), dict):
                return None, f"{name} is not a table"
        return data, None
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _codex_home(home: Path) -> Path:
    """The home that Codex uses: ``CODEX_HOME`` when set and non-empty, else
    ``~/.codex``. Like Codex, this does not expand ``~`` in the variable."""
    value = os.environ.get("CODEX_HOME")
    return Path(value).absolute() if value else home / ".codex"


def _candidate_store_sources(repo_root: Path) -> tuple[list[dict], str | None]:
    candidates: list[dict] = []

    def add(source: str, raw: str | None, path: Path | None, active: bool) -> None:
        if raw is None or path is None:
            return
        candidates.append(
            {
                "source": source,
                "raw": _display_path(raw),
                "path": _display_path(path),
                "active": active,
            }
        )

    env_store = os.environ.get("ZMEM_STORE")
    env_data = os.environ.get("ZMEM_DATA")
    claude_plugin_data = os.environ.get("CLAUDE_PLUGIN_DATA")
    zcode_plugin_data = os.environ.get("ZCODE_PLUGIN_DATA")
    claude_store_dir = os.environ.get("CLAUDE_PLUGIN_OPTION_STOREDIRECTORY")

    add(
        "ZMEM_STORE",
        env_store,
        Path(env_store).expanduser() if env_store else None,
        bool(env_store),
    )
    add(
        "ZMEM_DATA",
        env_data,
        Path(env_data).expanduser() / "store.sqlite" if env_data else None,
        bool(env_data),
    )
    add(
        "CLAUDE_PLUGIN_DATA",
        claude_plugin_data,
        Path(claude_plugin_data).expanduser() / "store.sqlite"
        if claude_plugin_data
        else None,
        bool(claude_plugin_data),
    )
    add(
        "ZCODE_PLUGIN_DATA",
        zcode_plugin_data,
        Path(zcode_plugin_data).expanduser() / "store.sqlite"
        if zcode_plugin_data
        else None,
        bool(zcode_plugin_data),
    )
    add(
        "CLAUDE_PLUGIN_OPTION_STOREDIRECTORY",
        claude_store_dir,
        Path(claude_store_dir).expanduser() / "store.sqlite"
        if claude_store_dir
        else None,
        bool(claude_store_dir),
    )

    manifest_default = None
    manifest_path = repo_root / ".claude-plugin" / "plugin.json"
    plugin_json, plugin_err = _load_json(manifest_path)
    if plugin_json and isinstance(plugin_json.get("userConfig"), dict):
        store_cfg = plugin_json["userConfig"].get("storeDirectory")
        if isinstance(store_cfg, dict):
            manifest_default = store_cfg.get("default")
    if isinstance(manifest_default, str) and manifest_default.strip():
        add(
            ".claude-plugin/plugin.json default",
            manifest_default,
            Path(manifest_default).expanduser() / "store.sqlite",
            False,
        )
    elif plugin_err and plugin_err != "missing":
        candidates.append(
            {
                "source": ".claude-plugin/plugin.json",
                "raw": None,
                "path": None,
                "active": False,
                "error": plugin_err,
            }
        )
    return candidates, manifest_default


def _check_store_resolution(repo_root: Path, resolved_store: Path) -> dict:
    candidates, _ = _candidate_store_sources(repo_root)
    active = [c for c in candidates if c.get("active")]
    distinct_active = {
        c["path"] for c in active if isinstance(c.get("path"), str) and c.get("path")
    }
    resolved_text = _display_path(resolved_store)

    split_brain = len(distinct_active) > 1
    fallback_divergence = any(
        c.get("source") in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")
        and c.get("path")
        and c.get("path") != resolved_text
        for c in active
    )

    if split_brain:
        status = "fail"
        summary = (
            "Multiple active store path sources disagree; this is a split-brain risk."
        )
    elif fallback_divergence:
        status = "warn"
        summary = "Resolved store path is stable, but host-specific fallback paths still diverge."
    else:
        status = "pass"
        summary = f"Resolved store path: {resolved_text}"

    return _check(
        "store-resolution",
        status,
        summary,
        resolved_store=resolved_text,
        candidates=candidates,
    )


def _check_local_path(resolved_store: Path) -> dict:
    try:
        host.assert_local_fs(resolved_store)
    except Exception as exc:
        return _check(
            "store-location-safety",
            "fail",
            str(exc),
            resolved_store=_display_path(resolved_store),
        )
    return _check(
        "store-location-safety",
        "pass",
        "Resolved store path is local and not under a OneDrive/UNC location.",
        resolved_store=_display_path(resolved_store),
    )


PYTHON_FLOOR = (3, 11)


def _check_python() -> dict:
    version = sys.version.split()[0]
    if sys.version_info < PYTHON_FLOOR:
        return _check(
            "python",
            "warn",
            f"Python {version} is below the supported floor; zmem is tested on "
            f"Python {PYTHON_FLOOR[0]}.{PYTHON_FLOOR[1]}+ (CI and the Hermes lane "
            "both run 3.11).",
            version=version,
            interpreter=sys.executable,
        )
    return _check(
        "python",
        "pass",
        f"Python {version}",
        version=version,
        interpreter=sys.executable,
    )


def _check_training_dependency() -> dict:
    """Report whether the optional issue #135 export dependency is installed.

    Training capture remains usable without PyArrow, so this is a warning-only
    check. Keep the remediation executable and tied to the requirements file
    shipped beside doctor.py; installed plugin caches therefore get the same
    guidance as a source checkout.
    """
    requirements = Path(__file__).with_name("requirements-training.txt")
    install_command = (
        f'"{sys.executable}" -m pip install --disable-pip-version-check '
        f'-r "{requirements}"'
    )
    if not requirements.is_file():
        return _check(
            "training-dependency",
            "warn",
            "Training requirements file is missing; export-training cannot be "
            "installed from this plugin tree.",
            package="pyarrow",
            requirements_file=str(requirements),
            install_command=install_command,
        )
    try:
        available = importlib.util.find_spec("pyarrow") is not None
    except Exception as exc:
        return _check(
            "training-dependency",
            "warn",
            "PyArrow availability could not be determined for export-training.",
            package="pyarrow",
            requirements_file=str(requirements),
            install_command=install_command,
            error=f"{type(exc).__name__}: {exc}",
        )
    if not available:
        return _check(
            "training-dependency",
            "warn",
            "PyArrow is unavailable for export-training; install it with "
            f"{install_command}.",
            package="pyarrow",
            requirements_file=str(requirements),
            install_command=install_command,
        )
    return _check(
        "training-dependency",
        "pass",
        "PyArrow is available for export-training.",
        package="pyarrow",
        requirements_file=str(requirements),
        install_command=install_command,
    )


def _check_training_capture_health(store_path: Path) -> dict:
    """Audit the local issue #135 side tables without opening a writer.

    Capture rows are intentionally local-only, but a damaged or partially
    refreshed store must be visible before an operator exports training data.
    The check reports counts only, including final records past the fixed
    retention window. It never installs tables, purges rows, or repairs
    associations.
    """
    conn = _open_store_ro(store_path)
    if conn is None:
        return _check(
            "training-capture",
            "skip",
            "Store is unavailable; training capture health was skipped.",
        )
    conn.row_factory = sqlite3.Row
    required = {
        "training_capture",
        "training_delivery_snapshot",
        "training_capture_completion",
        "training_capture_review",
        "training_export_snapshot_binding",
        "training_capture_observation",
        "training_capture_correlation",
        "training_capture_closed_session",
    }
    try:
        placeholders = ", ".join("?" for _ in required)
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            f"AND name IN ({placeholders})",
            tuple(sorted(required)),
        ).fetchall()
        present = {str(row[0]) for row in rows}
        missing = sorted(required - present)
        if missing:
            return _check(
                "training-capture",
                "warn",
                "Training capture tables are incomplete; run a writable zmem "
                "command to install the additive local tables.",
                missing_tables=missing,
            )

        counts: dict[str, int] = {}

        def count(name: str, sql: str) -> None:
            row = conn.execute(sql).fetchone()
            counts[name] = int(row[0]) if row else 0

        count(
            "illegal_state",
            "SELECT count(*) FROM training_capture WHERE state IS NULL OR state NOT IN "
            "('partial', 'emitted_to_host', 'acknowledged', 'completed')",
        )
        count(
            "missing_redaction_metadata",
            "SELECT count(*) FROM training_capture WHERE "
            "redaction_status IS NULL "
            "OR redaction_status NOT IN ('redacted', 'metadata_only') "
            "OR (redaction_status='redacted' AND "
            "(redaction_policy_version IS NULL "
            "OR trim(redaction_policy_version) = ''))",
        )
        count(
            "orphan_snapshots",
            "SELECT count(*) FROM training_delivery_snapshot s "
            "LEFT JOIN training_capture c ON c.capture_id=s.capture_id "
            "WHERE c.capture_id IS NULL",
        )
        count(
            "orphan_completions",
            "SELECT count(*) FROM training_capture_completion x "
            "LEFT JOIN training_capture c ON c.capture_id=x.capture_id "
            "WHERE c.capture_id IS NULL",
        )
        count(
            "orphan_observations",
            "SELECT count(*) FROM training_capture_observation o "
            "LEFT JOIN training_capture c ON c.capture_id=o.capture_id "
            "WHERE c.capture_id IS NULL",
        )
        count(
            "illegal_state_transition",
            "SELECT count(*) FROM training_capture c WHERE "
            "c.state IS NULL OR (c.state IN ('emitted_to_host', 'acknowledged', 'completed') "
            "AND NOT EXISTS (SELECT 1 FROM training_delivery_snapshot s "
            "WHERE s.capture_id=c.capture_id)) "
            "OR (c.state IN ('acknowledged', 'completed') "
            "AND c.acknowledged_at IS NULL) "
            "OR (c.state='completed' AND NOT EXISTS (SELECT 1 "
            "FROM training_capture_completion x WHERE x.capture_id=c.capture_id)) "
            "OR (c.state<>'completed' AND EXISTS (SELECT 1 "
            "FROM training_capture_completion x WHERE x.capture_id=c.capture_id))",
        )
        count(
            "revoked_records",
            "SELECT count(*) FROM training_capture WHERE revoked_at IS NOT NULL",
        )
        count(
            "expired_retention",
            "SELECT count(*) FROM training_capture WHERE "
            "datetime(COALESCE(finalized_at, updated_at), '+30 days') "
            "<= datetime('now')",
        )

        # The completion payload is a cache of the authoritative
        # memory_evidence rows. Compare it with the store-owned association so
        # a hand-edited or interrupted completion cannot go unnoticed.
        association_mismatch = 0
        try:
            completions = conn.execute(
                "SELECT capture_id, evidence_id, associated_memory_ids_json "
                "FROM training_capture_completion"
            ).fetchall()
            for completion in completions:
                try:
                    supplied = json.loads(completion["associated_memory_ids_json"])
                    if not isinstance(supplied, list):
                        raise ValueError("associated_memory_ids_json must be a list")
                    supplied_ids = sorted({str(value) for value in supplied})
                except (TypeError, ValueError):
                    association_mismatch += 1
                    continue
                actual_rows = conn.execute(
                    "SELECT memory_id FROM memory_evidence WHERE evidence_id=?",
                    (completion["evidence_id"],),
                ).fetchall()
                actual_ids = sorted({str(row[0]) for row in actual_rows})
                if supplied_ids != actual_ids:
                    association_mismatch += 1
        except sqlite3.Error:
            # Older or damaged stores may not have evidence tables yet; the
            # schema check reports that condition separately.
            association_mismatch = 0
        counts["source_memory_mismatch"] = association_mismatch
    except sqlite3.Error as exc:
        return _check(
            "training-capture",
            "warn",
            "Training capture tables could not be audited read-only.",
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        conn.close()

    revoked_records = counts.get("revoked_records", 0)
    expired_retention = counts.get("expired_retention", 0)
    # Revocation and expiry are normal governed maintenance states. Keep their
    # counts visible, but do not classify them as integrity corruption.
    problems = {
        name: value
        for name, value in counts.items()
        if value and name not in {"revoked_records", "expired_retention"}
    }
    retention = {"expired_retention": expired_retention}
    if problems:
        labels = ", ".join(f"{name}={value}" for name, value in sorted(problems.items()))
        retention_note = (
            f" {expired_retention} capture record(s), including inactive partials, "
            "exceeded the 30-day local retention window."
            if expired_retention
            else ""
        )
        return _check(
            "training-capture",
            "warn",
            f"Training capture integrity needs review ({labels}).{retention_note}",
            issues=problems,
            retention=retention,
            classification=(
                "integrity_and_retention" if expired_retention else "integrity"
            ),
            revoked_records=revoked_records,
        )
    revoked_note = (
        f" {revoked_records} revoked record(s) remain excluded from export."
        if revoked_records
        else ""
    )
    if expired_retention:
        return _check(
            "training-capture",
            "warn",
            f"Training capture retention maintenance needed: {expired_retention} "
            "capture record(s), including inactive partials, exceeded the 30-day "
            "local retention window. Tables and local associations are consistent."
            + revoked_note,
            issues={},
            retention=retention,
            classification="retention_maintenance",
            revoked_records=revoked_records,
        )
    return _check(
        "training-capture",
        "pass",
        "Training capture tables and local associations are consistent."
        + revoked_note,
        issues={},
        retention=retention,
        classification="healthy",
        revoked_records=revoked_records,
    )


def _training_output_path(training_output: str | Path) -> Path:
    output = Path(training_output).expanduser()
    if not output.is_absolute():
        output = Path.cwd() / output
    return Path(os.path.abspath(str(output))).resolve()


def _training_staging_parent(
    project: Path, training_output: str | Path | None = None
) -> Path:
    """Resolve the direct parent in which export-training stages output."""
    if training_output is None:
        return project
    return _training_output_path(training_output).parent


def _is_link_like(path: Path) -> bool:
    """Reject symlinks and Windows reparse points for cleanup targets."""
    try:
        if path.is_symlink():
            return True
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attributes & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _training_staging_candidates(parent: Path) -> list[Path]:
    """List only direct, non-symlink staging-directory children."""
    if not parent.is_dir() or _is_link_like(parent):
        return []
    return sorted(
        path
        for path in parent.iterdir()
        if path.name.startswith(".training-staging-")
        and path.is_dir()
        and not _is_link_like(path)
    )


def _check_training_staging(
    project: Path, training_output: str | Path | None = None
) -> dict:
    """Find abandoned staging siblings without changing the filesystem."""
    parent = _training_staging_parent(project, training_output)
    if not parent.is_dir() or _is_link_like(parent):
        return _check(
            "training-staging",
            "skip",
            "Training output parent is unavailable; training staging was skipped.",
            parent=_display_path(parent),
            output_dir=_display_path(training_output) if training_output else None,
        )
    try:
        candidates = _training_staging_candidates(parent)
    except OSError as exc:
        return _check(
            "training-staging",
            "warn",
            "Training staging directories could not be inspected.",
            error=f"{type(exc).__name__}: {exc}",
            parent=_display_path(parent),
            output_dir=_display_path(training_output) if training_output else None,
        )
    if candidates:
        return _check(
            "training-staging",
            "warn",
            f"Found {len(candidates)} incomplete training export staging "
            "directory(s); inspect and remove them after confirming no export "
            "is running.",
            paths=[_display_path(path) for path in candidates[:10]],
            count=len(candidates),
            parent=_display_path(parent),
            output_dir=_display_path(training_output) if training_output else None,
        )
    return _check(
        "training-staging",
        "pass",
        "No incomplete training export staging directories found.",
        count=0,
        parent=_display_path(parent),
        output_dir=_display_path(training_output) if training_output else None,
    )


def _training_staging_latest_mtime(path: Path) -> float | None:
    """Return the newest mtime without following symlinked children."""
    latest = 0.0
    pending = [path]
    try:
        while pending:
            current = pending.pop()
            latest = max(latest, current.stat().st_mtime)
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_symlink() or _is_link_like(child := Path(entry.path)):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(child)
                    else:
                        latest = max(latest, entry.stat(follow_symlinks=False).st_mtime)
    except OSError:
        return None
    return latest


def _cleanup_training_staging(
    project: Path,
    training_output: str | Path,
    *,
    max_age_hours: float = 24.0,
    confirm_no_training_export: bool = False,
) -> dict:
    """Opt-in cleanup of stale direct staging siblings.

    Normal doctor runs never call this function. The caller must explicitly
    confirm that no export is active. A candidate is removed only
    when it is a direct, non-symlink child of the explicit output parent and
    every observed mtime is older than ``max_age_hours``. A second mtime probe
    immediately before removal skips candidates that changed, which protects a
    concurrently active exporter while it is writing. No claim is made that
    age can prove a dead process; callers should still confirm no export is
    running before using this explicit cleanup action.
    """
    if max_age_hours <= 0 or not math.isfinite(max_age_hours):
        raise ValueError("max_age_hours must be a finite positive number")
    output_path = _training_output_path(training_output)
    parent = output_path.parent
    details = {
        "parent": _display_path(parent),
        "output_dir": _display_path(training_output),
        "max_age_hours": max_age_hours,
        "removed": [],
        "skipped_recent": [],
        "errors": [],
    }
    if (
        not str(training_output).strip()
        or output_path.name.startswith(".training-staging-")
        or _is_link_like(output_path)
    ):
        details["errors"].append(
            "training output must be a non-link path outside the staging-name namespace"
        )
        details["status"] = "warn"
        return details
    if not confirm_no_training_export:
        details["errors"].append(
            "explicit confirmation that no training export is active is required"
        )
        details["status"] = "warn"
        return details
    if not parent.is_dir() or _is_link_like(parent):
        details["errors"].append("output parent is unavailable or symlinked")
        details["status"] = "warn"
        return details

    cutoff = time.time() - (max_age_hours * 60 * 60)
    try:
        candidates = _training_staging_candidates(parent)
    except OSError as exc:
        details["errors"].append(f"{type(exc).__name__}: {exc}")
        details["status"] = "warn"
        return details

    for candidate in candidates:
        before = _training_staging_latest_mtime(candidate)
        if before is None or before >= cutoff:
            details["skipped_recent"].append(_display_path(candidate))
            continue
        after = _training_staging_latest_mtime(candidate)
        if (
            after is None
            or after != before
            or after >= cutoff
            or candidate.parent != parent
            or _is_link_like(candidate)
            or not candidate.is_dir()
        ):
            details["skipped_recent"].append(_display_path(candidate))
            continue
        try:
            shutil.rmtree(candidate)
        except OSError as exc:
            details["errors"].append(
                f"{_display_path(candidate)}: {type(exc).__name__}: {exc}"
            )
        else:
            details["removed"].append(_display_path(candidate))

    details["status"] = "warn" if details["errors"] else "pass"
    return details


def _check_sqlite_fts5() -> dict:
    try:
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        finally:
            conn.close()
    except Exception as exc:
        return _check(
            "sqlite-fts5",
            "fail",
            f"SQLite FTS5 is unavailable: {type(exc).__name__}: {exc}",
        )
    return _check("sqlite-fts5", "pass", "SQLite FTS5 is available.")


def _requested_embed_profile_for_diagnostics() -> str:
    """Resolve the configured/default profile without loading a model."""
    saved_path = sys.path[:]
    sys.path.insert(0, os.path.dirname(__file__))
    try:
        import embed_profiles  # type: ignore

        try:
            return embed_profiles.resolve_active_profile()
        except embed_profiles.ProfileError:
            return embed_profiles.get_env_raw() or "unknown"
    except Exception:
        return "unknown"
    finally:
        sys.path[:] = saved_path


def _local_embedding_status(embeddings) -> dict:
    """Inspect local write-side artifacts even when recall uses a worker."""
    if os.environ.get("ZMEM_EMBEDDING_WORKER") == "1":
        return embeddings.availability_status(purpose="write")
    return embeddings.availability_status()


def _check_embeddings() -> dict:
    """Embedding availability (semantic recall/dedup).

    Degraded embeddings are a SUPPORTED state (FTS5 recall + lexical
    consolidate keep working), so unavailability is `warn`, not `fail` — it
    must not flip the report's top-level `ok` (which is `fail count == 0`).
    Presence probe via embeddings.availability_status(); since issue #63 8.1
    doctor ALSO deep-verifies the model pin (cached-positive by file stats —
    see embeddings.verify_checksum_cached) so a tampered minilm.onnx can never
    masquerade as healthy merely because nothing loaded it yet this process.
    No store writes, no network, no ONNX session load.
    """
    try:
        saved_path = sys.path[:]
        sys.path.insert(0, os.path.dirname(__file__))
        try:
            import embeddings  # type: ignore
        finally:
            sys.path[:] = saved_path
    except Exception as exc:
        requested_profile = _requested_embed_profile_for_diagnostics()
        return _check(
            "embeddings",
            "warn",
            f"Embeddings module is not importable; semantic recall/dedup disabled. "
            f"Requested profile: {requested_profile}. Effective lane: lexical "
            "(reason=embeddings_module_missing).",
            reason="embeddings_module_missing",
            error=f"{type(exc).__name__}: {exc}",
            interpreter=sys.executable,
            requested_profile=requested_profile,
            effective_lane="lexical",
            lane_reason="embeddings_module_missing",
            available=False,
        )
    try:
        st = _local_embedding_status(embeddings)
    except Exception as exc:
        requested_profile = _requested_embed_profile_for_diagnostics()
        return _check(
            "embeddings",
            "warn",
            f"Embedding availability could not be determined. Requested profile: "
            f"{requested_profile}. Effective lane: unknown "
            "(reason=availability_probe_failed).",
            reason="probe_failed",
            error=f"{type(exc).__name__}: {exc}",
            interpreter=sys.executable,
            requested_profile=requested_profile,
            effective_lane="unknown",
            lane_reason="availability_probe_failed",
            available=None,
        )
    # Issue #63, 8.1: doctor OWNS the pin verdict. The module-level probe is
    # presence-only by design ("never hashes"), but in a fresh doctor process
    # nothing has ever attempted a LOAD, so `_model_checksum_ok` is still None
    # and a tampered file would silently read as healthy/None forever — exactly
    # the blind spot this PR closes. Hash it here (~one pass over the file,
    # diagnostic command): verdict becomes authoritative in the JSON.
    if (
        st.get("available")
        and st.get("profile") != "fake"
        and st.get("profile") != "managed"
        and not st.get("missing_imports")
        and st.get("models_dir")
    ):
        try:
            ck_ok = embeddings.verify_checksum_cached(
                Path(st["models_dir"]) / "minilm.onnx"
            )
        except Exception:
            ck_ok = None
        # #418: the tokenizer is a SECOND executed artifact with its own pin
        # (embed_profiles.TOKENIZER_SHA256). The same fresh-process blind spot
        # applies: the load never ran here, so a tampered tokenizer.json would
        # read as healthy forever. Hash both pins; the FIRST mismatching
        # artifact names itself via checksum_artifact so the remediation
        # branch below stays artifact-accurate through the doctor CLI.
        try:
            import embed_profiles as _ep_tok  # noqa: E402

            tok_ok = embeddings.verify_checksum_cached(
                Path(st["models_dir"]) / "tokenizer.json",
                expected=_ep_tok.TOKENIZER_SHA256,
            )
        except Exception:
            tok_ok = None
        mismatch_artifact = None
        if ck_ok is False:
            mismatch_artifact = "model"
        elif tok_ok is False:
            mismatch_artifact = "tokenizer"
        if mismatch_artifact is not None:
            st = {
                **st,
                "available": False,
                "reason": "model_checksum_mismatch",
                "checksum_ok": False,
                "checksum_artifact": mismatch_artifact,
                "effective_lane": "lexical",
                "lane_reason": "model_checksum_mismatch",
            }
        elif ck_ok is True and tok_ok is True and st.get("checksum_ok") is None:
            st = {**st, "checksum_ok": True}

    worker_enabled = os.environ.get("ZMEM_EMBEDDING_WORKER") == "1"
    status = "pass" if st["available"] else "warn"
    if st.get("profile") == "managed" and st.get("available"):
        status = "warn"
        summary = (
            "Managed embedding provider is configured; provider inference and "
            "vector retrieval are unverified."
        )
    elif st["available"]:
        summary = "Embedding prerequisites are present; model load and vector retrieval are unverified."
    elif worker_enabled:
        summary = (
            f"Local write embeddings unavailable (reason={st['reason']}); "
            "local embedding and semantic dedup are disabled."
        )
    else:
        summary = (
            f"Embeddings unavailable (reason={st['reason']}); semantic "
            "recall/dedup disabled — degraded FTS5/lexical mode is supported."
        )
    if worker_enabled:
        summary += " This check describes local write embeddings; see hybrid-default for worker recall status."
    # Issue #63, 8.1/8.4: surface the profile dimension and the checksum
    # verdict with the Xenova-vs-sentence-transformers NOTE so an operator is
    # never left reasoning that disabling verification is the fix.
    profile = st.get("profile")
    requested_profile = st.get("requested_profile") or profile
    effective_lane = st.get("effective_lane") or ("unverified" if st["available"] else "lexical")
    lane_reason = st.get("lane_reason") or (None if st["available"] else st.get("reason"))
    summary += f" Requested profile: {requested_profile or 'unknown'}. Effective lane: {effective_lane}."
    if profile == "fake":
        summary += " (test profile: ZMEM_EMBED_PROFILE=fake — placeholder vectors)"
    return _check(
        "embeddings",
        status,
        summary,
        available=st["available"],
        reason=st["reason"],
        missing_imports=st.get("missing_imports", []),
        models_dir=st.get("models_dir"),
        interpreter=st.get("interpreter"),
        model_file=st.get("model_file"),
        tokenizer_file=st.get("tokenizer_file"),
        profile=profile,
        requested_profile=requested_profile,
        effective_lane=effective_lane,
        lane_reason=lane_reason,
        dim=st.get("dim"),
        checksum_ok=st.get("checksum_ok"),
        checksum_artifact=st.get("checksum_artifact"),
        resource_options=st.get("resource_options"),
        **({"scope": "local_write"} if worker_enabled else {}),
        **({"note": st["note"]} if st.get("note") else {}),
    )


def _find_windows_bash() -> tuple[Path | None, str]:
    env_bash = os.environ.get("ZMEM_BASH_PATH")
    if env_bash:
        p = Path(env_bash).expanduser()
        if p.exists():
            return p, "ZMEM_BASH_PATH"

    for candidate in WINDOWS_BASH_CANDIDATES:
        if candidate.exists():
            return candidate, "known-path"
        for suffix in (".cmd", ".bat"):
            alt = Path(str(candidate.with_suffix(suffix)))
            if alt.exists():
                return alt, "known-path"

    git_path = shutil.which("git")
    if git_path:
        git_dir = Path(git_path).parent
        roots = [git_dir.parent, git_dir.parent.parent]
        for root in roots:
            for rel in (
                "usr/bin/bash.exe",
                "bin/bash.exe",
                "usr/bin/bash.cmd",
                "bin/bash.cmd",
            ):
                candidate = root / Path(rel)
                if candidate.exists():
                    return candidate, "derived-from-git"

    bash_path = shutil.which("bash")
    if bash_path:
        return Path(bash_path), "PATH"
    return None, "missing"


def _check_node_and_bash() -> list[dict]:
    checks: list[dict] = []
    node_path = shutil.which("node")
    if not node_path:
        checks.append(_check("node", "fail", "Node.js is not on PATH."))
    else:
        ok, version = _run_version([node_path, "--version"])
        checks.append(
            _check(
                "node",
                "pass" if ok else "fail",
                f"Node.js {version}" if ok else f"Node.js invocation failed: {version}",
                path=_display_path(node_path),
                version=version,
            )
        )

    if os.name != "nt":
        bash_path = shutil.which("bash")
        if not bash_path:
            checks.append(_check("bash", "fail", "bash is not on PATH."))
        else:
            ok, version = _run_version([bash_path, "--version"])
            checks.append(
                _check(
                    "bash",
                    "pass" if ok else "fail",
                    "bash is available."
                    if ok
                    else f"bash invocation failed: {version}",
                    path=_display_path(bash_path),
                    version=version,
                )
            )
        return checks

    bash_path, source = _find_windows_bash()
    if bash_path is None:
        checks.append(
            _check(
                "windows-bash",
                "fail",
                "No usable Git Bash/Cygwin shell was found for Windows hooks.",
            )
        )
        return checks

    ok, version = _run_version([str(bash_path), "--version"])
    normalized = _norm_path(bash_path)
    looks_usable = any(
        token in normalized for token in ("\\git\\", "\\cygwin", "\\msys")
    )
    if not looks_usable and normalized.endswith("\\system32\\bash.exe"):
        reason = "Windows found system bash.exe, which is usually the WSL shim rather than Git Bash/Cygwin."
        status = "fail"
    elif ok and looks_usable:
        reason = f"Usable Windows shell found via {source}."
        status = "pass"
    elif ok:
        reason = (
            f"bash runs, but the path is not recognized as Git Bash/Cygwin: {bash_path}"
        )
        status = "fail"
    else:
        reason = f"bash invocation failed: {version}"
        status = "fail"

    checks.append(
        _check(
            "windows-bash",
            status,
            reason,
            path=_display_path(bash_path),
            version=version,
            source=source,
        )
    )
    return checks


def _check_delivery_state_skew(resolved_store: Path) -> list[dict]:
    """Issue #322 AC1: surface delivery-state family skew under ops/.

    Emits a check ONLY when unsupported files exist — a clean, inspectable
    ops dir emits nothing (the skew diagnostic is expected only when skew
    exists; an always-present healthy check would defeat the negative
    control). Import failures (partial deployment) and inspection failures
    degrade to a warn check naming the problem: never a silent clean,
    never a crash.
    """
    try:
        from storelib.purge import (
            supported_delivery_families,
            unsupported_delivery_state_files,
        )
    except Exception as exc:
        return [
            _check(
                "delivery-state-skew",
                "warn",
                "delivery-state skew probe unavailable (storelib.purge "
                "import failed: %s); the ops delivery-state layout could "
                "not be verified" % exc,
            )
        ]
    try:
        unsupported = unsupported_delivery_state_files(
            resolved_store.parent)
        families = supported_delivery_families()
    except ValueError as exc:
        # Misconfigured test seam: warn, never a traceback, never a
        # silent fall-back to the default set.
        return [
            _check(
                "delivery-state-skew",
                "warn",
                "invalid ZMEM_TEST_LEDGER_FAMILIES configuration: %s" % exc,
            )
        ]
    except OSError as exc:
        return [
            _check(
                "delivery-state-skew",
                "warn",
                "delivery-state inspection failed (%s) - the ops layout "
                "could not be verified, not confirmed clean" % exc,
            )
        ]
    if not unsupported:
        return []
    return [
        _check(
            "delivery-state-skew",
            "warn",
            "%d delivery-state file(s) under ops/ belong to a family this "
            "zmem client does not support (a newer client may have "
            "upgraded the on-disk delivery-state layout): %s%s - recovery: "
            "upgrade zmem on this host, or quiesce writers and delete the "
            "unsupported files listed above; supported families: %s"
            % (
                len(unsupported),
                ", ".join(unsupported[:5]),
                " ..." if len(unsupported) > 5 else "",
                ", ".join(families),
            ),
            files=unsupported[:20],
            file_count=len(unsupported),
            supported_families=list(families),
        )
    ]


def _check_store_access(resolved_store: Path) -> dict:
    store_exists = resolved_store.exists()
    existing_parent = resolved_store.parent
    while not existing_parent.exists() and existing_parent.parent != existing_parent:
        existing_parent = existing_parent.parent

    directory_read = os.access(existing_parent, os.R_OK | os.X_OK)
    directory_write = os.access(existing_parent, os.W_OK | os.X_OK)
    store_read = None
    if store_exists:
        try:
            ro = _open_store_ro(resolved_store)
            if ro is None:
                store_read = False
            else:
                try:
                    ro.conn.execute("SELECT 1").fetchone()
                finally:
                    ro.close()
                store_read = True
        except Exception:
            store_read = False

    if store_exists:
        can_write = os.access(resolved_store, os.W_OK) and directory_write
    else:
        can_write = directory_write

    if store_exists and store_read is False:
        status = "fail"
        summary = "Store file exists but cannot be opened read-only."
    elif not directory_read:
        status = "fail"
        summary = "Store directory is not readable/traversable."
    elif not can_write:
        status = "fail"
        summary = (
            "Shared store path is not writable from this process. In Codex, add the store "
            "directory as a writable root or use a local broker that owns the shared store."
        )
    elif not store_exists:
        status = "warn"
        summary = "Store file does not exist yet; parent directory looks writable for first-time init."
    else:
        status = "pass"
        summary = "Store path looks readable and writable."

    return _check(
        "store-access",
        status,
        summary,
        store_exists=store_exists,
        store_path=_display_path(resolved_store),
        checked_directory=_display_path(existing_parent),
        directory_read=directory_read,
        directory_write=directory_write,
        store_read=store_read,
        store_write=can_write,
    )


def _read_schema_version(store_path: Path) -> tuple[int | None, str | None]:
    if not store_path.exists():
        return None, None
    try:
        ro = _open_store_ro(store_path)
        if ro is None:
            return None, "store unreadable"
        try:
            row = ro.conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
        finally:
            ro.close()
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"

    if not row:
        return None, "meta.schema_version missing"
    try:
        return int(row[0]), None
    except Exception:
        return None, f"unparseable schema_version={row[0]!r}"


def _check_content_norm_pass(store_path: Path) -> dict | None:
    """Inspect only progress metadata and counts, without advancing repair."""
    if not store_path.is_file():
        return None
    try:
        ro = _open_store_ro(store_path)
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return None
    if ro is None:
        return None
    try:
        conn = ro.conn
        state = conn.execute(
            "SELECT value FROM meta WHERE key='content_norm_pass_state'"
        ).fetchone()
        if state is None:
            return None
        dirty = conn.execute("SELECT COUNT(*) FROM memory_content_norm_dirty").fetchone()[0]
        if state[0] == "done":
            return _check(
                "content-norm-pass", "warn" if dirty else "pass",
                f"Content normalization baseline complete. {dirty} marked rows await repair.",
                state="done", dirty_rows=dirty, remaining_batches=0,
            )
        cursor = conn.execute(
            "SELECT key FROM meta WHERE key IN "
            "('content_norm_pass_after_id', 'content_norm_pass_after_null_rowid')"
        ).fetchone()
        observed = conn.execute(
            "SELECT value FROM meta WHERE key='content_norm_pass_batch_rows'"
        ).fetchone()
        if cursor is None:
            remaining = conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
        elif cursor[0] == "content_norm_pass_after_null_rowid":
            remaining = conn.execute(
                "SELECT COUNT(id) + (SELECT COUNT(*) FROM memory WHERE id IS NULL "
                "AND rowid > (SELECT CAST(value AS INTEGER) FROM meta WHERE key=?)) FROM memory",
                (cursor[0],),
            ).fetchone()[0]
        else:
            remaining = conn.execute(
                "SELECT COUNT(*) FROM memory WHERE id > (SELECT value FROM meta WHERE key=?)",
                (cursor[0],),
            ).fetchone()[0]
        try:
            batch_rows = max(1, int(observed[0])) if observed else 1
        except (TypeError, ValueError):
            batch_rows = 1
        batches = (remaining + batch_rows - 1) // batch_rows
        return _check(
            "content-norm-pass", "warn",
            f"Content normalization {state[0]} pass pending. Estimated {batches} batches remain.",
            state=state[0], dirty_rows=dirty, remaining_rows=remaining,
            remaining_batches=batches,
        )
    except sqlite3.Error:
        return None
    finally:
        ro.close()


def _check_schema(store_path: Path, access_check: dict) -> dict:
    version, err = _read_schema_version(store_path)
    writable = bool(access_check["details"].get("store_write"))
    if err:
        return _check(
            "schema-version",
            "fail",
            f"Could not inspect schema version read-only: {err}",
            expected=CURRENT_SCHEMA_VERSION,
        )
    if version is None:
        return _check(
            "schema-version",
            "warn",
            f"No store schema found yet; the first writable run will initialize v{CURRENT_SCHEMA_VERSION}.",
            expected=CURRENT_SCHEMA_VERSION,
            actual=None,
        )
    if version == CURRENT_SCHEMA_VERSION:
        return _check(
            "schema-version",
            "pass",
            f"Store schema version is v{version}.",
            expected=CURRENT_SCHEMA_VERSION,
            actual=version,
        )
    if CURRENT_SCHEMA_VERSION < version <= COMPAT_CEILING:
        # Forward-compat window (issue #65 follow-up): an additive-only
        # newer store. The writer proceeds for memory read/write with a
        # NOTICE; doctor grades it warn (recoverable by updating), not fail.
        return _check(
            "schema-version",
            "warn",
            f"Store schema is v{version}, within this checkout's forward-compat "
            f"window (ceiling v{COMPAT_CEILING}): memory read/write works, but "
            "newer-only features are unavailable until you update this plugin.",
            expected=CURRENT_SCHEMA_VERSION,
            actual=version,
            compat_ceiling=COMPAT_CEILING,
        )
    if version > COMPAT_CEILING and version > CURRENT_SCHEMA_VERSION:
        # PR #385 review F-1 (2026-10-18): the second conjunct. Since the
        # v17 bump, FORWARD (15) sits TWO steps under SUPPORTED (17), so a
        # v16 store is above the ceiling yet still OLDER than this client —
        # the writer gate opens it ("ok") and migrates it, and doctor must
        # agree with the writer gate (the module's founding invariant). Only
        # a store above BOTH the ceiling and the current version is
        # genuinely newer than this checkout.
        return _check(
            "schema-version",
            "fail",
            f"Store schema is v{version}, newer than this checkout's ceiling "
            f"v{COMPAT_CEILING} (expected v{CURRENT_SCHEMA_VERSION}); update "
            "this plugin, or set ZMEM_ALLOW_NEWER_SCHEMA=1 in the client at "
            "your own risk.",
            expected=CURRENT_SCHEMA_VERSION,
            actual=version,
            compat_ceiling=COMPAT_CEILING,
        )
    if writable:
        return _check(
            "schema-version",
            "warn",
            f"Store schema is v{version}; current checkout expects v{CURRENT_SCHEMA_VERSION} and will need a writable migration.",
            expected=CURRENT_SCHEMA_VERSION,
            actual=version,
        )
    return _check(
        "schema-version",
        "fail",
        f"Store schema is v{version}; current checkout expects v{CURRENT_SCHEMA_VERSION}, but this process cannot write the migration.",
        expected=CURRENT_SCHEMA_VERSION,
        actual=version,
    )


# Operational-health cadence thresholds. These are the same defaults store.py
# uses (CONSOLIDATE_MIN_INTERVAL_DAYS=7.0, ZMEM_BACKUP_INTERVAL_DAYS=1.0); they
# are WARN thresholds here, not enforcement, so a local copy is safe (doctor is
# a read-only diagnostic). doctor warns at 2x the cadence — "more than two
# intervals overdue" is a clear "maintenance has stopped running" signal without
# false-alarming on a single missed cadence tick. Env overrides are honored so
# an operator who lengthened the cadence does not get a spurious warn (#37 L23).
def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _cadence_days(name: str, default: float) -> float:
    """Read a cadence env var and clamp negative/NaN values to the default.

    This matches store.py's `_backup_interval_days` (which clamps with
    `v if v >= 0 else 1.0`) so doctor's backup warn threshold and the backup
    writer's --if-due gate agree on a malformed `ZMEM_BACKUP_INTERVAL_DAYS`.
    store.py's consolidate cadence (`CONSOLIDATE_MIN_INTERVAL_DAYS`) is NOT
    clamped upstream (a negative value there makes consolidate always run),
    so doctor deliberately normalizes it here to a sensible warn threshold
    rather than mirroring the unclamped upstream behavior (PRR-002).
    """
    v = _float_env(name, default)
    if v != v or v < 0:  # NaN check (v != v) + negative check
        v = default
    return v


def _consolidate_warn_days() -> float:
    return _cadence_days("ZMEM_CONSOLIDATE_MIN_INTERVAL_DAYS", 7.0) * 2.0


def _backup_warn_days() -> float:
    return _cadence_days("ZMEM_BACKUP_INTERVAL_DAYS", 1.0) * 2.0


def _open_store_ro(store_path: Path, lock_aware: bool = False):
    """Open the store read-only. None if absent or unreadable.

    doctor is read-only by contract: this routes through storelib.readonly
    (issue #345), so a read never materializes -wal/-shm sidecars in the
    operator's data directory — arm A (immutable) on a quiesced store, arm B
    (private residue copy) when WAL/journal residue exists. Returns a
    ReadOnlyHandle whose close() the caller MUST run in a finally block.
    ``lock_aware=True`` surfaces a non-WAL exclusive lock as a read failure
    (fail-closed surfaces; issue #342).
    """
    if not store_path.exists():
        return None
    try:
        from storelib import readonly as _readonly
        return _readonly.open_readonly(store_path, lock_aware=lock_aware)
    except _readonly.ReadOnlyStoreError as exc:
        # A refusal carries the operator-actionable reason (residue held by
        # a live writer, torn copy, lock_aware contract): keep it on the
        # error chain instead of collapsing to a bare None that reports
        # only "store unreadable" (PR #422 review, cubic doctor-1).
        raise RuntimeError(f"store read-only open refused: {exc}") from exc
    except Exception:
        return None


def _meta_ts_days_ago(
    conn: sqlite3.Connection, key: str
) -> tuple[float | None, str | None]:
    """Return (days since the meta `key` ISO timestamp, value) — (None, None) if
    the row is absent, (None, err) if unreadable. Uses the same calendar/timegm
    parsing store.py's cadence gate uses."""
    import calendar as _cal
    import time as _time

    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not row or not row[0]:
        return None, None
    ts = row[0]
    try:
        # ts is guaranteed truthy here: the `if not row or not row[0]` guard
        # above already returned (None, None) for an absent/empty cell.
        epoch = _cal.timegm(_time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))
    except Exception:
        return None, f"unparseable {key}={ts!r}"
    days = ((_time.time() - epoch) / 86400.0) if epoch > 0 else 999.0
    return days, ts


def _parse_ns_migration_map() -> dict[str, str]:
    """Parse ZMEM_NS_MIGRATION_MAP (old-namespace -> checkout-path) without
    importing store.py — doctor.py must stay dependency-free (schema_meta.py
    documents this: importing store.py pulls its host-path/env logic). Mirrors
    store.py._load_ns_migration_checkouts's validation: strip, JSON decode,
    require a dict[str, str]. Returns {} on any error (including unconfigured),
    never raises.
    """
    raw = os.environ.get("ZMEM_NS_MIGRATION_MAP", "").strip()
    if not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(loaded, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in loaded.items():
        if isinstance(k, str) and isinstance(v, str):
            out[k] = v
    return out


def _check_mcp_token() -> dict:
    """MCP token scope check (issue #65, 10.2/10.10).

    Reads ZMEM_MCP_TOKEN / ZMEM_MCP_TOKEN_FILE DIRECTLY (never imports the
    server's auth module -- load_expected_token exits the process when no
    token is configured, which would kill doctor). Same sniff rule as the
    server: env is always an UNSCOPED operator token; a file whose first
    non-whitespace char is ``{`` must be a JSON object ``{"token", "namespaces"}``.
    The token VALUE is never reported -- only its scope shape.

      skip  no token configured (MCP server not in use on this box)
      warn  token configured but UNSCOPED (full store access; the pre-v13
            default) -- details carry unscoped_token: true
      pass  scoped token -- details carry unscoped_token: false and the
            namespace count (plus reads_require_namespace guidance)

    Issue #369: when the plural ZMEM_MCP_TOKENS_FILE (principal-map mode) is
    set it WINS (matching the server's resolve_token_auth precedence) and the
    check reports the map's scope shape instead: principal/scoped/unscoped/
    revoked counts, mode="principal-map", never a token value.
    """
    env_tok = os.environ.get("ZMEM_MCP_TOKEN", "").strip()
    # Issue #369: the principal-map auth mode (ZMEM_MCP_TOKENS_FILE, plural)
    # WINS over the legacy vars server-side (resolve_token_auth precedence),
    # so it is checked FIRST and returns — falling through to the legacy
    # report would describe a mode the box is not running. Doctor parses the
    # JSON directly (never imports server auth — its loaders exit 2, the
    # same reason as the legacy branches) and reports the scope SHAPE only:
    # counts, never token values, never principal hosts.
    tokens_file = os.environ.get("ZMEM_MCP_TOKENS_FILE", "").strip()
    if tokens_file:
        # Fleet-lane parity hardening (swarm-pr-review PRR-001): the hub
        # refuses non-regular files (a FIFO at the path would BLOCK the
        # open — auth.py:1077) and over-permissive maps at load
        # (_map_permission_problem, issue #406), and the fleet lane caps
        # its diagnostic read at 4 MiB. This check runs on EVERY doctor
        # invocation (the hardened fleet lane only under --fleet), so it
        # must never report pass for a map the hub would exit 2 on, and
        # must never block on a FIFO.
        map_path = Path(tokens_file).expanduser()
        try:
            _st = map_path.stat()
        except OSError as exc:
            return _check(
                "mcp-token", "fail",
                f"ZMEM_MCP_TOKENS_FILE ({tokens_file}) stat failed: {exc}",
                mode="principal-map", source="ZMEM_MCP_TOKENS_FILE",
            )
        if not _stat.S_ISREG(_st.st_mode):
            return _check(
                "mcp-token", "fail",
                f"ZMEM_MCP_TOKENS_FILE ({tokens_file}) is not a regular "
                "file — the hub refuses it (a FIFO/device would block the "
                "open); doctor refuses rather than block too.",
                mode="principal-map", source="ZMEM_MCP_TOKENS_FILE",
            )
        _perm_problem = _map_permission_problem(map_path, _st)
        if _perm_problem:
            return _check(
                "mcp-token", "fail",
                f"ZMEM_MCP_TOKENS_FILE ({tokens_file}) is configured but "
                "the hub would refuse to load it: over-permissive: "
                f"{_perm_problem}. Fix the file permissions (owner-only).",
                mode="principal-map", source="ZMEM_MCP_TOKENS_FILE",
            )
        try:
            raw = map_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return _check(
                "mcp-token", "fail",
                f"ZMEM_MCP_TOKENS_FILE ({tokens_file}) is configured but "
                f"cannot be read: {exc}",
                mode="principal-map", source="ZMEM_MCP_TOKENS_FILE",
            )
        if len(raw) > 4 * 1024 * 1024:
            return _check(
                "mcp-token", "fail",
                f"ZMEM_MCP_TOKENS_FILE ({tokens_file}) exceeds the 4 MiB "
                "diagnostic read cap.",
                mode="principal-map", source="ZMEM_MCP_TOKENS_FILE",
            )
        if _fleet_principal_map_problems is None:
            return _check(
                "mcp-token", "fail",
                f"ZMEM_MCP_TOKENS_FILE ({tokens_file}) {_FLEET_MAP_UNCHECKED}",
                mode="principal-map", source="ZMEM_MCP_TOKENS_FILE")
        try:
            problems, principal_count = _fleet_principal_map_problems(raw)
            if problems:
                return _check(
                    "mcp-token",
                    "fail",
                    "ZMEM_MCP_TOKENS_FILE is configured but the principal "
                    "map is invalid (the hub would exit 2): "
                    + "; ".join(problems[:3]),
                    mode="principal-map",
                    source="ZMEM_MCP_TOKENS_FILE",
                )
            import json as _json
            obj = _json.loads(raw)
            scoped = 0
            unscoped = 0
            revoked = 0
            for entry in obj.values():
                if not isinstance(entry, dict):
                    continue
                namespaces = entry.get("namespaces")
                if namespaces:
                    scoped += 1
                else:
                    unscoped += 1
                if entry.get("revoked") is True:
                    revoked += 1
        except (ValueError, RecursionError, TypeError) as exc:
            # Whole-branch containment (plan-critic round 1): structural
            # validation itself encodes UTF-8 and can raise on escaped-
            # surrogate token keys — any failure is a structured verdict,
            # never an escaping exception.
            return _check(
                "mcp-token",
                "fail",
                f"ZMEM_MCP_TOKENS_FILE ({tokens_file}) is configured but "
                f"cannot be validated (the hub would exit 2): {exc}",
                mode="principal-map",
                source="ZMEM_MCP_TOKENS_FILE",
            )
        except Exception as exc:  # noqa: BLE001 - a damaged validator
            return _check(
                "mcp-token", "fail",
                f"ZMEM_MCP_TOKENS_FILE ({tokens_file}) "
                + _fleet_map_check_failed(exc),
                mode="principal-map", source="ZMEM_MCP_TOKENS_FILE")
        # An all-revoked map authenticates nobody (MapTokenVerifier refuses
        # every token) — report warn, never pass (swarm-pr-review PRR-001).
        all_revoked = bool(principal_count) and revoked == principal_count
        verdict = ("warn" if all_revoked
                   else ("pass" if scoped else "warn"))
        msg = (
            f"Principal-map auth mode: {principal_count} principal(s) "
            f"({scoped} scoped, {unscoped} unscoped"
            + (f", {revoked} revoked" if revoked else "")
            + "). "
            + ("Every principal is revoked — the hub refuses every token."
               if all_revoked else
               ("Unscoped principals have full store access."
                if unscoped else "Every principal is namespace-scoped."))
        )
        return _check(
            "mcp-token",
            verdict,
            msg,
            mode="principal-map",
            source="ZMEM_MCP_TOKENS_FILE",
            principal_count=principal_count,
            scoped_count=scoped,
            unscoped_count=unscoped,
            revoked_count=revoked,
        )
    if env_tok:
        return _check(
            "mcp-token",
            "warn",
            "ZMEM_MCP_TOKEN is an UNSCOPED operator token (full access to "
            "every namespace). Fine for the single-operator box; to scope it, "
            "move the token into a ZMEM_MCP_TOKEN_FILE JSON object with a "
            "namespaces allow-list (issue #65, 10.2).",
            source="ZMEM_MCP_TOKEN",
            unscoped_token=True,
            namespaces=None,
        )
    tok_file = os.environ.get("ZMEM_MCP_TOKEN_FILE", "").strip()
    if not tok_file:
        return _check(
            "mcp-token",
            "skip",
            "No MCP token configured (ZMEM_MCP_TOKEN / ZMEM_MCP_TOKEN_FILE "
            "unset) -- the MCP server is not in use on this box.",
        )
    path = Path(tok_file).expanduser()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return _check(
            "mcp-token",
            "fail",
            f"ZMEM_MCP_TOKEN_FILE ({tok_file}) is configured but unreadable: {exc}",
            unscoped_token=None,
        )
    if not raw.strip():
        # F16: auth._parse_token_file hard-fails an empty file (exit 2);
        # doctor must not report a usable configuration.
        return _check(
            "mcp-token",
            "fail",
            f"ZMEM_MCP_TOKEN_FILE ({tok_file}) is empty -- the MCP server "
            "will refuse to start (exit 2).",
            unscoped_token=None,
        )
    if not raw.lstrip().startswith("{"):
        return _check(
            "mcp-token",
            "warn",
            "ZMEM_MCP_TOKEN_FILE holds a bare token: an UNSCOPED operator "
            "token (full access to every namespace). Fine for the "
            "single-operator box; scope it by switching the file to a JSON "
            "object with a namespaces allow-list (issue #65, 10.2).",
            source=f"ZMEM_MCP_TOKEN_FILE ({tok_file})",
            unscoped_token=True,
            namespaces=None,
        )
    try:
        obj = json.loads(raw)
    except ValueError:
        return _check(
            "mcp-token",
            "fail",
            "ZMEM_MCP_TOKEN_FILE starts with '{' but is not valid JSON -- "
            "the MCP server will refuse to start (exit 2). Fix the file or "
            "remove the leading '{' if it is meant to be a bare token.",
            unscoped_token=None,
        )
    # F16b: validate the token field exactly like auth.py -- a JSON file
    # with a missing/non-string/empty token refuses to start (exit 2),
    # so doctor must never report warn/pass for it.
    tok_value = obj.get("token") if isinstance(obj, dict) else None
    if not isinstance(tok_value, str) or not tok_value.strip():
        return _check(
            "mcp-token",
            "fail",
            "ZMEM_MCP_TOKEN_FILE JSON must carry a non-empty string 'token' "
            "-- the MCP server will refuse to start (exit 2) as configured.",
            unscoped_token=None,
        )
    scopes = obj.get("namespaces") if isinstance(obj, dict) else None
    if scopes is None:
        # absent OR null = a VALID unscoped operator token (auth.py's sniff
        # rule) — warn like every other full-access token, never fail.
        return _check(
            "mcp-token",
            "warn",
            "ZMEM_MCP_TOKEN_FILE JSON omits 'namespaces': an UNSCOPED "
            "operator token (full access to every namespace). Fine for the "
            "single-operator box; scope it by adding a namespaces allow-list "
            "(issue #65, 10.2).",
            source=f"ZMEM_MCP_TOKEN_FILE ({tok_file})",
            unscoped_token=True,
            namespaces=None,
        )
    if not isinstance(scopes, list) or not scopes:
        return _check(
            "mcp-token",
            "fail",
            "ZMEM_MCP_TOKEN_FILE 'namespaces' is present but not a non-empty "
            "list -- the MCP server will refuse to start (exit 2) as "
            "configured.",
            unscoped_token=None,
        )
    # Use schema_meta's shared grammar without importing the server module so
    # doctor never reports "pass" for a token file the server will refuse.
    for ns in scopes:
        if not is_valid_namespace(ns):
            return _check(
                "mcp-token",
                "fail",
                f"ZMEM_MCP_TOKEN_FILE 'namespaces' entry {ns!r} is not a "
                "valid namespace shape (expected project:<name>, user:<name>, "
                "fleet:<name>, host:<name>, agent:<name>, domain:<name>, or "
                "user:global) -- the MCP server will refuse "
                "to start (exit 2) on this file.",
                unscoped_token=None,
            )
    return _check(
        "mcp-token",
        "pass",
        f"Scoped MCP token: allow-list of {len(scopes)} namespace(s). "
        "Scoped tokens must pass an allowed namespace explicitly on every "
        "read (namespace-less reads span the whole store and are denied).",
        source=f"ZMEM_MCP_TOKEN_FILE ({tok_file})",
        unscoped_token=False,
        namespaces=len(scopes),
        reads_require_namespace=True,
    )


def _check_episode_tables(resolved_store: Path) -> dict:
    """Episode storage check (issue #65, 10.7): structure + counts, read-only.

    skip   no store yet (first writable run will create it at v13)
    pass   both tables present with the expected columns; details carry
           open/closed episode and membership counts (0 on a fresh store)
    warn   store exists but the tables are missing (a v13 store should not
           be able to get here -- migrate creates them idempotently)
    """
    if not resolved_store.exists():
        return _check(
            "episode-tables",
            "skip",
            "No store yet; the first writable run will create the v13 "
            "episode tables.",
        )
    conn = _open_store_ro(resolved_store)
    if conn is None:
        return _check(
            "episode-tables",
            "skip",
            "Store unreadable read-only; episode counts unavailable.",
        )
    try:
        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        required = {
            "episode": {
                "id",
                "namespace",
                "started_at",
                "ended_at",
                "summary_memory_id",
                "token_count",
            },
            "episode_memory": {"episode_id", "memory_id", "added_at"},
        }
        for table, cols in required.items():
            if table not in names:
                return _check(
                    "episode-tables",
                    "warn",
                    f"Table '{table}' is missing -- run any writable store.py "
                    "command once to complete the v13 migration.",
                    store=_display_path(resolved_store),
                )
            # F17: structure check, not just existence -- a partially
            # created table must not report ready.
            actual = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if not cols.issubset(actual):
                return _check(
                    "episode-tables",
                    "warn",
                    f"Table '{table}' is missing expected columns "
                    f"{sorted(cols - actual)} -- re-run a writable store.py "
                    "command to complete the v13 migration.",
                    store=_display_path(resolved_store),
                )
        open_n = conn.execute(
            "SELECT count(*) FROM episode WHERE ended_at=''"
        ).fetchone()[0]
        closed_n = conn.execute(
            "SELECT count(*) FROM episode WHERE ended_at<>''"
        ).fetchone()[0]
        members_n = conn.execute("SELECT count(*) FROM episode_memory").fetchone()[0]
        return _check(
            "episode-tables",
            "pass",
            f"Episode storage ready: {open_n} open, {closed_n} closed, "
            f"{members_n} membership(s).",
            episodes_open=open_n,
            episodes_closed=closed_n,
            memberships=members_n,
        )
    except sqlite3.Error as exc:
        # B-07: DatabaseError (corrupt/non-database file) is not an
        # OperationalError subclass -- doctor is fail-open, never a crash.
        return _check(
            "episode-tables",
            "warn",
            f"Episode tables unreadable: {exc}",
        )
    finally:
        conn.close()


def _check_ns_migration(resolved_store: Path) -> dict:
    """Read-only preview of pending namespace migrations (#39 E8).

    store.py's _retry_pending_ns_migration runs on EVERY migrate() and silently
    re-keys any namespace still carrying an old-style key whose checkout is now
    present. That self-heal is invisible to the operator. This check probes the
    SAME read-only SELECT (minus the re-key) so doctor surfaces how many
    namespaces are currently stranded — a dry-run of the retry. Status:
      pass  no migration map configured, OR no stranded rows
      warn  N namespace(s) would be re-keyed on next store.py invocation
      skip  store absent/unreadable (already flagged by store-access)
    """
    migration_map = _parse_ns_migration_map()
    if not migration_map:
        return _check(
            "ns-migration",
            "pass",
            "ZMEM_NS_MIGRATION_MAP not configured — namespace-migration self-heal "
            "is inactive (fine unless this store predates the v5 box-wide re-key).",
        )
    # Match store.py's _retry_pending_ns_migration / _rekey_namespaces: only
    # namespaces whose checkout dir is PRESENT on disk are actually re-keyed.
    # An absent checkout is skipped and retried later (PRR-008). Filter the map
    # so the preview only counts namespaces that would really be re-keyed.
    actionable = {
        old_ns: checkout
        for old_ns, checkout in migration_map.items()
        if Path(checkout).is_dir()
    }
    skipped_absent = len(migration_map) - len(actionable)
    conn = _open_store_ro(resolved_store)
    if conn is None:
        return _check(
            "ns-migration",
            "skip",
            "Store not available; skipped namespace-migration preview.",
        )
    try:
        if not actionable:
            count = 0
        else:
            placeholders = ",".join("?" * len(actionable))
            try:
                count = conn.execute(
                    f"SELECT COUNT(DISTINCT namespace) FROM memory "
                    f"WHERE namespace IN ({placeholders})",
                    list(actionable.keys()),
                ).fetchone()[0]
            except Exception as exc:
                return _check(
                    "ns-migration",
                    "warn",
                    f"Could not probe namespace-migration state: "
                    f"{type(exc).__name__}: {exc}",
                )
    finally:
        conn.close()
    if count == 0:
        note = ""
        if skipped_absent:
            note = (
                f" ({skipped_absent} mapped namespace(s) have an absent "
                f"checkout dir — their rows will be skipped until the "
                f"checkout appears, then re-keyed automatically.)"
            )
        return _check(
            "ns-migration",
            "pass",
            "No namespaces stranded under old-style keys with a present checkout "
            "— the v5 self-heal has nothing left to do." + note,
        )
    return _check(
        "ns-migration",
        "warn",
        f"{count} namespace(s) still carry old-style keys and would be re-keyed "
        f"on the next store.py invocation (the retry self-heals automatically). "
        f"Old keys: {', '.join(sorted(actionable)[:5])}"
        + (" ..." if len(actionable) > 5 else ""),
        stranded_count=count,
    )


def _check_operational_health(resolved_store: Path) -> list[dict]:
    """Backup + consolidation cadence health from the `meta` table (#37 L23).

    Reads last_backup / last_consolidation read-only and warns when maintenance
    has never run or is more than 2x its cadence overdue. Skips (not fails) when
    the store is absent or unreadable — a missing store is already flagged by
    the store-access check, and an unreadable one must not wedge doctor.
    """
    conn = _open_store_ro(resolved_store)
    if conn is None:
        return [
            _check(
                "operational-health",
                "skip",
                "Store not available; skipped backup/consolidation cadence checks.",
            ),
        ]
    checks: list[dict] = []
    try:
        for name, key, warn_days in (
            ("backup", "last_backup", _backup_warn_days()),
            ("consolidation", "last_consolidation", _consolidate_warn_days()),
        ):
            days, ts_or_err = _meta_ts_days_ago(conn, key)
            if ts_or_err and days is None:
                # unreadable row — warn (do not fail the whole report)
                checks.append(
                    _check(
                        f"operational-health-{name}",
                        "warn",
                        f"last_{name} present but unreadable: {ts_or_err}",
                        key=key,
                    )
                )
                continue
            if days is None:
                checks.append(
                    _check(
                        f"operational-health-{name}",
                        "warn",
                        f"last_{name}: (never) — maintenance has not run yet. The "
                        f"session-start hook fires {name} on a cadence; if this store "
                        f"predates the hook or the hook is disabled, run "
                        f"`{_prefix()} {'backup --if-due' if name == 'backup' else 'consolidate'}` manually.",
                        key=key,
                    )
                )
                continue
            if days > warn_days:
                checks.append(
                    _check(
                        f"operational-health-{name}",
                        "warn",
                        f"last_{name}: {ts_or_err} ({days:.1f}d ago, more than "
                        f"{warn_days:.1f}d / 2x cadence overdue). Maintenance may not "
                        f"be running on the session-start hook.",
                        key=key,
                        last_value=ts_or_err,
                        days_ago=round(days, 1),
                        warn_days=round(warn_days, 1),
                    )
                )
            else:
                # "within warning threshold" (not "within cadence"): the pass
                # threshold is 2x the real cadence, so a value between 1x and
                # 2x may already be past the writer's --if-due gate. Phrase the
                # status as healthy (under the 2x warn line) without implying
                # the cadence tick is fully current (PRR-007).
                checks.append(
                    _check(
                        f"operational-health-{name}",
                        "pass",
                        f"last_{name}: {ts_or_err} ({days:.1f}d ago, under the "
                        f"{warn_days:.1f}d warning threshold).",
                        key=key,
                        last_value=ts_or_err,
                        days_ago=round(days, 1),
                    )
                )
    finally:
        conn.close()
    return checks


def _check_inject_switch() -> dict:
    """Issue #110 (P0-5): surface the ZMEM_INJECT kill-switch state so a
    confused operator sees immediately why nothing is being injected.

    Same parsing as every kill-switch caller (only the literal ``0``
    disables — the ZMEM_QUERY_CONTEXT convention). Read-only; no store
    access. WARN, not fail: a deliberately flipped switch is an operator
    choice, not an installation defect.
    """
    disabled = os.environ.get("ZMEM_INJECT", "1").strip() == "0"
    if disabled:
        return _check(
            "inject-switch",
            "warn",
            "passive injection DISABLED (ZMEM_INJECT=0) — the recall hooks, "
            "SessionStart (incl. Tier 0), Hermes prefetch/reflect "
            "session_start and MCP session_start emit nothing and log "
            "status=silent reason=disabled; capture paths still write",
            env="ZMEM_INJECT=0",
        )
    return _check(
        "inject-switch",
        "pass",
        "passive injection enabled (ZMEM_INJECT unset or not 0)",
    )


# Windows error codes that surface as FileNotFoundError although the path
# may exist: a network host that cannot be reached. An unknown share or an
# unmapped drive (bad net name, bad path) still reads as absent.
_UNREACHABLE_WINERRORS = frozenset({53})


def _probe_path(path: object) -> tuple[str, str | None, bool]:
    """Classify a host path as ("absent", None, False), ("unreadable", detail,
    False) or ("present", None, is_directory).

    Built on ``os.stat``, never on ``Path.is_dir`` or ``Path.exists``: those
    raise on a permission error before Python 3.14 and return False from 3.14
    on, so a guard written on them either crashes doctor or reports an
    inaccessible host path as not installed, depending on the interpreter.
    ``os.stat`` raises on every supported version, and the kind of failure is
    classified here once for every probe in this report."""
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError as exc:
        # Windows raises "file not found" for a network host that cannot be
        # reached (see _UNREACHABLE_WINERRORS): the share may exist and merely
        # be offline, so that is not "absent".
        if getattr(exc, "winerror", None) in _UNREACHABLE_WINERRORS:
            return "unreadable", f"{type(exc).__name__}: {exc}", False
        return "absent", None, False
    except NotADirectoryError:
        return "absent", None, False
    except OSError as exc:
        return "unreadable", f"{type(exc).__name__}: {exc}", False
    return "present", None, _stat.S_ISDIR(mode)


def _effective_claude_config_dir(home: Path) -> tuple[Path, str | None]:
    """The effective Claude configuration root, and an error when the
    configured value cannot be resolved to a path (it is never allowed to
    raise into the report)."""
    # Whitespace-only counts as unset, and the retention advice keys off
    # the same predicate, so inspection and advice never disagree.
    configured = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if not configured:
        return Path(home) / ".claude", None
    try:
        return Path(configured).expanduser(), None
    except RuntimeError as exc:
        # An override naming a home that cannot be resolved (~unknown-user).
        return Path(configured), f"{type(exc).__name__}: {exc}"


def _check_claude_native_memory(home: Path) -> dict:
    inspected: list[dict] = []
    if _bool_env("CLAUDE_CODE_DISABLE_AUTO_MEMORY"):
        return _check(
            "claude-native-memory",
            "pass",
            "Claude native memory is disabled via CLAUDE_CODE_DISABLE_AUTO_MEMORY.",
            inspected=inspected,
        )

    settings_dir, resolve_error = _effective_claude_config_dir(home)
    if resolve_error is not None:
        return _check(
            "claude-native-memory",
            "warn",
            "CLAUDE_CONFIG_DIR could not be resolved to a path; Claude native "
            "memory was not inspected.",
            inspected=inspected,
            error=resolve_error,
        )
    state, unreadable, _is_directory = _probe_path(settings_dir)
    if state == "absent":
        return _check(
            "claude-native-memory",
            "skip",
            "not applicable - no Claude Code installation detected",
            inspected=inspected,
        )
    if state == "unreadable":
        # Present but not inspectable is not "not installed": reporting it as
        # a skip would clear a machine whose settings could not be read.
        return _check(
            "claude-native-memory",
            "warn",
            "the Claude Code configuration directory could not be inspected; "
            "Claude native memory was not determined",
            inspected=[{"path": _display_path(settings_dir), "status": unreadable}],
        )
    if not _is_directory:
        # Something other than a directory stands at the root: there are no
        # settings to read and nothing to disable.
        return _check(
            "claude-native-memory",
            "skip",
            "not applicable - no Claude Code installation detected",
            inspected=inspected,
        )

    for name in ("settings.json", "settings.local.json"):
        path = settings_dir / name
        data, err = _load_json(path)
        inspected.append({"path": _display_path(path), "status": err or "ok"})
        if isinstance(data, dict) and data.get("autoMemoryEnabled") is False:
            return _check(
                "claude-native-memory",
                "pass",
                f"Claude native memory is disabled in {name}.",
                inspected=inspected,
            )
        if isinstance(data, dict) and data.get("autoMemoryEnabled") is True:
            return _check(
                "claude-native-memory",
                "fail",
                f"Claude native memory is explicitly enabled in {name}; disable it for ZMem cutover.",
                inspected=inspected,
            )

    return _check(
        "claude-native-memory",
        "fail",
        "Claude native memory still looks enabled; set autoMemoryEnabled=false or CLAUDE_CODE_DISABLE_AUTO_MEMORY=1.",
        inspected=inspected,
    )


def _codex_path_key(path: str | Path) -> str:
    """Comparison key for Codex project and hook paths (_norm_key's case rule)."""
    return _norm_key(os.path.abspath(str(path)))


def _codex_entry_state(entry) -> str | None:
    """"disabled", "approved" or None for one hooks.state entry."""
    if not isinstance(entry, dict):
        return None
    enabled = entry.get("enabled", True)
    if enabled is False:
        return "disabled"
    trusted_hash = entry.get("trusted_hash")
    if enabled is True and isinstance(trusted_hash, str) and trusted_hash:
        return "approved"
    return None


def _lookup_project_trust(codex_cfg: dict, project: Path) -> str | None:
    projects = codex_cfg.get("projects")
    if not isinstance(projects, dict):
        return None
    target = _codex_path_key(project)
    for raw_key, value in projects.items():
        if _codex_path_key(raw_key) == target and isinstance(value, dict):
            trust = value.get("trust_level")
            return trust if isinstance(trust, str) else None
    return None


def _hook_state_for_repo(codex_cfg: dict, repo_root: Path) -> list[str]:
    hooks = codex_cfg.get("hooks")
    if not isinstance(hooks, dict):
        return []
    state = hooks.get("state")
    if not isinstance(state, dict):
        return []
    repo_key = _codex_path_key(repo_root)
    hits = []
    for key, entry in state.items():
        if _codex_entry_state(entry) != "approved":
            continue
        # {source}:{event}:{group}:{handler}. Only an absolute source is a
        # path; a plugin source is "{plugin_id}:{path in plugin}".
        parts = str(key).rsplit(":", 3)
        source = parts[0] if len(parts) == 4 else str(key)
        if not os.path.isabs(source):
            continue
        path = Path(os.path.abspath(source))
        if repo_key in (_codex_path_key(p) for p in (path, *path.parents)):
            hits.append(str(key))
    return hits


def _check_codex_memory_and_trust(
    home: Path, project: Path, repo_root: Path
) -> list[dict]:
    checks: list[dict] = []
    codex_home = _codex_home(home)
    config_path = codex_home / "config.toml"
    cfg, config_error = _load_toml(config_path)
    if config_error is not None:
        return [
            _check(
                check_id,
                "warn",
                f"Codex config.toml is unreadable or malformed: {config_path}: "
                f"{config_error}",
                config_path=_display_path(config_path),
                codex_home=_display_path(codex_home),
                error=config_error,
            )
            for check_id in ("codex-native-memory", "codex-hook-trust")
        ]
    if cfg is None:
        checks.append(
            _check(
                "codex-native-memory",
                "warn",
                "No Codex config.toml was found for read-only inspection.",
                config_path=_display_path(config_path),
                codex_home=_display_path(codex_home),
            )
        )
        checks.append(
            _check(
                "codex-hook-trust",
                "skip",
                "No Codex config.toml was found; project trust/hook approval could not be inspected.",
                config_path=_display_path(config_path),
                codex_home=_display_path(codex_home),
            )
        )
        return checks

    features = cfg.get("features") if isinstance(cfg, dict) else {}
    memories = cfg.get("memories") if isinstance(cfg, dict) else {}
    feature_memories = (
        bool(features.get("memories")) if isinstance(features, dict) else False
    )
    use_memories = (
        bool(memories.get("use_memories")) if isinstance(memories, dict) else False
    )
    generate_memories = (
        bool(memories.get("generate_memories")) if isinstance(memories, dict) else False
    )
    memory_enabled = feature_memories or use_memories or generate_memories

    if memory_enabled:
        checks.append(
            _check(
                "codex-native-memory",
                "fail",
                "Codex native memories still look enabled in config.toml; disable them before using ZMem as the sole durable memory system.",
                config_path=_display_path(config_path),
                codex_home=_display_path(codex_home),
                feature_memories=feature_memories,
                use_memories=use_memories,
                generate_memories=generate_memories,
            )
        )
    else:
        checks.append(
            _check(
                "codex-native-memory",
                "pass",
                "Codex native memories look disabled in config.toml.",
                config_path=_display_path(config_path),
                codex_home=_display_path(codex_home),
                feature_memories=feature_memories,
                use_memories=use_memories,
                generate_memories=generate_memories,
            )
        )

    trust_level = _lookup_project_trust(cfg, project)
    # Issue #127: the stale repo-local <repo>/.codex/hooks.json probe is gone.
    # The repo never shipped a repo-local Codex adapter; the shipped plugin's
    # manifest trust is reported by _check_codex_manifest_trust.
    hook_state_hits = _hook_state_for_repo(cfg, repo_root)
    if trust_level == "trusted":
        status = "pass"
        summary = "Codex project trust is present."
    elif trust_level:
        status = "warn"
        summary = f"Codex project trust is {trust_level!r}; trusted is recommended before hook-based cutover."
    else:
        status = "warn"
        summary = "Codex project trust is not recorded in config.toml; trust the project before enabling hooks."

    checks.append(
        _check(
            "codex-hook-trust",
            status,
            summary,
            config_path=_display_path(config_path),
            codex_home=_display_path(codex_home),
            project=_display_path(project),
            trust_level=trust_level,
            approved_hook_entries=len(hook_state_hits),
        )
    )
    return checks


def _check_namespace(project: Path) -> dict:
    if not project.exists():
        return _check(
            "canonical-namespace",
            "fail",
            f"Project path does not exist: {project}",
            project=_display_path(project),
        )
    try:
        namespace = host.resolve_namespace(project)
    except Exception as exc:
        return _check(
            "canonical-namespace",
            "fail",
            f"Could not resolve project namespace: {type(exc).__name__}: {exc}",
            project=_display_path(project),
        )
    return _check(
        "canonical-namespace",
        "pass",
        f"Canonical namespace: {namespace}",
        project=_display_path(project),
        namespace=namespace,
    )


def _check_surfaces(repo_root: Path) -> dict:
    required = {
        "claude_plugin": [
            repo_root / ".claude-plugin" / "plugin.json",
            repo_root / "hooks" / "hooks.claude.json",
        ],
        # Issue #108 recurrence sweep: the Codex plugin surface was invisible
        # to doctor while codex-cli silently ignored its hooks (the manifest
        # ./ defect) — a missing codex surface must now be a doctor failure,
        # not a blind spot.
        "codex_plugin": [
            repo_root / ".codex-plugin" / "plugin.json",
            repo_root / "hooks" / "hooks.codex.json",
        ],
        "zcode_plugin": [
            repo_root / ".zcode-plugin" / "plugin.json",
            repo_root / "hooks" / "hooks.zcode.json",
        ],
        "memory_skill": [
            repo_root / "skills" / "memory" / "SKILL.md",
        ],
    }
    # Issue #127: the optional-Codex era is over — the repo-local .codex/
    # adapter files were never shipped and the Codex plugin surfaces above
    # are required. No optional group, no codex_adapter_optional detail, and
    # no summary text that says Codex adapter files are absent from the repo.
    details = {}
    missing_required = []
    for key, files in required.items():
        present = [p for p in files if p.exists()]
        details[key] = {
            "required": [_display_path(p) for p in files],
            "present": [_display_path(p) for p in present],
        }
        if len(present) != len(files):
            missing_required.append(key)

    if missing_required:
        status = "fail"
        summary = (
            f"Required host surfaces are missing: {', '.join(missing_required)}. "
            "A tree predating the 0.18.0 codex_plugin surface reports this by "
            "design — refresh the tree to the current release."
        )
    else:
        status = "pass"
        summary = (
            "Claude, Codex, and ZCode plugin surfaces plus the memory skill "
            "are present."
        )

    return _check("host-surfaces", status, summary, surfaces=details)


# Per-registry warning cap for _check_plugin_registries (PR #468 review
# finding A2): a registry full of purged caches must not balloon the JSON
# report — the first N warnings are recorded, the remainder are counted.
_REGISTRY_WARNING_CAP = 20
# Filesystem-probe budget (PR #468 finding F-005): Path.exists() on a
# dead UNC / disconnected-drive path can block in os.stat for seconds per
# probe on Windows. Probing is capped per registry; past the budget the
# dangling check is skipped and disclosed (probe_budget_exhausted) — field
# checks (name/version/install_path string validation) still run for every
# entry because they are pure string checks.
_REGISTRY_PROBE_BUDGET = 200


def _normalize_registry_entries(host_name: str, document) -> list[dict]:
    """Issue #127: project a codec-validated host registry onto the common
    ``{key, name, version, install_path}`` entry shape. Claude v2 keys
    ``plugins`` by plugin name (records carry ``installPath``); ZCode v1
    lists records that carry ``name`` + ``installPath``."""
    entries: list[dict] = []
    plugins = document.get("plugins") if isinstance(document, dict) else None
    if host_name == "claude" and isinstance(plugins, dict):
        for plugin_name, records in plugins.items():
            if not isinstance(records, list):
                continue
            for index, record in enumerate(records):
                if isinstance(record, dict):
                    entries.append(
                        {
                            "key": f"{plugin_name}[{index}]",
                            "name": plugin_name,
                            "version": record.get("version"),
                            "install_path": record.get("installPath"),
                        }
                    )
    elif host_name == "zcode" and isinstance(plugins, list):
        for index, record in enumerate(plugins):
            if isinstance(record, dict):
                # PR #468 review finding A4: the #185 lane accepts
                # entry.get("id") or entry.get("name"); the projection must
                # not be stricter than its sibling for the same records.
                entries.append(
                    {
                        "key": f"plugins[{index}]",
                        "name": record.get("id") or record.get("name"),
                        "version": record.get("version"),
                        "install_path": record.get("installPath"),
                    }
                )
    return entries


def _check_plugin_registries(home: Path, repo_root: Path) -> dict:
    """Issue #127: read-only plugin-registry diagnostics.

    Reads the Claude and ZCode installed-plugin registries through the same
    #184 strict codecs as the install-skew checks, then validates every
    projected entry's ``name``, ``version``, and ``install_path`` — a
    dangling install path (an uninstall or cache purge that left the registry
    entry behind) warns here. Missing registries skip; a warning NEVER flips
    ``host-surfaces`` to fail and NEVER flips ``report.ok``. Codex installs
    from the checkout (``registry="checkout"``, validating
    ``.codex-plugin/plugin.json``); Hermes is deployed by provider or
    compatibility configuration (``registry="provider-or-compatibility-config"``)
    and makes no cache-path claim.
    """
    targets = (
        ("claude", _effective_claude_config_dir(home)[0] / "plugins" / "installed_plugins.json"),
        ("zcode", home / ".zcode" / "cli" / "plugins" / "installed_plugins.json"),
    )
    registries: dict[str, dict] = {}
    any_present = False
    claude_root, claude_resolve_error = _effective_claude_config_dir(home)
    for host_name, path in targets:
        record: dict = {
            "path": _display_path(path),
            "status": "skip",
            "warnings": [],
        }
        if host_name == "claude" and claude_resolve_error is not None:
            # The literal, unexpanded value is probed by nothing: an
            # unresolvable root is reported, never read as "not present".
            any_present = True
            record["status"] = "warn"
            record["warnings"].append({
                "kind": "configuration-root-unresolvable",
                "reason": _display_path(claude_resolve_error),
            })
            registries[host_name] = record
            continue
        # Tri-state: a registry that cannot be read is not an absent one.
        state, unreadable, _is_directory = _probe_path(path)
        if state == "unreadable":
            any_present = True
            record["status"] = "warn"
            record["warnings"].append({
                "kind": "registry-unreadable",
                "registry_path": _display_path(path),
                "reason": _display_path(unreadable),
            })
        elif state == "present":
            any_present = True
            if host_registry is None:
                record["status"] = "warn"
                record["warnings"].append(
                    {
                        "kind": "registry-unreadable",
                        "registry_path": _display_path(path),
                        "reason": "host_registry module unavailable",
                    }
                )
            else:
                try:
                    _schema, document = host_registry.load_host_registry(
                        path, host_name
                    )
                except Exception as exc:  # never let host state crash doctor
                    record["status"] = "warn"
                    record["warnings"].append(
                        {
                            "kind": "registry-unreadable",
                            "registry_path": _display_path(path),
                            "reason": _display_path(f"{exc}"),
                        }
                    )
                else:
                    # Review findings A1/A2 (PR #468 swarm review) + F-003/
                    # F-005 (pr468-20261114-full): the per-entry loop is the
                    # same semi-trusted-input class as the #185 lane, so it
                    # runs under the same never-let-host-state-crash-doctor
                    # backstop; recorded warnings are capped AND every
                    # registry-controlled string is length-capped (the
                    # warning count cap bounds entries, not bytes — a 5MB
                    # plugin name must not amplify into the report); and the
                    # exists() probe is budgeted (a dead-UNC path can block
                    # in os.stat for seconds on Windows, so probing is
                    # bounded per registry with the truncation disclosed).
                    overflow = 0
                    probes = 0
                    probe_budget_exhausted = False
                    entries = _normalize_registry_entries(host_name, document)
                    for entry in entries:
                        try:
                            name = entry["name"]
                            version = entry["version"]
                            install_path = entry["install_path"]
                            base = {
                                "registry_path": _display_path(path),
                                "name": (
                                    _display_path(name)
                                    if isinstance(name, str)
                                    else None
                                ),
                                "version": (
                                    _display_path(version)
                                    if isinstance(version, str)
                                    else None
                                ),
                            }
                            key = _display_path(entry["key"])
                            if not isinstance(name, str) or not name:
                                warning = dict(
                                    base,
                                    kind="invalid-entry-field",
                                    field="name",
                                    entry=key,
                                )
                            elif not isinstance(version, str) or not version:
                                warning = dict(
                                    base,
                                    kind="invalid-entry-field",
                                    field="version",
                                    entry=key,
                                )
                            elif (
                                not isinstance(install_path, str)
                                or not install_path
                            ):
                                warning = dict(
                                    base,
                                    kind="invalid-entry-field",
                                    field="install_path",
                                    entry=key,
                                )
                            elif probes >= _REGISTRY_PROBE_BUDGET:
                                # F-005: the filesystem probe is the only
                                # unbounded-cost step; past the budget the
                                # dangling check is skipped and disclosed
                                # (field checks above stay complete — they
                                # are pure string checks).
                                probe_budget_exhausted = True
                                warning = None
                            else:
                                probes += 1
                                resolved = Path(install_path)
                                if not resolved.is_absolute():
                                    resolved = home / resolved
                                if resolved.exists():
                                    warning = None
                                else:
                                    warning = dict(
                                        base,
                                        kind="dangling-install-path",
                                        install_path=_display_path(install_path),
                                    )
                        except Exception:  # A1: EACCES etc. must not crash
                            warning = dict(
                                {
                                    "registry_path": _display_path(path),
                                    "name": None,
                                    "version": None,
                                },
                                kind="entry-uninspectable",
                                entry=_display_path(entry.get("key", "?")),
                            )
                        if warning is None:
                            continue
                        if len(record["warnings"]) < _REGISTRY_WARNING_CAP:
                            record["warnings"].append(warning)
                        else:
                            overflow += 1
                    if overflow:
                        record["overflow_warnings"] = overflow
                    if probe_budget_exhausted:
                        record["probe_budget_exhausted"] = True
                    record["status"] = "warn" if record["warnings"] else "pass"
        registries[host_name] = record

    # Codex installs from the checkout: validate the shipped manifest parse
    # (a MISSING manifest is host-surfaces' failure domain, not this check's).
    checkout_warnings: list[dict] = []
    codex_manifest = repo_root / ".codex-plugin" / "plugin.json"
    codex_valid = False
    if codex_manifest.exists():
        try:
            parsed = json.loads(codex_manifest.read_text(encoding="utf-8"))
            codex_valid = isinstance(parsed, dict)
        except (OSError, UnicodeError, ValueError):
            codex_valid = False
        if not codex_valid:
            checkout_warnings.append(
                {
                    "kind": "invalid-checkout-manifest",
                    "registry_path": _display_path(codex_manifest),
                    "name": "zmem",
                }
            )
    codex_detail = {
        "registry": "checkout",
        "manifest": _display_path(codex_manifest),
        "present": codex_manifest.exists(),
        "valid": codex_valid,
    }

    warning_count = sum(len(r["warnings"]) for r in registries.values())
    warning_count += sum(
        r.get("overflow_warnings", 0) for r in registries.values()
    )
    warning_count += len(checkout_warnings)
    if not any_present and not checkout_warnings:
        # PR #468 review finding A3: an invalid checkout manifest must not be
        # buried by the no-registries skip (skip requires no registries AND
        # no checkout findings).
        status = "skip"
        summary = (
            "No Claude or ZCode plugin registry is present for inspection."
        )
    elif warning_count:
        status = "warn"
        summary = (
            f"Plugin registries carry {warning_count} warning(s): dangling "
            "install paths, invalid entries, or unreadable registries "
            "(see details)."
        )
    else:
        status = "pass"
        summary = (
            "Plugin registries are readable and every recorded install path "
            "exists."
        )

    return _check(
        "plugin-registries",
        status,
        summary,
        registries=registries,
        checkout_warnings=checkout_warnings,
        codex=codex_detail,
        hermes={
            "registry": "provider-or-compatibility-config",
            "cache_path": None,
        },
    )


def _check_served_drift(repo_root: Path) -> dict:
    """Issue #107 (Workstream A PR 2): served tree vs release-manifest.json.

    Version strings cannot identify served code (three materially different
    trees can share one manifest version); this check recomputes the content
    hashes of the runtime surface over the tree doctor itself lives in — the
    same tree the launcher resolves — and compares against the committed
    release manifest.

    Severity is DELIBERATELY warn, never fail: the issue scopes drift to
    report-only, and "fail" would flip doctor's exit code and break the
    never-fails-the-hook-path contract (acceptance criterion 2). skip never
    counts as fail, so a tree without a manifest (pre-0.17.0 served trees,
    dev checkouts) also keeps exit 0.
    """
    if drift is None:
        return _check(
            "served-drift",
            "skip",
            "Served-tree drift check unavailable: drift.py is missing from "
            "this tree (pre-0.17.0 served tree or partial mirror).",
        )
    try:
        result = drift.evaluate(repo_root)
    except Exception:
        return _check(
            "served-drift",
            "skip",
            "Served-tree drift check could not run (unexpected error).",
        )
    status = result.get("status")
    if status == "drifted":
        n = result.get("differing_count", 0)
        differing = result.get("differing", [])
        preview = ", ".join(differing[:10])
        return _check(
            "served-drift",
            "warn",
            f"Served tree DRIFTED from release {result.get('version') or '?'} "
            f"— {n} runtime file(s) differ (served {result.get('served')} vs "
            f"release {result.get('release')}); first differing: {preview}.",
            version=result.get("version"),
            served=result.get("served"),
            release=result.get("release"),
            files_compared=result.get("files_compared"),
            differing_count=n,
            differing=differing,
        )
    if status == "matched":
        return _check(
            "served-drift",
            "pass",
            f"Served tree matches release manifest "
            f"({result.get('files_compared')} files, digest "
            f"{result.get('served')}).",
            version=result.get("version"),
            served=result.get("served"),
            release=result.get("release"),
            files_compared=result.get("files_compared"),
        )
    # unknown: manifest absent OR present-but-corrupt. These are DIFFERENT
    # operator situations and must not render identically: a corrupt manifest
    # means the served cache mirror itself is damaged — say so loudly (warn),
    # while an absent manifest is the benign pre-0.17.0 / dev-checkout case
    # (skip).
    if result.get("manifest_status") == "corrupt":
        return _check(
            "served-drift",
            "warn",
            "release-manifest.json is PRESENT but unreadable/corrupt "
            "(failed its algorithm or digest integrity gate) — this served "
            "cache mirror is damaged; force a refresh per README Upgrade.",
            served=result.get("served"),
        )
    return _check(
        "served-drift",
        "skip",
        "No release-manifest.json in this tree — cannot compare served code "
        "to a release (pre-0.17.0 served tree, or a checkout without one).",
        served=result.get("served"),
    )


# Issue #71 B: the MemoryProvider ABC hooks the zmem provider actually
# implements (diffed against hermes-plugin/__init__.py). The manifest's
# `hooks:` list must be a subset of these — Hermes' plugin doctor reports
# declared-vs-registered drift, so an invented name here is exactly the
# "3-line stub" class of bug this check exists to catch.  Issue #163 adds
# the three provider-mode callbacks (registered in a fixed order only when
# zmem is the active provider).
_HERMES_PROVIDER_HOOKS = {
    "prefetch",
    "queue_prefetch",
    "sync_turn",
    "on_session_end",
    "on_pre_compress",
    "on_memory_write",
    "post_tool_call",
    "pre_llm_call",
    "pre_verify",
}


def _parse_simple_yaml(path: Path) -> dict:
    """Minimal manifest reader for plugin.yaml: top-level `key: value` scalars
    plus one flat `key:` list block (`hooks:`/`tags:`). Prefer real YAML when
    the package is importable; the fallback keeps the check working on
    stdlib-only boxes instead of failing the whole surface check."""
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(text)
        if isinstance(data, dict):
            return data
    except ImportError:
        pass
    except Exception:
        return {}
    out: dict = {}
    current_list: str | None = None
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indented = raw_line[:1] in (" ", "\t") or raw_line.startswith("- ")
        stripped = raw_line.strip()
        if indented and current_list and stripped.startswith("- "):
            out[current_list].append(stripped[2:].strip())
            continue
        if ":" in stripped and not indented:
            key, _, value = stripped.partition(":")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if value:
                out[key] = value
                current_list = None
            else:
                out[key] = []
                current_list = key
    return out


def _check_second_stores(
    resolved_store: Path, extra_candidates: list[Path] | None = None
) -> dict:
    """Issue #71 E: detect leftover second stores on the known host paths and
    FAIL when any live row is missing from the canonical store (the cutover
    blocker from the field report: `.zcode/memory/store.sqlite` kept 349 live
    rows after the canonical cutover).

    Candidates are the SAME alternates host.py's resolution chain knows:
    `~/.zcode/memory/store.sqlite` (legacy manual install) and
    `~/.zcode/cli/plugins/data/*zmem*/store.sqlite` (pre-box-wide plugin
    dirs), plus env-pointed plugin-data stores that are not the canonical
    path. Read-only (`mode=ro`): a candidate store is opened, its live-row
    count taken, and its id set diffed against the canonical store — a fail
    here means the cutover would strand memory. A fully-contained second
    store is a `warn` (stale copy; `promote-store --from` retires it)."""
    canonical = Path(resolved_store)
    candidates: list[Path] = [
        Path.home() / ".zcode" / "memory" / "store.sqlite",
    ]
    try:
        data_dir = Path.home() / ".zcode" / "cli" / "plugins" / "data"
        candidates.extend(
            p for p in data_dir.glob("*zmem*/store.sqlite") if p.is_file()
        )
    except OSError:
        pass
    for var in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA"):
        raw = os.environ.get(var, "").strip()
        if raw:
            p = Path(raw)
            candidates.append(p / "store.sqlite" if p.suffix != ".sqlite" else p)
    # Injectable candidates (tests / future host probes); real paths only.
    candidates.extend(extra_candidates or [])
    seen: set[str] = set()
    extra: list[Path] = []
    for p in candidates:
        key = str(p.resolve()).lower() if p.exists() else str(p).lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if p.exists() and p.resolve() != canonical.resolve():
                extra.append(p)
        except OSError:
            continue
    details: dict = {"canonical": _display_path(canonical), "second_stores": []}
    if not extra:
        return _check(
            "second-stores",
            "skip",
            "No leftover second store on the known host paths.",
            **details,
        )

    # Issue #245: classify against ALL canonical rows, not just live ones.
    # A second-store row that canonical holds as a TOMBSTONE is not stranded
    # — promote-store refuses to resurrect it by design — so it must never
    # drive the cutover-blocking FAIL. Only ids absent from canonical
    # entirely are real stranding.
    canonical_live_ids: set[str] | None = None
    canonical_all_ids: set[str] | None = None
    if canonical.exists():
        conn = _open_store_ro(canonical)
        if conn is not None:
            try:
                canonical_live_ids = {
                    r[0]
                    for r in conn.execute(
                        "SELECT id FROM memory WHERE superseded_at IS NULL"
                    )
                }
                canonical_all_ids = {
                    r[0] for r in conn.execute("SELECT id FROM memory")
                }
            except sqlite3.Error:
                canonical_live_ids = None
                canonical_all_ids = None
            finally:
                conn.close()

    results: list[dict] = []
    worst = "skip"
    unique_total = 0
    tombstoned_total = 0
    for p in extra:
        entry: dict = {"path": _display_path(p)}
        live = 0
        ids: set[str] = set()
        conn = _open_store_ro(p)
        if conn is None:
            entry["error"] = "store unreadable read-only"
            entry["status"] = "warn"
            results.append(entry)
            if worst == "skip":
                worst = "warn"
            continue
        try:
            rows = conn.execute(
                "SELECT id FROM memory WHERE superseded_at IS NULL"
            ).fetchall()
            live = len(rows)
            ids = {r[0] for r in rows}
        except sqlite3.Error as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
            entry["status"] = "warn"
            results.append(entry)
            if worst == "skip":
                worst = "warn"
            continue
        finally:
            conn.close()
        entry["live_rows"] = live
        if canonical_all_ids is None:
            entry["missing_in_canonical"] = "unknown (canonical store unreadable)"
            entry["status"] = "warn" if live else "skip"
        else:
            missing_ids = ids - canonical_all_ids
            tombstoned_ids = (ids & canonical_all_ids) - (canonical_live_ids
                                                          or set())
            missing = len(missing_ids)
            tombstoned = len(tombstoned_ids)
            unique_total += missing
            tombstoned_total += tombstoned
            entry["missing_in_canonical"] = missing
            entry["tombstoned_in_canonical"] = tombstoned
            # Issue #245: tombstoned-in-canonical rows are informational
            # (retire the store when convenient) — only genuinely absent
            # ids strand on cutover.
            entry["status"] = ("fail" if missing
                               else ("warn" if live or tombstoned else "skip"))
        results.append(entry)

    statuses = {e["status"] for e in results}
    worst = "fail" if "fail" in statuses else "warn" if "warn" in statuses else "skip"

    # Issue #245 comment: the human summary carries a PER-PATH breakdown so
    # a multi-store report cannot be misattributed to the first store. Full
    # displayed paths, never basenames — every real candidate is named
    # store.sqlite, so basenames would collide (swarm-pr-review PRR-002).
    def _breakdown() -> str:
        parts = []
        for e in results:
            name = str(e.get("path", "?"))
            miss = e.get("missing_in_canonical")
            tomb = e.get("tombstoned_in_canonical")
            if isinstance(miss, int):
                parts.append(
                    f"{name}: {miss} absent, "
                    f"{tomb if isinstance(tomb, int) else 0} "
                    f"tombstoned-in-canonical, {e.get('live_rows', 0)} live"
                )
            elif "error" in e:
                parts.append(f"{name}: unreadable")
            else:
                parts.append(f"{name}: canonical unreadable")
        return "; ".join(parts)

    details["second_stores"] = results
    if worst == "fail":
        return _check(
            "second-stores",
            "fail",
            f"{unique_total} live row(s) exist OUTSIDE the canonical store "
            f"({_display_path(canonical)}) — cutover would strand them. Run "
            "`promote-store --from <path>` to merge them in, then retire the "
            "second store; also disable the old host's native memory (see "
            "the claude-native-memory / codex-native-memory checks). "
            f"Per store — {_breakdown()}.",
            **details,
        )
    if worst == "warn":
        tomb_note = (
            f" {tombstoned_total} row(s) are tombstoned in canonical "
            "(already superseded there; nothing to promote)."
            if tombstoned_total else ""
        )
        # PRR-010 (swarm-pr-review): when the canonical store was unreadable
        # the containment claim is unverifiable — never assert it as fact.
        unverified = any(
            e.get("missing_in_canonical")
            == "unknown (canonical store unreadable)"
            for e in results)
        warn_head = (
            "A leftover second store exists but containment could NOT be "
            "verified (the canonical store is unreadable); check it before "
            "any cutover." if unverified else
            "A leftover second store exists but every live row is already "
            "in the canonical store (live or tombstoned); retire it when "
            "convenient.")
        return _check(
            "second-stores",
            "warn",
            f"{warn_head}{tomb_note} Per store — {_breakdown()}.",
            **details,
        )
    return _check(
        "second-stores",
        "skip",
        "Second-store candidates found but none are readable/live.",
        **details,
    )


def _version_tuple(value) -> tuple | None:
    """Strict major.minor.patch -> (int, int, int); None when nonconforming.

    A nonconforming version is malformed registry data (issue #185) and
    follows the WARN rule; pre-release/build suffixes are not accepted.
    """
    if not isinstance(value, str):
        return None
    parts = value.split(".")
    if len(parts) != 3:
        return None
    out = []
    for part in parts:
        if not part.isdigit() or not part.isascii():
            return None
        try:
            out.append(int(part))
        except ValueError:
            # CPython 3.11+ refuses int() conversion of very long digit
            # strings; a hostile/corrupt registry must WARN, not abort.
            return None
    return tuple(out)


def _snake_event(name: str) -> str:
    """CamelCase hook event -> lower snake case (PreToolUse -> pre_tool_use).

    An underscore is inserted only at a lowercase->uppercase boundary, so
    digit-leading or digit-adjacent names stay stable ("2FA" -> "2fa",
    "OAuth2" -> "oauth2"; issue #185 review PRR-013).
    """
    out = []
    prev = ""
    for ch in name:
        if ch.isupper() and prev.islower():
            out.append("_")
        out.append(ch.lower())
        prev = ch
    return "".join(out)


def _norm_key(path: str | Path) -> str:
    """Comparison key for hooks file paths.

    ``Path`` collapses ``//`` and ``/./``; ``normcase`` folds case and slashes
    on Windows only. This is looser than Codex, which compares the exact text,
    so doctor can accept another spelling of the same path that Codex does not.
    """
    return os.path.normcase(str(Path(path)))


def _host_registry_status(
    host: str, path: Path, detail_error=None, reason: str | None = None
) -> dict:
    if detail_error is not None:
        error_text = _display_path(f"{detail_error}")
        return _check(
            "host-registry",
            "warn",
            f"host-registry {host} registry unreadable: {error_text}",
            host=host,
            path=_display_path(path),
            error=error_text,
        )
    return _check(
        "host-registry",
        "skip",
        f"host-registry {host} registry not present for inspection.",
        host=host,
        path=_display_path(path),
        reason=reason or "missing",
    )


def _load_marketplace_version(raw_path, home: Path):
    """Return (version_tuple, error) for a registry entry's marketplacePath.

    Absolute paths are used as-is; relative paths resolve against home
    (mirroring the fixture layout and host behavior). error is None on
    success.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, f"marketplacePath is not a usable path: {raw_path!r}"
    path = Path(raw_path)
    if not path.is_absolute():
        path = home / path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return None, f"cannot read marketplace entry {path}: {exc}"
    version = data.get("version") if isinstance(data, dict) else None
    if _version_tuple(version) is None:
        return None, f"marketplace entry {path} has no valid version"
    return _version_tuple(version), None


def _directory_listing(directory: object) -> dict | None:
    """folded name -> (name, is a directory, is a regular file, is a link or
    junction, could not be described), from one ``os.scandir``. Windows
    answers all three from the listing itself, so no file is opened or
    resolved. An unreadable directory yields ``None``; an entry whose type
    could not be read is flagged in its fifth field rather than being
    reported as a missing file.

    On Windows, NTFS preserves case but matches it case-insensitively, so an
    inventory path must find its entry after a case-only rename. The key folds
    ASCII letters only (A-Z to a-z). That is deliberately narrower than full
    Unicode case folding, which would merge names NTFS keeps apart (``ss`` and
    ``ß``, for instance) and count a missing path as present. A non-ASCII name
    is therefore matched exactly, which is the safe direction: it can only
    report a listed non-ASCII path as missing, never a missing one as present.
    On case-sensitive platforms the fold is the identity."""
    listing: dict = {}
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                listing[_fold_name(entry.name)] = _describe_entry(entry)
    except OSError:
        return None
    return listing


def _describe_entry(entry: object) -> tuple:
    """One listing entry as ``(name, is a directory, is a regular file, is a
    link or junction, could not be described)``. The type is read from the
    listing itself; if that read fails the entry is flagged undescribable, not
    typed as a missing file."""
    try:
        attributes = getattr(
            entry.stat(follow_symlinks=False), "st_file_attributes", 0
        )
        return (
            entry.name,
            entry.is_dir(follow_symlinks=False),
            entry.is_file(follow_symlinks=False),
            bool(entry.is_symlink() or attributes & 0x400),
            False,
        )
    except OSError:
        # Not a link and not missing: only the fifth field is set, so the
        # consumer reaches its "unreadable" branch instead of reading the
        # entry as absent and the release as incomplete.
        return (entry.name, False, False, False, True)


def _fold_name(name: str) -> str:
    if os.name != "nt":
        return name
    # ASCII-only: one character maps to one character, so two distinct
    # names can never fold together.
    return "".join(
        chr(ord(char) + 32) if "A" <= char <= "Z" else char for char in name
    )


def _release_lists_file(release_dir: Path, rel: object, listings: dict) -> object:
    """``True`` when the inventory-listed path ``rel`` is a regular file inside
    ``release_dir`` with no link or junction on its way; ``False`` when it is
    absent or not a contained regular file; the string ``"unreadable"`` when a
    directory on its way could not be listed or described, which must be
    reported as such and never as a missing file.

    The containment the per-file ``resolve()`` used to prove is decided
    lexically (absolute paths and parent references are rejected) plus the
    no-links rule: a link inside a release is reported missing rather than
    followed, so nothing outside the release directory is ever counted as
    present."""
    if not isinstance(rel, str) or not rel:
        return False
    relative_path = Path(rel)
    parts = relative_path.parts
    if (relative_path.is_absolute() or relative_path.drive or not parts
            or any(part == ".." or ":" in part for part in parts)):
        return False
    # All inventory paths share one release root, so each directory is listed
    # once: cached listings turn the repeated prefixes into dictionary lookups.
    current = str(release_dir)
    last_index = len(parts) - 1
    for index, part in enumerate(parts):
        # The directory reached is the one the REAL parent names, so a path
        # whose components repeat (file/file) cannot short-cut to the parent.
        entry = listings.get((current, part))
        if entry is None:
            entries = listings.get(current)
            if entries is None:
                entries = _directory_listing(current)
                if entries is None:
                    # The directory holding this component could not be
                    # listed; it is not re-attempted for sibling paths.
                    listings[(current, part)] = "unreadable"
                    return "unreadable"
                listings[current] = entries
            entry = entries.get(_fold_name(part))
            listings[(current, part)] = entry
        if entry == "unreadable":
            return "unreadable"
        if entry is None or entry[3]:
            return False
        if entry[4]:
            return "unreadable"
        if index == last_index:
            return bool(entry[2])
        if not entry[1]:
            return False
        # Step through the entry's real on-disk name so the next listing is
        # of the directory that exists, whatever case the inventory used.
        current = os.path.join(current, entry[0])
    return False


# The name drift.MANIFEST_NAME gives the release inventory; a test holds the
# two equal, because the inventory reader below does not depend on drift.
_RELEASE_MANIFEST_NAME = "release-manifest.json"


def _check_release_directories(home: Path) -> dict:
    """Report empty or incomplete installed host release directories.

    Every finding carries a ``kind``: ``empty``, ``incomplete``, ``unreadable``
    or ``unchecked``. A path that could not be inspected is never reported as
    absent, and never lets the check skip or pass."""
    config_dir, resolve_error = _effective_claude_config_dir(home)
    findings: list[dict] = []
    if resolve_error is not None:
        # Only the Claude root is withheld. The Codex and ZCode caches do not
        # depend on it and are still inspected, so a finding there is not
        # hidden behind a Claude configuration problem.
        findings.append({"host": "claude", "path": None, "version": None,
                         "kind": "unreadable",
                         "reason": f"configuration root unresolvable: {resolve_error}"})
    codex_home = _codex_home(Path(home))
    named = _display_path(codex_home)
    roots = [
        ("codex", codex_home / "plugins" / "cache" / "personal" / "zmem"),
    ]
    if resolve_error is None:
        roots.append(
            ("claude", config_dir / "plugins" / "cache" / "zmem" / "zmem"))
    roots.append(
        ("zcode", Path(home) / ".zcode" / "cli" / "plugins" / "cache" / "zmem" / "zmem"))
    complete: list[dict] = []
    existing_roots = []
    for host_name, root in roots:
        state, unreadable, is_directory = _probe_path(root)
        if state == "present" and is_directory:
            existing_roots.append((host_name, root))
        elif state == "unreadable" or (state == "present" and not is_directory):
            # A cache root that cannot be inspected is a finding, never a
            # reason to skip or to abort the report.
            findings.append(_release_finding(
                host_name, root, "unreadable",
                f"cache root unreadable: {unreadable}" if unreadable
                else "cache root is not a directory"))

    if not existing_roots and not findings:
        return _check(
            "release-directories", "skip",
            "No host plugin cache roots were found for release-directory inspection.",
            codex_home=named,
        )
    if not existing_roots:
        return _check(
            "release-directories", "warn",
            "Host plugin cache roots could not be inspected.",
            offending_count=len(findings), offending=findings,
            complete_count=0, complete=[],
            codex_home=named,
        )

    for host_name, cache_root in existing_roots:
        try:
            versions = sorted(cache_root.iterdir(), key=lambda path: path.name)
        except OSError as exc:
            findings.append(_release_finding(
                host_name, cache_root, "unreadable",
                f"cache root unreadable: {type(exc).__name__}: {exc}"))
            continue
        for release_dir in versions:
            if release_dir.name.startswith(".zmem-refresh-"):
                # A host refresh's own staged directory or retained backup,
                # not a release: never inventoried, never advised for removal.
                continue
            state, unreadable, is_directory = _probe_path(release_dir)
            if state == "absent":
                continue
            if state == "unreadable" or not is_directory:
                if state == "unreadable":
                    findings.append(_release_finding(
                        host_name, release_dir, "unreadable",
                        f"release directory unreadable: {unreadable}"))
                continue
            try:
                entries = list(release_dir.iterdir())
            except OSError as exc:
                findings.append(_release_finding(
                    host_name, release_dir, "unreadable",
                    f"release directory unreadable: {type(exc).__name__}: {exc}"))
                continue
            if not entries:
                findings.append(_release_finding(
                    host_name, release_dir, "empty", "empty release directory"))
                continue

            manifest_state, manifest_detail, manifest = _release_manifest(release_dir)
            if manifest_state == "unreadable":
                # An unreadable manifest is never "incomplete" (that advice
                # says to remove the release) and never a pre-manifest release
                # counted complete.
                findings.append(_release_finding(
                    host_name, release_dir, "unreadable",
                    f"release manifest unreadable: {manifest_detail}"))
                continue
            version = _version_tuple(release_dir.name)
            if (manifest_state == "absent"
                    and version is not None and version < (0, 17, 0)):
                complete.append({
                    "host": host_name,
                    "path": _display_path(release_dir),
                    "version": release_dir.name,
                    "note": "predates the release manifest; judged only for "
                            "emptiness",
                })
                continue
            if manifest_state == "unchecked":
                # Roots, release directories and emptiness were all inspected
                # above; only the inventory cannot be judged.
                findings.append(_release_finding(
                    host_name, release_dir, "unchecked",
                    "release inventory could not be checked: the inventory "
                    "reader did not load"))
                continue
            if manifest is None:
                # Damaged content (malformed) or a missing inventory: not an
                # access failure, so it gets the same advice as a missing file.
                findings.append(_release_finding(
                    host_name, release_dir, "incomplete",
                    "no usable release manifest"))
                continue

            missing: list[str] = []
            unreadable_dirs: list[str] = []
            # One directory listing per directory, not one resolved (opened)
            # path per file: a host with a hundred cached releases lists
            # tens of thousands of files here, and doctor must stay quick.
            listings: dict = {}
            for rel in manifest["files"]:
                outcome = _release_lists_file(release_dir, rel, listings)
                if outcome is True:
                    continue
                if outcome == "unreadable":
                    unreadable_dirs.append(rel)
                else:
                    missing.append(rel)
            if unreadable_dirs:
                findings.append(_release_finding(
                    host_name, release_dir, "unreadable",
                    "a directory holding inventory-listed files could not be listed",
                    unreadable_count=len(unreadable_dirs),
                    unreadable=unreadable_dirs[:5]))
            if missing:
                findings.append(_release_finding(
                    host_name, release_dir, "incomplete",
                    "missing %d inventory-listed file(s)" % len(missing),
                    missing_count=len(missing),
                    missing=missing[:5]))
            if not missing and not unreadable_dirs:
                complete.append({
                    "host": host_name,
                    "path": _display_path(release_dir),
                    "version": release_dir.name,
                })

    if findings:
        return _check(
            "release-directories", "warn",
            "Host plugin cache release directories are empty, unreadable, or incomplete.",
            offending_count=len(findings), offending=findings,
            complete_count=len(complete), complete=complete,
            codex_home=named,
        )
    # A release older than the first shipped manifest has no inventory: it was
    # judged only for emptiness, and the default output says so.
    pre_manifest = any(entry.get("note") for entry in complete)
    return _check(
        "release-directories", "pass",
        "Host plugin cache release directories satisfy their shipped release "
        "inventories."
        + (" Releases that predate the manifest are judged only for emptiness."
           if pre_manifest else ""),
        offending_count=0, offending=[], complete_count=len(complete),
        complete=complete, codex_home=named,
    )


def _release_manifest(release_dir: Path) -> tuple[str, str | None, dict | None]:
    """(state, detail, manifest) for a release's inventory, from ONE read.

    State is ``absent``, ``unreadable`` (the path exists and could not be
    read: a permission or other I/O failure), ``malformed`` (it was read and is
    not a usable inventory), ``unchecked`` (it was read, but the inventory
    reader that defines a usable one did not load) or ``ok``. ``manifest`` is
    set only for ``ok``.

    The file is read exactly once and the gates below are applied to that
    text. ``drift.load_manifest`` re-reads the file and answers ``None`` for
    every one of these states, so it cannot be used here: a permission error
    would be indistinguishable from a damaged inventory."""
    manifest_path = Path(release_dir) / _RELEASE_MANIFEST_NAME
    state, unreadable, is_directory = _probe_path(manifest_path)
    if state == "absent":
        return "absent", None, None
    if state == "unreadable" or is_directory:
        return "unreadable", unreadable or "release manifest is not a regular file", None
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        return "unreadable", f"{type(exc).__name__}: {exc}", None
    except UnicodeError:
        # Undecodable bytes were read: damaged content, not denied access.
        return "malformed", None, None
    if drift is None:
        return "unchecked", None, None
    manifest = _validate_release_manifest(text)
    if manifest is None:
        return "malformed", None, None
    return "ok", None, manifest


def _validate_release_manifest(text: str) -> dict | None:
    """The structural gates of ``drift.load_manifest``, applied to text the
    caller has already read. A test holds the two in step."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    files = data.get("files")
    if not isinstance(files, dict):
        return None
    if not all(isinstance(value, str) for value in files.values()):
        return None
    if data.get("algorithm") != drift.ALGORITHM:
        return None
    if data.get("digest") != drift.aggregate(files):
        return None
    return data


def _release_finding(host_name: str, path: Path, kind: str, reason: str, **details) -> dict:
    return {
        "host": host_name,
        "path": _display_path(path),
        "version": path.name,
        "kind": kind,
        "reason": reason,
        **details,
    }


def _host_install_checks(home: Path, project: Path, repo_root: Path) -> list[dict]:
    """Issue #185: install-skew diagnostics across the Claude/ZCode hosts.

    Reads the host plugin registries via #184's strict codecs, then reports:
    - duplicate-install FAIL when more than one enabled user-scope zmem
      install exists on a host (project-scope pins belong to project-pin);
    - marketplace-skew WARN when an installed cache version differs from the
      marketplace version it points at (ONE check per run; the first
      detected pair names the summary tokens, details carry every pair);
    - project-pin WARN when a project-scoped zmem version is behind the
      enabled user-scope install.
    Missing optional registries SKIP; malformed data WARNs; nothing here
    ever raises or edits host state.
    """
    checks: list[dict] = []
    registries: list[tuple[str, Path, object]] = []
    claude_root, claude_resolve_error = _effective_claude_config_dir(home)
    if claude_resolve_error is not None:
        # Reported here too, not only in the checks that read settings: an
        # unresolvable root never reads as "registry not present".
        checks.append(_host_registry_status(
            "claude", claude_root / "plugins" / "installed_plugins.json",
            detail_error="CLAUDE_CONFIG_DIR could not be resolved to a path; "
                         f"the Claude registry was not inspected: {claude_resolve_error}"))
    targets: list[tuple[str, Path]] = [
        ("zcode", home / ".zcode" / "cli" / "plugins" / "installed_plugins.json"),
    ]
    if claude_resolve_error is None:
        targets.insert(0, (
            "claude", claude_root / "plugins" / "installed_plugins.json"))
    if host_registry is None:
        for host, path in targets:
            checks.append(
                _host_registry_status(
                    host, path, detail_error="host_registry module unavailable"
                )
            )
        # Review PRR-004: the manifest-trust check does not depend on
        # host_registry — a degraded deployment must still surface it.
        checks.append(_check_codex_manifest_trust(home, repo_root))
        return checks

    for host, path in targets:
        if not path.exists():
            checks.append(_host_registry_status(host, path))
            continue
        try:
            schema, document = host_registry.load_host_registry(path, host)
        except host_registry.RegistrySchemaError as exc:
            checks.append(_host_registry_status(host, path, detail_error=exc))
            continue
        except Exception as exc:  # never let host state crash the doctor
            checks.append(_host_registry_status(host, path, detail_error=exc))
            continue
        registries.append((host, path, document))

    host_records: list[tuple[str, Path, list[dict]]] = []
    for host, path, document in registries:
        records: list[dict] = []
        plugins = document.get("plugins") if isinstance(document, dict) else None
        malformed: list[str] = []
        if host == "claude" and isinstance(plugins, dict):
            for plugin_id, entries in plugins.items():
                for entry in entries if isinstance(entries, list) else []:
                    if isinstance(entry, dict):
                        records.append(dict(entry, _id=str(plugin_id)))
        elif host == "zcode" and isinstance(plugins, list):
            for entry in plugins:
                if isinstance(entry, dict):
                    plugin_id = entry.get("id") or entry.get("name") or ""
                    records.append(dict(entry, _id=str(plugin_id)))
        # Issue #185 review PRR-001: only zmem records participate in the
        # skew checks — a foreign enabled plugin in a real registry must not
        # count as a zmem install (false duplicate-install) and its
        # non-semver version must never reach the pin comparison.
        zmem_records = [
            record
            for record in records
            if record.get("_id", "").startswith(ZMEM_PLUGIN_NAME)
        ]
        for record in zmem_records:
            if not isinstance(record.get("enabled", True), bool):
                malformed.append(f"{record.get('_id')!r} enabled is not a boolean")
            if _version_tuple(record.get("version")) is None:
                malformed.append(
                    f"{record.get('_id')!r} version {record.get('version')!r} "
                    "is not major.minor.patch"
                )
        if malformed:
            checks.append(
                _host_registry_status(host, path, detail_error="; ".join(malformed))
            )
            continue
        host_records.append((host, path, zmem_records))

    skew_pairs: list[dict] = []
    # Defense-in-depth (issue #185 review): the blocks below parse
    # operator-owned registry/marketplace files, and this function's
    # contract is "nothing here ever raises into build_report". Per-site
    # guards cover the known malformed shapes; this backstop converts any
    # future escape into a visible WARN row instead of aborting the report.
    # It cannot fire on well-formed input, so the byte-pinned fixture
    # report is unaffected.
    try:
        for host, path, records in host_records:
            enabled_user: list[tuple[str, tuple]] = []
            enabled_project: list[tuple[str, tuple]] = []
            for record in records:
                if not record.get("enabled", True):
                    continue
                record_id = record.get("_id", "")
                version = _version_tuple(record.get("version"))
                if (record.get("scope") or "user") == "user":
                    enabled_user.append((record_id, version))
                else:
                    enabled_project.append((record_id, version))
                raw_market = record.get("marketplacePath")
                if raw_market is None:
                    continue
                market_version, market_error = _load_marketplace_version(
                    raw_market, home
                )
                if market_error is not None:
                    checks.append(
                        _host_registry_status(host, path, detail_error=market_error)
                    )
                    continue
                if market_version != version:
                    skew_pairs.append(
                        {
                            "host": host,
                            "id": record_id,
                            "installed": record.get("version"),
                            "marketplace": ".".join(str(p) for p in market_version),
                            "marketplace_path": _display_path(raw_market),
                        }
                    )

            if len(enabled_user) > 1:
                ids = sorted({rid for rid, _ in enabled_user})
                checks.append(
                    _check(
                        "duplicate-install",
                        "fail",
                        f"duplicate-install host={host} ids={','.join(ids)}",
                        host=host,
                        ids=ids,
                        records=[
                            _display_path(r.get("installPath") or r.get("_id"))
                            for r in records
                            if r.get("enabled", True)
                            and (r.get("scope") or "user") == "user"
                        ],
                    )
                )
            if enabled_project and enabled_user:
                top_user = max(v for _, v in enabled_user)
                pins = [(rid, v) for rid, v in enabled_project if v < top_user]
                if pins:
                    pin_id, pin_version = pins[0]
                    checks.append(
                        _check(
                            "project-pin",
                            "warn",
                            f"project-pin project="
                            f"{'.'.join(str(p) for p in pin_version)} "
                            f"user={'.'.join(str(p) for p in top_user)}",
                            host=host,
                            project_version=".".join(str(p) for p in pin_version),
                            user_version=".".join(str(p) for p in top_user),
                            project_ids=sorted(rid for rid, _ in pins),
                            user_ids=sorted(
                                rid for rid, v in enabled_user if v == top_user
                            ),
                        )
                    )

        if skew_pairs:
            first = skew_pairs[0]
            checks.append(
                _check(
                    "marketplace-skew",
                    "warn",
                    f"marketplace-skew installed={first['installed']} "
                    f"marketplace={first['marketplace']}",
                    pairs=skew_pairs,
                )
            )
    except Exception as exc:
        checks.append(
            _check(
                "host-install",
                "warn",
                f"host-install inspection failed unexpectedly: "
                f"{type(exc).__name__}: {exc}",
                error=f"{type(exc).__name__}: {exc}",
            )
        )
    # Codex manifest-trust coverage rides with the host install checks so
    # every host-state diagnostic shares one wiring point (issue #185).
    checks.append(_check_codex_manifest_trust(home, repo_root))
    return checks


def _read_setting_json(path: Path) -> tuple[dict | None, str | None, str]:
    """Read a host settings JSON file. Returns (data, error, disposition)
    where disposition is 'ok', 'missing', or 'unreadable'."""
    if not path.exists():
        return None, None, "missing"
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, UnicodeError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}", "unreadable"
    if not isinstance(data, dict):
        return None, "setting file is not a JSON object", "unreadable"
    return data, None, "ok"


def _check_zcode_native_memory(home: Path) -> dict:
    """Issue #185: ZCode's native-memory switch, read-only.

    ``~/.zcode/v2/setting.json`` ``memoryEnabled: true`` conflicts with ZMem
    cutover the same way Claude's autoMemoryEnabled does. Everything except
    an explicit true is non-fatal (warn for unreadable/absent state, pass
    for explicit false).
    """
    setting_path = home / ".zcode" / "v2" / "setting.json"
    data, error, disposition = _read_setting_json(setting_path)
    if disposition == "missing":
        return _check(
            "zcode-native-memory",
            "warn",
            "ZCode native memory setting could not be inspected: "
            "setting.json not found.",
            path=_display_path(setting_path),
            reason="missing",
        )
    if disposition == "unreadable":
        return _check(
            "zcode-native-memory",
            "warn",
            f"ZCode native memory setting could not be inspected: {error}",
            path=_display_path(setting_path),
            error=str(error),
        )
    value = data.get("memoryEnabled") if data else None
    if value is True:
        return _check(
            "zcode-native-memory",
            "fail",
            "ZCode native memory is enabled in setting.json; disable it for "
            "ZMem cutover.",
            path=_display_path(setting_path),
            value=True,
        )
    if value is False:
        return _check(
            "zcode-native-memory",
            "pass",
            "ZCode native memory is disabled.",
            path=_display_path(setting_path),
            value=False,
        )
    return _check(
        "zcode-native-memory",
        "warn",
        "ZCode native memory setting could not be inspected: memoryEnabled "
        "key is missing.",
        path=_display_path(setting_path),
        reason="missing_key",
    )


def _codex_manifest_hook_ids(path: Path) -> set[str]:
    """Top-level event keys of a Codex hooks manifest, snake-cased.

    Returns an empty set when the manifest is missing or unreadable; the
    caller decides how to surface that. Never invents hook ids (issue #185).
    """
    try:
        with Path(path).open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, UnicodeError, ValueError):
        return set()
    return _codex_event_ids(data) if isinstance(data, dict) else set()


def _codex_event_ids(data: dict) -> set[str]:
    """Snake-cased event names of a parsed Codex hooks manifest."""
    # The repo manifest wraps its events in a top-level "hooks" object; a
    # missing "hooks" key tolerates an unwrapped document, but a PRESENT
    # non-dict "hooks" value is malformed content (review PRR-005) — the
    # caller validates shape and warns; here it contributes no ids.
    hooks_obj = data.get("hooks")
    if isinstance(hooks_obj, dict):
        events = hooks_obj
    elif "hooks" not in data:
        events = data
    else:
        return set()
    return {_snake_event(str(name)) for name in events.keys()}


def _codex_hook_handlers(manifest: dict, event: str) -> set[tuple[str, str, str]]:
    """(event label, group, handler) for each handler registered for event."""
    found: set[tuple[str, str, str]] = set()
    for name, groups in manifest.get("hooks", manifest).items():
        if _snake_event(str(name)) != event or not isinstance(groups, list):
            continue
        for g, group in enumerate(groups):
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(handlers, list):
                found.update((event, str(g), str(h)) for h in range(len(handlers)))
    return found


def _codex_cached_plugins(codex_home: Path) -> set[str]:
    """``zmem@*`` ids with a bundle in Codex's plugin cache.

    Raises OSError when a folder cannot be read: unknown is not absent.
    """
    cache = codex_home / "plugins" / "cache"
    found: set[str] = set()
    try:
        marketplaces = os.listdir(cache)
    except (FileNotFoundError, NotADirectoryError):
        return found
    for marketplace in marketplaces:
        try:
            if os.listdir(cache / marketplace / "zmem"):
                found.add(f"zmem@{marketplace}")
        except (FileNotFoundError, NotADirectoryError):
            continue
    return found


# The hooks manifest inside a zmem plugin, as Codex names it in hooks.state.
_CODEX_HOOKS_RELATIVE = "hooks/hooks.codex.json"


def _codex_semver_identifiers(text: str | None) -> list[tuple[int, int, str]]:
    return [(0, int(part), "") if part.isdigit() else (1, 0, part)
            for part in (text or "").split(".") if part]


def _codex_semver_key(version: str) -> tuple | None:
    number = r"(0|[1-9][0-9]*)"
    match = re.fullmatch(
        rf"{number}\.{number}\.{number}(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?",
        version)
    if match is None:
        return None
    major, minor, patch, pre, build = match.groups()
    return (int(major), int(minor), int(patch), pre is None,
            _codex_semver_identifiers(pre), _codex_semver_identifiers(build))


def _codex_version_order(left: str, right: str) -> int:
    """Codex compare_plugin_versions: semver when both parse, else text."""
    keys = (_codex_semver_key(left), _codex_semver_key(right))
    first, second = (left, right) if None in keys else keys
    return (first > second) - (first < second)


def _codex_active_version(base: Path) -> str | None:
    """The version folder that Codex loads (active_plugin_version)."""
    try:
        with os.scandir(base) as entries:
            versions = [e.name for e in entries
                        if e.is_dir(follow_symlinks=False)
                        and re.fullmatch(r"[A-Za-z0-9._+-]+", e.name)]
    except (FileNotFoundError, NotADirectoryError):
        return None
    if "local" in versions:
        return "local"
    return max(versions, key=cmp_to_key(_codex_version_order), default=None)


def _codex_manifest_shape_ok(data) -> bool:
    events = data.get("hooks", data) if isinstance(data, dict) else None
    return isinstance(events, dict) and all(
        isinstance(groups, list) and all(
            isinstance(group, dict) and isinstance(group.get("hooks"), list)
            and all(isinstance(handler, dict) for handler in group["hooks"])
            for group in groups)
        for groups in events.values())


def _codex_cached_manifest(
        codex_home: Path, plugin_id: str
) -> tuple[Path | None, dict | None, str | None]:
    """(path, manifest, error) of the hooks manifest Codex loads for a plugin.

    A None manifest with a None error means that there is no cached manifest.
    """
    base = codex_home / "plugins" / "cache" / plugin_id.partition("@")[2] / "zmem"
    path = None
    try:
        version = _codex_active_version(base)
        if version is None:
            return None, None, None
        path = base / version / _CODEX_HOOKS_RELATIVE
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return path, None, None
    except (OSError, ValueError, RecursionError) as exc:
        return path or base, None, f"{type(exc).__name__}: {exc}"
    if not _codex_manifest_shape_ok(data):
        return path, None, "invalid manifest shape"
    return path, data, None


# Why a zmem plugin needs approval, with the advice for the user.
_CODEX_PLUGIN_ADVICE = {
    # The plugin can also be uninstalled; its name tells which entry to remove.
    "listed": "plugins to approve or enable: %s",
    "unlisted": "in the Codex plugin cache but not in config.toml: %s; approve "
                "it, or remove the folder if it is a leftover",
    "default_off": "off only by plugins._default in the user config.toml, the "
                   "only configuration that doctor reads: %s; approve it if "
                   "another configuration layer enables it, or remove the "
                   "folder if it is a leftover",
}


def _codex_zmem_plugins(cfg, cached: set[str]) -> dict[str, str] | None:
    """``zmem@*`` ids that Codex can load, each with its _CODEX_PLUGIN_ADVICE key.

    None if the config does not tell. Codex's rule: an explicit ``enabled``,
    else ``[plugins._default]``, else on. Codex applies it to all its config
    layers and remote installs, but doctor reads only the user's config.toml.
    So a cached plugin counts unless this file turns it off by name. Known
    limit: another layer can enable even a plugin that is off by name here.
    """
    plugins = cfg.get("plugins") if isinstance(cfg, dict) else None
    if not isinstance(plugins, dict):
        plugins = {}
    default = plugins.get("_default")
    default_on = default.get("enabled", True) if isinstance(default, dict) else True
    listed = {name: entry for name, entry in plugins.items()
              if name.startswith("zmem@") and isinstance(entry, dict)}
    found: dict[str, str] = {}
    for name in listed.keys() | cached:
        entry = listed.get(name, {})
        enabled = entry.get("enabled", default_on)
        if name in cached and "enabled" not in entry and enabled is False:
            found[name] = "default_off"
        elif enabled is True or (name in cached and enabled is not False):
            found[name] = "listed" if name in listed else "unlisted"
    if not listed and not found and default_on is not False:
        return None
    return found


def _codex_hook_state(cfg, hooks_files: list[Path],
                      plugins: dict[str, str] | None) -> tuple[dict, dict]:
    """Approved and disabled handlers of this repo's hook file, per source.

    Codex keys hooks.state per handler: ``{source}:{event}:{group}:{handler}``,
    where source is ``{plugin_id}:{path in plugin}`` for a plugin and the hooks
    file path otherwise. Other files and plugins never count, nor does a zmem
    plugin outside ``plugins`` when that set is given.
    """
    hooks = cfg.get("hooks") if isinstance(cfg, dict) else None
    state = hooks.get("state") if isinstance(hooks, dict) else None
    approved: dict[str, set] = {}
    disabled: dict[str, set] = {}
    if not isinstance(state, dict):
        return approved, disabled
    targets = {_norm_key(p) for f in hooks_files for p in (f, f.absolute())}
    for key, entry in state.items():
        parts = str(key).rsplit(":", 3)
        if len(parts) != 4 or not isinstance(entry, dict):
            continue
        source = parts[0]
        plugin_id, _, relative = source.partition(":")
        from_plugin = (plugin_id.startswith("zmem@")
                       and (plugins is None or plugin_id in plugins)
                       and relative == _CODEX_HOOKS_RELATIVE)
        if not from_plugin and _norm_key(source) not in targets:
            continue
        handler = tuple(parts[1:])
        verdict = _codex_entry_state(entry)
        if verdict == "disabled":
            disabled.setdefault(source, set()).add(handler)
        elif verdict == "approved":
            approved.setdefault(source, set()).add(handler)
    return approved, disabled


def _check_codex_manifest_trust(home: Path, repo_root: Path) -> dict:
    """Issue #185: compare the Codex manifest's registered pre-approval
    events with the hook-trust state the config records.

    The manifest resolves from repo_root first, then falls back to the
    checkout this doctor ships from (the fixture unit case passes a
    repo_root that does not exist on disk). Missing files SKIP, invalid
    content WARNs, missing registered events WARN `untrusted-hook <ids>`.
    """
    manifest_path = repo_root / "hooks" / "hooks.codex.json"
    if not manifest_path.exists():
        manifest_path = (
            Path(__file__).resolve().parents[3] / "hooks" / "hooks.codex.json"
        )
    codex_home = _codex_home(home)
    config_path = codex_home / "config.toml"
    where = {
        "manifest_path": _display_path(manifest_path),
        "config_path": _display_path(config_path),
        "codex_home": _display_path(codex_home),
    }
    if not manifest_path.exists():
        return _check(
            "untrusted-hook",
            "skip",
            "No Codex hooks manifest was found; registered-event trust "
            "could not be inspected.",
            reason="missing_manifest",
            **where,
        )
    cfg, config_error = _load_toml(config_path)
    if config_error is not None:
        return _check(
            "untrusted-hook",
            "warn",
            "Codex config.toml is unreadable or malformed; registered-event "
            f"trust could not be compared: {config_path}: {config_error}",
            error=config_error,
            **where,
        )
    if cfg is None:
        return _check(
            "untrusted-hook",
            "skip",
            "No Codex config.toml was found; registered-event trust could "
            "not be inspected.",
            reason="missing_config",
            **where,
        )
    try:
        with manifest_path.open("r", encoding="utf-8") as fh:
            manifest_data = json.load(fh)
    except (OSError, UnicodeError, ValueError) as exc:
        return _check(
            "untrusted-hook",
            "warn",
            f"Codex hooks manifest is unreadable: {manifest_path}: {exc}",
            error=str(exc),
            **where,
        )
    # Review PRR-005: valid JSON with the wrong shape must not read as
    # "nothing registered" — that would PASS the trust check on a manifest
    # that cannot be interpreted. WARN on malformed content instead.
    if not isinstance(manifest_data, dict) or (
        "hooks" in manifest_data and not isinstance(manifest_data["hooks"], dict)
    ):
        return _check(
            "untrusted-hook",
            "warn",
            "Codex hooks manifest is malformed: expected a top-level hooks "
            f"object of registered events: {manifest_path}",
            error="invalid manifest shape",
            **where,
        )
    try:
        cached = _codex_cached_plugins(codex_home)
    except OSError as exc:
        return _check(
            "untrusted-hook",
            "warn",
            "The Codex plugin cache is unreadable; doctor cannot tell which "
            f"zmem plugins need approval: {type(exc).__name__}: {exc}",
            error=str(exc),
            **where,
        )
    plugins = _codex_zmem_plugins(cfg, cached)
    approved, disabled = _codex_hook_state(
        cfg, [repo_root / "hooks" / "hooks.codex.json", manifest_path], plugins)
    # Codex loads every enabled plugin, so each of them needs its own approval,
    # for the handlers of its own cached manifest.
    required = {f"{name}:{_CODEX_HOOKS_RELATIVE}": name
                for name in sorted(plugins or ())}
    manifests: dict[str, dict] = {}
    from_checkout: list[str] = []
    absent: list[str] = []
    broken: list[str] = []
    for source, name in required.items():
        path, data, error = _codex_cached_manifest(codex_home, name)
        if data is None:
            from_checkout.append(name)
            if error is None:
                absent.append(name)
            else:
                broken.append(f"{path}: {error}")
        manifests[source] = manifest_data if data is None else data
    registered = {source: _codex_event_ids(m) for source, m in manifests.items()}
    compared = sorted(CODEX_PRE_APPROVAL_EVENTS & set().union(
        *(registered.values() or [_codex_event_ids(manifest_data)])))
    trusted: list[str] = []
    missing: list[str] = []
    off: list[str] = []
    missing_by_plugin: dict[str, list[str]] = {}
    unapproved: set[str] = set()
    for event in compared:
        # A source must approve every handler; an event with none never passes.
        if required:
            wanted = {source: _codex_hook_handlers(m, event)
                      for source, m in manifests.items()
                      if event in registered[source]}
            short = [source for source, handlers in wanted.items()
                     if not handlers or not handlers <= approved.get(source, set())]
            trust = not short
        else:
            handlers = _codex_hook_handlers(manifest_data, event)
            wanted = dict.fromkeys(disabled, handlers)
            short = []
            trust = bool(handlers) and any(
                handlers <= seen for seen in approved.values())
        if trust:
            trusted.append(event)
            continue
        missing.append(event)
        for source in short:
            missing_by_plugin.setdefault(required[source], []).append(event)
            if wanted[source] - approved.get(source, set()):
                unapproved.add(required[source])
        if any(handlers & disabled.get(source, set())
               for source, handlers in wanted.items()):
            off.append(event)
    note = ""
    if absent:
        note = (" (handler list from this checkout: no cached hooks manifest "
                f"for {','.join(absent)})")
    damaged = ""
    if broken:
        damaged = ("Codex cached hooks manifest is unreadable or malformed: "
                   + "; ".join(broken))
    if missing or broken:
        summary = damaged
        if missing:
            summary = f"untrusted-hook {','.join(missing)}"
            if off:
                summary += f" (disabled in Codex: {','.join(off)})"
            for why, advice in _CODEX_PLUGIN_ADVICE.items():
                names = sorted(name for name in unapproved if plugins[name] == why)
                if names:
                    summary += f" ({advice % ','.join(names)})"
            if damaged:
                summary += f". {damaged}"
        status = "warn"
    else:
        summary = (
            "All registered Codex pre-approval hooks have a recorded approval. "
            "doctor does not compute Codex's hash, so an approval can be for "
            "older plugin contents. Reapprove the hooks after every upgrade.")
        status = "pass"
    return _check(
        "untrusted-hook",
        status,
        summary + note,
        registered=compared,
        trusted=trusted,
        missing=missing,
        disabled=off,
        missing_by_plugin=missing_by_plugin,
        checkout_handlers_for=from_checkout,
        unreadable_manifests=broken,
        **where,
    )


def _orphan_store_candidates(
    resolved_store: Path, home: Path, extra_candidates: list[Path] | None = None
) -> list[Path]:
    """Known non-canonical store paths (issue #185, read-only inventory).

    Only these candidates are inspected — never a directory scan:
    <value>/store.sqlite for each ORPHAN_STORE_ENV_VARS value,
    <home>/.zcode/memory/store.sqlite, then injected extras. Paths dedupe
    case-insensitively and the resolved canonical store is excluded.
    """
    candidates: list[Path] = []
    for var in ORPHAN_STORE_ENV_VARS:
        raw = os.environ.get(var, "").strip()
        if raw:
            candidates.append(Path(raw) / ORPHAN_STORE_FILENAME)
    candidates.append(home / ".zcode" / "memory" / ORPHAN_STORE_FILENAME)
    candidates.extend(extra_candidates or [])
    seen: set[str] = set()
    out: list[Path] = []
    for p in candidates:
        try:
            key = os.path.normcase(
                str(p.resolve() if p.exists() else Path(os.path.abspath(str(p))))
            )
        except OSError:
            key = os.path.normcase(str(p))
        if key in seen:
            continue
        seen.add(key)
        # A path that does not exist is not an orphan (mirrors the
        # second-stores semantics): only real files are inventoried.
        if not p.exists():
            continue
        try:
            if p.resolve() == Path(resolved_store).resolve():
                continue
        except OSError:
            continue
        out.append(p)
    return out


def _check_orphan_stores(
    resolved_store: Path, extra_candidates: list[Path] | None = None
) -> list[dict]:
    """Issue #185: inventory non-canonical SQLite stores with schema and
    row counts. WARN-only: an orphan never fails the report on its own;
    inspection recommends promote-store --from <path> instead of deleting.
    """
    candidates = _orphan_store_candidates(resolved_store, Path.home(), extra_candidates)
    if not candidates:
        return [
            _check(
                "orphan-store",
                "skip",
                "No orphan store on the known host paths.",
                resolved=_display_path(resolved_store),
                candidates=[],
            )
        ]
    checks: list[dict] = []
    for candidate in candidates:
        details: dict = {"path": _display_path(candidate)}
        schema_version = None
        rows = None
        error = None
        conn = None
        try:
            conn = _open_store_ro(candidate)
            if conn is None:
                error = "store unreadable read-only"
            else:
                try:
                    row = conn.execute(
                        "SELECT value FROM meta WHERE key='schema_version'"
                    ).fetchone()
                    raw_version = row[0] if row else None
                    if raw_version is not None:
                        try:
                            schema_version = int(str(raw_version).strip())
                        except (TypeError, ValueError):
                            schema_version = str(raw_version)
                    count_row = conn.execute("SELECT count(*) FROM memory").fetchone()
                    rows = int(count_row[0]) if count_row else 0
                except sqlite3.Error as exc:
                    error = f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if conn is not None:
                conn.close()
        if error is not None:
            details["error"] = error
            checks.append(
                _check(
                    "orphan-store",
                    "warn",
                    f"orphan store at {details['path']} could not be inspected: "
                    f"{error}",
                    **details,
                )
            )
            continue
        details["schema_version"] = schema_version
        details["rows"] = rows
        checks.append(
            _check(
                "orphan-store",
                "warn",
                f"orphan-store schema={schema_version} rows={rows}",
                **details,
            )
        )
    return checks


def _check_fleet_remote(repo_root: Path, resolved_store: Path) -> dict:
    """Issue #287 (Workstream T PR 8): the per-machine broker surface.

    Runs only when fleet remote mode is configured (``ZMEM_REMOTE_URL`` or
    the Hermes-side ``ZMEM_MCP_URL``): verifies the fleet package and the
    lifted shared transport are present/importable, and surfaces the LAST
    ``hub-unreachable`` line from the broker log so an unreachable hub is
    observable from doctor, never silently collapsed into empty results.
    """
    import os

    remote_url = (os.environ.get("ZMEM_REMOTE_URL", "")
                  or os.environ.get("ZMEM_MCP_URL", "")).strip()
    if not remote_url:
        return _check(
            "fleet-remote",
            "skip",
            "Fleet remote mode not configured (ZMEM_REMOTE_URL unset).",
        )
    problems: list[str] = []
    details: dict[str, object] = {"remote_url": remote_url}

    fleet_dir = repo_root / "skills" / "memory" / "scripts" / "fleet"
    expected = ("__init__.py", "transport.py", "broker.py", "broker_cli.py")
    for name in expected:
        if not (fleet_dir / name).is_file():
            problems.append(f"fleet/{name} missing")
    transport_path = fleet_dir / "transport.py"
    if transport_path.is_file():
        try:
            text = transport_path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        if "hub-unreachable" not in text:
            problems.append(
                "fleet/transport.py lacks the distinct hub-unreachable reason")
    # The hermes shim must still load (AC6 keeps the historical path).
    shim = repo_root / "hermes-plugin" / "transport.py"
    if shim.is_file():
        try:
            text = shim.read_text(encoding="utf-8")
        except OSError:
            text = ""
        if "fleet" not in text:
            problems.append(
                "hermes-plugin/transport.py no longer re-exports the fleet "
                "transport")
    # Surface the last broker-log unreachable line (observability, not a
    # failure — an unreachable hub is a legitimate transient state).
    try:
        log_path = Path(resolved_store).parent / "broker-log.jsonl"
        lines = [
            l for l in log_path.read_text(
                encoding="utf-8", errors="replace").splitlines()
            if "hub-unreachable" in l
        ]
    except OSError:
        lines = []
    if lines:
        details["last_hub_unreachable"] = lines[-1][:200]
        # Report the record's actual AGE, not an unqualified "recent" — a
        # months-old line otherwise reads as an active outage signal.
        try:
            last_ts = int(json.loads(lines[-1]).get("ts", 0))
            age_s = max(0, int(time.time()) - last_ts)
            details["last_hub_unreachable_age_s"] = age_s
        except (ValueError, TypeError, AttributeError):
            pass
    if problems:
        return _check("fleet-remote", "fail",
                      "; ".join(problems), details=details)
    age_note = ""
    if lines and isinstance(
            details.get("last_hub_unreachable_age_s"), int):
        age_note = (f" Last hub-unreachable record is "
                    f"{details['last_hub_unreachable_age_s']}s old"
                    " — check the hub if it is fresh.")
    return _check(
        "fleet-remote",
        "pass",
        "Fleet broker present; remote mode configured." + age_note,
        details=details,
    )


def _check_hermes_plugin(repo_root: Path) -> dict:
    """Issue #71 B: Hermes plugin surface check (the issue's `hermes_plugin`
    doctor check, analogous to the OpenCode check in #66).

    Validates, in the repo checkout:
    - hermes-plugin/plugin.yaml parses and carries name/version/description,
      with `hooks:` limited to the ABC hooks the provider really implements;
    - hermes-plugin/__init__.py exists and declares register();
    - the three shell-hook scripts exist;
    - hermes-plugin/server/mcp_server.py exists and is IMPORTABLE (guarded:
      degrade to file-exists + warn when the `mcp` package is missing, since
      CI/dev boxes need not install it);
    - hermes-plugin/server/mcp_client.py exists (the #71 A remote prefetch
      transport).

    When ZMEM_MCP_URL is set (a remote-mode box): a token source must be
    present and the mcp lib must import — otherwise every prefetch fails
    open silently, which the operator needs to know. When there is no Hermes
    usage at all (no ~/.hermes, no ZMEM_MCP_URL), the check is `skip`.
    Never fails a doctor run on a box that does not use Hermes."""
    import os

    hermes_home = Path.home() / ".hermes"
    remote_url = os.environ.get("ZMEM_MCP_URL", "").strip()
    if not hermes_home.exists() and not remote_url:
        return _check(
            "hermes-plugin",
            "skip",
            "Hermes not in use on this box (no ~/.hermes, " "ZMEM_MCP_URL unset).",
        )

    hp = repo_root / "hermes-plugin"
    problems: list[str] = []
    details: dict = {"plugin_dir": str(hp)}

    # Manifest parity.
    manifest = hp / "plugin.yaml"
    parsed = {}
    if not manifest.is_file():
        problems.append("plugin.yaml missing")
    else:
        parsed = _parse_simple_yaml(manifest) or {}
        if not parsed:
            problems.append("plugin.yaml unparseable")
        if parsed:
            missing_keys = [
                k for k in ("name", "version", "description") if not parsed.get(k)
            ]
            if missing_keys:
                problems.append("plugin.yaml missing " + ", ".join(missing_keys))
            hooks = parsed.get("hooks") or []
            unknown = [h for h in hooks if h not in _HERMES_PROVIDER_HOOKS]
            if unknown:
                problems.append(
                    "plugin.yaml declares hooks the provider does not "
                    "implement: " + ", ".join(sorted(unknown))
                )
            details["manifest_hooks"] = list(hooks)

    # Provider + hook scripts.
    provider_init = hp / "__init__.py"
    if not provider_init.is_file():
        problems.append("__init__.py missing")
    elif "def register(" not in provider_init.read_text(
        encoding="utf-8", errors="replace"
    ):
        problems.append("__init__.py has no register(ctx) entry point")
    hook_names = [
        "zmem-hermes-convention.py",
        "zmem-hermes-reflect.py",
        "zmem-hermes-verify.py",
    ]
    missing_hooks = [h for h in hook_names if not (hp / "hooks" / h).is_file()]
    if missing_hooks:
        problems.append("hook scripts missing: " + ", ".join(missing_hooks))
    details["hook_scripts"] = hook_names

    # MCP server importable (guarded) + client present.
    server = hp / "server" / "mcp_server.py"
    client = hp / "server" / "mcp_client.py"
    details["mcp_server"] = str(server)
    details["mcp_client"] = str(client)
    if not server.is_file():
        problems.append("server/mcp_server.py missing")
    else:
        try:
            import importlib.util as _ilu

            if _ilu.find_spec("mcp") is not None:
                spec = _ilu.spec_from_file_location("zmem_doctor_mcp_probe", server)
                mod = _ilu.module_from_spec(spec)
                # Import guarded + transient: mcp_server.py's argparse only
                # runs under __main__; module import defines the FastMCP app.
                spec.loader.exec_module(mod)
                details["mcp_server_importable"] = True
            else:
                # CI/dev boxes are stdlib-only by convention: a missing mcp
                # lib here is NOT a surface problem (only the importability
                # probe degrades to unverified). It IS a problem in remote
                # mode, handled in the remote branch below (CI fix: this
                # branch previously failed every stdlib-only run).
                details["mcp_server_importable"] = "unverified"
                details[
                    "mcp_server_import_note"
                ] = "not verified: the 'mcp' package is not installed here"
        except Exception as exc:
            details["mcp_server_importable"] = False
            problems.append(
                f"server/mcp_server.py failed to import "
                f"({type(exc).__name__}: {exc})"
            )
    if not client.is_file():
        problems.append("server/mcp_client.py missing")

    # Remote-mode box: fail when prefetch cannot work at all.
    if remote_url:
        details["remote_mode"] = {"ZMEM_MCP_URL": remote_url}
        has_token = bool(
            os.environ.get("ZMEM_MCP_TOKEN", "").strip()
            or os.environ.get("ZMEM_MCP_TOKEN_FILE", "").strip()
        )
        details["remote_mode"]["token_present"] = has_token
        if not has_token:
            problems.append(
                "ZMEM_MCP_URL is set but no token source "
                "(ZMEM_MCP_TOKEN / ZMEM_MCP_TOKEN_FILE) — every "
                "prefetch would fail open"
            )
        try:
            import importlib.util as _ilu

            if _ilu.find_spec("mcp") is None:
                problems.append(
                    "ZMEM_MCP_URL is set but the 'mcp' package is "
                    "not installed — prefetch fails open on this "
                    "box (pip install -r hermes-plugin/server/"
                    "requirements.txt)"
                )
        except Exception:
            pass

    if problems:
        return _check(
            "hermes-plugin",
            "fail",
            "Hermes plugin surface problems: " + "; ".join(problems),
            **details,
        )
    return _check(
        "hermes-plugin",
        "pass",
        "Hermes plugin surface is complete (manifest, provider, "
        "hook scripts, MCP server + client).",
        **details,
    )


def _opencode_runtime(package_json: Path) -> dict:
    """Adapter version on disk, and the transport this environment selects.

    A running OpenCode can hold an older copy or another environment: the
    plugin writes its own values to the OpenCode log when it loads."""
    version = transport = "unknown"
    try:
        value = json.loads(package_json.read_text(encoding="utf-8")).get("version")
        if isinstance(value, str) and value:
            version = value
    except (OSError, ValueError, AttributeError):
        pass
    try:
        from fleet.transport import resolve_transport_mode  # noqa: PLC0415

        mode, _reason = resolve_transport_mode(os.environ)
        transport = mode.value if mode is not None else "unavailable"
    except Exception:  # noqa: BLE001 - a diagnostic must not fail the report
        pass
    return {"version": version, "transport": transport}


def _check_opencode_adapter(repo_root: Path,
                            host_binary: str | None = None) -> dict:
    """Issue #66 (design step 6): the OpenCode host-adapter surface check.

    Three states, no fixture or store writes (read-only file presence +
    shutil.which only):
    - ``fail`` — any of opencode-plugin/package.json, opencode-plugin/
      server.mjs (the entry that OpenCode loads), opencode-plugin/index.mjs,
      or skills/memory/scripts/opencode_bridge.py is missing from
      the repo checkout (a tree predating #66 reports this by design);
    - ``not_applicable`` — the package is complete but no executable is
      resolved by ``shutil.which(host_binary or "opencode")`` (opencode is
      simply not installed on this machine — nothing to integrate);
    - ``pass`` — complete package AND a resolved executable.

    Wired as its OWN top-level check beside _check_hermes_plugin, NOT inside
    _check_surfaces: the report aggregation would KeyError on the new
    not_applicable status (plan R2 finding F4), which the counters and the
    human render now count alongside pass/warn/fail/skip/info without
    changing any existing status's semantics (not_applicable never flips
    report ok)."""
    required = {
        "opencode-plugin/package.json":
            repo_root / "opencode-plugin" / "package.json",
        "opencode-plugin/server.mjs":
            repo_root / "opencode-plugin" / "server.mjs",
        "opencode-plugin/index.mjs":
            repo_root / "opencode-plugin" / "index.mjs",
        "opencode-plugin/diagnostics.mjs":
            repo_root / "opencode-plugin" / "diagnostics.mjs",
        "skills/memory/scripts/opencode_bridge.py":
            repo_root / "skills" / "memory" / "scripts" / "opencode_bridge.py",
    }
    details = {
        "files": {
            rel: _display_path(path) for rel, path in required.items()
        }
    }
    missing = [rel for rel, path in required.items() if not path.is_file()]
    if missing:
        return _check(
            "opencode-adapter",
            "fail",
            "OpenCode adapter package incomplete: missing "
            + ", ".join(sorted(missing))
            + ". A tree predating issue #66 reports this by design — refresh"
              " the tree to the current release.",
            opencode=details,
        )
    runtime = _opencode_runtime(required["opencode-plugin/package.json"])
    details.update(runtime)
    package = ("OpenCode adapter package %(version)s (transport in this "
               "environment: %(transport)s) is complete" % runtime)
    executable = shutil.which(host_binary or "opencode")
    if not executable:
        return _check(
            "opencode-adapter",
            "not_applicable",
            package + ", but the opencode "
            "executable is not on PATH — opencode is not installed on this "
            "machine, so there is nothing to integrate yet.",
            opencode=details,
        )
    details["executable"] = executable
    return _check(
        "opencode-adapter",
        "pass",
        package + " and the opencode executable "
        "is on PATH.",
        opencode=details,
    )


# The three v9 (issue #59, 4.1) append-only lineage columns. A healthy store
# post-migration carries all three; their ABSENCE means the store is pre-v9 and
# waiting for a writable migration run (the schema-version check already flags
# that case separately).
V9_COLUMNS = ("valid_until", "update_of", "taint")


# Issue #506: the full-text search index. A store whose memory_fts (or any
# shadow table) was lost used to be recreated EMPTY with no diagnosis; the
# schema layer now rebuilds it on open. Doctor's job is the residual state
# the rebuild cannot produce — an index that EXISTS but is incomplete: rows
# present in memory and missing from memory_fts_docsize. Graded warn (not
# fail) on purpose: every comparable derived-data check in doctor grades a
# degraded store as warn, and only fail flips report.ok and the exit code.
# When the probe itself cannot run (a shadow table missing, or a SQLite
# error) the check reports the state with the repair hint and grades it
# warn: every comparable derived-data check grades a degraded store as warn
# (only fail flips report.ok and the exit code), so a hand-built or pre-FTS
# store stays exit 0 — the schema-version check owns "this store is too
# old".
def _check_fts_index(resolved_store: Path) -> dict:
    """Compare memory rowids with memory_fts_docsize rowids (read-only).

    F-010 (swarm-pr-review round 2): a read-only REFUSAL (residue held by a
    live writer, a torn copy, the lock_aware contract) propagates out of
    this check instead of being reported as a degraded lane. That is the
    deliberate fail-loud contract of `_open_store_ro` (PR #422: keep the
    operator-actionable reason instead of collapsing it to "store
    unreadable"), and every sibling check that opens the store read-only
    behaves the same way -- so the contract is documented here rather than
    changed at one call site. Making doctor degrade on refusals is a
    repository-wide decision, not a local one.
    """
    conn = _open_store_ro(resolved_store)
    if conn is None:
        return _check(
            "fts-index",
            "skip",
            "Store not available; skipped full-text index check.",
        )
    try:
        names = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "memory" not in names:
            return _check(
                "fts-index",
                "skip",
                "No memory table; skipped full-text index check.",
            )
        if "memory_fts_docsize" not in names:
            return _check(
                "fts-index",
                "warn",
                "Full-text index is missing its memory_fts_docsize shadow "
                f"table; run `{_prefix()} rebuild-fts` (or open the store "
                "with any writable command) to rebuild it.",
                repair="rebuild-fts",
            )
        memory_ids = {row[0] for row in conn.execute(
            "SELECT rowid FROM memory")}
        indexed = {row[0] for row in conn.execute(
            "SELECT id FROM memory_fts_docsize")}
        missing = memory_ids - indexed
    except Exception as exc:
        return _check(
            "fts-index",
            "warn",
            f"Could not compare memory rows with the full-text index: "
            f"{type(exc).__name__}: {exc}; run `{_prefix()} rebuild-fts`.",
            repair="rebuild-fts",
        )
    finally:
        conn.close()
    if not missing:
        return _check(
            "fts-index",
            "pass",
            f"Full-text index is complete ({len(memory_ids)} rows indexed).",
            indexed=len(memory_ids),
        )
    return _check(
        "fts-index",
        "warn",
        f"Full-text index is missing {len(missing)} of {len(memory_ids)} "
        f"memory rows (lexical search cannot find them); run "
        f"`{_prefix()} rebuild-fts` to re-index.",
        missing_rows=len(missing),
        total_rows=len(memory_ids),
        repair="rebuild-fts",
    )


def _check_v9_columns(resolved_store: Path) -> dict:
    """Confirm the v9 append-only lineage columns exist (issue #59, 4.1).

    Read-only probe of PRAGMA table_info(memory) for valid_until / update_of /
    taint. Pass when all three are present; warn when the store is pre-v9
    (migrate() adds them on the next WRITABLE store.py run, which is exactly
    what the schema-version check already warns about); skip when the store is
    absent/unreadable (already flagged by store-access). Never writes.
    """
    conn = _open_store_ro(resolved_store)
    if conn is None:
        return _check(
            "v9-columns",
            "skip",
            "Store not available; skipped v9 columns check.",
        )
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
    except Exception as exc:
        return _check(
            "v9-columns",
            "warn",
            f"Could not inspect memory table columns: {type(exc).__name__}: {exc}",
        )
    finally:
        conn.close()
    missing = [c for c in V9_COLUMNS if c not in cols]
    if not missing:
        return _check(
            "v9-columns",
            "pass",
            "memory table carries all v9 lineage columns "
            "(valid_until, update_of, taint).",
            columns=list(V9_COLUMNS),
        )
    return _check(
        "v9-columns",
        "warn",
        f"memory table is missing v9 column(s): {', '.join(missing)}; a writable "
        f"store.py run will add them via migration (issue #59, 4.1).",
        missing=missing,
        expected=list(V9_COLUMNS),
    )


# v10 (issue #60, 5.1): the entity identity tables. Doctor probes presence +
# row counts so a dead entity lane (tables present but permanently empty on a
# store with memories — e.g. a migration whose backfill never ran) is one
# command away from being noticed. The deeper inspection surface is
# `store.py entity-list`.
V10_ENTITY_TABLES = ("entity", "entity_alias", "memory_entity")


def _check_entity_tables(resolved_store: Path) -> dict:
    """Confirm the v10 entity tables exist and are not vacuously empty.

    Read-only probe of sqlite_master + COUNT(*). Pass when all three tables
    exist AND (the store has no memories OR at least one entity/link row — an
    entity-free store is legitimate only when nothing was ever extracted,
    e.g. a fresh store or one whose memories mention no eligible tokens).
    Warn when the tables are missing (pre-v10; the next writable store.py run
    migrates and backfills) or when memories exist but no entity was ever
    derived (the extractor or its wiring went dark). Skip when the store is
    absent/unreadable (already flagged by store-access). Never writes.
    """
    conn = _open_store_ro(resolved_store)
    if conn is None:
        return _check(
            "entity-tables",
            "skip",
            "Store not available; skipped entity tables check.",
        )
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        missing = [t for t in V10_ENTITY_TABLES if t not in tables]
        if missing:
            return _check(
                "entity-tables",
                "warn",
                f"entity table(s) missing: {', '.join(missing)}; a writable "
                f"store.py run will create them and backfill via migration "
                f"(issue #60, 5.1).",
                missing=missing,
                expected=list(V10_ENTITY_TABLES),
            )
        n_memory = conn.execute("SELECT count(*) FROM memory").fetchone()[0]
        n_entities = conn.execute("SELECT count(*) FROM entity").fetchone()[0]
        n_links = conn.execute("SELECT count(*) FROM memory_entity").fetchone()[0]
    except Exception as exc:
        return _check(
            "entity-tables",
            "warn",
            f"Could not inspect entity tables: {type(exc).__name__}: {exc}",
        )
    finally:
        conn.close()
    if n_memory > 0 and n_entities == 0 and n_links == 0:
        return _check(
            "entity-tables",
            "warn",
            f"entity tables exist but are empty on a store with {n_memory} "
            f"memory row(s) — the deterministic extractor should have derived "
            f"at least namespace/tag entities on write (issue #60, 5.2). "
            f"Re-run a writable store.py command to trigger the migration "
            f"backfill, then inspect with `{_prefix()} entity-list`.",
            entities=n_entities,
            links=n_links,
            memories=n_memory,
        )
    return _check(
        "entity-tables",
        "pass",
        f"entity identity tables present (entities={n_entities}, "
        f"links={n_links}); inspect with `{_prefix()} entity-list`.",
        entities=n_entities,
        links=n_links,
        memories=n_memory,
    )


# v11 (issue #61, 6.1): the associative-link surface. Doctor probes the
# memory_link table + the memory.trust_score column and sanity-reads the
# trust range, so the link lane's health is one command away via
# `store.py links`. An EMPTY link table is legitimate: links accumulate from
# new writes only (the v11 migration deliberately runs no backfill — the
# phase-7 `organize` command owns bulk backfill), so a just-migrated store
# with zero edges is healthy.
V11_LINK_TABLE = "memory_link"


def _check_link_tables(resolved_store: Path) -> dict:
    """Confirm the v11 link surface exists and trust_score is in range.

    Read-only probe of sqlite_master + PRAGMA table_info(memory) + MIN/MAX.
    Pass when memory_link exists, memory.trust_score exists, and every
    trust_score is within [0.0, 1.0] (adjust_trust clamps in SQL, so an
    out-of-range value means a hand-edited store). Warn when the table or
    column is missing (pre-v11; the next writable store.py run migrates) or
    the range drifted. Skip when the store is absent/unreadable (already
    flagged by store-access). Never writes.
    """
    conn = _open_store_ro(resolved_store)
    if conn is None:
        return _check(
            "link-tables",
            "skip",
            "Store not available; skipped link tables check.",
        )
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if V11_LINK_TABLE not in tables:
            return _check(
                "link-tables",
                "warn",
                f"{V11_LINK_TABLE} table missing; a writable store.py run "
                "will create it via migration (issue #61, 6.1).",
                missing=[V11_LINK_TABLE],
                expected=[V11_LINK_TABLE],
            )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "trust_score" not in cols:
            return _check(
                "link-tables",
                "warn",
                "memory.trust_score column missing; a writable store.py run "
                "will add it via migration (issue #61, 6.1).",
                missing=["trust_score"],
                expected=["trust_score"],
            )
        n_links = conn.execute(f"SELECT count(*) FROM {V11_LINK_TABLE}").fetchone()[0]
        lo, hi = conn.execute(
            "SELECT MIN(trust_score), MAX(trust_score) FROM memory"
        ).fetchone()
    except Exception as exc:
        return _check(
            "link-tables",
            "warn",
            f"Could not inspect link tables: {type(exc).__name__}: {exc}",
        )
    finally:
        conn.close()
    if lo is not None and (lo < 0.0 or hi > 1.0):
        return _check(
            "link-tables",
            "warn",
            f"trust_score range [{lo}, {hi}] outside [0.0, 1.0] — writes "
            "clamp in SQL, so this store was hand-edited; inspect with "
            f"`{_prefix()} get --json`.",
            trust_min=lo,
            trust_max=hi,
        )
    return _check(
        "link-tables",
        "pass",
        f"memory_link table present (edges={n_links}); trust_score in range "
        f"[{lo if lo is not None else 'n/a'}, {hi if hi is not None else 'n/a'}]; "
        f"inspect with `{_prefix()} links --id <uuid>`.",
        edges=n_links,
        trust_min=lo,
        trust_max=hi,
    )


def _check_voyager_counters(resolved_store: Path) -> dict:
    """Confirm the v12 usage-feedback counters exist and hold sane values
    (issue #64).

    Read-only probe of meta.schema_version + PRAGMA table_info(memory) +
    MIN/MAX, same shape as _check_link_tables. Pass when both columns exist
    and every applied_count/violated_count is a non-negative integer (the
    writers only ever increment, so a negative value means a hand-edited
    store). Warn when the columns are missing — on a pre-v12 store a writable
    store.py run migrates them in, and the migration writes the ALTERs and
    the version bump in ONE transaction, so a v12-tagged store cannot
    actually lack the columns through any shipped code path (a fail branch
    would be unreachable); warn (not fail) on negative or non-integer values,
    for the same recoverability reasoning. Skip when the store is
    absent/unreadable (already flagged by store-access). Never writes.
    """
    conn = _open_store_ro(resolved_store)
    if conn is None:
        return _check(
            "voyager-counters",
            "skip",
            "Store not available; skipped usage-counter check.",
        )
    try:
        expected = ["applied_count", "violated_count"]
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        try:
            store_version = int(row[0]) if row else 0
        except (TypeError, ValueError):
            store_version = 0
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memory)")}
        missing = [c for c in expected if c not in cols]
        if missing:
            # Missing structure is always recoverable (a writable store.py run
            # creates the table / migrates the columns in), so doctor WARNS —
            # the same severity _check_link_tables uses for a missing
            # memory_link table. The migration writes the ALTERs and the
            # version bump in one transaction, so a v12-tagged store with a
            # real memory table cannot actually lack the columns through any
            # shipped code path; no separate fail branch is needed.
            return _check(
                "voyager-counters",
                "warn",
                "memory is missing the v12 usage counters "
                f"({', '.join(missing)}); a writable store.py run will add "
                "them via migration (issue #64).",
                missing=missing,
                expected=expected,
                schema_version=store_version,
            )
        lo_applied, hi_applied, lo_violated, hi_violated = conn.execute(
            "SELECT MIN(applied_count), MAX(applied_count), "
            "MIN(violated_count), MAX(violated_count) FROM memory"
        ).fetchone()
    except Exception as exc:
        return _check(
            "voyager-counters",
            "warn",
            f"Could not inspect usage counters: {type(exc).__name__}: {exc}",
        )
    finally:
        conn.close()
    # SQLite's dynamic typing lets a hand-edited INTEGER column hold TEXT:
    # guard the comparison so a weird value degrades to the warn below
    # instead of raising TypeError mid-report (doctor must never crash).
    extremes = (lo_applied, hi_applied, lo_violated, hi_violated)
    if any(v is not None and not isinstance(v, int) for v in extremes):
        return _check(
            "voyager-counters",
            "warn",
            "non-integer usage counter value(s) — writes only ever store "
            "integers, so this store was hand-edited; inspect with "
            f"`{_prefix()} get --json`.",
            applied_min=lo_applied,
            applied_max=hi_applied,
            violated_min=lo_violated,
            violated_max=hi_violated,
        )
    mins = (lo_applied, lo_violated)
    if any(m is not None and m < 0 for m in mins):
        return _check(
            "voyager-counters",
            "warn",
            f"negative usage counter value(s) (applied_min={lo_applied}, "
            f"violated_min={lo_violated}) — writes only increment, so this "
            f"store was hand-edited; inspect with `{_prefix()} get --json`.",
            applied_min=lo_applied,
            violated_min=lo_violated,
        )
    # Issue #124: report the observational feedback totals (live-row SQL
    # aggregates + sidecar record counts from the store's parent data dir)
    # with the seven stable labels, in contract order, in both the details
    # and the human summary.
    feedback_values = {
        key: 0
        for key in (
            "total_applied",
            "total_violated",
            "nonzero_applied",
            "nonzero_violated",
            "matched_applied",
            "matched_violated",
            "unmatched_operations",
        )
    }
    feedback_note = ""
    try:
        from storelib.miss_rate import feedback_surface

        data_dir = str(resolved_store.parent)
        probe = _open_store_ro(resolved_store)
        if probe is not None:
            try:
                feedback_values, _assoc, malformed = feedback_surface(probe, data_dir)
            finally:
                probe.close()
            if malformed:
                feedback_note = f" malformed feedback sidecar ignored: " f"{malformed}"
    except Exception:
        feedback_note = " feedback totals unavailable"
    summary = (
        f"usage counters present and sane (applied_max={hi_applied}, "
        f"violated_max={hi_violated}); written by `{_prefix()} feedback` and "
        "matched operation feedback."
        f" feedback: total_applied={feedback_values['total_applied']}"
        f" total_violated={feedback_values['total_violated']}"
        f" nonzero_applied={feedback_values['nonzero_applied']}"
        f" nonzero_violated={feedback_values['nonzero_violated']}"
        f" matched_applied={feedback_values['matched_applied']}"
        f" matched_violated={feedback_values['matched_violated']}"
        f" unmatched_operations={feedback_values['unmatched_operations']}."
        f"{feedback_note}"
    )
    return _check(
        "voyager-counters",
        "pass",
        summary,
        applied_max=hi_applied,
        violated_max=hi_violated,
        total_applied=feedback_values["total_applied"],
        total_violated=feedback_values["total_violated"],
        nonzero_applied=feedback_values["nonzero_applied"],
        nonzero_violated=feedback_values["nonzero_violated"],
        matched_applied=feedback_values["matched_applied"],
        matched_violated=feedback_values["matched_violated"],
        unmatched_operations=feedback_values["unmatched_operations"],
    )


# Tier-0 size guard thresholds (issue #49 C). core.md is injected into EVERY
# session on EVERY hook host, so an overgrown file silently eats context
# budget and dilutes instruction-following (~150-200 reliably-handled
# instructions, per claude-reflect's memory-file health threshold; zmem's
# bound is slightly more generous). Fixed constants, not env-tunable, matching
# CONSOLIDATE_MAX_ROWS_PER_NAMESPACE's rationale in store.py: a misconfigured
# knob silently disabling a health guard is worse than a conservative bound.
TIER0_WARN_LINES = 200
TIER0_WARN_BYTES = 16 * 1024


def _tier0_file_stats(path: Path) -> dict | None:
    """Line/byte stats for one Tier-0 file, or None when absent/unreadable.
    Never raises (doctor is read-only, fail-open diagnostics). Bytes come from
    stat() and lines are counted incrementally, so an oversized file — the
    exact case this guard exists to catch — is measured without ever holding
    its full contents in memory (PR feedback PRR-002)."""
    try:
        if not path.is_file():
            return None
        size = path.stat().st_size
        lines = 0
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for _line in fh:
                lines += 1
        return {
            "path": _display_path(path),
            "lines": lines,
            "bytes": size,
        }
    except Exception:
        return None


def _check_tier0_size(project: Path) -> dict:
    """Tier-0 always-injected surface size (issue #49 C): core.md, resolved
    the same canonical way the session hook resolves it
    (host.resolve_core_md_path: ZMEM_CORE_MD override, else <store dir>/
    core.md), plus the ZCode project-level AGENTS.md when present — both are
    injected every session and compete with recall output for the context
    budget. Measured paths appear in the summary so what was measured is
    visible (the AGENTS.md scope is the --project argument, matching how the
    session hook scopes PROJECT/AGENTS.md)."""
    files: list[dict] = []
    try:
        core_path = host.resolve_core_md_path()
    except Exception:
        # Doctor is fail-open diagnostics: a hostile/unresolvable store env
        # must never traceback the whole report (the docstring's "never
        # raises" covers the resolution step too, not just the file read).
        core_path = None
    core_stats = _tier0_file_stats(core_path) if core_path is not None else None
    if core_stats is not None:
        files.append(core_stats)
    agents_stats = _tier0_file_stats(project / "AGENTS.md")
    if agents_stats is not None:
        files.append(agents_stats)

    if not files:
        return _check(
            "tier0-size",
            "skip",
            "No Tier-0 core.md (or project AGENTS.md) found — nothing "
            "always-injected to size-check.",
        )

    described = "; ".join(
        f"{f['path']}: {f['lines']} lines / {f['bytes']} bytes" for f in files
    )
    over = [
        f
        for f in files
        if f["lines"] > TIER0_WARN_LINES or f["bytes"] > TIER0_WARN_BYTES
    ]
    if over:
        return _check(
            "tier0-size",
            "warn",
            f"Tier-0 file(s) exceed the {TIER0_WARN_LINES}-line / "
            f"{TIER0_WARN_BYTES // 1024}KB context-budget guideline ({described}). "
            "Prune them, or move durable knowledge into the store (retrieved on "
            "relevance, not always-injected).",
            files=files,
            warn_lines=TIER0_WARN_LINES,
            warn_bytes=TIER0_WARN_BYTES,
        )
    return _check(
        "tier0-size",
        "pass",
        f"Tier-0 always-injected file(s) within the size guideline ({described}).",
        files=files,
        warn_lines=TIER0_WARN_LINES,
        warn_bytes=TIER0_WARN_BYTES,
    )


def _check_session_retention(home: Path) -> dict:
    """Claude Code transcript retention (issue #49 C): CC deletes transcripts
    after `cleanupPeriodDays` (default 30) from ~/.claude/settings.json, and
    zmem's transcript-based features (failures on Stop; the #46/#48 mining
    commands) lose history accordingly. Concept ported from MIT claude-reflect
    (scripts/session_start_reminder.py + reflect_utils.get_cleanup_period_days).
    Deliberately `pass` (never warn or fail): the default is a host policy,
    not a misconfiguration, and the remediation only matters if the user wants
    historical mining. Claude-Code scoped — a box with no Claude Code
    configuration directory reports a clean not-applicable skip."""
    settings_dir, resolve_error = _effective_claude_config_dir(home)
    if resolve_error is not None:
        return _check(
            "session-retention",
            "pass",
            "CLAUDE_CONFIG_DIR could not be resolved to a path; Claude Code "
            "transcript retention was not inspected.",
            configured=False,
            error=resolve_error,
        )
    _state, unreadable, _is_directory = _probe_path(settings_dir)
    if unreadable is not None:
        # Present but not inspectable. Kept `pass` as this check always was
        # (retention is a host policy, not a misconfiguration); distinguishing
        # unreadable from absent here is carried by the follow-up issue.
        return _check(
            "session-retention",
            "pass",
            "the Claude Code configuration directory could not be inspected; "
            "Claude Code transcript retention was not determined",
            configured=False,
            inspected=[{"path": _display_path(settings_dir), "status": unreadable}],
        )
    if not _is_directory:
        return _check(
            "session-retention",
            "skip",
            "not applicable — no Claude Code installation detected",
        )

    # The remediation names the file this check inspects. The default
    # location reads as ~/.claude; under CLAUDE_CONFIG_DIR the real path is
    # named, because editing ~/.claude/settings.json changes nothing there.
    settings_file = (
        str(settings_dir / "settings.json")
        if os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        else "~/.claude/settings.json"
    )

    # settings.local.json overrides settings.json when the key is present
    # there; a non-int value counts as unset (fail toward the default note,
    # never an error — doctor is read-only diagnostics).
    days = None
    source = None
    inspected: list[dict] = []
    for name in ("settings.json", "settings.local.json"):
        path = settings_dir / name
        data, err = _load_json(path)
        inspected.append({"path": _display_path(path), "status": err or "ok"})
        if isinstance(data, dict) and "cleanupPeriodDays" in data:
            value = data["cleanupPeriodDays"]
            # Non-positive ints count as unset (PR feedback PRR-019): CC has
            # no meaningful <=0 retention, and echoing "-5 day(s)" into the
            # summary would read as valid configuration. An INVALID value is
            # also non-destructive: it must not clobber a valid value already
            # read from the other file (feedback reviewer finding) — an
            # invalid local override just fails to override.
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                days = value
                source = name

    if days is None:
        return _check(
            "session-retention",
            "pass",
            "Claude Code transcript retention is unset (or unreadable/invalid), so the "
            "30-day default applies. Only matters if you want historical "
            "transcript mining; to extend it, set "
            f'{{"cleanupPeriodDays": <larger int>}} in {settings_file}.',
            cleanup_period_days=None,
            configured=False,
            default=30,
            inspected=inspected,
        )
    if days <= 30:
        return _check(
            "session-retention",
            "pass",
            f"Claude Code deletes transcripts after {days} day(s) ({source}) — "
            "default-like retention. Only matters if you want historical "
            "transcript mining; to extend it, raise cleanupPeriodDays in "
            f"{settings_file}.",
            cleanup_period_days=days,
            configured=True,
            default=30,
            inspected=inspected,
        )
    return _check(
        "session-retention",
        "pass",
        f"Claude Code retains transcripts for {days} day(s) ({source}) — "
        "transcript mining history preserved.",
        cleanup_period_days=days,
        configured=True,
        default=30,
        inspected=inspected,
    )


def _recommendations(checks: list[dict]) -> list[str]:
    by_id = {check["id"]: check for check in checks}
    notes: list[str] = []

    if by_id.get("store-access", {}).get("status") == "fail":
        notes.append(
            "If Codex cannot write the shared store path, add that directory as a writable root or route store operations through a local broker that owns the store."
        )
    release = by_id.get("release-directories", {})
    if release.get("status") == "warn":
        # The advice follows the kind of finding: removal repairs an empty or
        # incomplete release, but tells a user with a permission error to
        # delete a directory they cannot read in the first place.
        scope = ("This check judges only inventory-listed paths and does not "
                 "authenticate the inventory, prove the release can run, or "
                 "verify that the directory name matches its release identity.")
        kinds = {finding.get("kind")
                 for finding in release.get("details", {}).get("offending", [])}
        if kinds & {"empty", "incomplete"}:
            notes.append(
                "A host plugin cache contains an empty or incomplete release "
                "directory; remove the directory or re-run the host refresh. "
                + scope)
        if "unchecked" in kinds:
            notes.append(
                "A host plugin release's inventory could not be checked because "
                "the inventory reader did not load; re-run doctor from a complete "
                "zmem installation. " + scope)
        if "unreadable" in kinds:
            notes.append(
                "A host plugin cache path could not be read; restore read "
                "access to it (or correct CLAUDE_CONFIG_DIR if the finding "
                "names it). " + scope)
    if by_id.get("claude-native-memory", {}).get("status") == "fail":
        notes.append(
            # Path-independent on purpose: the settings live under the
            # effective Claude root, which CLAUDE_CONFIG_DIR may relocate.
            "Disable Claude native memory yourself in Claude Code's settings; never let zmem auto-edit them."
        )
    if by_id.get("codex-native-memory", {}).get("status") == "fail":
        notes.append(
            "Disable Codex native memories in "
            f"{by_id['codex-native-memory']['details']['config_path']} "
            "before cutover; keep ZMem as the only durable memory layer."
        )
    if by_id.get("codex-hook-trust", {}).get("status") in ("warn", "fail"):
        notes.append(
            "After installing any Codex hook surface, trust the project and reapprove hooks so the new path is explicit and reviewable."
        )
    dup = by_id.get("duplicate-install", {})
    if dup.get("status") == "fail":
        ids = ", ".join(dup.get("details", {}).get("ids") or [])
        notes.append(
            f"Multiple enabled zmem installs are registered ({ids}); inspect "
            "both registries and disable or uninstall one yourself — doctor "
            "never edits host registries (issue #185)."
        )
    if by_id.get("marketplace-skew", {}).get("status") == "warn":
        notes.append(
            "An installed zmem cache version differs from its marketplace "
            "entry: refresh that host's plugin cache per the README Upgrade "
            "section, then re-run doctor to confirm the skew cleared "
            "(issue #185)."
        )
    if by_id.get("plugin-registries", {}).get("status") == "warn":
        notes.append(
            "A plugin registry names an install path or entry that no longer "
            "resolves: inspect the registry entry named in the details and "
            "remove or repair the stale entry yourself — doctor never edits "
            "host registries (issue #127)."
        )
    if by_id.get("project-pin", {}).get("status") == "warn":
        notes.append(
            "A project-scoped zmem pin is behind the enabled user-scope "
            "install; inspect the pinned project and align it deliberately "
            "(doctor never rewrites pins, issue #185)."
        )
    if by_id.get("untrusted-hook", {}).get("status") == "warn":
        notes.append(
            "A registered Codex hook is not approved or is disabled; approve "
            "or enable the listed events in Codex so each runs with explicit, "
            "reviewable consent (issue #185)."
        )
    orphan = by_id.get("orphan-store", {})
    if orphan.get("status") == "warn":
        path = orphan.get("details", {}).get("path")
        notes.append(
            f"A non-canonical store exists ({path}); inspect it, then merge "
            "it with `promote-store --from <path>` and retire it manually — "
            "doctor only inventories orphan stores and never deletes or "
            "migrates anything (issue #185)."
        )
    if by_id.get("zcode-native-memory", {}).get("status") == "fail":
        notes.append(
            "Disable ZCode native memory in ~/.zcode/v2/setting.json "
            "(memoryEnabled) yourself; never let zmem auto-edit host "
            "settings (issue #185)."
        )
    if by_id.get("inject-switch", {}).get("status") == "warn":
        notes.append(
            "Passive injection is disabled box-wide (ZMEM_INJECT=0). Unset the variable (or set it to 1) to re-enable recall injection; capture kept writing the whole time (issue #110)."
        )
    if by_id.get("served-drift", {}).get("status") == "warn":
        notes.append(
            "The served zmem tree differs from its release manifest: force a "
            "refresh of this host's plugin cache (re-run the install/discovery "
            "flow per README Upgrade, or re-mirror the release tag into the "
            "cache dir), then re-run doctor to confirm served-drift passes "
            "(issue #107)."
        )
    tok = by_id.get("mcp-token", {})
    if tok.get("status") == "warn" and tok.get("details", {}).get("unscoped_token"):
        notes.append(
            "Scope the MCP token: put it in a ZMEM_MCP_TOKEN_FILE JSON object with a namespaces allow-list; scoped tokens must pass an allowed namespace on every read (issue #65, 10.2)."
        )
    if by_id.get("schema-version", {}).get("status") == "warn":
        notes.append(
            f"Run the first writable zmem command only after the shared store path is correct; that first run may need to initialize or migrate schema v{CURRENT_SCHEMA_VERSION}."
        )
    training = by_id.get("training-dependency", {})
    if training.get("status") == "warn":
        command = training.get("details", {}).get("install_command")
        if command:
            notes.append(
                "PyArrow is unavailable for export-training. Install the "
                f"declared training dependency with {command}, then reload the "
                "host and rerun doctor."
            )
    capture = by_id.get("training-capture", {})
    if capture.get("status") == "warn":
        missing = capture.get("details", {}).get("missing_tables") or []
        details = capture.get("details", {})
        issues = details.get("issues", {}) or {}
        retention = details.get("retention", {}) or {}
        expired = retention.get(
            "expired_retention", issues.get("expired_retention", 0)
        )
        if missing:
            notes.append(
                "The local training capture tables are incomplete "
                f"({', '.join(missing)}); run a writable zmem command to let "
                "the additive initializer install them, then rerun doctor."
            )
        else:
            if issues:
                labels = ", ".join(
                    f"{name}={value}" for name, value in sorted(issues.items())
                )
                notes.append(
                    "Training capture integrity needs review "
                    f"({labels}); inspect the training-capture check and repair "
                    "the source workflow."
                )
            if expired:
                notes.append(
                    f"{expired} training capture record(s), including inactive "
                    "partials, exceeded the 30-day local retention window. Run "
                    f"`{_prefix()} purge-training-captures --confirm`; "
                    "doctor remains read-only, and session-cadence also sweeps "
                    "expired capture rows before backup."
                )
            elif not issues:
                notes.append(
                    "Training capture state needs review before export; inspect "
                    "the training-capture check and repair the source workflow, "
                    "then rerun doctor. Doctor never repairs capture rows."
                )
    staging = by_id.get("training-staging", {})
    if staging.get("status") == "warn":
        paths = staging.get("details", {}).get("paths") or []
        shown = ", ".join(str(path) for path in paths[:3])
        notes.append(
            "Training export staging output is present; confirm no export is "
            f"running, then remove the abandoned staging directory(s){': ' + shown if shown else ''}."
        )
    emb = by_id.get("embeddings", {})
    if emb.get("status") == "warn":
        reason = emb.get("details", {}).get("reason")
        details = emb.get("details", {})
        if reason == "imports_missing":
            # Name ONLY the modules actually reported missing (a partial install
            # may lack just one), not all three unconditionally.
            missing = details.get("missing_imports") or []
            if missing:
                pkgs = ", ".join(missing)
                notes.append(
                    f"Embeddings are disabled because the Python interpreter zmem "
                    f"resolves is missing: {pkgs}. Install the missing package(s) "
                    "in that interpreter to enable semantic recall/dedup; degraded "
                    "FTS5/lexical operation is supported meanwhile."
                )
            else:
                notes.append(
                    "Embeddings are disabled because the Python interpreter zmem "
                    "resolves is missing one or more of onnxruntime/tokenizers/numpy. "
                    "Install them in that interpreter to enable semantic "
                    "recall/dedup; degraded FTS5/lexical operation is supported meanwhile."
                )
        elif reason in ("model_file_missing", "tokenizer_missing"):
            # Both files are required — say so explicitly so a tokenizer-only
            # outage isn't mis-diagnosed as "add the model". Both files are
            # digest-verified on the load path against their pinned SHA-256s
            # (#418): minilm.onnx against the MINILM_SHA256 pin (model-
            # minilm-bbd7b466 asset) and tokenizer.json against its LFS-oid
            # pin — state each file's actual verification state, not an
            # operator-action claim.
            notes.append(
                "Embeddings are disabled because minilm.onnx and/or tokenizer.json "
                "are absent from the resolved models dir. Both files are required, "
                "and both are SHA-256-verified at load: minilm.onnx against the "
                "pinned model digest (set ZMEM_MODEL_URL to a source matching it "
                "plus ZMEM_MODEL_AUTODOWNLOAD=1) and tokenizer.json against its "
                "pinned digest (copy the tokenizer.json bundled with your zmem "
                "plugin install — skills/memory/models/tokenizer.json — into the "
                "resolved models dir; in a git checkout, `git lfs checkout "
                "skills/memory/models/tokenizer.json` works too). After enabling, "
                "run `reembed` to backfill existing rows. Degraded FTS5/lexical "
                "operation is supported meanwhile."
            )
        elif reason == "model_checksum_mismatch":
            # Issue #63, 8.1: name WHY a hash can differ from what the operator
            # expected, so nobody 'fixes' verification by disabling it. There
            # is deliberately NO unverified-load escape hatch. #418: the
            # reason covers BOTH artifacts' pins — name the file that
            # actually mismatched (checksum_artifact) instead of always
            # blaming minilm.onnx. Absent checksum_artifact (an older client's
            # status shape) keeps the model wording.
            note = details.get("note") or ""
            if details.get("checksum_artifact") == "tokenizer":
                # Tokenizer remediation must stay tokenizer-scoped: no
                # interpolation of the MODEL provenance note (that was the
                # PR-419 review finding — model release-asset advice rendered
                # under a tokenizer failure).
                notes.append(
                    "The installed tokenizer.json FAILED its SHA-256 pin "
                    "(the pin equals the byte digest of the upstream "
                    "Xenova/all-MiniLM-L6-v2 tokenizer.json). Restore the "
                    "pinned bytes: copy the tokenizer.json bundled with your "
                    "zmem plugin install (skills/memory/models/tokenizer.json) "
                    "into the resolved models dir, or download "
                    "https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/"
                    "main/tokenizer.json — its SHA-256 must equal the pin; "
                    "the tokenizer stays refused until then and embeddings "
                    "stay degraded."
                )
            else:
                notes.append(
                    "The installed minilm.onnx FAILED its checksum pin. "
                    + note
                    + " Restore the pinned bytes from the model-minilm-bbd7b466 "
                    "release asset (or point "
                    "ZMEM_MODEL_URL at a source matching the pinned SHA-256 with "
                    "ZMEM_MODEL_AUTODOWNLOAD=1); the model stays refused until then."
                )
        else:
            notes.append(
                "Embeddings are disabled; semantic recall/dedup is off (degraded "
                "FTS5/lexical mode is supported). See the README 'Embeddings' "
                "section to enable them, then run `reembed` to backfill."
            )
    return notes


def _render_human(report: dict) -> str:
    lines = []
    summary = report["summary"]
    lines.append(
        "zmem doctor: "
        f"{'OK' if report['ok'] else 'BLOCKED'} "
        f"(pass={summary['pass']} warn={summary['warn']} fail={summary['fail']} skip={summary['skip']} not_applicable={summary['not_applicable']})"
    )
    lines.append(f"Resolved store: {report['resolved_store']}")
    lines.append(f"Project namespace: {report.get('namespace') or '(not resolved)'}")
    if report.get("codex_home"):
        lines.append(f"Codex home: {report['codex_home']}")
    cleanup = report.get("training_staging_cleanup")
    if cleanup is not None:
        lines.append(
            "Training staging cleanup: "
            f"{cleanup.get('status', 'unknown')} "
            f"removed={len(cleanup.get('removed', []))} "
            f"skipped_recent={len(cleanup.get('skipped_recent', []))}"
        )
    lines.append("")
    for check in report["checks"]:
        lines.append(f"[{check['status'].upper()}] {check['id']}: {check['summary']}")
    # PR #341 review (PRR-012): --expiring was computed but never rendered,
    # and --format defaults to `human`, so the documented invocation printed
    # nothing about expiring rows. Render the section here. Issue #342: a
    # FAILED read renders as a failure line, never as "0 expiring". Issue
    # #349: unparseable deadlines get their own section.
    expiry_read_error = report.get("expiry_read_error")
    if expiry_read_error is not None:
        lines.append("")
        lines.append(f"Expiring: read failed ({expiry_read_error})")
    expiring_states = report.get("expiring_states")
    if expiring_states is not None:
        lines.append("")
        lines.append(f"Expiring within horizon: {len(expiring_states)}")
        for row in expiring_states:
            lines.append(
                f"- {row['inject_until']} {row['memory_id']} "
                f"({row['expiry_class']}) {row['namespace']} "
                f"{row['content_preview']}"
            )
    recently_expired = report.get("recently_expired_states")
    if recently_expired is not None:
        lines.append("")
        lines.append(f"Expired in the last 30 days: {len(recently_expired)}")
        for row in recently_expired:
            lines.append(
                f"- {row['inject_until']} {row['memory_id']} "
                f"({row['expiry_class']}) {row['namespace']} "
                f"{row['content_preview']}"
            )
        lines.append("Keep a fact that is still true: store.py renew --id <id>")
    unreadable_states = report.get("unreadable_expiry_states")
    if unreadable_states:
        lines.append("")
        lines.append(f"Unreadable deadlines: {len(unreadable_states)}")
        for row in unreadable_states:
            lines.append(
                f"- {row['inject_until']!r} {row['memory_id']} "
                f"({row['expiry_class']}) {row['namespace']} "
                f"{row['content_preview']}"
            )
    if report["recommendations"]:
        lines.append("")
        lines.append("Next steps:")
        for note in report["recommendations"]:
            lines.append(f"- {note}")
    return "\n".join(lines)


def _check_vec_ns_overfetch(resolved_store: Path, namespace: str | None = None) -> dict:
    """Report live-in-namespace vec rows vs ZMEM_VEC_NS_OVERFETCH (issue #58, 3.7).

    Warns when the ratio of live vec rows in the CURRENT namespace to the
    configured over-fetch factor is < 1, meaning the recall path's vec KNN
    window may not have enough rows to guarantee a same-namespace hit.
    PR-review fix PRR-031: the count is scoped to the resolved namespace when
    one is available (an all-namespaces count let unrelated-namespace volume
    mask the current namespace having none). Falls back to the all-namespace
    count when no namespace was resolved. Skipped when the store is
    absent/unreadable (already flagged by store-access).
    """
    from storelib.schema import (
        ZMEM_VEC_NS_OVERFETCH_DEFAULT,
        ZMEM_VEC_NS_OVERFETCH_ENV,
        _load_vec,
    )

    conn = _open_store_ro(resolved_store)
    if conn is None:
        return _check(
            "vec-ns-overfetch",
            "skip",
            "Store not available; skipped vec-ns-overfetch check.",
        )
    # The vec0 virtual table needs the sqlite-vec extension loaded into the
    # connection — _open_store_ro (deliberately minimal) does not load it, so
    # without this the query below raises "no such module: vec0" and the
    # check could never count anything on a real store (review follow-up to
    # PRR-002: the check was dead-on-arrival, not merely crash-prone).
    try:
        _load_vec(conn)
    except Exception:
        conn.close()
        return _check(
            "vec-ns-overfetch",
            "skip",
            "sqlite-vec extension unavailable; vec-ns-overfetch skipped.",
        )
    ns_filter = ""
    params: list = []
    if namespace:
        ns_filter = " AND m.namespace = ? "
        params.append(namespace)
    try:
        # PRR-002 fix: _open_store_ro returns default (tuple) rows — read the
        # aggregate positionally; the previous fetchone()["c"] raised TypeError
        # on every readable store containing memory_vec.
        row = conn.execute(
            "SELECT count(*) FROM memory_vec mv "
            "JOIN memory m ON m.id = mv.memory_id "
            "WHERE m.superseded_at IS NULL" + ns_filter,
            params,
        ).fetchone()
        ns_rows = int(row[0]) if row else 0
    except (sqlite3.OperationalError, TypeError, ValueError):
        return _check(
            "vec-ns-overfetch",
            "skip",
            "memory_vec table not present; vec-ns-overfetch skipped.",
        )
    finally:
        conn.close()

    # PRR-005 fix: reject non-finite overrides (nan/inf parse as floats but
    # poison every downstream int()/ratio computation); fall back to default.
    raw_env = os.environ.get(ZMEM_VEC_NS_OVERFETCH_ENV, "")
    overfetch = float(ZMEM_VEC_NS_OVERFETCH_DEFAULT)
    if raw_env:
        try:
            candidate = float(raw_env)
            if candidate == candidate and candidate not in (
                float("inf"),
                float("-inf"),
            ):
                overfetch = candidate
        except ValueError:
            pass
    ratio = (ns_rows / overfetch) if overfetch > 0 else 0.0
    status = "pass" if ratio >= 1.0 else "warn"
    summary = (
        f"vec-ns-overfetch: live_vec_rows(namespace={namespace or 'ALL'})={ns_rows} "
        f"ZMEM_VEC_NS_OVERFETCH={overfetch:g} ratio={ratio:.2f}"
    )
    return _check(
        "vec-ns-overfetch",
        status,
        summary,
        namespace=namespace,
        live_vec_rows=ns_rows,
        zmem_vec_ns_overfetch=overfetch,
        ratio=ratio,
    )


def _check_hybrid_default() -> dict:
    """Report whether the hybrid default can fire (issue #58, 3.7, 3.3).

    Surfaces the embeddings availability so the operator can see whether
    `recall` will use hybrid (default when embeddings are available) or
    lexical-only. Status is `pass` when embeddings are available, `info`
    when unavailable (the default still works — it just falls back to
    lexical, a SUPPORTED degraded state, so it must not flip `ok`), `warn`
    when the probe itself errors.

    PRR-001R fix: `embeddings` is NOT importable at module scope (its import
    may fail on a bare interpreter); use the same sys.path-guarded local
    import `_check_embeddings` uses. The previous module-level reference
    NameError'd into the except branch on every box, permanently reporting
    "probe failed: NameError" and leaving the "info" path (and its counts
    aggregation) dead code.
    """
    saved_path = sys.path[:]
    sys.path.insert(0, os.path.dirname(__file__))
    try:
        import embeddings  # type: ignore
    except Exception as exc:
        return _check(
            "hybrid-default",
            "warn",
            f"hybrid-default: embeddings module not importable "
            f"({type(exc).__name__}); recall defaults to lexical.",
        )
    finally:
        sys.path[:] = saved_path
    try:
        st = embeddings.availability_status()
    except Exception as exc:
        return _check(
            "hybrid-default",
            "warn",
            f"hybrid-default: availability probe failed: {type(exc).__name__}: {exc}",
        )
    available = bool(st.get("available"))
    reason = st.get("reason") or "unknown"
    status = "pass" if available else "info"
    worker_enabled = os.environ.get("ZMEM_EMBEDDING_WORKER") == "1"
    summary = f"hybrid-default: embeddings.available={available} reason={reason}"
    if worker_enabled:
        summary += (" (worker recall status probe; actual recall may fall back to lexical "
                    "if its embedding request fails)")
    return _check(
        "hybrid-default",
        status,
        summary,
        available=available,
        reason=reason,
        **({"backend": "worker", "scope": "recall_status_probe"} if worker_enabled else {}),
        missing_imports=st.get("missing_imports", []),
    )


def _store_path_is_temp(resolved_store: Path) -> bool:
    """True when the resolved store lives under the system temp directory —
    the ONLY place where running the test-only `fake` profile counts as sane.
    Best-effort: any resolution error means 'not temp' (fail loud)."""
    import tempfile as _tempfile

    try:
        return resolved_store.resolve().is_relative_to(
            Path(_tempfile.gettempdir()).resolve()
        )
    except Exception:
        return False


def _embedding_health_warnings(
    *,
    active_profile,
    embeddings_available: bool,
    matches_store,  # bool | None
    total_live,  # int | None
    with_emb,  # int | None
    store_is_temp: bool,
) -> list:
    """Pure decision core of _check_embeddings_health warnings (unit-tested
    directly because the real conditions need a provisioned runtime that
    model-absent CI cannot provide)."""
    warnings: list = []
    if active_profile == "fake" and not store_is_temp:
        warnings.append(
            "ZMEM_EMBED_PROFILE=fake is active on a NON-temporary store — "
            "rows written now are deterministic placeholders, not "
            "semantic vectors. Unset it for real use."
        )
    if (
        embeddings_available
        and active_profile != "fake"
        and matches_store is not False
        and total_live
        and with_emb == 0
    ):
        warnings.append(
            "hybrid recall default is ON but this store has ZERO embedded "
            "rows — the vector lane has nothing to fuse. Run "
            f"`{_prefix()} reembed` to backfill once the model files are in place."
        )
    return warnings


def _check_embeddings_health(resolved_store: Path, availability: dict | None = None) -> dict:
    """Store-side embedding health (issue #63, 8.4).

    One read-only aggregation over the resolved store: active profile vs the
    dimension actually committed to the store, rows with/without embeddings,
    shipped-profile inventory, and two operator-safety warnings:
      - fake profile on anything NOT under the system temp dir (a forgotten
        ZMEM_EMBED_PROFILE=fake export must be loud, wherever the store lives);
      - hybrid default is available but zero live rows carry embeddings.
    Advisory only: warn/info statuses, never `fail`.
    """
    import tempfile as _tempfile

    try:
        import embeddings  # type: ignore
    except Exception as exc:
        return _check(
            "embeddings_health",
            "skip",
            f"embeddings module unavailable ({type(exc).__name__})",
        )

    st = availability if availability is not None else _local_embedding_status(embeddings)
    details: dict = {
        "active_profile": st.get("profile"),
        "requested_profile": st.get("requested_profile"),
        "effective_lane": st.get("effective_lane"),
        "lane_reason": st.get("lane_reason"),
        "dim": st.get("dim"),
        "checksum_ok": st.get("checksum_ok"),
    }
    if os.environ.get("ZMEM_EMBEDDING_WORKER") == "1":
        details["availability_scope"] = "local_write"
    if st.get("note"):
        details["note"] = st["note"]

    total_live = with_emb = without_emb = live_dim = declared_dim = None
    meta_profile = None
    last_embed = None
    last_index = None
    store_ok = False
    if resolved_store.exists():
        conn = _open_store_ro(resolved_store)
        if conn is not None:
            try:
                row = conn.execute(
                    "SELECT COUNT(*), "
                    "SUM(embedding IS NOT NULL), "
                    # Zero-length blobs count as unembedded here too: the
                    # canary lane probe and store.py embedding-health both use
                    # `embedding IS NULL OR length(embedding) = 0`, and a
                    # shared field name must carry one shared predicate.
                    "SUM(embedding IS NULL OR length(embedding) = 0) "
                    "FROM memory WHERE superseded_at IS NULL"
                ).fetchone()
                if row is not None:
                    total_live = int(row[0] or 0)
                    with_emb = int(row[1] or 0)
                    without_emb = int(row[2] or 0)
                row2 = conn.execute(
                    "SELECT length(embedding)/4 FROM memory "
                    "WHERE embedding IS NOT NULL LIMIT 1"
                ).fetchone()
                live_dim = int(row2[0]) if row2 and row2[0] else None
                try:
                    row3 = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' "
                        "AND name='memory_vec'"
                    ).fetchone()
                    if row3 and row3[0]:
                        m = re.search(r"float\[(\d+)\]", row3[0], re.IGNORECASE)
                        declared_dim = int(m.group(1)) if m else None
                except sqlite3.Error:
                    pass
                try:
                    row4 = conn.execute(
                        "SELECT value FROM meta WHERE key='embedding_profile'"
                    ).fetchone()
                    meta_profile = row4[0] if row4 else None
                except sqlite3.Error:
                    pass
                # Issue #131: shared lane vocabulary — the backlog count and
                # the two last-successful watermarks join the health details
                # so doctor, the store-side embedding-health command, and the
                # canary lanes object all speak the same field names.
                try:
                    row5 = conn.execute(
                        "SELECT MAX(embedded_at) FROM memory "
                        "WHERE superseded_at IS NULL"
                    ).fetchone()
                    last_embed = row5[0] if row5 else None
                except sqlite3.Error:
                    last_embed = None
                try:
                    row6 = conn.execute(
                        "SELECT value FROM meta "
                        "WHERE key='last_successful_index'"
                    ).fetchone()
                    last_index = row6[0] if row6 else None
                except sqlite3.Error:
                    last_index = None
                store_ok = True
            except sqlite3.Error:
                store_ok = False
            finally:
                conn.close()

    details.update(
        store_read=store_ok,
        live_memories=total_live,
        rows_with_embedding=with_emb,
        rows_without_embedding=without_emb,
        unembedded_backlog=without_emb,
        last_successful_embed=last_embed,
        last_successful_index=last_index,
        stored_dim=live_dim,
        declared_vec_dim=declared_dim,
        last_rebuilt_profile=meta_profile,
        matches_store=(
            None if live_dim is None or st.get("dim") is None else st["dim"] == live_dim
        ),
    )

    shipped = []
    try:
        import embed_profiles as ep

        models_dir = Path(str(st.get("models_dir", "")))
        for name, entry in sorted(ep.PROFILES.items()):
            if name == "fake":
                installed = True
            else:
                mf = entry.get("model_file", "")
                installed = bool(mf) and (models_dir / mf).is_file()
            shipped.append(
                {
                    "name": name,
                    "hf_id": entry.get("hf_id", ""),
                    "dim": entry.get("dim"),
                    "installed": installed,
                }
            )
    except Exception:
        shipped = []
    details["shipped_profiles"] = shipped

    # Issue #63 zax-review L3 / PRR-005 (restored after an isolation-revert
    # dropped it once): surface the cross-encoder state. An enabled-but-
    # missing model silently degrades to no rerank; that must be visible in
    # the operator's primary diagnostic, not just doc prose. Issue #126
    # default flip: the enabled bit is routed through cross_encoder.enabled()
    # (unset = ON) instead of a local re-parse, so doctor can never disagree
    # with the dispatch gate.
    try:
        import storelib.cross_encoder as _ce_gate  # noqa: E402

        ce_enabled = _ce_gate.enabled()
        ce_model_cfg = (os.environ.get("ZMEM_CROSS_ENCODER_MODEL") or "").strip()
        ce_model_present = bool(ce_model_cfg) and Path(ce_model_cfg).is_file()
        ce_tok_present = False
        if ce_model_cfg:
            sibling = Path(ce_model_cfg).parent / "tokenizer.json"
            ce_tok_present = sibling.is_file()
        # Issue #125: profile, resolved path, checksum state, passive,
        # shadow, and autodownload state. Advisory-only (never fails this
        # check, never downloads); checksum_state compares the resolved
        # model against the mini-pair-scorer profile digest regardless of
        # how the path was resolved — an operator-supplied file whose bytes
        # differ reports "mismatch" informationally while the load policy
        # stays operator-vouched. #418: load_policy names that policy
        # explicitly per leg (see the load_policy construction below).
        ce_profile = ce_profile_name = None
        ce_model_resolved = ""
        ce_tok_resolved = ""
        ce_checksum_state = "missing"
        ce_tokenizer_state = "not-applicable"
        try:
            # doctor.py lives in the scripts dir itself; make the sibling
            # profile/cross-encoder modules importable when doctor is loaded
            # as a module (e.g. from tests) rather than run as a script.
            _scripts_dir = str(Path(__file__).resolve().parent)
            if _scripts_dir not in sys.path:
                sys.path.insert(0, _scripts_dir)
            import cross_encoder_profiles as _ce_profiles  # noqa: E402
            import storelib.cross_encoder as _ce  # noqa: E402

            ce_profile = _ce_profiles.resolve_profile()
            ce_profile_name = _ce_profiles.DEFAULT_PROFILE
            model_path, _tok_path = _ce.resolve_model_paths()
            ce_model_resolved = model_path or ""
            ce_tok_resolved = _tok_path or ""
            if model_path:
                model_file = Path(model_path)
                if not model_file.is_file():
                    ce_checksum_state = "missing"
                else:
                    try:
                        digest = hashlib.sha256()
                        with open(model_file, "rb") as fh:
                            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                                digest.update(chunk)
                    except OSError:
                        # Present but unreadable must not be misreported as
                        # absent (reviewer round 1, finding 1).
                        ce_checksum_state = "unreadable"
                    else:
                        if (
                            digest.hexdigest()
                            == (ce_profile.get("sha256") or "").lower()
                        ):
                            ce_checksum_state = "verified"
                        else:
                            ce_checksum_state = "mismatch"
            # #418 (PR-419 review PRR-008): the tokenizer half of the pair is
            # pinned too — report its OWN state so "verified" on the model can
            # no longer coexist silently with a loader-refused tokenizer.
            ce_tokenizer_state = "not-applicable"
            if _tok_path and ce_profile:
                tok_file = Path(_tok_path)
                if not tok_file.is_file():
                    ce_tokenizer_state = "missing"
                else:
                    try:
                        tok_digest = hashlib.sha256()
                        with open(tok_file, "rb") as fh:
                            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                                tok_digest.update(chunk)
                    except OSError:
                        ce_tokenizer_state = "unreadable"
                    else:
                        ce_tokenizer_state = (
                            "verified"
                            if tok_digest.hexdigest()
                            == (ce_profile.get("tokenizer_sha256") or "").lower()
                            else "mismatch"
                        )
        except Exception:
            ce_profile = None
        passive_on = os.environ.get("ZMEM_CROSS_ENCODER_PASSIVE", "0") == "1"
        shadow_on = os.environ.get("ZMEM_CROSS_ENCODER_SHADOW", "0") == "1"
        autodl = os.environ.get("ZMEM_MODEL_AUTODOWNLOAD", "0") == "1"
        # #418: state the LOAD-POLICY truth for each leg. Explicit leg: the
        # operator named the model file, so BOTH it and its sibling
        # tokenizer.json are operator-vouched (no pins apply; checksum_state
        # above stays informational). Profile leg: BOTH artifacts are
        # digest-verified on the load path against the profile pins.
        ce_load_policy = (
            "explicit-operator-vouched" if ce_model_cfg else "profile-pinned"
        )
        details["cross_encoder"] = {
            "enabled": ce_enabled,
            "model_path_configured": ce_model_cfg,
            "model_file_present": ce_model_present,
            "tokenizer_file_present": ce_tok_present if ce_model_cfg else None,
            "profile": ce_profile_name,
            "model_path": ce_model_resolved,
            "tokenizer_path": ce_tok_resolved,
            "checksum_state": ce_checksum_state,
            "tokenizer_state": ce_tokenizer_state,
            "load_policy": ce_load_policy,
            "passive": passive_on,
            "shadow": shadow_on,
            "autodownload": "enabled" if autodl else "disabled",
        }
    except Exception:
        pass

    active = st.get("profile")
    warnings = _embedding_health_warnings(
        active_profile=active,
        embeddings_available=bool(st.get("available")),
        matches_store=details["matches_store"],
        total_live=total_live,
        with_emb=with_emb,
        store_is_temp=_store_path_is_temp(resolved_store),
    )
    if details["matches_store"] is False:
        status = "warn"
        summary = (
            f"profile '{active}' dim {st.get('dim')} does NOT match the "
            f"store's committed {live_dim}-dim data; commands that embed are "
            "refused until `reembed --all` converts the store."
        )
    elif warnings:
        status = "warn"
        summary = "; ".join(warnings)
    elif not resolved_store.exists():
        status = "info"
        summary = "no store yet at the resolved path - nothing to report."
    else:
        status = "pass"
        parts = [
            f"profile '{active}'",
            f"stored {live_dim}-dim" if live_dim else "no committed vectors yet",
            (
                f"{with_emb}/{total_live} rows embedded"
                if total_live is not None
                else ""
            ),
        ]
        summary = ", ".join(x for x in parts if x)
        if active == "fake":
            summary += " (test profile on a temporary store)"
    return _check("embeddings_health", status, summary, **details)


def _same_file(left, right) -> bool:
    """Case-robust same-file comparison (Windows paths compare equal across
    case/separator variance). Prefers true inode identity when both paths
    exist (a hard-link alias of the host-default store must not slip past
    the miss-rate guard — swarm-review PRR-006), falling back to
    realpath comparison for absent paths."""
    try:
        lp, rp = Path(left), Path(right)
        if lp.exists() and rp.exists():
            return lp.samefile(rp)
    except (TypeError, ValueError, OSError):
        pass
    try:
        return os.path.normcase(os.path.realpath(str(left))) == os.path.normcase(
            os.path.realpath(str(right))
        )
    except (TypeError, ValueError, OSError):
        return False


def _nonnegative_int(value: str) -> int:
    """argparse type rejecting negative ints (swarm-review PRR-001: a
    negative miss window inverts the interval and silently misclassifies)."""
    try:
        iv = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {value!r}")
    if iv < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0 (got {value})")
    return iv


def _positive_int(value: str) -> int:
    """argparse type with a floor of 1 (swarm-review PRR-015: --miss-limit
    0 silently coerced to 1)."""
    try:
        iv = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer: {value!r}")
    if iv < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1 (got {value})")
    return iv


def _positive_float(value: str) -> float:
    """argparse type for finite positive durations."""
    try:
        fv = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number: {value!r}")
    if not math.isfinite(fv) or fv <= 0:
        raise argparse.ArgumentTypeError(f"must be finite and > 0 (got {value})")
    return fv


def _check_miss_rate(
    resolved_store: "str | Path", opts: dict, store_explicit: bool = False
) -> dict:
    """Issue #94: the miss-rate join (failures × store recall × bg-log
    injections), opt-in via --miss-rate.

    Guard first, twice (broad-review M1): (1) the join REQUIRES an explicit
    ``--store`` — env-resolved stores are never sufficient, because an
    ambient ZMEM_STORE/ZMEM_DATA (a documented deployment mode) would
    otherwise silently point the join at the live store while the
    clean-env host-default comparison looks the other way; (2) even an
    explicit ``--store`` is REFUSED when it resolves to the host-default
    store (scripts/eval_self_corpus.py pattern) — the operator takes a
    snapshot and points --store at the copy. Either refusal is loud
    (status fail) and the join is NOT executed.
    """
    try:
        from storelib import miss_rate
    except Exception:
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            from storelib import miss_rate  # type: ignore
        except Exception as exc:
            return _check("miss-rate", "fail", f"join library import failed: {exc}")
    remediation = (
        "snapshot the store into a temp dir — copy store.sqlite AND any "
        "store.sqlite-wal/-shm beside it (plus zmem-decisions.log, its "
        "rotated segments (.1 .. .N per ZMEM_LOG_ROTATIONS), and "
        "zmem-bg.log, plus the ops/ ring dir "
        "when present) — then re-run with --store <snapshot path>. exit 1 "
        "from --miss-rate most often means exactly this: snapshot the "
        "store and re-run with --store."
    )
    if not store_explicit:
        return _check(
            "miss-rate",
            "fail",
            "REFUSED: --miss-rate requires an explicit --store — the join "
            "reads session data, so it must be pointed at a snapshot copy, "
            "never an env-resolved (possibly live) store",
            remediation=remediation,
            resolved_store=_display_path(resolved_store),
        )
    try:
        host_default = miss_rate.host_default_store()
    except Exception as exc:
        return _check(
            "miss-rate", "fail", f"host-default store resolution failed: {exc}"
        )
    if _same_file(resolved_store, host_default):
        return _check(
            "miss-rate",
            "fail",
            "REFUSED: the --store path resolves to the host-default store "
            "— the miss-rate join reads session data and must be pointed "
            "at a snapshot copy, never the live store",
            remediation=remediation,
            resolved_store=_display_path(resolved_store),
            host_default=_display_path(host_default),
        )
    try:
        report = miss_rate.run_miss_report(
            store_path=resolved_store,
            db_path=opts.get("db"),
            transcripts=opts.get("transcripts") or (),
            bg_log_path=opts.get("bg_log"),
            window_before_s=opts.get("window_before_s", 1800),
            window_after_s=opts.get("window_after_s", 300),
            limit=opts.get("limit", 200),
            verbose=bool(opts.get("verbose")),
            min_token_overlap=opts.get("min_overlap", 2),
        )
    except Exception as exc:
        return _check("miss-rate", "fail", f"join failed: {type(exc).__name__}: {exc}")
    if report.get("error"):
        return _check("miss-rate", "fail", f"join failed: {report['error']}")
    counts = report["counts"]
    status = "pass"
    if report.get("db_error"):
        # PRR-002: a broken failure substrate must not read as a clean run.
        status = "warn"
    elif not report.get("failures_examined"):
        status = "warn"
    elif not report.get("bg_log_decision_lines"):
        status = "warn"
    elif (
        counts["missed"] == 0
        and counts["surfaced_sid"] == 0
        and counts["surfaced_legacy"] == 0
    ):
        # PRR-007 / cubic #6: the operator asked for a rate and the run has
        # no denominator (every failure capture-gap/no-query) — that is not
        # a clean pass. The human render prints only the summary line, so
        # the status must carry what the JSON caveat says.
        status = "warn"
    summary = (
        f"{report['failures_examined']} failures — "
        f"missed {counts['missed']}, "
        f"surfaced (sid) {counts['surfaced_sid']}, "
        f"surfaced (legacy) {counts['surfaced_legacy']}, "
        f"capture-gap {counts['capture_gap']}, "
        f"no-query {counts['no_query']}"
    )
    # Issue #116 (AC3): the B-1 window's over-budget decision count — the
    # verifier that the injection token budget is a measured hard ceiling.
    # Additive; a missing key (older report shape) renders nothing.
    if "over_budget" in report:
        summary += f", over-budget {report['over_budget']}"
    # Issue #136 (review round): per-arm attribution from the decision log's
    # additive arms= field — decisions each arm carried (post>0), split by
    # whether the decision injected anything ("inj/silent"). Additive
    # render; a missing key (older report shape) renders nothing, and a log
    # with no arms= lines at all (pre-#136) renders nothing rather than a
    # row of zeros.
    arm_rep = report.get("arms") or {}
    if (arm_rep.get("lines_with_arms") or 0) > 0:
        arm_bits = []
        # v18 (#178 review CL2-20): miss_rate emits five arms; the doctor
        # renderer still iterated the four-arm tuple, so temporal-only
        # carries were invisible in the operator summary.
        for _a in ("fts", "vec", "ent", "graph", "temporal"):
            _b = (arm_rep.get("carried") or {}).get(_a) or {}
            if _b.get("injected", 0) or _b.get("silent", 0):
                arm_bits.append(
                    "{0} {1}/{2}".format(_a, _b.get("injected", 0), _b.get("silent", 0))
                )
        if arm_bits:
            summary += "; arm attribution carried (inj/silent): " + ", ".join(arm_bits)
    # Issue #129: both directions always print together. The counter
    # subtree is best-effort in the join (a failure degrades to a caveat
    # inside it), so guard the read.
    fi = report.get("false_injection") or {}
    fi_overall = fi.get("overall") or {}
    fi_degraded = bool(fi.get("degraded"))
    if fi_degraded:
        # Review PRR-006: a crashed counter must not read as a genuine
        # zero — the old else-branch printed "no injected decision lines"
        # for both. Degrade the status so a passing check cannot hide the
        # failure; the cause stays in false_injection.caveats.
        status = "warn"
        fi_caveats = fi.get("caveats") or []
        summary += "; false-injection counter DEGRADED (%s)" % (
            fi_caveats[0] if fi_caveats else "unknown cause"
        )
    if fi_overall.get("injected"):
        summary += (
            f"; false-injection {fi_overall.get('false', 0)}/"
            f"{fi_overall.get('injected', 0)} injected lines unreferenced "
            f"(rate {fi_overall.get('false_rate')}, "
            f"min_overlap {fi.get('min_token_overlap', 2)})"
        )
        for m, b in sorted((fi.get("per_moment") or {}).items()):
            summary += (
                f"; [{m}] {b.get('false', 0)}/{b.get('injected', 0)}"
                f" (rate {b.get('false_rate')})"
            )
    elif not fi_degraded:
        summary += "; false-injection: no injected decision lines in the log"
    # Issue #153: the JSON report carries the complete deterministic named
    # lane/moment projection.  Keep the human check concise while making the
    # presence of that projection visible; lane-less and compatibility
    # moments remain available in report.attribution.aggregate.
    matrix = report.get("lane_moment_matrix")
    if isinstance(matrix, list) and len(matrix) == 20:
        nonzero = sum(
            1 for row in matrix if isinstance(row, dict) and row.get("count", 0)
        )
        summary += f"; attribution matrix 20 cells ({nonzero} non-empty)"
    return _check("miss-rate", status, summary, report=report)


# --- Fleet checks (issue #291, Workstream T PR 12) ---------------------------
#
# `doctor --fleet` adds seven broker-machine checks after the existing
# fleet-remote check. Design constraints (plan REV 4):
#   * every check is read-only and NON-CREATING (plain Path math, never
#     fleet.snapshot._snapshot_paths/_broker_dir, which mkdir);
#   * the hub probe is stdlib urllib (reachability, not protocol
#     correctness); hello compatibility goes through the REAL transport
#     (`fleet.transport.McpHttp.hello`) with its ACTUAL failure envelopes;
#   * the principal check has two lanes: the HUB lane validates the plural
#     ZMEM_MCP_TOKENS_FILE map directly (never importing server auth —
#     load_principal_map exits on error, the #369 precedent), the BROKER
#     lane consumes the authenticated-hello result (the installed
#     per-broker credential is a singular token file the hub validates);
#   * no token VALUE is ever reported — only shapes and counts.

_FLEET_PROBE_TIMEOUT_S = 3.0
_FLEET_FDE_PROBE_ENV = "ZMEM_FLEET_FDE_PROBE"
_FLEET_HELPER_TIMEOUT_S = 10.0


def _fleet_remote_url() -> str:
    """The configured hub URL (issue #287 chain: ZMEM_REMOTE_URL, else the
    Hermes-side ZMEM_MCP_URL)."""
    return (os.environ.get("ZMEM_REMOTE_URL", "")
            or os.environ.get("ZMEM_MCP_URL", "")).strip()


def _check_fleet_deepseek() -> dict:
    """DeepSeek adapter diagnostics (issue #375 AC5): installed runtime/
    bundle version, selected profile, activation state, backend/principal
    resolution, snapshot state and pending queue depth. Read-only; no
    credential values are ever reported."""
    import json as _json
    root = Path(__file__).resolve().parents[3]
    manifest = root / "deepseek-plugin" / "plugin.json"
    if not manifest.is_file():
        return _check("deepseek-plugin", "warn",
                      "deepseek-plugin/ is not present (native adapter "
                      "not installed on this machine)")
    try:
        meta = _json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _check("deepseek-plugin", "fail",
                      f"deepseek-plugin/plugin.json unreadable: {exc}")
    runtime = meta.get("runtime") if isinstance(meta.get("runtime"),
                                                dict) else {}
    remote = bool((os.environ.get("ZMEM_REMOTE_URL", "") or "").strip())
    principal = "hub-authenticated" if remote else "local"
    profile = (os.environ.get("ZMEM_DEEPSEEK_PROFILE", "") or "").strip()
    try:
        import host as _host
        snap_state, _meta = _fleet_snapshot_state(
            _host.resolve_store_path())
    except Exception:
        snap_state = "unknown"
    queue_depth = 0
    try:
        import host as _host
        store_dir = _host.resolve_store_path().parent
        for q in sorted((store_dir / "queue").glob("ops-*.jsonl")):
            for line in q.read_text(encoding="utf-8",
                                    errors="replace").splitlines():
                try:
                    if _json.loads(line).get("status") == "pending":
                        queue_depth += 1
                except ValueError:
                    continue
    except Exception:
        pass
    summary = (f"plugin version {meta.get('version', '?')} runtime "
               f"{runtime.get('tested', '?')} backend "
               f"{'remote' if remote else 'local'} principal {principal} "
               f"snapshot {snap_state} pending-queue {queue_depth} "
               "activation restart-required (no HMR; restart the host to "
               "load the cordis.yml profile row)"
               + (f" profile {profile}" if profile else
                  " profile <unset (cordis.yml row)>"))
    return _check("deepseek-plugin", "pass", summary)


def _check_fleet_hub_reachable() -> dict:
    """Reachability only: ANY HTTP response (including 4xx/5xx) proves the
    endpoint answered; refused/timeout/bad URL is a fail."""
    import urllib.error
    import urllib.parse
    import urllib.request

    url = _fleet_remote_url()
    if not url:
        return _check(
            "fleet-hub-reachable", "skip",
            "Fleet remote mode not configured (ZMEM_REMOTE_URL unset).")
    details: dict[str, object] = {"remote_url": url}
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        return _check(
            "fleet-hub-reachable", "fail",
            f"Unsupported hub URL scheme {scheme!r} (expected http/https): "
            f"{url}", **details)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    # ProxyHandler({}) disables ambient proxies: the hub is tailnet-local,
    # and a proxy turns "connection refused" into a proxy 502 (a false
    # reachable-pass); the frozen fleet test depends on that determinism.
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        resp = opener.open(urllib.request.Request(url, method="GET"),
                           timeout=_FLEET_PROBE_TIMEOUT_S)
        with resp:
            resp.read(1)
        return _check("fleet-hub-reachable", "pass",
                      "Hub answered at the configured URL.", **details)
    except urllib.error.HTTPError as exc:
        with exc:
            exc.read(1)
        details["http_status"] = exc.code
        if 300 <= exc.code < 400:
            return _check(
                "fleet-hub-reachable", "fail",
                f"Hub URL redirects (HTTP {exc.code}) - a hub must answer "
                "directly at the configured URL.", **details)
        note = "" if exc.code < 500 else " (backend unhealthy — 5xx)"
        return _check("fleet-hub-reachable", "pass",
                      f"Hub reachable: HTTP {exc.code}{note}.", **details)
    except Exception as exc:  # noqa: BLE001 - refusal/timeout/parse, reported
        return _check("fleet-hub-reachable", "fail",
                      f"Hub unreachable at {url}: {exc}", **details)


def _fleet_hello_once() -> tuple[str, str, dict]:
    """One authenticated hello through the REAL transport.

    Returns (verdict, summary, details) with verdict pass/fail/skip using
    the transport's ACTUAL envelopes: the hub's SUCCESS payload carries
    negotiation fields with NO ``ok`` member (detected by shape), connect
    failures collapse to ``{'ok': False, 'reason': 'hub-unreachable'}``
    (skip — fleet-hub-reachable owns that verdict), rejected credentials
    are ``authorization_denied`` (FAIL, naming the token settings — issue
    #700), and EVERY other reachable-but-unsuccessful result is a FAIL
    (the plan-critic round-3 taxonomy).
    """
    try:
        from fleet import transport as fleet_transport  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - optional surface on dev boxes
        return ("skip", f"fleet.transport unavailable: {exc}", {})
    url = _fleet_remote_url()
    if not url:
        return ("skip", "No hub URL configured.", {})
    deadline_s = _FLEET_PROBE_TIMEOUT_S + 3.0
    try:
        http = fleet_transport.McpHttp(
            url=url, executor=fleet_transport.DeadlineExecutor(),
            deadline_s=deadline_s)
        _hello_started = time.monotonic()
        payload = http.hello()
        _hello_elapsed = time.monotonic() - _hello_started
    except Exception as exc:  # noqa: BLE001 - hello itself fails open
        payload = {"ok": False, "reason": f"hello-call-error: {exc}"}
        _hello_elapsed = 0.0
    details: dict[str, object] = {}
    if isinstance(payload, dict) and isinstance(
            payload.get("supported_protocol_majors"), list):
        # Success shape (no ``ok`` member on success by design).
        hub_window = [m for m in payload["supported_protocol_majors"]
                      if isinstance(m, int) and not isinstance(m, bool)]
        client_major = fleet_transport.CLIENT_PROTOCOL_MAJOR
        details["hub_supported_majors"] = hub_window
        details["client_major"] = client_major
        if client_major in hub_window:
            return ("pass", "Hub hello negotiated a compatible protocol "
                    f"window (client major {client_major}).", details)
        return ("fail", f"Hub protocol window {hub_window} excludes client "
                f"major {client_major}.", details)
    reason = payload.get("reason") if isinstance(payload, dict) else None
    details["reason"] = reason
    details["elapsed_s"] = round(_hello_elapsed, 2)
    if reason == fleet_transport.REASON_HUB_UNREACHABLE:
        return ("skip", "Hub unreachable (see fleet-hub-reachable).", details)
    if reason == "authorization_denied":
        return ("fail", "The hub rejected the token (HTTP 401 or 403). Check "
                "ZMEM_MCP_TOKEN or ZMEM_MCP_TOKEN_FILE on this machine.",
                details)
    if reason == fleet_transport.REASON_EMPTY_POOL and (
            _hello_elapsed >= deadline_s * 0.95):
        # DeadlineExecutor returns None on a deadline hit and hello maps a
        # non-dict payload to the empty-pool envelope - a slow-but-alive
        # hub must not be reported as an auth/compat failure (PRR-013).
        details["timeout"] = True
        return ("skip",
                f"Hub did not answer the hello inside the {deadline_s:.0f}s "
                "probe deadline (timeout, not an auth failure).", details)
    return ("fail", f"Authenticated hello unsuccessful: {reason}", details)


def _check_fleet_hello_compat(hello: tuple[str, str, dict]) -> dict:
    verdict, summary, details = hello
    if verdict == "pass":
        return _check("fleet-hello-compat", "pass", summary, **details)
    if verdict == "skip":
        return _check("fleet-hello-compat", "skip", summary, **details)
    return _check("fleet-hello-compat", "fail", summary, **details)


# -- principal-map file-permission verdict (issue #406) --------------------
#
# Logic parity with hermes-plugin/server/auth.py's copy (mode/ACE verdict strings byte-identical; the inspection-failure verb differs: serve vs pass) (the
# repo's parser-mirror precedent: doctor never imports server auth); a supp
# test pins the parity. The verdict answers one question: does the map
# file's permission shape expose its bearer entries beyond the owner-only
# contract the installers enforce at creation (install-hub.sh mode 0600;
# install-hub.ps1 no broad allow ACE)?

# os.stat on NTFS synthesizes st_mode from only the readonly attribute, so
# S_IMODE is always one of these two shapes there regardless of the real
# DACL. A finer-grained mode on nt is therefore an authoritative stat (a
# POSIX-ish mount or a deliberate injection) and the mode leg applies to it;
# the synthesized shapes defer to the DACL leg.
_WINDOWS_SYNTHESIZED_MODES = frozenset({0o666, 0o444})

# The enforceable Windows boundary matching install-hub.ps1's refusal list.
# NOT owner-relative on purpose: real Windows user-profile directories
# inherit allow-ACEs for machine-local SIDs (S-1-5-21-*, including
# unresolvable per-app capability SIDs and sandbox groups) that do not make
# the file readable by other accounts' broad groups — an owner-relative
# policy false-refuses every legitimate developer/CI map (verified by probe
# during implementation). Broad well-known principals are the real exposure.
_NT_BROAD_SIDS = frozenset({"S-1-1-0", "S-1-5-32-545", "S-1-5-11"})

_ACCESS_ALLOWED_ACE_TYPE = 0x0


def _map_mode_problem(st):
    """POSIX mode-bits verdict over a stat result (pure; parity-tested)."""
    imode = _stat.S_IMODE(st.st_mode)
    if not (imode & 0o077):
        return None
    if os.name == "nt" and imode in _WINDOWS_SYNTHESIZED_MODES:
        # Synthesized nt shape: the real answer is the DACL leg.
        return None
    return (f"mode 0{imode:o} grants group/world access "
            f"(installers enforce 0600/owner-only; chmod 0600 the file)")


def _nt_allow_ace_problem(owner_sid, ace_tuples):
    """Broad-allow-ACE policy over parsed (sid, ace_type) pairs.

    Pure function (parity-tested): an ACCESS_ALLOWED ace naming a
    well-known BROAD principal (Everyone / BUILTIN\\Users / Authenticated
    Users — install-hub.ps1's refusal list) is exposure. Denied/audit ACEs
    never grant access; machine-local SIDs are deliberately out of scope
    (see the narrowing note above — they do not make the file readable by
    OTHER local accounts' broad groups).
    """
    for sid, ace_type in ace_tuples:
        if ace_type != _ACCESS_ALLOWED_ACE_TYPE:
            continue
        if sid in _NT_BROAD_SIDS:
            return (f"broad allow ACE grants {sid} (Everyone/Users/"
                    f"Authenticated Users) access — restrict the file to "
                    f"the hub service account")
    return None


def _nt_security_ace_tuples(path, fd):
    """(owner_sid, [(sid, ace_type), ...]) for the file's DACL, or raises.

    Uses the HANDLE of an already-open descriptor when given (the same
    object a caller is about to read — no check/use window), converting the
    CRT descriptor with msvcrt.get_osfhandle; falls back to a path query.
    Kept in parity with hermes-plugin/server/auth.py's copy.
    """
    import ctypes
    import ctypes.wintypes

    advapi32 = ctypes.windll.advapi32
    OWNER_INFO = 0x00000001
    DACL_INFO = 0x00000004
    p_sd = ctypes.c_void_p()
    owner = ctypes.c_void_p()
    dacl_present = ctypes.wintypes.BOOL()
    p_dacl = ctypes.c_void_p()
    defaulted = ctypes.wintypes.BOOL()

    if fd is not None:
        import msvcrt
        handle = msvcrt.get_osfhandle(fd)
        rc = advapi32.GetSecurityInfo(
            ctypes.wintypes.HANDLE(handle), 1,  # SE_FILE_OBJECT
            OWNER_INFO | DACL_INFO,
            ctypes.byref(owner), None, ctypes.byref(p_dacl), None,
            ctypes.byref(p_sd))
    else:
        rc = advapi32.GetNamedSecurityInfoW(
            ctypes.c_wchar_p(os.fspath(path)), 1,  # SE_FILE_OBJECT
            OWNER_INFO | DACL_INFO,
            ctypes.byref(owner), None, ctypes.byref(p_dacl), None,
            ctypes.byref(p_sd))
    if rc != 0 or not p_sd.value:
        if p_sd.value:  # defensive: free a descriptor the API may have
            # allocated before failing (reviewer nit — leak window closed)
            ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(p_sd.value))
        raise OSError(f"Win32 security query failed (winerror {rc})")

    def _sid_str(sid_addr):
        """SID string for a raw address, or raises."""
        buf = ctypes.c_wchar_p()
        try:
            if advapi32.ConvertSidToStringSidW(
                    ctypes.c_void_p(sid_addr), ctypes.byref(buf)) == 0:
                raise OSError("ConvertSidToStringSidW failed")
            value = buf.value
            if value is None:
                raise OSError("ConvertSidToStringSidW returned null")
            return value
        finally:
            addr = ctypes.cast(buf, ctypes.c_void_p).value
            if addr:
                ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(addr))

    try:
        owner_sid = _sid_str(owner.value) if owner.value else None
        ace_tuples = []
        if not advapi32.GetSecurityDescriptorDacl(
                p_sd, ctypes.byref(dacl_present), ctypes.byref(p_dacl),
                ctypes.byref(defaulted)):
            raise OSError("GetSecurityDescriptorDacl failed")
        if not dacl_present.value or not p_dacl.value:
            # NULL DACL = everyone-full; absent DACL = inherited (object's
            # protection is not owner-pinned). Either way: not owner-only.
            return owner_sid, None  # None marks NULL/absent DACL
        class _ACL_SIZE(ctypes.Structure):
            # ACL_SIZE_INFORMATION: three DWORDs; only AceCount is read.
            _fields_ = [("AceCount", ctypes.wintypes.DWORD),
                        ("AclBytesInUse", ctypes.wintypes.DWORD),
                        ("AclBytesFree", ctypes.wintypes.DWORD)]
        size_info = _ACL_SIZE()
        if not advapi32.GetAclInformation(
                p_dacl, ctypes.byref(size_info),
                ctypes.sizeof(_ACL_SIZE), 2):  # AclSizeInformation
            raise OSError("GetAclInformation failed")
        ace_ptr = ctypes.c_void_p()
        for i in range(size_info.AceCount):
            if advapi32.GetAce(p_dacl, i, ctypes.byref(ace_ptr)) == 0:
                raise OSError("GetAce failed")
            ace_addr = ace_ptr.value
            header = (ctypes.c_ubyte * 2).from_address(ace_addr)
            ace_type = header[0]
            if ace_type != _ACCESS_ALLOWED_ACE_TYPE:
                # Parity with auth.py: only ALLOW ACEs grant access; other
                # ACE layouts put the SID elsewhere than +8 — skip the
                # parse. KNOWN limitation: a conditional/callback ALLOW ACE
                # for Everyone (type 0x9) is not refused (setting one needs
                # WRITE_DAC; PR body Considered table).
                continue
            # ACCESS_ALLOWED_ACE: 4-byte header + 4-byte mask, SID at +8.
            ace_tuples.append((_sid_str(ace_addr + 8), ace_type))
        return owner_sid, ace_tuples
    finally:
        if p_sd.value:
            ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(p_sd.value))


def _map_permission_problem(path, st, *, fd=None):
    """Over-permissive principal-map verdict, or None when owner-only.

    POSIX mode leg first; on nt, synthesized stat shapes defer to the DACL
    leg (handle-based when fd is given). DACL inspection failures FAIL the
    check (fail-closed): skipping the only authoritative Windows check
    would pass an uninspectable map whose exposure is unknown.
    """
    problem = _map_mode_problem(st)
    if problem is not None:
        return problem
    if os.name != "nt":
        return None
    imode = _stat.S_IMODE(st.st_mode)
    if imode not in _WINDOWS_SYNTHESIZED_MODES:
        return None  # an authoritative finer-grained stat already decided
    try:
        owner_sid, ace_tuples = _nt_security_ace_tuples(path, fd)
    except Exception as exc:  # noqa: BLE001 - fail-closed on ANY inspection failure
        return (f"could not inspect permissions ({type(exc).__name__}: "
                f"{exc}); failing rather than pass an uninspectable map")
    if ace_tuples is None:
        return ("DACL is NULL/absent — grants everyone; restrict the file "
                "to the hub service account")
    return _nt_allow_ace_problem(owner_sid, ace_tuples)


def _check_fleet_principal(hello: tuple[str, str, dict]) -> dict:
    """The principal lane for --fleet: plural map (hub box) or the installed
    singular broker credential (validated by the authenticated hello)."""
    singular = bool(
        (os.environ.get("ZMEM_MCP_TOKEN_FILE", "") or "").strip()
        or (os.environ.get("ZMEM_MCP_TOKEN", "") or "").strip())
    plural = bool((os.environ.get("ZMEM_MCP_TOKENS_FILE", "") or "").strip())
    if plural:
        # HUB lane: direct structural validation of the principal map —
        # auth-parser parity WITHOUT importing server auth (its loader
        # exits on error; the _check_mcp_token precedent). Token values
        # are never reported.
        tok_file = (os.environ.get("ZMEM_MCP_TOKENS_FILE", "") or "").strip()
        path = Path(tok_file).expanduser()
        # Issue #406 (feedback round): the permission verdict runs BEFORE
        # any bearer content is read — an exposure verdict must never be
        # masked by a content failure, and the diagnostic must not pull
        # bearer material out of a file it is declaring exposed. The
        # verdict is NAME-based (os.stat + path ACL query — the frozen AC1
        # driver's os.stat contract); the hub's load/reload path is the
        # handle-based enforcement.
        try:
            _st = os.stat(path)
        except OSError as exc:
            return _check("fleet-principal", "fail",
                          f"ZMEM_MCP_TOKENS_FILE ({tok_file}) os.stat failed "
                          f"for the permission verdict: {exc}",
                          principal_count=0)
        if not _stat.S_ISREG(_st.st_mode):
            return _check("fleet-principal", "fail",
                          f"ZMEM_MCP_TOKENS_FILE ({str(path)}) is not a "
                          "regular file — refusing rather than read it",
                          principal_count=0)
        _perm_problem = _map_permission_problem(path, _st)
        if _perm_problem is not None:
            return _check("fleet-principal", "fail",
                          f"ZMEM_MCP_TOKENS_FILE ({str(path)}) permission is "
                          f"over-permissive: {_perm_problem}",
                          principal_count=0)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            return _check("fleet-principal", "fail",
                          f"ZMEM_MCP_TOKENS_FILE ({str(path)}) unreadable: "
                          f"{exc}")
        except UnicodeDecodeError as exc:
            return _check("fleet-principal", "fail",
                          f"ZMEM_MCP_TOKENS_FILE ({str(path)}) is not valid "
                          f"UTF-8: {exc}")
        if len(raw) > 4 * 1024 * 1024:
            return _check("fleet-principal", "fail",
                          f"ZMEM_MCP_TOKENS_FILE ({str(path)}) exceeds the "
                          "4 MiB diagnostic read cap.")
        if _fleet_principal_map_problems is None:
            return _check(
                "fleet-principal", "fail",
                f"ZMEM_MCP_TOKENS_FILE ({str(path)}) {_FLEET_MAP_UNCHECKED}",
                principal_count=0)
        # PRR-015 (swarm-pr-review): the validator encodes token keys to
        # UTF-8 and can raise on escaped-surrogate keys — contain it to a
        # structured verdict like the mcp-token branch does (the hub's own
        # parser handles the same input via its error paths).
        try:
            problems, count = _fleet_principal_map_problems(raw)
        except (ValueError, RecursionError, TypeError) as exc:
            return _check(
                "fleet-principal", "fail",
                f"ZMEM_MCP_TOKENS_FILE ({str(path)}) cannot be validated: "
                f"{exc}",
                principal_count=0)
        except Exception as exc:  # noqa: BLE001 - a damaged validator
            return _check(
                "fleet-principal", "fail",
                f"ZMEM_MCP_TOKENS_FILE ({str(path)}) "
                + _fleet_map_check_failed(exc),
                principal_count=0)
        if problems:
            return _check("fleet-principal", "fail",
                          "; ".join(problems[:3]),
                          principal_count=count)
        return _check("fleet-principal", "pass",
                      f"Principal map valid ({count} principals).",
                      principal_count=count)
    if singular:
        # BROKER lane: the installed per-broker credential is validated by
        # the authenticated hello itself (the transport resolves the token
        # from env; the hub accepts or refuses it).
        verdict, summary, details = hello
        # A malformed token FILE is a fail independent of the hub.
        token_file = (os.environ.get("ZMEM_MCP_TOKEN_FILE", "") or "").strip()
        invalid_cls = None
        if token_file:
            try:
                from fleet import transport as _ft  # noqa: PLC0415
                invalid_cls = _ft._TokenFileInvalid  # noqa: SLF001
                _ft._resolve_token(None, dict(os.environ))  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                if invalid_cls is not None and isinstance(exc, invalid_cls):
                    return _check(
                        "fleet-principal", "fail",
                        f"ZMEM_MCP_TOKEN_FILE ({token_file}) is malformed "
                        "JSON — no credential was sent.")
                # transport absent/unavailable: hello's skip carries it
        if verdict == "pass":
            return _check("fleet-principal", "pass",
                          "Broker credential accepted by the hub "
                          "(authenticated hello succeeded).", **details)
        if verdict == "skip":
            return _check("fleet-principal", "skip", summary, **details)
        return _check("fleet-principal", "fail",
                      "Broker credential not accepted: " + summary, **details)
    return _check("fleet-principal", "skip",
                  "No principal configuration on this machine "
                  "(neither ZMEM_MCP_TOKENS_FILE nor a broker credential).")


_FLEET_QUEUE_SAMPLE_CAP = 5


def _check_fleet_op_queue(resolved_store: Path,
                          now_epoch: float | None = None) -> dict:
    """Report active queue depth and complete terminal loss totals."""
    from fleet import opqueue

    queue_env = {**os.environ, "ZMEM_STORE": str(resolved_store)}
    try:
        queue_dir = opqueue.queue_dir(queue_env)
    except (OSError, ValueError, RuntimeError):
        return _check("fleet-op-queue", "warn",
                      "The selected store's queue location could not be resolved.",
                      depth=0, retired=0, refused=None, expired=None,
                      unreadable_files=1)

    def queue_files(directory: Path) -> list[Path]:
        try:
            return sorted(path for path in directory.iterdir()
                          if path.name.startswith("ops-")
                          and path.name.endswith(".jsonl"))
        except FileNotFoundError:
            return []

    legacy_locations = []
    ambiguous_locations = []
    legacy_incomplete = False
    try:
        from stat import S_ISREG
        legacy, ambiguous = opqueue.queue_directory_hints(queue_env)
        for directories, locations in ((legacy, legacy_locations), (ambiguous, ambiguous_locations)):
            for directory in directories:
                for path in queue_files(directory):
                    try:
                        info = path.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if S_ISREG(info.st_mode) and info.st_size:
                        locations.append(str(directory))
                        break
    except (OSError, ValueError, RuntimeError):
        legacy_incomplete = True

    depth = retired = refused = expired = removed = 0
    malformed_lines = malformed_ts = unreadable_files = 0
    oldest: float | None = None
    now = time.time() if now_epoch is None else now_epoch
    held_ids: set[tuple[str, str]] = set()
    refused_ids: set[tuple[str, str]] = set()
    expired_ids: set[tuple[str, str]] = set()
    refused_rows: list[dict[str, object]] = []
    expired_rows: list[dict[str, object]] = []
    try:
        paths = queue_files(queue_dir)
    except OSError:
        paths = []
        unreadable_files += 1
    journals = []
    for path in paths:
        if path.name.endswith((".expired.jsonl", ".refused.jsonl")):
            journals.append(path)
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            unreadable_files += 1
            continue
        for line in text.split("\n"):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                malformed_lines += 1
                continue
            if not isinstance(entry, dict):
                malformed_lines += 1
                continue
            op_id = entry.get("op_id")
            key = (path.stem, op_id) if isinstance(op_id, str) else None
            if key is not None:
                held_ids.add(key)
            status = entry.get("status")
            if status == "pending":
                depth += 1
                timestamp = entry.get("enqueued_at")
                if (isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool)
                        and timestamp <= now + 300):
                    oldest = timestamp if oldest is None else min(oldest, timestamp)
                else:
                    malformed_ts += 1
            elif status in opqueue.REFUSAL_STATUSES:
                if key is not None and key in refused_ids:
                    continue
                if key is not None:
                    refused_ids.add(key)
                refused += 1
                if len(refused_rows) < _FLEET_QUEUE_SAMPLE_CAP:
                    sample = opqueue.refusal_metadata(entry)
                    if status == "rejected":
                        sample["content"] = opqueue.operation_preview(entry, limit=60)
                    refused_rows.append(sample)
            else:
                retired += 1

    expiry_incomplete = refusal_incomplete = bool(unreadable_files)
    for path in journals:
        is_expiry = path.name.endswith(".expired.jsonl")
        kind = ".expired.jsonl" if is_expiry else ".refused.jsonl"
        queue_name = path.name.removesuffix(kind)
        try:
            rows = opqueue.read_journal(path, queue_env)
        except (OSError, opqueue.QueueOverflowError):
            unreadable_files += 1
            if is_expiry:
                expiry_incomplete = True
            else:
                refusal_incomplete = True
            continue
        if is_expiry:
            removed += opqueue.removed_records(rows)
        for row in rows:
            op_id = row.get("op_id")
            if not isinstance(op_id, str):
                continue
            key = (queue_name, op_id)
            if is_expiry:
                if key in held_ids or key in expired_ids:
                    continue
                expired_ids.add(key)
                expired += 1
                if len(expired_rows) == _FLEET_QUEUE_SAMPLE_CAP:
                    expired_rows.pop(0)
                expired_rows.append({"op_id": op_id, "op": row.get("op", "op")})
            elif key not in refused_ids:
                refused_ids.add(key)
                refused += 1
                if len(refused_rows) < _FLEET_QUEUE_SAMPLE_CAP:
                    refused_rows.append(opqueue.refusal_metadata(row))

    expired += removed
    details: dict[str, object] = {
        "depth": depth,
        "retired": retired,
        "refused": None if refusal_incomplete else refused,
        "expired": None if expiry_incomplete else expired,
    }
    if refused_rows:
        details["refused_sample"] = refused_rows
    if expired_rows:
        details["expired_sample"] = expired_rows
    if removed:
        details["expired_records_removed"] = removed
    if malformed_lines:
        details["malformed_lines"] = malformed_lines
    if malformed_ts:
        details["malformed_timestamps"] = malformed_ts
    if oldest is not None:
        details["oldest_age_s"] = int(now - oldest)
    if unreadable_files:
        details["unreadable_files"] = unreadable_files
    if legacy_locations:
        details["legacy_queue_dirs"] = len(legacy_locations)
        details["legacy_queue_paths"] = legacy_locations
    if ambiguous_locations:
        details["ambiguous_queue_dirs"] = len(ambiguous_locations)
        details["ambiguous_queue_paths"] = ambiguous_locations
    if legacy_incomplete:
        details["legacy_inventory_incomplete"] = True

    messages = []
    if depth:
        messages.append(f"Pending operations: {depth}. Flush with a hub connection.")
    if refused and not refusal_incomplete:
        messages.append(f"Refused operations: {refused}.")
    if expired and not expiry_incomplete:
        messages.append(f"Expired operations: {expired}.")
        if removed:
            messages.append(
                f"The journal limits removed {removed} of these records.")
    if unreadable_files:
        messages.append(f"Queue measurements are incomplete. Unreadable files: {unreadable_files}.")
    if legacy_locations:
        messages.append("Earlier queue locations contain evidence that requires operator review.")
    if ambiguous_locations:
        messages.append(
            "Shared queue ownership is ambiguous. Use --format json to review the paths before recovery.")
    if legacy_incomplete:
        messages.append("Earlier or shared queue locations could not all be inspected.")
    if messages:
        return _check("fleet-op-queue", "warn", " ".join(messages), **details)
    return _check("fleet-op-queue", "pass",
                  "Op queue drained (no pending, refused or expired entries).", **details)


def _fleet_snapshot_state(resolved_store: Path) -> tuple[str, dict]:
    """(state, meta) where state in {absent, incomplete, corrupt, expired,
    valid}; NON-CREATING (plain path math, no _broker_dir mkdir)."""
    import json as _json

    snap = resolved_store.parent / "broker" / "snapshot.sqlite"
    meta_path = resolved_store.parent / "broker" / "snapshot.meta.json"
    snap_exists = snap.is_file()
    meta_exists = meta_path.is_file()
    if not snap_exists and not meta_exists:
        return ("absent", {})
    if not snap_exists:
        return ("incomplete", {})
    meta = None
    try:
        meta = _json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    # The sqlite half must actually BE a snapshot: a truncated or foreign
    # file with no memory table is corrupt, never fresh (PRR-020).
    try:
        _snap_conn = _open_store_ro(snap)
        if _snap_conn is None:
            return ("corrupt", {})
        try:
            _tables = {row[0] for row in _snap_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('memory', 'snapshot_build')")}
            if "snapshot_build" in _tables:
                # Same rule as fleet.snapshot._load: a publish that ended
                # between its two files leaves the sidecar of another build.
                embedded = _json.loads(_snap_conn.execute(
                    "SELECT meta FROM snapshot_build").fetchone()[0])
                if (not isinstance(meta, dict)
                        or meta.get("build_id") != embedded["build_id"]):
                    meta = embedded
        finally:
            _snap_conn.close()
        if "memory" not in _tables:
            return ("corrupt", {})
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return ("corrupt", {})
    if not isinstance(meta, dict):
        return ("corrupt" if meta_exists else "incomplete", {})
    issued = meta.get("issued_at")
    expires = meta.get("expires_at")
    if (not isinstance(issued, (int, float)) or isinstance(issued, bool)
            or not isinstance(expires, (int, float))
            or isinstance(expires, bool)):
        return ("corrupt", {})
    now = time.time()
    if expires <= now:
        return ("expired", meta)
    return ("valid", meta)


def _fleet_refresh_failure(resolved_store: Path,
                           now: float) -> tuple[str, str, float]:
    """(reason, detail, age in seconds) of the last failed snapshot refresh,
    or ("", "", 0.0). The reason is ``unfinished`` while a refresh runs and
    after one died."""

    def text(value: object) -> str:
        if not isinstance(value, str):
            return ""
        if not (value.isascii() and value.isprintable()):
            value = ascii(value)
        return value[:200]

    marker = resolved_store.parent / "broker" / "refresh-backoff.json"
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        failed_at = float(data["failed_at"])
        if not math.isfinite(failed_at):
            return "", "", 0.0
        # The marker of an older release has only the kind.
        reason = text(data.get("reason")) or text(data.get("kind"))
        return (reason or "unknown", text(data.get("detail")),
                max(0.0, now - failed_at))
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return "", "", 0.0


def _check_fleet_snapshot_age(resolved_store: Path,
                              now_epoch: float | None = None) -> dict:
    state, meta = _fleet_snapshot_state(resolved_store)
    now = now_epoch if now_epoch is not None else time.time()
    failure, detail, failure_age = _fleet_refresh_failure(resolved_store, now)
    from fleet.snapshot import WORKER_LIMIT_S
    running = failure == "unfinished" and failure_age <= WORKER_LIMIT_S
    failed: dict = {}
    note = ""
    if failure and not running:
        failed = {"last_failure": failure,
                  "last_failure_age_s": int(failure_age)}
        if detail:
            failed["last_failure_detail"] = detail
        note = (f" The last refresh failed {int(failure_age)}s ago: {failure}"
                + (f" ({detail})." if detail else "."))
    if state == "absent" and running:
        return _check("fleet-snapshot-age", "skip",
                      "No offline snapshot on this machine yet; a refresh "
                      "is in progress.")
    if state == "absent" and failure:
        return _check("fleet-snapshot-age", "warn",
                      "No offline snapshot on this machine." + note, **failed)
    if state == "absent":
        return _check("fleet-snapshot-age", "skip",
                      "No offline snapshot on this machine yet.")
    if state == "incomplete":
        return _check("fleet-snapshot-age", "warn",
                      "Incomplete snapshot pair (exactly one of "
                      "snapshot.sqlite / snapshot.meta.json present)."
                      + note, **failed)
    if state == "corrupt":
        return _check("fleet-snapshot-age", "warn",
                      "snapshot.meta.json is unparseable or carries "
                      "non-numeric timestamps." + note, **failed)
    details = {
        "revision": meta.get("snapshot_revision"),
        "age_s": int(now - float(meta["issued_at"])),
        "expires_in_s": int(float(meta["expires_at"]) - now),
        **failed,
    }
    if state == "expired":
        return _check("fleet-snapshot-age", "warn",
                      f"Offline snapshot expired (revision "
                      f"{details['revision']}); offline reads are degraded."
                      + note,
                      **details)
    return _check("fleet-snapshot-age", "pass",
                  f"Offline snapshot fresh (revision {details['revision']}, "
                  f"{details['age_s']}s old)." + note, **details)


def _check_fleet_tier0_local() -> dict:
    remote_url = _fleet_remote_url()
    if not remote_url:
        return _check("fleet-tier0-local", "skip",
                      "Local mode — the local core.md is authoritative.")
    try:
        core = host.resolve_core_md_path()
        present = core.is_file()
        core_text = str(core)
    except host.StoreConfigError as exc:
        return _check("fleet-tier0-local", "skip",
                      f"Store path refused; cannot resolve the local "
                      f"core.md: {exc}")
    if present:
        return _check("fleet-tier0-local", "warn",
                      f"A stray local Tier-0 file exists at {core_text} "
                      "while remote mode is on — the hub owns Tier 0; "
                      "local edits there are not served.",
                      path=_display_path(core))
    return _check("fleet-tier0-local", "pass",
                  "No stray local core.md in remote mode.")


def _fleet_fde_probe_mount(snapshot_dir: Path) -> str:
    """Best-effort full-disk-encryption verdict for the mount holding the
    snapshot: 'on', 'off', 'unknown', or 'invalid-seam'. Every OS helper is
    time-bounded; never raises."""
    import subprocess

    seam = (os.environ.get(_FLEET_FDE_PROBE_ENV, "") or "").strip().lower()
    if seam:
        if seam in ("on", "off"):
            return seam
        return "invalid-seam"
    try:
        if os.name == "nt":
            drive, _ = os.path.splitdrive(str(snapshot_dir.resolve()))
            if not drive:
                return "unknown"
            out = subprocess.run(
                ["manage-bde", "-status", drive],
                capture_output=True, text=True, timeout=_FLEET_HELPER_TIMEOUT_S,
                check=False)
            text = out.stdout or ""
            if "Protection On" in text:
                return "on"
            if "Protection Off" in text:
                return "off"
            return "unknown"
        out = subprocess.run(
            ["findmnt", "-no", "SOURCE", str(snapshot_dir)],
            capture_output=True, text=True, timeout=_FLEET_HELPER_TIMEOUT_S,
            check=False)
        source = (out.stdout or "").strip()
        if not source:
            return "unknown"
        if source.startswith("/dev/mapper/") or "crypt" in source.lower():
            return "on"
        # A plain source name proves nothing either way (btrfs/LVM/loop can
        # sit on encrypted or plain volumes) - "off" would be a spurious
        # hard FAIL making the runbook's green gate unreachable on
        # ordinary Linux (PRR-020).
        return "unknown"
    except Exception:  # noqa: BLE001 - probes never crash doctor
        return "unknown"


def _check_fleet_disk_encryption(resolved_store: Path) -> dict:
    state, _meta = _fleet_snapshot_state(resolved_store)
    if state not in ("valid", "expired"):
        return _check("fleet-disk-encryption", "skip",
                      "No complete snapshot pair — the encryption "
                      "requirement applies only while a snapshot exists.")
    verdict = _fleet_fde_probe_mount(
        resolved_store.parent / "broker")
    if verdict == "on":
        return _check("fleet-disk-encryption", "pass",
                      "Full-disk encryption is on for the snapshot's "
                      "mount.")
    if verdict == "off":
        return _check("fleet-disk-encryption", "fail",
                      "Full-disk encryption is OFF while an offline "
                      "snapshot exists — the snapshot holds plaintext "
                      "memory rows.")
    if verdict == "invalid-seam":
        return _check("fleet-disk-encryption", "warn",
                      f"{_FLEET_FDE_PROBE_ENV} must be 'on' or 'off' when "
                      "set; refusing to guess.")
    return _check("fleet-disk-encryption", "warn",
                  "Could not determine full-disk encryption state "
                  "(probe unavailable or undetectable).")


def _fleet_checks(resolved_store: Path,
                  now_epoch: float | None = None,
                  store_refusal: str | None = None) -> list[dict]:
    """The seven --fleet checks (issue #291 AC2).

    ``now_epoch`` is the report's pinned clock (ZMEM_TEST_NOW, parsed to
    epoch) so age/expiry rows agree with the report under a pinned clock;
    ``store_refusal`` (error mode) degrades the four store-path-derived
    checks to skip-with-reason instead of false greens against a
    fabricated path (PRR-014).
    """
    checks: list[dict] = []
    checks.append(_check_fleet_deepseek())
    checks.append(_check_fleet_hub_reachable())
    hello = _fleet_hello_once()
    checks.append(_check_fleet_hello_compat(hello))
    checks.append(_check_fleet_principal(hello))
    if store_refusal is not None:
        _note = "store path configuration refused: " + store_refusal
        checks.append(_check("fleet-op-queue", "skip",
                             "Op-queue backlog unmeasurable - " + _note))
        checks.append(_check("fleet-snapshot-age", "skip",
                             "Snapshot age unmeasurable - " + _note))
        checks.append(_check("fleet-tier0-local", "skip",
                             "Stray-core.md check unmeasurable - " + _note))
        checks.append(_check("fleet-disk-encryption", "skip",
                             "Encryption state unmeasurable - " + _note))
        return checks
    checks.append(_check_fleet_op_queue(resolved_store,
                                        now_epoch=now_epoch))
    checks.append(_check_fleet_snapshot_age(resolved_store,
                                            now_epoch=now_epoch))
    checks.append(_check_fleet_tier0_local())
    checks.append(_check_fleet_disk_encryption(resolved_store))
    return checks


def _parse_now_epoch(now: str | None) -> float | None:
    """The report's pinned clock as epoch seconds (None = wall time)."""
    if not now:
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(now.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except (OSError, OverflowError, ValueError):
        return None


def _queued_capture_ids(resolved_store: Path) -> set[str]:
    """Operation IDs that the capture queue of this store still holds.

    Reads the queue without its lock and without creating files. Raises when
    a queue exists but cannot be read.
    """
    from storelib import capture_backlog

    # The path rule of capture_backlog.target_identity. That function cannot
    # be used: doctor's connection can be a private copy in another folder.
    directory = capture_backlog._queue_directory(
        {"path": os.path.normcase(os.path.realpath(os.path.abspath(resolved_store)))})
    try:
        os.lstat(directory / "queue.ready")
    except FileNotFoundError:
        return set()  # The queue accepts work only after this marker exists.
    queue = _open_store_ro(directory / "queue.sqlite3")
    if queue is None:
        raise RuntimeError("the capture queue is missing or unreadable")
    try:
        return capture_backlog._active_ids(queue)
    finally:
        queue.close()


def _check_capture_receipts(resolved_store: Path) -> dict:
    """Issue #732: headroom under the capture receipt limit (read-only).

    Only untimed (legacy) receipts warn: they never age out. Time-stamped ones
    are retired when the total limit is reached. Queued captures reserve a
    slot each, so they count as the write path counts them.
    """
    # TypeError: a queued ID that is not text.
    errors = (ImportError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error)
    queued: set[str] = set()
    queue_error = None
    # The queue is read first: a capture that is applied between the two reads
    # is then in both, and counted once, instead of in neither.
    try:
        queued = _queued_capture_ids(resolved_store)
    except errors as exc:
        queue_error = exc
    conn = _open_store_ro(resolved_store)
    if conn is None:
        return _check(
            "capture-receipts",
            "skip",
            "Store not available; skipped capture receipt headroom check.",
        )
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='meta'").fetchone() is None:
            return _check("capture-receipts", "skip",
                          "No meta table; skipped capture receipt headroom check.")
        if queue_error is not None:
            raise queue_error
        from storelib import capture_write

        status = capture_write.receipt_status(conn)
        reserved = capture_write.legacy_reserved(conn, queued)
    except errors as exc:
        return _check(
            "capture-receipts",
            "warn",
            f"Capture receipts could not be counted: {type(exc).__name__}: {exc}",
        )
    finally:
        conn.close()
    count, limit = status["legacy_count"], status["legacy_limit"]
    status["legacy_reserved"] = reserved
    summary = f"Capture receipts without a timestamp: {count} of {limit} used."
    if reserved:
        summary += f" Queued captures reserve {reserved} more."
    if (count + reserved) * 100 < limit * 80:
        return _check("capture-receipts", "pass", summary, **status)
    when = ("are refused now" if count + reserved >= limit
            else "will be refused once the limit is reached")
    return _check(
        "capture-receipts",
        "warn",
        f"{summary} New captures with such operation IDs (for example from "
        f"Hermes) {when}.",
        **status,
    )


def build_report(
    project: Path,
    repo_root: Path,
    store_override=None,
    miss_rate_opts=None,
    *,
    training_output: str | Path | None = None,
    cleanup_training_staging: bool = False,
    training_staging_max_age_hours: float = 24.0,
    confirm_no_training_export: bool = False,
    now: str | None = None,
    expiring: str | None = None,
    fleet: bool = False,
) -> dict:
    staging_cleanup = None
    if cleanup_training_staging:
        if training_output is None:
            raise ValueError(
                "training_output is required for cleanup_training_staging"
            )
        staging_cleanup = _cleanup_training_staging(
            project,
            training_output,
            max_age_hours=training_staging_max_age_hours,
            confirm_no_training_export=confirm_no_training_export,
        )
    # Issue #291: a REFUSED store configuration (a directory variable naming
    # an existing file) must not crash doctor — the report degrades to an
    # error-mode: a store-resolution FAIL check, the --fleet checks (they
    # are storelib-free by construction), and one skip row for the
    # store-backed checks (their lazy storelib imports re-enter the refused
    # resolver; schema.py resolves at import time). The placeholder keeps
    # plain Path math working for the fleet checks' queue/snapshot reads.
    store_refusal: str | None = None
    if store_override:
        resolved_store = Path(store_override).expanduser()
    else:
        try:
            resolved_store = host.resolve_store_path()
        except host.StoreConfigError as exc:
            store_refusal = str(exc)
            raw_dir = (os.environ.get("ZMEM_DATA", "")
                       or os.environ.get("CLAUDE_PLUGIN_DATA", "")
                       or os.environ.get("ZCODE_PLUGIN_DATA", "")
                       or ".")
            resolved_store = Path(raw_dir).expanduser() / "store.sqlite"
    checks: list[dict] = []
    if store_refusal is not None:
        checks.append(_check("store-resolution", "fail", store_refusal,
                             resolved_store=_display_path(resolved_store)))
        checks.append(_check_local_path(resolved_store))
        if fleet:
            checks.extend(_fleet_checks(
                resolved_store, now_epoch=_parse_now_epoch(now),
                store_refusal=store_refusal))
        checks.append(_check(
            "store-backed-checks", "skip",
            "Store path configuration refused; every store-backed check is "
            "skipped: " + store_refusal))
        checks.append(_check_python())
        checks.append(_check_inject_switch())
        return _finish_report(project, repo_root, resolved_store, checks,
                              now=now, expiring=expiring)
    checks.append(_check_store_resolution(repo_root, resolved_store))
    checks.append(_check_local_path(resolved_store))
    # Issue #185: install-skew, ZCode native memory, and orphan-store
    # inventory — immediately after store resolution, before second-stores
    # (whose order relative to access/schema checks is unchanged).
    checks.extend(_host_install_checks(Path.home(), project, repo_root))
    checks.append(_check_release_directories(Path.home()))
    checks.append(_check_zcode_native_memory(Path.home()))
    checks.extend(_check_orphan_stores(resolved_store))
    # Issue #71 E: leftover second stores with live rows not in canonical.
    checks.append(_check_second_stores(resolved_store))
    checks.append(_check_python())
    # Issue #135: PyArrow is optional for capture but required for the
    # export-training Parquet views. Warn with the exact shipped install path.
    checks.append(_check_training_dependency())
    checks.append(_check_sqlite_fts5())
    checks.extend(_check_node_and_bash())
    access_check = _check_store_access(resolved_store)
    checks.append(access_check)
    checks.append(_check_schema(resolved_store, access_check))
    content_norm_pass = _check_content_norm_pass(resolved_store)
    if content_norm_pass is not None:
        checks.append(content_norm_pass)
    # Issue #322 AC1: conditional skew diagnostic (emits only when the ops
    # dir holds unsupported-family delivery-state files).
    checks.extend(_check_delivery_state_skew(resolved_store))
    # Issue #135: local capture tables and completion associations are audited
    # read-only; the check never initializes or repairs the side tables.
    checks.append(_check_training_capture_health(resolved_store))
    checks.append(_check_training_staging(project, training_output))
    checks.append(_check_v9_columns(resolved_store))
    # Issue #506: search-index completeness (graded warn; see the check).
    checks.append(_check_fts_index(resolved_store))
    checks.append(_check_entity_tables(resolved_store))
    # v11 (issue #61, 6.1): link surface + trust range probe.
    checks.append(_check_link_tables(resolved_store))
    # v12 (issue #64): usage-feedback counters probe.
    checks.append(_check_voyager_counters(resolved_store))
    checks.append(_check_claude_native_memory(Path.home()))
    # Issue #110 (P0-5): inject-switch state — env-derived, no store access.
    checks.append(_check_inject_switch())
    checks.append(_check_session_retention(Path.home()))
    checks.extend(_check_codex_memory_and_trust(Path.home(), project, repo_root))
    namespace_check = _check_namespace(project)
    checks.append(namespace_check)
    checks.append(_check_surfaces(repo_root))
    # Issue #127: read-only plugin-registry diagnostics (dangling install
    # paths, invalid entries; warn/skip only — never flips report.ok).
    checks.append(_check_plugin_registries(Path.home(), repo_root))
    # Issue #107 (Workstream A PR 2): served tree vs release manifest —
    # content-hash identity (warn/skip only; see _check_served_drift).
    checks.append(_check_served_drift(repo_root))
    # Issue #71 B: Hermes plugin surface — manifest parity, provider/hooks
    # files, MCP server importability, and remote-mode config when set.
    checks.append(_check_hermes_plugin(repo_root))
    # Issue #66 (design step 6): the OpenCode host-adapter surface — its OWN
    # top-level check (never inside _check_surfaces: the not_applicable
    # status would KeyError the aggregation counters — plan R2 finding F4).
    checks.append(_check_opencode_adapter(repo_root))
    # Issue #287 (Workstream T PR 8): the per-machine broker surface when
    # fleet remote mode is configured.
    checks.append(_check_fleet_remote(repo_root, resolved_store))
    # Issue #291 (Workstream T PR 12): the operator fleet checks under
    # --fleet (seven checks; storelib-free by construction).
    if fleet:
        checks.extend(_fleet_checks(resolved_store,
                                    now_epoch=_parse_now_epoch(now)))
    checks.append(_check_tier0_size(project))
    embeddings_check = _check_embeddings()
    checks.append(embeddings_check)
    # Issue #63, 8.4: store-side embedding health (profile/dim/coverage).
    availability = embeddings_check["details"]
    checks.append(_check_embeddings_health(resolved_store, availability if "available" in availability else None))
    # Issue #58, 3.7: hybrid-default (3.3) + vec-ns-overfetch (3.1).
    # PRR-031: scope the vec count to the resolved namespace when available.
    checks.append(_check_hybrid_default())
    ns_for_vec = (
        namespace_check["details"].get("namespace")
        if namespace_check["status"] == "pass"
        else None
    )
    checks.append(_check_vec_ns_overfetch(resolved_store, namespace=ns_for_vec))
    # Operational health (backup/consolidation cadence) — read-only, best-effort
    # skip if the store is absent/unreadable (#37 L23).
    checks.extend(_check_operational_health(resolved_store))
    # Pending namespace-migration preview (#39 E8) — read-only dry-run of the
    # self-heal retry, so stranded namespaces are visible before they're fixed.
    checks.append(_check_ns_migration(resolved_store))
    # v13 (issue #65, 10.7/10.10): episode storage + MCP token scope.
    checks.append(_check_episode_tables(resolved_store))
    # Issue #732: capture receipt headroom.
    checks.append(_check_capture_receipts(resolved_store))
    checks.append(_check_mcp_token())
    # Issue #94: the miss-rate join — OPT-IN only (--miss-rate). Without the
    # flag doctor's behavior is byte-identical to pre-#94. The check refuses
    # any invocation without an explicit --store, and the host-default store
    # even when given explicitly (see _check_miss_rate).
    if miss_rate_opts is not None:
        checks.append(
            _check_miss_rate(
                resolved_store, miss_rate_opts, store_explicit=bool(store_override)
            )
        )
    return _finish_report(
        project, repo_root, resolved_store, checks,
        namespace_check=namespace_check, staging_cleanup=staging_cleanup,
        now=now, expiring=expiring)


def _finish_report(
        project: Path, repo_root: Path, resolved_store: Path,
        checks: list[dict], *, namespace_check: dict | None = None,
        staging_cleanup: dict | None = None, now: str | None = None,
        expiring: str | None = None) -> dict:
    """The shared build_report tail: counts, recommendations, the report
    dict, and the optional --expiring block (issue #291 split it out so the
    store-refusal error-mode path emits the same report shape)."""
    # "info" is a supported non-ok-flipping status (hybrid-default's
    # embeddings-unavailable branch: lexical fallback works — PRR-001R fix;
    # previously the missing key raised KeyError in the aggregation below).
    # "not_applicable" is the same class (issue #66's opencode-adapter: the
    # host is simply not installed on this box — plan R2 finding F4 made the
    # counters count it instead of KeyErroring).
    counts = {"pass": 0, "warn": 0, "fail": 0, "skip": 0, "info": 0,
              "not_applicable": 0}
    for check in checks:
        counts[check["status"]] += 1

    recommendations = _recommendations(checks)
    namespace = (
        namespace_check["details"].get("namespace")
        if namespace_check is not None and namespace_check["status"] == "pass"
        else None
    )
    report = {
        "doctor_version": 1,
        "ok": counts["fail"] == 0,
        "summary": counts,
        "project": _display_path(project),
        "repo_root": _display_path(repo_root),
        "resolved_store": _display_path(resolved_store),
        "codex_home": _display_path(_codex_home(Path.home())),
        "namespace": namespace,
        "lanes": _report_lane_status(resolved_store),
        "checks": checks,
        "recommendations": recommendations,
        "training_staging_cleanup": staging_cleanup,
    }
    # Issue #174: `--expiring` — read-only listing of state rows whose
    # inject_until falls inside (now, now + N days], ordered by
    # (inject_until, memory_id). Keyed ONLY when the flag was given so
    # every pre-#174 report stays byte-identical. The comparison is by
    # PARSED INSTANT (#327): fractional inject_until forms order by their
    # true time, never lexically — the SQL fetch carries no inject_until
    # predicate at all and Python decides the window and the order.
    # Issue #342: a FAILED side-table read (table present) surfaces as
    # `expiry_read_error` instead of a silent [] indistinguishable from
    # "nothing expires"; `expiring_states` is not keyed on failure —
    # unknown is not empty. Issue #349: side rows whose inject_until does
    # not parse are named in `unreadable_expiry_states` (keyed only when
    # nonempty) — the one row an operator most needs to see is no longer
    # simultaneously withheld by the gate and invisible here. PR review
    # R05/B-001: the two reads are independently guarded so a failure of
    # the SECOND scan can never discard the first scan's computed rows;
    # `_expiring_states` stays the module-global call seam (the frozen
    # observability test monkeypatches exactly that name).
    if expiring is not None:
        default_window = expiring == EXPIRING_DEFAULT
        try:
            expiring_rows = _expiring_states(
                resolved_store, "7d" if default_window else expiring, now)
            if default_window:
                report["recently_expired_states"] = _recently_expired_states(
                    resolved_store, now)
        except (sqlite3.Error, RuntimeError) as exc:
            # RuntimeError: the lock-aware sidecar-free open REFUSED (issue
            # #342 fail-closed contract held on a residue store, PR #422
            # feedback) — the reason names the condition instead of a
            # traceback escaping main.
            report["expiry_read_error"] = str(exc)[:200]
        else:
            report["expiring_states"] = expiring_rows
            try:
                unreadable_rows = _unreadable_expiry_states(
                    resolved_store, now)
            except (sqlite3.Error, RuntimeError) as exc:
                # RuntimeError: the sibling lock_aware open can refuse on
                # residue appearing between the two scans (same contract as
                # the primary scan above — PR #422 review round 2).
                report["expiry_read_error"] = str(exc)[:200]
            else:
                if unreadable_rows:
                    report["unreadable_expiry_states"] = unreadable_rows
    return report


def _iso_parseable(ts: object) -> bool:
    """True when the GATE parser's full parse steps succeed on `ts`.

    Mirrors storelib.schema._parse_iso_to_epoch exactly (issue #349):
    non-str is unparseable, naive values read as UTC, and the timestamp()
    step's guarded failures count as unparseable — so this predicate and
    the gate can never disagree about what "unreadable" means. Empty
    strings never reach this predicate (the scan skips them first: the
    gate reads an absent deadline as live, so there is nothing to name).
    """
    from datetime import datetime, timezone
    if not isinstance(ts, str):
        return False
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        dt.timestamp()
    except (OSError, OverflowError, ValueError):
        return False
    return True


def _operator_preview(content: object) -> str:
    """80-char single-line content preview safe for the operator terminal.

    Whitespace-collapsed like every report preview, with C0/C1 control
    bytes (ESC/OSC terminal-escape sequences) and DEL neutralized — memory
    content is untrusted text and must not drive the operator's terminal
    (PR review F1-02; the JSON surface escapes itself, this guards the
    human render).
    """
    collapsed = " ".join((content or "").split())[:80]
    return "".join(
        ch for ch in collapsed
        if not (ord(ch) < 32 or 127 <= ord(ch) <= 159))


def _scan_expiry_states(store_path: Path, horizon: str, now: str | None) -> tuple:
    """Read the expiry side table once: (expiring rows, unreadable rows).

    Issue #342/#349 seam. Absent side table (pre-v15) yields ([], []); any
    OTHER read error RAISES sqlite3.Error (fail-closed — the caller keys
    `expiry_read_error` rather than reporting a silent empty horizon).
    Unreadable rows (inject_until that fails the gate parser's steps) are
    named separately and never listed among the expiring rows.
    """
    import re as _re
    from storelib.schema import _parse_iso_to_epoch, now_iso

    m = _re.fullmatch(r"(0|[1-9][0-9]*)d", horizon)
    if not m:
        # main() validates the form before build_report runs; a direct
        # caller gets the same refusal.
        raise ValueError(
            "--expiring must be a nonnegative decimal integer followed by d")
    days = int(m.group(1))
    # PR #341 review (PRR-015): the regex accepts unbounded magnitudes and
    # `days * 86400.0` raises OverflowError for a >=305-digit value, outside
    # every guarded block — a traceback where the CLI promised a clean exit 2.
    # Bound the day count to a range that still exceeds any real retention
    # horizon (100 years) while keeping the arithmetic finite.
    if days > 36500:
        raise ValueError(
            "--expiring must be a nonnegative decimal integer followed by d "
            "(at most 36500d)")
    now_str = now if now is not None else now_iso()
    now_e = _parse_iso_to_epoch(now_str)
    if now_e <= 0:
        return ([], [])
    horizon_e = now_e + days * 86400.0
    if not store_path.is_file():
        return ([], [])
    conn = _open_store_ro(store_path, lock_aware=True)
    if conn is None:
        raise sqlite3.OperationalError("store unreadable read-only")
    out: list[dict] = []
    unreadable: list[dict] = []
    try:
        rows = conn.execute(
            "SELECT me.memory_id, me.inject_until, me.expiry_class, "
            "m.namespace, m.content, m.superseded_at "
            "FROM memory_expiry me JOIN memory m ON m.id = me.memory_id"
        ).fetchall()
    except sqlite3.Error as exc:
        if "no such table: memory_expiry" in str(exc).lower():
            conn.close()
            return ([], [])
        conn.close()
        raise
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    for row in rows:
        if row["superseded_at"]:
            continue
        raw_until = row["inject_until"] or ""
        if not raw_until:
            # The gate reads an empty deadline as LIVE (no stamp = the
            # missing-side-row law), so there is nothing withheld to name —
            # listing it "unreadable" would misreport a delivered row.
            continue
        if not _iso_parseable(raw_until):
            # Issue #349: the gate withholds such rows (fail-closed,
            # deliberate #174) — the operator report must still NAME them.
            preview = _operator_preview(row["content"])
            unreadable.append({
                "memory_id": row["memory_id"],
                "namespace": row["namespace"],
                "content_preview": preview,
                "expiry_class": row["expiry_class"],
                "inject_until": str(row["inject_until"])[:200],
            })
            continue
        until_e = _parse_iso_to_epoch(raw_until)
        if until_e <= 0 or not (now_e < until_e <= horizon_e):
            continue
        preview = _operator_preview(row["content"])
        out.append({
            "memory_id": row["memory_id"],
            "namespace": row["namespace"],
            "content_preview": preview,
            "expiry_class": row["expiry_class"],
            "inject_until": row["inject_until"],
            "_until_e": until_e,
        })
    out.sort(key=lambda r: (r["_until_e"], r["memory_id"]))
    for r in out:
        del r["_until_e"]
    return (out, unreadable)


def _unreadable_expiry_states(store_path: Path, now: str | None) -> list:
    """Side rows whose inject_until fails the gate parser (issue #349).

    Thin half of `_scan_expiry_states` (the horizon is irrelevant to the
    unreadable set, but the shared scan keeps one read law); raises on a
    failed read exactly like `_expiring_states` so the caller's per-leg
    guard covers it — a failure here can no longer discard the caller's
    already-computed expiring rows (PR review R05/B-001).
    """
    return _scan_expiry_states(store_path, "36500d", now)[1]


def _recently_expired_states(store_path: Path, now: str | None) -> list:
    """Live state rows whose deadline passed in the last 30 days (issue #721)."""
    from datetime import datetime, timezone
    from storelib.schema import _parse_iso_to_epoch, now_iso

    days = 30
    start = _parse_iso_to_epoch(now if now is not None else now_iso()) - days * 86400
    if start <= 0:
        return []
    # The same scan, started 30 days ago: start < inject_until <= now.
    return _scan_expiry_states(
        store_path, f"{days}d",
        datetime.fromtimestamp(start, timezone.utc).isoformat())[0]


def _expiring_states(store_path: Path, horizon: str, now: str | None) -> list:
    """Rows with now < inject_until <= now + N days, parsed-instant ordered.

    Read-only (mode=ro); a missing store, a pre-v15 store without the side
    table, or a zero-match horizon all yield []. A content preview is the
    first 80 characters with newlines collapsed to spaces. Issue #342: a
    FAILED read with the table present RAISES sqlite3.Error instead of
    returning a silent [] — the doctor report keys `expiry_read_error`.
    """
    return _scan_expiry_states(store_path, horizon, now)[0]


def _report_lane_status(resolved_store: Path) -> dict:
    """Compact five-lane status object for build_report (issue #131).

    Same vocabulary and statuses as the store-side ``embedding-health``
    command and the canary lanes object: each lane is
    ``{"status": ..., "reason": ...}`` with the vector lane additionally
    carrying the last-successful watermark and the backlog count. Advisory
    only — lane statuses never influence the top-level fail count.
    """
    try:
        import embeddings  # type: ignore
        st = _local_embedding_status(embeddings) or {}
        # availability_status() is presence-only by contract and already
        # folds any CACHED load verdict into available=False. That left a
        # present-but-never-loaded TAMPERED model reporting "ok" here while
        # store.py embedding-health forced the seam and reported
        # model_checksum_mismatch. Reuse the same deep checksum probe
        # _check_embeddings uses (memoized on (mtime,size); mismatches are
        # never cached) so all three lane surfaces agree on the one case that
        # matters, without paying an ONNX load.
        if (st.get("available") and st.get("profile") != "fake"
                and st.get("models_dir")):
            try:
                from pathlib import Path as _PD
                import embed_profiles as _ep_lane  # noqa: E402
                model_bad = embeddings.verify_checksum_cached(
                    _PD(st["models_dir"]) / "minilm.onnx") is False
                # #418: the tokenizer pin gets the same lane probe so all
                # three lane surfaces agree with the load path on either
                # artifact's mismatch.
                tok_bad = embeddings.verify_checksum_cached(
                    _PD(st["models_dir"]) / "tokenizer.json",
                    expected=_ep_lane.TOKENIZER_SHA256) is False
                if model_bad or tok_bad:
                    st = dict(st, available=False,
                              reason="model_checksum_mismatch",
                              checksum_artifact=(
                                  "model" if model_bad else "tokenizer"))
            except Exception:
                pass
    except Exception:
        st = {"available": False, "reason": "imports_missing"}
    reason = st.get("reason")
    if reason == "ok":
        reason = None

    def _lane(status, lane_reason=None):
        return {"status": status, "reason": lane_reason}

    fts = entity = graph = temporal = _lane("not_applicable", "store-absent")
    table_lanes: dict = {}
    last_embed = None
    last_index = None
    backlog = None
    conn = None
    try:
        if resolved_store.exists():
            conn = _open_store_ro(resolved_store)
            if conn is None:
                # Unreadable store: degrade through the shared lane guard
                # below exactly like the pre-existing open-failure path.
                raise OSError("store unreadable read-only")
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            try:
                conn.execute(
                    "SELECT COUNT(*) FROM memory_fts "
                    "WHERE memory_fts MATCH 'zmem'").fetchone()
                # Issue #506: an existing-but-incomplete index is `degraded`
                # with its own reason, not silently ok — the same comparison
                # as the fts-index check, computed independently of the
                # checks list (this lane runs even when checks are skipped).
                try:
                    _mem = {r[0] for r in conn.execute("SELECT rowid FROM memory")}
                    _idx = {r[0] for r in conn.execute(
                        "SELECT id FROM memory_fts_docsize")}
                    if _mem - _idx:
                        fts = _lane("degraded", "fts-index-missing-rows")
                    else:
                        fts = _lane("ok")
                except sqlite3.Error as exc:
                    # F-016 (MV-001): keep the lane's verdict consistent
                    # with the fts-index CHECK for damaged-table shapes —
                    # the check grades them warn/degraded (repairable
                    # derived data); an error grade told machine consumers
                    # the probe failed when the tables are simply absent.
                    # The absent-table reason belongs to THAT case only:
                    # any other sqlite error is a probe failure, and it
                    # reports the base's reason.
                    if "no such table" in str(exc).lower():
                        fts = _lane("degraded", "fts-index-tables-absent")
                    else:
                        fts = _lane("error", "fts-probe-failed")
            except sqlite3.Error as exc:
                # F-016 (MV-001) + the closeout reviewer's round 24: the
                # tables-absent verdict belongs to the tables-absent case.
                # Any OTHER sqlite error from the MATCH query — a LOCKED
                # store, an I/O error — is a PROBE failure, and it keeps the
                # base's verdict (the base carried no "fts-index-tables-
                # absent" string at all), so the reason never names a cause
                # that did not happen.
                if "no such table" in str(exc).lower():
                    fts = _lane("degraded", "fts-index-tables-absent")
                else:
                    fts = _lane("error", "fts-probe-failed")
            for name, table, lane_reason in (
                    ("entity", "entity", "table-absent"),
                    ("graph", "memory_link", "table-absent")):
                try:
                    row = conn.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type='table' AND name=?", (table,)).fetchone()
                    if row:
                        table_lanes[name] = _lane("ok")
                    else:
                        table_lanes[name] = _lane("not_applicable", lane_reason)
                except sqlite3.Error:
                    table_lanes[name] = _lane("error", "probe-failed")
            entity = table_lanes["entity"]
            graph = table_lanes["graph"]
            try:
                conn.execute(
                    "SELECT COUNT(*) FROM memory WHERE valid_from <= ? "
                    "AND (valid_until = '' OR valid_until > ?)",
                    (now, now)).fetchone()
                temporal = _lane("ok")
            except sqlite3.Error:
                temporal = _lane("error", "probe-failed")
            try:
                row = conn.execute(
                    "SELECT MAX(embedded_at) FROM memory "
                    "WHERE superseded_at IS NULL").fetchone()
                last_embed = row[0] if row else None
            except sqlite3.Error:
                last_embed = None
            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM memory "
                    "WHERE superseded_at IS NULL "
                    "AND (embedding IS NULL OR length(embedding) = 0)"
                ).fetchone()
                backlog = int(row[0] or 0) if row else 0
            except sqlite3.Error:
                backlog = None
            try:
                row = conn.execute(
                    "SELECT value FROM meta "
                    "WHERE key='last_successful_index'").fetchone()
                last_index = row[0] if row else None
            except sqlite3.Error:
                last_index = None
    except (OSError, sqlite3.Error):
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    if not st.get("available"):
        vector_status, vector_reason = "degraded", reason
    elif last_embed is None:
        vector_status, vector_reason = "not_applicable", "empty-vector-pool"
    else:
        vector_status, vector_reason = "active", None
    return {
        "fts": fts,
        "vector": {
            "status": vector_status,
            "reason": vector_reason,
            "last_successful_embed": last_embed,
            "last_successful_index": last_index,
            "unembedded_backlog": backlog,
            **({"availability_scope": "local_write"}
               if os.environ.get("ZMEM_EMBEDDING_WORKER") == "1" else {}),
        },
        "entity": entity,
        "graph": graph,
        "temporal": temporal,
    }


def _verify_managed_backend() -> dict:
    """On-demand enrolled-backend canary (issue #558, check C2).

    Contacts the configured managed backend by re-running its enrollment
    (the fixture known-answer probe) rather than reporting the first-use,
    process-local enrollment event. Error categories only: the provider
    credential and its env name never appear in the verdict. Informational
    — the doctor exit contract is unchanged."""
    import os
    if os.environ.get("ZMEM_EMBED_PROFILE", "").strip().lower() != "managed":
        return {"status": "not-managed",
                "detail": "the embedding profile is not managed"}
    saved = sys.path[:]
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import managed_provider as _managed_provider
        return _managed_provider.verify_embedding_backend()
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed",
                "detail": (str(exc) or type(exc).__name__)[:200]}
    finally:
        sys.path[:] = saved


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only install diagnostics for zmem")
    ap.add_argument(
        "--project",
        default=os.getcwd(),
        help="project path used for canonical namespace resolution",
    )
    ap.add_argument(
        "--repo-root",
        default=str(Path(__file__).resolve().parents[3]),
        help="repo root used for plugin/skill surface checks",
    )
    ap.add_argument(
        "--format",
        choices=("human", "json", "both"),
        default="human",
        help="output format",
    )
    ap.add_argument(
        "--verify-embeddings",
        dest="verify_embeddings",
        action="store_true",
        default=False,
        help="re-verify the enrolled managed embedding backend on demand by "
            "running its enrollment canary (issue #558)",
    )
    ap.add_argument(
        "--store",
        default=None,
        help="explicit store path — repoints the WHOLE report at this store "
        "(e.g. a snapshot copy; every check reads it instead of the "
        "env-resolved store)",
    )
    ap.add_argument(
        "--training-output",
        default=None,
        help="export-training output DIR; doctor checks its direct sibling "
        ".training-staging-* directories instead of the project root",
    )
    ap.add_argument(
        "--cleanup-training-staging",
        action="store_true",
        help="explicitly remove only stale direct staging siblings; requires "
        "--training-output and --confirm-no-training-export",
    )
    ap.add_argument(
        "--confirm-no-training-export",
        action="store_true",
        help="confirm no export is active before explicit staging cleanup",
    )
    ap.add_argument(
        "--training-staging-max-age-hours",
        type=_positive_float,
        default=24.0,
        help="minimum age for explicit staging cleanup (default: 24 hours)",
    )
    ap.add_argument(
        "--miss-rate",
        action="store_true",
        help="issue #94: add the miss-rate check (failures × store recall × "
        "bg-log injections). Read-only; REFUSES the host-default store "
        "— take a snapshot and pass --store <snapshot path>",
    )
    ap.add_argument(
        "--expiring",
        dest="expiring",
        type=str,
        nargs="?",
        const=EXPIRING_DEFAULT,
        default=None,
        help="show state rows expiring within N days, for example 7d; without "
        "a value, show rows due in 7 days and rows that expired in the last 30 days",
    )
    ap.add_argument(
        "--miss-db",
        default=os.path.expanduser("~/.zcode/cli/db/db.sqlite"),
        help="ZCode episodic db for the failure side of the miss-rate join "
        "(read-only; same default as store.py failures)",
    )
    ap.add_argument(
        "--miss-transcripts",
        action="append",
        default=[],
        metavar="GLOB",
        help="transcript JSONL glob(s) for the failure side (repeatable; "
        "expanded in-process, read-only)",
    )
    ap.add_argument(
        "--miss-bg-log",
        default=None,
        help="explicit decision-log path (default: <dir of --store>/"
        "zmem-decisions.log, falling back to the legacy co-located "
        "zmem-bg.log when no decisions log exists)",
    )
    ap.add_argument(
        "--miss-window-before",
        type=_nonnegative_int,
        default=1800,
        help="seconds before a failure in which an injection counts as "
        "surfaced (default 1800; must be >= 0)",
    )
    ap.add_argument(
        "--miss-window-after",
        type=_nonnegative_int,
        default=300,
        help="seconds after a failure in which an injection counts as "
        "surfaced (default 300; must be >= 0)",
    )
    ap.add_argument(
        "--miss-limit",
        type=_positive_int,
        default=200,
        help="max failures to examine, newest first (default 200; must be " ">= 1)",
    )
    ap.add_argument(
        "--miss-min-overlap",
        type=_positive_int,
        default=2,
        help="issue #129: minimum distinct ops-token overlaps between an "
        "injected row and a later same-session reference for the row "
        "to count as used (default 2; must be >= 1)",
    )
    ap.add_argument(
        "--miss-verbose",
        action="store_true",
        help="include a short content preview per top missed memory id "
        "(default: ids and namespaces only)",
    )
    ap.add_argument(
        "--fleet",
        action="store_true",
        help="issue #291: add the seven fleet checks (hub reachability, "
        "hello compatibility, principal validity, op-queue depth/oldest "
        "age, snapshot age, stray local core.md in remote mode, and "
        "full-disk encryption while a snapshot exists). The "
        "ZMEM_FLEET_FDE_PROBE env (values on/off) overrides the "
        "encryption probe for operators and tests.",
    )
    ap.add_argument("--delivery", action="store_true",
                    help="show the latest content-free delivery observation")
    ap.add_argument("--delivery-host",
                    default=None, help="host whose delivery observation to inspect")
    args = ap.parse_args(argv)

    if args.delivery_host is not None and not args.delivery:
        ap.error("--delivery-host requires --delivery")

    if args.delivery:
        try:
            from fleet import delivery_status
        except ImportError:
            delivery_status = None
        selected_host = args.delivery_host or os.environ.get("ZMEM_HOST", "zcode")
        delivery_env = {**os.environ, "ZMEM_STORE": args.store} if args.store else None
        if delivery_status is None:
            report = {
                "version": 1,
                "host": "unknown",
                "event": "unknown",
                "package_version": "unknown",
                "transport": "unknown",
                "stage": "unobserved",
                "reason": "diagnostic-unavailable",
                "support": "unobserved",
                "remedy": "Install fleet diagnostic support.",
                "elapsed_ms": 0,
                "observed_at": None,
                "freshness": "unknown",
            }
        else:
            if args.delivery_host is not None and args.delivery_host not in delivery_status.HOSTS:
                ap.error("--delivery-host must name a supported host")
            report = delivery_status.read(selected_host, delivery_env)
        if args.format in ("json", "both"):
            print(json.dumps(report, ensure_ascii=False))
        if args.format in ("human", "both"):
            print("Delivery: " + report["stage"] + " (" + report["reason"] + ")")
            print("Observed: " + str(report.get("observed_at") or "unknown") + " (" + report.get("freshness", "unknown") + ")")
            print("Remedy: " + report["remedy"])
        return 0 if delivery_status is not None else 1

    if args.cleanup_training_staging:
        if not args.training_output:
            ap.error("--cleanup-training-staging requires --training-output DIR")
        if not args.confirm_no_training_export:
            ap.error(
                "--cleanup-training-staging requires "
                "--confirm-no-training-export"
            )

    expiring_horizon = None
    if args.expiring is not None:
        import re as _re_exp
        _m_exp = _re_exp.fullmatch(r"(0|[1-9][0-9]*)d", args.expiring)
        # PR #341 review (PRR-015): bound the magnitude here too, so an
        # absurd value is refused by argparse (exit 2) instead of reaching
        # the horizon arithmetic and raising OverflowError.
        if args.expiring != EXPIRING_DEFAULT and (
                not _m_exp or int(_m_exp.group(1)) > 36500):
            ap.error("--expiring must be a nonnegative decimal integer followed by d")
        expiring_horizon = args.expiring
    # Issue #174: doctor is read-only, so the TEST clock seam is a READ:
    # ZMEM_TEST_NOW (the same pin recall honors) overrides the wall clock
    # for the --expiring window when set; unset -> schema.now_iso().
    _now_override = os.environ.get("ZMEM_TEST_NOW", "").strip() or None

    miss_rate_opts = None
    if args.miss_rate:
        miss_rate_opts = {
            "db": args.miss_db,
            "transcripts": args.miss_transcripts,
            "bg_log": args.miss_bg_log,
            "window_before_s": args.miss_window_before,
            "window_after_s": args.miss_window_after,
            "limit": args.miss_limit,
            "verbose": args.miss_verbose,
            "min_overlap": args.miss_min_overlap,
        }

    report = build_report(
        Path(args.project).expanduser(),
        Path(args.repo_root).expanduser(),
        store_override=args.store,
        miss_rate_opts=miss_rate_opts,
        training_output=args.training_output,
        cleanup_training_staging=args.cleanup_training_staging,
        training_staging_max_age_hours=args.training_staging_max_age_hours,
        confirm_no_training_export=args.confirm_no_training_export,
        now=_now_override,
        expiring=expiring_horizon,
        fleet=args.fleet,
    )
    if getattr(args, "verify_embeddings", False):
        verdict = _verify_managed_backend()
        report["managed_backend_verification"] = verdict
        # Issue #558 R2: the human line must not precede --format json
        # stdout (the JSON contract is one document); the verdict still
        # rides the report object on every format.
        if args.format in ("human", "both"):
            print("managed backend verification: %s (%s)"
                  % (verdict["status"], verdict["detail"]))

    human = _render_human(report)
    payload = json.dumps(report, indent=2, sort_keys=True)

    if args.format == "human":
        print(human)
    elif args.format == "json":
        print(payload)
    else:
        print(human)
        print("")
        print(payload)

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
