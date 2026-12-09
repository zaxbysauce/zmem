#!/usr/bin/env python3
"""Publish one immutable release through the GitHub API.

Only a new tag ref is created; existing refs and assets are never replaced.
New releases remain drafts until their asset and tag have been verified. An
existing published release can be repaired only by uploading its missing
manifest asset for the exact tag and target; it is never draft-gated again.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_RESPONSE = 4 * 1024 * 1024
MAX_ASSET = 16 * 1024 * 1024
TIMEOUT = 30
SHA = re.compile(r"^[0-9a-f]{40}$")
TAG = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")


class ReleaseError(RuntimeError):
    """The release cannot safely be published or verified."""


class GitHubAPIError(ReleaseError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def _bytes(path, limit):
    try:
        with open(path, "rb") as stream:
            data = stream.read(limit + 1)
    except OSError as exc:
        raise ReleaseError(f"Cannot read {path}: {exc}") from exc
    if len(data) > limit:
        raise ReleaseError(f"File exceeds {limit} bytes: {path}")
    return data


def _asset_digest(path):
    return "sha256:" + hashlib.sha256(_bytes(path, MAX_ASSET)).hexdigest()


def _matching_asset(release, path):
    assets = release.get("assets")
    if not isinstance(assets, list) or any(not isinstance(a, dict) for a in assets):
        raise ReleaseError("Release asset list is missing or invalid")
    matches = [a for a in assets if a.get("name") == Path(path).name]
    if len(matches) > 1:
        raise ReleaseError("Multiple assets have the requested name")
    if not matches:
        return False
    if "state" in matches[0] and matches[0]["state"] != "uploaded":
        raise ReleaseError("Existing release asset is not uploaded; operator recovery is required")
    if matches[0].get("digest") != _asset_digest(path):
        raise ReleaseError("Existing release asset digest differs or is unavailable")
    return True


def _validate_draft_metadata(release, title, notes_path):
    try:
        intended_notes = _bytes(notes_path, MAX_RESPONSE).decode("utf-8")
    except UnicodeError as exc:
        raise ReleaseError("Release notes are not UTF-8") from exc
    if release.get("name") != title or release.get("body") != intended_notes:
        raise ReleaseError("Existing release draft title or body differs from the intended release")


def publish_release(client, tag, target, title, notes_path, asset_path):
    """Reserve a tag and publish or safely resume its release."""
    if not TAG.fullmatch(tag) or not SHA.fullmatch(target):
        raise ReleaseError("Expected a vX.Y.Z tag and a full lowercase commit SHA")
    _asset_digest(asset_path)
    _bytes(notes_path, MAX_RESPONSE)
    if hasattr(client, "bind_target"):
        client.bind_target(target)
    current = client.resolve_tag(tag)
    if current is None:
        client.create_tag(tag, target)
        current = client.resolve_tag(tag)
    if current != target:
        raise ReleaseError(f"Tag {tag} does not resolve to {target}")
    release = client.get_release(tag)
    if release is None:
        client.create_release(tag, title, notes_path, asset_path)
        client.upload_asset(tag, asset_path)
    else:
        if release.get("draft") is True:
            _validate_draft_metadata(release, title, notes_path)
        if not _matching_asset(release, asset_path):
            client.upload_asset(tag, asset_path)
    # Finalization rechecks the remote digest, draft metadata, and tag before
    # promoting.
    client.finalize(tag, title, notes_path, asset_path)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHubClient:
    """Bounded GitHub REST client; only fixed GitHub API hosts are contacted."""

    def __init__(self, repo, token):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo or "") or not token:
            raise ReleaseError("A valid GitHub repository and token are required")
        self.repo = repo
        self.token = token
        self.target = None
        self._created_draft = None
        self.opener = build_opener(_NoRedirect())

    def bind_target(self, target):
        self.target = target
        self._created_draft = None

    def request(self, relative_path, method="GET", payload=None, *, missing_ok=False, upload=False, content_type=None):
        if not isinstance(relative_path, str) or not relative_path.startswith("/") or relative_path.startswith("//"):
            raise ReleaseError("Invalid GitHub API path")
        base = "https://uploads.github.com" if upload else "https://api.github.com"
        headers = {"Accept": "application/vnd.github+json", "Authorization": "Bearer " + self.token,
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "zmem-release-publisher"}
        if payload is not None and not isinstance(payload, bytes):
            payload = json.dumps(payload).encode("utf-8")
            content_type = "application/json"
        if content_type:
            headers["Content-Type"] = content_type
        req = Request(base + relative_path, data=payload, headers=headers, method=method)
        for attempt in range(2):
            try:
                with self.opener.open(req, timeout=TIMEOUT) as response:
                    data = response.read(MAX_RESPONSE + 1)
                break
            except HTTPError as exc:
                if exc.code == 404 and missing_ok:
                    return None
                retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
                delay = None
                if re.fullmatch(r"[0-9]", retry_after):
                    delay = max(1, int(retry_after))
                elif not retry_after and exc.code in (500, 502, 503, 504):
                    delay = 1
                if attempt == 0 and method == "GET" and delay is not None and exc.code in (429, 500, 502, 503, 504):
                    time.sleep(delay)
                    continue
                raise GitHubAPIError(
                    f"GitHub API {method} {relative_path.split('?')[0]} failed (HTTP {exc.code})",
                    exc.code,
                ) from exc
            except (URLError, OSError, TimeoutError) as exc:
                raise ReleaseError(f"GitHub API {method} failed due to a network error") from exc
        if len(data) > MAX_RESPONSE:
            raise ReleaseError("GitHub API response exceeded size limit")
        if not data:
            return None
        try:
            return json.loads(data)
        except (ValueError, UnicodeError) as exc:
            raise ReleaseError("Invalid JSON in GitHub API response") from exc

    def pull_requests_for_commit(self, sha):
        if not SHA.fullmatch(sha):
            raise ReleaseError("Invalid commit SHA")
        result = self.request(f"/repos/{self.repo}/commits/{sha}/pulls?per_page=100")
        if not isinstance(result, list) or len(result) == 100:
            raise ReleaseError("Commit PR association response is invalid or truncated")
        return result

    def published_snapshot(self):
        """Collect bounded release and tag evidence for the read-only fast path.

        Annotated tags, ambiguous entries and missing evidence are left for the
        ordinary per-candidate verification; this snapshot never authorizes a
        write.
        """
        releases = {}
        ambiguous = set()
        for page in range(1, 21):
            result = self.request(f"/repos/{self.repo}/releases?per_page=100&page={page}")
            if not isinstance(result, list) or any(not isinstance(r, dict) for r in result):
                raise ReleaseError("Invalid release listing")
            for release in result:
                tag = release.get("tag_name")
                if not isinstance(tag, str):
                    continue
                if tag in releases:
                    ambiguous.add(tag)
                releases[tag] = release
            if len(result) < 100:
                break
        else:
            raise ReleaseError("Release listing exceeds the safety limit")
        # GitHub's matching-refs endpoint has no page parameter. If the
        # bounded snapshot cannot prove a tag, verify it individually.
        refs = self.request(f"/repos/{self.repo}/git/matching-refs/tags/v")
        if not isinstance(refs, list):
            raise ReleaseError("Invalid tag listing")
        tags = {}
        for ref in refs:
            if not isinstance(ref, dict) or not isinstance(ref.get("ref"), str):
                raise ReleaseError("Invalid tag listing")
            name = ref["ref"]
            if not name.startswith("refs/tags/"):
                raise ReleaseError("Invalid tag listing")
            tag = name[len("refs/tags/"):]
            if tag in tags:
                ambiguous.add(tag)
            tags[tag] = ref.get("object")
        return releases, tags, ambiguous

    @staticmethod
    def published_manifest_digest(snapshot, tag, target):
        releases, tags, ambiguous = snapshot
        release, obj = releases.get(tag), tags.get(tag)
        if tag in ambiguous or not isinstance(release, dict) or not isinstance(obj, dict):
            return None
        if obj.get("type") != "commit" or obj.get("sha") != target or release.get("draft") is not False:
            return None
        assets = release.get("assets")
        if not isinstance(assets, list) or len(assets) >= 100 or any(not isinstance(a, dict) for a in assets):
            return None
        matches = [a for a in assets if a.get("name") == "release-manifest.json"]
        if len(matches) != 1 or matches[0].get("state") != "uploaded":
            return None
        digest = matches[0].get("digest")
        return digest if isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest) else None

    def resolve_tag(self, tag):
        obj = self.request(f"/repos/{self.repo}/git/ref/tags/{quote(tag, safe='')}", missing_ok=True)
        if obj is None:
            return None
        try:
            obj = obj["object"]
            for _ in range(8):
                kind, sha = obj["type"], obj["sha"]
                if not SHA.fullmatch(sha):
                    raise ValueError("invalid SHA")
                if kind == "commit":
                    return sha
                if kind != "tag":
                    break
                obj = self.request(f"/repos/{self.repo}/git/tags/{sha}")["object"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ReleaseError("Invalid tag object response") from exc
        raise ReleaseError("Tag does not resolve to a commit")

    def _check_target(self, tag):
        if not self.target or self.resolve_tag(tag) != self.target:
            raise ReleaseError("Tag changed or disappeared during publication")

    def create_tag(self, tag, target):
        try:
            self.request(f"/repos/{self.repo}/git/refs", "POST", {"ref": f"refs/tags/{tag}", "sha": target})
        except GitHubAPIError as exc:
            # Concurrent reservation may have won. Only a fresh, exact ref
            # permits progress; all other 422s and all other failures refuse.
            if exc.status != 422 or self.resolve_tag(tag) != target:
                raise

    def get_release(self, tag):
        if self._created_draft is not None and self._created_draft["tag_name"] == tag:
            created = self._created_draft
            release_id = created["id"]
            # A new draft may lag in repository-wide listings. Its creation
            # response supplies the numeric identity for upload and promotion.
            endpoint = f"/repos/{self.repo}/releases/{release_id}"
            for attempt in range(3):
                release = self.request(endpoint, missing_ok=True)
                if release is not None:
                    break
                if attempt < 2:
                    time.sleep(1)
            if release is None:
                raise ReleaseError("Could not verify created release by ID")
            if (not isinstance(release, dict)
                    or type(release.get("id")) is not int
                    or release["id"] != release_id
                    or release.get("tag_name") != tag
                    or type(release.get("draft")) is not bool):
                raise ReleaseError("Created release identity changed during publication")
            if not release["draft"]:
                raise ReleaseError("Created release is no longer a draft")
            if any(release.get(key) != created[key] for key in ("name", "body")):
                raise ReleaseError("Created release draft metadata changed during publication")
            return self._with_assets(release)
        published = self.get_published_release(tag)
        if published is not None:
            return published
        # The by-tag endpoint returns published releases only. Listing with a
        # write token includes drafts, allowing recovery after an interruption.
        matches = []
        for page in range(1, 21):
            result = self.request(f"/repos/{self.repo}/releases?per_page=100&page={page}")
            if not isinstance(result, list) or any(not isinstance(r, dict) for r in result):
                raise ReleaseError("Invalid release listing")
            matches.extend(r for r in result if r.get("tag_name") == tag)
            if len(result) < 100:
                break
        else:
            raise ReleaseError("Release listing exceeds the safety limit")
        if len(matches) > 1:
            raise ReleaseError("Multiple releases use the requested tag")
        if not matches:
            return None
        return self._with_assets(matches[0])

    def get_published_release(self, tag):
        release = self.request(
            f"/repos/{self.repo}/releases/tags/{quote(tag, safe='')}",
            missing_ok=True,
        )
        if release is None:
            return None
        if not isinstance(release, dict) or release.get("tag_name") != tag or release.get("draft") is not False:
            raise ReleaseError("Invalid published release response")
        return self._with_assets(release)

    def _with_assets(self, release):
        release_id = release.get("id")
        if not isinstance(release_id, int) or isinstance(release_id, bool) or release_id < 1:
            raise ReleaseError("Invalid release ID")
        assets = self.request(f"/repos/{self.repo}/releases/{release_id}/assets?per_page=100")
        if not isinstance(assets, list) or len(assets) >= 100:
            raise ReleaseError("Release asset listing is invalid or truncated")
        release["assets"] = assets
        return release

    def is_published(self, tag, target, asset_path):
        if not TAG.fullmatch(tag) or not SHA.fullmatch(target):
            raise ReleaseError("Expected a vX.Y.Z tag and a full lowercase commit SHA")
        current = self.resolve_tag(tag)
        if current is None:
            return False
        if current != target:
            raise ReleaseError(f"Tag {tag} does not resolve to {target}")
        release = self.get_published_release(tag)
        return release is not None and self._uploaded_asset(release, asset_path)

    @staticmethod
    def _uploaded_asset(release, asset_path):
        if not _matching_asset(release, asset_path):
            return False
        asset = next(a for a in release["assets"] if a.get("name") == Path(asset_path).name)
        if asset.get("state") != "uploaded":
            raise ReleaseError("Release asset is not in the uploaded state")
        return True

    def create_release(self, tag, title, notes_path, asset_path):
        self._check_target(tag)
        try:
            notes = _bytes(notes_path, MAX_RESPONSE).decode("utf-8")
        except UnicodeError as exc:
            raise ReleaseError("Release notes are not UTF-8") from exc
        intended = {
            "tag_name": tag,
            "target_commitish": self.target,
            "name": title,
            "body": notes,
            "draft": True,
        }
        release = self.request(f"/repos/{self.repo}/releases", "POST", intended)
        # GitHub can return the default branch as target_commitish for an
        # existing tag. _check_target verifies the actual tag reference.
        if (not isinstance(release, dict)
                or type(release.get("id")) is not int
                or release["id"] < 1
                or release.get("draft") is not True
                or any(release.get(key) != intended[key] for key in ("tag_name", "name", "body"))):
            raise ReleaseError("GitHub did not confirm the intended release draft")
        self._created_draft = {"id": release["id"], **intended}

    def upload_asset(self, tag, asset_path):
        self._check_target(tag)
        release = self.get_release(tag)
        if release is None:
            raise ReleaseError("Release disappeared before asset upload")
        if self._uploaded_asset(release, asset_path):
            return
        release_id = release.get("id")
        if not isinstance(release_id, int) or isinstance(release_id, bool) or release_id < 1:
            raise ReleaseError("Invalid release ID")
        name = quote(Path(asset_path).name, safe="")
        self.request(f"/repos/{self.repo}/releases/{release_id}/assets?name={name}", "POST", _bytes(asset_path, MAX_ASSET), upload=True, content_type="application/octet-stream")

    def finalize(self, tag, title, notes_path, asset_path):
        release = self.get_release(tag)
        if release is None or not self._uploaded_asset(release, asset_path):
            raise ReleaseError("Uploaded asset is missing")
        self._check_target(tag)
        if release.get("draft") is True:
            _validate_draft_metadata(release, title, notes_path)
            release_id = release.get("id")
            if not isinstance(release_id, int) or isinstance(release_id, bool) or release_id < 1:
                raise ReleaseError("Invalid release ID")
            published = self.request(
                f"/repos/{self.repo}/releases/{release_id}",
                "PATCH",
                {"draft": False, "target_commitish": self.target},
            )
            if (
                not isinstance(published, dict)
                or published.get("id") != release_id
                or published.get("tag_name") != tag
                or published.get("draft") is not False
            ):
                raise ReleaseError("GitHub did not confirm promotion of the release draft")
            self._check_target(tag)
        elif release.get("draft") is not False:
            raise ReleaseError("Release draft state is unavailable")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("tag", "target", "asset"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--verify-published", action="store_true")
    parser.add_argument("--title")
    parser.add_argument("--notes")
    args = parser.parse_args()
    if not args.verify_published and (not args.title or not args.notes):
        parser.error("publishing requires --title and --notes")
    try:
        client = GitHubClient(os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
        if args.verify_published:
            return 0 if client.is_published(args.tag, args.target, args.asset) else 3
        publish_release(client, args.tag, args.target, args.title, args.notes, args.asset)
    except ReleaseError as exc:
        print(f"Release refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
