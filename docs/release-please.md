# Preparing a managed release

Release Please maintains a single pending release pull request from `main`.
The proposal job uses the repository's Release App to open or update that pull
request, and runs only after the `Release` publisher successfully reconciles
`main`. The publisher owns tags and GitHub release assets.

## Generated artifacts on a release pull request

Release Please only bumps version fields. Two generated artifacts embed the
release version and must be regenerated on the release branch before it can be
published:

1. `release-manifest.json` - per-file sha256 hashes plus an aggregate digest.
   The Release Please `extra-files` entry updates only `$.version`, so every
   release pull request starts stale. Run
   `python scripts/release_gate.py --emit-manifest --repo-root .`.
2. `tests/fixtures/decisions/five-lanes.expected.json` - its generator reads the
   version from `release-manifest.json`, so regenerate it AFTER the manifest:
   `python tests/fixtures/decisions/generate_five_lanes.py`.

The DeepSeek evidence under `docs/host-gate-evidence/deepseek/`
(`canary-report.json`, `support-report.json`) comes from real DSH host runs. CI
cannot regenerate it: run the native canary on a DSH host, then regenerate the
support report with a notes provenance segment naming the release version and
the 40-hex tested SHA. `python scripts/release_prep.py --check-only` reports
every stale artifact with its exact regeneration command, and `Release` refuses
a candidate whose evidence is stale.

## Configure the release App

During migration, close or retarget open legacy release PRs. If a legacy release
ships before the migration merges, refresh its bootstrap version from that
published tag and revalidate the migration PR.

The private **Zaxbysauce ZMem Release** GitHub App is installed on
`zaxbysauce/zmem` only. Keep webhooks disabled and grant the App read and write
access to Contents and Pull requests. Add the App's client ID as
`ZMEM_RELEASE_APP_CLIENT_ID` and its numeric GitHub bot user ID as
`ZMEM_RELEASE_APP_BOT_ID` in repository Actions variables. Set
`ZMEM_RELEASE_APP_PRIVATE_KEY` as a repository Actions secret. The proposal job
stays dormant while both IDs are absent and fails closed when only one is
configured and proposals are unpaused. When enabled, the job requires both
IDs and the private key. Setting `ZMEM_RELEASE_PREP_PAUSED=true` skips the
proposal job and its configuration checks. The publisher can still reconcile
pending candidates during that pause. Use the same App identity for future
releases so the publisher can verify past merges while reconciling `main`.

### Verify App authentication

After setup or a key change, check whether any merged release candidate still
awaits publication. **Release** runs the publisher before the proposal job and
can publish pending candidates. Dispatch it on `main` outside any preparation
pause when any resulting publication is intended. Then confirm that the
**Create repository-scoped release App token** step in **Propose the next
release PR** succeeded. A successful publisher job alone does not verify the
App key.

```sh
gh workflow run release.yml --repo zaxbysauce/zmem --ref main
```

When retiring a key, match its public fingerprint to the key being retired.
Keep the registered key that corresponds to the Actions secret. If the
fingerprint is uncertain, establish which key works before revoking either
one. A paused proposal job skips authentication and cannot verify a key.
Keep private key material out of Git, workflow logs, and knowledge notes.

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
proposal updates. Before proposing the next release, the App clears the
pending label on a managed release PR only after verifying the published tag
and manifest asset against its exact merge commit.

1. Preserve the changelog preamble. Move curated notes for this cut into the
   generated release section and retain the remaining notes under
   `[Unreleased]` above the released sections.
2. Regenerate the five-lane fixtures with
   `python tests/fixtures/decisions/generate_five_lanes.py`.
3. Run `python scripts/release_prep.py` as the single release-preparation
   command to regenerate the five-lane fixtures and `release-manifest.json`,
   and report current evidence problems. The manifest hashes the current
   working tree, including uncommitted edits. Review the working tree first
   and keep only the changes intended for this release. The command does not run the
   canary or move curated notes. Regenerate the dsh canary and support reports
   for this version with the existing native evidence process. Use an isolated
   working tree based on a current main commit with the proposed runtime bytes
   applied. Record that base and the actual tested working-tree state,
   including any version difference between the base commit and the tested
   bytes. The recorded `git_sha` must be reachable from the PR's main base
   commit. CI checks this before merge to ensure the evidence survives a squash
   merge.
   When an Actions run tests a separate prepared checkout, record its full
   checkout SHA, reachable base SHA, release version, relationship, and run
   URL in the support report's `tested_checkout_provenance` and in its
   current notes as `tested checkout <full SHA> (<run URL>)`. Verify the
   checkout SHA against the run log. After validating this declaration, the
   offline guard exempts only that one marked SHA from Git-object checks.
   Refresh this declaration for each new run, or remove it when the new
   evidence uses a single checkout with no separate tested checkout.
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
python tests/test_deepseek_evidence_parity_guards.py
```

## Verify publication and installation

Check that GitHub lists the tag as a published release and that the tag points
to the reviewed release PR's squash commit. If the release is for a specific
fix, verify that the fix's merge commit is an ancestor of the tag. Download
the release's `release-manifest.json` asset and compare its bytes to the file
at the tag.

To roll out the release, use a clean checkout of the verified tag and follow
the [transactional host refresh instructions](../README.md#host-refresh-paths-reports-and-recovery-issue-184).
Start with `--dry-run`, refresh the requested hosts, and verify that the
installed digest matches the released manifest. Run any fix-specific acceptance
check from the installed plugin under its original limits. A passing check
from a source checkout does not verify the installation.

### Recover an unpublished candidate

After an interruption, rerun `Release` on `main`. For v0.166.0, the publisher
initially reported that the draft disappeared before asset upload. A fresh
dispatch found and finalized the existing draft at the same tag. If a rerun
reports a tag or digest collision, investigate the existing reference or
asset before retrying. Preserve published tags and artifacts. The hub updater
still applies its schema-floor gate independently.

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
