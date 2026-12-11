"""Run one #557 PostgreSQL contract inside a fresh hosted CI service."""

from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path

import psycopg


_TESTS = {
    "transactions": "run_557_pg_transactions.py",
    "projection": "run_557_pg_projection.py",
    "writers": "run_557_pg_writers.py",
    "gateway": "run_557_pg_gateway.py",
}


def main() -> None:
    if os.environ.get("CI") != "true" or len(sys.argv) != 2 or sys.argv[1] not in _TESTS:
        raise SystemExit("this check requires a fresh PostgreSQL CI service and a named contract")
    port = int(os.environ["ZMEM557_PG_CI_PORT"])
    if not 1024 <= port <= 65535:
        raise SystemExit("expected an ephemeral host port for the PostgreSQL CI service")
    password = os.environ["ZMEM557_PG_CI_PASSWORD"]

    if sys.argv[1] == "gateway":
        ssl_options = {
            "sslmode": "verify-full",
            "sslrootcert": os.environ["ZMEM557_PG_CI_CA"],
        }
    else:
        ssl_options = {"sslmode": "disable"}

    def connect(user: str, secret: str):
        return psycopg.connect(
            host="127.0.0.1", port=port, user=user, dbname="postgres", password=secret,
            autocommit=True, connect_timeout=8, **ssl_options,
            options="-c statement_timeout=8000",
        )

    test = Path(__file__).with_name(_TESTS[sys.argv[1]])
    with connect("zmem_ci", password) as owner:
        assert owner.execute("SELECT current_database(), session_user, system_user").fetchone() == (
            "postgres", "zmem_ci", "scram-sha-256:zmem_ci",
        )
        if sys.argv[1] == "gateway":
            import tempfile

            fixture = {
                "port": port,
                "ca": os.environ["ZMEM557_PG_CI_CA"],
            }
            with tempfile.TemporaryDirectory(prefix="zmem557-pg-gateway-") as scratch:
                fixture.update({
                    "scratch": scratch,
                    "writer_count": 8,
                    "projection_rows": 128,
                })
                runpy.run_path(str(test))["run"](owner, fixture)
        else:
            runpy.run_path(str(test))["run"](owner, connect)


if __name__ == "__main__":
    main()
