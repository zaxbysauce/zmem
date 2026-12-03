"""Keep release automation controls static and reserve release versions for the App PR."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PENDING_LABEL = "autorelease: pending"
MANAGED_MANIFEST = ".release-please-manifest.json"
APP_MANAGED_FILES = {MANAGED_MANIFEST}
JSON_VERSION_PATHS = {
    ".agents/plugins/marketplace.json": (("plugins", 0, "version"),),
    ".claude-plugin/marketplace.json": (("plugins", 0, "version"),),
    "marketplace.json": (("plugins", 0, "version"),),
    ".claude-plugin/plugin.json": (("version",),),
    ".codex-plugin/plugin.json": (("version",),),
    ".zcode-plugin/plugin.json": (("version",),),
    "deepseek-plugin/plugin.json": (("version",),),
    "deepseek-plugin/package.json": (("version",),),
    "opencode-plugin/package.json": (("version",),),
    "release-manifest.json": (("version",),),
    "deepseek-plugin/package-lock.json": (("version",), ("packages", "", "version")),
    "opencode-plugin/package-lock.json": (("version",), ("packages", "", "version")),
}
YAML_VERSION_PATHS = {"hermes-plugin/plugin.yaml"}
RELEASE_HEADING_RE = re.compile(
    r"^##[ \t]+(?P<bracket>\[)?"
    r"(?P<version>[0-9]+\.[0-9]+\.[0-9]+"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)"
    r"(?(bracket)\]|(?=[ \t\r]|$))",
    re.MULTILINE,
)


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=ROOT, encoding="utf-8", capture_output=True,
        check=False, timeout=45,
    )


def _json_version_values(text: str, paths: tuple[tuple[object, ...], ...]) -> tuple[object, ...]:
    value = json.loads(text)
    output: list[object] = []
    for path in paths:
        current: object = value
        for key in path:
            if isinstance(current, dict):
                current = current[key]
            elif isinstance(current, list) and isinstance(key, int):
                current = current[key]
            else:
                raise ValueError(f"missing JSON version path {path!r}")
        if not isinstance(current, str):
            raise ValueError(f"version at {path!r} must be a string")
        output.append(current)
    return tuple(output)


def _yaml_version(text: str) -> str:
    key_pattern = re.compile(r"(?m)^(?:version|'version'|\"version\")[ \t]*:")
    keys = list(key_pattern.finditer(text))
    if len(keys) != 1:
        raise ValueError("expected exactly one top-level YAML version")
    value_pattern = re.compile(
        r"(?m)[ \t]*(?:'([^'\r\n]+)'|\"([^\"\r\n]+)\"|([^#'\" \t\r\n][^ \t\r\n]*))"
        r"(?:[ \t]+#[^\r\n]*)?[ \t]*\r?$"
    )
    match = value_pattern.match(text, keys[0].end())
    if not match:
        raise ValueError("invalid top-level YAML version")
    return next(value for value in match.groups() if value is not None)


def _release_app_authorized(author_id: str, app_bot_id: str, labels: list[str]) -> bool:
    return (
        bool(app_bot_id)
        and author_id == app_bot_id
        and labels.count(PENDING_LABEL) == 1
    )


def _is_unchanged_bootstrap(base: str) -> bool:
    tracked = _git("ls-tree", "--name-only", base, "--", MANAGED_MANIFEST)
    if tracked.returncode or tracked.stdout.strip():
        return False
    release = _git("show", f"{base}:release-manifest.json")
    if release.returncode:
        return False
    try:
        current = json.loads((ROOT / MANAGED_MANIFEST).read_text(encoding="utf-8"))
        version = json.loads(release.stdout)["version"]
        return isinstance(version, str) and current == {".": version}
    except (OSError, ValueError, KeyError, TypeError):
        return False


def check(base: str, author_id: str, app_bot_id: str, labels: list[str]) -> int:
    merge_base = _git("merge-base", base, "HEAD")
    if merge_base.returncode:
        print(f"[release-pr-guard] FAIL: cannot resolve base {base}", file=sys.stderr)
        return 2
    changed = _git("diff", "--name-only", "--no-renames", f"{merge_base.stdout.strip()}...HEAD")
    if changed.returncode:
        print("[release-pr-guard] FAIL: cannot enumerate pull request changes", file=sys.stderr)
        return 2

    paths = {line.replace("\\", "/") for line in changed.stdout.splitlines() if line}
    release_app = _release_app_authorized(author_id, app_bot_id, labels)
    managed_changes = paths & APP_MANAGED_FILES
    if MANAGED_MANIFEST in managed_changes and _is_unchanged_bootstrap(merge_base.stdout.strip()):
        managed_changes.remove(MANAGED_MANIFEST)
    if "CHANGELOG.md" in paths:
        old = _git("show", f"{merge_base.stdout.strip()}:CHANGELOG.md")
        if old.returncode:
            managed_changes.add("CHANGELOG.md")
        else:
            try:
                new = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
            except (OSError, ValueError) as exc:
                print(f"[release-pr-guard] FAIL: cannot inspect CHANGELOG.md: {exc}", file=sys.stderr)
                return 2
            old_versions = [match["version"] for match in RELEASE_HEADING_RE.finditer(old.stdout)]
            new_versions = [match["version"] for match in RELEASE_HEADING_RE.finditer(new)]
            if old_versions != new_versions:
                managed_changes.add("CHANGELOG.md")

    version_field_changes: set[str] = set()
    for rel in sorted(paths & (set(JSON_VERSION_PATHS) | YAML_VERSION_PATHS)):
        old = _git("show", f"{merge_base.stdout.strip()}:{rel}")
        new_path = ROOT / rel
        try:
            if old.returncode:
                version_field_changes.add(rel)
                continue
            if rel in JSON_VERSION_PATHS:
                old_versions = _json_version_values(old.stdout, JSON_VERSION_PATHS[rel])
                new_versions = _json_version_values(
                    new_path.read_text(encoding="utf-8"), JSON_VERSION_PATHS[rel]
                )
            else:
                old_versions = (_yaml_version(old.stdout),)
                new_versions = (_yaml_version(new_path.read_text(encoding="utf-8")),)
        except (OSError, json.JSONDecodeError, KeyError, IndexError, TypeError, ValueError) as exc:
            print(f"[release-pr-guard] FAIL: cannot inspect managed version fields in {rel}: {exc}", file=sys.stderr)
            return 2
        if old_versions != new_versions:
            version_field_changes.add(rel)

    unauthorized = sorted(
        (managed_changes | version_field_changes) if not release_app else ()
    )
    if unauthorized:
        print(
            "[release-pr-guard] FAIL: managed version fields require a PR authored by the configured "
            f"release App with the exact {PENDING_LABEL!r} label: "
            + ", ".join(unauthorized),
            file=sys.stderr,
        )
        return 1

    print("[release-pr-guard] OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="Pull request base commit SHA")
    parser.add_argument("--author-id", required=True, help="Immutable numeric pull request author ID")
    parser.add_argument("--app-bot-id", default="", help="Configured immutable release App bot user ID")
    parser.add_argument("--labels-json", required=True, help="JSON array of current pull request label names")
    args = parser.parse_args()
    try:
        labels = json.loads(args.labels_json)
        if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
            raise ValueError("labels must be an array of strings")
    except (json.JSONDecodeError, ValueError) as exc:
        parser.error(f"invalid --labels-json: {exc}")
    if not args.author_id.isdecimal() or (args.app_bot_id and not args.app_bot_id.isdecimal()):
        parser.error("author and configured App bot IDs must be numeric")
    return check(args.base, args.author_id, args.app_bot_id, labels)


if __name__ == "__main__":
    raise SystemExit(main())
