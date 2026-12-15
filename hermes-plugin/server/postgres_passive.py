"""Bounded PostgreSQL dispatch for the opted-in passive authority."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from concurrent.futures import Future
from queue import Empty, Full, Queue
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Event, Lock, Thread
from uuid import UUID


logger = logging.getLogger(__name__)


class AuthorityUnavailable(RuntimeError):
    """The configured authority could not complete this operation."""


class AuthorityBusy(AuthorityUnavailable):
    """The authority's bounded request queue is full."""


class AuthorityDeadline(AuthorityUnavailable):
    """The remaining request budget expired."""


class AuthorityOutcomeUnknown(AuthorityUnavailable):
    """A connection failed during a durable operation's commit."""


class _DaemonWorkQueue:
    """A fixed-size worker queue whose in-flight calls do not pin process exit."""

    def __init__(self, workers: int, capacity: int) -> None:
        self._queue = Queue(maxsize=capacity)
        self._lock = Lock()
        self._closed = Event()
        self._threads = [
            Thread(target=self._worker, name=f"zmem-passive-{index}", daemon=True)
            for index in range(workers)
        ]
        try:
            for thread in self._threads:
                thread.start()
        except BaseException:
            self._closed.set()
            raise

    def submit(self, function, *args, **kwargs):
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("PostgreSQL passive authority is closed")
            future = Future()
            try:
                self._queue.put_nowait((future, function, args, kwargs))
            except Full:
                raise RuntimeError("PostgreSQL passive authority queue is full") from None
            return future

    def _worker(self) -> None:
        while True:
            try:
                future, function, args, kwargs = self._queue.get(timeout=0.1)
            except Empty:
                if self._closed.is_set():
                    return
                continue
            try:
                with self._lock:
                    if self._closed.is_set():
                        future.cancel()
                        continue
                    if not future.set_running_or_notify_cancel():
                        continue
                try:
                    result = function(*args, **kwargs)
                except BaseException as exc:
                    future.set_exception(exc)
                else:
                    future.set_result(result)
            finally:
                self._queue.task_done()

    def shutdown(self, *, wait: bool = False, cancel_futures: bool = False) -> None:
        with self._lock:
            self._closed.set()
            if cancel_futures:
                while True:
                    try:
                        future, _, _, _ = self._queue.get_nowait()
                    except Empty:
                        break
                    future.cancel()
                    self._queue.task_done()
        if wait:
            for thread in self._threads:
                thread.join()


class PostgresPassiveAuthority:
    """A fixed-size worker and connection pool owned by one hub lifespan."""

    _WORKERS = 4
    _QUEUED = 8
    _MAX_OPERATION_SECONDS = 1.0
    _MAX_RECENT_SECONDS = 30.0
    _RESOLVE_ADD_ROUTINE = "zmem_passive.resolve_add_v1(text,text,uuid,uuid)"
    _CENSUS_ROUTINE = "zmem_passive.embedding_census_v1(text,text,uuid,bigint,uuid,bigint)"
    _MANIFEST_PAGE_ROWS = 1024
    _MANIFEST_MAX_PAGES = 64

    def __init__(self, conninfo: str, *, writer: bool = False) -> None:
        from psycopg import Error
        from psycopg.errors import QueryCanceled
        from psycopg_pool import ConnectionPool, PoolTimeout, TooManyRequests

        if not conninfo.strip():
            raise ValueError("PostgreSQL passive authority connection is required")
        self._projection_type = None
        self._projection_error = AuthorityUnavailable
        self._projection_schema = None
        if not writer:
            from storelib.passive_projection import PassiveProjection, ProjectionUnavailable, prepare_projection_schema

            self._projection_type = PassiveProjection
            self._projection_error = ProjectionUnavailable
            self._projection_schema = prepare_projection_schema()
        self._role = "zmem_passive_writer" if writer else "zmem_passive_runtime"
        self._routines = (
            ["zmem_passive.create_memory_v1(text,uuid,text,text,jsonb,timestamptz,uuid)",
             "zmem_passive.quarantine_memory_v1(text,uuid,text,text,jsonb,uuid)",
             "zmem_passive.begin_add_v1(text,text,uuid,uuid,bytea)",
             "zmem_passive.add_candidates_v1(text,text,uuid,bigint)",
             "zmem_passive.finish_add_v1(text,text,uuid,uuid,bytea,uuid,text,jsonb,timestamptz,bytea,text,jsonb,jsonb,jsonb,jsonb)"]
             if writer else [
                "zmem_passive.snapshot_page_v1(text,text,uuid,integer,boolean)",
                "zmem_passive.manifest_page_v1(text,text,text[],uuid,integer)",
                "zmem_passive.session_snapshot_v1(text,text,text,text)",
                "zmem_passive.bind_session_v1(text,text,text,text,uuid,bigint,uuid[])",
                "zmem_passive.revalidate_v1(text,text,uuid,bigint,uuid,bigint,jsonb)",
                "zmem_passive.reserve_v1(text,text,text,text,jsonb,integer)",
                "zmem_passive.ack_v1(text,uuid,boolean,text[])",
                "zmem_passive.clear_session_v1(text,text,text,text,boolean,uuid)",
                "zmem_passive.recent_v1(text,text,text[],uuid,bigint,uuid,bigint,jsonb,uuid[])",
            ]
        )
        self._routines.append("zmem_passive.authority_identity_v1()")
        self._bound_instance = None
        self._capture_outcome_available = False
        self._embedding_census_available = False
        self._conninfo = conninfo
        self._census_pool = None
        self._census_executor = None
        self._census_slots = BoundedSemaphore(1)
        self._census_lock = Lock()
        self._closed = False
        self._database_errors = (Error, PoolTimeout, TooManyRequests)
        self._timeouts = (QueryCanceled, PoolTimeout)
        self._slots = BoundedSemaphore(self._WORKERS + self._QUEUED)
        self._pool = ConnectionPool(
            conninfo,
            kwargs={
                "user": self._role,
                "sslmode": "verify-full",
                "gssencmode": "disable",
                "connect_timeout": 2,
                "options": "-c statement_timeout=1000 -c idle_in_transaction_session_timeout=2000",
            },
            min_size=1,
            max_size=self._WORKERS,
            max_waiting=self._WORKERS,
            timeout=self._MAX_OPERATION_SECONDS,
            num_workers=1,
            name="zmem-passive",
            open=False,
        )
        self._executor = _DaemonWorkQueue(self._WORKERS, self._WORKERS + self._QUEUED)
        try:
            self._pool.open()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        # The pool stops admission and closes returned connections. An
        # in-flight database call retains its worker and slot until it exits.
        with self._census_lock:
            self._closed = True
            census_executor, census_pool = self._census_executor, self._census_pool
        try:
            if census_executor is not None:
                census_executor.shutdown(wait=False, cancel_futures=True)
            self._executor.shutdown(wait=False, cancel_futures=True)
        finally:
            try:
                if census_pool is not None:
                    census_pool.close(timeout=1.0)
            finally:
                self._pool.close(timeout=1.0)

    @property
    def authority_instance(self) -> UUID | None:
        return self._bound_instance

    @property
    def capture_outcome_available(self) -> bool:
        return self._capture_outcome_available and self._bound_instance is not None

    @property
    def embedding_census_available(self) -> bool:
        return self._embedding_census_available and self._bound_instance is not None

    async def bind_authority(self) -> UUID:
        self._capture_outcome_available = False
        self._embedding_census_available = False
        optional = self._RESOLVE_ADD_ROUTINE if self._role == "zmem_passive_writer" else None
        census_optional = self._CENSUS_ROUTINE if self._role == "zmem_passive_runtime" else None
        recognized = [*self._routines, *([optional] if optional else []),
                      *([census_optional] if census_optional else [])]
        probe = await self._request(
            lambda conn, expiry: self._fetch_json(conn, expiry, """
                SELECT jsonb_build_object(
                    'authority', zmem_passive.authority_identity_v1(),
                    'bound_role', session_user = current_user AND session_user = %s
                                  AND system_user IS NOT NULL,
                    'allowed', (SELECT bool_and(coalesce(
                        has_function_privilege(to_regprocedure(name), 'EXECUTE'), false
                    )) FROM unnest(%s::text[]) AS routine(name)),
                    'capture_outcome', coalesce(
                        has_function_privilege(to_regprocedure(%s::text), 'EXECUTE'), false
                    ),
                    'embedding_census', coalesce(
                        has_function_privilege(to_regprocedure(%s::text), 'EXECUTE'), false
                    ),
                    'restricted', EXISTS (
                        SELECT FROM pg_roles WHERE rolname = current_user
                            AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
                    ) AND NOT has_schema_privilege('zmem_passive', 'CREATE'),
                    'extra_routine', EXISTS (
                        SELECT FROM pg_proc AS p JOIN pg_namespace AS n ON n.oid = p.pronamespace
                        WHERE n.nspname = 'zmem_passive' AND has_function_privilege(p.oid, 'EXECUTE')
                            AND NOT EXISTS (
                                SELECT FROM unnest(%s::text[]) AS routine(name)
                                WHERE to_regprocedure(name)::oid = p.oid
                            )
                    ),
                    'direct_table_access', EXISTS (
                        SELECT FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'zmem_passive' AND c.relkind IN ('r', 'p', 'v', 'm')
                            AND has_table_privilege(c.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                    )
                )
                """, (self._role, self._routines, optional, census_optional, recognized)),
            None,
        )
        authority = probe.get("authority")
        if (not probe.get("bound_role") or not probe.get("allowed") or not probe.get("restricted")
                or probe.get("extra_routine") or probe.get("direct_table_access")
                or not isinstance(authority, dict) or authority.get("abi") != 1):
            raise AuthorityUnavailable("PostgreSQL authority ABI is incompatible")
        try:
            self._bound_instance = UUID(authority["instance"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise AuthorityUnavailable("PostgreSQL authority identity is invalid") from None
        self._capture_outcome_available = optional is not None and probe.get("capture_outcome") is True
        if census_optional is not None and probe.get("embedding_census") is True:
            self._embedding_census_available = self._open_census_lane()
        return self._bound_instance

    def _open_census_lane(self) -> bool:
        from psycopg_pool import ConnectionPool

        with self._census_lock:
            if self._closed:
                raise AuthorityUnavailable("PostgreSQL passive authority is closed")
            if self._census_pool is not None:
                return True
            pool = None
            executor = None
            try:
                pool = ConnectionPool(
                    self._conninfo,
                    kwargs={
                        "user": self._role,
                        "sslmode": "verify-full",
                        "gssencmode": "disable",
                        "connect_timeout": 2,
                        "options": "-c statement_timeout=1000 -c idle_in_transaction_session_timeout=2000",
                    },
                    min_size=0, max_size=1, max_waiting=1,
                    timeout=self._MAX_OPERATION_SECONDS, num_workers=1,
                    name="zmem-census", open=False,
                )
                executor = _DaemonWorkQueue(1, 1)
                pool.open()
            except BaseException as exc:
                try:
                    if executor is not None:
                        executor.shutdown(wait=False, cancel_futures=True)
                finally:
                    if pool is not None:
                        pool.close(timeout=1.0)
                if isinstance(exc, (OSError, RuntimeError, ValueError, *self._database_errors)):
                    logger.warning("PostgreSQL census initialization failed")
                    return False
                raise
            self._census_executor, self._census_pool = executor, pool
            return True

    async def embedding_census(
        self, principal: str, namespace: str, *, budget_s: float | None,
    ) -> dict:
        if not self.embedding_census_available:
            raise AuthorityUnavailable("PostgreSQL embedding census is unavailable")

        def census(conn, expiry):
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            query = "SELECT zmem_passive.embedding_census_v1(%s, %s, %s, %s, %s, %s)"
            report = self._fetch_json(conn, expiry, query, (principal, namespace, None, None, None, None))
            try:
                if report["status"] != "ready" or report["namespace"] != namespace:
                    raise ValueError
                instance, generation, grant, epoch = self._projection_identity(report)
                if instance != self._bound_instance:
                    raise ValueError
                counts = [report[name] for name in (
                    "active_rows", "with_stored_embedding", "without_stored_embedding")]
                if any(type(value) is not int or value < 0 for value in counts):
                    raise ValueError
                if counts[0] != counts[1] + counts[2]:
                    raise ValueError
            except (KeyError, TypeError, ValueError, AttributeError):
                raise AuthorityUnavailable("PostgreSQL embedding census was refused") from None
            conn.rollback()
            check = self._fetch_json(conn, expiry, query,
                                     (principal, namespace, instance, generation, grant, epoch))
            if check.get("status") != "ready":
                raise AuthorityUnavailable("PostgreSQL embedding census authority changed")
            self._remaining(expiry)
            report.pop("grant_id")
            report.pop("grant_epoch")
            return report

        return await self._request(census, budget_s, census=True)

    async def create_memory(
        self, principal: str, operation: UUID, namespace: str, content: str,
        projection: dict, expires_at, *, budget_s: float | None,
    ) -> dict:
        if self._bound_instance is None:
            raise AuthorityUnavailable("PostgreSQL writer has no bound authority")
        return await self._request(
            lambda conn, expiry: self._fetch_json(
                conn, expiry, "SELECT zmem_passive.create_memory_v1(%s, %s, %s, %s, %s::jsonb, %s, %s)",
                (principal, operation, namespace, content, json.dumps(projection), expires_at,
                 self._bound_instance),
            ),
            budget_s, settle_commit=True,
        )

    async def add_memory(
        self, principal: str, operation: UUID, namespace: str, request: dict, *, budget_s: float | None,
    ) -> dict:
        from postgres_add import write_add

        instance = self._bound_instance
        if self._role != "zmem_passive_writer" or instance is None:
            raise AuthorityUnavailable("PostgreSQL writer has no bound authority")
        return await self._request(
            lambda conn, deadline: write_add(self, conn, deadline, principal, namespace,
                                             instance, operation, request),
            budget_s, settle_commit=True, max_seconds=self._MAX_RECENT_SECONDS,
        )

    async def resolve_add(
        self, principal: str, operation: UUID, namespace: str, *, budget_s: float | None,
    ) -> dict:
        instance = self._bound_instance
        if not self.capture_outcome_available or instance is None:
            raise AuthorityUnavailable("PostgreSQL capture outcome lookup unavailable")
        return await self._request(
            lambda conn, expiry: self._fetch_json(
                conn, expiry, "SELECT zmem_passive.resolve_add_v1(%s,%s,%s,%s)",
                (principal, namespace, instance, operation),
            ),
            budget_s,
        )

    async def quarantine_memory(
        self, principal: str, operation: UUID, namespace: str, reason: str,
        payload: dict, *, budget_s: float | None,
    ) -> dict:
        if self._bound_instance is None:
            raise AuthorityUnavailable("PostgreSQL writer has no bound authority")
        return await self._request(
            lambda conn, expiry: self._fetch_json(
                conn, expiry, "SELECT zmem_passive.quarantine_memory_v1(%s, %s, %s, %s, %s::jsonb, %s)",
                (principal, operation, namespace, reason, json.dumps(payload), self._bound_instance),
            ),
            budget_s, settle_commit=True,
        )

    @staticmethod
    def _remaining(expires_at: float) -> float:
        remaining = expires_at - time.perf_counter()
        if remaining < 0.001:
            raise AuthorityDeadline("PostgreSQL passive authority deadline exceeded")
        return remaining

    def _fetch_json(self, conn, expires_at: float, statement: str, params: tuple) -> dict:
        timeout_ms = int(self._remaining(expires_at) * 1000)
        conn.execute("SELECT set_config('statement_timeout', %s, true)", (str(timeout_ms),))
        row = conn.execute(statement, params).fetchone()
        if row is None or not isinstance(row[0], dict):
            raise AuthorityUnavailable("PostgreSQL passive authority returned an invalid result")
        return row[0]

    def _execute(self, operation, expires_at: float, *, settle_commit: bool = False, pool=None):
        committing = False
        try:
            with (pool or self._pool).connection(timeout=self._remaining(expires_at)) as conn:
                result = operation(conn, expires_at)
                self._remaining(expires_at)
                if isinstance(result, dict) and result.get("status") == "refused":
                    conn.rollback()
                else:
                    committing = settle_commit
                return result
        except self._timeouts:
            if committing:
                raise AuthorityOutcomeUnknown("PostgreSQL commit outcome is unknown") from None
            raise AuthorityDeadline("PostgreSQL passive authority deadline exceeded") from None
        except self._database_errors:
            if committing:
                raise AuthorityOutcomeUnknown("PostgreSQL commit outcome is unknown") from None
            raise AuthorityUnavailable("PostgreSQL passive authority operation failed") from None

    async def _request(self, operation, budget_s: float | None, *, settle_commit: bool = False,
                       max_seconds: float | None = None, census: bool = False):
        budget = self._MAX_OPERATION_SECONDS if max_seconds is None else max_seconds
        if budget_s is not None:
            budget = min(budget, budget_s)
        expires_at = time.perf_counter() + budget
        self._remaining(expires_at)
        slots = self._census_slots if census else self._slots
        executor = self._census_executor if census else self._executor
        pool = self._census_pool if census else None
        if executor is None or (census and pool is None):
            raise AuthorityUnavailable("PostgreSQL census lane is unavailable")
        if not slots.acquire(blocking=False):
            raise AuthorityBusy("PostgreSQL passive authority queue is full")
        try:
            if census:
                future = executor.submit(
                    self._execute, operation, expires_at,
                    settle_commit=settle_commit, pool=pool,
                )
            else:
                future = executor.submit(
                    self._execute, operation, expires_at,
                    settle_commit=settle_commit,
                )
        except RuntimeError:
            slots.release()
            raise AuthorityUnavailable("PostgreSQL passive authority is closed") from None
        # Keep the admission slot until the database operation actually stops,
        # even if the request task is cancelled or reaches its deadline first.
        future.add_done_callback(lambda _: slots.release())
        if settle_commit:
            # The worker retains its admission slot until it stops. A caller
            # timeout cannot prove whether that worker may still commit.
            wrapped = asyncio.wrap_future(future)
            # A timed-out or disconnected caller may never await this task again.
            wrapped.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            try:
                return await asyncio.wait_for(asyncio.shield(wrapped), timeout=max(
                    0.0, expires_at - time.perf_counter()
                ))
            except TimeoutError:
                raise AuthorityOutcomeUnknown("PostgreSQL commit outcome is unknown") from None
        try:
            return await asyncio.wait_for(asyncio.wrap_future(future), timeout=max(
                0.0, expires_at - time.perf_counter()
            ))
        except TimeoutError:
            raise AuthorityDeadline("PostgreSQL passive authority deadline exceeded") from None

    async def ack(
        self, principal: str, reservation: str, namespaces: frozenset[str], *, budget_s: float | None,
    ) -> dict:
        try:
            reservation_id = UUID(reservation)
        except (TypeError, ValueError, AttributeError):
            return {"status": "refused"}
        return await self._request(
            lambda conn, expiry: self._fetch_json(
                conn, expiry, "SELECT zmem_passive.ack_v1(%s, %s, true, %s)",
                (principal, reservation_id, sorted(namespaces)),
            ),
            budget_s, settle_commit=True,
        )

    @staticmethod
    def _projection_identity(page: dict) -> tuple[UUID, int, UUID, int]:
        return (
            UUID(page["instance"]), int(page["generation"]),
            UUID(page["grant_id"]), int(page["grant_epoch"]),
        )

    def _snapshot(
        self, conn, expires_at: float, principal: str, namespace: str, consume_page,
        *, manifest_scope=None, consume_manifest=None, include_expired: bool = False,
    ) -> tuple[UUID, int, UUID, int]:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        binding = None
        after = None
        for _ in range(512):
            page = self._fetch_json(
                conn, expires_at,
                "SELECT zmem_passive.snapshot_page_v1(%s, %s, %s, 128, %s)",
                (principal, namespace, after, include_expired),
            )
            if page.get("status") != "ready":
                raise AuthorityUnavailable("PostgreSQL passive snapshot was refused")
            try:
                identity = self._projection_identity(page)
                rows = page["rows"]
                following = UUID(page["next"]) if page["next"] is not None else None
                if not isinstance(rows, list) or len(rows) > 128:
                    raise ValueError
                if (binding is not None and binding != identity
                    or following is not None and after is not None and following <= after):
                    raise ValueError
            except (KeyError, TypeError, ValueError, AttributeError):
                raise AuthorityUnavailable("PostgreSQL passive snapshot was invalid") from None
            if self._bound_instance is not None and identity[0] != self._bound_instance:
                raise AuthorityUnavailable("PostgreSQL passive authority changed")
            binding = identity
            consume_page(rows)
            if following is None:
                if manifest_scope is not None or consume_manifest is not None:
                    if manifest_scope is None or consume_manifest is None:
                        raise AuthorityUnavailable("PostgreSQL passive manifest scope is invalid")
                    self._manifest(conn, expires_at, principal, namespace, manifest_scope,
                                   binding, consume_manifest)
                self._remaining(expires_at)
                return binding
            after = following
        raise AuthorityUnavailable("PostgreSQL passive snapshot exceeded its row limit")

    def _manifest(self, conn, expires_at, principal, namespace, scope, binding, consume_page):
        """Capture scoped metadata in the caller's repeatable-read transaction."""
        if (not isinstance(scope, (set, frozenset)) or not 1 <= len(scope) <= 128
                or namespace not in scope or any(not isinstance(s, str) for s in scope)):
            raise AuthorityUnavailable("PostgreSQL passive manifest scope is invalid")
        after = None
        # Metadata pages carry no content or vectors. Use larger pages while
        # retaining the same total row ceiling to reduce database round trips.
        for _ in range(self._MANIFEST_MAX_PAGES):
            page = self._fetch_json(
                conn, expires_at,
                "SELECT zmem_passive.manifest_page_v1(%s, %s, %s, %s, %s)",
                (principal, namespace, sorted(scope), after, self._MANIFEST_PAGE_ROWS),
            )
            try:
                if (page.get("status") != "ready"
                        or page["principal"] != principal or page["namespace"] != namespace
                        or not isinstance(page["scope"], list) or set(page["scope"]) != scope
                        or len(page["scope"]) != len(scope)):
                    raise ValueError
                identity = self._projection_identity(page)
                if ((binding is not None and identity != binding)
                        or (self._bound_instance is not None and identity[0] != self._bound_instance)):
                    raise ValueError
                rows = page["rows"]
                if not isinstance(rows, list) or len(rows) > self._MANIFEST_PAGE_ROWS:
                    raise ValueError
                previous = after
                for row in rows:
                    if (not isinstance(row, dict) or set(row) != {
                        "id", "namespace", "revision", "projection_revision",
                        "expires_at", "surfaced_count", "last_surfaced"
                    } or row["namespace"] not in scope or type(row["revision"]) is not int
                            or type(row["projection_revision"]) is not int
                            or type(row["surfaced_count"]) is not int):
                        raise ValueError
                    current = UUID(row["id"])
                    if previous is not None and current <= previous:
                        raise ValueError
                    previous = current
                following = UUID(page["next"]) if page["next"] is not None else None
                if following is not None and (not rows or following != previous):
                    raise ValueError
            except (KeyError, TypeError, ValueError, AttributeError):
                raise AuthorityUnavailable("PostgreSQL passive manifest was invalid") from None
            binding = identity
            consume_page(rows)
            if following is None:
                return binding
            after = following
        raise AuthorityUnavailable("PostgreSQL passive manifest exceeded its row limit")

    async def manifest(
        self, principal: str, namespace: str, scope: frozenset[str], consume_page,
        *, budget_s: float | None,
    ) -> tuple[UUID, int, UUID, int]:
        """Read the scoped version manifest without transferring memory text."""
        if self._projection_type is None:
            raise AuthorityUnavailable("the PostgreSQL writer cannot serve a manifest")

        def get_manifest(conn, expiry):
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            return self._manifest(conn, expiry, principal, namespace, scope, None, consume_page)

        return await self._request(get_manifest, budget_s)

    async def snapshot(
        self, principal: str, namespace: str, consume_page, *, budget_s: float | None,
        manifest_scope=None, consume_manifest=None,
    ) -> tuple[UUID, int, UUID, int]:
        return await self._request(
            lambda conn, expiry: self._snapshot(conn, expiry, principal, namespace, consume_page,
                                                 manifest_scope=manifest_scope,
                                                 consume_manifest=consume_manifest),
            budget_s,
        )


    async def project_selection(
        self, principal: str, harness: str, namespace: str, qualified_namespaces: frozenset[str],
        *, budget_s: float | None, **selection,
    ):
        """Stage and rank on one worker which owns the projection's lifetime."""
        if self._projection_type is None:
            raise AuthorityUnavailable("the PostgreSQL writer cannot serve a projection")

        def project(conn, expiry):
            try:
                with TemporaryDirectory(prefix="zmem-passive-projection-") as sidecar_dir:
                    projection = self._projection_type(
                        sidecar_dir, qualified_namespaces, schema_template=self._projection_schema,
                    )
                    try:
                        identity = self._snapshot(conn, expiry, principal, namespace, projection.stage)
                        state = self._fetch_json(
                            conn, expiry, "SELECT zmem_passive.session_snapshot_v1(%s, %s, %s, %s)",
                            (principal, harness, selection["session_id"], namespace),
                        )
                        if (state.get("status") != "ready" or type(state.get("epoch")) is not int
                                or not isinstance(state.get("delivered"), list)
                                or not isinstance(state.get("clipped"), list)):
                            raise AuthorityUnavailable("PostgreSQL passive session is unavailable")
                        selected = projection.select(
                            namespace=namespace, principal=principal, harness=harness,
                            delivery_snapshot=(state["delivered"], state["clipped"]), **selection,
                        )
                        self._remaining(expiry)
                        return identity, state["epoch"], selected
                    finally:
                        projection.close()
            except self._projection_error:
                raise AuthorityUnavailable("PostgreSQL passive selection was unavailable") from None

        return await self._request(project, budget_s)

    async def select_recent(
        self, principal: str, namespace: str, scope: frozenset[str], *, limit: int, budget_s: float | None,
    ):
        if self._projection_type is None:
            raise AuthorityUnavailable("the PostgreSQL writer cannot serve recent reads")

        def select(conn, expiry):
            try:
                with TemporaryDirectory(prefix="zmem-recent-projection-") as sidecar_dir:
                    projection = self._projection_type(sidecar_dir, scope, schema_template=self._projection_schema)
                    try:
                        identity = self._snapshot(conn, expiry, principal, namespace, projection.stage,
                                                  include_expired=True)
                        envelope, selected = projection.select_recent(
                            namespace=namespace, limit=limit, include_global="user:global" in scope,
                        )
                        return identity, envelope, selected
                    finally:
                        projection.close()
            except self._projection_error:
                raise AuthorityUnavailable("PostgreSQL recent selection was unavailable") from None

        return await self._request(select, budget_s, max_seconds=self._MAX_RECENT_SECONDS)

    async def admit_recent(
        self, principal: str, namespace: str, scope: frozenset[str], identity,
        envelope: dict, selected: list[dict], *, budget_s: float | None,
    ) -> dict:
        from storelib.evidence import EVIDENCE_ASSOCIATION_PAGE_MAX

        visible = [UUID(row["id"]) for row in envelope["results"]]

        def admit(conn, expiry):
            result = self._fetch_json(
                conn, expiry, "SELECT zmem_passive.recent_v1(%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::uuid[])",
                (principal, namespace, sorted(scope), *identity, json.dumps(selected), visible),
            )
            if result.get("status") != "verified":
                return {"status": "refused", "reason": result.get("reason")}
            evidence = result.get("evidence")
            if not isinstance(evidence, dict) or evidence.keys() != {str(mid) for mid in visible}:
                raise AuthorityUnavailable("PostgreSQL recent evidence was invalid")
            rows = []
            for row in envelope["results"]:
                ids = evidence[row["id"]]
                if not isinstance(ids, list) or len(ids) > EVIDENCE_ASSOCIATION_PAGE_MAX + 1 or any(
                    not isinstance(evidence_id, str) for evidence_id in ids
                ):
                    raise AuthorityUnavailable("PostgreSQL recent evidence was invalid")
                rows.append(dict(row, evidence_ids=ids[:EVIDENCE_ASSOCIATION_PAGE_MAX],
                                 evidence_ids_truncated=len(ids) > EVIDENCE_ASSOCIATION_PAGE_MAX))
            return {"status": "verified", "envelope": dict(envelope, results=rows)}

        return await self._request(admit, budget_s, settle_commit=True, max_seconds=self._MAX_RECENT_SECONDS)

    async def admit_selection(
        self, principal: str, harness: str, session: str, namespace: str,
        identity: tuple[UUID, int, UUID, int], session_epoch: int, selected_rows: list[dict],
        delivery_rows: list[dict], clipped: list[str], *, ttl_ms: int, budget_s: float | None,
    ) -> dict:
        selected = {(item["id"], item["revision"]) for item in selected_rows}
        if any((item["id"], item["revision"]) not in selected for item in delivery_rows):
            raise ValueError("delivery rows must be part of the verified selection")
        if not set(clipped) <= {memory_id for memory_id, _ in selected}:
            raise ValueError("clipped rows must be part of the verified selection")

        def admit(conn, expiry):
            bind = "SELECT zmem_passive.bind_session_v1(%s, %s, %s, %s, %s, %s, %s::uuid[])"
            scope = (principal, harness, session, namespace, identity[0], session_epoch)
            bound = self._fetch_json(conn, expiry, bind, (*scope, []))
            if bound.get("status") != "bound":
                return bound
            verified = self._fetch_json(
                conn, expiry,
                "SELECT zmem_passive.revalidate_v1(%s, %s, %s, %s, %s, %s, %s::jsonb)",
                (principal, namespace, *identity, json.dumps(selected_rows)),
            )
            if verified.get("status") != "verified":
                return verified
            result = verified
            if delivery_rows:
                result = self._fetch_json(
                    conn, expiry,
                    "SELECT zmem_passive.reserve_v1(%s, %s, %s, %s, %s::jsonb, %s)",
                    (principal, harness, session, namespace, json.dumps(delivery_rows), ttl_ms),
                )
                if "reservation" not in result:
                    return result
            if clipped:
                clipped_scope = (*scope[:-1], max(1, session_epoch))
                marked = self._fetch_json(conn, expiry, bind, (*clipped_scope, [UUID(mid) for mid in clipped]))
                if marked.get("status") != "bound":
                    raise AuthorityUnavailable("PostgreSQL passive session changed during admission")
            return result

        return await self._request(admit, budget_s, settle_commit=True)

    async def clear_session(
        self, principal: str, harness: str, session: str, namespace: str,
        *, terminal: bool, budget_s: float | None,
    ) -> dict:
        return await self._request(
            lambda conn, expiry: self._fetch_json(
                conn, expiry, "SELECT zmem_passive.clear_session_v1(%s, %s, %s, %s, %s, %s)",
                (principal, harness, session, namespace, terminal, self._bound_instance),
            ),
            budget_s, settle_commit=True,
        )
