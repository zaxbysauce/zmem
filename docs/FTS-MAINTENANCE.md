# FTS5 maintenance

`store.py fts-maintenance --preview --json` reports index and database sizes,
free pages, journal mode, and the configured busy timeout without writing.
SQLite does not expose a reliable page estimate for pending FTS merge work, so
`estimated_work` remains `unknown`.

Use `store.py fts-maintenance --confirm --budget-pages N --json` to run one
bounded FTS5 merge slice. Always pass a positive budget: the implementation
picks the merge form internally from the persisted index structure — a new
optimization sequence runs `merge, -N` (all b-trees re-levelled before the
merge, usermerge not respected) and a continued sequence runs `merge, N` so
the started merge runs to completion, per SQLite FTS5 §6.8's optimization
recipe, including after a process restart. The response's `merge_changes` is
SQLite's `total_changes` delta, a work counter and not a page count. A delta
below two means that this same merge command did no work; a larger delta
means work ran and another slice may be needed. On a lock conflict, yield
and retry after the other writer releases the store.

Use `store.py fts-maintenance --status --json` for read-only structural
convergence. It reports active FTS index bytes, free database pages, and the
main database file size as separate values.

Recall uses its narrow candidate reader by default. Set
`ZMEM_RECALL_NARROW=0` to select the legacy wide reader for diagnostics or
rollback. The value is included in recall reuse's resolved-config fingerprint.
