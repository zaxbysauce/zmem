# FTS5 maintenance

`store.py fts-maintenance --preview --json` reports index and database sizes,
free pages, journal mode, and the configured busy timeout from a pinned,
read-only snapshot. It does not change the store or leave WAL sidecars behind.
SQLite does not expose a reliable page estimate for pending FTS merge work, so
`estimated_work` remains `unknown`.

Use `store.py fts-maintenance --confirm --budget-pages N --json` to run one
bounded FTS5 merge slice. Always pass a positive budget: the implementation
picks the merge form internally from the persisted index structure — a new
optimization sequence runs `merge, -N` (all b-trees re-levelled before the
merge, usermerge not respected) and a continued sequence runs `merge, N` so
the started merge runs to completion, per SQLite FTS5 §6.8's optimization
recipe, including after a process restart. The response's `merge_changes` is
SQLite's `total_changes` delta for the effective merge command, a work counter
and not a page count. A delta below two means that command did no work. If a
positive continuation does no work while multiple segments remain, the same
invocation performs one `merge, -N` re-kick; FTS5 reports a delta below two as
no merge work, so the retry does not spend the page budget twice. The response
reports convergence from the persisted segment structure and active-merge
marker, including empty indexes at zero segments. A stalled result stays
`pending` so the next bounded call can continue. On a lock conflict, the
command yields `busy: true`, `work_remaining: "unknown"`, and exit status 0;
retry after the other writer releases the store. Other runtime failures return
an `{ "ok": false, "mode": ..., "error": ... }` JSON envelope and exit 2.

Use `store.py fts-maintenance --status --json` for read-only structural
convergence. It reports active FTS index bytes, free database pages, and the
main database file size as separate values.

Recall uses the wide reader by default. Set `ZMEM_RECALL_NARROW=1` to opt in to
the narrow candidate reader. The value is included in recall reuse's
resolved-config fingerprint.
