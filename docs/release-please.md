# Preparing a managed release

Release Please maintains a single pending release pull request from `main`.
The proposal job uses the repository's Release App to open or update that pull
request, and runs only after the `Release` publisher successfully reconciles
`main`. The publisher owns tags and GitHub release assets. A normal merge does
not create a release candidate, though a run on that merge can reconcile a
previously pending candidate. If reconciliation needs recovery, audited exact
retirement remains an independent publisher recovery path; proposal generation
does not replace or gate it.

## Configure the release App

Complete the App setup to enable release proposals. With both App ID variables
absent, the proposal workflow stays dormant. Configure only one ID and the
workflow fails closed; whenever either ID is configured, all three App
credentials are required. The separate `ZMEM_RELEASE_PREP_PAUSED` Actions
variable pauses proposal updates temporarily without changing App credential
validation or publication. Without a configured App, proposals stay dormant
and new releases must be prepared through the documented manual recovery path.
During migration, close or retarget open legacy release PRs. If a legacy release
ships before the migration merges, refresh its bootstrap version from that
published tag and revalidate the migration PR.

Install the dedicated GitHub App on this repository with Contents and Pull
requests write permissions. Add the App's client ID as
`ZMEM_RELEASE_APP_CLIENT_ID` and its numeric GitHub bot user ID as
`ZMEM_RELEASE_APP_BOT_ID` in repository Actions variables. Set
`ZMEM_RELEASE_APP_PRIVATE_KEY` as a repository Actions secret. The proposal job
stays dormant while both IDs are absent and fails closed when only one is
configured. When either ID is set, all three settings are required. Use the
same App identity for future releases so the publisher can verify past merges
while reconciling `main`.

The CI exemption requires the exact `autorelease: pending` label and the
configured App bot as PR author. GitHub reruns CI on label changes, including
when the App adds the label just after opening the PR.
App provenance identifies the PR. Maintainers can push preparation commits
to its branch, so require review of the final revision and restrict branch
write access to trusted release maintainers. Prepare releases through this
App PR even when a legacy PR still carries the `release` label.

## Prepare the release PR

Release Please can refresh the open PR as new commits arrive on `main`. That
can replace prepared fixture, changelog, or manifest bytes. Before preparing a
release, set the repository Actions variable `ZMEM_RELEASE_PREP_PAUSED` to
`true` and let any in-flight proposal run finish. Leave it paused through
merge. Publication continues during preparation. After publication succeeds,
remove the variable and dispatch the `Release` workflow on `main` to resume
proposal updates.

1. Preserve the changelog preamble. Move curated notes for this cut into the
   generated release section and retain the remaining notes under
   `[Unreleased]` above the released sections.
2. Regenerate the five-lane fixtures with
   `python tests/fixtures/decisions/generate_five_lanes.py`.
3. Regenerate the dsh canary and support reports for this version with the
   existing native evidence process. Use an isolated working tree based on a
   current main commit with the proposed runtime bytes applied. Record that
   base and the actual tested working-tree state, including any version
   difference between the base commit and the tested bytes. The recorded
   `git_sha` must be reachable from the PR's main base commit. CI checks this
   before merge to ensure the evidence survives a squash merge.
4. Regenerate `release-manifest.json` with
   `python scripts/release_gate.py --emit-manifest` after those changes.
   Review the final bytes and wait for required CI before merging.

The publisher reruns candidate checks on the exact merge commit. For local
validation, use an isolated `ZMEM_STORE` and run:

```sh
python -m scripts.release_candidates --verify-evidence VERSION COMMIT_SHA
python tests/test_decision_log.py DecisionLogAttributionTest.test_five_lane_fixture
python tests/test_deepseek_evidence_version_parity.py
python scripts/release_gate.py --verify-manifest
```

After an interruption, rerun `Release` on `main`. It verifies tag and asset
identity, and can finish a draft whose bytes match. If it reports a tag or
digest collision, investigate the existing reference or asset before retrying.
Preserve published tags and artifacts. The hub updater still applies its
schema-floor gate independently when it considers a published release.

### Recover an unpublished candidate

Candidates publish in first-parent order. For a transient failure, restore the
failing dependency or permission and dispatch `Release` again. For an
irreparably invalid merge, pause proposals and record the exact full commit
SHA and version in `RETIRED_CANDIDATES` in `scripts/release_candidates.py`
through a reviewed recovery PR. In that PR, record the failure, why a retry
cannot recover it, and the verified GitHub tag and release state. Confirm that
the abandoned version was never published. Escalate mismatched published
bytes as a release incident and preserve them for investigation.

The retired version stays consumed. Leave both manifests at the managed
version, resume proposals, and prepare a higher version with fresh evidence.
The publisher logs each retirement and rejects stale or ambiguous entries.
