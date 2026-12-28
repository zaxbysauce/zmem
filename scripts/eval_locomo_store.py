"""Run isolated LoCoMo retrieval arms in private, throwaway zmem stores."""

from __future__ import annotations

import json
import os
import subprocess
import sqlite3
import sys
import tempfile
import time
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Optional


_STORE_SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
_FIXTURE_TIME = "2026-01-01T00:00:00Z"
_COMPARISON_ARMS = frozenset({"lexical", "hybrid", "matched", "multihop"})
_COMPARISON_ARM_CAP = 100
_COMPARISON_CANDIDATE_QUOTA = 5 * _COMPARISON_ARM_CAP
_MAX_WORKER_REPORT_BYTES = 8 * 1024 * 1024


def _turn_content(turn: dict) -> str:
    parts = [f"{turn['speaker']}: {turn['text']}"]
    if turn.get("session_date_time"):
        parts.insert(0, f"Session date: {turn['session_date_time']}")
    if turn.get("image_caption"):
        parts.append(f"Image caption: {turn['image_caption']}")
    return "\n".join(parts).strip()


def _peak_rss_mb() -> Optional[float]:
    """Peak resident memory of THIS arm process, in MiB (issue #558, C3).

    POSIX: ru_maxrss (KiB on Linux, bytes on macOS); Windows: GetProcessMemoryInfo PeakWorkingSetSize.
    None when the platform probe is unavailable (honest absence, never a
    fake zero)."""
    try:
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # ru_maxrss is bytes on macOS and KiB everywhere else.
        divisor = 1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0
        return round(peak / divisor, 3)
    except ImportError:
        pass
    try:
        import ctypes
        from ctypes import wintypes

        class _PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        # Issue #558 FC-3: 64-bit call needs explicit restype/argtypes and a
        # real process handle; a failed probe returns None (never a fake 0).
        psapi = ctypes.windll.psapi
        kernel32 = ctypes.windll.kernel32
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
        # Handle-returning APIs need an explicit HANDLE restype or a 64-bit
        # handle is truncated to a C int.
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        # GetCurrentProcess() is the constant pseudo-handle -1, valid for
        # GetProcessMemoryInfo without a call.
        if psapi.GetProcessMemoryInfo(
                wintypes.HANDLE(-1), ctypes.byref(pmc), pmc.cb):
            return round(pmc.PeakWorkingSetSize / (1024.0 * 1024.0), 3)
        handle_real = kernel32.OpenProcess(0x0400, False, os.getpid())
        if handle_real:
            try:
                if psapi.GetProcessMemoryInfo(
                        handle_real, ctypes.byref(pmc), pmc.cb):
                    return round(pmc.PeakWorkingSetSize / (1024.0 * 1024.0), 3)
            finally:
                kernel32.CloseHandle(handle_real)
    except Exception:  # noqa: BLE001
        pass
    return None


def _provider_token_env_names(config_path: str | None) -> list[str]:
    """Env var names the provider config designates as credentials.

    Best effort: an unreadable or malformed config yields no names (the
    provider layer reports the real configuration error itself)."""
    if not config_path:
        return []
    try:
        # Same bounded raw-bytes parse as managed_provider._json_file, so a
        # config the provider accepts (including a UTF-8 BOM) yields its names.
        with Path(config_path).open("rb") as config_file:
            data = config_file.read(32769)
        if len(data) > 32768:
            return []
        document = json.loads(data)
    except (OSError, ValueError, RecursionError):
        return []
    names: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "token_env" and isinstance(value, str) and value:
                    names.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(document)
    return names


def _unavailable_rerank_state(requested: bool) -> dict:
    return {
        "rerank_requested": requested,
        "rerank_enabled": False,
        "rerank_status": "not-run" if requested else None,
    }


def retrieve(
    history: list[dict], queries: list[dict], top_k: int, *,
    comparison_arm: str | None = None, token_budget: int | None = None,
    model_dir: str | None = None, embedding_profile: str | None = None,
    rerank: bool = False,
) -> list[dict] | dict:
    """Index dialogue turns and return ranked stable IDs for scoped questions.

    The evaluator calls this once in a fresh process. zmem freezes the store
    path and other configuration at import time, so reject a preloaded store.
    """
    if any(name in sys.modules for name in ("storelib", "embeddings")):
        raise RuntimeError("LoCoMo retrieval requires a fresh zmem process")
    if type(top_k) is not int or not 1 <= top_k <= 50:
        raise ValueError("top_k must be an integer between 1 and 50")
    if comparison_arm is not None and comparison_arm not in _COMPARISON_ARMS:
        raise ValueError(f"unknown comparison arm: {comparison_arm}")
    if comparison_arm is not None and (type(token_budget) is not int or token_budget <= 0):
        raise ValueError("comparison token_budget must be a positive integer")
    if (comparison_arm == "hybrid" and model_dir is None
            and embedding_profile not in (None, "fake", "managed")):
        # The fake profile needs no model artifacts; every real profile does
        # (issue #558 C3).
        return {
            "status": "unavailable",
            "unavailable_reason": (
                "hybrid retrieval requires --model-dir with a preinstalled minilm "
                "model; automatic downloads are disabled"
            ),
            **_unavailable_rerank_state(rerank),
            "observations": [],
            "candidate_quota": _COMPARISON_CANDIDATE_QUOTA,
            "latency_samples_ms": [],
        }

    with tempfile.TemporaryDirectory(prefix="zmem-locomo-store-") as directory:
        scratch = Path(directory)
        store = scratch / "store.sqlite"
        original_env = {key: value for key, value in os.environ.items() if key.startswith("ZMEM_")}
        # Issue #558 FC-1: the managed profile only registers when
        # ZMEM_PROVIDER_CONFIG is set; preserve it so --embedding-profile
        # managed is selectable end to end.
        provider_config_env = {key: value for key, value in os.environ.items()
                               if key == "ZMEM_PROVIDER_CONFIG"}
        # The provider config names the env var holding each remote
        # credential (token_env). A ZMEM_-prefixed name would be stripped
        # below and the provider would lose its credential, so carry exactly
        # the named variables across (names only; values are never logged).
        for name in _provider_token_env_names(
                provider_config_env.get("ZMEM_PROVIDER_CONFIG")):
            if name in original_env and name not in provider_config_env:
                provider_config_env[name] = original_env[name]
        for key in original_env:
            del os.environ[key]
        profile = "locomo-lexical-only"
        models_dir = str(scratch / "no-models")
        env_updates = dict(
            ZMEM_STORE=str(store),
            ZMEM_DATA=str(scratch),
            ZMEM_MODEL_AUTODOWNLOAD="0",
            ZMEM_MODELS_DIR=models_dir,
            # The library treats an unregistered profile as unavailable,
            # before probing native model dependencies.
            ZMEM_EMBED_PROFILE=profile,
            ZMEM_TRANSPORT_MODE="local",
            **provider_config_env,
        )
        if comparison_arm is not None:
            env_updates["ZMEM_INJECT_TOKEN_BUDGET"] = str(token_budget)
            for name in ("FTS", "VEC", "ENTITY", "GRAPH", "TEMPORAL"):
                env_updates[f"ZMEM_ARM_CAP_{name}"] = str(_COMPARISON_ARM_CAP)
            if comparison_arm in {"matched", "multihop"}:
                env_updates["ZMEM_MULTI_HOP_EVIDENCE"] = (
                    "matched" if comparison_arm == "matched" else "1"
                )
            if comparison_arm == "hybrid":
                # Issue #558 (C3/PC-2): the executed profile IS the reported
                # identity — the env this child pins is what the result
                # records, so a report label can never name a provider the
                # arm did not run. Registered profiles only, fail-closed.
                if embedding_profile is not None:
                    if embedding_profile not in ("fake", "managed") and model_dir is None:
                        return {
                            "status": "unavailable",
                            "unavailable_reason": (
                                f"profile {embedding_profile!r} requires "
                                "--model-dir with a preinstalled model; "
                                "automatic downloads are disabled"
                            ),
                            **_unavailable_rerank_state(rerank),
                            "observations": [],
                            "candidate_quota": _COMPARISON_CANDIDATE_QUOTA,
                            "latency_samples_ms": [],
                        }
                    profile = embedding_profile
                elif model_dir is not None:
                    # A model dir selects the real MiniLM artifacts.
                    profile = "minilm"
                else:
                    # Default: the artifact-free registered fake profile so a
                    # hermetic comparison still executes a distinct second
                    # identity (issue #558 C3).
                    profile = "fake"
                if profile == "managed":
                    # Issue #558 R5: the managed profile resolves through its
                    # provider configuration (ZMEM_PROVIDER_CONFIG), never a
                    # local model directory; it keeps the scratch placeholder
                    # the env dict already pinned.
                    pass
                elif profile != "fake":
                    models_dir = str(Path(model_dir).expanduser().resolve())
                    env_updates["ZMEM_MODELS_DIR"] = models_dir
                env_updates["ZMEM_EMBED_PROFILE"] = profile
                if rerank:
                    # Issue #558 AC3 (owner in-scope ruling 2026-12-10): the
                    # rerank arm scores the rendered final set through the
                    # shipped #125 seam in SHADOW mode (recorded, never
                    # promoted) with a generous budget so an enrolled remote
                    # reranker is not budget-killed.
                    env_updates["ZMEM_CROSS_ENCODER_SHADOW"] = "1"
                    env_updates["ZMEM_CROSS_ENCODER_BUDGET_MS"] = "60000"
        os.environ.update(env_updates)
        sys.path.insert(0, str(_STORE_SCRIPTS))
        try:
            if (comparison_arm == "hybrid" and embedding_profile is not None
                    and embedding_profile != "fake"):
                # Fail-closed profile admission (issue #558 C3); embed_profiles
                # needs the scripts dir on sys.path first. Inside the try so a
                # rejection still restores the caller's env and sys.path.
                from embed_profiles import profile_names

                if embedding_profile not in profile_names():
                    raise ValueError(
                        f"unknown embedding profile: {embedding_profile}")
            # Imports below must see the effective scratch configuration.
            from storelib import recall, schema, sync

            if schema.STORE_PATH.resolve() != store.resolve():
                raise RuntimeError("LoCoMo store configuration escaped the scratch directory")
            # Normal writes print a line per turn. The report owns stdout.
            with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink):
                with closing(schema.connect()) as conn:
                    schema.init_db(conn)
                    schema.migrate(conn)
                    expected: dict[str, tuple[str, str]] = {}
                    source = scratch / "turns.jsonl"
                    with source.open("w", encoding="utf-8", newline="\n") as fh:
                        for turn in history:
                            turn_id = turn["id"]
                            namespace = turn["namespace"]
                            content = _turn_content(turn)
                            if turn_id in expected:
                                raise ValueError(f"duplicate LoCoMo turn ID: {turn_id}")
                            expected[turn_id] = (namespace, content)
                            record = {
                                "id": turn_id, "namespace": namespace, "type": "fact",
                                "content": content, "confidence": 0.9, "signal": "test",
                                "valid_from": _FIXTURE_TIME, "ingestion_ts": _FIXTURE_TIME,
                            }
                            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                    # Strict import preserves source IDs and avoids add-time link generation.
                    if comparison_arm == "hybrid":
                        if profile in ("fake", "managed"):
                            # Issue #558 R1: the fake arm's rows must carry
                            # REAL fake-profile embeddings at write time; the
                            # managed arm embeds through its provider config
                            # the same way — the reported identity is the
                            # executed identity end to end (R5 delta).
                            os.environ["ZMEM_EMBED_PROFILE"] = profile
                            os.environ["ZMEM_MODELS_DIR"] = str(scratch / "no-models")
                        else:
                            os.environ["ZMEM_EMBED_PROFILE"] = "locomo-lexical-only"
                            os.environ["ZMEM_MODELS_DIR"] = str(scratch / "no-models")
                    rc = sync.cmd_ingest_jsonl_strict(
                        conn, in_path=str(source), source_ref=None, capture_mode="manual",
                    )
                    if rc:
                        raise RuntimeError(f"LoCoMo strict import failed with exit {rc}")
                    stored = {row["id"]: (row["namespace"], row["content"]) for row in conn.execute(
                        "SELECT id, namespace, content FROM memory WHERE superseded_at IS NULL"
                    )}
                    if stored != expected:
                        raise RuntimeError("LoCoMo strict import did not preserve all turn IDs and content")

                    if comparison_arm == "hybrid" and profile not in ("fake",):
                        # Keep ingestion deterministic and lexical, then use the
                        # store's existing re-embed batch path. Artifact-backed
                        # profiles pin the read-only model directory; the
                        # managed profile resolves through its provider
                        # configuration instead (issue #558 C3/R5). The fake
                        # profile skips this step: its ingest-time embeddings
                        # ARE its lane.
                        from embeddings import availability_status

                        os.environ["ZMEM_EMBED_PROFILE"] = profile
                        if profile == "managed":
                            os.environ.pop("ZMEM_MODELS_DIR", None)
                        else:
                            os.environ["ZMEM_MODELS_DIR"] = str(
                                Path(model_dir).expanduser().resolve()
                            )
                        model_status = availability_status()
                        if model_status.get("available") is not True:
                            reason = str(model_status.get("reason") or "unavailable")
                            return {
                                "status": "unavailable",
                                "unavailable_reason": (
                                    f"configured embedding model unavailable: {reason}; "
                                    "automatic downloads are disabled"
                                ),
                                **_unavailable_rerank_state(rerank),
                                "observations": [],
                                "candidate_quota": _COMPARISON_CANDIDATE_QUOTA,
                                "latency_samples_ms": [],
                            }
                        try:
                            if profile == "managed":
                                # Issue #558 R5: managed ingest defers vectors
                                # (managed_ingest), so rebuild them here through
                                # the provider backend — the --all --confirm form
                                # the store itself prescribes. The scratch store
                                # is this harness's own throwaway, so confirm
                                # needs no operator.
                                reembed_rc = recall.reembed_embeddings(
                                    conn, rebuild_all=True, profile="managed",
                                    confirm=True)
                            else:
                                reembed_rc = recall.reembed_embeddings(conn, batch=64)
                        except (OSError, RuntimeError, sqlite3.Error) as exc:
                            return {
                                "status": "unavailable",
                                "unavailable_reason": (
                                    "configured embedding vectors could not be prepared "
                                    f"({type(exc).__name__})"
                                ),
                                **_unavailable_rerank_state(rerank),
                                "observations": [],
                                "candidate_quota": _COMPARISON_CANDIDATE_QUOTA,
                                "latency_samples_ms": [],
                            }
                        if reembed_rc:
                            return {
                                "status": "unavailable",
                                "unavailable_reason": (
                                    f"{profile} re-embedding exited with status {reembed_rc}; "
                                    "automatic downloads are disabled"
                                ),
                                **_unavailable_rerank_state(rerank),
                                "observations": [],
                                "candidate_quota": _COMPARISON_CANDIDATE_QUOTA,
                                "latency_samples_ms": [],
                            }
                        embedded_count = conn.execute(
                            "SELECT COUNT(*) FROM memory "
                            "WHERE superseded_at IS NULL AND embedding IS NOT NULL"
                        ).fetchone()[0]
                        try:
                            vector_count = conn.execute(
                                "SELECT COUNT(*) FROM memory_vec"
                            ).fetchone()[0]
                        except sqlite3.OperationalError:
                            vector_count = 0
                        if embedded_count != len(expected) or vector_count != len(expected):
                            return {
                                "status": "unavailable",
                                "unavailable_reason": (
                                    f"{profile} vector coverage is incomplete: "
                                    f"{embedded_count}/{len(expected)} turns embedded, "
                                    f"{vector_count}/{len(expected)} vector rows available"
                                ),
                                **_unavailable_rerank_state(rerank),
                                "observations": [],
                                "candidate_quota": _COMPARISON_CANDIDATE_QUOTA,
                                "latency_samples_ms": [],
                            }

                    score_state = {"count": 0, "ids": [], "enabled": False}
                    if comparison_arm is not None:
                        original_compute_score = recall.compute_score

                        def observe_compute_score(row, *args, **kwargs):
                            if score_state["enabled"]:
                                score_state["count"] += 1
                                try:
                                    memory_id = row.get("id")
                                except AttributeError:
                                    try:
                                        memory_id = row["id"]
                                    except (KeyError, IndexError, TypeError):
                                        memory_id = None
                                if isinstance(memory_id, str):
                                    score_state["ids"].append(memory_id)
                            return original_compute_score(row, *args, **kwargs)

                        recall.compute_score = observe_compute_score

                    observations = []
                    latency_samples_ms = []
                    candidate_peak = 0
                    lexical_executions = 0
                    rendered_peak_tokens = 0
                    rerank_scored = 0
                    rerank_blocked_reason = None
                    if rerank and comparison_arm == "hybrid":
                        # FC-13 (final critic round 2): the rerank lane is a
                        # MANAGED-provider comparison feature. Without a
                        # configured managed reranker the local-scorer
                        # fallback could execute and report "executed" with
                        # no identity — refuse instead of mislabeling.
                        try:
                            from managed_provider import configured as _mpc

                            if _mpc("reranking") is None:
                                rerank_blocked_reason = "no-managed-reranker"
                        except Exception:  # noqa: BLE001
                            # FC-17: a config parse/validation failure is a
                            # different fact from an absent reranker stanza.
                            rerank_blocked_reason = "managed-reranker-config-error"
                    rerank_active = (bool(rerank) and comparison_arm == "hybrid"
                                     and rerank_blocked_reason is None)
                    rerank_reason = rerank_blocked_reason
                    rerank_query_reasons = {}
                    rerank_latency_samples_ms = []
                    reranked_by_query = {}
                    for query in queries:
                        namespace = query["namespace"]
                        envelope_output = StringIO()
                        if comparison_arm is not None:
                            score_state["count"] = 0
                            score_state["ids"] = []
                            score_state["enabled"] = True
                        with redirect_stdout(envelope_output):
                            try:
                                rows = recall.recall_memory(
                                    conn, query=query["question"], namespace=namespace, limit=top_k,
                                    hybrid=(comparison_arm == "hybrid"), no_mmr=True,
                                    link_hops=0, include_global=False,
                                    no_bump=True, no_telemetry=True, no_unfold=True, as_json=True,
                                )
                            finally:
                                if comparison_arm is not None:
                                    score_state["enabled"] = False
                        envelope = json.loads(envelope_output.getvalue())
                        retrieved = []
                        for row in rows:
                            mapped = stored.get(row["id"])
                            if mapped is None or mapped[0] != namespace or row["namespace"] != namespace:
                                raise RuntimeError(f"LoCoMo retrieval escaped sample scope for {query['id']}")
                            retrieved.append(row["id"])
                        observation = {
                            "id": query["id"], "retrieved_ids": retrieved,
                            "injection_filtered": envelope["omitted"],
                        }
                        if comparison_arm is not None:
                            candidate_ids = list(dict.fromkeys(score_state["ids"]))
                            for memory_id in candidate_ids:
                                mapped = stored.get(memory_id)
                                if mapped is None or mapped[0] != namespace:
                                    raise RuntimeError(
                                        f"LoCoMo scored candidates escaped sample scope for {query['id']}"
                                    )
                            passive_capture = {}
                            passive_started = time.perf_counter()
                            passive_rows = recall.recall_memory(
                                conn, query=query["question"], namespace=namespace, limit=top_k,
                                hybrid=(comparison_arm == "hybrid"), no_mmr=True,
                                link_hops=0, include_global=False,
                                no_bump=True, no_telemetry=True, no_unfold=True,
                                for_injection=True, as_json=True,
                                _capture=passive_capture,
                                _injection_budget_tokens=token_budget,
                            )
                            elapsed_ms = (time.perf_counter() - passive_started) * 1000.0
                            rendered_rows = passive_capture.get("results", passive_rows)
                            if not isinstance(rendered_rows, list):
                                raise RuntimeError(
                                    f"LoCoMo passive recall omitted rendered rows for {query['id']}"
                                )
                            rendered_tokens = passive_capture.get("budget_admission")
                            if type(rendered_tokens) is not int or rendered_tokens < 0:
                                raise RuntimeError(
                                    f"LoCoMo passive recall omitted charged budget for {query['id']}"
                                )
                            effective_budget = passive_capture.get("tokens_budget")
                            if effective_budget != token_budget or rendered_tokens > token_budget:
                                raise RuntimeError(
                                    f"LoCoMo passive recall violated the {token_budget}-token budget"
                                )
                            rendered_ids = []
                            for row in rendered_rows:
                                mapped = stored.get(row["id"])
                                if mapped is None or mapped[0] != namespace or row["namespace"] != namespace:
                                    raise RuntimeError(
                                        f"LoCoMo rendered rows escaped sample scope for {query['id']}"
                                    )
                                rendered_ids.append(row["id"])
                            if rerank_active:
                                # Issue #558 AC3 (owner in-scope ruling): score
                                # the rendered final set through the shipped
                                # cross-encoder scorer DIRECTLY — the harness is
                                # a measurement context, so the re-ranked order
                                # is captured as a distinct comparison outcome
                                # (production lanes keep the recorded-not-
                                # promoted shadow boundary). The call's wall
                                # time joins this query's latency sample so p95
                                # is reranker-inclusive; the terminal reason and
                                # scored-row count state the execution truth
                                # (maybe_rerank degrades unconditionally and
                                # never raises).
                                rerank_rows = [
                                    {"id": row["id"], "content": stored[row["id"]][1]}
                                    for row in rendered_rows
                                ]
                                rerank_elapsed_ms = 0.0
                                if len(rerank_rows) < 2:
                                    scored_rows = rerank_rows
                                    rerank_reason = "trivial"
                                else:
                                    with recall._ce_capture_reason() as rerank_sink:
                                        rerank_started = time.perf_counter()
                                        scored_rows = recall._cross_maybe_rerank(
                                            query["question"], rerank_rows)
                                        rerank_elapsed_ms = (
                                            (time.perf_counter() - rerank_started) * 1000.0)
                                    rerank_reason = (rerank_sink[-1]
                                                     if rerank_sink else None)
                                # R8 (round 8): the outcome is tracked PER
                                # QUERY — a last-query-only reason would let a
                                # partial run masquerade as executed (earlier
                                # failures scored as empty retrievals) or
                                # discard earlier successes.
                                rerank_query_reasons[query["id"]] = rerank_reason
                                rerank_latency_samples_ms.append(rerank_elapsed_ms)
                                rerank_scored += (len(scored_rows)
                                                  if rerank_reason == "applied" else 0)
                                reranked_by_query[query["id"]] = [
                                    row["id"] for row in scored_rows]
                            arm_stats = envelope.get("arms", {})
                            fts_stats = arm_stats.get("fts", {}) if isinstance(arm_stats, dict) else {}
                            executions = fts_stats.get("executions", 1)
                            if type(executions) is not int or executions < 0:
                                executions = 1
                            observation.update(
                                candidate_ids=candidate_ids,
                                scored_candidates=score_state["count"],
                                rendered_ids=rendered_ids,
                                rendered_tokens=rendered_tokens,
                                lexical_executions=executions,
                            )
                            if rerank_active and rerank_reason in ("applied", "trivial"):
                                observation["reranked_ids"] = reranked_by_query.get(
                                    query["id"], [])
                            # R7: the per-query latency sample is
                            # reranker-inclusive — the scoring call's wall time
                            # joins the sample whenever the rerank lane ran.
                            query_latency_ms = elapsed_ms + (
                                rerank_elapsed_ms if rerank_active else 0.0)
                            observation["latency_ms"] = query_latency_ms
                            latency_samples_ms.append(query_latency_ms)
                            candidate_peak = max(candidate_peak, score_state["count"])
                            lexical_executions = max(lexical_executions, executions)
                            rendered_peak_tokens = max(rendered_peak_tokens, rendered_tokens)
                            if score_state["count"] > _COMPARISON_CANDIDATE_QUOTA:
                                raise RuntimeError(
                                    "LoCoMo candidate scoring exceeded the shared "
                                    f"{_COMPARISON_CANDIDATE_QUOTA}-candidate quota"
                                )
                        observations.append(observation)
                    if comparison_arm is None:
                        return observations
                    executed_marker = None
                    if profile == "managed":
                        try:
                            from managed_provider import selected_embedding as _sel

                            executed_marker = _sel().space.marker
                        except Exception:  # noqa: BLE001
                            executed_marker = None
                    configured_reranker = None
                    if rerank:
                        # R8: the configured identity is a CONFIG fact, kept
                        # separate from the executed reranker below.
                        try:
                            from managed_provider import reranker_descriptor as _rrd

                            configured_reranker = _rrd()
                        except Exception:  # noqa: BLE001
                            configured_reranker = None
                    if rerank and not rerank_active:
                        rerank_status = "not-run"
                        rerank_covered = 0
                        rerank_total = 0
                    elif rerank_active:
                        # R8 (round 8): aggregate the PER-QUERY outcomes —
                        # executed requires complete coverage; a mixed run is
                        # "partial" with the per-query reasons exposed, never
                        # judged by whichever query happened to run last.
                        rerank_covered = sum(
                            1 for reason in rerank_query_reasons.values()
                            if reason in ("applied", "trivial"))
                        rerank_total = len(rerank_query_reasons)
                        if rerank_total and rerank_covered == rerank_total:
                            rerank_status = "executed"
                            rerank_reason = "applied" if rerank_scored else "trivial"
                        elif rerank_covered == 0:
                            rerank_status = "unavailable"
                            rerank_reason = next(
                                (reason for reason in rerank_query_reasons.values()
                                 if reason is not None),
                                rerank_reason)
                        else:
                            rerank_status = "partial"
                            rerank_reason = "partial-coverage"
                    else:
                        rerank_status = None
                        rerank_covered = 0
                        rerank_total = 0
                    executed_reranker = (configured_reranker
                                         if rerank_status == "executed" and rerank_scored
                                         else None)
                    return {
                        "status": "available",
                        "observations": observations,
                        "candidate_quota": _COMPARISON_CANDIDATE_QUOTA,
                        # Issue #558 (C3): identity + per-arm costs. The
                        # profile here is the env this arm actually pinned
                        # (executed identity); transfer/setup bytes and
                        # peak RSS are the arm's own cost facts.
                        "embedding_profile": profile,
                        # The fake profile yields placeholder vectors, not a
                        # semantic ranking; flag it so reports are not read
                        # as a semantic comparison.
                        "semantic": comparison_arm == "hybrid" and profile != "fake",
                        "space_marker": executed_marker,
                        "rerank_requested": rerank,
                        "rerank_enabled": rerank_active,
                        "rerank_status": rerank_status,
                        "rerank_reason": rerank_reason,
                        "rerank_query_reasons": dict(rerank_query_reasons),
                        "rerank_covered_queries": rerank_covered,
                        "rerank_total_queries": rerank_total,
                        "reranker": executed_reranker,
                        "reranker_configured": configured_reranker,
                        "rerank_scored": rerank_scored,
                        "rerank_latency_samples_ms": rerank_latency_samples_ms,
                        "ingest_bytes": source.stat().st_size,
                        "setup_bytes": (
                            (Path(models_dir) / "minilm.onnx").stat().st_size
                            if profile == "minilm"
                            and (Path(models_dir) / "minilm.onnx").is_file()
                            else 0
                        ),
                        "peak_rss_mb": _peak_rss_mb(),
                        "resources": {
                            "candidate_quota": _COMPARISON_CANDIDATE_QUOTA,
                            "lexical_executions": lexical_executions,
                            "candidate_peak": candidate_peak,
                            "rendered_peak_tokens": rendered_peak_tokens,
                        },
                        "latency_samples_ms": latency_samples_ms,
                    }
        finally:
            sys.path.remove(str(_STORE_SCRIPTS))
            for key in tuple(os.environ):
                if key.startswith("ZMEM_"):
                    del os.environ[key]
            os.environ.update(original_env)


def retrieve_comparison_arm(
    history: list[dict], queries: list[dict], top_k: int, token_budget: int, *,
    arm: str, model_dir: str | None = None,
    embedding_profile: str | None = None,
    rerank: bool = False,
) -> dict:
    """Run one comparator arm in a clean interpreter and throwaway store."""
    if arm not in _COMPARISON_ARMS:
        raise ValueError(f"unknown comparison arm: {arm}")
    if (arm == "hybrid" and model_dir is None
            and embedding_profile not in (None, "fake", "managed")):
        return {
            "status": "unavailable",
            "unavailable_reason": (
                "hybrid retrieval requires --model-dir with a preinstalled minilm "
                "model; automatic downloads are disabled"
            ),
            **_unavailable_rerank_state(rerank),
            "observations": [],
        }
    payload = {
        "history": history,
        "queries": queries,
        "top_k": top_k,
        "token_budget": token_budget,
        "arm": arm,
        "model_dir": model_dir,
        "embedding_profile": embedding_profile,
        "rerank": rerank,
    }
    script = Path(__file__).resolve()
    with tempfile.TemporaryDirectory(prefix="zmem-locomo-arm-") as directory:
        scratch = Path(directory)
        input_path = scratch / "worker-input.json"
        output_path = scratch / "worker-output.json"
        input_path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        with output_path.open("wb") as output:
            try:
                completed = subprocess.run(
                    [
                        sys.executable, "-B", "-X", "utf8", str(script),
                        "--comparison-worker", str(input_path),
                    ],
                    cwd=str(script.parents[1]),
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    timeout=300,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"LoCoMo {arm} comparison worker timed out after {exc.timeout} seconds"
                ) from exc
        if completed.returncode:
            raise RuntimeError(
                f"LoCoMo {arm} comparison worker exited with status {completed.returncode}"
            )
        if output_path.stat().st_size > _MAX_WORKER_REPORT_BYTES:
            raise RuntimeError("LoCoMo comparison worker report exceeded 8 MiB")
        result = json.loads(output_path.read_text(encoding="utf-8"))
        if isinstance(result, dict) and result.get("status") == "error":
            raise RuntimeError(str(result.get("error") or "comparison worker failed"))
        if not isinstance(result, dict) or result.get("status") not in {"available", "unavailable"}:
            raise RuntimeError("LoCoMo comparison worker returned an invalid report")
        return result


def _comparison_worker(input_path: Path) -> int:
    try:
        payload = json.loads(input_path.read_text(encoding="utf-8"))
        result = retrieve(
            payload["history"], payload["queries"], payload["top_k"],
            comparison_arm=payload["arm"], token_budget=payload["token_budget"],
            model_dir=payload.get("model_dir"),
            embedding_profile=payload.get("embedding_profile"),
            rerank=bool(payload.get("rerank")),
        )
        if not isinstance(result, dict):
            raise RuntimeError("comparison worker produced no metrics")
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > _MAX_WORKER_REPORT_BYTES:
            raise RuntimeError("LoCoMo comparison worker report exceeded 8 MiB")
        print(encoded)
        return 0
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "error": f"{type(exc).__name__}: {exc}"}))
        return 0


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--comparison-worker":
    raise SystemExit(_comparison_worker(Path(sys.argv[2])))
