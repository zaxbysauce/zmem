#!/usr/bin/env python3
"""Cold-start transcript mining for zmem (issue #48, PR 3/4 of the
claude-reflect port).

Walks a box's existing Claude Code transcripts (~/.claude/projects/**/*.jsonl)
so store.py's `mine-history` subcommand can produce a single merged candidate
report (corrections + rejections + error_patterns) for an agent to REVIEW
before anything enters the store. Read-only against transcripts AND the store;
under `--queue`, the caller writes the #47 review queue and compact progress
checkpoints in the store data directory.

This module owns DISCOVERY + FOLDERING + DEDUP + QUEUE-SYNTHESIS. It never
imports store.py (avoids a cycle: store.py imports this module). The concrete
per-file extraction is orchestrated by store.py's `mine-history` using the
existing #46 extractors (corrections.extract_user_messages + store's
`_failures_from_transcript`); this module receives the shape lists it and
merges/dedupes/queues them.

Host input surface is Claude Code transcripts only by design (zmem host
matrix). Stdlib-only, Python 3.11+, cross-platform (Windows CI). Untrusted
transcript text is sanitized/truncated by the caller before queue synthesis.
"""

from __future__ import annotations

import codecs
import json
import hashlib
import os
import re
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import List, Optional, Tuple

# Claude Code's transcript root (only host with a CC-shape substrate we read).
DEFAULT_TRANSCRIPT_DIR = "~/.claude/projects"


def _checkpoint_identity(transcript: Path, session: str) -> tuple[str, str, Path]:
    normalized = Path(transcript).resolve().as_posix()
    session_hash = hashlib.sha256(str(session).encode("utf-8")).hexdigest()[:32]
    path_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return normalized, str(session), Path(
        f"{session_hash}-{path_hash}.json"
    )


def _empty_checkpoint(transcript: Path, session: str) -> dict:
    normalized, session_value, _ = _checkpoint_identity(transcript, session)
    return {
        "session": session_value,
        "transcript": normalized,
        "offset": 0,
        "prefix_sha256": hashlib.sha256(b"").hexdigest(),
        "chunk_id": "0",
    }


def _retry_denied(operation):
    """Retry a file that Windows denies while another process has it open.

    Same bounds as ``closeout_request._retry_fs``; this module stays
    stdlib-only. The last denial is raised.
    """
    for attempt in range(1, 7):
        try:
            return operation()
        except PermissionError:
            time.sleep(0.04 * attempt)
    return operation()


def _progress_fields(state: dict) -> dict:
    """The optional checkpoint fields, validated; absent when empty.

    ``pending`` counts error types still below ``--min-count``. A transcript
    whose offset is held back because ``--limit`` cut some also has
    ``offered`` (hashes of corrections already offered) and ``counted`` (errors
    of each type already part of an offered pattern, with the length and
    digest of the bytes they were counted in), and ``held`` (set even when
    nothing was offered). None stores transcript text.
    """
    fields: dict = {}
    for name in ("pending", "counted"):
        stored = state.get(name)
        if not isinstance(stored, dict):
            continue
        counts = {
            key: value
            for key, value in stored.items()
            if re.fullmatch(r"[a-z0-9_]{1,64}", str(key))
            and isinstance(value, int) and not isinstance(value, bool)
            and 0 < value <= 2 ** 53  # a larger one is not a real count
        }
        if counts:
            fields[name] = counts
    end, digest = state.get("counted_offset"), state.get("counted_sha256")
    if (isinstance(end, int) and not isinstance(end, bool) and end >= 0
            and isinstance(digest, str)
            and re.fullmatch(r"[0-9a-f]{64}", digest)):
        fields.update(counted_offset=end, counted_sha256=digest)
    if "counted" not in fields or "counted_offset" not in fields:
        for name in ("counted", "counted_offset", "counted_sha256"):
            fields.pop(name, None)
    offered = state.get("offered")
    if isinstance(offered, list):
        hashes = [h for h in offered
                  if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{16}", h)]
        if hashes:
            fields["offered"] = hashes
    if state.get("held") is True:
        fields["held"] = True
    return fields


def read_suffix_checkpoint(root: Path, transcript: Path, session: str,
                           retry: bool = True) -> dict:
    """Return the validated incremental-mining checkpoint for one transcript.

    Missing, malformed, mismatched, or negative-offset state is treated as an
    initial read. A checkpoint that exists and cannot be read raises
    ``OSError``: an initial read would offer everything again. ``retry=False``
    tries a denied file once. The returned dict always has the stable key order
    required by the on-disk contract.
    """
    fallback = _empty_checkpoint(transcript, session)
    normalized, session_value, filename = _checkpoint_identity(transcript, session)
    path = Path(root) / "history-checkpoints" / filename
    try:
        def read():
            return path.read_text(encoding="utf-8")
        raw = json.loads(_retry_denied(read) if retry else read())
        if not isinstance(raw, dict):
            return fallback
        offset = raw.get("offset")
        if (
            raw.get("session") != session_value
            or raw.get("transcript") != normalized
            or not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 0
            or not isinstance(raw.get("prefix_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", raw["prefix_sha256"])
            or not isinstance(raw.get("chunk_id"), str)
        ):
            return fallback
        return dict({
            "session": session_value,
            "transcript": normalized,
            "offset": offset,
            "prefix_sha256": raw["prefix_sha256"],
            "chunk_id": raw["chunk_id"] or "0",
        }, **_progress_fields(raw))
    except (FileNotFoundError, NotADirectoryError, UnicodeError, ValueError,
            TypeError, RecursionError):
        return fallback


def _latest_chunk(text: str) -> tuple[str, int]:
    latest = "0"
    start = 0
    position = 0
    # Only LF delimits JSONL records; str.splitlines() also breaks on U+2028.
    for line in re.split(r"(?<=\n)", text):
        try:
            obj = json.loads(line)
        except (TypeError, ValueError, RecursionError):
            obj = None
        chunk = obj.get("chunk_id") if isinstance(obj, dict) else None
        if chunk not in (None, ""):
            chunk = str(chunk)
            if chunk != latest:
                latest = chunk
                start = position
        position += len(line.encode("utf-8"))
    return latest, start


def mine_transcript_suffix(transcript: Path, checkpoint: dict) -> tuple[str, dict]:
    """Read only bytes not safely covered by ``checkpoint``.

    UTF-8 is intentionally strict. Shrink, prefix mutation, and a new top-level
    chunk reset the read boundary; a chunk reset starts at the first record of
    the newest chunk rather than replaying older compacted chunks.
    """
    path = Path(transcript)
    raw = path.read_bytes()
    data = strict_records(raw)
    text = data.decode("utf-8")
    latest_chunk, chunk_start = _latest_chunk(text)
    try:
        offset = int(checkpoint.get("offset", 0))
    except (AttributeError, TypeError, ValueError):
        offset = 0
    offset = max(0, offset)
    stored_digest = checkpoint.get("prefix_sha256", "") \
        if isinstance(checkpoint, dict) else ""
    stored_chunk = checkpoint.get("chunk_id", "0") \
        if isinstance(checkpoint, dict) else "0"

    # An older checkpoint may cover a half-written last record, past the end
    # of ``data``, so it is verified against the whole file.
    if len(raw) < offset:
        start = 0
    elif hashlib.sha256(raw[:offset]).hexdigest() != stored_digest:
        start = 0
    else:
        start = min(offset, len(data))
        # A position inside a record (older clients stored the file length)
        # goes back to the start of that record.
        if (start and data[start - 1:start] != b"\n"
                and raw[start:start + 1] not in (b"", b"\r", b"\n")):
            start = data.rfind(b"\n", 0, start) + 1
    resumed = start
    held = _progress_fields(checkpoint)
    # A held transcript still owes its older chunks: skip nothing.
    if str(stored_chunk or "0") != latest_chunk and not held.get("held"):
        start = chunk_start

    suffix = data[start:].decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    next_state = {
        "session": str(checkpoint.get("session", "")) if isinstance(checkpoint, dict) else "",
        "transcript": str(checkpoint.get("transcript", path.resolve().as_posix()))
        if isinstance(checkpoint, dict) else path.resolve().as_posix(),
        "offset": len(data),
        "prefix_sha256": hashlib.sha256(data).hexdigest(),
        "chunk_id": latest_chunk,
        # Not persisted: where this read began, for a caller that must hold
        # the offset back.
        "resume_offset": start,
        "resume_sha256": hashlib.sha256(data[:start]).hexdigest(),
    }
    # "counted" describes a held window: it applies only while this read
    # starts where that one did and the bytes it counted are unchanged.
    end = held.get("counted_offset")
    if (end is not None and start == offset and end <= len(data)
            and hashlib.sha256(data[:end]).hexdigest()
            == held["counted_sha256"]):
        next_state["counted"] = held["counted"]
    # Stored counts stay valid only while nothing they counted is read again.
    if resumed and start >= resumed:
        kept = _progress_fields(checkpoint).get("pending")
        if kept:
            next_state["pending"] = kept
    return suffix, next_state


def complete_records(data: bytes) -> bytes:
    """``data`` without a last record that is still being written.

    A last line with no newline counts as complete when it is a whole JSON
    object: no proper prefix of an object parses.
    """
    end = data.rfind(b"\n") + 1
    try:
        if isinstance(json.loads(data[end:].decode("utf-8")), dict):
            return data
    except (ValueError, RecursionError):
        pass
    return data[:end]


def strict_records(raw: bytes) -> bytes:
    """The complete records of a transcript.

    Raises ``UnicodeDecodeError`` when any byte is not UTF-8. A character cut
    in half at the end is only a record that is still being written.
    """
    codecs.getincrementaldecoder("utf-8")().decode(raw)
    return complete_records(raw)


def _is_readable_turn(record: dict) -> bool:
    """True when the extractors can read something from this record."""
    if isinstance(record.get("toolUseResult"), str):
        return True  # a tool rejection can stand here, with no message
    message = record.get("message")
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    return isinstance(content, list) and any(
        isinstance(block, dict) for block in content)


def count_turns(transcript) -> Tuple[int, int]:
    """``(turns read, lines skipped)`` for one whole Claude Code transcript.

    The whole file, also the part before the checkpoint: the counts say
    whether the file can be read, not what is new in it.
    """
    try:
        raw = Path(transcript).read_bytes()
    except OSError:
        return 0, 0
    try:
        data = strict_records(raw)
    except UnicodeError:
        # The miner refuses the whole file.
        return 0, sum(1 for line in raw.split(b"\n") if line.strip())
    turns = skipped = 0
    for line in data.split(b"\n"):
        if not line.strip():
            continue
        try:
            record = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            record = None
        kind = record.get("type") if isinstance(record, dict) else None
        if not isinstance(kind, str) or not kind:
            skipped += 1
        elif kind in ("user", "assistant"):
            if _is_readable_turn(record):
                turns += 1
            else:
                skipped += 1
    return turns, skipped


def _acquire_checkpoint_lock(lock: Path, timeout: float = 3.0) -> int:
    deadline = time.monotonic() + timeout
    while True:
        try:
            return os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except (FileExistsError, PermissionError) as exc:
            # Windows denies access while the last owner's delete completes.
            try:
                if time.time() - lock.stat().st_mtime > 60:
                    lock.unlink()
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                if isinstance(exc, PermissionError):
                    raise
                raise TimeoutError("history checkpoint lock unavailable")
            time.sleep(0.01)


def _state_matches_transcript(transcript: Path, state: dict) -> bool:
    """Return whether *state* describes a prefix of the transcript's bytes.

    A confirmed shrink may move a persisted checkpoint backward. Ordinary
    stale concurrent writers may not: the persisted state still matches the
    current transcript, so progress stays monotonic.
    """

    try:
        offset = int(state.get("offset", -1))
        data = Path(transcript).read_bytes()
        if offset < 0 or offset > len(data):
            return False
        # A position inside a record is not a valid one (older clients).
        if (0 < offset < len(data) and data[offset - 1:offset] != b"\n"
                and data[offset:offset + 1] not in (b"\r", b"\n")):
            return False
        return (hashlib.sha256(data[:offset]).hexdigest()
                == str(state.get("prefix_sha256", "")))
    except (OSError, TypeError, ValueError):
        return False


def _run_result(state: dict) -> dict:
    """What the run that built ``state`` read and offered.

    ``mine-history`` passes it as ``state["run"]``: the bytes it read, its
    offered hashes, the errors it used in patterns (``carried`` from its
    checkpoint, ``fresh`` from those bytes) and ``read_part``, which gives the
    hashes and the error counts in the bytes it is given. For a bare state only
    the stored fields are known; ``end`` is None when it is not known.
    """
    if "run" in state:
        return state["run"]
    end, digest = state["offset"], state["prefix_sha256"]
    if state.get("held"):
        end, digest = state.get("counted_offset"), state.get("counted_sha256")
    return {"start": state["offset"], "end": end, "end_sha256": digest,
            "offered": state.get("offered", []),
            "counted": state.get("counted", {}), "carried": {}, "fresh": {}}


def _verified_prefix(transcript: Path, offset: int, digest: str) -> bytes:
    """The first ``offset`` bytes, or none when they are not those of ``digest``.

    One read: the caller must take what it needs from the returned bytes. The
    transcript can be rewritten at any time.
    """
    try:
        data = Path(transcript).read_bytes()[:offset]
    except OSError:
        return b""
    return data if hashlib.sha256(data).hexdigest() == digest else b""


def _combine_runs(transcript: Path, current: dict, state: dict) -> dict:
    """The checkpoint after ``state``, built without knowledge of ``current``.

    Two runs overlapped. One position is kept, and what the other run offered
    after that position is added, so that the next run reads those bytes again
    and offers only the rest. In doubt a correction is offered again, never
    lost.
    """
    run = _run_result(state)
    read_part = run.get("read_part")
    if read_part and not _state_matches_transcript(transcript, {
            "offset": run["end"], "prefix_sha256": run["end_sha256"]}):
        return current  # that run read other bytes
    left = Counter(current.get("pending"))
    left.subtract(run["carried"])
    if run["start"] < current["offset"]:  # else ``current`` never saw them
        left.subtract(run["fresh"])
    left = +left
    if (state["offset"] >= current["offset"] and not left
            and not state.get("pending")
            and not state.get("held") and not current.get("held")):
        return state  # both runs are complete, the furthest one wins
    kept = current
    if (state.get("held") and state["offset"] < current["offset"]
            and state["chunk_id"] != current["chunk_id"]):
        # ``current`` skipped older chunks, and this run still owes them.
        kept, run = state, _run_result(current)
        left = Counter(state.get("pending"))
        if read_part and not current.get("held"):
            # A complete checkpoint stores no hashes. All that its newest
            # chunk holds was offered.
            data = _verified_prefix(
                transcript, current["offset"], current["prefix_sha256"])
            newest = _latest_chunk(data.decode("utf-8"))[1]
            run["offered"] = read_part(data[newest:])[0]
    merged = {key: value for key, value in kept.items()
              if key in _empty_checkpoint(transcript, "")}
    if left:
        merged["pending"] = dict(left)
    counted = [_progress_fields(kept)]
    offered = set(kept.get("offered", []))
    held = bool(kept.get("held"))
    if run["end"] is None or run["end"] > kept["offset"]:
        held = True
        offered |= set(run["offered"])
        used = run["counted"]
        if run["start"] < kept["offset"]:
            # Its counts start too early. A pattern uses every error of its
            # type, so count those after the kept position.
            after = read_part(_verified_prefix(
                transcript, run["end"], run["end_sha256"])[kept["offset"]:]
            )[1] if read_part else {}
            used = {etype: after[etype] for etype in after
                    if etype in run["carried"] or etype in run["fresh"]}
        counted.append(_progress_fields({
            "counted": used, "counted_offset": run["end"],
            "counted_sha256": run["end_sha256"]}))
    # Offset 0 has the same digest in every file: check the counted bytes too.
    counted = [part for part in counted if "counted" in part
               and _state_matches_transcript(transcript, {
                   "offset": part["counted_offset"],
                   "prefix_sha256": part["counted_sha256"]})]
    if counted:
        last = max(counted, key=lambda part: part["counted_offset"])
        total: Counter = Counter()
        for part in counted:
            total |= Counter(part["counted"])
        merged.update(counted=dict(total),
                      counted_offset=last["counted_offset"],
                      counted_sha256=last["counted_sha256"])
    if offered:
        merged["offered"] = sorted(offered)
    if held:
        merged["held"] = True
    return merged


def write_suffix_checkpoint(
    root: Path, transcript: Path, session: str, state: dict,
    base: Optional[dict] = None,
) -> None:
    """Atomically persist one checkpoint without moving progress backward.

    ``base`` is the checkpoint that the run started from. When another run
    wrote since then (or ``base`` is not given) the two results are combined.
    """
    normalized, session_value, filename = _checkpoint_identity(transcript, session)
    directory = Path(root) / "history-checkpoints"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / filename
    lock = target.with_suffix(target.suffix + ".lock")
    fd = _acquire_checkpoint_lock(lock)
    try:
        os.close(fd)
        current = read_suffix_checkpoint(root, transcript, session)
        if (current != base and current != _empty_checkpoint(transcript, session)
                and _state_matches_transcript(transcript, current)):
            if state == base:
                return  # only a refresh, and the other run made it fresh
            state = _combine_runs(transcript, current, state)
            if state == current:
                return
        elif (current["offset"] > int(state.get("offset", 0))
                and (_state_matches_transcript(transcript, current)
                     or not _state_matches_transcript(transcript, state))):
            return
        payload = {
            "session": session_value,
            "transcript": normalized,
            "offset": int(state.get("offset", 0)),
            "prefix_sha256": str(state.get("prefix_sha256", "")),
            "chunk_id": str(state.get("chunk_id", "0") or "0"),
        }
        payload.update(_progress_fields(state))
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                   + "\n").encode("utf-8")
        tmp = target.with_name(target.name + f".{os.getpid()}.tmp")
        try:
            with open(tmp, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            _retry_denied(lambda: os.replace(tmp, target))
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    finally:
        try:
            _retry_denied(lock.unlink)
        except OSError:
            pass  # the checkpoint is safe; the lock goes stale after 60 s


def resolve_transcript_root(transcript_dir: Optional[str] = None) -> Path:
    """Transcript root to scan. `--transcript-dir` wins; else ~/.claude/projects."""
    if transcript_dir:
        return Path(transcript_dir).expanduser()
    return Path(os.path.expanduser(DEFAULT_TRANSCRIPT_DIR))


def encode_project_folder(project_dir=None) -> str:
    """Claude Code's project-folder encoding (ported from claude-reflect
    get_project_folder_name): cwd `/` and `\\` -> `-`, leading `-` prefix.

    e.g. /home/<user>/myapp -> -home-<user>-myapp. The cwd is resolved BEFORE
    encoding so a symlinked/synced cwd normalizes to the prefix CC recorded
    (Windows drive letters and UNC forms survive; separators uniformly -> `-`).
    """
    cwd = Path(project_dir).resolve() if project_dir else Path.cwd().resolve()
    folder_name = str(cwd).replace("\\", "-").replace("/", "-")
    if folder_name.startswith("-"):
        folder_name = folder_name[1:]
    return "-" + folder_name


def _cc_windows_variant(canonical: str):
    """Claude Code's real Windows project-folder form, derived from the faithful
    canonical encoding.

    CC maps a drive colon to `-` AND drops the leading dash on a drive path, so
    cwd ``E:\\ZCode\\zmem`` (canonical ``-E:-ZCode-zmem``) is stored on disk as
    ``E--ZCode-zmem``. Pure string math on the canonical string (never resolved
    through the filesystem) so it is unit-testable on any OS. Returns None when
    the canonical has no drive colon (no Windows variant applied)."""
    if ":" not in canonical:
        return None
    body = canonical[1:] if canonical.startswith("-") else canonical
    return body.replace(":", "-")


def _claude_folder_name(path_text: str) -> str:
    """Claude Code's on-disk folder name: every character that is not an ASCII
    letter or digit becomes ``-`` (``/srv/u/my.app`` -> ``-srv-u-my-app``)."""
    return re.sub(r"[^A-Za-z0-9]", "-", path_text)


def _names_another_project(transcript: Path, folder: str, project: str,
                           resolved: dict) -> bool:
    """True when the transcript shows it belongs to a different project.

    Different paths (``a.b``, ``a-b``) share one folder name. Only a recorded
    ``cwd`` with this folder's name is evidence: a session may move elsewhere,
    and a transcript with no such record stays in.
    """
    wanted = os.path.normcase(folder)
    another = False
    try:
        with open(transcript, "rb") as handle:
            for line in handle:
                try:
                    record = json.loads(line.decode("utf-8"))
                    cwd = record.get("cwd") if isinstance(record, dict) else None
                    if not isinstance(cwd, str):
                        continue
                    if cwd not in resolved:
                        resolved[cwd] = os.path.realpath(cwd)
                    real = resolved[cwd]
                    if wanted not in (
                            os.path.normcase(_claude_folder_name(cwd)),
                            os.path.normcase(_claude_folder_name(real))):
                        continue
                    if os.path.normcase(real) == project:
                        return False
                    another = True
                except (ValueError, RecursionError):
                    continue
    except OSError:
        return False
    return another


def project_folder_candidates(project_dir=None) -> List[str]:
    """Discovery candidate folder names for the current project.

    The encoding is LOSSY: a literal hyphen in the path is indistinguishable
    from the `-` separator. Claude Code writes an underscore as `-` (issue
    #728); the underscore form stays as an extra candidate. On Windows
    CC maps a drive colon to `-` and drops the leading dash. So we return the
    canonical encoded name PLUS a targeted alternate that swaps `-`/`_` in the
    TRAILING basename, PLUS (on a drive path) the exact on-disk Windows form.
    Candidates are order-preserved/deduped. We deliberately do NOT fall back to
    a broad substring match across folders — that can silently scan the WRONG
    project. An unresolved current project is handled by the caller as a clean
    'no matching project folder' outcome.
    """
    cwd = Path(project_dir).resolve() if project_dir else Path.cwd().resolve()
    canonical = encode_project_folder(str(cwd))
    candidates = [_claude_folder_name(str(cwd)), canonical]
    base = cwd.name
    if base and canonical.endswith("-" + base):
        alt_base = base.replace("-", "_")
        if alt_base != base:
            candidates.append(canonical[: -(len(base) + 1)] + "-" + alt_base)
    wvar = _cc_windows_variant(canonical)
    if wvar is not None:
        candidates.append(wvar)
    seen = set()
    out = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def discover_transcripts(
    root,
    *,
    all_projects: bool = False,
    project_dir=None,
    days: Optional[int] = None,
) -> Tuple[List[Tuple[Path, str]], bool]:
    """Discover transcript files under ``root``.

    Returns ``(files, missing)`` where ``files`` is a list of
    ``(Path, project_folder)`` sorted newest-mtime-first, and ``missing`` is
    True when the transcript root does not exist (drives store.py's clean
    non-zero exit on a ZCode/Codex-only box).

    - ``all_projects`` walks every project subfolder (best-effort).
    - otherwise only the encoded current-project folder(s) are scanned.
    - ``days`` filters transcripts to those modified within that many days.
    - ``agent-*.jsonl`` sub-agent transcripts are covered by the ``*.jsonl``
      glob (they end in .jsonl), matching claude-reflect.
    """
    root_path = Path(root)
    if not root_path.is_dir():
        return [], True

    if all_projects:
        folders = [d for d in root_path.iterdir() if d.is_dir()]
    else:
        folders = []
        for name in project_folder_candidates(project_dir):
            p = root_path / name
            if p.is_dir():
                folders.append(p)

    project = None
    if not all_projects:
        project = os.path.normcase(os.path.realpath(project_dir or os.getcwd()))
    now = time.time()
    resolved: dict = {}
    files: List[Tuple[Path, str]] = []
    for folder in folders:
        for f in sorted(folder.glob("*.jsonl")):
            if days:
                if now - _mtime(f) > days * 86400:
                    continue
            if project and _names_another_project(
                    f, folder.name, project, resolved):
                continue
            files.append((f, folder.name))
    files.sort(key=lambda t: _mtime(t[0]), reverse=True)
    return files, False


def is_cc_transcript(path) -> bool:
    """True when ``path`` is readable and yields >=1 valid Claude Code JSONL
    record (a dict with a non-empty string ``type`` key). Used to count
    ``scanned`` vs ``skipped``: an unreadable file, an empty file, a
    foreign-schema file, or a malformed file all count as ``skipped``
    (fail-open), but a valid CC transcript counts as ``scanned`` even if it
    yields no candidates. Never raises."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("type"), str) and obj.get("type"):
                    return True
    except OSError:
        return False
    return False


# ---------------------------------------------------------------------------
# Cross-session correction dedup
# ---------------------------------------------------------------------------
def _norm_dedup(text) -> str:
    """Normalize a correction message for NEAR-IDENTICAL dedup: lowercase,
    collapse whitespace, remove punctuation. Semantic tokens are untouched, so
    "use foo not bar" vs "use foo not baz" remain DISTINCT candidates
    (semantic/paraphrase dedup is closeout Step 4's job, not this command's)."""
    if not text:
        return ""
    s = " ".join(str(text).strip().lower().split())
    s = re.sub(r"[.,!?;:'\"()\[\]]", "", s)
    return s.strip()


def correction_key(text) -> str:
    """Short hash of a correction's dedup form ("" when it has none)."""
    norm = _norm_dedup(text)
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8", "replace")).hexdigest()[:16]


def dedupe_corrections(items) -> List[dict]:
    """Collapse near-identical or exact-duplicate correction candidates across
    transcripts. Within a normalized group we keep the MOST RECENT (max
    transcript timestamp) and record an ``occurrences`` count on it; order is
    first-seen preserved. Returns the collapsed list (callers may then apply
    ``--limit``).

    The dedup key is scoped by ``(project_folder, normalized message)`` so
    identical wording in two DIFFERENT projects stays two candidates — matching
    the project-scoped ``dedup_key`` of the #47 queue (issue #48 provenance is
    not lost by collapsing across projects)."""
    best = {}
    order: List[Tuple[str, str]] = []
    for it in items:
        norm = _norm_dedup(it.get("message") or "")
        if not norm:
            continue
        key = (str(it.get("project_folder") or ""), norm)
        cur = best.get(key)
        if cur is None:
            best[key] = dict(it)
            best[key]["occurrences"] = 1
            order.append(key)
            continue
        cur["occurrences"] = cur.get("occurrences", 1) + 1
        # Keep the most recent within the group (ISO timestamps sort lexically).
        if (it.get("timestamp") or "") > (cur.get("timestamp") or ""):
            repl = dict(it)
            repl["occurrences"] = cur["occurrences"]
            best[key] = repl
    return [best[k] for k in order]


# ---------------------------------------------------------------------------
# Mined-candidate -> #47 review queue items (source: history-mine)
# ---------------------------------------------------------------------------
def _error_pattern_message(e) -> str:
    folder = (e or {}).get("project_folder") or "?"
    count = int((e or {}).get("count") or 0)
    etype = (e or {}).get("error_type") or "unknown"
    guideline = ((e or {}).get("suggested_guideline") or "").strip()
    msg = "Repeated tool error '%s' (%dx) in %s." % (etype, count, folder)
    if guideline:
        msg += " Suggested guideline draft: %s" % guideline
    return msg


def build_mined_items(report, *, namespace: str, host: Optional[str] = None) -> List[dict]:
    """Turn a mined candidate report into #47 queue items (source
    'history-mine') for `--queue` mode.

    Corrections + error_patterns are the reviewable candidates (rejections are
    intentionally report-only — they are a #46 report surface, not a queue
    candidate; documented in README/closeout). Each item carries a stable
    ``dedup_key`` so store.py can skip re-appending on a re-run (idempotent
    queueing). Secrets handled per capture mode: 'auto' redacts, 'manual'
    keeps the original wording and flags ``secret_warning`` (reusing the queue's
    single source of truth SECRET_PATTERNS).

    error_pattern items use ``confidence: 0.6`` (the honest SIGNAL_CONFIDENCE
    floor) and carry the distinct ``review_priority`` field — repeated errors
    are review ORDERING, never a zmem confidence (issue #48).
    """
    import correction_queue as _cq

    mode = _cq.normalize_capture_mode()
    items: List[dict] = []
    for c in report.get("corrections", []):
        message = str(c.get("message") or "")
        redacted, red = _cq.redact_secret_like_text(message)
        stored = redacted if (red and mode == "auto") else message
        it = {
            "schema_version": _cq.SCHEMA_VERSION,
            "id": uuid.uuid4().hex,
            "message": stored,
            "type": c.get("type") or "auto",
            "patterns": c.get("patterns") or "",
            "confidence": float(c.get("confidence") or 0.0),
            "sentiment": c.get("sentiment") or "correction",
            "decay_days": int(c.get("decay_days") or 90),
            "timestamp": _cq.now_iso(),
            "session": str(c.get("transcript") or ""),
            "namespace": namespace,
            "host": host or "cli",
            "source": "history-mine",
            "kind": "correction",
            "project_folder": str(c.get("project_folder") or ""),
            "occurrences": int(c.get("occurrences") or 1),
            "dedup_key": "cor|%s|%s" % (str(c.get("project_folder") or ""), _norm_dedup(stored)),
        }
        if red or c.get("secret_warning"):
            it["secret_warning"] = True
        items.append(it)

    for e in report.get("error_patterns", []):
        msg = _error_pattern_message(e)
        redacted, red = _cq.redact_secret_like_text(msg)
        stored = redacted if (red and mode == "auto") else msg
        folder = str(e.get("project_folder") or "")
        # Redact each sample per capture mode too: a secret in a repeated
        # failing command (e.g. a retried auth/setup invocation) must not reach
        # the queue raw. Same policy as the message — redact in 'auto', keep
        # verbatim + flag in 'manual'. Already-redacted text won't re-match, so
        # this is idempotent even when a caller pre-redacted the report.
        samples = []
        samples_secret = False
        for s in e.get("sample_errors") or []:
            s_red, s_count = _cq.redact_secret_like_text(str(s))
            if s_count:
                samples_secret = True
            samples.append(s_red if (s_count and mode == "auto") else str(s))
        it = {
            "schema_version": _cq.SCHEMA_VERSION,
            "id": uuid.uuid4().hex,
            "message": stored,
            "type": "error_pattern",
            "patterns": "",
            "confidence": 0.6,  # honest floor; review_priority carries ordering
            "sentiment": "error",
            "decay_days": 180,
            "timestamp": _cq.now_iso(),
            "session": "",
            "namespace": namespace,
            "host": host or "cli",
            "source": "history-mine",
            "kind": "error_pattern",
            "review_priority": float(e.get("review_priority") or 0.7),
            "error_type": str(e.get("error_type") or ""),
            "count": int(e.get("count") or 0),
            "suggested_guideline": (e.get("suggested_guideline") or "") or "",
            "sample_errors": samples,
            "project_folder": folder,
            "dedup_key": "err|%s|%s" % (folder, str(e.get("error_type") or "")),
        }
        if red or samples_secret or e.get("secret_warning"):
            it["secret_warning"] = True
        items.append(it)

    return items
