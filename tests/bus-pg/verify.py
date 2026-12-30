"""PostgreSQL 17 acceptance, run by scripts/check-adapters.py --only bus-pg."""

from __future__ import annotations

import os
import select
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator

HERE = Path(__file__).resolve().parent
APP = str(HERE / "dist" / "flick-main")
PSQL = [
    "docker", "exec", "-i", os.environ["PG_CONTAINER"], "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
    "-h", "127.0.0.1", "-U", os.environ["PGUSER"], "-d", os.environ["PGDATABASE"],
]
TIMEOUT = 15


def equal(actual: object, expected: object) -> None:
    if actual != expected:
        raise AssertionError(f"expected {expected!r}, got {actual!r}")


def sql(statement: str) -> str:
    return subprocess.check_output(PSQL, text=True, input=statement, timeout=TIMEOUT).strip()


def run(*args: str, expect: str = "") -> None:
    output = subprocess.check_output([APP, *args], text=True, timeout=TIMEOUT)
    equal(output.strip(), expect)


@contextmanager
def child(*args: str) -> Iterator[subprocess.Popen[bytes]]:
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=TIMEOUT)


def barrier(proc: subprocess.Popen[bytes], expected: str) -> None:
    stream = proc.stdout
    if stream is None:
        raise RuntimeError("no output pipe")
    deadline = time.monotonic() + TIMEOUT
    data = b""
    while not data.endswith(b"barrier\n"):
        if not select.select([stream], [], [], max(0, deadline - time.monotonic()))[0]:
            raise TimeoutError("barrier not reached")
        chunk = os.read(stream.fileno(), 4096)
        if not chunk:
            raise RuntimeError(f"worker exited before barrier: {data!r}")
        data += chunk
    equal(data.decode().strip(), expected)


def finish(proc: subprocess.Popen[bytes], expected: str, command: bytes | None = None) -> None:
    output, _ = proc.communicate(command, timeout=TIMEOUT)
    equal(proc.returncode, 0)
    equal(output.decode().strip(), expected)


@contextmanager
def lock(statement: str = "select pg_advisory_xact_lock(710399)") -> Iterator[None]:
    with child(*PSQL) as controller:
        if controller.stdin is None:
            raise RuntimeError("no psql input")
        controller.stdin.write(f"begin;\n\\o /dev/null\n{statement};\n\\o\n\\echo barrier\n".encode())
        controller.stdin.flush()
        barrier(controller, "barrier")
        yield
        finish(controller, "", b"commit;\n")


def transaction_cases() -> None:
    run("migrate")
    equal(sql("select name from flick_migrations order by version"), "orders\nvoid_bus_v1\nobservation_gate")
    sql("alter sequence void_bus_seq restart with 9007199254740993")
    counts = "select (select count(*) from orders), (select count(*) from void_bus_outbox)"
    with ExitStack() as workers:
        with lock():
            first = workers.enter_context(child(APP, "write", "first", "hold"))
            barrier(first, "barrier")
            equal(sql(counts), "0|0")
            second = workers.enter_context(child(APP, "write", "second", "ok"))
            wait_for_blocked_append()
            equal(sql("select last_value from void_bus_seq"), "9007199254740993")
            equal(sql(counts), "0|0")
        finish(first, "1")
        finish(second, "2")
    equal(sql(counts), "2|2")
    equal(sql("""select o.label, b.event_id, b.seq, b.occurred_at, b.updated_at
                 from orders o join void_bus_outbox b on b.payload = o.id::text order by b.seq"""),
          "first|order-1|9007199254740993|100.12500000000001|100.25\n"
          "second|order-2|9007199254740994|100.12500000000001|100.25")
    run("write", "rejected", "reject", expect="aborted")
    run("write", "invalid", "invalid", expect="invalid")
    sql("alter table void_bus_outbox add constraint fixture_reject check (topic <> 'orders') not valid")
    run("write", "sql-failure", "sql-error", expect="refused")
    sql("alter table void_bus_outbox drop constraint fixture_reject")
    equal(sql(counts), "2|2")
    run("savepoint")
    equal(sql(counts), "3|3")
    equal(sql("select label from orders o join void_bus_outbox b on o.id::text = b.payload order by b.seq"),
          "first\nsecond\nouter")


def wait_for_blocked_append() -> None:
    sql("""set statement_timeout = '8s';
        do $$ begin loop
          perform pg_stat_clear_snapshot();
          exit when exists (select 1 from pg_stat_activity where datname = current_database()
            and wait_event = 'advisory' and query ilike '%insert%void_bus_outbox%');
        end loop; end $$;""")


def append(topic: str, key: str, event: str) -> None:
    run("append", topic, key, event)


def sent(topic: str, event: str, action: str = "ack", *, attempt: int = 1, clock: str = "now") -> None:
    run("relay", topic, action, clock, expect=f"handle {event} 9007199254740993 {attempt}\nsent")


def idle(topic: str) -> None:
    run("relay", topic, "forbidden", "now", expect="idle")


def parallel_cases() -> None:
    append("parallel", "a", "one")
    append("parallel", "a", "two")
    append("parallel", "b", "three")
    with lock("select seq from void_bus_outbox where event_id = 'one' for update"):
        sent("parallel", "three")
        idle("parallel")
    append("parallel", "c", "one")
    append("parallel", "d", "four")
    with lock(), child(APP, "relay", "parallel", "hold", "now") as worker:
        barrier(worker, "handle one 9007199254740993 1\nbarrier")
        equal(sql("select state, attempts, dispatched_to from void_bus_outbox where partition_key='a' and topic='parallel' order by seq"),
              "uncertain|1|billing\npending|0|")
        sent("parallel", "four")
        idle("parallel")
        worker.kill()
        worker.wait(timeout=TIMEOUT)
    idle("parallel")
    run("resolve", "parallel", "ack")
    sent("parallel", "two")
    run("relay", "parallel", "forbidden", "now", expect="deduplicated")
    equal(sql("select attempts from void_bus_outbox where topic='parallel' order by seq"), "1\n1\n1\n0\n1")
    equal(sql("select count(*) from void_bus_processed where subscriber='billing' and event_id='one'"), "1")


def stale_worker() -> None:
    append("race", "k", "late")
    with ExitStack() as workers:
        with lock():
            worker = workers.enter_context(child(APP, "relay", "race", "hold", "now"))
            barrier(worker, "handle late 9007199254740993 1\nbarrier")
            idle("race")
            # Deliberately violate the operator's quiescence precondition to
            # prove a stale response cannot settle the replacement generation.
            run("resolve", "race", "requeue")
        finish(worker, "stale")
    equal(sql("select state, attempts from void_bus_outbox where event_id='late'"), "pending|1")
    equal(sql("select count(*) from void_bus_processed where event_id='late'"), "0")


def outcome_cases() -> None:
    append("retry", "k", "head")
    append("retry", "k", "tail")
    sent("retry", "head", "retry")
    equal(sql("select next_at from void_bus_outbox where event_id='head'"), "102.75")
    idle("retry")
    sent("retry", "head", "uncertain", clock="due", attempt=2)
    idle("retry")
    run("resolve", "retry", "requeue")
    sent("retry", "head", "dead", attempt=3)
    sent("retry", "tail")
    equal(sql("select state, attempts from void_bus_outbox where topic='retry' order by seq"), "dead|3\nack|1")
    append("nested", "k", "nested")
    run("nested")
    sent("nested", "nested")
    append("corrupt", "k", "corrupt")
    sql("update void_bus_outbox set payload = 'invalid' where topic='corrupt'")
    run("relay", "corrupt", "forbidden", "now", expect="payload_decode")
    equal(sql("select state, attempts from void_bus_outbox where topic='corrupt'"), "pending|0")


def failed_mark() -> None:
    append("failure", "k", "mark-failure")
    sql("""alter table void_bus_processed add constraint fixture_mark_error
           check (event_id <> 'mark-failure')""")
    run("relay", "failure", "ack", "now", expect="handle mark-failure 9007199254740993 1\ndatabase")
    sql("alter table void_bus_processed drop constraint fixture_mark_error")
    equal(sql("select state, attempts from void_bus_outbox where topic='failure'"), "uncertain|1")
    equal(sql("select count(*) from void_bus_processed where event_id='mark-failure'"), "0")
    idle("failure")
    run("resolve", "failure", "ack")
    equal(sql("select count(*) from void_bus_processed where event_id='mark-failure'"), "1")


def store_cases() -> None:
    run("checks")
    equal(sql("select subscriber, processed_at from void_bus_processed where event_id='seen'"), "billing|1.25")
    append("dedup", "k", "seen")
    run("relay", "dedup", "forbidden", "now", expect="deduplicated")
    append("limits", "v", "last")
    sql("update void_bus_outbox set version = 9223372036854775805 where event_id='last'")
    sent("limits", "last")
    equal(sql("select version from void_bus_outbox where event_id='last'"), "9223372036854775807")
    append("limits", "v", "over")
    sql("update void_bus_outbox set version = 9223372036854775806 where event_id='over'")
    run("relay", "limits", "forbidden", "now", expect="full")
    equal(sql("select state, version from void_bus_outbox where event_id='over'"), "pending|9223372036854775806")
    sql("alter sequence void_bus_seq restart with 9223372036854775807")
    run("sequence")
    equal(sql("select seq from void_bus_outbox where topic='sequence'"), "9223372036854775807")


def main() -> None:
    for args in (["install", "--locked", "--offline"], ["fmt", "--check"],
                 ["build", "--offline", "--target", "go", "--warnings-as-errors"]):
        subprocess.run(["flick", *args], cwd=HERE, check=True, timeout=150)
    transaction_cases()
    parallel_cases()
    stale_worker()
    outcome_cases()
    failed_mark()
    store_cases()
    print("bus-pg: transaction, FIFO, crash fence, reconciliation, dedup and CAS passed")


if __name__ == "__main__":
    main()
