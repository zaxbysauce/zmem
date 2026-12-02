# ZMem command-line reference

The runtime command reference is `skills/memory/scripts/store.py`; its parser
is implemented in `storelib/cli.py`. `doctor.py` is a separate read-only
diagnostic entry point. Let the SessionStart hook provide the interpreter and
absolute script paths.

## Read-only recall

Use an explicit query. These examples exercise recall explanation, target
selection, time scoping, and global-memory controls without changing the store:

```sh
<interpreter> <store.py> recall --query "current project architecture" --explain --target project
<interpreter> <store.py> recall --query "recent deployment decision" --as-of 2026-12-02T12:00:00Z --min-confidence 0.7
<interpreter> <store.py> recall --query "shared convention" --include-global --global-limit 3
```

`--explain` and `--target` belong to `store.py recall`; `--as-of`,
`--min-confidence`, `--include-global`, and `--global-limit` are also recall
options. The contract test validates these examples against the `recall`
subparser and its inherited common options.

## Read-only diagnostics

Run general install diagnostics or the opt-in miss-rate join against an
explicit store snapshot:

```sh
<interpreter> <doctor.py> --project <repo> --repo-root <zmem-repo> --format json
<interpreter> <doctor.py> --miss-rate --store <snapshot-store.sqlite> --miss-db <misses.sqlite> --miss-limit 25
```

`--miss-rate` refuses the host-default store. Take a snapshot and pass it with
`--store`; the join is read-only. `--miss-db` selects the episodic database
and `--miss-limit` bounds the result count. Exact defaults and accepted values
are available from `doctor.py --help`.

Do not infer a command's write behavior from its name: consult the relevant
workflow in the [historical overlay](historical-overlay.md) and use read-only
diagnostics before store mutations. Remote mode routes store operations to the
configured backend; it does not make local maintenance commands available
remotely.

The examples in this file are checked against the literal long options on the
owning `argparse` subparser. When parser options change, update this reference
and `tests/test_memory_skill_contract.py` in the same change. The historical
overlay preserves the former full workflow guide and is not the source of
current option syntax.
