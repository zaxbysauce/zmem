"""Issue #728: mine-history finds the current project's folder for every path.

Run: python tests/test_a12_project_folder_encoding.py
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import re
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "skills" / "memory" / "scripts"))
import history_mining as hm  # noqa: E402


def _claude_name(path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(Path(path).resolve()))


def _transcript(folder: Path, name: str, cwd=None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    record = {"type": "user", "message": {"role": "user", "content": "hello"}}
    if cwd is not None:
        record["cwd"] = str(cwd)
    path = folder / name
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return path


def _found(root: Path, project: Path) -> set:
    files, missing = hm.discover_transcripts(root, project_dir=str(project))
    assert not missing
    return {f.name for f, _ in files}


def test_non_alphanumeric_characters():
    for raw in ("/srv/u/my.app/web", "/srv/u/my_app/web",
                "/srv/u/my app/web"):
        candidates = hm.project_folder_candidates(raw)
        assert _claude_name(raw) in candidates, candidates
    if sys.platform.startswith("linux"):
        assert "-srv-u-my-app-web" in hm.project_folder_candidates(
            "/srv/u/my.app/web")
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp) / "my.app_one two"
        project.mkdir()
        root = Path(tmp) / "projects"
        _transcript(root / _claude_name(project), "s.jsonl", project)
        assert _found(root, project) == {"s.jsonl"}


def test_folder_names_written_out():
    """Names written by hand, not made with the rule under test."""
    for raw, expected in (
            ("/srv/u/web2", "-srv-u-web2"),
            ("/srv/u/my.app_one two/web", "-srv-u-my-app-one-two-web"),
            ("/srv/u/zmem/.claude/worktrees/x",
             "-srv-u-zmem--claude-worktrees-x"),
            ("E:\\Work\\my.app_x\\Web", "E--Work-my-app-x-Web"),
            ("/srv/u/caf\u00e9/web", "-srv-u-caf--web")):
        name = hm._claude_folder_name(raw)
        assert name == expected, (raw, name)


def test_plain_path():
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp) / "plain"
        project.mkdir()
        canonical = hm.encode_project_folder(str(project))
        assert canonical in hm.project_folder_candidates(str(project))
    if sys.platform.startswith("linux"):
        assert hm.project_folder_candidates("/srv/u/web") == ["-srv-u-web"]


def test_other_project_is_not_read():
    """a.b and a-b share one folder name; each sees only its own sessions."""
    with tempfile.TemporaryDirectory() as tmp:
        dotted = Path(tmp) / "a.b"
        dashed = Path(tmp) / "a-b"
        dotted.mkdir()
        dashed.mkdir()
        assert _claude_name(dotted) == _claude_name(dashed)
        root = Path(tmp) / "projects"
        folder = root / _claude_name(dotted)
        _transcript(folder, "dotted.jsonl", dotted)
        _transcript(folder, "dashed.jsonl", dashed)
        # A transcript that does not name its project is still read.
        _transcript(folder, "unnamed.jsonl")
        # So is one whose working directory is somewhere else altogether.
        _transcript(folder, "moved.jsonl", Path(tmp) / "elsewhere")
        common = {"unnamed.jsonl", "moved.jsonl"}
        assert _found(root, dotted) == common | {"dotted.jsonl"}
        assert _found(root, dashed) == common | {"dashed.jsonl"}


def test_cwd_recorded_through_a_link():
    """The recorded cwd may be a symlinked (or short) form of the project."""
    with tempfile.TemporaryDirectory() as tmp:
        real = Path(tmp) / "real"
        for name in ("a.b", "a-b"):
            (real / name).mkdir(parents=True)
        link = Path(tmp) / "link"
        try:
            link.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            raise unittest.SkipTest("no symlink right on this machine")
        root = Path(tmp) / "projects"
        folder = root / _claude_name(real / "a.b")
        _transcript(folder, "dotted.jsonl", link / "a.b")
        _transcript(folder, "dashed.jsonl", link / "a-b")
        assert _found(root, real / "a.b") == {"dotted.jsonl"}


def test_ownership_check_is_bounded():
    """One realpath per recorded cwd; files outside --days are not opened."""
    with tempfile.TemporaryDirectory() as tmp:
        project, other = Path(tmp) / "a.b", Path(tmp) / "a-b"
        project.mkdir()
        other.mkdir()
        root = Path(tmp) / "projects"
        folder = root / _claude_name(project)
        old = _transcript(folder, "old.jsonl", other)
        os.utime(old, (time.time() - 10 * 86400,) * 2)
        new = _transcript(folder, "new.jsonl", other)
        new.write_text(new.read_text(encoding="utf-8") * 50, encoding="utf-8")
        seen = []
        real = os.path.realpath
        check = hm._names_another_project
        opened = []

        def realpath(path, *args, **kwargs):
            seen.append(str(path))
            return real(path, *args, **kwargs)

        def names(path, *args):
            opened.append(path.name)
            return check(path, *args)

        with mock.patch.object(hm.os.path, "realpath", realpath), \
                mock.patch.object(hm, "_names_another_project", names):
            hm.discover_transcripts(root, project_dir=str(project), days=1)
        assert opened == ["new.jsonl"], opened
        assert seen.count(str(other)) == 1, seen.count(str(other))


if __name__ == "__main__":
    test_non_alphanumeric_characters()
    test_folder_names_written_out()
    test_plain_path()
    test_other_project_is_not_read()
    try:
        test_cwd_recorded_through_a_link()
    except unittest.SkipTest as exc:
        print("SKIPPED test_cwd_recorded_through_a_link: %s" % exc)
    test_ownership_check_is_bounded()
    print("ok: 6 tests")
