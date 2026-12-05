# ZMem command-line reference

The runtime command reference is `skills/memory/scripts/store.py`; its parser
is implemented in `storelib/cli.py`. `doctor.py` is a separate read-only
diagnostic entry point. Let the SessionStart hook provide the interpreter and
absolute script paths.

## Recall controls

Use an explicit query for explanations, target selection, time scoping, and
global-memory controls. Recall records usage and may update access metadata.
Use `--no-bump` to skip `retrieval_count` and `last_retrieved` updates. Passive
recall may still record that a memory was surfaced (`surfaced_count` and
`last_surfaced`), including accounting writes associated with that event.

```sh
<interpreter> <store.py> recall --query "current project architecture" --explain --target project
<interpreter> <store.py> recall --query "recent deployment decision" --as-of 2026-12-02T12:00:00Z --min-confidence 0.7
<interpreter> <store.py> recall --query "shared convention" --include-global --global-limit 3
```

`--explain` and `--target` belong to `store.py recall`; `--as-of`,
`--min-confidence`, `--include-global`, and `--global-limit` are also recall
options. The contract test validates these examples against the `recall`
subparser and its inherited common options.

## Diagnostics

Run general install diagnostics or the opt-in miss-rate join against an
explicit store snapshot:

```sh
<interpreter> <doctor.py> --project <repo> --repo-root <zmem-repo> --format json
<interpreter> <doctor.py> --miss-rate --store <snapshot-store.sqlite> --miss-db <misses.sqlite> --miss-limit 25
```

Doctor can identify lexical fallback from missing dependencies or model files.
When Doctor reports an unverified effective lane, run the deep embedding health
check against the same store and runtime with `ZMEM_EMBEDDING_HEALTH_SHALLOW`
unset:

```sh
<interpreter> <store.py> embedding-health --json
```

`vector_status` reports `active` or `degraded`, `profile` identifies the active
embedding profile, and `reason` explains degradation. The health report covers
that diagnostic process. A configured managed provider reports `degraded`
with `effective_lane` set to `unverified`. This passive check does not load the
legacy model, contact the provider, create a degradation notice, or emit the
usual degraded-lane warning. To verify inference, configure the managed profile
on a disposable hub store with a live test memory and run
`store.py reembed --all --profile managed --confirm`. The rebuild must enroll
an eligible backend against the pinned reference and write a complete index.
The command can use an enrolled CPU fallback. A Codex hook decision records
what was delivered on a particular prompt.

`--miss-rate` refuses the host-default store. Take a snapshot and pass it with
`--store`; the join is read-only. `--miss-db` selects the episodic database
and `--miss-limit` bounds the result count. Exact defaults and accepted values
are available from `doctor.py --help`.

Do not infer a command's write behavior from its name: consult the relevant
workflow in the [historical overlay](historical-overlay.md) and use read-only
diagnostics before store mutations. Remote mode routes store operations to the
configured backend; it does not make local maintenance commands available
remotely.

## Operator actions

`store.py update` accepts exactly one of `--content TEXT`, `--content -`
for stdin, and `--content-file FILE`. Use `--source-ref-file FILE` instead
of `--source-ref TEXT` when passing a reference that contains shell syntax.
File inputs must be UTF-8. File carriage preserves the supplied text and
line endings. Content files are limited to 65,536 characters and source
reference files to 1,048,576 characters. Stdin normalizes CRLF to LF. An
invalid input is refused before the store is changed.

`store.py purge --scrub-backups` uses the same default backup directory as
`backup` and `restore` when `--out-dir` is omitted. The resolved directory
is printed before scrubbing. An explicit directory must be an existing local
directory.

Hygiene reports label commands for the shell that can run them. These
commands read the target row's own content and proof reference from UTF-8
sidecar files. The files contain plaintext. Keep them private and remove them
after the proposed action is used or discarded.

## Ingest and derived lanes

`ingest-jsonl` accepts exported `state_rev` values. A newer authoritative
revision can update an existing row with matching identity. Equal or older
revisions preserve the local state. A peer-supplied revision does not
establish authority. See [cloud sync and peer trust](../../../docs/CLOUD.md)
for the merge and refusal rules.

Expired and `untrusted_web` rows are excluded before selection for
`export-pack`, page refresh, training capture, and skill promotion. An
explicit `promote --id` still enforces those exclusions. Backups and
round-trip exports retain expired rows and their expiry records.

The examples in this file are checked against the literal long options on the
owning `argparse` subparser. When parser options change, update this reference
and `tests/test_memory_skill_contract.py` in the same change. The historical
overlay preserves the former full workflow guide and is not the source of
current option syntax.
