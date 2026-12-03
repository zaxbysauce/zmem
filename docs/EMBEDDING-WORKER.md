# Local recall embedding worker

The worker keeps one verified MiniLM inference session resident for recall. It is
opt-in and starts in the foreground. It listens on IPv4 loopback and runs under
the same OS account as its clients. The worker serves inference only. Recall
still queries its usual store, and writes and reembedding still use the local
embedding pipeline. Fleet requests continue to use their configured hub.

## Start and connect

Use the Python interpreter and pinned model artifacts that already work for
local embeddings on this host. Start the worker from your installed zmem directory.

```text
python skills/memory/scripts/embedding_worker.py serve
```

In a separate shell or the recall client's environment, set
`ZMEM_EMBEDDING_WORKER=1` before running recall. Use the same embedding profile
and the same OS account for the server and client. The status command reports
the authenticated profile, runtime and model space.

```text
python skills/memory/scripts/embedding_worker.py status
```

Unset `ZMEM_EMBEDDING_WORKER` to return recall to local inference. When the
worker is busy, unreachable or incompatible, recall uses its lexical path and
prints a bounded reason to stderr. Set `ZMEM_EMBEDDING_WORKER_TRACE=1` to record
successful worker use there as well. These messages contain no query or
embedding data.

Use `python skills/memory/scripts/embedding_worker.py stop` from the same account
to stop the foreground service. The owning account can request both status
and shutdown. Ctrl+C in the foreground shell also stops it.

## Runtime directory

The default is `~/.zmem-embedding-worker`. To use a different local runtime
directory, set `ZMEM_EMBEDDING_WORKER_DIR` to the same absolute path on server and
client. The worker prepares a private directory and publishes a per-start secret
and loopback port there. Keep that directory private to the owning OS account.
A second start in the same directory fails while the owner holds its lock.
