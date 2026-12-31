#!/usr/bin/env python
"""Transactionally refresh the installed zmem host caches.

The updater deliberately has no host-specific installer side effects.  It
validates one release checkout, builds all destination bytes in temporary
files, and then replaces every requested destination as one rollback-capable
transaction.  The only public command-line switches are the four documented
below; ``Path.home()`` is the sole source of the operator home.  The Claude
Code cache and registry follow ``CLAUDE_CONFIG_DIR`` when it is set.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import filecmp
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DRIFT_SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(DRIFT_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(DRIFT_SCRIPTS))

import drift  # noqa: E402
import host as zmem_host  # noqa: E402
import release_gate  # noqa: E402
import host_registry  # noqa: E402


HOSTS = ("codex", "claude", "zcode")
CANONICAL_MANIFESTS = frozenset(
    {
        ".agents/plugins/marketplace.json",
        ".claude-plugin/marketplace.json",
        ".claude-plugin/plugin.json",
        ".codex-plugin/plugin.json",
        ".zcode-plugin/plugin.json",
        "hermes-plugin/plugin.yaml",
        "marketplace.json",
        "deepseek-plugin/plugin.json",
    }
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
EXCLUDED_DIRS = {".git", "graphify-out", "__pycache__"}
EXCLUDED_SUFFIXES = (".pyc", ".pyo")
_TEMP_CREATE_ATTEMPTS = 8
_TEMP_RANDOM_BYTES = 16
_REFRESH_LOCK_NAME = ".zmem-refresh.lock"


@dataclass(frozen=True)
class _HostAdapter:
    cache_relative: tuple[str, ...]
    registry_relative: tuple[str, ...] | None = None
    marketplace_sources: tuple[tuple[str, ...], ...] = ()


# Keep all host layout knowledge in this one table.  The final version path is
# appended to ``cache_relative`` so registry installPath and report paths
# always describe the exact destination being replaced.
HOST_ADAPTERS = {
    "codex": _HostAdapter((".codex", "plugins", "cache", "personal", "zmem")),
    "claude": _HostAdapter(
        (".claude", "plugins", "cache", "zmem", "zmem"),
        (".claude", "plugins", "installed_plugins.json"),
    ),
    "zcode": _HostAdapter(
        (".zcode", "cli", "plugins", "cache", "zmem", "zmem"),
        (".zcode", "cli", "plugins", "installed_plugins.json"),
        (("marketplace.json",), (".claude-plugin", "marketplace.json")),
    ),
}


class RefreshError(RuntimeError):
    """A fail-closed validation, staging, commit, or rollback error."""

    def __init__(self, message: str, report: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.report = report
        self.mismatches = [
            mismatch
            for row in (report or {}).get("hosts", [])
            for mismatch in row.get("mismatches", [])
        ]


@dataclass
class _Operation:
    host: str
    kind: str
    source: Path
    destination: Path
    backup: Path | None = None
    existed: bool = False
    mutated: bool = False


@dataclass
class _HostPlan:
    host: str
    cache: Path
    registry: Path | None
    marketplaces: list[Path]
    before_digest: str | None
    after_digest: str | None = None
    mismatches: list[str] = field(default_factory=list)
    status: str = "planned"

    def report_row(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "cacheRoot": str(self.cache),
            "registryPath": str(self.registry) if self.registry is not None else None,
            "marketplacePaths": [str(path) for path in self.marketplaces],
            "beforeDigest": self.before_digest,
            "afterDigest": self.after_digest,
            "status": self.status,
            "mismatches": list(self.mismatches),
        }


def _message(exc: BaseException) -> str:
    text = str(exc).strip().replace("\r", " ").replace("\n", " ")
    return text or exc.__class__.__name__


def _lexists(path: Path) -> bool:
    return os.path.lexists(str(path))


def _reject_parent_components(path: Path, what: str) -> None:
    """Reject caller-controlled parent traversal before normalization."""
    if any(part == ".." for part in Path(path).parts):
        raise RefreshError(f"{what} contains a parent traversal component: {path}")


def _is_reparse_point(path: Path) -> bool:
    """Return whether an existing Windows path component is a reparse point."""
    try:
        info = os.lstat(str(path))
    except OSError:
        return False
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(info, "st_file_attributes", 0) & flag)


def _reject_symlink(path: Path, what: str) -> None:
    if path.is_symlink() or _is_reparse_point(path):
        kind = "symlink or reparse point"
        raise RefreshError(f"{what} is a {kind}: {path}")


def _reject_symlink_components(path: Path, what: str) -> None:
    """Reject symlinks in a lexical path, including existing descendants."""
    _reject_parent_components(path, what)
    candidate = Path(os.path.abspath(str(path)))
    while True:
        if _lexists(candidate):
            _reject_symlink(candidate, what)
        if candidate.parent == candidate:
            return
        candidate = candidate.parent


def _reject_tree_links(root: Path, what: str) -> None:
    """Reject symlinks and non-regular files in an existing destination tree."""
    _reject_symlink(root, what)
    if not root.exists():
        return
    if not root.is_dir():
        raise RefreshError(f"{what} is not a directory: {root}")
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        for name in sorted(dirnames):
            child = current / name
            if child.is_symlink() or _is_reparse_point(child):
                raise RefreshError(f"{what} contains a symlink: {child}")
        for name in sorted(filenames):
            child = current / name
            if child.is_symlink() or _is_reparse_point(child):
                raise RefreshError(f"{what} contains a symlink: {child}")
            try:
                mode = os.lstat(child).st_mode
            except OSError as exc:
                raise RefreshError(f"cannot inspect {what} entry {child}: {_message(exc)}") from exc
            if not stat.S_ISREG(mode):
                raise RefreshError(f"{what} contains a non-regular file: {child}")


def _iter_mirror_files(root: Path) -> list[tuple[Path, Path]]:
    """Return a deterministic complete checkout mirror, rejecting links."""
    root = Path(root)
    _reject_symlink(root, "checkout")
    if not root.is_dir():
        raise RefreshError(f"checkout is not a directory: {root}")
    files: list[tuple[Path, Path]] = []

    def onerror(exc: OSError) -> None:
        raise RefreshError(f"cannot enumerate checkout: {_message(exc)}") from exc

    for dirpath, dirnames, filenames in os.walk(
        root, topdown=True, followlinks=False, onerror=onerror
    ):
        current = Path(dirpath)
        retained_dirs: list[str] = []
        for name in sorted(dirnames):
            child = current / name
            if child.is_symlink() or _is_reparse_point(child):
                # Symlinked checkout entries are not regular source files and
                # must never be followed into the mirrored host cache.
                continue
            if _is_mirror_excluded(name, True, current == root):
                continue
            try:
                mode = os.lstat(child).st_mode
            except OSError as exc:
                raise RefreshError(f"cannot inspect checkout entry {child}: {_message(exc)}") from exc
            if not stat.S_ISDIR(mode):
                raise RefreshError(f"checkout contains a non-directory entry: {child}")
            retained_dirs.append(name)
        dirnames[:] = retained_dirs
        for name in sorted(filenames):
            child = current / name
            # Git worktrees use a root-level ``.git`` file containing a
            # gitdir pointer.  It is checkout metadata just like a .git
            # directory and must not be mirrored into a host cache.
            if _is_mirror_excluded(name, False, current == root):
                continue
            if child.is_symlink() or _is_reparse_point(child):
                continue
            try:
                mode = os.lstat(child).st_mode
            except OSError as exc:
                raise RefreshError(f"cannot inspect checkout entry {child}: {_message(exc)}") from exc
            if not stat.S_ISREG(mode):
                raise RefreshError(f"checkout contains a non-regular file: {child}")
            files.append((child, child.relative_to(root)))
    return files


def _nearest_existing_parent(path: Path) -> Path:
    candidate = Path(path)
    _reject_symlink_components(candidate, "staging parent")
    while not candidate.exists():
        if candidate.parent == candidate:
            raise RefreshError(f"no existing parent for {path}")
        candidate = candidate.parent
    _reject_symlink(candidate, "staging parent")
    if not candidate.is_dir():
        raise RefreshError(f"staging parent is not a directory: {candidate}")
    return candidate


def _temp_candidate(prefix: str, parent: Path, suffix: str = "") -> Path:
    return parent / f"{prefix}{secrets.token_hex(_TEMP_RANDOM_BYTES)}{suffix}"


def _collision_exhausted(kind: str, parent: Path) -> RefreshError:
    return RefreshError(
        f"cannot create unique staging {kind} near {parent}: "
        f"collision after {_TEMP_CREATE_ATTEMPTS} attempts"
    )


def _is_permission_failure(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) == 5


def _new_temp_dir(prefix: str, preferred_parent: Path) -> Path:
    parent = _nearest_existing_parent(preferred_parent)
    for _ in range(_TEMP_CREATE_ATTEMPTS):
        path = _temp_candidate(prefix, parent)
        try:
            os.mkdir(str(path), 0o700)
        except FileExistsError:
            continue
        except OSError as exc:
            # Do not delegate to tempfile.mkdtemp: on Windows it may retry
            # access-denied errors when ACLs contradict os.access().
            raise RefreshError(
                f"cannot create staging directory near {preferred_parent}: {_message(exc)}"
            ) from exc
        return path
    raise _collision_exhausted("directory", parent)


def _new_temp_file(prefix: str, parent: Path) -> Path:
    """Create a unique hidden temporary file in an existing destination parent."""
    parent = Path(parent)
    _reject_symlink_components(parent, "staging parent")
    if not _lexists(parent) or not parent.is_dir():
        raise RefreshError(f"staging parent is not a directory: {parent}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    for _ in range(_TEMP_CREATE_ATTEMPTS):
        path = _temp_candidate(prefix, parent, ".tmp")
        try:
            fd = os.open(str(path), flags, 0o600)
        except FileExistsError:
            continue
        except OSError as exc:
            raise RefreshError(
                f"cannot create staging file near {parent}: {_message(exc)}"
            ) from exc
        try:
            os.close(fd)
        except OSError as exc:
            # A successful exclusive open owns this pathname.  Close again in
            # case the first close failed before releasing the descriptor, then
            # remove the reservation before surfacing the failure.
            if not _is_permission_failure(exc):
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(str(path))
            except OSError as cleanup_exc:
                raise RefreshError(
                    f"cannot finalize staging file near {parent}: {_message(exc)}; "
                    f"cleanup failed: {_message(cleanup_exc)}"
                ) from exc
            raise RefreshError(
                f"cannot finalize staging file near {parent}: {_message(exc)}"
            ) from exc
        return path
    raise _collision_exhausted("file", parent)


def _new_temp_path(prefix: str, parent: Path) -> Path:
    """Reserve a unique hidden sibling pathname for a directory or file backup."""
    path = _new_temp_file(prefix, parent)
    try:
        os.unlink(str(path))
    except OSError as exc:
        cleanup_exc: OSError | None = None
        if not _is_permission_failure(exc):
            try:
                os.unlink(str(path))
            except OSError as second_exc:
                cleanup_exc = second_exc
        if cleanup_exc is not None and not isinstance(cleanup_exc, FileNotFoundError):
            raise RefreshError(
                f"cannot reserve temporary sibling {path}: {_message(exc)}; "
                f"cleanup failed: {_message(cleanup_exc)}"
            ) from exc
        raise RefreshError(f"cannot reserve temporary sibling {path}: {_message(exc)}") from exc
    return path


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def _remove_path(path: Path) -> None:
    if not _lexists(path):
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _runtime_digest(path: Path) -> str | None:
    if not _lexists(path):
        return None
    _reject_tree_links(path, "cache destination")
    if not path.is_dir():
        raise RefreshError(f"cache destination is not a directory: {path}")
    hashes = drift.tree_hashes(path)
    digest = drift.aggregate(hashes)
    if not HEX_DIGEST_RE.fullmatch(digest):
        raise RefreshError(f"invalid runtime digest for {path}: {digest!r}")
    return digest


def _git_head(checkout: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RefreshError(f"cannot read checkout commit with git: {_message(exc)}") from exc
    sha = result.stdout.strip()
    if result.returncode != 0 or not SHA_RE.fullmatch(sha):
        detail = result.stderr.strip() or f"exit status {result.returncode}"
        raise RefreshError(f"cannot read a 40-character checkout commit: {detail}")
    return sha


def _require_clean_checkout(
    checkout: Path,
    mirror: Iterable[tuple[Path, Path]] | None = None,
) -> None:
    """Bind the mirror to a committed checkout, never mutable worktree bytes."""
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(checkout),
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RefreshError(f"cannot verify checkout cleanliness: {_message(exc)}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit status {result.returncode}"
        raise RefreshError(f"cannot verify checkout cleanliness: {detail}")
    if result.stdout.strip():
        entries = ", ".join(line.strip() for line in result.stdout.splitlines()[:5])
        suffix = " ..." if len(result.stdout.splitlines()) > 5 else ""
        raise RefreshError(
            "checkout must be clean and contain no untracked files; "
            f"worktree changes: {entries}{suffix}"
        )
    if mirror is None:
        mirror = _iter_mirror_files(checkout)
    mirrorable = {relative.as_posix() for _, relative in mirror}
    try:
        ignored = subprocess.run(
            [
                "git",
                "-C",
                str(checkout),
                "ls-files",
                "--others",
                "--ignored",
                "--exclude-standard",
                "-z",
                "--",
            ],
            capture_output=True,
            text=False,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RefreshError(f"cannot verify ignored checkout entries: {_message(exc)}") from exc
    if ignored.returncode != 0:
        detail = os.fsdecode(ignored.stderr or b"").strip() or f"exit status {ignored.returncode}"
        raise RefreshError(f"cannot verify ignored checkout entries: {detail}")
    ignored_mirrorable = sorted(
        {
            Path(os.fsdecode(raw)).as_posix()
            for raw in (ignored.stdout or b"").split(b"\0")
            if raw and Path(os.fsdecode(raw)).as_posix() in mirrorable
        }
    )
    if ignored_mirrorable:
        entries = ", ".join(ignored_mirrorable[:5])
        suffix = " ..." if len(ignored_mirrorable) > 5 else ""
        raise RefreshError(
            "checkout must be clean and contain no ignored mirrorable files; "
            f"ignored mirrorable files: {entries}{suffix}"
        )


def _require_tracked_file(checkout: Path, relative: Path) -> None:
    """Require a release input to be tracked by the checkout's HEAD."""
    rel = relative.as_posix()
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), "ls-files", "--error-unmatch", "--", rel],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RefreshError(f"cannot authenticate checkout input {relative}: {_message(exc)}") from exc
    if result.returncode != 0 or result.stdout.strip() != rel:
        raise RefreshError(f"checkout input is not tracked by HEAD: {relative}")


def _validate_checkout(checkout: Path) -> tuple[str, str, dict[str, str], list[tuple[Path, Path]]]:
    checkout = Path(checkout)
    _reject_symlink_components(checkout, "checkout")
    if not checkout.exists() or not checkout.is_dir():
        raise RefreshError(f"checkout does not exist or is not a directory: {checkout}")
    mirror = _iter_mirror_files(checkout)
    _require_clean_checkout(checkout, mirror)
    try:
        manifests = release_gate.discover_manifests(checkout)
    except Exception as exc:
        raise RefreshError(f"cannot discover host-facing manifests: {_message(exc)}") from exc
    discovered = frozenset(manifests)
    if len(manifests) != len(CANONICAL_MANIFESTS) or discovered != CANONICAL_MANIFESTS:
        missing = sorted(CANONICAL_MANIFESTS - discovered)
        extra = sorted(discovered - CANONICAL_MANIFESTS)
        details = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if extra:
            details.append("unexpected " + ", ".join(extra))
        raise RefreshError(
            "checkout host-facing manifest set must be the canonical eight paths ("
            + "; ".join(details)
            + ")"
        )
    versions: dict[str, str | None] = {
        rel: release_gate.read_version(rel, checkout) for rel in sorted(manifests)
    }
    unreadable = sorted(rel for rel, version in versions.items() if not version)
    if unreadable:
        raise RefreshError(
            "host-facing manifest has no parseable version: " + ", ".join(unreadable)
        )
    distinct = {version for version in versions.values() if version is not None}
    if len(distinct) != 1:
        details = ", ".join(f"{rel}={versions[rel]!r}" for rel in sorted(versions))
        raise RefreshError(f"host-facing manifests disagree on version: {details}")
    version = next(iter(distinct))
    if not SEMVER_RE.fullmatch(version):
        raise RefreshError(f"host-facing manifests declare a non-semantic version: {version!r}")
    try:
        gate_status = release_gate.verify_manifest(checkout)
    except Exception as exc:
        raise RefreshError(f"release-manifest verification failed: {_message(exc)}") from exc
    if gate_status != 0:
        raise RefreshError("release-manifest verification failed; regenerate the committed manifest")
    commit_sha = _git_head(checkout)
    for adapter in HOST_ADAPTERS.values():
        for relative in adapter.marketplace_sources:
            source = checkout.joinpath(*relative)
            _reject_symlink_components(source, "checkout marketplace source")
            _require_tracked_file(checkout, Path(*relative))
            try:
                mode = os.lstat(str(source)).st_mode
            except OSError as exc:
                raise RefreshError(
                    f"cannot inspect checkout marketplace source {source}: {_message(exc)}"
                ) from exc
            if not stat.S_ISREG(mode):
                raise RefreshError(f"checkout marketplace source is not a regular file: {source}")
    expected_hashes = drift.tree_hashes(checkout)
    if not expected_hashes:
        raise RefreshError("checkout has no runtime-surface files")
    if any(value is None for value in expected_hashes.values()):
        raise RefreshError("checkout contains an unreadable runtime-surface file")
    return version, commit_sha, expected_hashes, mirror


def _claude_override_root(home: Path) -> Path | None:
    """The relocated Claude Code root named by CLAUDE_CONFIG_DIR, or None for
    the default layout under ``home``.

    It gets the checks ``home`` gets: no parent traversal and no symlink on the
    spelled path, checked before it is resolved.  A missing directory is not an
    error here: it has no registry, so the refresh fails closed.
    """
    root, error = zmem_host.claude_config_dir(home)
    if error is not None:
        raise RefreshError(f"CLAUDE_CONFIG_DIR cannot be resolved: {error}")
    if root == home / ".claude":
        return None
    _reject_parent_components(root, "CLAUDE_CONFIG_DIR")
    _reject_symlink_components(root, "CLAUDE_CONFIG_DIR")
    return _absolute_path(root, "CLAUDE_CONFIG_DIR").resolve()


def _host_path(home: Path, claude_root: Path | None, relative: tuple[str, ...]) -> Path:
    """Place one HOST_ADAPTERS path: ``.claude`` entries follow the override."""
    if claude_root is not None and relative[0] == ".claude":
        return claude_root.joinpath(*relative[1:])
    return home.joinpath(*relative)


def _adapter_paths(
    home: Path, host: str, version: str, claude_root: Path | None = None
) -> tuple[Path, Path | None, list[Path]]:
    adapter = HOST_ADAPTERS[host]
    cache = _host_path(home, claude_root, adapter.cache_relative) / version
    registry = (
        _host_path(home, claude_root, adapter.registry_relative)
        if adapter.registry_relative else None
    )
    marketplace_root = home / ".zcode" / "cli" / "plugins" / "marketplaces" / "zmem"
    marketplaces = [marketplace_root.joinpath(*relative) for relative in adapter.marketplace_sources]
    return cache, registry, marketplaces


def _adapter_cache_root(home: Path, host: str, claude_root: Path | None = None) -> Path:
    return _host_path(home, claude_root, HOST_ADAPTERS[host].cache_relative)


def _validate_destinations(plans: list[_HostPlan], checkout: Path | None = None) -> None:
    seen: set[str] = set()
    for plan in plans:
        paths: Iterable[Path] = [plan.cache]
        if plan.registry is not None:
            paths = (*paths, plan.registry)
        paths = (*paths, *plan.marketplaces)
        for path in paths:
            _reject_parent_components(path, "destination")
            _reject_symlink_components(path, "destination")
            key = os.path.normcase(os.path.abspath(str(path)))
            if key in seen:
                raise RefreshError(f"duplicate destination in host plan: {path}")
            seen.add(key)
            if _lexists(path):
                if path.is_symlink():
                    raise RefreshError(f"destination is a symlink: {path}")
                if path == plan.cache:
                    _reject_tree_links(path, "cache destination")
                elif not path.is_file():
                    raise RefreshError(f"destination is not a regular file: {path}")
        if plan.registry is not None and not _lexists(plan.registry):
            raise RefreshError(f"required host registry is missing: {plan.registry}")
        for marketplace in plan.marketplaces:
            if _lexists(marketplace) and not marketplace.is_file():
                raise RefreshError(f"marketplace destination is not a regular file: {marketplace}")
    # The Claude root is operator-chosen, so layouts can nest: a destination
    # inside a cache directory would be moved away when that cache is swapped.
    for owner in plans:
        for plan in plans:
            for path in (plan.cache, plan.registry, *plan.marketplaces):
                if path is not None and path != owner.cache and _path_is_within(path, owner.cache):
                    raise RefreshError(f"destination {path} overlaps cache {owner.cache}")
    if checkout is not None:
        _reject_parent_components(checkout, "checkout")
        for plan in plans:
            paths: Iterable[Path] = [plan.cache]
            if plan.registry is not None:
                paths = (*paths, plan.registry)
            paths = (*paths, *plan.marketplaces)
            for path in paths:
                if _path_is_within(path, checkout) or _path_is_within(checkout, path):
                    raise RefreshError(
                        f"checkout overlaps destination {path}: {checkout}"
                    )


def _absolute_path(path: Path, what: str = "path") -> Path:
    """Make a path absolute without following symlinks."""
    _reject_parent_components(path, what)
    return Path(os.path.abspath(str(path)))


def _path_key(path: Path) -> str:
    # ``realpath`` canonicalizes Windows 8.3 aliases as well as symlink and
    # junction components for comparison.  Callers still validate the
    # original lexical path for symlinks before using this key for safety
    # decisions.
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def _path_is_within(path: Path, root: Path) -> bool:
    """Return whether canonical path is root or a canonical descendant."""
    candidate = _path_key(path)
    root_key = _path_key(root)
    try:
        return os.path.commonpath((candidate, root_key)) == root_key
    except ValueError:
        # Windows drives (or other roots) cannot be descendants of one
        # another when commonpath rejects the comparison.
        return False


def _validate_report_target(
    report_path: Path,
    checkout: Path,
    destinations: list[tuple[str, Path]],
    cache_roots: list[tuple[str, Path]],
) -> None:
    """Reject a report target before it can overwrite any transaction input."""
    report_path = _absolute_path(report_path)
    if _lexists(report_path):
        _reject_symlink(report_path, "report path")
    if _lexists(report_path) and not report_path.is_file():
        raise RefreshError(f"report path is not a regular file: {report_path}")
    cursor = report_path.parent
    while True:
        if _lexists(cursor):
            _reject_symlink(cursor, "report parent")
            if not cursor.is_dir():
                raise RefreshError(f"report parent is not a directory: {cursor}")
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    if _path_is_within(report_path, checkout):
        raise RefreshError(f"report path is inside checkout: {report_path}")

    report_key = _path_key(report_path)
    for description, destination in destinations:
        if report_key == _path_key(destination):
            raise RefreshError(f"report path conflicts with {description}: {report_path}")
    for description, cache_root in cache_roots:
        if _path_is_within(report_path, cache_root):
            raise RefreshError(f"report path is inside {description} directory: {report_path}")


def _validate_report_path(report_path: Path, checkout: Path, plans: list[_HostPlan]) -> None:
    """Reject report targets that could overwrite or be nested in inputs."""
    destinations: list[tuple[str, Path]] = []
    cache_roots: list[tuple[str, Path]] = []
    for plan in plans:
        destinations.append((f"{plan.host} cache", plan.cache))
        home = plan.cache.parents[len(HOST_ADAPTERS[plan.host].cache_relative) - 1]
        cache_roots.append((f"{plan.host} cache", _adapter_cache_root(home, plan.host)))
        if plan.registry is not None:
            destinations.append((f"{plan.host} registry", plan.registry))
        destinations.extend((f"{plan.host} marketplace", path) for path in plan.marketplaces)
    if plans:
        home = plans[0].cache.parents[len(HOST_ADAPTERS[plans[0].host].cache_relative) - 1]
        destinations.append(("refresh lock", home / _REFRESH_LOCK_NAME))
    _validate_report_target(report_path, checkout, destinations, cache_roots)


def _report_destination_skeleton(
    home: Path,
    hosts: tuple[str, ...],
    version: str | None,
    claude_root: Path | None = None,
) -> tuple[list[tuple[str, Path]], list[tuple[str, Path]]]:
    """Build report collision targets without reading or staging destinations."""
    destinations: list[tuple[str, Path]] = []
    cache_roots: list[tuple[str, Path]] = []
    destinations.append(("refresh lock", home / _REFRESH_LOCK_NAME))
    for host in hosts:
        cache, registry, marketplaces = _adapter_paths(
            home, host, version or "unknown", claude_root)
        cache_root = _adapter_cache_root(home, host, claude_root)
        cache_roots.append((f"{host} cache", cache_root))
        if version is not None:
            destinations.append((f"{host} cache", cache))
        if registry is not None:
            destinations.append((f"{host} registry", registry))
        destinations.extend((f"{host} marketplace", path) for path in marketplaces)
    return destinations, cache_roots


def _stage_plan(
    home: Path,
    checkout: Path,
    hosts: tuple[str, ...],
    version: str,
    commit_sha: str,
    expected_hashes: dict[str, str],
    mirror: list[tuple[Path, Path]],
    created_dirs: list[Path],
    sweep_stale: bool = False,
    report_path: Path | None = None,
    claude_root: Path | None = None,
) -> tuple[list[_HostPlan], list[_Operation]]:
    plans: list[_HostPlan] = []
    operations: list[_Operation] = []
    expected_digest = drift.aggregate(expected_hashes)

    # Build and validate every destination skeleton before reading an existing
    # cache or registry.  In particular, a destination with a symlinked
    # ancestor must fail before any read through that ancestor can occur.
    for host in hosts:
        cache, registry, marketplaces = _adapter_paths(home, host, version, claude_root)
        plans.append(_HostPlan(host, cache, registry, marketplaces, None, expected_digest))
    _validate_destinations(plans, checkout=checkout)
    if sweep_stale:
        # Destinations are validated (no symlinked ancestors) and nothing of
        # this run has been staged yet, so every match is from an earlier run.
        for warning in _sweep_stale_staged_temps(
            home, hosts, version, report_path, claude_root
        ):
            print(f"refresh_hosts: warning: {warning}", file=sys.stderr)
    _ensure_parent_paths(
        (
            path
            for plan in plans
            for path in (
                plan.cache,
                *(tuple([plan.registry]) if plan.registry is not None else ()),
                *plan.marketplaces,
            )
        ),
        created_dirs,
    )

    staged_paths: list[Path] = []
    try:
        for plan in plans:
            plan.before_digest = _runtime_digest(plan.cache)

            staged_cache = _new_temp_dir(
                f".zmem-refresh-{plan.host}-cache-", plan.cache.parent
            )
            staged_paths.append(staged_cache)
            for source, relative in mirror:
                target = staged_cache / relative
                _copy_file(source, target)
            staged_hashes = drift.tree_hashes(staged_cache)
            if staged_hashes != expected_hashes:
                differing = sorted(
                    rel for rel in set(staged_hashes) | set(expected_hashes)
                    if staged_hashes.get(rel) != expected_hashes.get(rel)
                )
                raise RefreshError(
                    f"staged {plan.host} cache runtime digest mismatch: "
                    f"{', '.join(differing[:5]) or 'aggregate mismatch'}"
                )
            if drift.aggregate(staged_hashes) != expected_digest:
                raise RefreshError(f"staged {plan.host} cache aggregate digest mismatch")
            operations.append(_Operation(plan.host, "cache", staged_cache, plan.cache))

            if plan.registry is not None:
                try:
                    registry_info = os.stat(str(plan.registry), follow_symlinks=False)
                    if not stat.S_ISREG(registry_info.st_mode):
                        raise RefreshError(
                            f"registry destination is not a regular file: {plan.registry}"
                        )
                    registry_mode = stat.S_IMODE(registry_info.st_mode)
                    schema_version, loaded = host_registry.load_host_registry(
                        plan.registry, plan.host
                    )
                    del schema_version
                    updated = host_registry.update_host_registry(
                        loaded,
                        host=plan.host,
                        version=version,
                        git_commit_sha=commit_sha,
                        install_path=str(plan.cache),
                    )
                    staged_registry = _new_temp_file(
                        f".zmem-refresh-{plan.host}-registry-", plan.registry.parent
                    )
                    staged_paths.append(staged_registry)
                    host_registry.write_host_registry(staged_registry, updated)
                    # The registry writer intentionally hardens a newly-created
                    # temporary file.  Restore the destination's mode on the
                    # staged sibling before the transaction replaces it, so an
                    # atomic rename does not change the host's permission policy.
                    os.chmod(str(staged_registry), registry_mode)
                except Exception as exc:
                    raise RefreshError(
                        f"cannot stage {plan.host} registry {plan.registry}: {_message(exc)}"
                    ) from exc
                operations.append(
                    _Operation(plan.host, "registry", staged_registry, plan.registry)
                )

            for index, marketplace in enumerate(plan.marketplaces):
                relative = HOST_ADAPTERS[plan.host].marketplace_sources[index]
                source = checkout.joinpath(*relative)
                if source.is_symlink() or not source.is_file():
                    raise RefreshError(
                        f"required marketplace source is missing or invalid: {source}"
                    )
                staged_marketplace = _new_temp_file(
                    f".zmem-refresh-{plan.host}-marketplace-", marketplace.parent
                )
                staged_paths.append(staged_marketplace)
                try:
                    _copy_file(source, staged_marketplace)
                except Exception as exc:
                    raise RefreshError(
                        f"cannot stage marketplace {source}: {_message(exc)}"
                    ) from exc
                operations.append(
                    _Operation(plan.host, "marketplace", staged_marketplace, marketplace)
                )
    except Exception as exc:
        cleanup_failures: list[str] = []
        for path in reversed(staged_paths):
            try:
                _remove_path(path)
            except OSError as cleanup_exc:
                cleanup_failures.append(
                    f"cleanup failed for {path}: {_message(cleanup_exc)}"
                )
        if cleanup_failures:
            raise RefreshError(
                f"{_message(exc)}; " + "; ".join(cleanup_failures)
            ) from exc
        raise
    return plans, operations


# Claude Code writes per-process liveness markers into the live cache version
# directory (``<cache>/.in_use/<pid>``).  They are host-owned state, not mirror
# content, so the no-op comparison ignores that one root-level directory on the
# destination side.  ``.orphaned_at`` is deliberately NOT ignored: a swap clears it.
_HOST_OWNED_ROOT_DIR = ".in_use"


def _is_mirror_excluded(name: str, is_dir: bool, at_root: bool) -> bool:
    """The mirror's exclusion rule, shared with ``_iter_mirror_files``."""
    if is_dir:
        return name in EXCLUDED_DIRS
    # A root-level ``.git`` file is worktree metadata, never mirrored.
    return (at_root and name == ".git") or name.endswith(EXCLUDED_SUFFIXES)


def _in_use_dir_is_plain(path: Path) -> bool:
    """True when ``.in_use`` is a real directory holding only regular files."""
    if path.is_symlink() or _is_reparse_point(path):
        return False
    if not stat.S_ISDIR(os.lstat(path).st_mode):
        return False
    with os.scandir(path) as entries:
        for entry in entries:
            child = Path(entry.path)
            try:
                if child.is_symlink() or _is_reparse_point(child):
                    return False
                if not stat.S_ISREG(os.lstat(child).st_mode):
                    return False
            except FileNotFoundError:
                # A session exited and removed its marker mid-scan; a vanished
                # liveness marker is not a cache difference.
                continue
    return True


def _mirror_tree_files(
    root: Path, ignore_host_state: bool = False
) -> dict[str, Path] | None:
    """Map case-sensitive POSIX relative path -> file, or None if not a clean mirror.

    Exclusions come from ``_is_mirror_excluded``, the same predicate
    ``_iter_mirror_files`` uses.  With ``ignore_host_state`` (destination side
    only) a root-level ``.in_use`` directory is skipped after verifying it holds
    only regular, non-link files.  Any symlink, junction, reparse point,
    non-regular entry or enumeration error returns ``None`` so the caller treats
    the tree as changed and the normal transaction handles it.
    """
    try:
        if root.is_symlink() or _is_reparse_point(root) or not root.is_dir():
            return None
        files: dict[str, Path] = {}
        failed: list[OSError] = []
        for dirpath, dirnames, filenames in os.walk(
            root, topdown=True, followlinks=False, onerror=failed.append
        ):
            current = Path(dirpath)
            at_root = current == root
            kept: list[str] = []
            for name in dirnames:
                child = current / name
                if child.is_symlink() or _is_reparse_point(child):
                    return None
                if ignore_host_state and at_root and name == _HOST_OWNED_ROOT_DIR:
                    if not _in_use_dir_is_plain(child):
                        return None
                    continue
                if _is_mirror_excluded(name, True, at_root):
                    continue
                if not stat.S_ISDIR(os.lstat(child).st_mode):
                    return None
                kept.append(name)
            dirnames[:] = kept
            for name in filenames:
                child = current / name
                if child.is_symlink() or _is_reparse_point(child):
                    return None
                if _is_mirror_excluded(name, False, at_root):
                    continue
                if not stat.S_ISREG(os.lstat(child).st_mode):
                    return None
                files[child.relative_to(root).as_posix()] = child
        if failed:
            return None
        return files
    except OSError:
        return None


def _cache_matches_staged(
    destination: Path, staged: Path, *, ignore_host_state: bool = False
) -> bool:
    """Exact full-mirror comparison: same file set, raw-byte-equal contents."""
    installed = _mirror_tree_files(
        destination, ignore_host_state=ignore_host_state
    )
    wanted = _mirror_tree_files(staged)
    if installed is None or wanted is None or set(installed) != set(wanted):
        return False
    try:
        return all(
            filecmp.cmp(str(installed[rel]), str(wanted[rel]), shallow=False)
            for rel in wanted
        )
    except OSError:
        return False


def _destination_matches_staged(operation: _Operation, plan: _HostPlan) -> bool:
    """Whether committing *operation* would leave its destination unchanged.

    Cache directories must match the staged mirror exactly (see
    ``_cache_matches_staged``) and also carry the expected runtime digest; the
    digest alone is not enough because it covers only the runtime surface and
    normalizes CRLF.  Registry and marketplace files must be regular, non-link
    files holding exactly the staged bytes.  Anything unreadable or unusual
    counts as "changed" so the normal transaction (and its existing validation
    and rollback) handles it.
    """
    destination = operation.destination
    if operation.kind == "cache":
        return (
            plan.before_digest is not None
            and plan.before_digest == plan.after_digest
            and _cache_matches_staged(
                destination,
                operation.source,
                ignore_host_state=operation.host == "claude",
            )
        )
    try:
        info = os.stat(str(destination), follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or _is_reparse_point(destination):
            return False
        return destination.read_bytes() == operation.source.read_bytes()
    except OSError:
        return False


def _discard_skipped_temps(
    operations: list[_Operation], retained: set[Path]
) -> list[str]:
    """Best-effort removal of staged temporaries of skipped operations.

    A no-op run must not fail because a scanner briefly holds a freshly
    written temp file, so removal is retried briefly and a persistent failure is
    returned as a warning.  The path is recorded in ``retained`` so no later
    cleanup pass retries or mistakes it for a disposable transaction temp.
    """
    warnings: list[str] = []
    for operation in operations:
        for path in (operation.source, operation.backup):
            if path is None:
                continue
            error: OSError | None = None
            for attempt in range(3):
                try:
                    _remove_path(path)
                    error = None
                    break
                except FileNotFoundError:
                    error = None
                    break
                except OSError as exc:
                    error = exc
                    time.sleep(0.1 * (attempt + 1))
            if error is not None:
                retained.add(path)
                warnings.append(f"could not remove staged temporary {path}: {_message(error)}")
    return warnings


_STALE_STAGED_TEMP_RE = re.compile(
    r"^\.zmem-refresh-(?:codex|claude|zcode)-(?:cache|registry|marketplace)-"
    r"[0-9a-f]{%d}(?:\.tmp)?$" % (_TEMP_RANDOM_BYTES * 2)
)


def _sweep_stale_staged_temps(
    home: Path,
    hosts: tuple[str, ...],
    version: str,
    report_path: Path | None = None,
    claude_root: Path | None = None,
) -> list[str]:
    """Remove leftover staged and report temporaries from earlier runs.

    Runs under the refresh lock, so no other refresh owns them.  Only names
    that match this module's staged-temp pattern or the exact report sibling
    temp pattern are touched, and only real directories or regular files;
    links are never followed.  ``-backup-`` names never match: a retained
    preimage is operator recovery data.  Every failure is returned as a warning
    and never aborts the run.
    """
    warnings: list[str] = []
    parents: dict[str, Path] = {}
    report_temp_pattern: re.Pattern[str] | None = None
    try:
        for host in hosts:
            cache, registry, marketplaces = _adapter_paths(
                home, host, version, claude_root)
            for destination in (cache, registry, *marketplaces):
                if destination is not None:
                    parents[os.path.normcase(str(destination.parent))] = destination.parent
        if report_path is not None:
            report_path = Path(report_path)
            parents[os.path.normcase(str(report_path.parent))] = report_path.parent
            report_temp_pattern = re.compile(
                rf"^\.{re.escape(report_path.name)}\.[0-9a-f]"
                rf"{{{_TEMP_RANDOM_BYTES * 2}}}\.tmp$"
            )
    except Exception as exc:
        return [f"cannot enumerate stale staged temporaries: {_message(exc)}"]
    for parent in parents.values():
        try:
            if parent.is_symlink() or _is_reparse_point(parent) or not parent.is_dir():
                continue
            entries = [Path(entry.path) for entry in os.scandir(parent)]
        except OSError as exc:
            warnings.append(
                f"cannot scan stale temporary parent {parent}: {_message(exc)}"
            )
            continue
        for path in entries:
            if not _STALE_STAGED_TEMP_RE.match(path.name) and not (
                report_temp_pattern is not None
                and report_path is not None
                and parent == report_path.parent
                and report_temp_pattern.match(path.name)
            ):
                continue
            try:
                if path.is_symlink() or _is_reparse_point(path):
                    continue
                mode = os.lstat(path).st_mode
                if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    continue
                _remove_path(path)
            except Exception as exc:
                warnings.append(f"could not sweep stale temporary {path}: {_message(exc)}")
    return warnings


def _drop_unchanged_operations(
    plans: list[_HostPlan], operations: list[_Operation], retained: set[Path]
) -> tuple[list[_Operation], list[str]]:
    """Remove every operation whose destination already holds the staged bytes.

    Each operation is judged independently, so a host whose registry drifted
    still keeps its (identical) live cache directory in place.  A plan left
    with no operations is marked ``unchanged``.  Returns the remaining
    operations and non-fatal warnings about staged temporaries that could not
    be removed.
    """
    plan_by_host = {plan.host: plan for plan in plans}
    kept: list[_Operation] = []
    dropped: list[_Operation] = []
    for operation in operations:
        plan = plan_by_host.get(operation.host)
        if plan is not None and _destination_matches_staged(operation, plan):
            dropped.append(operation)
        else:
            kept.append(operation)
    kept_hosts = {operation.host for operation in kept}
    for plan in plans:
        if plan.host not in kept_hosts:
            plan.status = "unchanged"
    return kept, _discard_skipped_temps(dropped, retained)


def _backup_operations(operations: list[_Operation]) -> None:
    for operation in operations:
        destination = operation.destination
        if not _lexists(destination):
            operation.existed = False
            continue
        backup = _new_temp_path(
            f".zmem-refresh-{operation.host}-{operation.kind}-backup-",
            destination.parent,
        )
        try:
            if destination.is_dir() and not destination.is_symlink():
                _reject_tree_links(destination, "destination backup")
                # Reserve the sibling name now; the existing directory is
                # atomically moved there during commit.  Copying a directory
                # here cannot produce an atomic directory replacement.
            elif destination.is_file() and not destination.is_symlink():
                # The regular-file preimage is also moved atomically during
                # commit, preserving its mode and other filesystem metadata.
                pass
            else:
                raise RefreshError(f"destination is not backupable: {destination}")
        except Exception as exc:
            try:
                _remove_path(backup)
            except OSError as cleanup_exc:
                raise RefreshError(
                    f"cannot back up {destination}: {_message(exc)}; "
                    f"cleanup failed: {_message(cleanup_exc)}"
                ) from exc
            raise RefreshError(f"cannot back up {destination}: {_message(exc)}") from exc
        # The sibling reservation succeeded.  The preimage itself is moved
        # under the transaction lock immediately before its replacement.
        operation.existed = True
        operation.backup = backup


def _cleanup_operation_temps(
    operations: list[_Operation], retained_backups: set[Path] | None = None
) -> list[str]:
    """Remove staged sources and backups, retaining anything that fails.

    ``retained_backups`` is historically named, but it is also used for staged
    sources.  A failed cleanup must never be retried by a later cleanup pass:
    the path is retained for operator recovery instead of being mistaken for a
    disposable transaction temporary.
    """
    retained = retained_backups if retained_backups is not None else set()
    failures: list[str] = []
    for operation in operations:
        for path in (operation.source, operation.backup):
            if path is None or path in retained:
                continue
            try:
                _remove_path(path)
            except OSError as exc:
                failures.append(f"cleanup failed for {path}: {_message(exc)}")
                retained.add(path)
    return failures


def _ensure_parent_paths(destinations: Iterable[Path], created: list[Path]) -> None:
    seen: set[str] = set()
    for destination in destinations:
        parent = destination.parent
        _reject_symlink_components(parent, "destination parent")
        missing: list[Path] = []
        cursor = parent
        while not _lexists(cursor):
            missing.append(cursor)
            if cursor.parent == cursor:
                raise RefreshError(f"cannot create destination parent for {destination}")
            cursor = cursor.parent
        _reject_symlink(cursor, "destination parent")
        if not cursor.is_dir():
            raise RefreshError(f"destination parent is not a directory: {cursor}")
        for path in reversed(missing):
            key = os.path.normcase(os.path.abspath(str(path)))
            if key in seen:
                continue
            try:
                path.mkdir()
            except OSError as exc:
                raise RefreshError(f"cannot create destination parent {path}: {_message(exc)}") from exc
            _reject_symlink_components(path, "destination parent")
            created.append(path)
            seen.add(key)


def _ensure_report_parent(path: Path, created: list[Path]) -> None:
    """Create a report parent while recording every directory we create."""
    parent = path.parent
    _reject_symlink_components(parent, "report parent")
    missing: list[Path] = []
    cursor = parent
    while not _lexists(cursor):
        missing.append(cursor)
        if cursor.parent == cursor:
            raise RefreshError(f"cannot create report parent for {path}")
        cursor = cursor.parent
    _reject_symlink(cursor, "report parent")
    if not cursor.is_dir():
        raise RefreshError(f"report parent is not a directory: {cursor}")
    for directory in reversed(missing):
        try:
            directory.mkdir()
        except OSError as exc:
            raise RefreshError(f"cannot create report parent {directory}: {_message(exc)}") from exc
        created.append(directory)


def _cleanup_created_dirs(created_dirs: list[Path]) -> list[str]:
    failures: list[str] = []
    for path in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
        try:
            if _lexists(path) and path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
                path.rmdir()
        except Exception as exc:
            failures.append(f"rollback cleanup failed for {path}: {_message(exc)}")
    return failures


def _rollback(
    operations: list[_Operation],
    created_dirs: list[Path],
    retained_backups: set[Path] | None = None,
) -> list[str]:
    failures: list[str] = []
    retained = retained_backups if retained_backups is not None else set()
    for operation in reversed(operations):
        if not operation.mutated:
            continue
        destination = operation.destination
        try:
            if operation.existed:
                if operation.backup is None or not _lexists(operation.backup):
                    raise RefreshError(f"preimage backup is missing for {destination}")
                _remove_path(destination)
                if operation.backup.is_dir():
                    shutil.copytree(operation.backup, destination, symlinks=False)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(operation.backup, destination)
            else:
                _remove_path(destination)
        except Exception as exc:
            failure = f"rollback failed for {destination}: {_message(exc)}"
            backup = operation.backup
            if operation.existed and backup is not None and _lexists(backup):
                retained.add(backup)
                failure += f"; preimage retained at {backup}"
            failures.append(failure)
    # Temporary sources and successfully restored backups must be gone before
    # created destination parents are considered for removal.  Retained
    # preimages are deliberately excluded so they remain recoverable.
    failures.extend(_cleanup_operation_temps(operations, retained))
    failures.extend(_cleanup_created_dirs(created_dirs))
    return failures


def _report_bytes(report: dict[str, Any]) -> bytes:
    _validate_report(report)
    return (
        json.dumps(
            report,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def _stage_report(
    path: Path,
    report: dict[str, Any],
    created_dirs: list[Path] | None = None,
) -> Path:
    """Serialize a report before commit and return its reserved sibling path."""
    path = _absolute_path(Path(path), "report path")
    if _lexists(path):
        _reject_symlink(path, "report path")
    tracked_dirs = created_dirs if created_dirs is not None else []
    _ensure_report_parent(path, tracked_dirs)
    temp_name = _new_temp_file(f".{path.name}.", path.parent)
    try:
        with open(temp_name, "wb") as fh:
            fh.write(_report_bytes(report))
            fh.flush()
            os.fsync(fh.fileno())
    except Exception as exc:
        try:
            _remove_path(temp_name)
        except OSError as cleanup_exc:
            raise RefreshError(
                f"cannot stage report {path}: {_message(exc)}; "
                f"cleanup failed: {_message(cleanup_exc)}"
            ) from exc
        raise RefreshError(f"cannot stage report {path}: {_message(exc)}") from exc
    return temp_name


def _atomic_write_report(
    path: Path,
    report: dict[str, Any],
    created_dirs: list[Path] | None = None,
) -> None:
    path = _absolute_path(Path(path), "report path")
    temp_name = _stage_report(path, report, created_dirs)
    try:
        os.replace(temp_name, path)
    except Exception as exc:
        cleanup_failures = _cleanup_operation_temps(
            [_Operation("report", "report", temp_name, path)]
        )
        detail = f"cannot replace report {path}: {_message(exc)}"
        if cleanup_failures:
            detail += "; " + "; ".join(cleanup_failures)
        raise RefreshError(detail) from exc


_REPORT_KEYS = frozenset(
    {"checkout", "version", "gitCommitSha", "hosts", "mismatchCount", "ok"}
)
_HOST_ROW_KEYS = frozenset(
    {
        "host",
        "cacheRoot",
        "registryPath",
        "marketplacePaths",
        "beforeDigest",
        "afterDigest",
        "status",
        "mismatches",
    }
)


def _validate_report(report: dict[str, Any]) -> None:
    """Validate the closed report contract without a jsonschema dependency."""
    if not isinstance(report, dict) or set(report) != _REPORT_KEYS:
        raise ValueError("refresh report has an unexpected top-level shape")
    for key in ("checkout", "version"):
        if not isinstance(report[key], str) or not report[key]:
            raise ValueError(f"refresh report {key} must be a nonempty string")
    commit_sha = report["gitCommitSha"]
    if not isinstance(commit_sha, str) or not SHA_RE.fullmatch(commit_sha):
        raise ValueError("refresh report gitCommitSha must be a 40-character SHA")
    hosts = report["hosts"]
    if not isinstance(hosts, list) or not hosts or len(hosts) > len(HOSTS):
        raise ValueError("refresh report hosts must be a nonempty list of hosts")
    names: list[str] = []
    for row in hosts:
        if not isinstance(row, dict) or set(row) != _HOST_ROW_KEYS:
            raise ValueError("refresh report host record has an unexpected shape")
        name = row["host"]
        if name not in HOSTS or name in names:
            raise ValueError("refresh report hosts must be unique supported hosts")
        names.append(name)
        if names != sorted(names, key=HOSTS.index):
            raise ValueError("refresh report hosts must use canonical order")
        for key in ("cacheRoot", "status"):
            if not isinstance(row[key], str) or not row[key]:
                raise ValueError(f"refresh report {name} {key} must be nonempty")
        registry_path = row["registryPath"]
        if registry_path is not None and (not isinstance(registry_path, str) or not registry_path):
            raise ValueError(f"refresh report {name} registryPath is invalid")
        marketplace_paths = row["marketplacePaths"]
        if not isinstance(marketplace_paths, list) or any(
            not isinstance(path, str) or not path for path in marketplace_paths
        ):
            raise ValueError(f"refresh report {name} marketplacePaths are invalid")
        for key in ("beforeDigest", "afterDigest"):
            digest = row[key]
            if digest is not None and (not isinstance(digest, str) or not HEX_DIGEST_RE.fullmatch(digest)):
                raise ValueError(f"refresh report {name} {key} is not a SHA-256 digest")
        mismatches = row["mismatches"]
        if not isinstance(mismatches, list) or any(not isinstance(item, str) for item in mismatches):
            raise ValueError(f"refresh report {name} mismatches are invalid")
    mismatch_count = report["mismatchCount"]
    if not isinstance(mismatch_count, int) or isinstance(mismatch_count, bool) or mismatch_count < 0:
        raise ValueError("refresh report mismatchCount must be a nonnegative integer")
    if mismatch_count != sum(len(row["mismatches"]) for row in hosts):
        raise ValueError("refresh report mismatchCount does not match host mismatches")
    if not isinstance(report["ok"], bool):
        raise ValueError("refresh report ok must be boolean")
    if report["ok"] and mismatch_count:
        raise ValueError("successful refresh report cannot contain mismatches")


def _build_report(
    checkout: Path,
    version: str | None,
    commit_sha: str | None,
    plans: list[_HostPlan],
    *,
    dry_run: bool,
    ok: bool,
) -> dict[str, Any]:
    hosts = [plan.report_row() for plan in plans]
    mismatch_count = sum(len(row["mismatches"]) for row in hosts)
    return {
        "checkout": str(checkout),
        # The report schema intentionally requires release identity even for a
        # failed preflight.  All-zero values are an explicit unavailable
        # sentinel; the host mismatches carry the actionable reason.
        "gitCommitSha": commit_sha if commit_sha and SHA_RE.fullmatch(commit_sha) else "0" * 40,
        "hosts": hosts,
        "mismatchCount": mismatch_count,
        "ok": bool(ok and mismatch_count == 0),
        "version": version or "unknown",
    }


def _failed_plans(
    home: Path,
    hosts: tuple[str, ...],
    version: str | None,
    message: str,
    claude_root: Path | None = None,
) -> list[_HostPlan]:
    plans: list[_HostPlan] = []
    for host in hosts:
        cache, registry, marketplaces = _adapter_paths(
            home, host, version or "unknown", claude_root)
        plans.append(
            _HostPlan(
                host,
                cache,
                registry,
                marketplaces,
                None,
                None,
                [message],
                "failed",
            )
        )
    return plans


@contextlib.contextmanager
def _refresh_lock(home: Path):
    """Acquire a kernel-backed single-flight lock for one operator home.

    The lock file is deliberately retained as a pathname after release.  The
    advisory lock itself is held on the open descriptor, so a process death
    releases it automatically and cannot leave a stale marker blocking future
    refreshes.
    """
    lock = Path(home) / _REFRESH_LOCK_NAME
    _reject_symlink_components(home, "home")
    if not _lexists(home) or not home.is_dir():
        raise RefreshError(f"home does not exist or is not a directory: {home}")
    _reject_symlink_components(lock, "refresh lock")
    descriptor: int | None = None
    try:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(str(lock), flags, 0o600)
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"zmem refresh lock\n")
        os.lseek(descriptor, 0, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        busy = (
            isinstance(exc, BlockingIOError)
            or getattr(exc, "errno", None) in (errno.EACCES, errno.EAGAIN)
            or getattr(exc, "winerror", None) in (33, 36)
        )
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if busy:
            raise RefreshError(f"another host refresh is already running: {lock}") from exc
        raise RefreshError(f"cannot acquire refresh lock {lock}: {_message(exc)}") from exc
    if descriptor is None:
        raise RefreshError(f"cannot acquire refresh lock {lock}")
    try:
        yield lock
    finally:
        try:
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            try:
                os.close(descriptor)
            except OSError as exc:
                raise RefreshError(f"cannot close refresh lock {lock}: {_message(exc)}") from exc


def _refresh_transaction(
    home: Path,
    checkout: Path,
    hosts: tuple[str, ...],
    report_path: Path | None = None,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    if not hosts or any(host not in HOST_ADAPTERS for host in hosts):
        unknown = [host for host in hosts if host not in HOST_ADAPTERS]
        raise RefreshError("unknown host(s): " + ", ".join(unknown or ["<empty>"]))
    if len(set(hosts)) != len(hosts):
        raise RefreshError("host list contains duplicates")
    home = Path(home)
    _reject_parent_components(home, "home")
    _reject_symlink_components(home, "home")
    home = _absolute_path(home)
    # Resolved once, and only for a Claude refresh: a bad CLAUDE_CONFIG_DIR
    # must not stop the other hosts.
    claude_root = _claude_override_root(home) if "claude" in hosts else None
    with _refresh_lock(home):
        return _refresh_transaction_locked(
            home, checkout, hosts, report_path, dry_run=dry_run,
            claude_root=claude_root,
        )


def _refresh_transaction_locked(
    home: Path,
    checkout: Path,
    hosts: tuple[str, ...],
    report_path: Path | None = None,
    *,
    dry_run: bool,
    claude_root: Path | None = None,
) -> dict[str, Any]:
    home = Path(home)
    home = home.resolve()
    checkout = Path(checkout)
    # Check the spelling supplied by the caller before resolving it.  Resolving
    # first would turn a symlinked checkout root into an apparently ordinary
    # directory and undermine the no-links mirror contract.
    _reject_symlink_components(checkout, "checkout")
    _reject_parent_components(checkout, "checkout")
    checkout = checkout.resolve()
    report_path = (
        _absolute_path(Path(report_path), "report path")
        if report_path is not None
        else None
    )
    plans: list[_HostPlan] = []
    version: str | None = None
    commit_sha: str | None = None
    created_dirs: list[Path] = []
    report_created_dirs: list[Path] = []
    report_preflight_ok = report_path is None
    operations: list[_Operation] = []
    retained_backups: set[Path] = set()
    commit_succeeded = False
    cleanup_failures: list[str] = []
    try:
        if report_path is not None:
            skeleton, skeleton_caches = _report_destination_skeleton(
                home.resolve(), hosts, None, claude_root)
            _validate_report_target(report_path, checkout, skeleton, skeleton_caches)
            # Registry/marketplace collisions are now proven absent.  This
            # permits an actionable failure report if checkout validation
            # itself fails before a release version can be discovered.
            report_preflight_ok = True
        version, commit_sha, expected_hashes, mirror = _validate_checkout(checkout)
        if report_path is not None:
            report_preflight_ok = False
            skeleton, skeleton_caches = _report_destination_skeleton(
                home.resolve(), hosts, version, claude_root)
            _validate_report_target(report_path, checkout, skeleton, skeleton_caches)
            report_preflight_ok = True
        plans = []
        plans, operations = _stage_plan(
            home.resolve(),
            checkout,
            hosts,
            version,
            commit_sha,
            expected_hashes,
            mirror,
            created_dirs,
            sweep_stale=not dry_run,
            report_path=report_path,
            claude_root=claude_root,
        )
        if dry_run:
            for plan in plans:
                plan.status = "dry-run"
            report = _build_report(checkout, version, commit_sha, plans, dry_run=True, ok=True)
            cleanup_failures = _cleanup_operation_temps(operations)
            cleanup_failures.extend(_cleanup_created_dirs(created_dirs))
            if cleanup_failures:
                raise RefreshError("transaction cleanup failed: " + "; ".join(cleanup_failures))
            if report_path is not None:
                _atomic_write_report(report_path, report, report_created_dirs)
            return report

        # No-op fast path: any destination (cache, registry, marketplace file)
        # that already holds the exact bytes about to be written is left
        # untouched, and a host with nothing to change is reported
        # "unchanged".  Renaming a live cache directory fails on Windows while
        # any process holds a handle inside it, so skipping the swap is what
        # lets an up-to-date refresh succeed.
        operations, skipped_warnings = _drop_unchanged_operations(
            plans, operations, retained_backups
        )
        for warning in skipped_warnings:
            # Non-fatal: the destinations are already correct.  The report
            # contract has no warning field (any mismatch makes ok false), so
            # surface the leftover temp on stderr instead.
            print(f"refresh_hosts: warning: {warning}", file=sys.stderr)
        for plan in plans:
            if plan.status != "unchanged":
                plan.status = "refreshed"
        # Stage the final report before any destination is changed.  It is
        # committed as the last transaction operation, so a report failure
        # rolls back the cache and registry replacements as well.
        report_operation: _Operation | None = None
        if report_path is not None:
            staged_report = _stage_report(report_path, _build_report(
                checkout, version, commit_sha, plans, dry_run=False, ok=True
            ), report_created_dirs)
            report_operation = _Operation("report", "report", staged_report, report_path)
            operations.append(report_operation)
        _backup_operations(operations)
        for operation in operations:
            try:
                # Mark the operation before moving its preimage.  Both moves
                # are atomic renames; unlike delete-before-replace this never
                # destroys the old state before a recoverable preimage exists.
                operation.mutated = True
                if operation.existed:
                    if operation.backup is None:
                        raise RefreshError(
                            f"preimage backup is missing for {operation.destination}"
                        )
                    os.replace(str(operation.destination), str(operation.backup))
                os.replace(str(operation.source), str(operation.destination))
            except Exception as exc:
                raise RefreshError(
                    f"replacement failed for {operation.destination}: {_message(exc)}"
                ) from exc
        for plan in plans:
            actual_digest = _runtime_digest(plan.cache)
            if actual_digest != plan.after_digest:
                raise RefreshError(
                    f"installed {plan.host} cache runtime digest mismatch: "
                    f"expected {plan.after_digest}, got {actual_digest}"
                )
            plan.after_digest = actual_digest
        report = _build_report(checkout, version, commit_sha, plans, dry_run=False, ok=True)
        # Every destination, including the final report, has been replaced and
        # its runtime digest has been verified.  Cleanup is post-commit work;
        # failures from here must not send the transaction through rollback.
        commit_succeeded = True
        cleanup_failures = _cleanup_operation_temps(operations, retained_backups)
        if cleanup_failures:
            raise RefreshError("transaction cleanup failed: " + "; ".join(cleanup_failures))
        return report
    except Exception as exc:
        failure = _message(exc)
        plans_were_validated = bool(plans)
        if commit_succeeded:
            # The new state is authoritative even though one or more temporary
            # paths could not be removed.  Keep those paths in
            # ``retained_backups`` (the cleanup helper records both failed
            # sources and failed backups) so the finalizer cannot retry a
            # potentially recoverable path.  Surface the residue in a valid
            # failure report while preserving the installed replacements.
            for plan in plans:
                plan.mismatches.extend(cleanup_failures or [failure])
            report = _build_report(checkout, version, commit_sha, plans, dry_run=False, ok=False)
            if report_path is not None and report_preflight_ok:
                try:
                    _atomic_write_report(report_path, report, report_created_dirs)
                except Exception as report_exc:
                    report_failure = (
                        "cannot write cleanup failure report: "
                        + _message(report_exc)
                    )
                    for plan in plans:
                        plan.mismatches.append(report_failure)
                    report = _build_report(
                        checkout, version, commit_sha, plans, dry_run=False, ok=False
                    )
            raise RefreshError(failure, report) from exc
        if plans:
            for plan in plans:
                plan.status = "failed"
                plan.mismatches.append(failure)
        else:
            plans = _failed_plans(home.resolve(), hosts, version, failure, claude_root)
        rollback_failures: list[str] = []
        if not dry_run and operations:
            rollback_failures = _rollback(operations, created_dirs, retained_backups)
            for plan in plans:
                plan.mismatches.extend(rollback_failures)
        elif not dry_run:
            cleanup_failures = _cleanup_created_dirs(created_dirs)
            for plan in plans:
                plan.mismatches.extend(cleanup_failures)
        else:
            cleanup_failures = _cleanup_created_dirs(created_dirs)
            for plan in plans:
                plan.mismatches.extend(cleanup_failures)
        # The failure report describes the post-rollback reality.  In
        # particular, afterDigest must not retain the planned new digest when
        # the old preimage was restored.
        if plans_were_validated:
            for plan in plans:
                try:
                    plan.after_digest = _runtime_digest(plan.cache)
                except Exception as digest_exc:
                    plan.after_digest = None
                    plan.mismatches.append(
                        f"cannot recompute restored {plan.host} cache digest: "
                        f"{_message(digest_exc)}"
                    )
        report = _build_report(checkout, version, commit_sha, plans, dry_run=dry_run, ok=False)
        if report_path is not None and report_preflight_ok:
            try:
                _atomic_write_report(report_path, report, report_created_dirs)
            except Exception:
                # A report replacement failure must preserve an existing
                # report and must never hide the failed transaction.
                cleanup_failures = _cleanup_created_dirs(report_created_dirs)
                for plan in plans:
                    plan.mismatches.extend(cleanup_failures)
        raise RefreshError(failure, report) from exc
    finally:
        # Normal paths perform cleanup before returning; this final pass covers
        # preflight/staging exceptions without hiding cleanup failures that are
        # already included in the failure report.
        _cleanup_operation_temps(operations, retained_backups)
        if dry_run:
            _cleanup_created_dirs(created_dirs)


def refresh_host(
    checkout: Path,
    host: str,
    home: Path,
    *,
    dry_run: bool = False,
) -> dict:
    """Refresh one host and return its report row without writing a report."""
    if host not in HOST_ADAPTERS:
        raise RefreshError(f"unknown host: {host}")
    report = _refresh_transaction(
        Path(home),
        Path(checkout),
        (host,),
        dry_run=bool(dry_run),
    )
    return report["hosts"][0]


def _parser() -> argparse.ArgumentParser:
    # Keep the documented hosts default on one line so scheduled-task logs and
    # the public help contract expose the complete canonical host order.
    parser = argparse.ArgumentParser(
        description="Refresh zmem host caches transactionally",
        formatter_class=argparse.RawTextHelpFormatter,
        epilog="default hosts: codex,claude,zcode",
    )
    parser.add_argument(
        "--checkout",
        dest="checkout",
        type=str,
        required=True,
        help="checkout directory to mirror",
    )
    parser.add_argument(
        "--report",
        dest="report",
        type=str,
        required=True,
        help="JSON report output path",
    )
    parser.add_argument(
        "--hosts",
        dest="hosts",
        type=str,
        default=",".join(HOSTS),
        help="comma-separated host caches to refresh",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="validate and report without replacing files",
    )
    return parser


def _parse_hosts(raw: str, parser: argparse.ArgumentParser) -> tuple[str, ...]:
    values = [part.strip() for part in raw.split(",")]
    if not values or any(not value for value in values):
        parser.error("--hosts must contain one or more nonempty host names")
    if len(values) != len(set(values)):
        parser.error("--hosts must not contain duplicates")
    unknown = [value for value in values if value not in HOST_ADAPTERS]
    if unknown:
        parser.error("unknown host(s): " + ", ".join(unknown))
    # Canonical ordering makes reports and replacement order independent of
    # command-line permutation while still permitting a strict subset.
    return tuple(host for host in HOSTS if host in values)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    hosts = _parse_hosts(args.hosts, parser)
    try:
        _refresh_transaction(
            Path.home(),
            Path(args.checkout),
            hosts,
            Path(args.report),
            dry_run=bool(args.dry_run),
        )
    except RefreshError as exc:
        print(f"[refresh-hosts] refresh failed: {_message(exc)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
