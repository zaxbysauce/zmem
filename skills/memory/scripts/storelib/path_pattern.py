"""The optional path pattern of a memory (issue #738).

A pattern ties a memory to files of one project: ``migrations/**``. The
pre-tool lane compares it with the file that a tool is about to change.

Rules:

* The pattern is relative to the repository folder, or to the project folder of
  the host without a repository, and always covers the whole path. ``*.tsx`` is a
  file in that folder itself, ``**/*.tsx`` a file at any depth.
* ``*`` is any text and ``?`` one character inside one path part.
* ``**`` stands alone in its part and is any number of folders, also none. At
  the end it is everything below the folder.
* ``\\`` and ``/`` are the same. A ``/`` at the end means ``/**``. ``[``, ``{``
  and ``!`` are ordinary characters.
* Upper and lower case are the same on Windows only.

No error text repeats a pattern or a path: both can name a private folder.
"""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata

MAX_PATTERN_CHARS = 256
MAX_ROWS_PER_CALL = 2
# The same order as the PROJECT line of hooks/zmem-pretool-recall.sh.
_PROJECT_ENV = ("ZMEM_PROJECT", "ZCODE_PROJECT_DIR", "CLAUDE_PROJECT_DIR")
_DRIVE_RE = re.compile(r"[A-Za-z]:")


def normalize_pattern(value: object) -> str:
    """The stored form of a pattern; ValueError when it is not allowed."""
    # Here and not at the top: an older redaction.py beside this file (half an
    # upgrade) may only stop a command that has a pattern.
    from redaction import (
        SECRET_GENERIC_PATTERNS, has_credential_shape, namespace_has_credential)

    if not isinstance(value, str):
        raise ValueError("path pattern must be text")
    text = unicodedata.normalize("NFC", value.strip()).replace("\\", "/")
    if not text:
        raise ValueError("path pattern is empty")
    if not text.isprintable():
        raise ValueError("path pattern has a control character")
    absolute = "path pattern must be relative to the project folder"
    if text.startswith("/"):
        raise ValueError(absolute)
    parts: list[str] = []
    for part in (text + "**" if text.endswith("/") else text).split("/"):
        if part == "..":
            raise ValueError("path pattern must not contain '..'")
        if "**" in part and part != "**":
            raise ValueError("'**' must stand alone between two '/'")
        if part in ("", ".") or (part == "**" and parts[-1:] == ["**"]):
            continue
        parts.append(part)
    text = "/".join(parts).strip()
    if text.startswith("~") or _DRIVE_RE.match(text):
        raise ValueError(absolute)
    if len(text) > MAX_PATTERN_CHARS:
        raise ValueError(
            f"path pattern is over the {MAX_PATTERN_CHARS} character limit")
    if not text.strip("*?/."):
        raise ValueError("path pattern matches every file; name a folder, "
                         "a file or a file type")
    # A "/" is a base64 character, so the rules for a plain run read one part
    # at a time; an ordinary folder chain is no secret.
    if (namespace_has_credential(text) or has_credential_shape(text)
            or any(rule.search(part) for rule in SECRET_GENERIC_PATTERNS
                   for part in parts)):
        raise ValueError("path pattern looks like a credential")
    return text


def has_column(conn) -> bool:
    """False for a store from before v21 that this read does not upgrade."""
    return any(row[1] == "path_pattern"
               for row in conn.execute("PRAGMA table_info(memory)"))


def usable_pattern(value: object) -> str:
    """The stored form, or "" for a pattern that is not allowed."""
    try:
        return normalize_pattern(value)
    except ValueError:
        return ""


def _glob(pattern, items, star, same) -> bool:
    """Match with one mark to go back to, so at most len * len steps."""
    at = pos = 0
    mark = None
    while pos < len(items):
        if at < len(pattern) and pattern[at] == star:
            mark, at = (at, pos), at + 1
        elif at < len(pattern) and same(pattern[at], items[pos]):
            at, pos = at + 1, pos + 1
        elif mark is not None:
            mark = (mark[0], mark[1] + 1)
            at, pos = mark[0] + 1, mark[1]
        else:
            return False
    return all(item == star for item in pattern[at:])


def _same_part(pattern: str, name: str) -> bool:
    return _glob(pattern, name, "*", lambda want, have: want in ("?", have))


def matches(pattern: str, path: str, *, ignore_case: bool | None = None) -> bool:
    """Does the project-relative ``path`` match a normalized ``pattern``?"""
    if not pattern or not path:
        return False
    path = unicodedata.normalize("NFC", path)
    if os.name == "nt" if ignore_case is None else ignore_case:
        pattern, path = pattern.casefold(), path.casefold()
    parts = pattern.split("/")
    if parts[-1] == "**":
        parts.append("*")
    return _glob(parts, path.split("/"), "**", _same_part)


def project_root(environ=None) -> str | None:
    """The repository of the current project, or its folder without one."""
    environ = os.environ if environ is None else environ
    folder = next((environ[name] for name in _PROJECT_ENV if environ.get(name)), "")
    if not folder or not os.path.isabs(folder):
        return None
    try:
        start = at = os.path.realpath(folder)
        while not os.path.exists(os.path.join(at, ".git")):
            parent = os.path.dirname(at)
            if parent == at:
                return start
            at = parent
        return at
    except (OSError, ValueError):
        return None


def relative_path(file_path: object, root: str) -> str | None:
    """The real path of a file below ``root``, with "/"; None outside it.

    Links and ".." are resolved first. A relative path starts at ``root``.
    """
    if not isinstance(file_path, str) or not file_path.strip():
        return None
    try:
        target = os.path.join(root, file_path)
        drive, home = (os.path.normcase(os.path.splitdrive(path)[0])
                       for path in (target, root))
        if drive.startswith("\\\\") and drive != home:
            return None  # Do not contact another host for a path comparison.
        found = os.path.relpath(os.path.realpath(target), os.path.realpath(root))
    except (OSError, ValueError):
        return None
    parts = found.replace(os.sep, "/").split("/")
    return None if parts[0] in ("..", ".") or os.path.isabs(found) else "/".join(parts)


def matching_ids(conn, namespaces, file_path: object, environ=None) -> list[tuple[str, str]]:
    """``(id, namespace)`` of each live memory whose pattern matches the file.

    The best one is first: confidence, then age (new before old), then id. A
    store without a pattern costs one look at an empty index and no file
    access. SQLite would choose idx_memory_live and read every live row, so the
    index is named; without that index the same query still works.
    """
    names = list(dict.fromkeys(name for name in namespaces if name))
    if not names:
        return []
    query = ("SELECT id, namespace, path_pattern FROM memory {}"
             "WHERE path_pattern != '' AND superseded_at IS NULL "
             f"AND namespace IN ({','.join('?' * len(names))}) "
             "ORDER BY confidence DESC, ingestion_ts DESC, id")
    try:
        rows = conn.execute(
            query.format("INDEXED BY idx_memory_path_pattern "), names).fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute(query.format(""), names).fetchall()
    if not rows:
        return []
    root = project_root(environ)
    path = relative_path(file_path, root) if root else None
    if path is None:
        return []
    return [(row[0], row[1]) for row in rows
            if matches(usable_pattern(row[2]), path)]
