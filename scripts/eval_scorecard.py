"""Versioned evidence receipts shared by the offline evaluation runners."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import mkdtemp

SCHEMA_VERSION = 1
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_STORE_BYTES = 512 * 1024 * 1024


class ScorecardError(ValueError):
    """The scorecard cannot safely measure or compare the supplied inputs."""


def add_arguments(parser):
    parser.add_argument("--scorecard", action="store_true", help="include the v1 evidence scorecard")
    parser.add_argument("--require-evidence", action="store_true", help="fail if there is insufficient evidence")
    parser.add_argument("--scorecard-baseline", help="compare with a compatible v1 report")
    parser.add_argument("--scorecard-paired",
                        help="import paired boolean outcomes for eligible case IDs or a self-declared set")
    parser.add_argument("--scorecard-row-out", help="write the dated scorecard object to a local JSON file")


def validate_flags(parser, args):
    if not args.scorecard and (
        args.require_evidence or args.scorecard_baseline or args.scorecard_paired or args.scorecard_row_out
    ):
        parser.error("scorecard options require --scorecard")


def _same_file(first, second):
    if os.path.normcase(str(first.resolve())) == os.path.normcase(str(second.resolve())):
        return True
    try:
        return first.samefile(second)
    except FileNotFoundError:
        return False


def _check_output_ancestry(path: Path, others) -> None:
    if not path.is_symlink() or not path.is_dir():
        return
    entry = path.parent.resolve() / path.name
    entry_stat = entry.lstat()
    for other in others:
        if _traverses_link(other, entry, (entry_stat.st_dev, entry_stat.st_ino)):
            raise ScorecardError(f"scorecard output directory link {path} contains another requested path: {other}")


def _traverses_link(path: Path, link: Path, identity: tuple[int, int]) -> bool:
    """Trace path components in filesystem order, including link targets."""
    absolute = path.absolute()
    current = Path(absolute.anchor)
    remaining = list(absolute.parts[1:])
    followed = 0
    while remaining:
        part = remaining.pop(0)
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        if os.path.normcase(str(candidate)) == os.path.normcase(str(link)):
            return True
        try:
            candidate_stat = candidate.lstat()
        except (FileNotFoundError, NotADirectoryError):
            current = candidate
            continue
        if identity[1] and (candidate_stat.st_dev, candidate_stat.st_ino) == identity:
            return True
        if stat.S_ISLNK(candidate_stat.st_mode):
            followed += 1
            if followed > 40:
                raise ScorecardError(f"too many links in scorecard path: {path}")
            destination = candidate.readlink()
            expanded = destination if destination.is_absolute() else current / destination
            current = Path(expanded.anchor)
            remaining = list(expanded.parts[1:]) + remaining
        else:
            current = candidate
    return False


def _check_link_target_parent(path: Path) -> None:
    """Allow a missing final target, but require every link target parent to exist."""
    current = path
    for _ in range(40):
        if not current.is_symlink():
            return
        target = current.readlink()
        target_path = target if target.is_absolute() else current.parent / target
        try:
            parent = target_path.parent.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ScorecardError(f"scorecard output link target parent is unreachable: {path}") from exc
        if not parent.is_dir():
            raise ScorecardError(f"scorecard output link target parent is not a directory: {path}")
        current = parent / target_path.name
    if current.is_symlink():
        raise ScorecardError(f"too many links in scorecard path: {path}")


def validate_paths(args, inputs, *, extra_output_attrs=()):
    protected = [Path(path).expanduser() for path in inputs if path]
    protected.extend(Path(path).expanduser() for path in (args.scorecard_paired, args.scorecard_baseline) if path)
    for attr in ("json_out", "scorecard_row_out", *extra_output_attrs):
        raw = getattr(args, attr)
        if not raw:
            continue
        output = Path(raw).expanduser()
        if any(_same_file(output, other) for other in protected):
            raise ScorecardError("scorecard output must be distinct from inputs and other outputs")
        protected.append(output)
        setattr(args, attr, str(output))
    if args.scorecard_row_out:
        row = Path(args.scorecard_row_out)
        _check_output_ancestry(row, (path for path in protected if path != row))


def read_limited(path, limit=MAX_JSON_BYTES):
    source = Path(path).expanduser()
    if not source.is_file():
        raise ScorecardError("scorecard input must be a regular file")
    with source.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ScorecardError("scorecard input exceeds the byte limit")
    return data


def _strict_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ScorecardError("scorecard input contains a duplicate object key")
        obj[key] = value
    return obj


def _read_json(path):
    try:
        return json.loads(read_limited(path), object_pairs_hook=_strict_pairs)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ScorecardError("invalid scorecard JSON") from exc


def digest_json(value):
    data = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def stage_store(original, destination):
    """Read a coherent SQLite snapshot and hash the exact staged bytes."""
    original = Path(original).resolve()
    if not original.is_file():
        raise ScorecardError("scorecard store must be a regular file")
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(original) + suffix)
        if sidecar.is_file() and sidecar.stat().st_size:
            raise ScorecardError("scorecard requires a standalone SQLite snapshot")
    deadline = time.monotonic() + 20

    def check_progress(_status, remaining, total):
        if time.monotonic() >= deadline or total * page_size > MAX_STORE_BYTES:
            raise ScorecardError("scorecard snapshot exceeded the staging limit")

    try:
        with closing(sqlite3.connect(original.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as source:
            with closing(sqlite3.connect(destination)) as target:
                source.execute("BEGIN")
                page_size = source.execute("PRAGMA page_size").fetchone()[0]
                page_count = source.execute("PRAGMA page_count").fetchone()[0]
                if page_size * page_count > MAX_STORE_BYTES:
                    raise ScorecardError("scorecard SQLite snapshot exceeds the byte limit")
                source.backup(target, pages=128, progress=check_progress, sleep=0.02)
    except sqlite3.Error as exc:
        raise ScorecardError("cannot stage a consistent SQLite snapshot") from exc
    digest = hashlib.sha256()
    with destination.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def build_id(root):
    """Content identity of the evaluator and its Python runtime sources."""
    runtime = root / "skills" / "memory" / "scripts"
    paths = sorted(runtime.rglob("*.py"))
    paths.extend(root / "scripts" / name for name in (
        "eval_inject_runner.py", "eval_replay.py", "eval_scorecard.py",
    ))
    paths.append(root / "tests" / "fixtures" / "eval_store.py")
    return digest_json({
        path.relative_to(root).as_posix(): hashlib.sha256(read_limited(path).replace(b"\r\n", b"\n")).hexdigest()
        for path in paths
    })


def rate(numerator, denominator):
    return numerator / denominator if denominator else None


def receipt(*, kind, provenance, cohort, eligible, denominators, metrics, reasons, settings,
            evidence=None, rendering=None, generated_at=None):
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "status": "usable" if eligible else "insufficient_evidence",
        "generated_at": generated_at or datetime.now(timezone.utc).date().isoformat(),
        "cohort": cohort,
        "denominators": denominators,
        "metrics": metrics,
        "evidence": evidence,
        "rendering": rendering,
        "reason_counts": reasons,
        "provenance": provenance,
        "comparability": {
            "eligible_sha256": digest_json(sorted(eligible)),
            "settings": settings,
            "runtime": {"python": list(sys.version_info[:3]), "sqlite": sqlite3.sqlite_version},
        },
    }


def _declared_ids(name, task_ids):
    """Check an external set's own name and task list; return the IDs it allows."""
    if (not isinstance(name, str) or not name.strip() or not name.isprintable()
            or not isinstance(task_ids, list) or not task_ids
            or not all(isinstance(item, str) and item for item in task_ids)):
        raise ScorecardError("invalid paired outcome schema")
    declared = set()
    for identifier in task_ids:
        if identifier in declared:
            raise ScorecardError(f"duplicate declared task ID: {identifier!r}")
        declared.add(identifier)
    return declared


def _paired(path, eligible):
    expected = {"id", "baseline_passed", "candidate_passed"}
    data = _read_json(path)
    fields = {"schema_version", "pairs"}
    external = isinstance(data, dict) and set(data) == fields | {"set_name", "task_ids"}
    if (not isinstance(data, dict) or (not external and set(data) != fields)
            or type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION
            or not isinstance(data["pairs"], list)):
        raise ScorecardError("invalid paired outcome schema")
    if external:
        eligible = _declared_ids(data["set_name"], data["task_ids"])
    seen = set()
    wins = losses = ties = 0
    for item in data["pairs"]:
        if (not isinstance(item, dict) or set(item) != expected
                or not isinstance(item["id"], str)
                or type(item["baseline_passed"]) is not bool or type(item["candidate_passed"]) is not bool):
            raise ScorecardError("invalid paired outcome row")
        identifier = item["id"]
        named = f": {identifier!r}" if external else ""
        if identifier in seen:
            raise ScorecardError("duplicate paired case ID" + named)
        if identifier not in eligible:
            reason = "is not in the declared task IDs" if external else "is outside the eligible cohort"
            raise ScorecardError(f"paired case ID {reason}{named}")
        seen.add(identifier)
        difference = int(item["candidate_passed"]) - int(item["baseline_passed"])
        wins += difference == 1
        losses += difference == -1
        ties += difference == 0
    counts = {"pairs": len(seen), "wins": wins, "losses": losses, "ties": ties}
    if not external:
        return counts
    # A declared task without a result would silently shrink the set.
    if unrun := eligible - seen:
        raise ScorecardError(f"declared task ID has no paired result: {min(unrun)!r}")
    return {"set_name": data["set_name"], **counts}


def _compare(card, path):
    doc = _read_json(path)
    baseline = doc.get("scorecard") if isinstance(doc, dict) and "scorecard" in doc else doc
    if (not isinstance(baseline, dict) or type(baseline.get("schema_version")) is not int
            or baseline["schema_version"] != SCHEMA_VERSION):
        raise ScorecardError("incompatible scorecard baseline schema")
    if baseline.get("status") != "usable" or card["status"] != "usable":
        raise ScorecardError("incompatible scorecard baseline: insufficient evidence")
    fields = ("kind", "cohort", "comparability", "denominators")
    if any(digest_json(baseline.get(key)) != digest_json(card[key]) for key in fields):
        raise ScorecardError("incompatible scorecard baseline: evaluation cohort or settings differ")
    previous = baseline.get("provenance")
    if not isinstance(previous, dict):
        raise ScorecardError("incompatible scorecard baseline provenance")
    for key in ("corpus_sha256", "source_sha256", "profile"):
        if previous.get(key) != card["provenance"][key]:
            raise ScorecardError(f"incompatible scorecard baseline: {key} differs")
    previous_build = previous.get("build")
    if not isinstance(previous_build, str) or not re.fullmatch(r"[a-f0-9]{64}", previous_build):
        raise ScorecardError("incompatible scorecard baseline build")
    original_metrics = baseline.get("metrics")
    if not isinstance(original_metrics, dict) or original_metrics.keys() != card["metrics"].keys():
        raise ScorecardError("incompatible scorecard baseline metrics")
    deltas = {}
    for key, current in card["metrics"].items():
        original = original_metrics[key]
        if original is not None and (type(original) not in (int, float) or not 0 <= original <= 1):
            raise ScorecardError("invalid scorecard baseline metric")
        if (original is None) != (current is None):
            raise ScorecardError("incompatible scorecard baseline metric availability")
        deltas[key] = None if original is None else current - original
    return {"baseline_build": previous_build, "metric_deltas": deltas}


def bind_optional_inputs(card, eligible, args):
    if args.scorecard_paired:
        result = _paired(args.scorecard_paired, eligible)
        # An external set gets its own key so it is never read as the replay set.
        card["external_paired" if "set_name" in result else "paired"] = result
    if args.scorecard_baseline:
        card["comparison"] = _compare(card, args.scorecard_baseline)


def row_bytes(card):
    return (json.dumps(card, indent=2, ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")


@dataclass(frozen=True)
class OutputFile:
    path: Path
    data: bytes
    create_parents: bool = False
    retain_mode: bool = False


@dataclass(frozen=True)
class _StagedOutput:
    destination: Path
    scratch: Path
    existed: bool

    @property
    def payload(self) -> Path:
        return self.scratch / "new"

    @property
    def backup(self) -> Path:
        return self.scratch / "old"


def _output_paths(outputs: list[OutputFile]) -> list[tuple[Path, os.stat_result | None]]:
    paths = []
    for output in outputs:
        path = output.path
        # Injection reports follow the final link. Row output replaces that
        # entry, and replay resolves its report path before calling us.
        if not output.create_parents:
            _check_output_ancestry(path, (other.path for other in outputs if other is not output))
        if output.create_parents:
            if path.is_symlink():
                _check_link_target_parent(path)
            destination = path.resolve()
        else:
            try:
                parent = path.parent.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise ScorecardError(f"scorecard output parent directory is unreachable: {path.parent}") from exc
            destination = parent / path.name
        if (not output.create_parents or path.is_symlink()) and not destination.parent.is_dir():
            raise ScorecardError(f"scorecard output parent directory does not exist: {destination.parent}")
        try:
            existing = destination.lstat()
        except FileNotFoundError:
            existing = None
        else:
            mode = existing.st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                raise ScorecardError(f"scorecard output is not a file: {destination}")
            if existing.st_nlink > 1:
                raise ScorecardError(f"scorecard output has multiple hard links; choose a separate file: {destination}")
            if output.create_parents and stat.S_ISREG(mode):
                os.close(os.open(destination, os.O_WRONLY))
            if not output.create_parents and os.name == "nt" and stat.S_ISREG(mode) and not (mode & stat.S_IWRITE):
                raise ScorecardError(f"scorecard output is read-only: {destination}")
        paths.append((destination, existing))

    destinations = {destination for destination, _ in paths}
    if len(destinations) != len(paths) or any(
        destinations.intersection(path.parents) for path in destinations
    ):
        raise ScorecardError("scorecard outputs must be distinct files with separate directory entries")
    for output in outputs:
        if output.create_parents:
            parent = output.path.parent.absolute()
            if any(ancestor.resolve() in destinations for ancestor in (parent, *parent.parents)):
                raise ScorecardError("scorecard output parent would occupy another requested file path")
    return paths


def _backup_existing(item: _StagedOutput, existing: os.stat_result) -> None:
    if stat.S_ISLNK(existing.st_mode):
        directory_link = bool(getattr(existing, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_DIRECTORY)
        item.backup.symlink_to(item.destination.readlink(), target_is_directory=directory_link)
    else:
        try:
            item.backup.hardlink_to(item.destination)
        except OSError:
            try:
                shutil.copy2(item.destination, item.backup)
            except OSError as exc:
                raise OSError(
                    f"cannot back up existing scorecard output {item.destination}: "
                    f"read permission or hard-link support is required ({exc})"
                ) from exc


def publish_outputs(outputs: list[OutputFile]) -> None:
    """Publish the requested files together, recovering from handled write errors."""
    paths = _output_paths(outputs)
    staged: list[_StagedOutput] = []
    changed: list[_StagedOutput] = []
    retained: set[Path] = set()
    recovery_errors = []
    failure = None
    installation_started = False
    try:
        for output, (destination, existing) in zip(outputs, paths):
            try:
                if output.create_parents:
                    output.path.parent.mkdir(parents=True, exist_ok=True)
                scratch = Path(mkdtemp(prefix=".scorecard-", dir=destination.parent))
            except PermissionError as exc:
                raise PermissionError(
                    f"cannot stage scorecard output in {destination.parent}; choose a writable directory"
                ) from exc
            item = _StagedOutput(destination, scratch, existing is not None)
            staged.append(item)
            if existing is not None:
                _backup_existing(item, existing)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = os.open(item.payload, flags, 0o666 if output.create_parents else 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(output.data)
                stream.flush()
                os.fsync(stream.fileno())
            if output.retain_mode and existing is not None and stat.S_ISREG(existing.st_mode):
                item.payload.chmod(stat.S_IMODE(existing.st_mode))

        installation_started = True
        for item in staged:
            if not item.existed:
                try:
                    item.destination.lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise OSError(f"scorecard output appeared after staging: {item.destination}")
            os.replace(item.payload, item.destination)
            changed.append(item)
    except OSError as exc:
        failure = exc
        for item in reversed(changed):
            try:
                if item.existed:
                    os.replace(item.backup, item.destination)
                else:
                    item.destination.unlink(missing_ok=True)
            except OSError as restore_error:
                detail = f"could not restore {item.destination}: {restore_error}"
                if item.existed:
                    retained.add(item.scratch)
                    detail += f" (recovery file: {item.backup})"
                recovery_errors.append(detail)
    except Exception:
        if not installation_started:
            for item in staged:
                try:
                    item.payload.unlink(missing_ok=True)
                    item.backup.unlink(missing_ok=True)
                    item.scratch.rmdir()
                except OSError as cleanup_error:
                    print(f"could not clean staged scorecard output {item.scratch}: {cleanup_error}", file=sys.stderr)
        raise

    for item in staged:
        if item.scratch in retained:
            continue
        try:
            item.payload.unlink(missing_ok=True)
            item.backup.unlink(missing_ok=True)
            item.scratch.rmdir()
        except OSError as cleanup_error:
            recovery_errors.append(f"could not clean {item.scratch}: {cleanup_error}")

    if failure is not None:
        detail = f"could not write scorecard outputs: {failure}"
        if recovery_errors:
            detail += f". {'. '.join(recovery_errors)}"
        raise ScorecardError(detail) from failure
    for error in recovery_errors:
        print(f"scorecard outputs published; warning: {error}", file=sys.stderr)
