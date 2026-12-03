# Preparing a managed release

Release Please maintains a single pending release pull request from `main`.
The proposal workflow uses the repository's Release App and is called by the
successful publisher workflow. It only opens or updates that pull request; the
separate `Release` workflow remains the sole publisher of tags and GitHub
release assets.

## Configure the release App

Complete the App setup before merging the migration PR so release proposals
can run as soon as the workflow changes land. If a legacy release ships
before cutover, refresh the migration's bootstrap version from that published
tag and revalidate the PR before merging.

Install the dedicated GitHub App on this repository with Contents and Pull
requests write permissions. Add the App's client ID as
`ZMEM_RELEASE_APP_CLIENT_ID` and its numeric GitHub bot user ID as
`ZMEM_RELEASE_APP_BOT_ID` in repository Actions variables. Set
`ZMEM_RELEASE_APP_PRIVATE_KEY` as a repository Actions secret. The proposal job
stays dormant until at least one ID is configured. When enabled, all three
settings are required. Use the same App identity for future releases so the
publisher can verify past merges while reconciling main.

The CI exemption requires the exact `autorelease: pending` label and the
configured App bot as PR author. GitHub reruns CI on label changes, including
when the App adds the label just after opening the PR.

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
   `git_sha` must remain an ancestor after the release PR is squash-merged.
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
