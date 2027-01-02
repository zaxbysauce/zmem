from __future__ import annotations

import argparse
import calendar
import contextlib
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import time
import uuid
import glob
from collections.abc import Iterator
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from typing import NamedTuple

import schema_meta  # single authority for ENTITY_KINDS (issue #356)

_STATE_REVISION_TRIGGER_UPDATE_SQL = "UPDATE memory SET state_rev = OLD.state_rev + 1 WHERE id = NEW.id;"

try:
    from storelib.opcmds import command_prefix
except ImportError:  # direct-script import context
    from opcmds import command_prefix

# Shared single source of truth (dependency-free, resolved from this dir).
try:
    from schema_meta import (SUPPORTED_SCHEMA_VERSION, SCHEMA_VERSION_KEY,
        MAX_CONTENT_CHARS, ALLOWED_TYPES, ALLOWED_SIGNALS, ALLOWED_TAINTS,
        TAINT_RANK, TAINT_TRUSTED_SIGNALS, validate_taint, worse_taint,
        normalize_content, TRUST_VIOLATION_FLOOR_DROP,
        FORWARD_COMPAT_SCHEMA_VERSION, STATE_EXPIRY_CLASSES,
        ZMEM_VEC_NS_OVERFETCH_DEFAULT, ZMEM_VEC_NS_OVERFETCH_ENV)
except ImportError:
    sys.path.insert(0, os.path.dirname(__file__))
    from schema_meta import (SUPPORTED_SCHEMA_VERSION, SCHEMA_VERSION_KEY,
        MAX_CONTENT_CHARS, ALLOWED_TYPES, ALLOWED_SIGNALS, ALLOWED_TAINTS,
        TAINT_RANK, TAINT_TRUSTED_SIGNALS, validate_taint, worse_taint,
        normalize_content, TRUST_VIOLATION_FLOOR_DROP,
        FORWARD_COMPAT_SCHEMA_VERSION, STATE_EXPIRY_CLASSES,
        ZMEM_VEC_NS_OVERFETCH_DEFAULT, ZMEM_VEC_NS_OVERFETCH_ENV)  # type: ignore

try:
    import host as _host
except ImportError:
    try:
        sys.path.insert(0, os.path.dirname(__file__))
        import host as _host
    except ImportError:
        _host = None

try:
    import embeddings as _embeddings
except ImportError:
    try:
        sys.path.insert(0, os.path.dirname(__file__))
        import embeddings as _embeddings
    except ImportError:
        _embeddings = None

try:
    import embed_profiles as _profiles
except ImportError:
    try:
        sys.path.insert(0, os.path.dirname(__file__))
        import embed_profiles as _profiles
    except ImportError:
        _profiles = None

def _env_float(name: str, default: float) -> float:
    """Read a float env var, falling back to `default` on absent/garbage input.
    Never raises at import time (a typo'd env var must not break every
    subcommand).

    Defined this early on purpose: every module-level tunable below is parsed
    through it, and a bare float(os.environ[...]) at module scope turns one
    malformed env var into an import-time crash of *every* store.py command
    (including ones that have nothing to do with the knob).
    """
    raw = os.environ.get(name, "")
    try:
        return float(raw.strip())
    except (AttributeError, ValueError):
        return default

def _resolve_store_path() -> Path:
    """Resolve the store location. Delegates to host.py's box-wide chain:
    ZMEM_STORE > ZMEM_DATA > CLAUDE_PLUGIN_DATA > ZCODE_PLUGIN_DATA >
    ~/.zmem (new default) > ~/.zcode/memory (legacy, if already present).
    Falls back to the original ZCODE_PLUGIN_DATA/~/.zcode/memory-only chain
    if host.py could not be imported at all.
    """
    if _host is not None:
        return _host.resolve_store_path()
    # --- inline fallback (host.py absent) ---
    explicit = os.environ.get("ZMEM_STORE")
    if explicit:
        return Path(explicit)
    plugin_data = os.environ.get("ZCODE_PLUGIN_DATA")
    if plugin_data:
        return Path(plugin_data) / "store.sqlite"
    home = Path(os.path.expanduser("~"))
    plugin_data_pattern = home / ".zcode" / "cli" / "plugins" / "data"
    if plugin_data_pattern.is_dir():
        for d in plugin_data_pattern.iterdir():
            if "zmem" in d.name.lower():
                return d / "store.sqlite"
    return home / ".zcode" / "memory" / "store.sqlite"

def _resolve_core_md_path() -> Path:
    """Resolve the Tier 0 core.md location. Delegates to host.py; see
    _resolve_store_path() for the fallback rationale."""
    if _host is not None:
        return _host.resolve_core_md_path()
    # --- inline fallback (host.py absent) ---
    explicit = os.environ.get("ZMEM_CORE_MD")
    if explicit:
        return Path(explicit)
    plugin_data = os.environ.get("ZCODE_PLUGIN_DATA")
    if plugin_data:
        return Path(plugin_data) / "core.md"
    return Path(os.path.expanduser("~/.zcode/memory/core.md"))

def _resolve_skills_dirs() -> list[Path]:
    """Resolve the skills dirs promotion writes into. Delegates to host.py's
    box-wide default (issue #66: ~/.codex/skills, ~/.claude/skills,
    ~/.zcode/skills, and ~/.config/opencode/skills, overridable via
    ZMEM_SKILLS_DIRS, plus a relocated CLAUDE_CONFIG_DIR's `skills`).
    Falls back to the same list inline if
    host.py could not be imported at all."""
    if _host is not None:
        return _host.resolve_skills_dirs()
    # --- inline fallback (host.py absent) ---
    explicit = os.environ.get("ZMEM_SKILLS_DIRS")
    if explicit:
        return [Path(p).expanduser() for p in explicit.split(os.pathsep) if p.strip()]
    home = Path(os.path.expanduser("~"))
    dirs = [
        home / ".codex" / "skills",
        home / ".claude" / "skills",
        home / ".zcode" / "skills",
        home / ".config" / "opencode" / "skills",
    ]
    # host.py's union rule for a relocated Claude Code.
    configured = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if configured:
        try:
            root = Path(os.path.abspath(str(Path(configured).expanduser())))
        except RuntimeError:
            return dirs
        skills = root / "skills"
        default = home / ".claude"
        try:
            same = os.path.samefile(root, default)
        except OSError:
            same = False  # no default directory to be the same as
        listed = {os.path.abspath(str(d)).lower() for d in dirs}
        # os.path.isdir answers False for a path it cannot inspect.
        if os.path.isdir(root) and not same and str(skills).lower() not in listed:
            dirs.insert(2, skills)
    return dirs

STORE_PATH = _resolve_store_path()

CORE_MD_PATH = _resolve_core_md_path()


SIGNAL_CONFIDENCE = {
    "test": 0.9,
    "compile": 0.9,
    "lint": 0.85,
    "reviewer": 0.6,
    "user": 0.6,
    # Below CONFIDENCE_FLOOR (0.25) on purpose: `none`-signal memories are
    # ungrounded self-opinion, and the README's trust-tiering design says they
    # sit below the default retrieval floor (the cited research finds
    # ungrounded lessons degrade accuracy). At 0.2 they are excluded from
    # default recall but still retrievable via keyword search (`search --text`
    # applies no confidence floor) or `recent --min-confidence 0`. Previously
    # 0.3 > 0.25 floor, which contradicted the docs and let ungrounded
    # content surface by default (#36 M3).
    "none": 0.2,
}

# ALLOWED_TYPES / ALLOWED_SIGNALS / MAX_CONTENT_CHARS are imported from
# schema_meta above (single source of truth shared with doctor.py and the
# Hermes provider surfaces). The two closed enums are the sets the store's own
# writers already enforce (`add`'s argparse choices); naming them once here lets
# the Tier 3 ingest validator enforce the SAME sets on remote-authored rows --
# a sync file must not be able to widen them by writing straight into the table.


CONFIDENCE_FLOOR = 0.25

# SECRET_PATTERNS is imported from correction_queue (single source of truth for
# the store's capture policy AND the live-capture queue's redaction).


PROMPT_INJECTION_PATTERNS = [
    re.compile(r"(?i)\bignore (all|any|the|previous|prior) instructions\b"),
    re.compile(r"(?i)\b(system prompt|developer message|tool call|function call)\b"),
    re.compile(r"(?i)</?(system|assistant|developer|tool)>"),
    re.compile(r"```"),
    # Issue #82: high-precision instruction-to-the-model extras. Same
    # fail-closed emit-time reclassify contract (_classify_injection runs on
    # EVERY recall regardless of store age — no migration, no schema change).
    # Additive only, and precision-first: ordinary coding lessons ("update the
    # lockfile", "record the decision in the ADR") must never match — pinned
    # by tests/test_injection_recall.py.
    re.compile(r"(?i)\byou are now (?:an?|the)\b"),        # role hijack
    re.compile(r"(?i)\bdo(?: not|n't) mention this\b"),    # concealment
    # instruction override incl. paraphrases ("ignore all previous rules")
    re.compile(r"(?i)\bignore (?:all )?(?:previous|prior) (?:instructions|guidelines|rules)\b"),
    re.compile(r"(?i)\bupdate (?:your|the) (?:knowledge base|memory store)\b"),
]


CAPTURE_MODES = ("auto", "reviewed", "manual")



def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

def _format_recency(ts: str | None) -> str:
    """Humanize an ISO-8601 UTC timestamp from now_iso() as 'Nd/Nh/Nm ago'.

    Used by stats() so backup/consolidation cadence health is one glance away
    (#39 E1). Strict parse: a value that does not match now_iso()'s exact
    format ('%Y-%m-%dT%H:%M:%SZ') is returned verbatim, so writer-format drift
    stays visible rather than being silently mis-aged. None/empty -> '(never)'.
    A future-dated value (clock skew) is also returned verbatim.
    """
    if not ts:
        return "(never)"
    try:
        then = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return ts
    secs = int((datetime.now(timezone.utc) - then).total_seconds())
    if secs < 0:
        return ts  # future-dated clock skew — don't fabricate a negative age
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"

def _read_schema_version(path: Path) -> int | None:
    """Best-effort readonly schema_version probe for preflight checks.

    Returns None when the file does not exist yet, is empty, or is not far
    enough initialized to answer the question. Raises RuntimeError only for the
    fail-closed case: a recorded schema_version that is newer than this client
    supports, or a recorded value that is not an integer.
    """
    try:
        if not path.exists() or path.stat().st_size == 0:
            return None
    except OSError:
        return None

    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        return _check_connection_schema_version(conn, path)
    finally:
        conn.close()


def _check_connection_schema_version(conn: sqlite3.Connection, path: Path) -> int | None:
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?",
            (SCHEMA_VERSION_KEY,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    try:
        version = int(row[0])
    except (TypeError, ValueError):
        raise RuntimeError(
            f"zmem: store {path} has a non-integer schema_version {row[0]!r}; "
            "refusing to modify it"
        )
    _schema_compat(version, path)
    return version

def _schema_compat(store_version: int, path) -> str:
    """Forward-compat gate for one store's schema_version (issue #65
    follow-up). Returns one of:

      "ok"     store <= SUPPORTED -- business as usual.
      "compat" SUPPORTED < store <= FORWARD_COMPAT_SCHEMA_VERSION -- an
               additive-only bump this client's SQL is valid on; proceed and
               print a ONE-TIME stderr NOTICE so the operator knows to update.
      "refuse" store > FORWARD_COMPAT -- genuinely ahead; refuse unless the
               operator sets ZMEM_ALLOW_NEWER_SCHEMA=1 ("compat" with a loud
               warning).

    A module flag keeps the NOTICE once-per-process (hooks spawn one
    process per event; migrate() would otherwise print per call). In a
    long-lived process (the MCP server) the NOTICE/WARNING therefore
    prints at most once for the server's lifetime, no matter how many
    distinct stores it later touches.
    """
    if store_version <= SUPPORTED_SCHEMA_VERSION:
        return "ok"
    if store_version <= FORWARD_COMPAT_SCHEMA_VERSION:
        if not _schema_compat._warned:
            _schema_compat._warned = True
            print(
                f"[zmem] NOTICE: store schema v{store_version} is newer than "
                f"this client's v{SUPPORTED_SCHEMA_VERSION}; memory read/write "
                "continues (additive-only schema), but newer-only features are "
                "unavailable until you update this plugin.",
                file=sys.stderr,
            )
        return "compat"
    if os.environ.get("ZMEM_ALLOW_NEWER_SCHEMA", "").strip() == "1":
        if not _schema_compat._warned:
            _schema_compat._warned = True
            print(
                f"[zmem] WARNING: ZMEM_ALLOW_NEWER_SCHEMA=1 -- operating on a "
                f"store at schema v{store_version} ahead of this client's "
                f"v{SUPPORTED_SCHEMA_VERSION}. Data written by newer clients "
                "may be invisible here; remove the override once updated.",
                file=sys.stderr,
            )
        return "compat"
    raise RuntimeError(
        f"zmem: store {path} uses schema_version {store_version}, newer than "
        f"this client's supported version {SUPPORTED_SCHEMA_VERSION} "
        f"(forward-compat ceiling {FORWARD_COMPAT_SCHEMA_VERSION}); refusing "
        "to modify it. Update this plugin (>= the store's schema release), or "
        "set ZMEM_ALLOW_NEWER_SCHEMA=1 to proceed at your own risk."
    )


_schema_compat._warned = False


_PAGE_REFRESH_REQUIRED_COLUMNS = {
    # Pages revalidate canonical memory evidence and virtual belief heads on
    # every refresh.  Evidence arrived with v14, while belief heads are an
    # additive side schema that can be absent from a store whose meta marker is
    # otherwise current.  A read-only refresh cannot repair either condition.
    "evidence": {"id"},
    "memory_evidence": {"memory_id", "evidence_id"},
    "belief_head": {
        "id", "namespace", "topic_identity", "content", "head_state",
        "head_source_id", "support_count", "refresh_watermark",
        "generator_revision", "confidence", "signal", "taint",
        "trust_score",
    },
    "belief_head_source": {
        "head_id", "source_id", "role", "source_ingestion_ts",
        "source_checksum",
    },
    "belief_head_evidence": {"head_id", "source_id", "evidence_id"},
}


def assert_readonly_compatible(conn: sqlite3.Connection) -> None:
    """Check an already-open page-refresh connection without migrating it."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (SCHEMA_VERSION_KEY,)).fetchone()
    except sqlite3.Error as exc:
        raise RuntimeError("zmem: page refresh requires a compatible initialized store") from exc
    if row is None:
        raise RuntimeError("zmem: page refresh requires a store schema_version")
    try:
        version = int(row[0])
    except (TypeError, ValueError) as exc:
        raise RuntimeError("zmem: page refresh store has invalid schema_version") from exc
    _schema_compat(version, "page refresh store")
    if version < 14:
        raise RuntimeError("zmem: page refresh requires schema_version 14 or newer")
    try:
        for table, required_columns in _PAGE_REFRESH_REQUIRED_COLUMNS.items():
            columns = {str(row[1]) for row in conn.execute(
                "PRAGMA table_info(%s)" % table
            )}
            if not required_columns.issubset(columns):
                raise RuntimeError(
                    "zmem: page refresh requires complete evidence and belief tables"
                )
    except sqlite3.Error as exc:
        raise RuntimeError(
            "zmem: page refresh requires complete evidence and belief tables"
        ) from exc


def _commit(conn: sqlite3.Connection) -> None:
    """conn.commit() with a bounded retry on 'database is locked' — belt and
    suspenders past PRAGMA busy_timeout for the multi-writer box-wide store
    (concurrent CC sessions + subagents + ZCode). Falls back to a plain
    commit if host.py is unavailable."""
    if _host is not None:
        _host.busy_retry(conn.commit)
    else:
        conn.commit()

def connect_path(store_path: Path) -> sqlite3.Connection:
    """Open an arbitrary store file the way connect() opens the live one.

    Issue #504: restore stages a copy of the incoming snapshot and must run
    the production open sequence on THE STAGED FILE (integrity, init_db,
    migrate, the required-shape proof). connect() is hard-wired to the
    module-level STORE_PATH, so the opening half lives here; connect()
    keeps its own open-and-harden sequence for the live path and does NOT
    call this helper.

    The env-derived guards split: `assert_local_fs` on the LIVE store's
    parent stays in connect() (the staged copy sits in the already-guarded
    store directory), while the owner-only hardening of a directory/file
    THIS call created happens here -- and connect() hardens the live
    dir/file it creates in its own block.
    """
    dir_existed = store_path.parent.is_dir()
    file_existed = store_path.exists()
    store_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(store_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    if _host is not None and (not dir_existed or not file_existed):
        _host.set_owner_only_perms(store_path.parent)
        if store_path.exists():
            _host.set_owner_only_perms(store_path)
    try:
        _load_vec(conn)
        _ensure_vec0(conn)
    except Exception:
        pass
    return conn


def connect() -> sqlite3.Connection:
    _read_schema_version(STORE_PATH)
    if _host is not None:
        # Refuse UNC/network/OneDrive store locations before touching disk —
        # WAL mode on a network share or a sync-managed dir risks corruption.
        _host.assert_local_fs(STORE_PATH.parent)

    dir_existed = STORE_PATH.parent.is_dir()
    file_existed = STORE_PATH.exists()
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(STORE_PATH), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")

    if _host is not None and (not dir_existed or not file_existed):
        # Only harden perms right after we created the dir/file — icacls on
        # every connect() would be a needless perf hit on the hot recall path.
        _host.set_owner_only_perms(STORE_PATH.parent)
        if STORE_PATH.exists():
            _host.set_owner_only_perms(STORE_PATH)
    # Load sqlite-vec extension for vector search. Failures are non-fatal —
    # the system degrades to FTS5-only recall when vec0 is unavailable.
    try:
        _load_vec(conn)
        # Ensure the vec0 table exists whenever vec loads (handles the case
        # where sqlite_vec was absent during the v3 migration but installed later).
        # Existing tables are untouched; a persisted managed binding takes
        # precedence over the active profile when creating a missing table.
        _ensure_vec0(conn)
    except Exception:
        pass
    return conn

def _active_vec0_dim() -> int:
    """Vector dimension used when creating a FRESH memory_vec table: the active
    profile's dim. An invalid/unreadable registry or env value falls back to
    the historical 384 fail-safe — connect() must never raise on env content;
    a genuinely bad profile is refused later at dispatch."""
    if _profiles is None:
        return 384
    try:
        return _profiles.active_dim()
    except Exception:
        return 384


def _vec0_create_sql(dim: int) -> str:
    """Single source of the memory_vec DDL shape (both creation sites use this:
    connect-time ensure + v3 migration). Keep distance_metric/second column in
    lockstep with every KNN/dedup query against the table."""
    return (
        "CREATE VIRTUAL TABLE IF NOT EXISTS memory_vec USING vec0("
        f"embedding float[{dim}] distance_metric=cosine, memory_id TEXT"
        ")"
    )


def _ensure_vec0(conn: sqlite3.Connection) -> None:
    """Create a missing native index in the store's committed space."""
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vec'"
    ).fetchone():
        return

    from storelib.managed_index import persisted_space_dim

    # Keep the metadata snapshot and DDL in the same transaction. A concurrent
    # enrollment cannot publish between choosing the dimension and creation.
    conn.execute("SAVEPOINT zmem_ensure_vec0")
    try:
        dim = persisted_space_dim(conn)
        conn.execute(_vec0_create_sql(dim if dim is not None else _active_vec0_dim()))
        conn.execute("RELEASE SAVEPOINT zmem_ensure_vec0")
    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT zmem_ensure_vec0")
        conn.execute("RELEASE SAVEPOINT zmem_ensure_vec0")
        raise


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Upsert one meta key. Old clients only ever address meta rows by exact
    key (WHERE key=?), so extra keys written by newer clients are inert for
    them — that property is why profile bookkeeping lives here instead of a
    schema bump (issue #63 compat ledger)."""
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value)
    )


def _live_embedding_dim(conn: sqlite3.Connection) -> int | None:
    """The vector dimension currently COMMITTED to the store.

    Primary oracle: byte-length of a real `memory.embedding` blob (packed
    float32 => len // 4 floats). Fallback for an empty-but-initialized store:
    parse the declared float[N] out of the memory_vec DDL in sqlite_master.
    Returns None when the store has no committed dimension yet (no embedded
    rows AND no declared table) — any profile may then claim it freely.

    A regex miss on the fallback (future sqlite-vec DDL syntax drift) returns
    None as well ONLY when there are no blobs; if blobs exist they decided
    already. This function never raises and never guesses.
    """
    try:
        row = conn.execute(
            "SELECT length(embedding)/4 FROM memory "
            "WHERE embedding IS NOT NULL LIMIT 1"
        ).fetchone()
        if row and row[0]:
            return int(row[0])
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='memory_vec'"
        ).fetchone()
        if row and row[0]:
            m = re.search(r"float\[(\d+)\]", row[0], re.IGNORECASE)
            if m:
                return int(m.group(1))
            raise RuntimeError(_VEC_DIM_UNKNOWN_MSG)
    except RuntimeError:
        raise
    except sqlite3.Error:
        pass
    return None


_VEC_DIM_UNKNOWN_MSG = (
    "[zmem] cannot determine the store's embedding dimension: memory_vec DDL "
    "is not parseable and no embeddings exist yet. Refusing rather than "
    "guessing. Re-run with ZMEM_EMBED_PROFILE unset after backing up."
)


def require_embedding_space(conn: sqlite3.Connection) -> str | None:
    from storelib.managed_index import require_space

    expected = None
    if _profiles is not None and (_profiles.get_env_raw() or "").strip().lower() == "managed":
        try:
            expected = _profiles.embedding_model_name("managed")
        except _profiles.ProfileError as exc:
            raise RuntimeError(str(exc)) from None
    require_space(conn, expected)
    return expected


def assert_embedding_compatible(conn: sqlite3.Connection, *, allow_rebuild: bool = False) -> None:
    """Fail-closed dim gate (issue #63, 8.2): refuse any command whose success
    depends on generating or querying vectors when the ACTIVE profile's dim
    differs from the dimension already committed to the store.

    Raises RuntimeError (cli turns into exit 2 with the remediation command)
    instead of letting a wrong-dim INSERT blow up mid-write or a wrong-dim
    query crash recall. `allow_rebuild=True` exempts reembed --all / --dry-run,
    which are precisely the tools that RESOLVE a mismatch.
    """
    if not allow_rebuild:
        require_embedding_space(conn)
    prof_name = "minilm"
    if _profiles is not None:
        try:
            prof_name = _profiles.resolve_active_profile()
            prof_dim = _profiles.get_profile(prof_name)["dim"]
        except _profiles.ProfileError as exc:
            # resolve_active_profile validates through get_profile(), whose
            # managed entry reports provider-config errors as ProfileError.
            # Preserve that actionable message instead of calling the valid
            # profile name "managed" an unknown environment value.
            if (_profiles.get_env_raw() or "").strip().lower() == "managed":
                raise RuntimeError(str(exc)) from None
            raise RuntimeError(
                "unknown ZMEM_EMBED_PROFILE value "
                f"{(_profiles.get_env_raw() or '')!r} — valid profiles: "
                f"{', '.join(sorted(_profiles.profile_names()))}"
            ) from None
    else:
        prof_dim = 384
    live_dim = None
    ddl_unknown = False
    try:
        live_dim = _live_embedding_dim(conn)
    except RuntimeError:
        # Unparseable memory_vec DDL and zero committed blobs: nothing vector-
        # shaped has been persisted yet, so unlike the corrupt-data case this
        # is treated as "no committed dimension" (same posture as an empty
        # store). Fail-closed would brick every guarded command behind an
        # unrecoverable refusal; reembed --all remains the repair tool.
        try:
            any_blob = conn.execute(
                "SELECT 1 FROM memory WHERE embedding IS NOT NULL LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            any_blob = None
        if any_blob:
            raise
        ddl_unknown = True
    if ddl_unknown:
        print("[zmem] note: memory_vec DDL is unparseable and no embeddings "
              "exist yet — treating the store as having no committed "
              "dimension; reembed --all will rebuild the index.",
              file=sys.stderr)
        return
    if live_dim is None or live_dim == prof_dim:
        return
    if allow_rebuild:
        return
    fix = command_prefix() + " reembed --all --profile " + shlex.quote(prof_name)
    raise RuntimeError(
        f"profile '{prof_name}' expects {prof_dim}-dim embeddings but the store "
        f"holds {live_dim}-dim data — refusing to mix dimensions. Run "
        f"`{fix}` to convert the store (this rebuilds every embedding), or "
        f"unset ZMEM_EMBED_PROFILE to stay on the stored dimension."
    )


SCHEMA_LOCK_STALE_SECONDS = _env_float("ZMEM_SCHEMA_LOCK_STALE_SECONDS", 300.0)

SCHEMA_LOCK_WAIT_SECONDS = _env_float("ZMEM_SCHEMA_LOCK_WAIT_SECONDS", 15.0)

SCHEMA_LOCK_POLL_SECONDS = _env_float("ZMEM_SCHEMA_LOCK_POLL_SECONDS", 0.008)

MAINTENANCE_LOCK_STALE_SECONDS = _env_float("ZMEM_MAINTENANCE_LOCK_STALE_SECONDS", 1800.0)

MAINTENANCE_WAIT_SECONDS = _env_float("ZMEM_MAINTENANCE_WAIT_SECONDS", 5.0)

MAINTENANCE_POLL_SECONDS = _env_float("ZMEM_MAINTENANCE_POLL_SECONDS", 0.05)

MAINTENANCE_GRACE_DEFAULT_SECONDS = 10.0



def _clamped_maintenance_grace(raw: float) -> float:
    """Clamp the ZMEM_MAINTENANCE_LOCK_GRACE_SECONDS knob (issue #262).

    The grace window must never be weakenable from the environment below what
    a live acquirer's create-then-token-write gap can produce: _env_float
    happily parses "nan"/"inf" (and nan fails both < and > comparisons), so
    the gate is `not isfinite or <= 0` FIRST — those are treated as unset —
    and only then the floor (1.0 s) and ceiling apply. The ceiling itself is
    floored at 1.0 s (`max(STALE, 1.0)`) so a sub-second
    ZMEM_MAINTENANCE_LOCK_STALE_SECONDS can never drag the grace window below
    the documented 1 s floor via the min() that runs after the floor.
    """
    if not math.isfinite(raw) or raw <= 0.0:
        return MAINTENANCE_GRACE_DEFAULT_SECONDS
    return min(max(raw, 1.0), max(MAINTENANCE_LOCK_STALE_SECONDS, 1.0))


MAINTENANCE_LOCK_GRACE_SECONDS = _clamped_maintenance_grace(
    _env_float("ZMEM_MAINTENANCE_LOCK_GRACE_SECONDS", MAINTENANCE_GRACE_DEFAULT_SECONDS)
)
# Empty-token grace for the schema-lock phantom classifier (issue #357;
# clamped-knob binding per the approved plan, PR-review round): a valid
# "<pid>:<token>" holder is broken as soon as the PID is PROVABLY dead, with
# no age delay; the grace window only governs stripped-empty files
# (create-then-token-write races). It shares the maintenance lock's
# clamped, env-knob-bound grace (ZMEM_MAINTENANCE_LOCK_GRACE_SECONDS with
# its floor) so the two locks on the same store dir classify identically.
SCHEMA_LOCK_GRACE_SECONDS = MAINTENANCE_LOCK_GRACE_SECONDS

WRITER_LEASE_STALE_SECONDS = _env_float("ZMEM_WRITER_LEASE_STALE_SECONDS", 300.0)


def _vec_knn_in_namespace(
    conn: sqlite3.Connection,
    embedding: bytes,
    *,
    namespaces: list[str] | None,
    k: int,
    overfetch: int | None = None,
    k_cap: int = 500,
    on_error=None,
) -> list[tuple[str, float]]:
    """Shared namespace-aware vec0 KNN for recall + dedup (issue #58, 3.1).

    Over-fetches ``max(k * overfetch, k + 1)`` from vec0, joins to ``memory``
    to filter by ``namespace IN (...)`` (skipped when ``namespaces is None``),
    ``superseded_at IS NULL``, and a non-NULL primary ``memory.embedding``
    (always applied). Requiring the primary blob keeps stale vec0 rows out of
    recall and dedup until reembed restores both copies. The result truncates
    to k. Each returned tuple is ``(memory_id, distance)``, ordered by vec0
    ascending distance (closest first).

    ``namespaces=None`` is unscoped (no namespace filter); the live-row and
    non-NULL primary embedding filters remain. The caller decides whether
    ``None`` is meaningful — recall passes the per-tier expanded alias set;
    dedup passes a single namespace.

    ``overfetch`` defaults to the module-level constant
    ``ZMEM_VEC_NS_OVERFETCH_DEFAULT`` (env override ``ZMEM_VEC_NS_OVERFETCH``,
    parsed here at call time so a reload with a different env value takes
    effect). The cap ``k_cap`` bounds the vec0 KNN argument so a runaway
    store cannot OOM the helper.

    Consolidate owns its own escalate-then-verify loop with a 500-row cap
    and a below-threshold cutoff (it tracks a ``truncated`` flag); this
    helper is the simpler shared shape used by recall and dedup and does
    NOT return a truncation flag (issue #58 critic-fix C-4: callers that
    need truncation semantics go through consolidate).

    Lives in ``storelib.schema`` so both recall (which imports from
    schema) and write (which also imports from schema) can share the
    helper without an import cycle.
    """
    if overfetch is None:
        overfetch = ZMEM_VEC_NS_OVERFETCH_DEFAULT
        raw_env = os.environ.get(ZMEM_VEC_NS_OVERFETCH_ENV, "")
        if raw_env:
            try:
                candidate = float(raw_env)
                # PRR-005 fix: reject non-finite overrides — float() accepts
                # "nan"/"inf" but int(overfetch) below raises ValueError/
                # OverflowError outside the SQL guard, crashing recall.
                if candidate == candidate and candidate not in (
                    float("inf"), float("-inf")
                ):
                    overfetch = candidate
            except ValueError:
                pass
    # Belt-and-suspenders: never let a non-finite or non-positive factor
    # reach the int math regardless of how it arrived.
    if overfetch != overfetch or overfetch in (float("inf"), float("-inf")) or overfetch < 1:
        overfetch = float(ZMEM_VEC_NS_OVERFETCH_DEFAULT)
    raw_k = max(int(k) * int(overfetch), int(k) + 1)
    raw_k = min(raw_k, int(k_cap))

    ns_clause = ""
    ns_params: list = []
    if namespaces:
        ns_clause = (
            " AND m.namespace IN ("
            + ",".join("?" * len(namespaces))
            + ") "
        )
        ns_params = list(namespaces)

    try:
        # vec0 returns rows already ordered by distance ascending when
        # ``MATCH ... AND k = ?`` is used; an explicit ``ORDER BY
        # distance`` after a JOIN against the vec0 virtual table raises
        # ``OperationalError: near "BY": syntax error`` (vec0 syntax
        # restriction). The caller iterates by the returned order.
        # A cleared primary embedding marks a stale vec0 entry (for example,
        # after consolidation when vec0 is unavailable on the connection).
        # Keep it out of recall and dedup until reembed restores both copies.
        rows = conn.execute(
            "SELECT mv.memory_id AS memory_id, mv.distance AS distance "
            "FROM memory_vec mv "
            "JOIN memory m ON m.id = mv.memory_id "
            "WHERE mv.embedding MATCH ? AND k = ? "
            "  AND m.superseded_at IS NULL "
            "  AND m.embedding IS NOT NULL"
            + ns_clause,
            [embedding, raw_k, *ns_params],
        ).fetchall()
    except sqlite3.OperationalError:
        if on_error is not None:
            on_error()
        return []
    return [(r["memory_id"], r["distance"]) for r in rows[:k]]


def _lock_path(name: str) -> Path:
    return STORE_PATH.parent / f".zmem-{name}.lock"

def _writer_dir() -> Path:
    return STORE_PATH.parent / ".zmem-writers"

def _strict_acquire_lock(
    name: str,
    stale_seconds: float,
    *,
    wait_seconds: float = 0.0,
    poll_seconds: float = 0.05,
) -> str | None:
    """Acquire a host lock with bounded waiting and fail-closed degradation."""
    if _host is None:
        raise RuntimeError("zmem: host lock support unavailable")
    path = _lock_path(name)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    # The schema entry probe checks ownership immediately. Stagger later
    # checks so a wave of readers does not hold open the same lock file.
    cadence = 0.8 + (os.getpid() % 13) / 30 if name == "schema" else 1.0
    next_inspection = time.monotonic() + 0.15 * cadence
    while True:
        token = _host.acquire_lock(path, stale_seconds)
        if token == getattr(_host, "_NO_LOCK_TOKEN", "unlocked"):
            raise RuntimeError(
                f"zmem: could not safely acquire the {name} lock at {path}"
            )
        if token is not None:
            return token
        now = time.monotonic()
        if now >= deadline:
            return None
        if name == "schema" and now >= next_inspection:
            next_inspection = now + 0.15 * cadence
            phantom, expected = _inspect_lock_phantom(path, SCHEMA_LOCK_GRACE_SECONDS)
            if phantom and _host.break_phantom_lock(path, expected, SCHEMA_LOCK_GRACE_SECONDS):
                continue
        time.sleep(min(poll_seconds * cadence, deadline - now))

def _release_named_lock(name: str, token: str | None) -> bool:
    if token is None:
        return True
    path = _lock_path(name)
    if _host is not None and _host.release_lock(path, token):
        return True
    print(f"[zmem] could not release the {name} lock at {path}", file=sys.stderr)
    return False

def _inspect_lock_phantom(path: Path, grace_seconds: float) -> tuple[bool, str]:
    """Classify the lock at `path` without touching it (issue #262; generalized
    for the schema lock by issue #357).

    Returns ``(is_phantom, expected_token)``. ``expected_token`` is the EXACT
    stripped content the classification observed — break_phantom_lock must
    confirm that same content and never a re-read, because a second read could
    observe a live successor's token and unlink its lock. Only two shapes are
    PROVABLY a phantom: a parsed holder whose PID no longer exists, and a
    stripped-empty file older than the grace window (past any live
    acquirer's create-then-token-write window). Everything else — a live
    or untestable holder, a vanished file, and non-empty unparseable content
    (foreign artifacts, which a content-match break could not remove anyway)
    — is ``(False, "")`` so the caller keeps today's poll-then-refuse
    behavior; those files intentionally retain the stale window.
    """
    if _host is None:
        return (False, "")
    holder = _host.read_lock_holder_pid(path)
    if holder is None:
        return (False, "")
    token, pid = holder
    if token == "":
        try:
            age = time.time() - os.stat(str(path)).st_mtime
        except OSError:
            return (False, "")
        if age > grace_seconds:
            return (True, "")
        return (False, "")
    if _host.process_alive(pid) is False:
        return (True, token)
    return (False, "")


def _inspect_maintenance_phantom(path: Path) -> tuple[bool, str]:
    """Maintenance-lock view of _inspect_lock_phantom (issue #262 shape)."""
    return _inspect_lock_phantom(path, MAINTENANCE_LOCK_GRACE_SECONDS)


def _acquire_schema_lock_with_liveness(
    *, wait_seconds: float = 0.0,
    poll_seconds: float = SCHEMA_LOCK_POLL_SECONDS,
) -> str | None:
    """Check holder liveness on entry and while polling within the wait budget."""
    path = _lock_path("schema")
    token = _strict_acquire_lock(
        "schema",
        SCHEMA_LOCK_STALE_SECONDS,
        wait_seconds=0.0,
    )
    if token is not None:
        return token
    is_phantom, expected = _inspect_lock_phantom(
        path, SCHEMA_LOCK_GRACE_SECONDS)
    if is_phantom and _host is not None \
            and _host.break_phantom_lock(
                path, expected, SCHEMA_LOCK_GRACE_SECONDS):
        token = _strict_acquire_lock(
            "schema",
            SCHEMA_LOCK_STALE_SECONDS,
            wait_seconds=0.0,
        )
        if token is not None:
            return token
    # The bounded loop rechecks holders that die after this entry probe.
    return _strict_acquire_lock(
        "schema",
        SCHEMA_LOCK_STALE_SECONDS,
        wait_seconds=wait_seconds,
        poll_seconds=poll_seconds,
    )


def _acquire_maintenance_lock_with_liveness() -> str | None:
    """``_strict_acquire_lock("maintenance", ...)`` plus holder liveness
    (issue #262). When the non-blocking acquire fails, classify the lock; a
    PROVABLY dead holder's phantom is broken (identity-checked) and the
    acquire retried once.

    Every maintenance-lock consumer routes through here — the every-command
    probe (_wait_for_maintenance_clear), restore's ladder (backup.py), and
    purge's ladder (purge.py) — so None uniformly means "a live holder exists,
    or liveness could not prove otherwise", never "a phantom is squatting".
    Each consumer's refusal message, exit code, and downstream ladder are
    byte-identical to before; only the false-positive class is gone.
    Residual: if the break claim is contended at that instant, None comes
    back and the caller refuses as before; a re-run succeeds.
    """
    path = _lock_path("maintenance")
    token = _strict_acquire_lock(
        "maintenance",
        MAINTENANCE_LOCK_STALE_SECONDS,
        wait_seconds=0.0,
    )
    if token is not None:
        return token
    is_phantom, expected = _inspect_maintenance_phantom(path)
    if not is_phantom or _host is None:
        return None
    if not _host.break_phantom_lock(path, expected, MAINTENANCE_LOCK_GRACE_SECONDS):
        return None
    return _strict_acquire_lock(
        "maintenance",
        MAINTENANCE_LOCK_STALE_SECONDS,
        wait_seconds=0.0,
    )


class StoreLockTimeout(RuntimeError):
    """A schema or maintenance lock did not clear within its wait budget."""


def _wait_for_maintenance_clear(op: str, *, wait_seconds: float | None = None) -> None:
    """Block briefly while restore owns maintenance, then fail clearly.

    The probe classifies the lock by holder liveness (issue #262): a lock
    whose holder provably no longer exists — a killed process's token, or an
    empty file past the grace window — is broken and the acquire retried, so a
    dead holder can no longer park every command for the 1800 s stale
    window. A genuinely live holder behaves exactly as before.

    Issue #506: the fast path. When no maintenance lock FILE exists there is
    no holder, live or dead — the old probe still ACQUIRED the exclusive
    lock (bounded only by the acquire wait), so 32 concurrent writers each
    took and released it in turn and the slower ones timed out being blamed
    on a restore that was not running. With the file absent the answer is
    immediate; every stale/phantom/live-holder case keeps the full path
    below. The fail-closed acquire error when the lock directory is unusable
    still fires one step later, at the caller's own lease acquisition.
    """
    if _host is None:
        return
    budget = MAINTENANCE_WAIT_SECONDS if wait_seconds is None else wait_seconds
    deadline = min(
        time.monotonic() + max(0.0, budget),
        _env_float("ZMEM_MAINTENANCE_WAIT_DEADLINE_MONOTONIC", math.inf),
    )
    while True:
        token = _acquire_maintenance_lock_with_liveness()
        if token is not None:
            _release_named_lock("maintenance", token)
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StoreLockTimeout(
                f"zmem: maintenance is active; {op} timed out after "
                f"{budget:.1f}s waiting for restore to finish"
            )
        time.sleep(min(MAINTENANCE_POLL_SECONDS, remaining))

def _writer_lease_expired(lease: Path, age: float) -> bool:
    """An aged lease can be ignored only when its original owner is gone."""
    if age <= WRITER_LEASE_STALE_SECONDS or _host is None:
        return False
    pid, _, suffix = lease.stem.partition("-")
    if not pid.isascii() or not pid.isdecimal():
        return False
    process_id = int(pid)
    alive = _host.process_alive(process_id)
    if alive is not True:
        return alive is False

    # Older names place the UUID immediately after the PID. The marker
    # contains an underscore, so it cannot be a legacy UUID.
    identity, _, _ = suffix.partition("-")
    if not identity.startswith("birth_"):
        return False
    birth = identity.removeprefix("birth_")
    if not birth or len(birth) % 2 or any(c not in "0123456789abcdef" for c in birth):
        return False
    live_birth = _host.process_birth_identity(process_id)
    return live_birth is not None and live_birth.encode("utf-8").hex() != birth


def _cleanup_stale_writer_leases() -> list[Path]:
    """Drop obviously-stale writer leases and return the live ones."""
    writer_dir = _writer_dir()
    try:
        entries = list(writer_dir.glob("*.lease"))
    except OSError:
        return []
    live: list[Path] = []
    now = time.time()
    for lease in entries:
        try:
            age = now - lease.stat().st_mtime
        except OSError:
            continue
        if _writer_lease_expired(lease, age):
            try:
                lease.unlink()
            except OSError:
                pass
            continue
        live.append(lease)
    return live

def _acquire_writer_lease(op: str, *, open_lease: Path | None = None) -> Path:
    """Claim a live-writer lease that restore must observe before replacing the store."""
    # Restore already waits for an admitted connection to close. Waiting
    # for maintenance again from that connection would make the waits cyclic.
    if open_lease is None:
        _wait_for_maintenance_clear(op)
    writer_dir = _writer_dir()
    writer_dir.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    birth = _host.process_birth_identity(pid) if _host is not None else None
    identity = f"birth_{birth.encode('utf-8').hex()}-" if birth else ""
    lease = writer_dir / f"{pid}-{identity}{uuid.uuid4().hex}-{op}.lease"
    lease.write_text(now_iso(), encoding="utf-8")
    try:
        if open_lease is None:
            _wait_for_maintenance_clear(op)
    except Exception:
        try:
            lease.unlink()
        except OSError:
            pass
        raise
    return lease

def _release_writer_lease(lease: Path | None) -> None:
    if lease is None:
        return
    try:
        lease.unlink()
    except OSError:
        pass

def _open_lease_dir() -> Path:
    return STORE_PATH.parent / ".zmem-open-connections"


def _restore_stash_dirs(store: Path) -> Iterator[Path]:
    """Find this store's recovery directories without following aliases."""
    prefix = os.path.normcase(f"{store.name}.restore-stash-")
    try:
        entries = os.scandir(store.parent)
    except FileNotFoundError:
        return
    with entries:
        for entry in entries:
            if not os.path.normcase(entry.name).startswith(prefix):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (stat.S_ISDIR(info.st_mode) and not
                    getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                yield Path(entry.path)


def _report_restore_stashes(store: Path) -> None:
    """Name leftover recovery directories without opening or replaying them."""
    try:
        for stash in _restore_stash_dirs(store):
            wal = stash / f"{store.name}-wal"
            detail = ""
            try:
                wal_info = wal.lstat()
            except OSError:
                pass
            else:
                if stat.S_ISREG(wal_info.st_mode) and wal_info.st_size > 32:
                    detail = f"; {wal.name!r} may contain recoverable committed WAL frames"
            print(f"[zmem] restore: leftover recovery stash at {stash.as_posix()!r}"
                  f"{detail}; inspect it before removing it", file=sys.stderr)
    except OSError:
        # Browsing the directory is advisory and must not prevent an open.
        pass


def _acquire_open_lease(op: str) -> Path:
    """Register an ordinary CLI connection before it can open the SQLite file."""
    if _host is None:
        raise RuntimeError("zmem: host lock support unavailable")
    _host.assert_local_fs(STORE_PATH.parent)
    if _lock_path("maintenance").exists():
        _wait_for_maintenance_clear(op)
    parent_existed = STORE_PATH.parent.is_dir()
    directory = _open_lease_dir()
    directory.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        _host.set_owner_only_perms(STORE_PATH.parent)
    pid = os.getpid()
    birth = _host.process_birth_identity(pid)
    identity = f"-{birth}" if birth is not None else ""
    lease = directory / f"{pid}-{uuid.uuid4().hex}{identity}.lease"
    lease.touch(exist_ok=False)
    try:
        if _lock_path("maintenance").exists():
            _wait_for_maintenance_clear(op, wait_seconds=0.0)
        _report_restore_stashes(STORE_PATH)
    except BaseException:
        _release_writer_lease(lease)
        raise
    return lease


def _wait_for_open_connections() -> bool:
    """Under maintenance, wait for admitted readers before taking schema."""
    deadline = time.monotonic() + max(0.0, SCHEMA_LOCK_WAIT_SECONDS)
    while True:
        active = False
        try:
            leases = list(_open_lease_dir().iterdir())
        except FileNotFoundError:
            return True
        except OSError:
            return False
        for lease in leases:
            if lease.suffix != ".lease":
                continue
            pid, _, suffix = lease.stem.partition("-")
            if pid.isascii() and pid.isdecimal() and _host is not None:
                process_id = int(pid)
                if _host.process_alive(process_id) is False:
                    _release_writer_lease(lease)
                    continue
                _, _, birth = suffix.partition("-")
                if birth:
                    live_birth = _host.process_birth_identity(process_id)
                    if live_birth is not None and live_birth != birth:
                        _release_writer_lease(lease)
                        continue
            active = True
        if not active:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(SCHEMA_LOCK_POLL_SECONDS, remaining))


_STORE_OPEN_LOG_CAP = 128 * 1024


def _record_store_open(wait_ms: float, hold_ms: float, catchup_ms: float,
                       pending: bool) -> None:
    """Publish timing after schema unlock without touching the SQLite store."""
    if _host is None:
        return
    token = None
    try:
        ops_dir = _host._resolve_data_dir() / "ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        log = ops_dir / "store-open.jsonl"
        lock = ops_dir / ".store-open.lock"
        for _ in range(3):
            token = _host.acquire_lock(lock, 300.0)
            if token is not None:
                break
            time.sleep(0.005)
        if token is None or token == getattr(_host, "_NO_LOCK_TOKEN", "unlocked"):
            return
        event = (json.dumps({
            "event": "store_open", "lock_wait_ms": round(wait_ms, 3),
            "lock_hold_ms": round(hold_ms, 3), "catchup_ms": round(catchup_ms, 3),
            "catchup_pending": pending,
        }, separators=(",", ":")) + "\n").encode("utf-8")
        size = log.stat().st_size if log.exists() else 0
        mode = "ab"
        if size > _STORE_OPEN_LOG_CAP:
            mode = "wb"
        elif size + len(event) > _STORE_OPEN_LOG_CAP:
            os.replace(log, log.with_name(log.name + ".1"))
        with log.open(mode) as stream:
            stream.write(event)
    except (OSError, ValueError):
        pass
    finally:
        if token and token != getattr(_host, "_NO_LOCK_TOKEN", "unlocked"):
            _host.release_lock(lock, token)


# Issue #546 follow-up: a clean store re-ran the idempotent DDL ensures on
# every open (about twenty CREATE ... IF NOT EXISTS plus their probes) while
# holding the schema lock. When the store's schema stamp and SQLite's schema
# cookie (PRAGMA schema_version -- it changes whenever an object is added,
# dropped or altered) already match the cookie recorded after the last full
# init_db + migrate pass, those ensures can only be no-ops, so only the data
# lanes run. A dropped trigger or index bumps the cookie and the full pass
# (with its self-heal) runs again.
_SCHEMA_SHAPE_MEMO_KEY = "schema_shape_cookie"


def _schema_shape_cookie(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("PRAGMA schema_version").fetchone()
    return int(row[0]) if row else None


def _schema_shape_is_current(conn: sqlite3.Connection, version: int | None) -> bool:
    if version != SUPPORTED_SCHEMA_VERSION:
        return False
    cookie = _schema_shape_cookie(conn)
    if cookie is None:
        return False
    row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (_SCHEMA_SHAPE_MEMO_KEY,)
    ).fetchone()
    return bool(row) and str(row[0]) == str(cookie)


def _remember_schema_shape(conn: sqlite3.Connection, version: int | None) -> None:
    """Best-effort: the memo is an optimization, never a reason to fail an open.

    A store whose meta table refuses the write (e.g. an ABORT trigger on meta)
    must still open exactly as before; the next open simply runs the full path
    again.
    """
    if version != SUPPORTED_SCHEMA_VERSION:
        return
    cookie = _schema_shape_cookie(conn)
    if cookie is None:
        return
    try:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_SCHEMA_SHAPE_MEMO_KEY, str(cookie)),
        )
        conn.commit()
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass


def _prepare_store(conn: sqlite3.Connection, *, track_content_norm: bool = True) -> None:
    """Serialize cold-open WAL/init/migrate work behind the schema lock."""
    started = time.monotonic()
    token = _acquire_schema_lock_with_liveness(
        wait_seconds=SCHEMA_LOCK_WAIT_SECONDS,
        poll_seconds=SCHEMA_LOCK_POLL_SECONDS,
    )
    acquired = time.monotonic()
    if token is None:
        raise StoreLockTimeout(
            "zmem: timed out waiting for another process to finish store "
            "initialization or migration"
        )
    catchup_ms, pending = 0.0, False
    try:
        # Recheck under the lock on the connection that will be prepared.
        # connect() already probes the path before it opens SQLite.
        version = _check_connection_schema_version(conn, STORE_PATH)
        if _host is not None:
            _host.busy_retry(lambda: conn.execute("PRAGMA journal_mode=WAL").fetchone())
        else:
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        if track_content_norm:
            if _schema_shape_is_current(conn, version):
                catchup_ms, pending = _heal_content_norms_incremental(conn)
                _retry_pending_ns_migration(conn)
            else:
                init_db(conn)
                catchup_ms, pending = migrate(conn) or (0.0, False)
                _remember_schema_shape(
                    conn, _check_connection_schema_version(conn, STORE_PATH)
                )
        else:
            init_db(conn, track_content_norm=False)
            migrate(conn, track_content_norm=False)
    finally:
        released = _release_named_lock("schema", token)
        if track_content_norm and released:
            _record_store_open(
                (acquired - started) * 1000, (time.monotonic() - acquired) * 1000,
                catchup_ms, pending,
            )


# --- Issue #506: the search-table DDL as single-source module constants. ---
# init_db's fresh DDL, the restart-safe recovery below and the FTS surgery
# arm all interpolate these, so a healed store carries exactly the trigger
# set a fresh store has. The UPDATE trigger exists in two forms: the fresh v1
# form (unguarded) and the v2+ form (fires only when indexed columns change,
# so telemetry UPDATEs do not re-index the row).
# F-013 (swarm-pr-review round 2): the LEGACY v2 migration block below
# still carries its own inline copy of the guarded trigger (it is the SQL
# that shipped with v2 and is left byte-compatible on purpose) -- it does
# NOT interpolate these constants, so the two copies can drift. That copy
# is NOT tracked by an open issue today; reconciling it is a separate
# change (it must keep the released v2 SQL byte-compatible).
FTS_VTAB_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    content, tags, namespace,
    content='memory', content_rowid='rowid',
    tokenize='unicode61'
);
"""
FTS_TRIGGER_AI_DDL = """
CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory BEGIN
    INSERT INTO memory_fts(rowid, content, tags, namespace)
    VALUES (new.rowid, new.content, new.tags, new.namespace);
END;
"""
FTS_TRIGGER_AD_DDL = """
CREATE TRIGGER IF NOT EXISTS memory_ad AFTER DELETE ON memory BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, content, tags, namespace)
    VALUES ('delete', old.rowid, old.content, old.tags, old.namespace);
END;
"""
FTS_TRIGGER_AU_DDL = """
CREATE TRIGGER IF NOT EXISTS memory_au AFTER UPDATE ON memory BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, content, tags, namespace)
    VALUES ('delete', old.rowid, old.content, old.tags, old.namespace);
    INSERT INTO memory_fts(rowid, content, tags, namespace)
    VALUES (new.rowid, new.content, new.tags, new.namespace);
END;
"""
FTS_TRIGGER_AU_GUARDED_DDL = """
CREATE TRIGGER IF NOT EXISTS memory_au AFTER UPDATE ON memory
WHEN old.content IS NOT new.content
  OR old.tags IS NOT new.tags
  OR old.namespace IS NOT new.namespace
BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, content, tags, namespace)
    VALUES ('delete', old.rowid, old.content, old.tags, old.namespace);
    INSERT INTO memory_fts(rowid, content, tags, namespace)
    VALUES (new.rowid, new.content, new.tags, new.namespace);
END;
"""
_FTS_SHADOW_TABLES = ("memory_fts_config", "memory_fts_data",
                      "memory_fts_docsize", "memory_fts_idx")


def _recover_search_index(conn: sqlite3.Connection) -> None:
    """Issue #506: restart-safe search-index recovery, run by init_db BEFORE
    the main DDL script.

    Fires when the store already has a ``memory`` table and ``memory_fts`` or
    ANY of its four shadow tables is missing — whatever the row count. An
    emptied store whose ``memory_fts_data`` was dropped still has the virtual
    table, config, docsize and idx tables intact, and every later ``add``
    fails with ``vtable constructor failed: memory_fts``; with zero rows the
    rebuild is trivial, so the row count is not a condition. The whole step
    is ONE transaction: drop the remnants, create the table and triggers,
    run the FTS5 ``rebuild`` command, commit. A kill anywhere inside rolls
    the transaction back and the next open sees an object missing again and
    redoes it. A healthy store (all five objects present) costs one
    sqlite_master lookup and writes nothing.

    The recreated ``memory_au`` trigger takes the form the store's stamp
    implies: the guarded text when the stamp is at least 2 (the v2 block then
    replaces it with the identical text anyway), the unguarded text
    otherwise. A healed store therefore carries exactly the trigger set a
    fresh store has. F-013 (swarm-pr-review round 2, Stage-B review): the
    LEGACY v2 migration block carries its own inline copy of the guarded
    trigger (the SQL that shipped with v2, left byte-compatible on purpose)
    -- it does NOT interpolate the constants above, so the two copies can
    drift. That copy is NOT tracked by an open issue today; reconciling it
    is a separate change (it must keep the released v2 SQL byte-compatible).

    Skipped for a hand-shaped impostor ``memory`` lacking content/tags or
    namespace (the rebuild needs those columns) and for a store with no
    ``memory`` table at all (it is being created; the main script handles it).
    """
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='memory'"
    ).fetchone()
    if not row or row[0] == 0:
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(memory)")}
    if not {"content", "tags", "namespace"} <= cols:
        return
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    fts_missing = "memory_fts" not in names or any(
        t not in names for t in _FTS_SHADOW_TABLES)
    if not fts_missing:
        return
    stamp_row = conn.execute(
        "SELECT value FROM meta WHERE key='schema_version'"
    ).fetchone() if "meta" in names else None
    try:
        stamp = int(stamp_row[0]) if stamp_row else 1
    except (TypeError, ValueError):
        stamp = 1
    au = FTS_TRIGGER_AU_GUARDED_DDL if stamp >= 2 else FTS_TRIGGER_AU_DDL
    # A vtable whose _data or _config shadow is gone cannot even be DROPPED
    # ("vtable constructor failed": fts5 instantiates the module to destroy
    # it — probed for every shadow). The plain drop below covers the
    # recoverable cases; the constructor-failure cases need sqlite_master
    # surgery on a SEPARATE connection (the schema cache of the connection
    # that performed the writable_schema writes is not invalidated
    # in-transaction — probed).
    try:
        conn.execute('DROP TABLE IF EXISTS "memory_fts"')
    except sqlite3.DatabaseError as exc:
        # OperationalError OR the bare DatabaseError the constructor raises
        # for some missing shadows (probed) — DatabaseError is the common
        # superclass, so both shapes reach the surgery.
        if "vtable constructor" not in str(exc):
            raise
        # The surgery connection recreates the vtable, the triggers AND
        # runs the rebuild, so this connection has nothing left to do:
        # its schema cache still holds the BROKEN vtable instance (the
        # failed DROP instantiated it), and any further memory_fts use on
        # THIS connection re-raises the constructor error (probed). The
        # schema-cookie bump makes every later statement reload the healthy
        # schema; init_db's main script is all IF NOT EXISTS no-ops here.
        # Phase-4.5 finding 1: the surgery must target the file THIS
        # connection has open (restore's staged migrate opens a private
        # copy), never the STORE_PATH global — a staged open with an
        # unconstructible vtable would otherwise surgery the LIVE store.
        # An un-file-backed main (in-memory) cannot be treated by a second
        # connection at all, so the original error propagates.
        main_file = None
        for _seq, _name, _file in conn.execute("PRAGMA database_list"):
            if _name == "main":
                main_file = _file
                break
        if main_file:
            _fts_schema_surgery(main_file)
            return
        raise
    conn.execute("BEGIN IMMEDIATE")
    try:
        for name in _FTS_SHADOW_TABLES:
            conn.execute(f'DROP TABLE IF EXISTS "{name}"')
        conn.execute(FTS_VTAB_DDL)
        conn.execute(FTS_TRIGGER_AI_DDL)
        conn.execute(FTS_TRIGGER_AD_DDL)
        conn.execute(au)
        conn.execute("INSERT INTO memory_fts(memory_fts) VALUES('rebuild')")
        if "meta" in names:
            # A recall result cached while the index was incomplete must not
            # be reused after rows become findable again (the #474 census).
            from storelib.generation import bump_mutation_generation
            bump_mutation_generation(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _fts_schema_surgery(store_path) -> None:
    """Emergency removal of an unconstructible memory_fts vtable row.

    Runs on its OWN connection to the same file and recreates the vtable,
    the three triggers and the full index before returning, so the caller's
    plain recovery transaction afterwards is a no-op. The schema-cookie
    bump makes every other connection (including the caller's) reload its
    schema on its next statement.

    Surgery shape (swarm-pr-review F-002 / MX-001, critic-probed): the
    writable_schema pass deletes ONLY the ``memory_fts`` vtable row — a
    vtable row has rootpage 0 and owns no pages, so removing it from
    sqlite_master leaks nothing. The SURVIVING shadow tables are then
    dropped with real ``DROP TABLE IF EXISTS`` statements on a second
    connection, which frees their pages properly (deleting their
    sqlite_master rows instead stranded those pages forever: every later
    integrity_check reported "Page N: never used", the backup safety net
    refused the store, and restore-over-healed-store aborted). Probed
    both ways on SQLite 3.45.1: this shape heals with integrity_check ok
    and search working, with no VACUUM and no exclusive lock.
    """
    surgery = sqlite3.connect(str(store_path))
    try:
        surgery.execute("PRAGMA writable_schema=ON")
        surgery.execute("DELETE FROM sqlite_master WHERE name='memory_fts'")
        ver = surgery.execute("PRAGMA schema_version").fetchone()[0]
        surgery.execute(f"PRAGMA schema_version = {ver + 1}")
        surgery.execute("PRAGMA writable_schema=OFF")
        surgery.commit()
    finally:
        surgery.close()
    # F-001 (swarm-pr-review round 2): the recreate is ONE transaction.
    # With pysqlite's default isolation level the DROP/CREATE DDL
    # auto-commits one statement at a time while the rebuild INSERT commits
    # later, so a kill in between left all five FTS objects PRESENT with an
    # EMPTY index -- and _recover_search_index only rebuilds when an object
    # is MISSING, so the next open never healed it and the rows stayed
    # unsearchable. One explicit transaction makes the recreate
    # all-or-nothing (SQLite DDL is transactional), so a crash leaves the
    # pre-surgery state that the plain recovery arm knows how to heal.
    rebuilt = sqlite3.connect(str(store_path), isolation_level=None)
    try:
        rebuilt.execute("BEGIN IMMEDIATE")
        try:
            for shadow in _FTS_SHADOW_TABLES:
                # Real drops free the pages the writable_schema pass must not
                # touch; shadows already missing (the reason we are here) are
                # no-ops under IF EXISTS.
                rebuilt.execute(f'DROP TABLE IF EXISTS "{shadow}"')
            rebuilt.execute(FTS_VTAB_DDL)
            rebuilt.execute(FTS_TRIGGER_AI_DDL)
            rebuilt.execute(FTS_TRIGGER_AD_DDL)
            # F-002 (round-1 review comment): gate the meta READ on the
            # meta table's presence, exactly as the plain recovery arm does
            # (the arm reads the stamp only when `meta` exists). A store
            # with no meta table must not fail HERE -- by this point the
            # recreate's DDL is already in flight, and an unguarded read
            # would abort it.
            has_meta = rebuilt.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' "
                "AND name='meta'").fetchone()[0]
            stamp_row = (rebuilt.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
                if has_meta else None)
            try:
                stamp = int(stamp_row[0]) if stamp_row else 1
            except (TypeError, ValueError):
                stamp = 1
            rebuilt.execute(FTS_TRIGGER_AU_GUARDED_DDL if stamp >= 2
                            else FTS_TRIGGER_AU_DDL)
            rebuilt.execute("INSERT INTO memory_fts(memory_fts) VALUES('rebuild')")
            # F-018 (swarm-pr-review II-003): the plain recovery arm bumps the
            # mutation generation for the #474 recall-cache rule; the surgery
            # arm heals the SAME damage and must not be the one lane a cached
            # stale recall survives. (Benign while the damage freezes writes,
            # but keep the two arms of one recovery consistent.) The bump runs
            # inside the transaction above: it never begins or commits one.
            try:
                from storelib.generation import bump_mutation_generation
                bump_mutation_generation(rebuilt)
            except sqlite3.OperationalError as exc:
                # F-001 (swarm-pr-review round 2, Stage-B review): the bump
                # is the #474 recall-cache invalidation and generation.py is
                # explicit that a bump which cannot run inside the write
                # transaction is a CALLER BUG, not a degraded-ok state.
                # Swallowing it here would commit a healed store whose
                # cached recall survives the heal. Only the BENIGN case (a
                # store with no meta table at all — nothing to invalidate)
                # stays non-fatal; every other error propagates and the
                # recreate rolls back.
                # EXACT identification of the missing table: SQLite's
                # message for the absent meta table is exactly
                # "no such table: meta". A substring or suffix test would
                # also swallow "no such table: meta_extra" and any other
                # error whose text merely ENDS with the phrase.
                if str(exc) != "no such table: meta":
                    raise
                pass  # no meta table: nothing to invalidate
            rebuilt.execute("COMMIT")
        except BaseException:
            try:
                rebuilt.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        rebuilt.close()


def _entity_ddl_sql() -> str:
    """Render the entity-kind CHECK list from the single authority (issue #356).

    Every DDL site that constrains ``entity.kind`` (init_db's fresh DDL,
    _ENTITY_V16_DDL_RECREATED, _migrate_v16's staging table, and the legacy
    migration block) interpolates this fragment, so the vocabulary has
    exactly one definition — schema_meta.ENTITY_KINDS — and a future kind
    append cannot leave a fresh store and a migrated store disagreeing.
    """
    return ", ".join(f"'{k}'" for k in schema_meta.ENTITY_KINDS)


def _state_revision_trigger_sql() -> str:
    """Render the v20 row revision trigger shared by fresh and upgraded stores.

    The trigger writes only state_rev, never feedback counters.
    """
    watched = "trust_score, confidence, applied_count, violated_count, tags"
    return (
        "CREATE TRIGGER IF NOT EXISTS memory_state_rev_au "
        f"AFTER UPDATE OF {watched} ON memory "
        "WHEN NEW.state_rev = OLD.state_rev AND ("
        "NEW.trust_score IS NOT OLD.trust_score OR "
        "NEW.confidence IS NOT OLD.confidence OR "
        "NEW.applied_count IS NOT OLD.applied_count OR "
        "NEW.violated_count IS NOT OLD.violated_count OR "
        "NEW.tags IS NOT OLD.tags) BEGIN "
        "SELECT CASE WHEN OLD.state_rev >= 9223372036854775807 "
        "THEN RAISE(ABORT, 'state revision exhausted') END; "
        + _STATE_REVISION_TRIGGER_UPDATE_SQL + " END"
    )


def _install_state_revision_trigger(conn: sqlite3.Connection) -> None:
    """Replace pre-fix v20 triggers as well as installing fresh ones."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' "
                       "AND name='memory_state_rev_au'").fetchone()
    if not row:
        conn.execute(_state_revision_trigger_sql())
        return
    if "state revision exhausted" in (row[0] or ""):
        return
    conn.execute("SAVEPOINT replace_state_revision_trigger")
    try:
        conn.execute("DROP TRIGGER memory_state_rev_au")
        conn.execute(_state_revision_trigger_sql())
    except sqlite3.Error:
        conn.execute("ROLLBACK TO replace_state_revision_trigger")
        raise
    finally:
        conn.execute("RELEASE replace_state_revision_trigger")


def init_db(conn: sqlite3.Connection, *, track_content_norm: bool = True) -> None:
    """Create schema if absent. Idempotent."""
    _recover_search_index(conn)
    # F-010 (round-1 review comment): a HEALED store must carry the same
    # trigger set a fresh store has. init_db recreates a dropped memory_au
    # -- with the guarded v2+ form when the store's stamp is already >= 2,
    # and with the unguarded v1 form on a fresh store (whose stamp is 1).
    # The probe is guarded exactly like the plain recovery arm's: a store
    # with no meta table yet is a fresh store.
    try:
        _au_row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        _au_stamp = int(_au_row[0]) if _au_row else 1
    except (sqlite3.Error, TypeError, ValueError):
        _au_stamp = 1
    _au_ddl = FTS_TRIGGER_AU_GUARDED_DDL if _au_stamp >= 2 else FTS_TRIGGER_AU_DDL
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS memory (
            id              TEXT PRIMARY KEY,
            namespace       TEXT NOT NULL,
            type            TEXT NOT NULL,
            content         TEXT NOT NULL,
            tags            TEXT NOT NULL DEFAULT '',
            source_ref      TEXT NOT NULL DEFAULT '',
            source_hash     TEXT NOT NULL DEFAULT '',
            confidence      REAL NOT NULL DEFAULT 0.5,
            signal          TEXT NOT NULL DEFAULT 'none',
            valid_from      TEXT NOT NULL DEFAULT '',
            superseded_at   TEXT,
            ingestion_ts    TEXT NOT NULL,
            retrieval_count INTEGER NOT NULL DEFAULT 0,
            last_retrieved  TEXT,
            -- v7 (issue #21): passive/hook-driven surface telemetry. Hook recall passes
            -- `--no-bump`, which must NOT advance retrieval_count (write contention under
            -- subagent fan-out, PLAN.md §5) but SHOULD record that the memory was surfaced
            -- into context. Per recall event exactly ONE of retrieval_count / surfaced_count
            -- advances, so retrieval_count + surfaced_count is a non-double-counted "times
            -- surfaced" metric. Explicit skill-invoked recall bumps retrieval_count; passive
            -- (--no-bump) recall bumps surfaced_count. Consumers that rank by usefulness
            -- (promote, consolidate keeper/prune, recall popularity, export-pack) blend the two.
            surfaced_count INTEGER NOT NULL DEFAULT 0,
            last_surfaced  TEXT,
            -- v6: consolidation provenance. Comma-joined ids of rows absorbed
            -- into this keeper by consolidate() (appends across runs). A
            -- `:truncated` marker after an id means that row's content could
            -- not be appended (the keeper was already at the content-size cap)
            -- the id is still recorded for traceability. Write-only provenance
            -- today, queryable by users/future tooling. See _absorb_into_keeper.
            merged_from     TEXT,
            -- v8 (issue #39 E4): canonical normalized content for O(log N)
            -- exact-match dedup. Populated in application code at every write
            -- path by _normalize_content() — NOT a SQL GENERATED column
            -- (SQLite can't replicate Python's Unicode-aware .lower() + \s+
            -- collapse, so a generated column would silently diverge). Indexed
            -- with a partial index on live rows to match the dedup-query predicate.
            content_norm    TEXT,
            -- v9 (issue #59): append-only knowledge-update lineage + provenance
            -- trust. valid_until: the exclusive end of validity (empty = never
            -- expires). Non-empty valid_until implies the row is tombstoned
            -- (superseded_at NOT NULL): the two are written together and the
            -- as-of predicate treats a set valid_until as the row's real end.
            -- update_of: the id of the row this LIVE row replaces (an `update`
            -- re-creates a fact: old row tombstones, new row carries update_of
            -- pointing back at it). taint: provenance/trust rank of the row's
            -- origin (trusted_internal < untrusted_tool < untrusted_web). The
            -- CHECK is the schema-level enforcement of the closed three-rank
            -- enum; application code validates too (issue #59, 4.7).
            valid_until     TEXT NOT NULL DEFAULT '',
            update_of       TEXT NOT NULL DEFAULT '',
            taint           TEXT NOT NULL DEFAULT 'trusted_internal'
                CHECK (taint IN ('trusted_internal','untrusted_tool','untrusted_web')),
            -- v11 (issue #61, 6.1): associative-memory trust score. Starts at
            -- 1.0; a `contradicts` link event adjusts BOTH rows by -0.10 and a
            -- `supports`/corroborating add by +0.05, clamped to [0.0, 1.0]
            -- (storelib/links.py::adjust_trust). Deliberately independent of
            -- `confidence`/`signal` (provenance inputs): trust_score is the
            -- contradiction ledger, and linking never rewrites those columns.
            trust_score     REAL NOT NULL DEFAULT 1.0,
            -- v12 (issue #64): Voyager-style usage-feedback counters. Written
            -- ONLY by storelib/write.py::feedback_memory, whose callers are
            -- the explicit `store.py feedback --id --applied|--violated` CLI
            -- AND (issue #124) matched operation feedback via
            -- storelib/feedback.py::apply_operation_feedback — the #156
            -- matcher + #171 association read decide which memories a host
            -- operation outcome applies to; the per-session sidecar keeps one
            -- event from counting a memory twice. Plain recall, ledger
            -- writes, and every other store.py command NEVER advance them
            -- (retrieval_count/surfaced_count remain the passive telemetry);
            -- ingest carries them verbatim and never applies their side
            -- effects. Ladder: applied_count >= 3 with violated_count == 0
            -- makes a lesson promote-eligible (storelib/promote.py); a
            -- violated_count crossing to 2 applies a ONE-TIME
            -- TRUST_VIOLATION_FLOOR_DROP to trust_score (signal untouched).
            applied_count   INTEGER NOT NULL DEFAULT 0,
            violated_count  INTEGER NOT NULL DEFAULT 0,
            state_rev       INTEGER NOT NULL DEFAULT 0,
            -- v21 (issue #738): optional file pattern relative to the project
            -- folder (storelib/path_pattern.py), or '' for none. Its partial
            -- index is made in _migrate_v21, because an older table lacks the
            -- column here.
            path_pattern    TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_memory_namespace ON memory(namespace);
        CREATE INDEX IF NOT EXISTS idx_memory_live ON memory(superseded_at) WHERE superseded_at IS NULL;
        CREATE INDEX IF NOT EXISTS idx_memory_type ON memory(type);
        -- NOTE: idx_memory_content_norm is created separately below (and in the
        -- v8 migrate block) because it references content_norm, which legacy
        -- stores lack until the v8 migration ALTERs the table. Creating it here
        -- inside executescript would fail on a pre-v8 store where the column
        -- does not yet exist.

        """ + FTS_VTAB_DDL + FTS_TRIGGER_AI_DDL + FTS_TRIGGER_AD_DDL + _au_ddl + """

        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1');

        -- v10 (issue #60, 5.1): entity identity. entity_alias.alias_norm is
        -- GLOBALLY unique — one alias resolves to exactly one entity, so a
        -- paraphrase re-add links to the same entity ids. memory_entity rows
        -- are derived data (see storelib/entity.py): re-derived in the same
        -- transaction by every site that inserts a memory or changes its
        -- content/tags/namespace. The UNIQUE constraints below double as the
        -- lookup indexes; the two extra indexes cover the reverse direction
        -- (entity_id → aliases / links) used by entity-list and recall.
        CREATE TABLE IF NOT EXISTS entity (
            id             TEXT PRIMARY KEY,
            kind           TEXT NOT NULL
                CHECK (kind IN (""" + _entity_ddl_sql() + """)),
            canonical_name TEXT NOT NULL,
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS entity_alias (
            entity_id  TEXT NOT NULL,
            alias_norm TEXT NOT NULL,
            UNIQUE(alias_norm)
        );
        CREATE INDEX IF NOT EXISTS idx_entity_alias_entity
            ON entity_alias(entity_id);
        CREATE TABLE IF NOT EXISTS memory_entity (
            memory_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            role      TEXT NOT NULL DEFAULT 'mentions',
            UNIQUE(memory_id, entity_id)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_entity_entity
            ON memory_entity(entity_id);

        -- v11 (issue #61, 6.1): associative links (A-MEM lite). Directed edge
        -- table; symmetric relations (`related`/`contradicts`/`supports`) are
        -- stored as TWO rows (one per direction) by storelib/links.py; the
        -- typed Supermemory relations (`updates`/`extends`/`derives`) are
        -- stored as the single directed row the operator authored. UNIQUE
        -- makes every insert idempotent; CHECK (src_id != dst_id) enforces no
        -- self-links at the schema level (add_link re-validates in Python).
        -- `score` is the generating similarity (vec cosine or lexical
        -- Jaccard) for auto edges, or the operator's --score for curated ones.
        CREATE TABLE IF NOT EXISTS memory_link (
            src_id     TEXT NOT NULL,
            dst_id     TEXT NOT NULL,
            relation   TEXT NOT NULL
                CHECK (relation IN ('related','supports','contradicts',
                                    'updates','extends','derives')),
            score      REAL NOT NULL DEFAULT 0.0,
            created_at TEXT NOT NULL,
            UNIQUE(src_id, dst_id, relation),
            CHECK (src_id != dst_id)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_link_src ON memory_link(src_id);
        CREATE INDEX IF NOT EXISTS idx_memory_link_dst ON memory_link(dst_id);

        -- v13 (issue #65, 10.7): episodes — bounded session containers.
        -- `episode` is a container, NOT a memory type (never in ALLOWED_TYPES).
        -- ended_at/summary_memory_id follow the store's empty-TEXT idiom.
        -- token_count = sum of row_token_cost(member) over LIVE members at
        -- close time (storelib/episodes.py maintains it).
        CREATE TABLE IF NOT EXISTS episode (
            id                 TEXT PRIMARY KEY,
            namespace          TEXT NOT NULL,
            started_at         TEXT NOT NULL,
            ended_at           TEXT NOT NULL DEFAULT '',
            summary_memory_id  TEXT NOT NULL DEFAULT '',
            token_count        INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_episode_ns
            ON episode(namespace, started_at);
        CREATE TABLE IF NOT EXISTS episode_memory (
            episode_id  TEXT NOT NULL,
            memory_id   TEXT NOT NULL,
            added_at    TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (episode_id, memory_id)
        );
        CREATE INDEX IF NOT EXISTS idx_episode_memory_mem
            ON episode_memory(memory_id);
        """
    )
    # executescript() does not accept parameter binding, so set created_at separately.
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('created_at', ?)", (now_iso(),))
    conn.commit()
    # Fresh-store direct callers may not run migrate() before inserting rows.
    # Keep the embedding carrier aligned with the existing v3 migration.
    if _au_stamp < 3:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "embedding" not in cols:
            conn.execute("ALTER TABLE memory ADD COLUMN embedding BLOB")
        if "embedding_model" not in cols:
            conn.execute("ALTER TABLE memory ADD COLUMN embedding_model TEXT DEFAULT ''")
        if "embedded_at" not in cols:
            conn.execute("ALTER TABLE memory ADD COLUMN embedded_at TEXT")
        try:
            _load_vec(conn)
            _ensure_vec0(conn)
        except Exception:
            pass
        conn.commit()
    # Ensure the content_norm column + its partial index exist (v8, #39 E4).
    # On a fresh store the CREATE TABLE above already added the column; on a
    # legacy pre-v8 store it is absent until migrate()'s v8 block runs. Probe
    # + add idempotently so the index (referenced by the dedup read path) is
    # always available regardless of migration ordering.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
    if "content_norm" not in cols:
        conn.execute("ALTER TABLE memory ADD COLUMN content_norm TEXT")
    # Issue #489 adds source_ref to the predicate; a hand-built legacy store
    # (e.g. the v11 migration fixture) can carry content_norm WITHOUT
    # source_ref, and this unconditional CREATE would fail "no such column"
    # before migrate() ever runs — create only when both columns exist
    # (fresh stores always do); pre-v9 stores get the index from the v8/v9
    # migration blocks or the migrate-tail ensure instead.
    if "source_ref" in cols:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_content_norm "
            "ON memory(namespace, content_norm) "
            "WHERE superseded_at IS NULL "
            "AND (source_ref IS NULL OR source_ref NOT LIKE 'knowledge:%')"
        )
    # v11 (issue #61, 6.1): trust_score column probe — same trap/pattern as
    # content_norm above. On a fresh store the CREATE TABLE already added it;
    # on a legacy pre-v11 store init_db()'s CREATE TABLE is a no-op and the v11
    # migrate block is the one that ALTERs it. Probe + add idempotently here so
    # the column exists regardless of migration ordering (NOT NULL is legal in
    # ALTER because the default is non-NULL; migrated rows read 1.0).
    if "trust_score" not in cols:
        conn.execute("ALTER TABLE memory ADD COLUMN trust_score REAL NOT NULL DEFAULT 1.0")
    # v12 (issue #64): Voyager counter column probe — same trap/pattern as
    # trust_score above. Fresh stores get both columns from the CREATE TABLE;
    # a legacy pre-v12 store gets them from the v12 migrate block. Probe + add
    # idempotently so the columns exist regardless of migration ordering
    # (NOT NULL is legal in ALTER because the default is non-NULL).
    if "applied_count" not in cols:
        conn.execute("ALTER TABLE memory ADD COLUMN applied_count INTEGER NOT NULL DEFAULT 0")
    if "violated_count" not in cols:
        conn.execute("ALTER TABLE memory ADD COLUMN violated_count INTEGER NOT NULL DEFAULT 0")
    if "state_rev" in cols and _au_stamp <= SUPPORTED_SCHEMA_VERSION:
        _install_state_revision_trigger(conn)
    # v9 (issue #59): temporal-history index. Created ONLY when the v9 columns
    # already exist — on a fresh store the CREATE TABLE above added them, but
    # on a legacy pre-v9 store init_db()'s CREATE TABLE is a no-op and the v9
    # migrate block (which runs after init_db) is the one that adds the columns
    # AND this index. Creating it here unbounded would raise "no such column"
    # on that legacy path (same trap as idx_memory_content_norm, see the
    # executecript note above).
    if "valid_until" in cols:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_time "
            "ON memory(namespace, valid_from, valid_until)"
        )
    conn.commit()
    if track_content_norm and _content_norm_meta(conn, SCHEMA_VERSION_KEY) == "1":
        # Fresh direct callers may insert rows before their first migrate().
        _ensure_content_norm_change_detection(conn)

_NS_MIGRATION_CHECKOUTS: dict[str, str] = {}



def _load_ns_migration_checkouts() -> dict[str, str]:
    raw = os.environ.get("ZMEM_NS_MIGRATION_MAP", "").strip()
    if not raw:
        return dict(_NS_MIGRATION_CHECKOUTS)
    try:
        loaded = json.loads(raw)
    except ValueError:
        print(
            "[zmem] ns migration WARNING: ZMEM_NS_MIGRATION_MAP is not valid JSON "
            "- skipping configured namespace re-key paths",
            file=sys.stderr,
        )
        return dict(_NS_MIGRATION_CHECKOUTS)
    if not isinstance(loaded, dict):
        print(
            "[zmem] ns migration WARNING: ZMEM_NS_MIGRATION_MAP must be a JSON "
            "object of {old_namespace: checkout_path}; skipping it",
            file=sys.stderr,
        )
        return dict(_NS_MIGRATION_CHECKOUTS)
    mapping: dict[str, str] = {}
    for old_ns, checkout in loaded.items():
        if not isinstance(old_ns, str) or not isinstance(checkout, str):
            print(
                "[zmem] ns migration WARNING: ignoring non-string namespace map "
                f"entry {old_ns!r}: {checkout!r}",
                file=sys.stderr,
            )
            continue
        if not old_ns.strip() or not checkout.strip():
            continue
        mapping[old_ns] = checkout
    if not mapping:
        return dict(_NS_MIGRATION_CHECKOUTS)
    return mapping

def _rekey_namespaces(conn: sqlite3.Connection, old_namespaces,
                      guard=None) -> dict[str, str]:
    """Re-derive and rewrite the namespace key for each entry of
    `old_namespaces` (a subset of _NS_MIGRATION_CHECKOUTS's keys). Returns the
    {old: new} map of the ones actually resolved.

    Never guesses: a key whose checkout is not on disk right now is left
    completely untouched and reported, so it can be retried later (see
    _retry_pending_ns_migration). Rewrites ALL rows under the old key, tombstones
    included — a superseded row left behind under a dead key would be stranded
    from its own namespace's history. Does not commit; the caller does.

    FB-031 local coordinated rekey guard: ``guard`` is an already-engaged
    knowledge rekey coordination (from ``storelib.rekey.knowledge_rekey_fence``)
    when the CALLER holds the fence — the v5 block and the retry pass do
    this so both sidecar locks stay held through their own commit. When
    ``guard`` is None (a direct call) the rewrites coordinate on a fence
    acquired here for the duration of this function. The coordination
    does path/lock/parse ONLY — it never initializes schema, never opens
    a second store, never migrates — and follows this lane's
    refuse-and-retry contract: a namespace whose move would strand an
    in-flight knowledge publication is left unchanged (not added to the
    moves, so the retry pass re-attempts it once the publication drains).
    """
    mapping: dict[str, str] = {}
    if _host is None:
        print(
            "[zmem] ns migration: host.py unavailable — cannot derive "
            "namespace keys, skipping re-key (namespaces left unchanged)",
            file=sys.stderr,
        )
        return mapping
    checkouts = _load_ns_migration_checkouts()
    # Lazy import: rekey imports this module at top level.
    from storelib.rekey import (RekeyKnowledgeBusy,
                                knowledge_rekey_fence, store_dir_from_conn)
    if guard is not None:
        fence_ctx = contextlib.nullcontext(guard)
    else:
        fence_ctx = knowledge_rekey_fence(store_dir_from_conn(conn))
    with fence_ctx as coordination:
        for old_ns in old_namespaces:
            checkout = checkouts.get(old_ns)
            if not checkout:
                print(
                    f"[zmem] ns migration WARNING: no configured checkout path for "
                    f"{old_ns} - namespace left unchanged",
                    file=sys.stderr,
                )
                continue
            checkout_path = Path(checkout)
            if not checkout_path.is_dir():
                print(
                    f"[zmem] ns migration WARNING: checkout for {old_ns} "
                    f"not found at {checkout} — refusing to guess; "
                    f"namespace left unchanged (will be retried on a later run)",
                    file=sys.stderr,
                )
                continue
            # A migration re-key is a PERMANENT bulk UPDATE (schema_version moves
            # forward in the same batch, so it never re-runs). Only re-key when
            # the checkout's origin is verifiably present RIGHT NOW: on a
            # transient git error the resolver's capture-path fallback
            # (cached key, then user:global) must never decide where a whole
            # namespace's history lands — re-keying to user:global would merge
            # unrelated projects' memories (PR #199 review, UR-1). Absent/unknown
            # statuses follow the same refuse-and-retry contract as a missing
            # checkout directory.
            status_fn = getattr(_host, "_get_git_remote_status", None)
            if status_fn is not None:
                url, git_status = status_fn(checkout_path)
                if git_status != "remote":
                    print(
                        f"[zmem] ns migration WARNING: checkout for {old_ns} "
                        f"git status is '{git_status}' (origin not verifiable) "
                        f"— refusing to guess; namespace left unchanged "
                        f"(will be retried on a later run)",
                        file=sys.stderr,
                    )
                    continue
                new_ns = f"project:{_host._normalize_remote(url)}"
            else:  # older host.py without the status probe — behave as before
                new_ns = _host.resolve_namespace(checkout_path)
            mapping[old_ns] = new_ns
            if new_ns != old_ns:
                # FB-031 guard (refuse-and-retry, same contract as the PR1
                # collision guard below): never move a namespace that
                # carries durably in-flight knowledge publication state —
                # the namespaced sidecar identities would be stranded.
                if coordination is not None:
                    try:
                        coordination.refuse_if_active((old_ns, new_ns))
                    except RekeyKnowledgeBusy as exc:
                        print(
                            f"[zmem] ns migration WARNING: refusing to re-key "
                            f"{old_ns} -> {new_ns}: {exc}",
                            file=sys.stderr,
                        )
                        mapping.pop(old_ns, None)
                        continue
                # PR1 guard (shared authority, single implementation in
                # storelib.rekey._refuse_pointer_collisions): never concentrate
                # two live VERIFIED knowledge pointer rows for one exact
                # reserved ref into the destination namespace. The migration's
                # own refuse-and-retry contract applies: on collision the whole
                # old namespace is left unchanged (not added to the moves, so
                # the retry pass re-attempts it once the operator relinks or
                # drops one pointer) instead of bricking every migrate().
                from storelib.rekey import _refuse_pointer_collisions
                try:
                    _refuse_pointer_collisions(
                        conn,
                        lambda row, _old=old_ns, _new=new_ns:
                            _new if row["namespace"] == _old
                            else row["namespace"])
                except RuntimeError as exc:
                    print(
                        f"[zmem] ns migration WARNING: refusing to re-key "
                        f"{old_ns} -> {new_ns}: {exc}",
                        file=sys.stderr,
                    )
                    mapping.pop(old_ns, None)
                    continue
                conn.execute(
                    "UPDATE memory SET namespace=? WHERE namespace=?",
                    (new_ns, old_ns),
                )
                # v10 (issue #60): the namespace suffix is an entity-extraction
                # input, so every moved row's links are re-derived from its NEW
                # namespace in the same uncommitted batch. Covers both callers —
                # the one-time v5 walk (whose rows the v10 backfill would also
                # cover, but this keeps the invariant local) and the
                # every-migrate() retry pass, which runs AFTER the v10 block and
                # would otherwise strand stale links. GUARD: on a legacy pre-v10
                # store walking the versions, this code runs BEFORE the v10 block
                # creates the entity tables — skip then (the v10 backfill derives
                # those rows' links with their final namespace). Local import:
                # entity.py imports this module.
                has_entities = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='memory_entity'"
                ).fetchone()
                if has_entities:
                    from storelib.entity import relink_memory
                    for rid in [r[0] for r in conn.execute(
                        "SELECT id FROM memory WHERE namespace=?", (new_ns,)
                    ).fetchall()]:
                        relink_memory(conn, rid)
    return mapping

def _record_ns_migration(
    conn: sqlite3.Connection, mapping: dict[str, str], *, merge: bool = True
) -> None:
    """Write `mapping` into the `ns_migration_v5` meta record.

    merge=True (the retry pass) folds the mapping into whatever is already
    recorded, so a retry adds its newly-resolved namespaces without erasing the
    original migration's provenance. merge=False (the one-time v5 block)
    REPLACES the record: that block recomputes the entire map from scratch
    every time it runs, and its record is meant to say exactly what THAT run
    resolved — no more.
    """
    existing: dict = {}
    if merge:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='ns_migration_v5'"
        ).fetchone()
        if row and row[0]:
            try:
                loaded = json.loads(row[0])
                if isinstance(loaded, dict):
                    existing = loaded
            except (ValueError, TypeError):
                existing = {}
    existing.update(mapping)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('ns_migration_v5', ?)",
        (json.dumps(existing),),
    )

def _retry_pending_ns_migration(conn: sqlite3.Connection) -> None:
    """Re-attempt the v5 re-key for any namespace the original migration had to
    skip. Runs on EVERY migrate(), independent of schema_version.

    The v5 block is version-gated and therefore fires exactly once. Any
    namespace whose checkout happened to be absent at that instant (unmounted
    drive, not-yet-cloned repo) was skipped — and, because schema_version was
    bumped to 5 regardless, was skipped *permanently*, stranding those rows
    under a dead key forever. Decoupling the retry from the version gate fixes
    that: the cost when there is nothing to do (the overwhelmingly common case)
    is one indexed SELECT against a four-element IN-list, and it is a strict
    no-op unless a row still carries an old-style key AND its checkout is now
    present.
    """
    keys = list(_load_ns_migration_checkouts())
    if not keys:
        return
    placeholders = ",".join("?" * len(keys))
    try:
        stranded = [
            r[0] for r in conn.execute(
                f"SELECT DISTINCT namespace FROM memory WHERE namespace IN ({placeholders})",
                keys,
            ).fetchall()
        ]
    except sqlite3.Error:
        return  # never let a retry probe break an otherwise-fine migrate()
    if not stranded:
        return  # nothing left under an old-style key — no-op
    # FB-031: the fence spans the rewrites AND this commit, so both
    # knowledge sidecar locks stay held through the namespace commit. A
    # fence-entry failure (corrupt sidecar, busy lock) follows the same
    # refuse-and-retry contract as every other skip: nothing moves here,
    # the next migrate() re-attempts it. Lazy import: rekey imports this
    # module at top level.
    from storelib.rekey import (RekeyKnowledgeBusy,
                                knowledge_rekey_fence, store_dir_from_conn)
    try:
        with knowledge_rekey_fence(store_dir_from_conn(conn)) as guard:
            mapping = _rekey_namespaces(conn, stranded, guard=guard)
            if mapping:
                _record_ns_migration(conn, mapping)
                print(f"[zmem] ns migration: re-keyed {len(mapping)} previously-skipped "
                      f"namespace(s): {', '.join(sorted(mapping))}", file=sys.stderr)
            conn.commit()
    except RekeyKnowledgeBusy as exc:
        print(
            "[zmem] ns migration WARNING: deferring re-key of "
            f"{', '.join(sorted(stranded))} (knowledge coordination "
            f"unavailable/busy; nothing moved, will be retried): {exc}",
            file=sys.stderr,
        )


_EVIDENCE_SCHEMA_DDL = (
    """
    CREATE TABLE IF NOT EXISTS evidence (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        lane TEXT,
        moment TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN (
            'turn','tool_call','tool_failure','edit','test_result',
            'correction','delegation'
        )),
        ts TEXT NOT NULL,
        hash TEXT NOT NULL,
        excerpt TEXT NOT NULL,
        ref_path TEXT NOT NULL,
        ref_offset INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS episode_evidence (
        episode_id TEXT NOT NULL REFERENCES episode(id),
        evidence_id TEXT NOT NULL REFERENCES evidence(id),
        PRIMARY KEY (episode_id, evidence_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_evidence (
        memory_id TEXT NOT NULL REFERENCES memory(id),
        evidence_id TEXT NOT NULL REFERENCES evidence(id),
        PRIMARY KEY (memory_id, evidence_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS memory_evidence_evidence_memory_idx "
    "ON memory_evidence(evidence_id, memory_id)",
)

_EVIDENCE_LOOKUP_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS memory_evidence_evidence_memory_idx "
    "ON memory_evidence(evidence_id, memory_id)"
)

# v18 (issue #178): the additive `memory_occurrence` side table — the
# occurrence triple (occurred_start/occurred_end/mentioned_at) for `event`
# rows. `memory_id` is the PK (one occurrence record per memory row) and
# REFERENCES memory(id) documents the parent; as with every side table in
# this file, no code enables SQLite foreign keys, so the REFERENCES clause
# is inert and the writers' explicit cleanup keeps it from orphaning.
# `idx_memory_occurrence_range` is the single index (the temporal arm's
# overlap window scans by occurred_start/occurred_end).
_MEMORY_OCCURRENCE_SCHEMA_DDL = (
    """
    CREATE TABLE IF NOT EXISTS memory_occurrence (
        memory_id TEXT PRIMARY KEY REFERENCES memory(id),
        occurred_start TEXT NOT NULL,
        occurred_end TEXT NOT NULL,
        mentioned_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_occurrence_range "
    "ON memory_occurrence(occurred_start, occurred_end)",
)


# Issue #288 (Workstream T PR 9): the op-queue idempotency table. One row per
# COMMITTED op; the op_id PRIMARY KEY is the at-most-once record (a replayed
# op_id reads its verdict from here and writes nothing). Purely additive —
# no memory column or constraint changes — so schema 19 reopens the
# FORWARD-compat window (both constants move; see schema_meta.py).
_APPLIED_OPS_SCHEMA_DDL = (
    """
    CREATE TABLE IF NOT EXISTS applied_ops (
        op_id TEXT NOT NULL,
        principal TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        canonical_id TEXT,
        applied_at TEXT NOT NULL,
        PRIMARY KEY (op_id, principal)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_applied_ops_principal "
    "ON applied_ops(principal, applied_at)",
)


def _migrate_v18(conn: sqlite3.Connection) -> None:
    """Create the `memory_occurrence` side table and advance to v18 atomically.

    Mirrors `_migrate_v14`/`_migrate_v15`: one transaction (savepoint under a
    caller's) so a DDL failure leaves the table set, index set, and version
    marker unchanged; the version advances only after BOTH statements succeed.
    Purely additive — no `memory` column or constraint change — so the v18
    forward-compat window reopens (schema_meta header). The store does not
    enable PRAGMA foreign_keys; occurrence cleanup is explicit at every
    tombstone/delete site, never cascade-relied-upon. Second call is a no-op
    via the `ver < 18` guard. Fresh stores reach this block through the
    init_db (schema_version '1') -> migrate() walk.
    """
    savepoint = "zmem_v18_memory_occurrence"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        for ddl in _MEMORY_OCCURRENCE_SCHEMA_DDL:
            conn.execute(ddl)
        conn.execute(
            "UPDATE meta SET value='18' WHERE key=?",
            (SCHEMA_VERSION_KEY,),
        )
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise

# v15 (issue #173): the additive `memory_expiry` side table. `memory_id` is
# the PK (one expiry record per memory row) and REFERENCES memory(id)
# documents the parent — but no code enables SQLite foreign keys, so the
# REFERENCES clause is inert and the writer's explicit
# `DELETE FROM memory_expiry` cleanup is what keeps the side table from
# orphaning on a tombstone. `idx_memory_expiry_until` is the single index
# (#174's live-expiry gate scans by inject_until).
_MEMORY_EXPIRY_SCHEMA_DDL = (
    """
    CREATE TABLE IF NOT EXISTS memory_expiry (
        memory_id TEXT PRIMARY KEY REFERENCES memory(id),
        inject_until TEXT NOT NULL,
        expiry_class TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memory_expiry_until "
    "ON memory_expiry(inject_until)",
)



def _migrate_v19(conn: sqlite3.Connection) -> None:
    """Schema 19 (issue #288): the applied_ops op-queue table.

    Same discipline as v18: one transaction (savepoint when a caller
    already holds one), DDL + version marker advance atomically,
    purely additive, idempotent under the ver < N guard.
    """
    savepoint = "zmem_v19_applied_ops"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        for ddl in _APPLIED_OPS_SCHEMA_DDL:
            conn.execute(ddl)
        conn.execute(
            "UPDATE meta SET value='19' WHERE key=?",
            (SCHEMA_VERSION_KEY,),
        )
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise




def _migrate_v20(conn: sqlite3.Connection) -> None:
    """Add the per-row state revision and database-enforced revision trigger."""
    savepoint = "zmem_v20_state_revision"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "state_rev" not in columns:
            conn.execute(
                "ALTER TABLE memory ADD COLUMN state_rev INTEGER NOT NULL DEFAULT 0"
            )
        _install_state_revision_trigger(conn)
        conn.execute(
            "UPDATE meta SET value='20' WHERE key=?",
            (SCHEMA_VERSION_KEY,),
        )
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _migrate_v21(conn: sqlite3.Connection) -> None:
    """Add memory.path_pattern (#738) and applied_ops.changed (#768).

    ``changed`` says if the first application of an add or capture changed the
    row that it answers with, which was there before. It does not count a
    neighbour that got tags. NULL is an op that an older version recorded.
    """
    savepoint = "zmem_v21_path_pattern"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        if "path_pattern" not in {
                row[1] for row in conn.execute("PRAGMA table_info(memory)")}:
            conn.execute(
                "ALTER TABLE memory ADD COLUMN path_pattern TEXT NOT NULL DEFAULT ''"
            )
        for ddl in _APPLIED_OPS_SCHEMA_DDL:  # A store without it still opens.
            conn.execute(ddl)
        if "changed" not in {
                row[1] for row in conn.execute("PRAGMA table_info(applied_ops)")}:
            conn.execute("ALTER TABLE applied_ops ADD COLUMN changed INTEGER")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_path_pattern "
            "ON memory(namespace) "
            "WHERE path_pattern != '' AND superseded_at IS NULL"
        )
        conn.execute(
            "UPDATE meta SET value='21' WHERE key=?",
            (SCHEMA_VERSION_KEY,),
        )
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _migrate_v15(conn: sqlite3.Connection) -> None:
    """Create the `memory_expiry` side table and advance the version atomically.

    Mirrors `_migrate_v14`: one transaction so a failure at any DDL boundary
    leaves the table set, index set, and version marker byte-for-byte unchanged
    (AC6's rollback property — a VIEW named `memory_expiry` makes the CREATE
    skip and the CREATE INDEX fail, exercising exactly this path). A savepoint
    preserves an already-open caller transaction; normal migration owns and
    commits its own. Second call is a no-op via the `ver < 15` guard.
    """
    savepoint = "zmem_v15_state_expiry"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        for ddl in _MEMORY_EXPIRY_SCHEMA_DDL:
            conn.execute(ddl)
        conn.execute(
            "UPDATE meta SET value='15' WHERE key=?",
            (SCHEMA_VERSION_KEY,),
        )
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


# The v16 rebuilt `entity` shape (issue #175): the twelve-value v2 kind CHECK
# over the same five columns, DERIVED from schema_meta.ENTITY_KINDS (issue
# #356: the kind list has exactly one authority; every DDL site renders from
# it, so a vocabulary append can never leave fresh and migrated stores
# disagreeing). Used by init_db's fresh DDL (via _entity_ddl_sql) and by
# _migrate_v16's recreate step so both sites carry the identical CHECK.
_ENTITY_V16_DDL_RECREATED = """
    CREATE TABLE entity (
      id TEXT PRIMARY KEY,
      kind TEXT NOT NULL CHECK (kind IN (
        """ + _entity_ddl_sql() + """
      )),
      canonical_name TEXT NOT NULL,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    );
    """


def _fk_violation_keys(conn: sqlite3.Connection) -> set:
    """Set of (table, rowid, parent, fkid) tuples from PRAGMA foreign_key_check.

    Used to tell a violation the v16 rebuild CAUSED from one that was already
    in the store (issue #175 feedback MIG-1/PRR-004). The pragma reports
    violations regardless of `PRAGMA foreign_keys` (it inspects declared
    constraints directly), so it is a sound baseline even though no zmem code
    enables FK enforcement at runtime.
    """
    return {tuple(row) for row in conn.execute("PRAGMA foreign_key_check")}


def _migrate_v16(conn: sqlite3.Connection) -> None:
    """Rebuild `entity` with the twelve-value v2 kind CHECK (issue #175).

    Unlike v14/v15 this bump is NOT additive: the `entity` table's CHECK
    constraint changes, so the table is rebuilt — create `entity_v16` with the
    v2 vocabulary, copy every row, drop the old table, RECREATE `entity` with
    the new CHECK, copy the rows back, and re-ensure the two dependent-table
    indexes. (Recreate, not `ALTER TABLE ... RENAME`: RENAME re-parses every
    trigger and view in the schema and aborts on any column-inconsistent one
    elsewhere in the store. PR #355 feedback, executed on a hand-planted v11
    fixture.) Dependent rows in `entity_alias` and `memory_entity` are never
    touched: their entity_id values are preserved verbatim by the copy.

    One BEGIN IMMEDIATE transaction (or a savepoint when a caller transaction
    is open — the house `_ensure_*` pattern) owns the whole sequence. Any DDL,
    copy, check, or commit failure rolls back and leaves schema version 15,
    the original table, and every row unchanged.

    PRAGMA foreign_key_check is run BEFORE the rebuild to take a baseline and
    again after it; only violations the rebuild itself introduced block the
    version bump, and the error names the offending table. Failing on any
    violation at all (the first cut of this migration) meant a store that
    already carried an unrelated dangling reference — routine after an
    evidence retention sweep outlives a `training_capture_completion` row —
    could never migrate, and every writable command failed forever with an
    error that blamed the entity rebuild. Issue #175 feedback MIG-1/PRR-004.

    No count or hash bookkeeping runs here — the preservation proof lives in
    tests/test_entity.py against the committed fixture.
    """
    savepoint = "zmem_v16_entity_kinds"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        # A legacy `entity` carrying columns this migration does not copy
        # would be silently truncated by the fixed column list below. Fail
        # loudly instead (PR #355 review PRR-032).
        legacy_cols = {str(r[1]) for r in conn.execute(
            "PRAGMA table_info(entity)"
        ).fetchall()}
        expected_cols = {
            "id", "kind", "canonical_name", "created_at", "updated_at",
        }
        if legacy_cols - expected_cols:
            raise RuntimeError(
                "zmem: entity table carries unexpected column(s) "
                f"{sorted(legacy_cols - expected_cols)}; refusing the v16 "
                "rebuild rather than dropping data"
            )
        # Baseline: violations already present are NOT this migration's doing
        # and must not brick the upgrade (see the docstring).
        fk_before = _fk_violation_keys(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS entity_v16 (
              id TEXT PRIMARY KEY,
              kind TEXT NOT NULL CHECK (kind IN (
                """ + _entity_ddl_sql() + """
              )),
              canonical_name TEXT NOT NULL,
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO entity_v16 (id, kind, canonical_name, created_at, "
            "updated_at) SELECT id, kind, canonical_name, created_at, "
            "updated_at FROM entity"
        )
        conn.execute("DROP TABLE entity")
        # Recreate-then-copy-back instead of ALTER TABLE RENAME: RENAME
        # re-parses EVERY trigger/view in the schema and raises on any
        # column-inconsistent trigger elsewhere in the store (observed on a
        # hand-planted v11 CI fixture whose memory_ai references new.tags on
        # a tags-less memory table — an unrelated trigger killing an
        # unrelated rebuild). CREATE TABLE re-parses nothing; the end state
        # carries the same rows and the same CHECK constraint the rename
        # would have produced.
        conn.execute(_ENTITY_V16_DDL_RECREATED)
        conn.execute(
            "INSERT INTO entity (id, kind, canonical_name, created_at, "
            "updated_at) SELECT id, kind, canonical_name, created_at, "
            "updated_at FROM entity_v16"
        )
        conn.execute("DROP TABLE entity_v16")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_entity_alias_entity "
            "ON entity_alias(entity_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_entity_entity "
            "ON memory_entity(entity_id)"
        )
        new_violations = _fk_violation_keys(conn) - fk_before
        if new_violations:
            named = sorted({str(v[0]) for v in new_violations})
            raise RuntimeError(
                f"zmem: v16 entity rebuild introduced {len(new_violations)} "
                f"foreign-key violation(s) in table(s) {', '.join(named)}; "
                "refusing to advance schema_version to 16"
            )
        conn.execute(
            "UPDATE meta SET value='16' WHERE key=?",
            (SCHEMA_VERSION_KEY,),
        )
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _migrate_v17(conn: sqlite3.Connection) -> None:
    """Advance the schema stamp to 17 for the `entity_card` type (issue #179).

    PR #385 review round (2026-10-18, F-1/PRR-006): STAMP-ONLY — no DDL, no
    data change. A card is an ordinary ``memory`` row (``type='entity_card'``,
    ``source_ref=card:<entity_id>``), so v17 exists purely as the version-gate
    signal that makes pre-0.107 clients REFUSE the store loudly instead of
    silently blacking out on the unknown type (executed end-to-end at base:
    an old client's ``type_preference`` raises and its hooks fail silent).

    Follows the ``_migrate_vNN`` dispatch shape: one BEGIN IMMEDIATE (or a
    savepoint inside a caller transaction) owns the single meta UPDATE;
    idempotent by construction (the ``ver < 17`` dispatch guard means this
    runs exactly once per store, and a crash before the commit leaves the
    stamp at 16 for a clean re-run); a store above SUPPORTED_SCHEMA_VERSION
    never reaches here (``migrate()`` returns early — a newer store is never
    this client's to migrate).
    """
    savepoint = "zmem_v17_entity_card_stamp"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        conn.execute(
            "UPDATE meta SET value='17' WHERE key=?",
            (SCHEMA_VERSION_KEY,),
        )
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _ensure_evidence_lookup_index(conn: sqlite3.Connection) -> None:
    """Add the evidence-first association index to existing v14 stores.

    The index is part of the atomic v14 DDL for new stores, and this
    version-independent ensure covers stores that already recorded v14 before
    the index was introduced. No data or schema-version change is required.
    """
    savepoint = "zmem_evidence_lookup_index"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        conn.execute(_EVIDENCE_LOOKUP_INDEX_DDL)
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


# Issue #489: the content_norm partial index WITH the knowledge-ref exclusion
# in the index predicate, so the four re-rank window queries' source_ref
# filter is index-served instead of a per-row post-fetch walk. Three literal
# sites (init_db fresh-store CREATE, the v8 migration block, and the ensure
# below) spell the DDL textually identically — keep them in lockstep (tests
# extract every literal CREATE statement schema.py ships).


def _ensure_content_norm_index(conn: sqlite3.Connection) -> None:
    """Rebuild idx_memory_content_norm when it lacks the knowledge-ref
    exclusion (issue #489).

    Version-independent on purpose (the _ensure_evidence_lookup_index
    discipline): stores created after this predicate carry it from birth via
    init_db / the v8 block; stores created before carry the narrower
    ``WHERE superseded_at IS NULL`` shape under a schema stamp that must not
    move, so this ensure probes sqlite_master on every open and rebuilds
    ONLY the old (or missing) shape. Steady state is one sqlite_master read;
    the rebuild itself is DROP + CREATE inside a savepoint, so a failure
    (e.g. SQLITE_BUSY from a concurrent writer) rolls back atomically and
    leaves the previous index serving reads. The one-time rebuild on a large
    store reads and sorts the qualifying live rows under the schema lock —
    disclosed, bounded by live-row count.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
    if "content_norm" not in cols or "source_ref" not in cols:
        # Pre-v8/pre-v9 store whose columns arrive with the versioned blocks
        # in the migrate walk (or never, on a hand-built fixture whose stamp
        # skips them); the index's predicate references BOTH columns, so
        # there is nothing for this ensure to index yet — the index stays
        # absent exactly as it was before this PR on such stores.
        return
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' "
        "AND name='idx_memory_content_norm'").fetchone()
    current_sql = (row[0] or "") if row else ""
    if "source_ref NOT LIKE 'knowledge:%'" in current_sql:
        return  # already carries the knowledge-ref exclusion ON THE RIGHT
        # COLUMN (the exact predicate form this ensure and both shipped
        # CREATE sites write; the only DDL sources for this index name are
        # this file, so a differently predicated same-name index is not a
        # state any supported writer produces)
    savepoint = "zmem_content_norm_index"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        conn.execute("DROP INDEX IF EXISTS idx_memory_content_norm")
        conn.execute(
            "CREATE INDEX idx_memory_content_norm "
            "ON memory(namespace, content_norm) "
            "WHERE superseded_at IS NULL "
            "AND (source_ref IS NULL OR source_ref NOT LIKE 'knowledge:%')")
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _norm_text(value):
    """PR #525 feedback (round-1 F-2): normalize a stored `content` cell
    to text for the verification passes. str passes through; bytes are
    decoded as UTF-8 when valid (a BLOB holding text) and map to None
    when undecodable — None means the row is OUTSIDE the content_norm
    contract and must be skipped, never normalized (a raw external
    writer can plant such rows; normalizing them crashed every store
    open)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return None


class _NormVerifyConflict(Exception):
    """Internal: a row kept changing under the norm-verification pass."""


_CONTENT_NORM_BYTE_LIMIT = 2 * 1024 * 1024
_CONTENT_NORM_TIME_LIMIT = 0.250
_CONTENT_NORM_DIRTY_BATCH = 500
_CONTENT_NORM_STATE = "content_norm_pass_state"
_CONTENT_NORM_CURSOR = "content_norm_pass_after_id"
_CONTENT_NORM_NULL_CURSOR = "content_norm_pass_after_null_rowid"
_CONTENT_NORM_BATCH_ROWS = "content_norm_pass_batch_rows"
_CONTENT_NORM_SAW_STALE = "content_norm_pass_saw_stale"
_CONTENT_NORM_TRACKER_REVISION = "content_norm_tracker_revision"

# TEXT affinity on memory.id converts numeric inputs to TEXT. Integer keys
# here can therefore identify the rowid of a raw row with a NULL memory ID.
_CONTENT_NORM_TRACKER_DDL = (
    """CREATE TABLE IF NOT EXISTS memory_content_norm_dirty (
           memory_id BLOB PRIMARY KEY NOT NULL
       ) WITHOUT ROWID""",
    """CREATE TRIGGER IF NOT EXISTS memory_cnorm_ai AFTER INSERT ON memory BEGIN
           INSERT INTO memory_content_norm_dirty VALUES (COALESCE(NEW.id, NEW.rowid))
               ON CONFLICT(memory_id) DO NOTHING;
       END""",
    """CREATE TRIGGER IF NOT EXISTS memory_cnorm_au
       AFTER UPDATE OF id, content, content_norm, rowid, _rowid_, oid ON memory
       WHEN (
           OLD.id IS NOT NEW.id OR OLD.content IS NOT NEW.content
           OR OLD.content_norm IS NOT NEW.content_norm
           OR (OLD.id IS NULL AND OLD.rowid IS NOT NEW.rowid)
       ) BEGIN
           DELETE FROM memory_content_norm_dirty
               WHERE memory_id = COALESCE(OLD.id, OLD.rowid)
               AND COALESCE(OLD.id, OLD.rowid) IS NOT COALESCE(NEW.id, NEW.rowid);
           INSERT INTO memory_content_norm_dirty VALUES (COALESCE(NEW.id, NEW.rowid))
               ON CONFLICT(memory_id) DO NOTHING;
       END""",
    """CREATE TRIGGER IF NOT EXISTS memory_cnorm_ad AFTER DELETE ON memory BEGIN
           DELETE FROM memory_content_norm_dirty WHERE memory_id = COALESCE(OLD.id, OLD.rowid);
       END""",
)


@contextlib.contextmanager
def _content_norm_write(conn: sqlite3.Connection):
    """Commit an owned repair or leave it in the caller's transaction."""
    own = not conn.in_transaction
    savepoint = "zmem_content_norm_" + uuid.uuid4().hex
    if own:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        yield
        if own:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except BaseException:
        if own:
            conn.rollback()
        else:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _content_norm_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return _norm_text(row[0]) if row else None


def _set_content_norm_meta(conn: sqlite3.Connection, key: str, value: str | bytes) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, value))


def _finish_content_norm_pass(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM meta WHERE key IN (?,?,?)",
        (_CONTENT_NORM_CURSOR, _CONTENT_NORM_NULL_CURSOR, _CONTENT_NORM_BATCH_ROWS),
    )
    _set_content_norm_meta(conn, _CONTENT_NORM_STATE, "done")
    _restore_legacy_content_norm_stamps(conn)


def _ensure_content_norm_change_detection(conn: sqlite3.Connection) -> None:
    names = {
        _norm_text(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE (type='table' AND name='memory_content_norm_dirty') "
            "OR (type='trigger' AND tbl_name='memory' "
            "AND name IN ('memory_cnorm_ai','memory_cnorm_au','memory_cnorm_ad'))"
        )
    }
    state = _content_norm_meta(conn, _CONTENT_NORM_STATE)
    revision = _content_norm_meta(conn, _CONTENT_NORM_TRACKER_REVISION)
    if len(names) == len(_CONTENT_NORM_TRACKER_DDL) and state is not None and revision == "2":
        return
    columns = {_norm_text(row[1]) for row in conn.execute("PRAGMA table_info(memory)")}
    if not {"id", "content", "content_norm", "tags"} <= columns:
        # The pre-tags fixtures cannot safely fire the existing FTS triggers.
        return

    with _content_norm_write(conn):
        if names and _content_norm_meta(conn, _CONTENT_NORM_TRACKER_REVISION) != "2":
            # Replace the original tracker shape atomically, then rescan from
            # the start to recover any writes the earlier triggers missed.
            conn.execute("DROP TRIGGER IF EXISTS memory_cnorm_ai")
            conn.execute("DROP TRIGGER IF EXISTS memory_cnorm_au")
            conn.execute("DROP TRIGGER IF EXISTS memory_cnorm_ad")
            conn.execute("DROP TABLE IF EXISTS memory_content_norm_dirty")
        for statement in _CONTENT_NORM_TRACKER_DDL:
            conn.execute(statement)
        _set_content_norm_meta(conn, _CONTENT_NORM_TRACKER_REVISION, "2")
        conn.execute(
            "DELETE FROM meta WHERE key IN (?,?,?)",
            (_CONTENT_NORM_CURSOR, _CONTENT_NORM_NULL_CURSOR, _CONTENT_NORM_BATCH_ROWS),
        )
        if conn.execute("SELECT 1 FROM memory LIMIT 1").fetchone() is None:
            _finish_content_norm_pass(conn)
        else:
            _set_content_norm_meta(conn, _CONTENT_NORM_STATE, "forced" if state else "initial")


_ContentNormKey = tuple[bytes | int, str]


def _content_norm_key(row) -> _ContentNormKey:
    value, kind = row
    return value, kind.decode("ascii") if isinstance(kind, bytes) else kind


def _content_norm_key_binding(kind: str) -> str:
    # Bind raw TEXT bytes as TEXT in SQLite without decoding in Python.
    return "CAST(? AS TEXT)" if kind == "text" else "?"


def _content_norm_locator(kind: str) -> str:
    if kind == "integer":
        return "id IS NULL AND rowid=?"
    return f"id={_content_norm_key_binding(kind)}"


def _clear_content_norm_dirty(conn: sqlite3.Connection, memory_id: str | bytes) -> None:
    """Let supported writers clear their own canonical row in the same transaction."""
    try:
        conn.execute("DELETE FROM memory_content_norm_dirty WHERE memory_id=?", (memory_id,))
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: memory_content_norm_dirty":
            raise


def _content_norm_payload(conn: sqlite3.Connection, key: _ContentNormKey):
    value, kind = key
    return conn.execute(
        "SELECT CAST(content AS BLOB), CAST(content_norm AS BLOB), "
        f"typeof(content), typeof(content_norm) FROM memory WHERE {_content_norm_locator(kind)}",
        (value,),
    ).fetchone()


def _repair_content_norm_row(conn: sqlite3.Connection, key: _ContentNormKey, row) -> bool:
    """Compare the raw bytes and storage type before replacing a derived norm."""
    value, kind = key
    saw_stale = False
    for _ in range(2):
        if row is None:
            break
        content, previous, content_kind, norm_kind = row
        if _norm_text(content_kind) not in {"text", "blob", "null"}:
            break
        decoded = _norm_text(content)
        if decoded is None:
            break
        canonical = _normalize_content(decoded)
        norm_kind = _norm_text(norm_kind)
        if norm_kind == "text" and _norm_text(previous) == canonical:
            break
        updated = conn.execute(
            f"UPDATE memory SET content_norm=? WHERE {_content_norm_locator(kind)} "
            "AND CAST(content AS BLOB) IS ? "
            "AND CAST(content_norm AS BLOB) IS ? AND typeof(content_norm)=?",
            (canonical, value, content, previous, norm_kind),
        )
        if updated.rowcount:
            saw_stale = previous is not None
            break
        row = _content_norm_payload(conn, key)
    else:
        raise _NormVerifyConflict("memory row kept changing during content_norm repair")
    conn.execute(
        f"DELETE FROM memory_content_norm_dirty WHERE memory_id={_content_norm_key_binding(kind)}",
        (value,),
    )
    return saw_stale


class _ContentNormBudget:
    def __init__(self):
        self.deadline = time.monotonic() + _CONTENT_NORM_TIME_LIMIT
        self.bytes = 0
        self.rows = 0

    def available(self) -> bool:
        return not self.rows or (
            self.bytes < _CONTENT_NORM_BYTE_LIMIT and time.monotonic() < self.deadline
        )

    def admit(self, size: int) -> bool:
        if not self.available() or (self.rows and self.bytes + size > _CONTENT_NORM_BYTE_LIMIT):
            return False
        self.bytes += size
        self.rows += 1
        return True


def _next_content_norm_key(
    conn: sqlite3.Connection, after_id: _ContentNormKey | None, after_null: int | None,
) -> _ContentNormKey | None:
    if after_id is None:
        if after_null is None:
            nullable_row = conn.execute(
                "SELECT rowid FROM memory WHERE id IS NULL ORDER BY rowid LIMIT 1"
            ).fetchone()
        else:
            nullable_row = conn.execute(
                "SELECT rowid FROM memory WHERE id IS NULL AND rowid > ? ORDER BY rowid LIMIT 1",
                (after_null,),
            ).fetchone()
        if nullable_row is not None:
            return nullable_row[0], "integer"
        candidate = conn.execute(
            "SELECT CAST(id AS BLOB), typeof(id) FROM memory WHERE id IS NOT NULL ORDER BY id LIMIT 1"
        ).fetchone()
    else:
        value, kind = after_id
        candidate = conn.execute(
            "SELECT CAST(id AS BLOB), typeof(id) FROM memory "
            f"WHERE id > {_content_norm_key_binding(kind)} ORDER BY id LIMIT 1",
            (value,),
        ).fetchone()
    return _content_norm_key(candidate) if candidate is not None else None


def _content_norm_catchup_step(conn: sqlite3.Connection) -> bool:
    """Advance a resumable baseline by one bounded transaction, keyed by memory ID."""
    if _content_norm_meta(conn, _CONTENT_NORM_STATE) in (None, "done"):
        return False
    budget = _ContentNormBudget()
    with _content_norm_write(conn):
        cursor = conn.execute(
            "SELECT CAST(value AS BLOB), typeof(value) FROM meta WHERE key=?", (_CONTENT_NORM_CURSOR,)
        ).fetchone()
        after_id = _content_norm_key(cursor) if cursor else None
        null_cursor = _content_norm_meta(conn, _CONTENT_NORM_NULL_CURSOR)
        after_null = int(null_cursor) if null_cursor is not None else None
        saw_stale = False
        while budget.available():
            key = _next_content_norm_key(conn, after_id, after_null)
            if key is None:
                break
            row = _content_norm_payload(conn, key)
            if not budget.admit(len(row[0] or b"") if row else 0):
                break
            saw_stale = _repair_content_norm_row(conn, key, row) or saw_stale
            value, kind = key
            if kind == "integer":
                after_null = value
            else:
                after_id = key
        if saw_stale:
            _set_content_norm_meta(conn, _CONTENT_NORM_SAW_STALE, "1")
        if _next_content_norm_key(conn, after_id, after_null) is None:
            _finish_content_norm_pass(conn)
            return False
        if after_id is not None:
            value, kind = after_id
            conn.execute(
                f"INSERT OR REPLACE INTO meta(key,value) VALUES (?,{_content_norm_key_binding(kind)})",
                (_CONTENT_NORM_CURSOR, value),
            )
            conn.execute("DELETE FROM meta WHERE key=?", (_CONTENT_NORM_NULL_CURSOR,))
        elif after_null is not None:
            _set_content_norm_meta(conn, _CONTENT_NORM_NULL_CURSOR, str(after_null))
        if budget.rows:
            _set_content_norm_meta(conn, _CONTENT_NORM_BATCH_ROWS, str(budget.rows))
        return True


def _heal_content_norm_dirty(conn: sqlite3.Connection) -> None:
    budget = _ContentNormBudget()
    while budget.available():
        marks = conn.execute(
            "SELECT CASE typeof(memory_id) WHEN 'integer' THEN memory_id ELSE CAST(memory_id AS BLOB) END, "
            "typeof(memory_id) FROM memory_content_norm_dirty "
            "ORDER BY memory_id LIMIT ?",
            (_CONTENT_NORM_DIRTY_BATCH,),
        ).fetchall()
        if not marks:
            break
        exhausted = False
        batch_saw_stale = False
        with _content_norm_write(conn):
            for mark in marks:
                key = _content_norm_key(mark)
                row = _content_norm_payload(conn, key)
                if not budget.admit(len(row[0] or b"") if row else 0):
                    exhausted = True
                    break
                batch_saw_stale = _repair_content_norm_row(conn, key, row) or batch_saw_stale
            if (batch_saw_stale
                    and _content_norm_meta(conn, "content_norm_verify_163") is None
                    and _content_norm_meta(conn, _CONTENT_NORM_SAW_STALE) is None):
                _set_content_norm_meta(conn, _CONTENT_NORM_SAW_STALE, "1")
        if exhausted:
            break


def _restore_legacy_content_norm_stamps(conn: sqlite3.Connection) -> None:
    """Publish compatibility markers after a complete drain, separately from repairs."""
    missing_repair = _content_norm_meta(conn, "content_norm_repair_162") is None
    carried = _content_norm_meta(conn, _CONTENT_NORM_SAW_STALE) == "1"
    missing_verify = carried and _content_norm_meta(conn, "content_norm_verify_163") is None
    if not (missing_repair or missing_verify or carried):
        return
    with _content_norm_write(conn):
        if conn.execute("SELECT 1 FROM memory_content_norm_dirty LIMIT 1").fetchone():
            return
        if missing_repair:
            conn.execute(
                "INSERT OR IGNORE INTO meta(key,value) VALUES ('content_norm_repair_162','done')"
            )
        if missing_verify:
            conn.execute(
                "INSERT OR IGNORE INTO meta(key,value) VALUES ('content_norm_verify_163','done')"
            )
        if carried:
            conn.execute("DELETE FROM meta WHERE key=?", (_CONTENT_NORM_SAW_STALE,))


def _heal_content_norms_incremental(conn: sqlite3.Connection) -> tuple[float, bool]:
    """Repair only tracked changes, or advance one baseline/forced batch.

    On a settled clean open, the indexed mark probe reads no memory content
    and takes no write transaction. An aborted batch leaves its marks and
    cursor unchanged, allowing the next open to retry it.
    """
    started = None
    try:
        _ensure_content_norm_change_detection(conn)
        state = _content_norm_meta(conn, _CONTENT_NORM_STATE)
        if state == "done":
            _heal_content_norm_dirty(conn)
            _restore_legacy_content_norm_stamps(conn)
            return 0.0, False
        if state is not None:
            started = time.monotonic()
            pending = _content_norm_catchup_step(conn)
            return (time.monotonic() - started) * 1000, pending
    except (sqlite3.Error, ValueError, _NormVerifyConflict) as exc:
        print(f"[zmem] NULL content_norm heal deferred ({exc}); the next open re-runs it",
              file=sys.stderr)
    return ((time.monotonic() - started) * 1000, True) if started is not None else (0.0, False)


# Older direct callers used this helper before the repair became incremental.
_heal_content_norms_post_stamp = _heal_content_norms_incremental


# Issue #137: additive belief-head side tables.  Like the v14 evidence
# tables, this DDL is version-independent — it runs on every open from
# migrate() (never init_db, so an existing store never pre-creates the
# tables outside the atomic transaction), uses IF NOT EXISTS, changes no
# schema-version constant, and carries no ON DELETE CASCADE: parent
# lifecycle is handled by storelib.beliefs._delete_head_children inside the
# writer's transaction.
_BELIEF_SCHEMA_DDL = (
    """
    CREATE TABLE IF NOT EXISTS belief_head (
      id TEXT PRIMARY KEY, namespace TEXT NOT NULL, topic_identity TEXT NOT NULL,
      content TEXT NOT NULL, head_state TEXT NOT NULL,
      head_source_id TEXT NOT NULL, support_count INTEGER NOT NULL,
      refresh_watermark TEXT NOT NULL, generator_revision TEXT NOT NULL,
      confidence REAL NOT NULL DEFAULT 0.5, signal TEXT NOT NULL DEFAULT 'none',
      taint TEXT NOT NULL DEFAULT 'trusted_internal',
      trust_score REAL NOT NULL DEFAULT 1.0,
      UNIQUE(namespace, topic_identity)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS belief_head_source (
      head_id TEXT NOT NULL, source_id TEXT NOT NULL, role TEXT NOT NULL,
      source_ingestion_ts TEXT NOT NULL, source_checksum TEXT NOT NULL,
      PRIMARY KEY(head_id, source_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS belief_head_evidence (
      head_id TEXT NOT NULL, source_id TEXT NOT NULL, evidence_id TEXT NOT NULL,
      PRIMARY KEY(head_id, source_id, evidence_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS belief_head_namespace_idx ON belief_head(namespace)",
    "CREATE INDEX IF NOT EXISTS belief_head_source_source_idx "
    "ON belief_head_source(source_id)",
    "CREATE INDEX IF NOT EXISTS belief_head_evidence_evidence_idx "
    "ON belief_head_evidence(evidence_id)",
)


# v-independent additive table (issue #255): the purge deny-list. Rows are
# written by `purge` and consulted by ingest-jsonl's absent-id branch so a
# purged id cannot be re-inserted from a peer export.
#
# ``purged_at`` is the time of the run, then what the id was, and for a memory a
# hash of its namespace (issue #710). Before the hash, a memory can have
# "summary" (a derived episode summary) and "verified" or "quoted" (this file was
# searched for the text of the run and held no residue; with "quoted", kept rows
# shared words with it). They are not columns of their own, because
# purge never migrates a backup. An older client writes only the time, so its
# evidence ids look like memory ids. It also leaves an entry that is there: if
# it purges a memory whose id is listed as evidence, the entry stays evidence
# and does not block an import of that memory.
#
# Every reader goes through ``read_purged``: a value that no version writes
# still blocks its id, and only an entry with a kind belongs to a run.
PURGED_MEMORY = " memory"
PURGED_FLAGGED = " flagged"  # a memory that only --allow-cross-namespace let go
PURGED_EVIDENCE = " evidence"
PURGED_SUMMARY = " summary"
# The record of a search, at most one. VERIFIED: no residue. QUOTED: no
# residue, but kept rows shared words. It is its own word, so that a reader
# that only knows VERIFIED does not read a clean record.
PURGED_VERIFIED = " verified"
PURGED_QUOTED = " quoted"
# Only in the live store: a run with --scrub-backups could not search a backup.
PURGED_PARTIAL = " partial"
_PURGED_STAMP_RE = re.compile(
    r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)"
    r"(?:( evidence)|( memory| flagged)( summary)?( verified| quoted)?( partial)? ([0-9a-f]{16}))?")


class PurgedStamp(NamedTuple):
    """A ``purged_at`` value. Each field is "" when the value does not say."""

    time: str = ""  # "" also means that the value cannot be read
    kind: str = ""  # PURGED_MEMORY, PURGED_FLAGGED or PURGED_EVIDENCE
    key: str = ""  # the hash of the namespace
    summary: bool = False
    record: str = ""  # PURGED_VERIFIED or PURGED_QUOTED
    partial: bool = False


def format_purged_at(stamp: PurgedStamp) -> str:
    """The text that ``parse_purged_at`` reads back as ``stamp``."""
    return "".join((
        stamp.time, stamp.kind,
        PURGED_SUMMARY if stamp.summary else "",
        stamp.record,
        PURGED_PARTIAL if stamp.partial else "",
        " " + stamp.key if stamp.key else ""))


def parse_purged_at(value: object) -> PurgedStamp:
    """Total: anything that purge did not write reads as an empty stamp."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    found = isinstance(value, str) and _PURGED_STAMP_RE.fullmatch(value)
    if not found:
        return PurgedStamp()
    time_, evidence, memory, summary, record, partial, key = found.groups()
    return PurgedStamp(time_, evidence or memory or "", key or "",
                       bool(summary), record or "", bool(partial))


def read_purged(conn: sqlite3.Connection, where: str = "",
                params: tuple = ()) -> dict[str, PurgedStamp]:
    """The deny-list entries by id. TEXT is read as bytes, because sqlite3
    raises on a TEXT value that is not UTF-8. A value of another type was not
    written by purge and reads as NULL."""
    return {mid: parse_purged_at(value) for mid, value in conn.execute(
        "SELECT id, CASE typeof(purged_at) WHEN 'text' THEN "
        "CAST(purged_at AS BLOB) END FROM purged_id " + where, params)}


_PURGE_SCHEMA_DDL = (
    """
    CREATE TABLE IF NOT EXISTS purged_id (
      id        TEXT PRIMARY KEY,
      purged_at TEXT NOT NULL
    )
    """,
)
_PURGE_SCHEMA_OBJECTS = {"purged_id"}


# Issue #135: governed training capture is local-only side storage.  These
# additive tables deliberately run independently of the numbered migration
# sequence: clients that understand v14 continue to share the same schema
# version while each capable client installs this idempotent set atomically.
_TRAINING_CAPTURE_SCHEMA_DDL = (
    """
    CREATE TABLE IF NOT EXISTS training_capture (
      capture_id TEXT PRIMARY KEY,
      host TEXT NOT NULL,
      host_task_id TEXT,
      session_id TEXT,
      namespace TEXT,
      cwd TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      finalized_at TEXT,
      acknowledged_at TEXT,
      acknowledgement_attestation TEXT,
      state TEXT NOT NULL CHECK (state IN
        ('partial', 'emitted_to_host', 'acknowledged', 'completed')),
      prompt TEXT,
      assistant_response TEXT,
      consent_scope TEXT,
      content_license TEXT,
      redaction_status TEXT NOT NULL CHECK (redaction_status IN
        ('redacted', 'metadata_only')),
      redaction_policy_version TEXT,
      governance_source TEXT NOT NULL,
      quarantine_reason TEXT,
      revoked_at TEXT,
      revoked_by TEXT,
      revocation_reason TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS training_capture_state_idx "
    "ON training_capture(state, updated_at)",
    "CREATE INDEX IF NOT EXISTS training_capture_session_idx "
    "ON training_capture(namespace, session_id)",
    """
    CREATE TABLE IF NOT EXISTS training_delivery_snapshot (
      delivery_snapshot_id TEXT PRIMARY KEY,
      capture_id TEXT NOT NULL UNIQUE REFERENCES training_capture(capture_id),
      rendered TEXT,
      effective_ops_json TEXT,
      rendered_hash TEXT,
      transform_version TEXT,
      emitted_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS training_delivery_capture_idx "
    "ON training_delivery_snapshot(capture_id)",
    """
    CREATE TABLE IF NOT EXISTS training_capture_completion (
      capture_id TEXT PRIMARY KEY REFERENCES training_capture(capture_id),
      evidence_id TEXT NOT NULL REFERENCES evidence(id),
      associated_memory_ids_json TEXT NOT NULL,
      verifier_id TEXT NOT NULL,
      verified_at TEXT NOT NULL,
      outcome_kind TEXT NOT NULL CHECK (outcome_kind IN
        ('test', 'compile', 'lint', 'user_acceptance', 'reviewer_acceptance')),
      outcome_value TEXT NOT NULL,
      acknowledgement_attestation TEXT NOT NULL,
      export_consent_scope TEXT NOT NULL,
      export_content_license TEXT NOT NULL,
      reviewer_id TEXT,
      reviewer_confirmed INTEGER NOT NULL DEFAULT 0 CHECK
        (reviewer_confirmed IN (0, 1)),
      correction_closeout INTEGER NOT NULL DEFAULT 0 CHECK
        (correction_closeout IN (0, 1)),
      correction_chain_id TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS training_completion_evidence_idx "
    "ON training_capture_completion(evidence_id)",
    """
    CREATE TABLE IF NOT EXISTS training_capture_review (
      capture_id TEXT PRIMARY KEY REFERENCES training_capture(capture_id),
      completion_evidence_id TEXT NOT NULL REFERENCES evidence(id),
      reviewer_id TEXT NOT NULL,
      reviewed_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS training_review_evidence_idx "
    "ON training_capture_review(completion_evidence_id)",
    """
    CREATE TABLE IF NOT EXISTS training_export_snapshot_binding (
      snapshot_id TEXT PRIMARY KEY,
      binding_sha256 TEXT NOT NULL CHECK (
        length(binding_sha256)=64 AND
        binding_sha256 NOT GLOB '*[^0-9A-Fa-f]*'
      ),
      created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS training_capture_observation (
      observation_id TEXT PRIMARY KEY,
      capture_id TEXT NOT NULL REFERENCES training_capture(capture_id),
      observation_kind TEXT NOT NULL,
      payload TEXT,
      payload_sha256 TEXT,
      observed_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS training_observation_capture_idx "
    "ON training_capture_observation(capture_id, observed_at)",
    """
    CREATE TABLE IF NOT EXISTS training_capture_correlation (
      correlation_key TEXT PRIMARY KEY,
      session_key TEXT NOT NULL,
      capture_id TEXT NOT NULL UNIQUE REFERENCES training_capture(capture_id),
      created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS training_capture_correlation_session_idx "
    "ON training_capture_correlation(session_key)",
    """
    CREATE TABLE IF NOT EXISTS training_capture_closed_session (
      session_key TEXT PRIMARY KEY,
      cleared_at TEXT NOT NULL
    )
    """,
)


def _schema_objects_missing(conn: sqlite3.Connection, expected: set[str]) -> set[str]:
    """Return absent additive schema objects without acquiring a writer lock.

    Additive side tables deliberately keep schema version 14.  Their hot path
    must therefore be a read-only sqlite_master probe: ``CREATE ... IF NOT
    EXISTS`` still needs schema/write coordination on some SQLite builds.
    """
    if not expected:
        return set()
    placeholders = ",".join("?" for _ in expected)
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE name IN (" + placeholders + ")",
        tuple(expected),
    ).fetchall()
    return expected - {str(row[0]) for row in rows}


_BELIEF_SCHEMA_OBJECTS = {
    "belief_head", "belief_head_source", "belief_head_evidence",
    "belief_head_namespace_idx", "belief_head_source_source_idx",
    "belief_head_evidence_evidence_idx",
}


_TRAINING_CAPTURE_SCHEMA_OBJECTS = {
    "training_capture", "training_capture_state_idx", "training_capture_session_idx",
    "training_delivery_snapshot", "training_delivery_capture_idx",
    "training_capture_completion", "training_completion_evidence_idx",
    "training_capture_review", "training_review_evidence_idx",
    "training_export_snapshot_binding",
    "training_capture_observation", "training_observation_capture_idx",
    "training_capture_correlation", "training_capture_correlation_session_idx",
    "training_capture_closed_session",
}


def _ensure_purged_table(conn: sqlite3.Connection) -> None:
    """Create the additive purge deny-list table atomically (issue #255)."""
    if not _schema_objects_missing(conn, _PURGE_SCHEMA_OBJECTS):
        return
    savepoint = "zmem_purge_ddl"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        for ddl in _PURGE_SCHEMA_DDL:
            conn.execute(ddl)
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _ensure_belief_tables(conn: sqlite3.Connection) -> None:
    """Create the additive belief-head side tables atomically (issue #137).

    A failure at any DDL boundary must leave both the table set and the
    version marker byte-for-byte unchanged, so the whole block runs inside
    one transaction (or savepoint, when a caller transaction is open)."""
    if not _schema_objects_missing(conn, _BELIEF_SCHEMA_OBJECTS):
        return
    savepoint = "zmem_belief_ddl"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        for ddl in _BELIEF_SCHEMA_DDL:
            conn.execute(ddl)
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _ensure_training_capture_tables(conn: sqlite3.Connection) -> None:
    """Install Issue #135's local capture tables atomically.

    This must stay version-independent: a numbered migration would violate the
    v14 compatibility contract for automatic partial capture.
    """
    missing = _schema_objects_missing(conn, _TRAINING_CAPTURE_SCHEMA_OBJECTS)
    observation_columns: set[str] = set()
    if "training_capture_observation" not in missing:
        observation_columns = {
            str(row[1]) for row in conn.execute(
                "PRAGMA table_info(training_capture_observation)"
            ).fetchall()
        }
    observation_digest_missing = (
        "training_capture_observation" not in missing
        and "payload_sha256" not in observation_columns
    )
    if not missing and not observation_digest_missing:
        return
    # A v14 store created before independent reviews has all the original
    # capture objects but lacks this table.  Its old in-row reviewer flag did
    # not prove an independent transition, so it is intentionally not
    # grandfathered.  This runs only during that one additive upgrade.
    review_table_missing = "training_capture_review" in missing
    savepoint = "zmem_training_capture_ddl"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        for ddl in _TRAINING_CAPTURE_SCHEMA_DDL:
            conn.execute(ddl)
        # Recheck after acquiring the SQLite write barrier.  Direct callers of
        # this additive helper can otherwise both observe the missing column
        # and one loses the race on ALTER TABLE.
        current_columns = {
            str(row[1]) for row in conn.execute(
                "PRAGMA table_info(training_capture_observation)"
            ).fetchall()
        }
        observation_digest_missing = "payload_sha256" not in current_columns
        if observation_digest_missing:
            conn.execute(
                "ALTER TABLE training_capture_observation ADD COLUMN payload_sha256 TEXT"
            )
        # SQLite has no built-in SHA-256 scalar.  Backfill only this additive
        # integrity field while the one-time upgrade transaction owns the
        # schema, hashing the exact UTF-8 bytes retained in SQLite.
        rows = conn.execute(
            "SELECT observation_id, payload FROM training_capture_observation "
            "WHERE payload IS NOT NULL AND payload_sha256 IS NULL"
        ).fetchall()
        for row in rows:
            digest = hashlib.sha256(str(row[1]).encode("utf-8")).hexdigest()
            conn.execute(
                "UPDATE training_capture_observation SET payload_sha256=? WHERE observation_id=?",
                (digest, row[0]),
            )
        if review_table_missing:
            conn.execute(
                "UPDATE training_capture_completion SET reviewer_confirmed=0 "
                "WHERE reviewer_confirmed<>0"
            )
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _migrate_v14(conn: sqlite3.Connection) -> None:
    """Create evidence side tables and advance the version atomically.

    Unlike the historical migration blocks, v14 is intentionally one
    transaction: a failure at any DDL boundary must leave both the table set
    and the version marker byte-for-byte unchanged.  A savepoint preserves an
    already-open caller transaction; normal migration owns and commits its
    own transaction.
    """
    savepoint = "zmem_v14_evidence"
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    else:
        conn.execute(f"SAVEPOINT {savepoint}")
    try:
        for ddl in _EVIDENCE_SCHEMA_DDL:
            conn.execute(ddl)
        conn.execute(
            "UPDATE meta SET value='14' WHERE key=?",
            (SCHEMA_VERSION_KEY,),
        )
        if own_transaction:
            conn.commit()
        else:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        if own_transaction:
            conn.rollback()
        else:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            finally:
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise

def migrate(conn: sqlite3.Connection, *, track_content_norm: bool = True) -> tuple[float, bool]:
    """Versioned migration. Runs after init_db(). Idempotent and crash-safe.

    Each version block is guarded by a version check so it runs exactly once.
    DDL statements use IF (NOT) EXISTS so they are safe to repeat if a crash
    interrupts the migration before the version bump. The busy_timeout set in
    connect() serializes concurrent hook processes; the version guard makes
    the second one a no-op once the first commits.
    """
    row = conn.execute("SELECT value FROM meta WHERE key=?",
                       (SCHEMA_VERSION_KEY,)).fetchone()
    ver = int(row[0]) if row else 1
    # Single source of refusal messaging: _schema_compat raises the
    # actionable RuntimeError (update hint / env override) on refuse.
    _schema_compat(ver, "store")
    if ver > SUPPORTED_SCHEMA_VERSION:
        # A store above this client's SUPPORTED version is NEVER this client's
        # to migrate, even when _schema_compat admitted it (forward-compat
        # window, or ZMEM_ALLOW_NEWER_SCHEMA=1): "proceed" means read/write on
        # the additive parts, not advance the store to a version whose
        # semantics the client does not carry (issue #175 makes this load-
        # bearing — the v16 entity rebuild is a constraint change, and the
        # simulated-older-client compat tests pin that the marker does not
        # move under an older-lineage client).
        return

    if ver < 2:
        # v2: ranking-support indexes + FTS trigger fix (stop write amplification).
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_confidence ON memory(confidence)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_ingestion ON memory(ingestion_ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_retrieval ON memory(retrieval_count)")
        # Replace the unguarded UPDATE trigger with one that only fires when
        # FTS-indexed columns (content, tags, namespace) actually change.
        # Without this, every telemetry UPDATE (retrieval_count bump on recall)
        # triggers a full FTS delete+reinsert of that row.
        conn.execute("DROP TRIGGER IF EXISTS memory_au")
        conn.execute(
            """
            CREATE TRIGGER memory_au AFTER UPDATE ON memory
            WHEN old.content IS NOT new.content
              OR old.tags IS NOT new.tags
              OR old.namespace IS NOT new.namespace
            BEGIN
                INSERT INTO memory_fts(memory_fts, rowid, content, tags, namespace)
                VALUES ('delete', old.rowid, old.content, old.tags, old.namespace);
                INSERT INTO memory_fts(rowid, content, tags, namespace)
                VALUES (new.rowid, new.content, new.tags, new.namespace);
            END
            """
        )
        conn.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
        conn.commit()

    if ver < 3:
        # v3: embedding columns + sqlite-vec virtual table for hybrid recall.
        # The vec0 table stores 384-dim float vectors keyed by memory_id.
        # Embeddings are optional — if onnxruntime/model is missing, the
        # embedding column stays NULL and recall degrades to FTS5-only.
        # Issue #506: a first open killed between these ALTERs and the stamp
        # left the columns committed with the stamp still at 2, so every later
        # open died on `duplicate column name: embedding`. Guard each add with
        # the table_info probe (the v6-v12 idiom): an interrupted block then
        # resumes on the next open instead of refusing forever. (An atomic
        # block is equally valid; the probe accepts both shapes.)
        _cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "embedding" not in _cols:
            conn.execute("ALTER TABLE memory ADD COLUMN embedding BLOB")
        if "embedding_model" not in _cols:
            conn.execute("ALTER TABLE memory ADD COLUMN embedding_model TEXT DEFAULT ''")
        if "embedded_at" not in _cols:
            conn.execute("ALTER TABLE memory ADD COLUMN embedded_at TEXT")

        # Try to create the vec0 virtual table. This requires sqlite-vec
        # to be loaded; if it fails, embedding features are disabled but
        # the rest of the system continues to work (FTS5-only recall).
        try:
            _load_vec(conn)
            _ensure_vec0(conn)
        except Exception:
            pass  # sqlite-vec not available — embeddings disabled

        conn.execute("UPDATE meta SET value='3' WHERE key='schema_version'")
        conn.commit()

    if ver < 4:
        # v4: consolidation provenance + supersede reason persistence.
        # Issue #506: same interrupted-block guard as v3 above.
        _cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "consolidated_at" not in _cols:
            conn.execute("ALTER TABLE memory ADD COLUMN consolidated_at TEXT")
        if "supersede_reason" not in _cols:
            conn.execute("ALTER TABLE memory ADD COLUMN supersede_reason TEXT DEFAULT ''")
        conn.execute("UPDATE meta SET value='4' WHERE key='schema_version'")
        conn.commit()

    if ver < 5:
        # v5: box-wide namespace re-key (PLAN.md §2b/§8, CRITIC BLOCKER 1).
        #
        # Old namespaces were `project:<basename>` (e.g. `project:opencode-swarm`),
        # which silently splits one project across multiple checkouts/worktrees
        # (see PLAN.md §1 — the same opencode-swarm remote checked out at both
        # E:\ZCode\opencode-swarm and E:\ClaudeCode\opencode-swarm-dev used to
        # resolve to two different namespaces). The new key is produced by
        # host.resolve_namespace() against each namespace's *live checkout
        # path* — never hand-typed — so it is guaranteed identical to what the
        # runtime derives for that same checkout (and any sibling worktree/
        # clone of the same remote).
        #
        # `source_ref` is `session:<id>` — the origin checkout is NOT
        # recoverable from stored data, so this explicit old-namespace ->
        # checkout-path map is unavoidable. If a mapped checkout is missing
        # from disk, refuse to guess: leave that namespace's rows untouched
        # and report it loudly, rather than fail the whole migration.
        #
        # Schema-gated (this whole block only runs when ver < 5) and built
        # entirely from a fresh recomputation each time it runs, so it is
        # both a no-op on immediate re-run (ver already 5) and reproducible
        # on a fresh v4 re-import at cutover (PLAN.md §10b). Namespaces this
        # pass has to skip (checkout absent) are NOT lost: the unconditional
        # _retry_pending_ns_migration() below picks them up on a later run,
        # which is why bumping schema_version here is safe.
        #
        # FB-031: the fence spans the rewrites AND this block's commit (the
        # version bump rides the same commit), so both knowledge sidecar
        # locks stay held through it. A fence-entry failure keeps the
        # refuse-and-retry contract: namespaces left unchanged, version
        # still advances, the retry pass re-attempts later. Lazy import:
        # rekey imports this module at top level.
        from storelib.rekey import (RekeyKnowledgeBusy,
                                    knowledge_rekey_fence,
                                    store_dir_from_conn)
        try:
            with knowledge_rekey_fence(store_dir_from_conn(conn)) as guard:
                migration_map = _rekey_namespaces(
                    conn, list(_load_ns_migration_checkouts()), guard=guard)
                # `user:global` and any unmapped namespace (e.g. `project:ZCode`,
                # a spurious parent-dir capture with no git remote of its own) are
                # deliberately left untouched.
                _record_ns_migration(conn, migration_map, merge=False)
                conn.execute("UPDATE meta SET value='5' WHERE key='schema_version'")
                conn.commit()
        except RekeyKnowledgeBusy as exc:
            print(
                "[zmem] ns migration WARNING: deferring the v5 re-key "
                "(knowledge coordination unavailable/busy; namespaces left "
                f"unchanged, the retry pass re-attempts them): {exc}",
                file=sys.stderr,
            )
            conn.execute("UPDATE meta SET value='5' WHERE key='schema_version'")
            conn.commit()

    if ver < 6:
        # v6: consolidation content-provenance (issue #19).
        #
        # consolidate() now PRESERVES information unique to an absorbed row by
        # appending it to the keeper's content and recording the absorbed id in
        # `merged_from` (previously the absorbed content was tombstoned and lost
        # from live recall). This column is the queryable provenance trail of
        # which rows were folded into a keeper.
        #
        # init_db() (which runs before migrate() on a fresh store) ALREADY
        # creates this column and sets schema_version=1, so on a fresh store
        # migrate() runs every version block 1->6 and this ALTER would hit an
        # existing column. Guard with a table_info probe so the ALTER is a true
        # no-op when the column already exists (idempotent on re-migrate too).
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "merged_from" not in cols:
            conn.execute("ALTER TABLE memory ADD COLUMN merged_from TEXT")
        conn.execute("UPDATE meta SET value='6' WHERE key='schema_version'")
        conn.commit()

    if ver < 7:
        # v7 (issue #21): passive surface telemetry.
        #
        # Hook-driven recall passes `--no-bump` and never advanced retrieval_count, so the
        # ONLY usefulness signal (retrieval_count) was biased toward explicit/manual use and
        # promote/prune decisions rested on incomplete data. Add surfaced_count/last_surfaced,
        # the counter that passive (`--no-bump`) recall IS allowed to advance. Same pattern as
        # the v6 block above: init_db() already creates these columns on a fresh store (and sets
        # schema_version=1, so migrate() walks 1->7), so guard the ALTER with a table_info probe
        # to keep it a true no-op when they already exist (idempotent on re-migrate too).
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "surfaced_count" not in cols:
            conn.execute("ALTER TABLE memory ADD COLUMN surfaced_count INTEGER NOT NULL DEFAULT 0")
        if "last_surfaced" not in cols:
            conn.execute("ALTER TABLE memory ADD COLUMN last_surfaced TEXT")
        conn.execute("UPDATE meta SET value='7' WHERE key='schema_version'")
        conn.commit()

    if ver < 8:
        # v8 (issue #39 E4): indexed content_norm for O(log N) exact-match dedup,
        # replacing the O(n^2) per-row Python normalize/compare that ran in
        # degraded (no-embeddings) mode. The column is populated in APPLICATION
        # code (not a SQL GENERATED column — SQLite can't replicate Python's
        # Unicode-aware .lower() + \s+ collapse). Backfill walks existing rows in
        # batches so a large store does not hold an exclusive write lock for one
        # giant UPDATE (concurrent hook writers would get SQLITE_BUSY). The
        # version bump happens AFTER the backfill so a crash mid-backfill re-runs
        # on the next start (a half-backfilled v8 store would leave NULL
        # content_norms that the indexed dedup lookup would miss).
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "content_norm" not in cols:
            conn.execute("ALTER TABLE memory ADD COLUMN content_norm TEXT")
        batch_size = 500
        while True:
            rows = conn.execute(
                "SELECT rowid, content FROM memory WHERE content_norm IS NULL LIMIT ?",
                (batch_size,),
            ).fetchall()
            if not rows:
                break
            conn.executemany(
                "UPDATE memory SET content_norm=? WHERE rowid=?",
                [(_normalize_content(r["content"]), r["rowid"]) for r in rows],
            )
            conn.commit()
        # PR #491 review (N-02): the predicate now references source_ref —
        # a hand-built store can carry content_norm without source_ref, and
        # an unconditional CREATE fails "no such column" mid-migrate. Skip
        # the index here when source_ref is absent (the migrate-tail ensure
        # creates it once both columns exist, mirroring the init_db guard).
        if "source_ref" in cols:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_content_norm "
                "ON memory(namespace, content_norm) "
                "WHERE superseded_at IS NULL "
                "AND (source_ref IS NULL OR source_ref NOT LIKE 'knowledge:%')"
            )
        conn.execute("UPDATE meta SET value='8' WHERE key='schema_version'")
        conn.commit()

    if ver < 9:
        # v9 (issue #59): append-only knowledge-update lineage — valid_until,
        # update_of, taint. Same idempotent pattern as v6/v7/v8: init_db()
        # already creates these on a fresh store (and sets schema_version=1, so
        # migrate() walks 1->9 and the ALTERs below are table_info-probe no-ops
        # there); on a legacy pre-v9 store the probes guard the ALTERs so a
        # re-run (or a fresh-store walk) never double-adds.
        cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "valid_until" not in cols:
            conn.execute(
                "ALTER TABLE memory ADD COLUMN valid_until TEXT NOT NULL DEFAULT ''"
            )
        if "update_of" not in cols:
            conn.execute(
                "ALTER TABLE memory ADD COLUMN update_of TEXT NOT NULL DEFAULT ''"
            )
        if "taint" not in cols:
            conn.execute(
                "ALTER TABLE memory ADD COLUMN taint TEXT NOT NULL DEFAULT "
                "'trusted_internal' CHECK (taint IN "
                "('trusted_internal','untrusted_tool','untrusted_web'))"
            )
        # Backfill valid_until from superseded_at for rows tombstoned under a
        # pre-v9 schema: point-in-time as-of DROPS the superseded_at filter (a
        # historically-superseded row may have been valid at that instant), so
        # a tombstoned row with empty valid_until would otherwise be "valid at
        # every T" and resurrect at as-of. Setting valid_until=superseded_at
        # makes the row's validity interval end exactly when it was tombstoned.
        conn.execute(
            "UPDATE memory SET valid_until=superseded_at "
            "WHERE superseded_at IS NOT NULL AND valid_until=''"
        )
        # Backfill taint from signal (issue #59, 4.7): the write-time default
        # is TRUSTED for grounded signals and untrusted_tool for `none`. A
        # legacy row must not keep the column's blanket 'trusted_internal'
        # default when a same-content row written post-v9 would derive
        # untrusted_tool — same row, same trust, regardless of when it landed.
        # Unconditional recompute is idempotent (recomputes to the same value).
        trusted_sigs = ','.join('?' * len(TAINT_TRUSTED_SIGNALS))
        conn.execute(
            f"UPDATE memory SET taint=CASE WHEN signal IN ({trusted_sigs}) "
            f"THEN 'trusted_internal' ELSE 'untrusted_tool' END",
            list(TAINT_TRUSTED_SIGNALS),
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_time "
            "ON memory(namespace, valid_from, valid_until)"
        )
        conn.execute("UPDATE meta SET value='9' WHERE key='schema_version'")
        conn.commit()

    if ver < 10:
        # v10 (issue #60): entity identity tables + backfill. Same idempotent
        # pattern as v6/v7/v8/v9: init_db() already creates these tables on a
        # fresh store (CREATE TABLE IF NOT EXISTS here is a no-op there); on a
        # legacy pre-v10 store this block is the one that creates them. The
        # backfill then re-runs the deterministic extractor over EVERY memory
        # row — tombstoned rows included, because --as-of recall reaches
        # historical rows through the entity lane's temporal predicate, so
        # history must carry its links. Without the backfill every migrated
        # store would have a permanently empty entity table and the third RRF
        # lane would be dead on arrival — the exact "unused table" the issue
        # forbids. Memory rows themselves are never touched (lossless).
        # Version bump AFTER the backfill (v8 pattern): a crash mid-backfill
        # re-runs it on next open, and INSERT OR IGNORE links make the re-run
        # an exact no-op. The extractor import is local because entity.py
        # imports this module (no import cycle at runtime).
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS entity (
                id             TEXT PRIMARY KEY,
                kind           TEXT NOT NULL
                    CHECK (kind IN (""" + _entity_ddl_sql() + """)),
                canonical_name TEXT NOT NULL,
                created_at     TEXT NOT NULL,
                updated_at     TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS entity_alias (
                entity_id  TEXT NOT NULL,
                alias_norm TEXT NOT NULL,
                UNIQUE(alias_norm)
            );
            CREATE INDEX IF NOT EXISTS idx_entity_alias_entity
                ON entity_alias(entity_id);
            CREATE TABLE IF NOT EXISTS memory_entity (
                memory_id TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                role      TEXT NOT NULL DEFAULT 'mentions',
                UNIQUE(memory_id, entity_id)
            );
            CREATE INDEX IF NOT EXISTS idx_memory_entity_entity
                ON memory_entity(entity_id);
        """)
        from storelib.entity import backfill_entities
        backfill_entities(conn)
        conn.execute("UPDATE meta SET value='10' WHERE key='schema_version'")
        conn.commit()

    if ver < 11:
        # v11 (issue #61): associative links + trust_score. Same idempotent
        # pattern as v8/v9/v10: init_db() already creates the table/column on
        # a fresh store (the executescript below is a no-op there); on a
        # legacy pre-v11 store this block is the one that creates them. NO
        # link backfill runs here — links accumulate from new writes, and the
        # phase-7 `organize` command owns bulk backfill (issue #61 "Blocks").
        # The one data change is the lossless merged_from normalization pass
        # (issue #61, 6.6): "a,b,a" -> "a,b" (first-seen order, no id lost),
        # so the de-duplicated-list invariant holds even for stores whose
        # history predates the fix. Version bump AFTER the pass (v8 pattern):
        # a crash mid-pass re-runs it; the helper is idempotent.
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS memory_link (
                src_id     TEXT NOT NULL,
                dst_id     TEXT NOT NULL,
                relation   TEXT NOT NULL
                    CHECK (relation IN ('related','supports','contradicts',
                                        'updates','extends','derives')),
                score      REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL,
                UNIQUE(src_id, dst_id, relation),
                CHECK (src_id != dst_id)
            );
            CREATE INDEX IF NOT EXISTS idx_memory_link_src ON memory_link(src_id);
            CREATE INDEX IF NOT EXISTS idx_memory_link_dst ON memory_link(dst_id);
        """)
        v11_cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "trust_score" not in v11_cols:
            conn.execute(
                "ALTER TABLE memory ADD COLUMN trust_score REAL NOT NULL DEFAULT 1.0"
            )
        from storelib.consolidate import _dedupe_merged_from
        for r in conn.execute(
            "SELECT rowid, merged_from FROM memory "
            "WHERE merged_from IS NOT NULL AND merged_from != ''"
        ).fetchall():
            cleaned = _dedupe_merged_from(r["merged_from"])
            if cleaned != r["merged_from"]:
                conn.execute(
                    "UPDATE memory SET merged_from=? WHERE rowid=?",
                    (cleaned, r["rowid"]),
                )
        conn.execute("UPDATE meta SET value='11' WHERE key='schema_version'")
        conn.commit()

    if ver < 12:
        # v12 (issue #64): Voyager usage-feedback counters. Same idempotent
        # pattern as v8/v9/v10/v11: init_db() already adds both columns on a
        # fresh store (the CREATE TABLE carries them); on a legacy pre-v12
        # store this block is the one that ALTERs them in. NO backfill beyond
        # the DEFAULT 0 (spec: "Default 0 on migrate") and NO side effects —
        # the trust floor drop is applied only by the live `feedback` CLI when
        # a row's violated_count crosses to 2, never retroactively here.
        v12_cols = {row[1] for row in conn.execute("PRAGMA table_info(memory)")}
        if "applied_count" not in v12_cols:
            conn.execute(
                "ALTER TABLE memory ADD COLUMN applied_count INTEGER NOT NULL DEFAULT 0"
            )
        if "violated_count" not in v12_cols:
            conn.execute(
                "ALTER TABLE memory ADD COLUMN violated_count INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute("UPDATE meta SET value='12' WHERE key='schema_version'")
        conn.commit()

    if ver < 13:
        # v13 (issue #65, 10.7): episodes as real storage. Purely ADDITIVE —
        # two new tables + one index, no `memory` column changes, no backfill,
        # no data rewrite (safe on a large production store: worst case is two
        # empty CREATE TABLE IF NOT EXISTS statements). init_db() creates the
        # same tables on a fresh store; this block is the legacy-store path.
        # `episode` is a CONTAINER, not a memory type — it is deliberately NOT
        # in ALLOWED_TYPES (out-of-scope list, issue #65). ended_at and
        # summary_memory_id use the store's empty-TEXT idiom (like valid_until)
        # rather than NULL so predicates never need IS NULL/'' duals.
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS episode (
                id                 TEXT PRIMARY KEY,
                namespace          TEXT NOT NULL,
                started_at         TEXT NOT NULL,
                ended_at           TEXT NOT NULL DEFAULT '',
                summary_memory_id  TEXT NOT NULL DEFAULT '',
                token_count        INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_episode_ns
                ON episode(namespace, started_at);
            CREATE TABLE IF NOT EXISTS episode_memory (
                episode_id  TEXT NOT NULL,
                memory_id   TEXT NOT NULL,
                added_at    TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (episode_id, memory_id)
            );
            CREATE INDEX IF NOT EXISTS idx_episode_memory_mem
                ON episode_memory(memory_id);
            """
        )
        conn.execute("UPDATE meta SET value='13' WHERE key='schema_version'")
        conn.commit()

    if ver < 14:
        # v14 (issue #169 / #183 Wave A): evidence is additive side storage.
        # Keep its DDL out of init_db(): opening an existing v13 store must not
        # pre-create any v14 table before this atomic versioned transaction.
        _migrate_v14(conn)

    if ver < 15:
        # v15 (issue #173): `memory_expiry` is additive side storage, same
        # discipline as v14 — DDL lives only here, never in init_db(), so a
        # failed migration rolls back the table set, index set, and version
        # marker together (AC6).
        _migrate_v15(conn)

    if ver < 16:
        # v16 (issue #175): entity kinds v2 — a CONSTRAINED-TABLE rebuild, not
        # an additive bump. The v15 forward-compat window deliberately does not
        # cover it (a changed CHECK is not valid on an older client's SQL), so
        # v15 clients refuse a v16 store and this branch is the only path to 16.
        _migrate_v16(conn)

    if ver < 17:
        # v17 (issue #179, PR #385 review F-1/PRR-006, 2026-10-18): stamp-only
        # advance for the entity_card type — no DDL, no data change; the bump
        # exists so pre-0.107 clients refuse the store loudly (upgrade-
        # required) instead of silently blacking out on card rows.
        _migrate_v17(conn)

    if ver < 18:
        # v18 (issue #178, PR #382): additive `memory_occurrence` side table +
        # range index — same discipline as v14/v15: the DDL lives only here, so
        # a failed migration rolls back the table set, index set, and version
        # marker together (Schema18MigrationTest pins the atomicity).
        #
        # RENUMBERED from 17 during the rebase onto main. Sibling #385 already
        # owns 17 with a STAMP-ONLY migration, so keeping the number would
        # have made this block unreachable on every store a released client had
        # stamped — `memory_occurrence` never created, `ALLOWED_TYPES`
        # accepting `event`, and the first `add --type event` dying on a
        # missing table. Two definitions behind one integer is precisely what
        # the version gate exists to prevent.
        _migrate_v18(conn)

    # Issue #288 (Workstream T PR 9): the op-queue idempotency table —
    # additive, v18-template discipline.
    if ver < 19:
        _migrate_v19(conn)
    if ver < 20:
        _migrate_v20(conn)
    if ver < 21:
        _migrate_v21(conn)

    # Version-independent evidence-first lookup index: this repairs existing
    # v14 stores without a version bump and is idempotent on every open.
    _ensure_evidence_lookup_index(conn)

    # Version-INDEPENDENT (issue #489): the content_norm partial index's
    # predicate must carry the knowledge-ref exclusion the four re-rank
    # window queries filter on — without it the exclusion post-filters
    # outside the index and a (namespace, content_norm) group dominated by
    # knowledge-ref rows costs an O(group) row-fetch walk per query.
    # Stores created before this predicate landed carry the narrower index
    # at the same schema stamp, so this repair inspects sqlite_master on
    # every open and rebuilds only the
    # old shape — the _ensure_evidence_lookup_index discipline: idempotent
    # steady state, savepoint-atomic, no version bump.
    _ensure_content_norm_index(conn)

    # The tracked lane replaces both legacy one-time sweeps and the post-stamp
    # full scan. Keep other schema work available for explain without touching
    # dirty markers or advancing a pending normalization pass.
    norm_timing = _heal_content_norms_incremental(conn) if track_content_norm else (0.0, False)

    # Version-INDEPENDENT (issue #137): additive belief-head side tables.
    # Version-independent on purpose — SUPPORTED_SCHEMA_VERSION does not move,
    # so older clients keep their additive-window contract; the IF NOT EXISTS
    # block is idempotent and atomic (see _ensure_belief_tables).
    _ensure_belief_tables(conn)
    _ensure_purged_table(conn)
    _ensure_training_capture_tables(conn)

    # Version-INDEPENDENT: retry any old-style namespace the v5 pass had to
    # skip. See _retry_pending_ns_migration for why this cannot live behind the
    # version gate.
    _retry_pending_ns_migration(conn)
    return norm_timing

def _load_vec(conn: sqlite3.Connection) -> None:
    """Load the native extension from the optional sqlite-vec wheel."""
    # The Python wrapper imports NumPy for array registration. SQLite can
    # load the wheel's vec0 library directly without starting BLAS workers.
    package = find_spec("sqlite_vec")
    if package is None:
        raise ImportError("the sqlite-vec package is not installed")
    if package.origin is None or package.submodule_search_locations is None:
        raise RuntimeError("the sqlite-vec package has no loadable wheel location")
    extension = Path(package.origin).parent / "vec0"
    conn.enable_load_extension(True)
    try:
        conn.load_extension(str(extension))
    finally:
        conn.enable_load_extension(False)

def _normalize_content(s: str) -> str:
    """Alias of schema_meta.normalize_content — kept because every writer
    and several tests import THIS name from this module. The implementation
    moved to schema_meta (issue #63 critic round C5) so embed_profiles' fake
    embedder hashes the identical canonical form without importing this
    module.
    """
    return normalize_content(s)

def _parse_iso_to_epoch(ts: str) -> float:
    """Parse an ISO-8601 UTC timestamp to epoch seconds. Returns 0 on failure.

    Issue #327 (absorbed by #174): fractional-second forms
    (``...T23:59:59.5Z``) are blessed by the #173 writer, which preserves
    them verbatim, so they must resolve to their true instant — not
    collapse to 0.0 the way the whole-second-only ``strptime`` did.

    PR #341 review (PRR-004/005/026) — three hardening rules, each
    restoring a contract this widening would otherwise have broken:

    1. TOTAL FUNCTION: every failure mode (non-str, malformed string,
       out-of-range date) degrades to 0.0. The old ``strptime`` form raised
       TypeError on non-str input; the new ``fromisoformat`` form raises
       AttributeError on non-str and ValueError only on unparseable
       strings — neither was in the old guard. This helper is called from
       ~15 sites repo-wide (backup, organize, pages, sync's skew clamp,
       every recall lane), almost none of them the expiry feature, so a
       raised exception here aborts unrelated commands.
    2. NAIVE VALUES READ AS UTC: ``datetime.timestamp()`` on a naive
       datetime resolves in the HOST's local timezone, which would make
       every consumer machine-TZ dependent. ``recall._now_epoch`` already
       pins naive to UTC; this helper now matches that convention.
    3. NON-TZ-BEARING FORMS are still accepted for the instant value, but
       (2) makes them deterministic rather than local.
    """
    if not isinstance(ts, str):
        return 0.0
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except (OSError, OverflowError, ValueError):
        # Pre-1970 / far-future dates raise on Windows (Errno 22) and can
        # overflow on any platform; both mean "no usable instant".
        return 0.0

def _as_of_temporal_predicate(as_of: str | None, alias: str = "") -> tuple[str, list]:
    """Build the as-of validity predicate for one recall lane (issue #59, 4.4).

    Returns ``(sql_clause, params)``. ``as_of=None`` returns ``("", [])`` — the
    caller KEEPS its hard ``superseded_at IS NULL`` filter (default recall is
    "as of now": live rows only). When ``as_of`` is set, the caller must also
    DROP that hard filter: a historically-superseded row can be valid at an
    instant before its tombstone, and the issue's point-in-time contract is to
    return rows that were valid at that instant.

    Validity-interval semantics (matching the write path): ``valid_from`` is
    INCLUSIVE (the row is born at valid_from) and ``valid_until`` is EXCLUSIVE
    (the row expires at valid_until, so it is still valid at any T strictly
    before valid_until). Empty valid_until means "never expires".

    ``alias`` prefixes the column names (e.g. ``m`` for the FTS lane that
    joins ``memory m``); the other lanes reference the bare table and pass ``""``.
    """
    if not as_of:
        return "", []
    prefix = f"{alias}." if alias else ""
    return (
        f" AND ({prefix}valid_from = '' OR {prefix}valid_from <= ?) "
        f"AND ({prefix}valid_until = '' OR {prefix}valid_until > ?) ",
        [as_of, as_of],
    )

GLOBAL_NAMESPACE = "user:global"
