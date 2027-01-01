"""Exercise the Go JobStore on the disposable PG17 supplied by check-adapters.py."""

from __future__ import annotations

import os
import select
import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
PSQL = [
    "docker", "exec", "-i", os.environ["PG_CONTAINER"], "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
    "-U", os.environ["PGUSER"], "-d", os.environ["PGDATABASE"],
]


def equal(actual: object, expected: object) -> None:
    if actual != expected:
        raise AssertionError(f"expected {expected!r}, got {actual!r}")


def sql(statement: str) -> str:
    return subprocess.check_output(PSQL, input=statement, text=True, timeout=12).strip()


def worker(mode: str) -> str:
    return subprocess.check_output(
        [HERE / "dist/flick-main"], env={**os.environ, "JOBS_MODE": mode}, text=True, timeout=15
    ).strip()


@contextmanager
def held(statement: str, marker: str) -> Iterator[None]:
    # A single result row is the barrier: do not launch the contender until A owns the lock.
    with subprocess.Popen(PSQL, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as conn:
        assert conn.stdin is not None and conn.stdout is not None
        try:
            conn.stdin.write("BEGIN; SET LOCAL idle_in_transaction_session_timeout = '25s'; " + statement + "\n")
            conn.stdin.flush()
            if not select.select([conn.stdout], [], [], 10)[0]:
                raise TimeoutError("lock acquisition")
            equal(conn.stdout.readline().strip(), marker)
            yield
            conn.stdin.write("COMMIT;\n")
            conn.stdin.close()
            equal(conn.wait(timeout=5), 0)
        finally:
            if conn.poll() is None:
                conn.kill()
                conn.wait(timeout=5)


def competing_claims() -> None:
    equal(worker("seed"), "seeded")
    sql("ALTER SEQUENCE void_jobs_lease_seq RESTART WITH 9007199254740993;")
    with held("SELECT job_id FROM void_jobs_records WHERE job_id='z-first' FOR UPDATE;", "z-first"):
        equal(worker("second"), "skipped")
        equal(sql("SELECT job_id,phase,attempts FROM void_jobs_records ORDER BY enqueue_seq"),
              "z-first|queued|0\na-second|leased|1")
    equal(worker("first"), "extended")
    equal(sql("SELECT worker_id,lease_token,leased_at,state_at,updated_at FROM void_jobs_records "
              "WHERE job_id='a-second'"), "worker-b|9007199254740993|100|125|105")
    equal(worker("reclaim"), "reclaimed")
    equal(sql("SELECT phase,attempts,worker_id,lease_token,leased_at,state_at,updated_at "
              "FROM void_jobs_records WHERE job_id='a-second'"),
          "leased|2|worker-c|9007199254740995|125|135|125")


def in_flight_claim() -> None:
    equal(worker("race-seed"), "ready")
    # Pause the first real claim after writing its lease but before commit.
    sql("""
        CREATE FUNCTION hold_claim() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(399);
            RETURN NEW;
        END $$;
        CREATE TRIGGER hold_head AFTER UPDATE ON void_jobs_records
        FOR EACH ROW WHEN (NEW.job_id = 'head') EXECUTE FUNCTION hold_claim();
    """)
    leases = ("SELECT job_id,phase,attempts,worker_id FROM void_jobs_records "
              "WHERE queue_name='parallel' ORDER BY enqueue_seq")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with held("SELECT 'held' FROM pg_advisory_xact_lock(399);", "held"):
            first = pool.submit(worker, "worker-a")
            sql("""
                SET statement_timeout = '5s';
                DO $$ BEGIN LOOP
                    EXIT WHEN EXISTS (SELECT FROM pg_locks WHERE locktype='advisory'
                                      AND objid=399 AND NOT granted);
                END LOOP; END $$;
            """)
            equal(worker("worker-b"), "tail")
            equal(sql(leases), "head|queued|0|\ntail|leased|1|worker-b")
        equal(first.result(), "head")
    equal(sql(leases), "head|leased|1|worker-a\ntail|leased|1|worker-b")
    sql("DROP TRIGGER hold_head ON void_jobs_records; DROP FUNCTION hold_claim()")


def concurrent_dedup() -> None:
    with ThreadPoolExecutor(max_workers=2) as pool:
        with held("LOCK TABLE void_jobs_records IN SHARE MODE; SELECT 'held';", "held"):
            contenders = [pool.submit(worker, name) for name in ("left", "right")]
            # Both independent transactions must be inside the insert before either can finish.
            sql("""
                SET statement_timeout = '6s';
                DO $$ BEGIN LOOP
                    EXIT WHEN (SELECT count(DISTINCT pid) FROM pg_locks
                               WHERE relation='void_jobs_records'::regclass
                                 AND mode='RowExclusiveLock' AND NOT granted) = 2;
                END LOOP; END $$;
            """)
        outcomes = [future.result() for future in contenders]
    winner = sql("SELECT job_id FROM void_jobs_records WHERE queue_name='dedup'")
    if winner not in {"left", "right"}:
        raise AssertionError("expected one deduplication winner")
    equal(outcomes, [f"{('new' if name == winner else 'existing')}:{winner}" for name in ("left", "right")])
    equal(worker("other"), "isolated")
    equal(sql("SELECT queue_name,job_id,payload::json->>'message' FROM void_jobs_records "
              "WHERE idem_key='key' ORDER BY queue_name"), f"dedup|{winner}|{winner}\nelsewhere|job-2|job-1")


def lifecycle() -> None:
    equal(worker("ordering"), "ordered")
    equal(worker("runner"), "ran")
    equal(sql("SELECT phase,attempts FROM void_jobs_records WHERE job_id='run'"), "succeeded|1")
    equal(worker("reconcile"), "resolved")
    equal(worker("retry"), "swept")
    equal(sql("SELECT job_id,phase,attempts,state_at,reason,lease_token FROM void_jobs_records "
              "WHERE job_id IN ('a','manual','retry') ORDER BY job_id"),
          "a|dead|1|111|stopped|\nmanual|succeeded|2|1004||\nretry|dead|2|118.5|lease expired after max attempts|")


def limits() -> None:
    equal(worker("bounds"), "inserted")
    sql("UPDATE void_jobs_records SET job_id=' bounds ' WHERE job_id='bounds'")
    lease = "SELECT phase,attempts,lease_token FROM void_jobs_records WHERE job_id=' bounds '"
    equal(worker("malformed-claim"), "rejected")
    equal(sql(lease), "queued|0|")
    sql("UPDATE void_jobs_records SET payload='{}' WHERE job_id=' bounds '")
    equal(worker("malformed-claim"), "rejected")
    equal(sql(lease), "queued|0|")
    sql("UPDATE void_jobs_records SET job_id='bounds' WHERE job_id=' bounds '")
    equal(worker("broken-payload"), "invalid payload")
    equal(sql("SELECT phase,attempts,lease_token FROM void_jobs_records WHERE job_id='bounds'"), "queued|0|")
    sql("""UPDATE void_jobs_records SET payload='{"message":"bounds"}', attempts=1000000000
           WHERE job_id='bounds'""")
    equal(worker("overflow"), "overflow")
    equal(sql("SELECT attempts FROM void_jobs_records WHERE job_id='bounds'"), "1000000000")
    sql("UPDATE void_jobs_records SET attempts=0 WHERE job_id='bounds'; "
        "ALTER SEQUENCE void_jobs_lease_seq RESTART WITH 9223372036854775807;")
    equal(worker("last"), "9223372036854775807")
    equal(worker("exhausted"), "database:2200H")
    equal(sql("SELECT phase,attempts,lease_token FROM void_jobs_records WHERE job_id='bounds'"),
          "leased|1|9223372036854775807")
    sql("ALTER TABLE void_jobs_records RENAME TO inaccessible")
    equal(worker("broken-lookup"), "database:42P01")


def main() -> None:
    for args in (["install", "--locked"], ["fmt", "--check"], ["check", "--warnings-as-errors"],
                 ["build", "--target", "go", "--warnings-as-errors"]):
        subprocess.run(["flick", "--offline", *args], cwd=HERE, check=True, timeout=150)
    equal(worker("migrate"), "migrated")
    equal(worker("migrate"), "migrated")
    competing_claims()
    in_flight_claim()
    concurrent_dedup()
    lifecycle()
    limits()
    print("jobs-pg: locked-head progress, fencing, concurrent dedup, lifecycle, rollback and bounds passed")


if __name__ == "__main__":
    main()
