"""Stage PostgreSQL rows for the canonical SQLite passive selector."""

from __future__ import annotations

import base64
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from storelib.inject import select_and_budget_for_injection
from storelib.schema import _load_vec, init_db, migrate


class ProjectionUnavailable(RuntimeError):
    """The authority snapshot cannot safely serve this selector call."""


@dataclass(frozen=True)
class ProjectedSelection:
    envelope: dict
    selected: list[dict]
    delivery: list[dict]
    clipped: list[str]


def _initialize_schema(conn: sqlite3.Connection) -> None:
    init_db(conn, track_content_norm=False)
    migrate(conn, track_content_norm=False)


def prepare_projection_schema() -> bytes | None:
    """Prepare an empty selector schema once, before accepting user requests."""
    with closing(sqlite3.connect(":memory:")) as conn:
        if not hasattr(conn, "serialize") or not hasattr(conn, "deserialize"):
            return None
        _initialize_schema(conn)
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        if pages * page_size > 4 * 1024 * 1024:
            return None
        return conn.serialize()


class PassiveProjection:
    """An isolated projection owned by the thread which builds and reads it."""

    _AUTHORITY_FIELDS = {"id", "namespace", "content", "surfaced_count", "last_surfaced"}
    _REQUIRED_FIELDS = {"type", "tags", "confidence", "signal", "valid_from", "ingestion_ts", "taint"}
    _MAX_PAGES = 32768
    _MAX_BYTES = 64 * 1024 * 1024

    def __init__(
        self, data_dir: str, authorized_namespaces: frozenset[str],
        *, schema_template: bytes | None = None,
    ) -> None:
        self._conn = sqlite3.connect(":memory:")
        self._conn.row_factory = sqlite3.Row
        self._data_dir = data_dir
        self._authorized_namespaces = authorized_namespaces
        self._refs: dict[str, tuple[str, int]] = {}
        try:
            if schema_template is None:
                _initialize_schema(self._conn)
            else:
                self._conn.deserialize(schema_template)
                try:
                    _load_vec(self._conn)
                except Exception:
                    # Optional, matching the canonical schema initialization.
                    pass
            self._conn.execute(f"PRAGMA max_page_count={self._MAX_PAGES}")
            self._columns = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(memory)")
            } - self._AUTHORITY_FIELDS
        except BaseException:
            self._conn.close()
            raise
        self._bytes = 0

    def close(self) -> None:
        self._conn.close()

    def stage(self, rows: list[dict]) -> None:
        """Insert a bounded authority page without exposing partial snapshots."""
        for row in rows:
            try:
                raw_id = row["id"]
                namespace = row["namespace"]
                content = row["content"]
                revision = row["revision"]
                if str(UUID(raw_id)) != raw_id or raw_id in self._refs:
                    raise ValueError
                if type(revision) is not int or revision < 1 or not isinstance(content, str):
                    raise ValueError
                if namespace not in self._authorized_namespaces:
                    continue
                metadata = dict(row["projection"])
                expiry_class = metadata.pop("expiry_class", None)
                if expiry_class is not None and (expiry_class not in {"endpoint", "setting", "metric"}
                        or metadata.get("type") != "state" or not isinstance(row["expires_at"], str)):
                    raise ValueError
                if not self._REQUIRED_FIELDS <= metadata.keys() <= self._columns:
                    raise ValueError
                if any(value is not None and type(value) not in (str, int, float, bool)
                       for value in metadata.values()):
                    raise ValueError
                self._bytes += len(content.encode("utf-8")) + sum(
                    len(value.encode("utf-8")) for value in metadata.values() if isinstance(value, str)
                )
                if self._bytes > self._MAX_BYTES:
                    raise ProjectionUnavailable("passive authority snapshot is too large")
                if metadata.get("embedding"):
                    metadata["embedding"] = base64.b64decode(metadata["embedding"], validate=True)
                values = {name: row[name] for name in self._AUTHORITY_FIELDS}
                values.update(metadata)
                ordinal = row.get("add_order")
                if ordinal is not None:
                    if type(ordinal) is not int or ordinal < 1:
                        raise ValueError
                    values["rowid"] = ordinal
                columns = ", ".join(f'"{name}"' for name in values)
                placeholders = ", ".join("?" for _ in values)
                self._conn.execute(f"INSERT INTO memory ({columns}) VALUES ({placeholders})",
                                   tuple(values.values()))
                if expiry_class is not None:
                    expires = datetime.fromisoformat(row["expires_at"])
                    if expires.tzinfo is None:
                        raise ValueError
                    until = expires.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                    self._conn.execute("INSERT INTO memory_expiry (memory_id, inject_until, expiry_class) "
                                       "VALUES (?, ?, ?)", (raw_id, until, expiry_class))
                if metadata.get("embedding"):
                    self._conn.execute("INSERT INTO memory_vec (embedding, memory_id) VALUES (?, ?)",
                                       (metadata["embedding"], raw_id))
                self._refs[raw_id] = (namespace, revision)
            except (AttributeError, KeyError, ValueError, TypeError, sqlite3.Error):
                raise ProjectionUnavailable("passive authority snapshot row is invalid") from None

    def select(self, *, namespace: str, delivery_snapshot: tuple[list[dict], list[str]],
               **selection) -> ProjectedSelection:
        if namespace not in self._authorized_namespaces:
            raise ProjectionUnavailable("passive authority scope is unavailable")
        self._conn.commit()
        self._conn.execute("PRAGMA query_only=ON")
        envelope = select_and_budget_for_injection(
            self._conn, namespace=namespace, data_dir=self._data_dir,
            authorized_namespaces=self._authorized_namespaces, no_telemetry=True,
            delivery_snapshot=delivery_snapshot, **selection,
        )
        admission = envelope.pop("_authority_admission", None)
        if admission is None and not envelope.get("results"):
            return ProjectedSelection(envelope, [], [], [])
        try:
            selected = []
            for row in envelope["results"]:
                memory_id = row["id"]
                row_namespace, revision = self._refs[memory_id]
                if row["namespace"] != row_namespace:
                    raise ValueError
                selected.append({"id": memory_id, "namespace": row_namespace, "revision": revision})
            delivery = [
                dict(row, revision=self._refs[row["id"]][1]) for row in admission["rows"]
            ]
            return ProjectedSelection(envelope, selected, delivery, admission["clipped"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ProjectionUnavailable("passive authority selected an unverifiable row") from None

    def select_recent(self, *, namespace: str, limit: int, include_global: bool):
        """Run the ordinary recent selector against this authority snapshot."""
        from storelib.inject import inject_recent_floor
        from storelib.recall import recent_memory

        if namespace not in self._authorized_namespaces:
            raise ProjectionUnavailable("passive authority scope is unavailable")
        self._conn.commit()
        self._conn.execute("PRAGMA query_only=ON")
        capture = {}
        recent_memory(
            self._conn, namespace=namespace, limit=limit, as_json=True,
            no_bump=False, no_telemetry=True, include_global=include_global,
            global_limit=3, min_confidence=inject_recent_floor(), _recent_capture=capture,
        )
        try:
            selected = []
            for memory_id in capture["selected_ids"]:
                row_namespace, revision = self._refs[memory_id]
                selected.append({"id": memory_id, "namespace": row_namespace, "revision": revision})
            return capture["envelope"], selected
        except (KeyError, TypeError, ValueError):
            raise ProjectionUnavailable("recent selection cannot be verified") from None
