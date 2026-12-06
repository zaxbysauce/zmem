# Local recall embedding worker

The worker keeps one verified MiniLM inference session resident for recall. It is
opt-in and starts in the foreground. It listens on IPv4 loopback and runs under
the same OS account as its clients. The worker serves inference only. Recall
still queries its usual store. Writes and re-embedding use local inference by
default. Fleet requests continue to use their configured hub.
Requests and responses are authenticated with HMAC. The loopback transport
carries plaintext, so keep the listener local to the host.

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
In recall explanations, `hybrid` describes the selected configuration. Use the
worker messages to confirm what happened on an individual recall. Doctor reports
local write readiness and worker recall availability separately.

Set `ZMEM_WRITE_EMBEDDING_WORKER=1` in the writing process to opt eligible
writes into the same inference worker. If a worker request fails, the writer
tries local inference under a per-user lease before it opens a SQLite write
transaction. Temporary inference failures return a retryable write error.
Re-embedding continues to run locally.

The worker caps pending connections and runs one inference at a time. Recall
can fall back during local contention. If `protocol-error` persists after an
upgrade, restart the worker from the same installation as the recall client.

Use `python skills/memory/scripts/embedding_worker.py stop` from the same account
to stop the foreground service. The owning account can request both status
and shutdown. Ctrl+C in the foreground shell also stops it.
The client stops waiting at its deadline. Shutdown waits for any inference
already running in the native runtime to return.

### Local capture backlog

With local session cadence enabled, startup maintenance and Hermes session-end
maintenance each try one due capture. A busy local inference lease skips the
pass without spending an attempt. To run periodic replay between sessions,
use the store owner's existing scheduler to invoke this bounded command with the
same local store and embedding settings:

```text
python skills/memory/scripts/store.py capture-backlog replay --if-idle --json
```

Check `capture-backlog status --json` for pending work and quarantine. A queued
response confirms durable custody. The memory itself is available after replay.

Native Hermes can key local `zmem_add` and notes from `zmem_session_end` when the
runtime supplies session and tool-call IDs through execution middleware.
These identities use the existing 4,096-entry legacy receipt limit per store
because Hermes does not provide an original event timestamp through this
interface. An unkeyed invocation uses the ordinary write path. Remote
transport and local review queues keep their existing behavior.

## Runtime directory

The default is `~/.zmem-embedding-worker`. To use a different local runtime
directory, set `ZMEM_EMBEDDING_WORKER_DIR` to the same absolute path on server and
client. The worker prepares a private directory and publishes a per-start secret
and loopback port there. Keep that directory private to the owning OS account.
A second start in the same directory fails while the owner holds its lock.
On POSIX, use the real path to the runtime directory. Every component must be
a directory rather than a symbolic link.
On Windows, a brief `unsafe-runtime-directory` during a restart can mean that
the previous endpoint is still closing. If it persists after the worker starts,
check ownership and permissions on the discovery directory.
