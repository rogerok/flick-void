#!/usr/bin/env python3
"""Run each Go adapter's integration driver in its own disposable environment."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from lifecycle import harness

ROOT = Path(__file__).resolve().parents[1]
ADAPTERS = ("db-pg", "bus-pg", "jobs-pg", "auth-pg", "mail-http")


def run_driver(adapter: str, **environment: str) -> None:
    print(f"Checking {adapter}", flush=True)
    subprocess.run(
        [sys.executable, f"tests/{adapter}/verify.py"],
        cwd=ROOT,
        env={**os.environ, **environment},
        timeout=300,
        check=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=ADAPTERS)
    args = parser.parse_args()
    for adapter in (args.only,) if args.only else ADAPTERS:
        if adapter == "mail-http":
            run_driver(adapter)
            continue
        image = os.environ.get("POSTGRES_IMAGE") or subprocess.check_output(
            ["just", "--evaluate", "POSTGRES_IMAGE"], cwd=ROOT, text=True
        ).strip()
        identity = harness.generate_run_identity(container_mode=adapter, container_prefix="void")
        with harness.disposable_postgres(postgres_image=image, identity=identity) as instance:
            if instance.pg.query_scalar_int("SHOW server_version_num") // 10000 != 17:
                raise harness.LifecycleError("adapter tests require PostgreSQL 17")
            url = harness.build_database_url_with_app_name(
                user=identity.pg_user,
                password=identity.pg_password,
                host=instance.host,
                port=instance.port,
                db=identity.pg_db,
                application_name=adapter,
            )
            run_driver(
                adapter,
                DATABASE_URL=url,
                PG_CONTAINER=instance.container_id,
                PGUSER=identity.pg_user,
                PGDATABASE=identity.pg_db,
            )


if __name__ == "__main__":
    main()
