"""Source-backed, scope-bound procedures and their safe installed lifecycle.

Procedures are compact, reusable playbooks.  They are deliberately stricter
than ordinary lessons.  Each procedure must cite successful lessons with
observed application feedback and one or more counterexamples.  Installed
copies carry a manifest so ZMem can identify stale or revoked copies without
guessing about user-authored skills.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

PROCEDURE_SCHEMA_VERSION = 1
MANIFEST_NAME = ".zmem-procedure.json"
SKILL_NAME = "SKILL.md"
REQUIRED_APPLIED_COUNT = 3
REQUIRED_CONFIDENCE = 0.85
TRUSTED_SIGNALS = ("test", "compile", "lint")


class ProcedureError(ValueError):
    """Raised when procedure provenance or lifecycle rules are violated."""


class PreservedArchive(ProcedureError):
    """A changed directory could not be restored because its path is occupied."""

    def __init__(self, path: Path):
        self.preserved_path = path
        super().__init__(f"changed procedure preserved at {path}")


class PreservedContent(ProcedureError):
    """The installed path contains changed or unowned content."""


@dataclass(frozen=True)
class Procedure:
    id: str
    namespace: str
    title: str
    trigger: str
    steps: tuple[str, ...]
    verification: str
    source_memory_ids: tuple[str, ...]
    counterexample_memory_ids: tuple[str, ...]
    created_at: str
    revoked_at: str | None
    revoke_reason: str | None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _read_bounded(path: Path, limit: int) -> bytes:
    # To open a named pipe would wait for a writer without end.
    if not stat.S_ISREG(path.stat().st_mode):
        raise OSError(f"not a regular file: {path}")
    with path.open("rb") as stream:
        result = stream.read(limit + 1)
    if len(result) > limit:
        raise ProcedureError(f"file exceeds verification limit: {path}")
    return result


def _rename_no_replace(source: Path, destination: Path) -> None:
    """Atomically move a directory only if the destination does not exist.

    Ordinary POSIX rename can replace an empty directory. Never fall back to
    it when the host or filesystem lacks an atomic exclusive rename.
    """
    if os.name == "nt":
        try:
            os.rename(source, destination)  # Windows rename rejects existing targets.
        except OSError as exc:
            raise ProcedureError(f"exclusive rename failed for {destination}: {exc}") from exc
        return

    import ctypes

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith("linux"):
            rename = libc.renameat2
            rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                               ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            # AT_FDCWD, RENAME_NOREPLACE
            result = rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
        elif sys.platform == "darwin":
            rename = libc.renamex_np
            rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            result = rename(os.fsencode(source), os.fsencode(destination), 4)  # RENAME_EXCL
        else:
            raise ProcedureError("atomic no-replace rename is unavailable on this platform")
    except (AttributeError, OSError) as exc:
        raise ProcedureError("atomic no-replace rename is unavailable on this platform") from exc
    if result != 0:
        error = ctypes.get_errno()
        cause = OSError(error, os.strerror(error), str(destination))
        raise ProcedureError(f"exclusive rename failed for {destination}: {cause}") from cause


def _require_text(name: str, value: object, *, max_length: int = 2000) -> str:
    from redaction import redact_secret_like_text
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise ProcedureError(f"{name} must be non-empty text up to {max_length} characters")
    # Join controls are meaningful in scripts such as Devanagari, but must
    # not be allowed to split credential-like tokens for the detector.
    redaction_value = value.replace("\u200c", "").replace("\u200d", "")
    if (
        any(
            unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"}
            or (unicodedata.category(char) == "Cf" and char not in {"\u200c", "\u200d"})
            for char in value
        )
        or redact_secret_like_text(redaction_value)[1]
    ):
        raise ProcedureError(f"{name} contains control characters or credential-like text")
    return value.strip()


def _normalize_steps(steps: Iterable[object]) -> tuple[str, ...]:
    if isinstance(steps, (str, bytes)):
        raise ProcedureError("steps must be a list of concrete actions")
    result = tuple(_require_text("step", item, max_length=4000) for item in steps)
    if not result:
        raise ProcedureError("steps must contain at least one concrete action")
    if len(result) > 24:
        raise ProcedureError("steps cannot contain more than 24 actions")
    return result


def _normalize_ids(name: str, values: Iterable[object]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise ProcedureError(f"{name} must be a list of memory ids")
    result = tuple(sorted({_require_text(name, item, max_length=128) for item in values}))
    if not result:
        raise ProcedureError(f"{name} must cite at least one memory")
    return result


_PROCEDURE_SCHEMA = {
    "procedure_install_root": """
            procedure_id TEXT NOT NULL,
            root TEXT NOT NULL,
            PRIMARY KEY(procedure_id, root)
        """,
    "procedure": """
            id TEXT PRIMARY KEY,
            namespace TEXT NOT NULL,
            title TEXT NOT NULL,
            trigger_text TEXT NOT NULL,
            steps_json TEXT NOT NULL,
            verification_text TEXT NOT NULL,
            created_at TEXT NOT NULL,
            revoked_at TEXT,
            revoke_reason TEXT
        """,
    "procedure_source": """
            procedure_id TEXT NOT NULL,
            memory_id TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('success', 'counterexample')),
            PRIMARY KEY(procedure_id, memory_id),
            FOREIGN KEY(procedure_id) REFERENCES procedure(id) ON DELETE CASCADE
        """,
    "procedure_source_revision": """
            procedure_id TEXT NOT NULL, memory_id TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY(procedure_id, memory_id)
        """,
    "procedure_source_proof": """
            procedure_id TEXT NOT NULL, memory_id TEXT NOT NULL, session_id TEXT NOT NULL,
            event_id TEXT NOT NULL, evidence_id TEXT NOT NULL,
            evidence_digest TEXT NOT NULL, outcome_digest TEXT NOT NULL,
            PRIMARY KEY(procedure_id, memory_id, session_id, event_id)
        """,
    "procedure_approval": """
            procedure_id TEXT PRIMARY KEY, artifact_sha256 TEXT NOT NULL
        """,
    "procedure_installation": """
            path TEXT PRIMARY KEY, procedure_id TEXT NOT NULL, skill_sha256 TEXT NOT NULL,
            manifest_json TEXT NOT NULL
        """,
    "procedure_installation_history": """
            path TEXT NOT NULL, procedure_id TEXT NOT NULL, skill_sha256 TEXT NOT NULL,
            manifest_json TEXT NOT NULL, retired_path TEXT, retired_at TEXT NOT NULL
        """,
}
PROCEDURE_TABLES = tuple(_PROCEDURE_SCHEMA)


def ensure_procedure_schema(conn: sqlite3.Connection) -> None:
    """Create the independent procedure tables for existing and new stores."""
    for table, columns in _PROCEDURE_SCHEMA.items():
        conn.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({columns})')
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_procedure_namespace "
        "ON procedure(namespace, revoked_at, created_at DESC)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_procedure_source_memory ON procedure_source(memory_id)")


def _memory_rows(conn: sqlite3.Connection, memory_ids: tuple[str, ...]) -> dict[str, sqlite3.Row]:
    placeholders = ",".join("?" for _ in memory_ids)
    rows = conn.execute(
        f"""SELECT id, namespace, signal, confidence, applied_count, violated_count,
                    superseded_at, content, type, taint, trust_score, tags, source_ref,
                    source_hash, valid_from, valid_until
             FROM memory WHERE id IN ({placeholders})""",
        memory_ids,
    ).fetchall()
    return {row["id"]: row for row in rows}


def _evidence_fingerprints(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, str]:
    """Validate linked evidence and return fingerprints of each durable record."""
    evidence = conn.execute(
        "SELECT e.id,e.session_id,e.lane,e.moment,e.kind,e.ts,e.hash,e.excerpt,"
        "e.ref_path,e.ref_offset FROM memory_evidence m JOIN evidence e ON e.id=m.evidence_id "
        "WHERE m.memory_id=? ORDER BY e.id", (row["id"],)
    ).fetchall()
    count = conn.execute("SELECT count(*) FROM memory_evidence WHERE memory_id=?", (row["id"],)).fetchone()[0]
    if not evidence or len(evidence) != count:
        raise ProcedureError(f"memory {row['id']} lacks attributed evidence")
    data = {}
    for item in evidence:
        values = tuple(item)
        expected = _sha256_bytes(f"{item['kind']}|{item['ts']}|{item['excerpt']}".encode("utf-8"))
        if not item["session_id"] or item["hash"] != expected:
            raise ProcedureError(f"memory {row['id']} has invalid evidence")
        data[item["id"]] = _sha256_bytes(_canonical_json(values).encode("utf-8"))
    return data


def _source_revision(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    """Bind substantive source fields, allowing ordinary feedback growth."""
    _evidence_fingerprints(conn, row)
    fields = dict(row)
    fields.pop("applied_count")
    fields.pop("violated_count")
    return _sha256_bytes(_canonical_json(fields).encode("utf-8"))


def _attributed_outcomes(conn: sqlite3.Connection, memory_id: str, verdict: str) -> dict[tuple[str, str], tuple[str, str]]:
    """Count evidence-linked outcomes for this connection's store.

    Missing or compacted witnesses make a procedure stale; they cannot be
    replaced by aggregate feedback counters. In-memory stores have no owned
    sidecar directory and therefore cannot establish attributed outcomes.
    """
    from storelib.delivery_ledger import feedback_event_path

    databases = conn.execute("PRAGMA database_list").fetchall()
    main = next((item[2] for item in databases if item[1] == "main"), "")
    if not main:
        raise ProcedureError("attributed outcomes require a file-backed store")
    from storelib.schema import STORE_PATH
    from storelib.inject import _injection_data_dir

    # Only the configured store may use its separately configured data root.
    # A caller-supplied connection to another database must never inherit the
    # configured store's attribution records.
    if Path(main).resolve() == STORE_PATH.resolve():
        data_dir = _injection_data_dir(None)
    else:
        data_dir = str(Path(main).resolve().parent)

    evidence = conn.execute(
        "SELECT e.id,e.session_id FROM memory_evidence m JOIN evidence e ON e.id=m.evidence_id "
        "WHERE m.memory_id=?", (memory_id,)
    ).fetchall()
    by_session: dict[str, set[str]] = {}
    for item in evidence:
        by_session.setdefault(item["session_id"], set()).add(item["id"])
    seen: dict[tuple[str, str], tuple[str, str]] = {}
    for session, ids in by_session.items():
        try:
            with open(feedback_event_path(data_dir, session), "rb") as stream:
                # The ledger is normally small; fail closed rather than read an
                # unbounded or malformed sidecar into memory.
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ProcedureError("feedback ledger exceeds verification limit")
            for line in raw.splitlines():
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ValueError("invalid feedback record")
                event_id = record.get("event_id")
                if (record.get("session_id") == session and record.get("memory_id") == memory_id
                        and record.get("evidence_id") in ids and record.get("verdict") == verdict
                        and isinstance(event_id, str) and event_id):
                    key = (session, event_id)
                    value = (record["evidence_id"], _sha256_bytes(_canonical_json(record).encode("utf-8")))
                    if key in seen and seen[key] != value:
                        raise ProcedureError(f"conflicting attributed outcome for {memory_id}")
                    seen[key] = value
        except FileNotFoundError:
            continue
        except (OSError, ValueError, UnicodeError) as exc:
            raise ProcedureError(f"cannot verify attributed feedback for {memory_id}") from exc
    return seen


def _validate_sources(
    conn: sqlite3.Connection,
    *,
    namespace: str,
    success_ids: tuple[str, ...],
    counterexample_ids: tuple[str, ...],
) -> None:
    if set(success_ids) & set(counterexample_ids):
        raise ProcedureError("a memory cannot be both success evidence and a counterexample")
    rows = _memory_rows(conn, success_ids + counterexample_ids)
    missing = sorted(set(success_ids + counterexample_ids) - set(rows))
    if missing:
        raise ProcedureError("unknown memory evidence: " + ", ".join(missing))
    for memory_id, row in rows.items():
        if row["namespace"] != namespace:
            raise ProcedureError(f"memory {memory_id} is outside procedure namespace")
        if row["superseded_at"] is not None:
            raise ProcedureError(f"memory {memory_id} is superseded")
        now = datetime.now(timezone.utc)
        try:
            for key, future in (("valid_from", True), ("valid_until", False)):
                value = row[key]
                if value:
                    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if instant.tzinfo is None or (instant > now if future else instant <= now):
                        raise ProcedureError(f"memory {memory_id} is outside its validity interval")
        except (ValueError, TypeError) as exc:
            raise ProcedureError(f"memory {memory_id} has invalid validity") from exc
        _source_revision(conn, row)
        from storelib.recall import _classify_credential
        from storelib.write import _has_injection_risk_tag
        if (row["taint"] != "trusted_internal" or row["trust_score"] <= 0
                or _has_injection_risk_tag(row["tags"]) or _classify_credential(dict(row))):
            raise ProcedureError(f"memory {memory_id} is ineligible for skill installation")
    for memory_id in success_ids:
        row = rows[memory_id]
        if row["type"] != "lesson":
            raise ProcedureError(f"success evidence {memory_id} must be a lesson")
        if row["signal"] not in TRUSTED_SIGNALS:
            raise ProcedureError(f"success evidence {memory_id} lacks a verified signal")
        if float(row["confidence"]) < REQUIRED_CONFIDENCE:
            raise ProcedureError(f"success evidence {memory_id} is below confidence floor")
        if int(row["applied_count"]) < REQUIRED_APPLIED_COUNT:
            raise ProcedureError(f"success evidence {memory_id} lacks repeated successful use")
        if len(_attributed_outcomes(conn, memory_id, "applied")) < REQUIRED_APPLIED_COUNT:
            raise ProcedureError(f"success evidence {memory_id} lacks attributed successful outcomes")
        if int(row["violated_count"]) != 0:
            raise ProcedureError(f"success evidence {memory_id} has a violated outcome")
    for memory_id in counterexample_ids:
        if len(_attributed_outcomes(conn, memory_id, "violated")) < 1:
            raise ProcedureError(f"counterexample {memory_id} lacks an attributed violated outcome")


def create_procedure(
    conn: sqlite3.Connection,
    *,
    namespace: str,
    title: str,
    trigger: str,
    steps: Iterable[object],
    verification: str,
    source_memory_ids: Iterable[object],
    counterexample_memory_ids: Iterable[object],
) -> Procedure:
    """Persist a procedure only after validating its evidence and scope."""
    ensure_procedure_schema(conn)
    namespace = _require_text("namespace", namespace, max_length=512)
    title = _require_text("title", title, max_length=180)
    trigger = _require_text("trigger", trigger, max_length=1200)
    verification = _require_text("verification", verification, max_length=1600)
    normalized_steps = _normalize_steps(steps)
    success_ids = _normalize_ids("source_memory_ids", source_memory_ids)
    counterexample_ids = _normalize_ids("counterexample_memory_ids", counterexample_memory_ids)
    _validate_sources(
        conn,
        namespace=namespace,
        success_ids=success_ids,
        counterexample_ids=counterexample_ids,
    )
    procedure_id = str(uuid.uuid4())
    created_at = _now()
    conn.execute(
        """INSERT INTO procedure(
               id, namespace, title, trigger_text, steps_json, verification_text, created_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            procedure_id,
            namespace,
            title,
            trigger,
            _canonical_json(list(normalized_steps)),
            verification,
            created_at,
        ),
    )
    conn.executemany(
        "INSERT INTO procedure_source(procedure_id, memory_id, role) VALUES (?, ?, ?)",
        [(procedure_id, value, "success") for value in success_ids]
        + [(procedure_id, value, "counterexample") for value in counterexample_ids],
    )
    rows = _memory_rows(conn, success_ids + counterexample_ids)
    conn.executemany(
        "INSERT INTO procedure_source_revision(procedure_id,memory_id,digest) VALUES (?,?,?)",
        [(procedure_id, mid, _source_revision(conn, rows[mid])) for mid in sorted(rows)],
    )
    for mid, role in [(mid, "applied") for mid in success_ids] + [(mid, "violated") for mid in counterexample_ids]:
        fingerprints = _evidence_fingerprints(conn, rows[mid])
        outcomes = _attributed_outcomes(conn, mid, role)
        minimum = REQUIRED_APPLIED_COUNT if role == "applied" else 1
        if len(outcomes) < minimum:
            raise ProcedureError(f"attributed outcomes changed while creating procedure: {mid}")
        for session, event in sorted(outcomes)[:minimum]:
            evidence_id, outcome_digest = outcomes[(session, event)]
            conn.execute("INSERT INTO procedure_source_proof VALUES (?,?,?,?,?,?,?)",
                         (procedure_id, mid, session, event, evidence_id,
                          fingerprints[evidence_id], outcome_digest))
    return Procedure(
        procedure_id,
        namespace,
        title,
        trigger,
        normalized_steps,
        verification,
        success_ids,
        counterexample_ids,
        created_at,
        None,
        None,
    )


def _row_to_procedure(conn: sqlite3.Connection, row: sqlite3.Row) -> Procedure:
    source_rows = conn.execute(
        """SELECT memory_id, role FROM procedure_source
           WHERE procedure_id=? ORDER BY role, memory_id""",
        (row["id"],),
    ).fetchall()
    sources = tuple(item["memory_id"] for item in source_rows if item["role"] == "success")
    counterexamples = tuple(
        item["memory_id"] for item in source_rows if item["role"] == "counterexample"
    )
    return Procedure(
        row["id"],
        row["namespace"],
        row["title"],
        row["trigger_text"],
        tuple(json.loads(row["steps_json"])),
        row["verification_text"],
        sources,
        counterexamples,
        row["created_at"],
        row["revoked_at"],
        row["revoke_reason"],
    )


def get_procedure(conn: sqlite3.Connection, procedure_id: str) -> Procedure:
    ensure_procedure_schema(conn)
    row = conn.execute("SELECT * FROM procedure WHERE id=?", (procedure_id,)).fetchone()
    if row is None:
        raise ProcedureError(f"procedure {procedure_id} does not exist")
    return _row_to_procedure(conn, row)


def list_procedures(
    conn: sqlite3.Connection,
    *,
    namespace: str | None = None,
    include_revoked: bool = False,
) -> list[Procedure]:
    ensure_procedure_schema(conn)
    clauses: list[str] = []
    params: list[object] = []
    if namespace is not None:
        clauses.append("namespace=?")
        params.append(namespace)
    if not include_revoked:
        clauses.append("revoked_at IS NULL")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    rows = conn.execute(
        "SELECT * FROM procedure" + where + " ORDER BY created_at DESC, id ASC", params
    ).fetchall()
    return [_row_to_procedure(conn, row) for row in rows]


def revoke_procedure(conn: sqlite3.Connection, procedure_id: str, reason: str) -> Procedure:
    """Revoke future use. Installed files remain untouched until explicit retirement."""
    ensure_procedure_schema(conn)
    reason = _require_text("revoke reason", reason, max_length=1600)
    row = conn.execute("SELECT revoked_at FROM procedure WHERE id=?", (procedure_id,)).fetchone()
    if row is None:
        raise ProcedureError(f"procedure {procedure_id} does not exist")
    if row["revoked_at"] is None:
        conn.execute(
            "UPDATE procedure SET revoked_at=?, revoke_reason=? WHERE id=?",
            (_now(), reason, procedure_id),
        )
    return get_procedure(conn, procedure_id)


def procedure_status(conn: sqlite3.Connection, procedure_id: str) -> tuple[str, tuple[str, ...]]:
    """Return current, stale, or revoked with source-specific reasons."""
    procedure = get_procedure(conn, procedure_id)
    if procedure.revoked_at is not None:
        return "revoked", (procedure.revoke_reason or "revoked",)
    rows = _memory_rows(
        conn, procedure.source_memory_ids + procedure.counterexample_memory_ids
    )
    reasons: list[str] = []
    for memory_id in procedure.source_memory_ids:
        row = rows.get(memory_id)
        if row is None:
            reasons.append(f"success source missing:{memory_id}")
        elif row["superseded_at"] is not None:
            reasons.append(f"success source superseded:{memory_id}")
        elif int(row["violated_count"]) != 0:
            reasons.append(f"success source violated:{memory_id}")
    for memory_id in procedure.counterexample_memory_ids:
        row = rows.get(memory_id)
        if row is None:
            reasons.append(f"counterexample missing:{memory_id}")
        elif row["superseded_at"] is not None:
            reasons.append(f"counterexample superseded:{memory_id}")
    if not reasons:
        try:
            _validate_sources(conn, namespace=procedure.namespace, success_ids=procedure.source_memory_ids,
                              counterexample_ids=procedure.counterexample_memory_ids)
        except ProcedureError as exc:
            reasons.append(str(exc))
    if not reasons:
        revisions = dict(conn.execute(
            "SELECT memory_id,digest FROM procedure_source_revision WHERE procedure_id=?",
            (procedure_id,),
        ).fetchall())
        if set(revisions) != set(rows) or any(
            revisions[mid] != _source_revision(conn, row) for mid, row in rows.items()
        ):
            reasons.append("source revision changed")
    if not reasons:
        for mid, role in [(mid, "applied") for mid in procedure.source_memory_ids] + [(mid, "violated") for mid in procedure.counterexample_memory_ids]:
            proofs = conn.execute(
                "SELECT session_id,event_id,evidence_id,evidence_digest,outcome_digest "
                "FROM procedure_source_proof WHERE procedure_id=? AND memory_id=?",
                (procedure_id, mid),
            ).fetchall()
            minimum = REQUIRED_APPLIED_COUNT if role == "applied" else 1
            fingerprints = _evidence_fingerprints(conn, rows[mid])
            outcomes = _attributed_outcomes(conn, mid, role)
            if len(proofs) != minimum or any(
                fingerprints.get(proof[2]) != proof[3]
                or outcomes.get((proof[0], proof[1])) != (proof[2], proof[4])
                for proof in proofs
            ):
                reasons.append(f"source proof changed:{mid}")
                break
    return ("stale", tuple(reasons)) if reasons else ("current", ())


def _safe_skill_name(title: str, procedure_id: str) -> str:
    from redaction import namespace_has_credential
    # The folder name is in lower case. An older row can hold a title that
    # _require_text refuses now (issue #758).
    if namespace_has_credential(
            title.replace("\u200c", "").replace("\u200d", "")):
        return "zmem-procedure-" + procedure_id[:8]
    normalized_parts: list[str] = []
    has_base = False
    for character in title:
        if character in {"\u200c", "\u200d"}:
            continue
        category = unicodedata.category(character)
        if character.isalnum():
            normalized_parts.append(character.lower())
            has_base = True
        elif category.startswith("M") and has_base:
            normalized_parts.append(character)
        else:
            normalized_parts.append("-")
            has_base = False
    normalized = "".join(normalized_parts).strip("-")
    normalized = "-".join(part for part in normalized.split("-") if part)
    return "zmem-procedure-" + (normalized[:48] or procedure_id[:8])


def render_procedure_skill(procedure: Procedure) -> str:
    """Render a reviewable skill that preserves evidence and stop conditions."""
    name = _safe_skill_name(procedure.title, procedure.id)
    lines = [
        "---",
        f'name: "{name}"',
        "description: " + json.dumps("Use when " + procedure.trigger, ensure_ascii=True),
        "---",
        "",
        f"<!-- zmem-procedure-id: {procedure.id} -->",
        f"# {procedure.title}",
        "",
        "## When to use",
        "",
        procedure.trigger,
        "",
        "## Procedure",
        "",
    ]
    lines.extend(f"{index}. {step}" for index, step in enumerate(procedure.steps, 1))
    lines.extend(
        [
            "",
            "## Verify",
            "",
            procedure.verification,
            "",
            "## Do not apply when",
            "",
            "Inspect the cited counterexamples before using this procedure in a nearby case.",
            "",
            "## Evidence",
            "",
            "Successful observations",
            *[f"- memory:{memory_id}" for memory_id in procedure.source_memory_ids],
            "",
            "Counterexamples",
            *[f"- memory:{memory_id}" for memory_id in procedure.counterexample_memory_ids],
            "",
        ]
    )
    return "\n".join(lines)


def _target_directory(root: Path, skill_name: str) -> Path:
    # Resolve aliases in the root, but never follow a link at the target itself.
    try:
        root = root.resolve()
        target = root / skill_name
        if target.parent == root and target.resolve() == target:
            return target
    except RuntimeError as exc:
        raise ProcedureError("unsafe skill target") from exc
    raise ProcedureError("unsafe skill target")


def _root_identity(root: Path) -> str | None:
    info = root.stat()
    return f"{info.st_dev}:{info.st_ino}" if info.st_ino else None


def _manifest_payload(procedure: Procedure, skill_bytes: bytes, root: Path) -> dict[str, object]:
    return {
        "schema_version": PROCEDURE_SCHEMA_VERSION,
        "procedure_id": procedure.id,
        "skill_sha256": _sha256_bytes(skill_bytes),
        "installed_at": _now(),
        "installation_id": uuid.uuid4().hex,
        "root_identity": _root_identity(root),
    }


def approve_procedure(conn: sqlite3.Connection, procedure_id: str, artifact_sha256: str) -> None:
    """Approve precisely the current rendered artifact after checking evidence."""
    status, _ = procedure_status(conn, procedure_id)
    if status != "current":
        raise ProcedureError(f"cannot approve {status} procedure")
    actual = _sha256_bytes(render_procedure_skill(get_procedure(conn, procedure_id)).encode("utf-8"))
    if artifact_sha256 != actual:
        raise ProcedureError("approval digest does not match rendered procedure")
    conn.execute("INSERT OR REPLACE INTO procedure_approval VALUES (?,?)", (procedure_id, actual))


def install_procedure(conn: sqlite3.Connection, procedure_id: str, *, skills_dirs: Iterable[Path]) -> list[Path]:
    """Install approved bytes; persist reservations before creating filesystem copies.

    Callers must commit earlier transactions before invoking this operation.
    Reservations survive interrupted installs and allow an exact replay.
    """
    if conn.in_transaction:
        raise ProcedureError("commit pending store changes before installation")
    status, _ = procedure_status(conn, procedure_id)
    if status != "current":
        raise ProcedureError(f"cannot install {status} procedure")
    procedure = get_procedure(conn, procedure_id)
    skill_text = render_procedure_skill(procedure)
    skill_bytes = skill_text.encode("utf-8")
    digest = _sha256_bytes(skill_bytes)
    approval = conn.execute("SELECT artifact_sha256 FROM procedure_approval WHERE procedure_id=?", (procedure_id,)).fetchone()
    if approval is None or approval[0] != digest:
        raise ProcedureError("procedure requires approval of the current artifact")
    skill_name = _safe_skill_name(procedure.title, procedure.id)
    installed: list[Path] = []
    targets = list(dict.fromkeys(_target_directory(Path(root), skill_name) for root in skills_dirs))
    def verified_existing(target: Path, recorded: sqlite3.Row | tuple | None) -> bool:
        """Only an exact prior install of this procedure is resumable."""
        try:
            meta = json.loads(_read_bounded(target / MANIFEST_NAME, 16384).decode("utf-8"))
            actual = _read_bounded(target / SKILL_NAME, 131072)
            return (recorded is not None and recorded[0] == procedure.id
                    and recorded[1] == digest and _canonical_json(meta) == recorded[2]
                    and set(p.name for p in target.iterdir()) == {SKILL_NAME, MANIFEST_NAME}
                    and isinstance(meta, dict)
                    and meta.get("schema_version") == PROCEDURE_SCHEMA_VERSION
                    and meta.get("procedure_id") == procedure.id
                    and meta.get("skill_sha256") == _sha256_bytes(skill_bytes)
                    and actual == skill_bytes)
        except (OSError, ValueError, TypeError, UnicodeError):
            return False
    pending = []
    for target in targets:
        recorded = conn.execute("SELECT procedure_id,skill_sha256,manifest_json FROM procedure_installation WHERE path=?", (str(target),)).fetchone()
        if os.path.lexists(target):
            if verified_existing(target, recorded):
                installed.append(target)
                continue
            raise ProcedureError(f"skill target already exists: {target}")
        if recorded is not None and (recorded[0] != procedure.id or recorded[1] != digest):
            raise ProcedureError(f"skill target reserved by another install: {target}")
        pending.append(target)
    # Save the planned manifests before creating any files. A retry can complete
    # absent targets, but can never adopt a pre-existing unowned directory.
    try:
        conn.execute("BEGIN IMMEDIATE")
        status, _ = procedure_status(conn, procedure_id)
        current = get_procedure(conn, procedure_id)
        approval = conn.execute("SELECT artifact_sha256 FROM procedure_approval WHERE procedure_id=?", (procedure_id,)).fetchone()
        if (status != "current" or approval is None or approval[0] != digest
                or render_procedure_skill(current).encode("utf-8") != skill_bytes):
            raise ProcedureError("procedure or approval changed during installation")
        for target in pending:
            target.parent.mkdir(parents=True, exist_ok=True)
            manifest = _canonical_json(_manifest_payload(procedure, skill_bytes, target.parent))
            conn.execute("INSERT OR IGNORE INTO procedure_installation VALUES (?,?,?,?)",
                         (str(target), procedure.id, digest, manifest))
            record = conn.execute("SELECT procedure_id,skill_sha256 FROM procedure_installation WHERE path=?", (str(target),)).fetchone()
            if record is None or tuple(record) != (procedure.id, digest):
                raise ProcedureError(f"skill target reserved by another install: {target}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    # Keep the store write lock through publication: an invalidation cannot
    # commit and reconcile before a late install becomes visible.
    try:
        conn.execute("BEGIN IMMEDIATE")
        status, _ = procedure_status(conn, procedure_id)
        approval = conn.execute("SELECT artifact_sha256 FROM procedure_approval WHERE procedure_id=?", (procedure_id,)).fetchone()
        if status != "current" or approval is None or approval[0] != digest:
            raise ProcedureError("procedure or approval changed during installation")
        for target in pending:
            reservation = conn.execute(
                "SELECT procedure_id,skill_sha256,manifest_json FROM procedure_installation WHERE path=?",
                (str(target),),
            ).fetchone()
            if reservation is None or reservation[0] != procedure_id or reservation[1] != digest:
                raise ProcedureError(f"skill target reservation changed: {target}")
            manifest = reservation[2]
            reserved_root = json.loads(manifest).get("root_identity")
            if reserved_root is not None and reserved_root != _root_identity(target.parent):
                raise ProcedureError(f"skills root has changed: {target.parent}")
            temporary = target.parent / (target.name + ".new-" + uuid.uuid4().hex)
            temporary.mkdir()
            try:
                (temporary / SKILL_NAME).write_bytes(skill_bytes)
                (temporary / MANIFEST_NAME).write_text(manifest + "\n", encoding="utf-8")
                _rename_no_replace(temporary, target)
            except BaseException:
                if temporary.exists():
                    shutil.rmtree(temporary)
                raise
            installed.append(target)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return targets


def _read_manifest(path: Path, *, strict_io: bool = False) -> dict[str, object] | None:
    try:
        payload = json.loads(_read_bounded(path / MANIFEST_NAME, 16384).decode("utf-8"))
    except OSError as exc:
        if strict_io and not isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            raise
        return None
    except (UnicodeDecodeError, ValueError, ProcedureError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != PROCEDURE_SCHEMA_VERSION:
        return None
    if not isinstance(payload.get("procedure_id"), str) or not isinstance(payload.get("skill_sha256"), str):
        return None
    return payload


def inventory_installed_procedures(
    conn: sqlite3.Connection, *, skills_dirs: Iterable[Path]
) -> list[dict[str, object]]:
    """Inventory only directories carrying a ZMem procedure manifest."""
    ensure_procedure_schema(conn)
    records: list[dict[str, object]] = []
    for root in skills_dirs:
        root = Path(root).resolve()
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir(), key=lambda item: item.name):
            if child.resolve() != child.absolute() or not child.is_dir():
                continue
            manifest = _read_manifest(child)
            if manifest is None:
                if child.name.startswith("zmem-") and (child / SKILL_NAME).is_file():
                    records.append(
                        {
                            "path": str(child),
                            "procedure_id": None,
                            "status": "legacy_untracked",
                            "reasons": [
                                "promoted skill has no ZMem procedure manifest",
                                "automatic retirement is unavailable",
                            ],
                        }
                    )
                continue
            recorded = conn.execute(
                "SELECT procedure_id,skill_sha256,manifest_json FROM procedure_installation WHERE path=?",
                (str(child.absolute()),),
            ).fetchone()
            if (recorded is None or recorded[0] != manifest["procedure_id"]
                    or recorded[1] != manifest["skill_sha256"]
                    or recorded[2] != _canonical_json(manifest)):
                records.append({"path": str(child), "procedure_id": manifest["procedure_id"],
                                "status": "unowned"})
                continue
            skill_path = child / SKILL_NAME
            procedure_id = manifest["procedure_id"]
            if not skill_path.is_file():
                records.append(
                    {"path": str(child), "procedure_id": procedure_id, "status": "missing_skill"}
                )
                continue
            try:
                matches = _matches_installation(child, recorded)
            except OSError:
                # Inventory is best-effort: an unreadable owned path must not
                # prevent later entries from being inspected. Retirement keeps
                # this error as a failed/retryable operation instead.
                matches = False
            if not matches:
                records.append(
                    {"path": str(child), "procedure_id": procedure_id, "status": "modified"}
                )
                continue
            try:
                status, reasons = procedure_status(conn, procedure_id)
            except ProcedureError:
                status, reasons = "orphaned", ("procedure missing from store",)
            records.append(
                {
                    "path": str(child),
                    "procedure_id": procedure_id,
                    "status": status,
                    "reasons": list(reasons),
                }
            )
    return records


_PROMOTED_FROM = re.compile(r"Promoted from zmem lesson `([^`\n]+)`")


def promoted_skills_to_check(
    conn: sqlite3.Connection, skills_dirs: Iterable[Path]
) -> tuple[list[str], list[str]]:
    """The skills that ``promote`` installed and that can hold an old text.

    They have no manifest, so a reconcile cannot move them (issue #772). Returns
    the paths of those whose source memory is superseded or missing, and the
    paths that do not say which memory they came from. Read only."""
    outdated: list[str] = []
    unchecked: list[str] = []
    for root in skills_dirs:
        try:
            children = sorted(Path(root).iterdir(), key=lambda item: item.name)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            unchecked.append(str(root))
            continue
        for child in children:
            if not child.name.startswith("zmem-") or _read_manifest(child) is not None:
                continue
            try:
                text = _read_bounded(child / SKILL_NAME, 131072).decode("utf-8", "replace")
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, ProcedureError):
                text = ""
            # The text of the memory can quote this line too, so check each ID.
            ids = set(_PROMOTED_FROM.findall(text))
            if not ids:
                unchecked.append(str(child))
            elif any(conn.execute(
                    "SELECT 1 FROM memory WHERE id=? AND superseded_at IS NULL",
                    (memory_id,)).fetchone() is None for memory_id in ids):
                outdated.append(str(child))
    return outdated, unchecked


def _matches_installation(path: Path, recorded: sqlite3.Row | tuple) -> bool:
    """Check the entire owned tree, including the exact manifest bytes."""
    try:
        if path.is_symlink() or not path.is_dir():
            return False
        if set(item.name for item in path.iterdir()) != {SKILL_NAME, MANIFEST_NAME}:
            return False
        skill = path / SKILL_NAME
        manifest = path / MANIFEST_NAME
        if skill.is_symlink() or manifest.is_symlink() or not skill.is_file() or not manifest.is_file():
            return False
        expected_manifest = (recorded[2] + os.linesep).encode("utf-8")
        return (_read_bounded(manifest, 16384) == expected_manifest
                and _sha256_bytes(_read_bounded(skill, 131072)) == recorded[1])
    except (FileNotFoundError, NotADirectoryError, ProcedureError):
        return False


def _retirement_target(path: Path, recorded: sqlite3.Row | tuple) -> Path:
    """Derive the archive name from the durable reservation for crash recovery."""
    archive = _target_directory(path.parent.parent, path.parent.name + "-retired")
    identity = _canonical_json([str(path), recorded[0], recorded[1], recorded[2]])
    return archive / (path.name + ".retired-" + _sha256_bytes(identity.encode("utf-8")))


def _retire_locked(conn: sqlite3.Connection, path: Path) -> Path:
    """Move and record an owned copy while the caller holds the write lock."""
    path = Path(path)
    path = _target_directory(path.parent, path.name)
    if not path.name.startswith("zmem-procedure-"):
        raise ProcedureError("unsafe installed procedure path")
    manifest = _read_manifest(path, strict_io=True)
    skill_path = path / SKILL_NAME
    if manifest is None or not skill_path.is_file():
        raise PreservedContent("path is not a manifest-backed ZMem procedure")
    recorded = conn.execute(
        "SELECT procedure_id,skill_sha256,manifest_json FROM procedure_installation WHERE path=?",
        (str(path),),
    ).fetchone()
    if (recorded is None or recorded[0] != manifest["procedure_id"]
            or recorded[1] != manifest["skill_sha256"]
            or recorded[2] != _canonical_json(manifest)):
        raise PreservedContent("path is not owned by this store")
    status, _ = procedure_status(conn, recorded[0])
    if status == "current":
        raise ProcedureError("cannot retire a current procedure")
    if not _matches_installation(path, recorded):
        raise PreservedContent("refusing to retire a modified procedure directory")
    target = _retirement_target(path, recorded)
    archive = target.parent
    archive.mkdir(exist_ok=True)
    _target_directory(path.parent.parent, archive.name)
    if os.path.lexists(target):
        raise ProcedureError(f"retired target already exists: {target}")
    _rename_no_replace(path, target)
    verify_error = None
    try:
        matches = _matches_installation(target, recorded)
    except OSError as exc:
        verify_error = exc
        matches = False
    if not matches:
        try:
            _rename_no_replace(target, path)
        except (ProcedureError, OSError) as exc:
            raise PreservedArchive(target) from exc
        if verify_error is not None:
            raise verify_error
        raise PreservedContent(f"modified procedure restored to {path}")
    conn.execute("INSERT INTO procedure_installation_history VALUES (?,?,?,?,?,?)",
                 (str(path), *tuple(recorded), str(target), _now()))
    conn.execute("DELETE FROM procedure_installation WHERE path=?", (str(path),))
    return target


def retire_installed_procedure(conn: sqlite3.Connection, path: Path) -> Path:
    """Move a verified installed copy aside and release its ownership."""
    if conn.in_transaction:
        raise ProcedureError("commit pending store changes before retirement")
    try:
        conn.execute("BEGIN IMMEDIATE")
        target = _retire_locked(conn, path)
        conn.commit()
        return target
    except BaseException:
        conn.rollback()
        raise


def reconcile_installed_procedures(conn: sqlite3.Connection, procedure_id: str) -> dict[str, list[str]]:
    """Retire stale or revoked owned copies, preserving any changed directory.

    Call after the invalidation or revocation is committed. Missing paths are
    harmless, making interrupted reconciliations safe to repeat.
    """
    if conn.in_transaction:
        raise ProcedureError("commit pending store changes before reconciliation")
    status, _ = procedure_status(conn, procedure_id)
    result: dict[str, list[str]] = {"retired": [], "preserved": [], "failed": []}
    if status == "current":
        return result
    paths = conn.execute("SELECT path FROM procedure_installation WHERE procedure_id=? ORDER BY path",
                         (procedure_id,)).fetchall()
    for (raw_path,) in paths:
        path = Path(raw_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Recheck both ownership and status after taking the lock. An install
            # holds this lock through publication, so an absent path here is a
            # stale reservation rather than an in-flight installation.
            record = conn.execute(
                "SELECT procedure_id,skill_sha256,manifest_json FROM procedure_installation WHERE path=?",
                (raw_path,),
            ).fetchone()
            if record is None or record[0] != procedure_id or procedure_status(conn, procedure_id)[0] == "current":
                conn.commit()
                continue
            try:
                path.lstat()
            except FileNotFoundError:
                if not path.parent.is_dir() or path.parent.resolve() != path.parent:
                    raise ProcedureError(f"skills root unavailable: {path.parent}")
                # A prior rename may have succeeded before its database commit
                # failed or the process stopped. Recover only the exact reserved
                # tree; never adopt or delete an occupied, changed archive.
                archived = _retirement_target(path, record)
                try:
                    archived.lstat()
                except FileNotFoundError:
                    archived = None
                if archived is not None:
                    try:
                        safe_archive = archived.resolve() == archived
                    except RuntimeError:  # symlink loop
                        safe_archive = False
                    if not safe_archive or not _matches_installation(archived, record):
                        raise PreservedArchive(archived)
                else:
                    # A disconnected filesystem can leave an empty directory
                    # at the same canonical path. Legacy manifests cannot
                    # prove this is the root on which ZMem reserved the target.
                    reserved_root = json.loads(record[2]).get("root_identity")
                    if reserved_root is None or reserved_root != _root_identity(path.parent):
                        raise ProcedureError(f"cannot verify original skills root: {path.parent}")
                conn.execute("INSERT INTO procedure_installation_history VALUES (?,?,?,?,?,?)",
                             (raw_path, *tuple(record), str(archived) if archived else None, _now()))
                conn.execute("DELETE FROM procedure_installation WHERE path=?", (raw_path,))
                conn.commit()
                if archived is not None:
                    result["retired"].append(str(archived))
                continue
            try:
                safe_path = path.resolve() == path.parent.resolve() / path.name
            except RuntimeError:  # symlink loop
                safe_path = False
            if not safe_path:
                raise PreservedContent("installed target is a link or junction")
            retired = _retire_locked(conn, path)
            conn.commit()
            result["retired"].append(str(retired))
        except PreservedArchive as exc:
            conn.rollback()
            result["preserved"].append(str(exc.preserved_path))
        except PreservedContent:
            conn.rollback()
            result["preserved"].append(str(path))
        except (ProcedureError, OSError, sqlite3.Error) as exc:
            conn.rollback()
            result["failed"].append(f"{path}: {str(exc)[:500]}")
    return result


def _reconcile_each(conn: sqlite3.Connection, ids, quiet: bool = False) -> dict[str, list[str]]:
    """Reconcile each procedure; one bad row must not skip the rest.

    ``quiet``: do not print the kept skills, whose names can quote the memory."""
    result: dict[str, list[str]] = {"retired": [], "preserved": [], "failed": []}
    for (procedure_id,) in ids:
        had_transaction = conn.in_transaction
        try:
            item = reconcile_installed_procedures(conn, procedure_id)
        except Exception as exc:  # noqa: BLE001 - reported in "failed"
            if conn.in_transaction and not had_transaction:
                conn.rollback()
            result["failed"].append(f"{procedure_id}: {str(exc)[:500]}")
            continue
        for key in result:
            result[key].extend(item[key])
    result["kept"] = kept_active_skills(conn, result)
    for name in () if quiet else result["kept"]:
        print(f"[zmem] edited skill kept active: {name}", file=sys.stderr)
    return result


def kept_active_skills(conn: sqlite3.Connection, result: dict[str, list[str]]) -> list[str]:
    """Preserved installs still at their install path (not moved-aside archives)."""
    return [Path(path).name for path in result["preserved"]
            if conn.execute("SELECT 1 FROM procedure_installation WHERE path=?",
                            (path,)).fetchone()]


def reconcile_memory_procedures(conn: sqlite3.Connection, memory_id: str,
                                quiet: bool = False) -> dict[str, list[str]]:
    """Reconcile procedures citing a changed memory after its transaction commits."""
    ensure_procedure_schema(conn)
    ids = conn.execute("SELECT DISTINCT procedure_id FROM procedure_source WHERE memory_id=? ORDER BY procedure_id",
                       (memory_id,)).fetchall()
    return _reconcile_each(conn, ids, quiet)


def _has_procedure_source(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='procedure_source'"
    ).fetchone() is not None


def source_had_procedure(conn: sqlite3.Connection, memory_id: str, when: str) -> bool:
    """Was a procedure citing this memory created at or before ``when``? Read only.

    Compared to the second, without the UTC suffix: writers use Z or +00:00.
    """
    return _has_procedure_source(conn) and conn.execute(
        "SELECT 1 FROM procedure_source s JOIN procedure p ON p.id=s.procedure_id "
        "WHERE s.memory_id=? AND substr(p.created_at,1,19) <= substr(?,1,19) LIMIT 1",
        (memory_id, when)).fetchone() is not None


def reconcile_for_memory(conn: sqlite3.Connection, memory_id: str,
                         quiet: bool = False) -> dict[str, list[str]]:
    """Reconcile linked installs without creating procedure schema on old stores."""
    if not _has_procedure_source(conn):
        return {"retired": [], "preserved": [], "failed": []}
    return reconcile_memory_procedures(conn, memory_id, quiet)


def reconcile_all_installed_procedures(conn: sqlite3.Connection,
                                       quiet: bool = False) -> dict[str, list[str]]:
    """Recheck owned installations after a bulk edit or on operator request."""
    result: dict[str, list[str]] = {"retired": [], "preserved": [], "failed": []}
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='procedure_installation'"
    ).fetchone() is None:
        return result
    ensure_procedure_schema(conn)
    ids = conn.execute(
        "SELECT DISTINCT procedure_id FROM procedure_installation ORDER BY procedure_id"
    ).fetchall()
    result = _reconcile_each(conn, ids, quiet)
    result.pop("kept")  # operator output keeps its three keys
    return result
