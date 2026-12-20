"""Find each release-please version's introducing commit on main."""

from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

from scripts.release_publish import GitHubClient, ReleaseError

MANAGED_MANIFEST = ".release-please-manifest.json"
BOOTSTRAP_VERSION = "0.165.0"
# A reviewed recovery PR may record an abandoned version and its exact
# first-parent commit here. The version remains consumed in managed history.
RETIRED_CANDIDATES: tuple[tuple[str, str], ...] = (
    # PR #596 shipped mismatched DeepSeek evidence. The publisher verifies
    # that exact commit, and v0.167.2 was never tagged or released.
    ("f35535a755cbef759c74e15c655666b2b54ac51d", "0.167.2"),
    # PR #688's candidate 5330fffc was merged but the Release publisher
    # refused it: the canary report it carries records the release-branch head
    # 56a4fede, which the squash merge left outside the candidate's ancestry.
    # v0.174.1 was never tagged or released; the version stays consumed.
    ("5330fffc641fb046db720da9341b90925319fa2c", "0.174.1"),
)
VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
SHA = re.compile(r"[0-9a-f]{40}")
MAX_METADATA_BYTES = 1024 * 1024


def git(*args: str) -> str:
    return subprocess.check_output(
        ["git", *args], encoding="utf-8", timeout=45
    ).strip()


def read_json_at(commit: str, path: str) -> dict:
    blob = f"{commit}:{path}"
    if int(git("cat-file", "-s", blob)) > MAX_METADATA_BYTES:
        raise ReleaseError(f"{path} exceeds the release metadata size limit")
    data = json.loads(git("show", blob))
    if not isinstance(data, dict):
        raise ReleaseError(f"{path} must contain a JSON object")
    return data


def version_at(commit: str, path: str, key: str) -> str:
    version = read_json_at(commit, path).get(key)
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ReleaseError(f"{path} at {commit} has an invalid {key!r} version")
    return version


def candidates(head: str = "HEAD") -> list[tuple[str, str]]:
    tip_version = version_at(head, MANAGED_MANIFEST, ".")
    if version_at(head, "release-manifest.json", "version") != tip_version:
        raise ReleaseError("managed version differs from the release manifest")
    changes = git(
        "log", "--first-parent", "--full-history", "--reverse",
        "--max-count=10001", "--format=%H", head, "--", MANAGED_MANIFEST,
    ).splitlines()
    if not changes or len(changes) > 10_000:
        raise ReleaseError("cannot establish the complete managed release history")
    if version_at(changes[0], MANAGED_MANIFEST, ".") != BOOTSTRAP_VERSION:
        raise ReleaseError("managed manifest has an unexpected bootstrap version")

    releases = []
    previous = BOOTSTRAP_VERSION
    for commit in changes[1:]:
        if not SHA.fullmatch(commit):
            raise ReleaseError("Git reported an invalid release commit SHA")
        version = version_at(commit, MANAGED_MANIFEST, ".")
        if version == previous:
            continue
        if tuple(map(int, version.split("."))) <= tuple(map(int, previous.split("."))):
            raise ReleaseError(f"managed version went backwards at {commit}")
        releases.append((commit, version))
        previous = version
    if previous != tip_version:
        raise ReleaseError("managed version does not agree with first-parent history")
    return releases


def verify_origin(client: GitHubClient, repo: str, bot_id: int, commit: str) -> None:
    matches = []
    for pr in client.pull_requests_for_commit(commit):
        base = pr.get("base") or {}
        if (
            pr.get("merge_commit_sha") == commit
            and pr.get("merged_at")
            and base.get("ref") == "main"
            and (base.get("repo") or {}).get("full_name", "").casefold()
            == repo.casefold()
        ):
            matches.append(pr)
    if len(matches) != 1 or (matches[0].get("user") or {}).get("id") != bot_id:
        raise ReleaseError(f"{commit} is not the merge of a release App pull request")


_PENDING_RELEASE_PRS = """query($owner:String!,$repo:String!,$after:String) {
  repository(owner:$owner,name:$repo) {
    pullRequests(baseRefName:"main",states:[MERGED],labels:["autorelease: pending"],
                 first:100,after:$after) {
      nodes { number }
      pageInfo { hasNextPage endCursor }
    }
  }
}"""


def reconcile_published_labels(client: GitHubClient, repo: str, bot_id: int) -> int:
    """Clear stale labels only after proving each exact release is published."""
    releases = active_candidates(candidates())
    versions = dict(releases)
    owner, name = repo.split("/", 1)
    numbers = set()
    seen_cursors = set()
    cursor = None
    for _ in range(20):
        result = client.request("/graphql", "POST", {
            "query": _PENDING_RELEASE_PRS,
            "variables": {"owner": owner, "repo": name, "after": cursor},
        })
        if (not isinstance(result, dict)
                or ("errors" in result and result["errors"] != [])):
            raise ReleaseError("Cannot query pending release pull requests")
        try:
            page = result["data"]["repository"]["pullRequests"]
            nodes = page["nodes"]
            page_info = page["pageInfo"]
            has_next = page_info["hasNextPage"]
            next_cursor = page_info["endCursor"]
        except (TypeError, KeyError) as exc:
            raise ReleaseError("Invalid pending release pull request listing") from exc
        if (not isinstance(nodes, list) or len(nodes) > 100
                or type(has_next) is not bool or not isinstance(page_info, dict)):
            raise ReleaseError("Invalid pending release pull request listing")
        for node in nodes:
            if not isinstance(node, dict):
                raise ReleaseError("Invalid pending release pull request")
            number = node.get("number")
            if type(number) is not int or number < 1 or number in numbers:
                raise ReleaseError("Invalid or duplicate pending release pull request")
            numbers.add(number)
        if not has_next:
            if next_cursor is not None and (not isinstance(next_cursor, str)
                                            or len(next_cursor) > 1024):
                raise ReleaseError("Invalid pending release cursor")
            break
        if (not isinstance(next_cursor, str) or not 1 <= len(next_cursor) <= 1024
                or next_cursor in seen_cursors):
            raise ReleaseError("Invalid or repeated pending release cursor")
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    else:
        raise ReleaseError("Pending release pull request listing exceeds the safety limit")

    # The just-merged PR can lag in the filtered listing. Query the newest
    # managed commit directly so it is reconciled in the same workflow run.
    if releases:
        for pr in client.pull_requests_for_commit(releases[-1][0]):
            if not isinstance(pr, dict):
                raise ReleaseError("Invalid release pull request association")
            number = pr.get("number")
            if type(number) is not int or number < 1:
                raise ReleaseError("Invalid release pull request number")
            numbers.add(number)

    label = "autorelease: pending"
    cleared = 0
    for number in sorted(numbers):
        pr = client.request(f"/repos/{repo}/pulls/{number}")
        if not isinstance(pr, dict) or pr.get("number") != number:
            raise ReleaseError("Invalid pending release pull request")
        commit = pr.get("merge_commit_sha")
        base = pr.get("base") or {}
        if (pr.get("state") != "closed" or not pr.get("merged_at")
                or (pr.get("user") or {}).get("id") != bot_id
                or base.get("ref") != "main"
                or (base.get("repo") or {}).get("full_name", "").casefold() != repo.casefold()
                or commit not in versions):
            continue
        labels = pr.get("labels")
        if (not isinstance(labels, list)
                or any(not isinstance(item, dict) or not isinstance(item.get("name"), str)
                       for item in labels)):
            raise ReleaseError("Invalid release pull request labels")
        if not any(item["name"] == label for item in labels):
            continue
        verify_origin(client, repo, bot_id, commit)
        blob = f"{commit}:release-manifest.json"
        if int(git("cat-file", "-s", blob)) > MAX_METADATA_BYTES:
            raise ReleaseError("Release manifest exceeds the asset size limit")
        manifest = subprocess.check_output(["git", "show", blob], timeout=45)
        with tempfile.TemporaryDirectory(prefix="zmem-release-label-") as temp:
            asset = Path(temp) / "release-manifest.json"
            asset.write_bytes(manifest)
            if not client.is_published(f"v{versions[commit]}", commit, asset):
                continue
        endpoint = f"/repos/{repo}/issues/{number}/labels/{quote(label, safe='')}"
        client.request(endpoint, "DELETE", missing_ok=True)
        checked = client.request(f"/repos/{repo}/pulls/{number}")
        if not isinstance(checked, dict) or checked.get("number") != number:
            raise ReleaseError("Invalid release pull request after label removal")
        labels = checked.get("labels")
        if (not isinstance(labels, list)
                or any(not isinstance(item, dict) or not isinstance(item.get("name"), str)
                       for item in labels)
                or any(item["name"] == label for item in labels)):
            raise ReleaseError("Release pending label removal was not confirmed")
        cleared += 1
    return cleared


def pending_candidates(client: GitHubClient, releases: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Skip only releases proved complete by fresh, bounded read-only evidence."""
    try:
        snapshot = client.published_snapshot()
    except ReleaseError:
        return releases
    pending = []
    for commit, version in releases:
        tag = f"v{version}"
        published_digest = client.published_manifest_digest(snapshot, tag, commit)
        if published_digest is None:
            pending.append((commit, version))
            continue
        blob = f"{commit}:release-manifest.json"
        try:
            if int(git("cat-file", "-s", blob)) > MAX_METADATA_BYTES:
                raise ReleaseError("release manifest exceeds the asset size limit")
            data = subprocess.check_output(["git", "show", blob], timeout=45)
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
        except (ReleaseError, ValueError, OSError, subprocess.SubprocessError):
            pending.append((commit, version))
            continue
        if published_digest != digest:
            pending.append((commit, version))
    return pending


def evidence_problems(version: str, head: str = "HEAD", *, ancestor_of: str | None = None,
                      repo_root: Path | None = None, working_tree: bool = False) -> list[str]:
    """Collect every release evidence mismatch for a working tree or commit."""
    evidence = "docs/host-gate-evidence/deepseek"
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd()
    problems = []

    def load(path: str) -> dict:
        if not working_tree:
            return read_json_at(head, path)
        try:
            value = json.loads((root / path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReleaseError(f"{path} is unreadable: {exc}") from exc
        if not isinstance(value, dict):
            raise ReleaseError(f"{path} must contain a JSON object")
        return value

    def git_at(*args: str) -> str:
        if repo_root is None:
            return git(*args)
        return subprocess.check_output(["git", *args], cwd=root, encoding="utf-8", timeout=45).strip()

    try:
        canary = load(f"{evidence}/canary-report.json")
        canary_loaded = True
    except (ReleaseError, OSError, ValueError, subprocess.SubprocessError) as exc:
        canary = {}
        canary_loaded = False
        problems.append(f"dsh canary report unavailable: {exc}")
    try:
        support = load(f"{evidence}/support-report.json")
        support_loaded = True
    except (ReleaseError, OSError, ValueError, subprocess.SubprocessError) as exc:
        support = {}
        support_loaded = False
        problems.append(f"dsh support report unavailable: {exc}")
    # A report that loaded but carries no zmem_version (e.g. an empty object)
    # is an invalid report, not an absent one: fail closed on the version
    # check in BOTH the committed-state and working-tree regimes.
    if canary_loaded and canary.get("zmem_version") != version:
        problems.append(f"dsh evidence must be regenerated for v{version} (canary report)")
    if support_loaded and support.get("zmem_version") != version:
        problems.append(f"dsh evidence must be regenerated for v{version} (support report)")
    recorded = canary.get("git_sha")
    if not isinstance(recorded, str) or not re.fullmatch(r"[0-9a-f]{7,40}", recorded):
        problems.append("dsh canary report has no valid Git SHA")
    else:
        try:
            commit = git_at("rev-parse", "--verify", f"{recorded}^{{commit}}")
        except (subprocess.CalledProcessError, OSError, subprocess.SubprocessError) as exc:
            problems.append(f"dsh canary Git SHA does not resolve: {exc}")
        else:
            try:
                git_at("merge-base", "--is-ancestor", commit, ancestor_of or ("HEAD" if working_tree else head))
            except subprocess.CalledProcessError as exc:
                if exc.returncode == 1:
                    problems.append("dsh canary commit is not an ancestor of the release base")
                else:
                    problems.append(f"cannot verify dsh canary ancestry: {exc}")
            except (OSError, subprocess.SubprocessError) as exc:
                problems.append(f"cannot verify dsh canary ancestry: {exc}")
    notes = support.get("notes")
    if working_tree and (not isinstance(notes, str) or not notes.strip()):
        problems.append("dsh support report has no release notes/provenance segment")
    elif isinstance(notes, str) and notes.strip():
        current = None
        if repo_root is not None and working_tree:
            try:
                manifest = json.loads((root / "release-manifest.json").read_text(encoding="utf-8"))
                current = manifest.get("version") if isinstance(manifest, dict) else None
            except (OSError, ValueError):
                current = None
        if current is None:
            current = version
        segments = notes.split(" | ")
        labeled = [part for part in segments
                   if re.match(r"\s*" + re.escape(str(current)) + r"\b", part)]
        mentioning = [part for part in segments
                      if re.search(r"\b" + re.escape(str(current)) + r"\b", part)
                      and re.search(r"(?<![0-9a-fA-F])[0-9a-fA-F]{40}(?![0-9a-fA-F])", part)]
        if not labeled and not mentioning:
            problems.append(f"dsh support notes have no provenance segment for v{current}")
    return problems


def verify_evidence(version: str, head: str = "HEAD", *, ancestor_of: str | None = None) -> None:
    problems = evidence_problems(version, head, ancestor_of=ancestor_of)
    if problems:
        raise ReleaseError(problems[0])


def refresh_commit_problems(commits: list[dict], bot_id: int) -> list[str]:
    """List prepared commits that are not provably authored by the release App."""
    problems = []
    for commit in commits:
        sha = commit.get("sha") if isinstance(commit, dict) else None
        author = commit.get("author") if isinstance(commit, dict) else None
        login = author.get("login") if isinstance(author, dict) else None
        author_id = author.get("id") if isinstance(author, dict) else None
        author_type = author.get("type") if isinstance(author, dict) else None
        if (not isinstance(sha, str) or not SHA.fullmatch(sha)
                or not isinstance(login, str) or not login.strip()
                or type(author_id) is not int or author_id < 1
                or not isinstance(author_type, str) or not author_type):
            problems.append(f"unresolvable commit author identity: {sha if isinstance(sha, str) else 'unknown SHA'}")
            continue
        if author_id != bot_id or author_type != "Bot":
            problems.append(f"prepared non-bot commit: {sha}")
            continue
        # The App creates commits signed by GitHub's web-flow account.
        # An author account resolved from Git metadata is insufficient.
        committer = commit.get("committer")
        metadata = commit.get("commit")
        verification = metadata.get("verification") if isinstance(metadata, dict) else None
        if (not isinstance(committer, dict) or committer.get("id") != 19864447
                or committer.get("login") != "web-flow"
                or not isinstance(verification, dict) or verification.get("verified") is not True):
            problems.append(f"unverified release App commit: {sha}")
    return problems


def check_refresh_safety(branch: str) -> int:
    raw_id = os.environ.get("ZMEM_RELEASE_APP_BOT_ID", "")
    if not re.fullmatch(r"[1-9][0-9]{0,19}", raw_id):
        raise ReleaseError("set ZMEM_RELEASE_APP_BOT_ID to the numeric release App user ID")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    client = GitHubClient(repo, os.environ.get("GH_TOKEN", ""))
    owner = repo.split("/", 1)[0]
    head = quote(f"{owner}:{branch}", safe="")
    pulls = client.request(f"/repos/{repo}/pulls?state=open&base=main&head={head}&per_page=100")
    if not isinstance(pulls, list) or len(pulls) >= 100:
        raise ReleaseError("cannot resolve the complete pending release pull request listing")
    matching = [pr for pr in pulls if isinstance(pr, dict)
                and (pr.get("head") or {}).get("ref") == branch
                and ((pr.get("head") or {}).get("repo") or {}).get("full_name", "").casefold()
                == repo.casefold()
                and (pr.get("base") or {}).get("ref") == "main"]
    if len(matching) > 1:
        raise ReleaseError("multiple pending release pull requests resolve to the same branch")
    if not matching:
        return 0
    if (matching[0].get("user") or {}).get("id") != int(raw_id):
        raise ReleaseError("pending release pull request is not owned by the release App")
    number = matching[0].get("number")
    if type(number) is not int or number < 1:
        raise ReleaseError("pending release pull request has no resolvable number")
    commits = client.request(f"/repos/{repo}/pulls/{number}/commits?per_page=100")
    # A full first page may hide a prepared non-bot commit on a later page;
    # without a verified complete inventory the guard must fail closed.
    if not isinstance(commits, list) or len(commits) >= 100:
        raise ReleaseError("cannot resolve pending release pull request commits")
    problems = refresh_commit_problems(commits, int(raw_id))
    if problems:
        print("release candidates: refresh refused; set the repository Actions variable ZMEM_RELEASE_PREP_PAUSED to true before preparing a release", file=sys.stderr)
        for problem in problems:
            print(f"release candidates: {problem}", file=sys.stderr)
        return 1
    return 0


def active_candidates(releases: list[tuple[str, str]]) -> list[tuple[str, str]]:
    retired = set(RETIRED_CANDIDATES)
    if len(retired) != len(RETIRED_CANDIDATES) or retired.difference(releases):
        raise ReleaseError("retired releases must match unique first-parent candidates")
    for commit, version in RETIRED_CANDIDATES:
        print(f"release candidates: skipping retired v{version} at {commit}", file=sys.stderr)
    return [release for release in releases if release not in retired]


def main() -> int:
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--reconcile-labels":
            expected_head = sys.argv[2]
            if not SHA.fullmatch(expected_head) or git("rev-parse", "HEAD") != expected_head:
                raise ReleaseError("expected the verified publisher checkout SHA")
            raw_id = os.environ.get("RELEASE_APP_BOT_ID", "")
            if not re.fullmatch(r"[1-9][0-9]{0,19}", raw_id):
                raise ReleaseError("set RELEASE_APP_BOT_ID to the release App user ID (from ZMEM_RELEASE_APP_BOT_ID in GitHub Actions)")
            repo = os.environ["GITHUB_REPOSITORY"]
            client = GitHubClient(repo, os.environ["GH_TOKEN"])
            count = reconcile_published_labels(client, repo, int(raw_id))
            print(f"release candidates: cleared {count} published pending labels")
            return 0
        if len(sys.argv) == 4 and sys.argv[1] == "--verify-evidence":
            if not SHA.fullmatch(sys.argv[3]):
                raise ReleaseError("expected a full release commit SHA")
            verify_evidence(sys.argv[2], sys.argv[3])
            return 0
        if len(sys.argv) == 3 and sys.argv[1] == "--verify-pr-evidence":
            base = sys.argv[2]
            if not SHA.fullmatch(base):
                raise ReleaseError("expected the full pull request base SHA")
            version = version_at("HEAD", MANAGED_MANIFEST, ".")
            problems = evidence_problems(version, ancestor_of=base)
            if problems:
                for problem in problems:
                    print(f"release candidates: {problem}", file=sys.stderr)
                return 1
            return 0
        if len(sys.argv) == 3 and sys.argv[1] == "--check-refresh-safety":
            return check_refresh_safety(sys.argv[2])
        if len(sys.argv) != 1:
            raise ReleaseError(
                "usage: release_candidates [--verify-evidence VERSION SHA | --verify-pr-evidence BASE | --check-refresh-safety BRANCH | --reconcile-labels SHA]"
            )
        releases = active_candidates(candidates())
        if not releases:
            return 0
        raw_id = os.environ.get("RELEASE_APP_BOT_ID", "")
        if not re.fullmatch(r"[1-9][0-9]{0,19}", raw_id):
            raise ReleaseError("set RELEASE_APP_BOT_ID to the release App user ID (from ZMEM_RELEASE_APP_BOT_ID in GitHub Actions)")
        repo = os.environ["GITHUB_REPOSITORY"]
        client = GitHubClient(repo, os.environ["GH_TOKEN"])
        releases = pending_candidates(client, releases)
        for commit, _ in releases:
            verify_origin(client, repo, int(raw_id), commit)
        for commit, version in releases:
            print(f"{commit} {version}")
        return 0
    except (ReleaseError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"release candidates: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
