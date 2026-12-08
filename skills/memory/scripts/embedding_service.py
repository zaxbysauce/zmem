"""Own an opt-in foreground embedding worker outside transient hook trees."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import errno
import json
import math
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time

import embedding_client as client
import embedding_protocol as wire
from embedding_runtime_dir import RuntimeDirectory

POLL_SECONDS = 0.1
DRAIN_SECONDS = 4.0
REAP_SECONDS = 2.0
MAX_BACKOFF = 2.0
WORKER = Path(__file__).with_name("embedding_worker.py")


def control_path() -> Path:
    runtime = client.runtime_path()
    return runtime.with_name(runtime.name + ".supervisor")


def _endpoint(directory=None, *, deadline=None):
    request_deadline = time.monotonic() + client.REQUEST_TIMEOUT
    if deadline is not None:
        request_deadline = min(request_deadline, deadline)
    return client._load_endpoint(request_deadline, directory)


def _worker_status(endpoint, *, deadline=None):
    options = {} if deadline is None else {"deadline": deadline}
    try:
        return {"status": "ready", **client.request("lifecycle-status", endpoint=endpoint, **options)}
    except client.WorkerError as exc:
        if exc.code != "invalid-request":
            raise
    # An older authenticated peer may only implement manual status.
    try:
        manifest = client.request("status", endpoint=endpoint, **options)
    except client.WorkerManifestError as exc:
        raise client.WorkerError("incompatible") from exc
    return {"status": "manual", "manifest": manifest}


def status(*, deadline=None):
    try:
        if deadline is None:
            return _worker_status(_endpoint())
        return _worker_status(_endpoint(deadline=deadline), deadline=deadline)
    except TimeoutError:
        return {"status": "unavailable"}
    except client.WorkerError as exc:
        if exc.code == "incompatible":
            return {"status": "incompatible"}
        if exc.code == "worker-unavailable":
            return {"status": "unavailable"}
        return {"status": "unavailable", "reason": exc.code}


def _serve_control(listener, key, stopping):
    while not stopping.is_set():
        try:
            peer, _ = listener.accept()
        except TimeoutError:
            continue
        except OSError:
            return
        try:
            with peer:
                deadline = time.monotonic() + client.REQUEST_TIMEOUT
                body, session, deadline = wire.receive_request(peer, key, deadline)
                rid = body.get("id")
                if not isinstance(rid, str) or not 0 < len(rid) <= 64:
                    continue
                if body.get("op") != "stop" or set(body) != {"id", "op", "deadline"}:
                    wire.send_response(peer, session, {"id": rid, "error": "invalid-request"}, deadline)
                    continue
                try:
                    wire.send_response(peer, session, {"id": rid, "result": {"stopping": True}}, deadline)
                finally:
                    stopping.set()
        except (OSError, wire.ProtocolError, UnicodeError):
            continue


def _close_child(proc, endpoint):
    # Lifetime ownership comes from Popen, never from a discovered PID.
    # EOF closes admission and lets accepted work drain.
    proc.stdin.close()
    try:
        proc.wait(timeout=DRAIN_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=REAP_SECONDS)
    if endpoint is not None:
        port, key = endpoint
        try:
            with RuntimeDirectory(client.runtime_path(), lock_existing=True) as runtime:
                runtime.discard_stale({"port": port, "secret": key.hex()})
        except OSError:
            # Another worker may already hold the lock. Never evict it.
            pass


def _run_worker(idle, ready, stopping):
    generation = secrets.token_hex(16)
    proc = subprocess.Popen(
        [sys.executable, str(WORKER), "serve", "--idle-seconds", str(idle),
         "--generation", generation, "--owned-stdin"],
        stdin=subprocess.PIPE,
    )
    owned_endpoint = None
    try:
        deadline = time.monotonic() + ready
        while not stopping.is_set() and time.monotonic() < deadline and proc.poll() is None:
            try:
                endpoint = _endpoint()
                state = _worker_status(endpoint)
            except client.WorkerError as exc:
                if exc.code == "incompatible":
                    return "peer-won"
                stopping.wait(POLL_SECONDS)
                continue
            except TimeoutError:
                stopping.wait(POLL_SECONDS)
                continue
            if state.get("generation") == generation and state.get("worker_pid") == proc.pid:
                owned_endpoint = endpoint
                break
            # An independent manual start won the actual worker lock.
            return "peer-won"
        if owned_endpoint is None:
            return "stopped" if stopping.is_set() else "retry"
        while not stopping.wait(POLL_SECONDS):
            code = proc.poll()
            if code is not None:
                return "stopped" if code == 0 else "retry"
        return "stopped"
    finally:
        _close_child(proc, owned_endpoint)


def _serve_managed(runtime, idle, ready, restart_limit):
    stopping = threading.Event()
    key = secrets.token_bytes(32)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        listener.settimeout(POLL_SECONDS)
        runtime.publish({"port": listener.getsockname()[1], "secret": key.hex()})
        control = threading.Thread(target=_serve_control, args=(listener, key, stopping), daemon=True)
        started = False
        try:
            control.start()
            started = True
            for attempt in range(restart_limit + 1):
                if stopping.is_set():
                    return 0
                outcome = _run_worker(idle, ready, stopping)
                if outcome == "stopped":
                    return 0
                if outcome == "peer-won":
                    return _report_existing()
                if attempt < restart_limit:
                    delay = min(MAX_BACKOFF, 0.2 * 2 ** attempt)
                    if stopping.wait(delay * (0.8 + 0.2 * secrets.randbelow(101) / 100)):
                        return 0
            print("[zmem] embedding-service=restart-limit", file=sys.stderr)
            return 1
        finally:
            stopping.set()
            listener.close()
            if started:
                control.join(timeout=client.REQUEST_TIMEOUT + POLL_SECONDS)
            runtime.remove()


def _report_existing(state=None):
    state = status() if state is None else state
    if state["status"] in ("ready", "manual"):
        print(json.dumps({**state, "status": "already-running"}, sort_keys=True))
        return 0
    reason = state.get("reason", state["status"])
    print(f"[zmem] embedding-service={reason}", file=sys.stderr)
    return 1


def _lock_is_held(exc):
    return exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK) or getattr(exc, "winerror", None) == 33


def _supervisor_is_active():
    try:
        # Probe the existing lock only. Never publish or take over here.
        with RuntimeDirectory(control_path(), lock_existing=True):
            return False
    except FileNotFoundError:
        return False
    except OSError as exc:
        if _lock_is_held(exc):
            return True
        raise


def _wait_for_existing(ready):
    deadline = time.monotonic() + ready
    state = {"status": "unavailable"}
    while time.monotonic() < deadline:
        state = status(deadline=deadline)
        if state["status"] != "unavailable" or "reason" in state:
            break
        if not _supervisor_is_active():
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(POLL_SECONDS, remaining))
    return _report_existing(state)


def supervise(idle, ready, restart_limit):
    with ExitStack() as stack:
        try:
            runtime = stack.enter_context(RuntimeDirectory(control_path(), create=True))
        except OSError as exc:
            if not _lock_is_held(exc):
                raise
            return _wait_for_existing(ready)
        # Recheck after taking the supervisor lock. Worker locking is still
        # necessary because old/manual launchers do not take the supervisor lock.
        state = status()
        if state != {"status": "unavailable"}:
            return _report_existing(state)
        return _serve_managed(runtime, idle, ready, restart_limit)


def stop_managed():
    directory = control_path()
    try:
        endpoint = _endpoint(directory)
    except client.WorkerError as exc:
        if exc.code == "worker-unavailable":
            return
        raise
    if client.request("stop", endpoint=endpoint) != {"stopping": True}:
        raise client.WorkerError("invalid-response")
    deadline = time.monotonic() + DRAIN_SECONDS + REAP_SECONDS + 1.0
    while time.monotonic() < deadline:
        try:
            # A new supervisor generation is out of scope for this request.
            if _endpoint(directory) != endpoint:
                return
        except client.WorkerError as exc:
            if exc.code == "worker-unavailable":
                return
            raise
        time.sleep(POLL_SECONDS)
    raise client.WorkerError("stop-deadline")


def _interval(value):
    number = float(value)
    if not math.isfinite(number) or not 0.1 <= number <= 86400:
        raise argparse.ArgumentTypeError("expected seconds between 0.1 and 86400")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("supervise")
    run.add_argument("--idle-seconds", type=_interval, default=300.0)
    run.add_argument("--ready-seconds", type=_interval, default=10.0)
    run.add_argument("--restart-limit", type=int, choices=range(6), default=2)
    sub.add_parser("status")
    sub.add_parser("stop")
    sub.add_parser("uninstall")
    args = parser.parse_args(argv)
    try:
        if args.action == "supervise":
            if args.ready_seconds > 60:
                run.error("--ready-seconds cannot exceed 60")
            return supervise(args.idle_seconds, args.ready_seconds, args.restart_limit)
        if args.action == "status":
            print(json.dumps(status(), sort_keys=True))
        else:
            stop_managed()
        return 0
    except KeyboardInterrupt:
        return 130
    except client.WorkerError as exc:
        print(f"[zmem] embedding-service={exc.code}", file=sys.stderr)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"[zmem] embedding-service=failed type={type(exc).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
