"""PostgreSQL 17 acceptance, run by scripts/check-adapters.py --only bus-pg."""

from __future__ import annotations

import os
import select
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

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
    equal(sql("select name from flick_migrations order by version"),
          "orders\nvoid_bus_v1\nobservation_gate\nvoid_bus_reservations_v2")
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


def upgrade_cases() -> None:
    # Separate database on the same disposable server: never reset the clean installation.
    sql("create database bus_upgrade")
    url = urlsplit(os.environ["DATABASE_URL"])._replace(path="/bus_upgrade").geturl()

    def legacy_sql(statement: str) -> str:
        return subprocess.check_output(
            [*PSQL[:-1], "bus_upgrade"], text=True, input=statement, timeout=TIMEOUT
        ).strip()

    def legacy_app(*args: str) -> str:
        return subprocess.check_output(
            [APP, *args], env={**os.environ, "DATABASE_URL": url}, text=True, timeout=TIMEOUT
        ).strip()

    equal(legacy_app("legacy"), "")
    legacy_sql("""
        insert into void_bus_outbox
          (event_id,topic,partition_key,occurred_at,envelope_attempt,payload,updated_at,
           state,version,attempts,reason,next_at,dispatched_to)
        select id,'legacy',id,1.25,1,'42',2.5,state,v,n,reason,due,owner from (values
          ('one','pending',1,0,'',0,''),
          ('two','retry',2,1,'later',103.5,''),
          ('three','ack',3,1,'',0,''),
          ('four','dead',4,2,'bad',0,''),
          ('five','uncertain',2,1,'lost',0,''),
          ('six','uncertain',2,1,'dispatch not settled',0,'billing')
        ) as old(id,state,v,n,reason,due,owner);
        insert into void_bus_processed values ('billing','three',2.5);
    """)
    history = "select * from void_bus_outbox order by seq; select * from void_bus_processed"
    before = legacy_sql(history)
    equal(legacy_app("upgrade"), "")
    equal(legacy_sql(history), before)
    equal(legacy_app("append", "legacy-held", "a", "six"), "")
    equal(legacy_app("guard", "legacy-held", "held"), "")
    equal(legacy_app("append", "legacy-mark", "b", "three"), "")
    equal(legacy_app("guard", "legacy-mark", "applied"), "")
    equal(legacy_app("batch", "legacy-mark", "forbidden"), "batch 0 0 0")
    equal(legacy_sql("select state,attempts from void_bus_outbox where topic='legacy-mark'"), "ack|0")
    equal(legacy_app("append", "upgraded", "p", "new"), "")
    equal(legacy_app("reserve", "upgraded"), "")
    equal(legacy_app("batch", "upgraded", "forbidden"), "batch 0 0 0")
    equal(legacy_app("resolve", "upgraded", "requeue"), "")
    equal(legacy_app("batch", "upgraded", "ack"), "handle new 9007199254740993 2\nbatch 1 0 0")


def batch_cases() -> None:
    append("provisional", "a", "savepoint")
    run("nested-batch", expect="batch 0 0 1")
    equal(sql("select state, attempts from void_bus_outbox where topic='provisional'"), "pending|0")
    run("batch", "provisional", "ack", expect="handle savepoint 9007199254740993 1\nbatch 1 0 0")
    append("batch", "a", "interrupt")
    run("reserve", "batch")
    sql("""
      do $$
      begin
        begin
          update void_bus_outbox set dispatched_to='' where topic='batch';
          raise exception 'missing reserved subscriber accepted';
        exception when check_violation then null; end;
        begin
          update void_bus_outbox set attempts=0 where topic='batch';
          raise exception 'zero reserved attempts accepted';
        exception when check_violation then null; end;
        begin
          update void_bus_outbox set state='pending' where topic='batch';
          raise exception 'pending retained reserved subscriber';
        exception when check_violation then null; end;
      end $$
    """)
    append("batch", "a", "behind")
    append("batch", "b", "independent")
    run("batch", "batch", "ack", expect="handle independent 9007199254740993 1\nbatch 1 1 0")
    idle("batch")
    equal(sql("""select state,version,attempts,dispatched_to from void_bus_outbox
                 where topic='batch' order by seq"""), "reserved|2|1|billing\npending|1|0|\nack|3|1|")
    run("resolve", "batch", "ack")
    equal(sql("select subscriber from void_bus_processed where event_id='interrupt'"), "billing")
    sent("batch", "behind")
    append("batch-limit", "a", "near-end")
    sql("update void_bus_outbox set version = 9223372036854775806 where topic='batch-limit'")
    run("batch", "batch-limit", "forbidden", expect="full")
    equal(sql("select state, attempts from void_bus_outbox where topic='batch-limit'"), "pending|0")


def batch_races() -> None:
    append("batch-race", "a", "owner")
    with ExitStack() as workers:
        with lock():
            worker = workers.enter_context(child(APP, "batch", "batch-race", "hold"))
            barrier(worker, "handle owner 9007199254740993 1\nbarrier")
            equal(sql("select state,attempts,version from void_bus_outbox where topic='batch-race'"),
                  "reserved|1|2")
            run("batch", "batch-race", "forbidden", expect="batch 0 0 0")
            # Deliberately break quiescence to exercise a stale owner's Ack.
            run("resolve", "batch-race", "requeue")
            run("reserve", "batch-race")
        finish(worker, "batch 0 0 1")
    equal(sql("select state,attempts,version from void_bus_outbox where topic='batch-race'"),
          "reserved|2|5")
    equal(sql("select count(*) from void_bus_processed where event_id='owner'"), "0")


def batch_failures() -> None:
    append("double", "a", "double-failure")
    sql("""alter table void_bus_processed add constraint reject_mark check (event_id <> 'double-failure');
           alter table void_bus_outbox add constraint reject_fence
             check (topic <> 'double' or state <> 'uncertain')""")
    run("batch", "double", "ack", expect="handle double-failure 9007199254740993 1\ndatabase")
    sql("""alter table void_bus_processed drop constraint reject_mark;
           alter table void_bus_outbox drop constraint reject_fence""")
    run("batch", "double", "forbidden", expect="batch 0 0 0")
    idle("double")
    equal(sql("select state,attempts,version from void_bus_outbox where topic='double'"), "reserved|1|2")
    equal(sql("select count(*) from void_bus_processed where event_id='double-failure'"), "0")
    append("double", "b", "double-failure")
    append("double", "b", "behind-duplicate")
    append("double", "c", "free-partition")
    run("batch", "double", "ack", expect="handle free-partition 9007199254740993 1\nbatch 1 1 0")
    equal(sql("select state,attempts from void_bus_outbox where topic='double' order by seq"),
          "reserved|1\npending|0\npending|0\nack|1")
    run("resolve", "double", "ack")
    equal(sql("select subscriber from void_bus_processed where event_id='double-failure'"), "billing")
    run("batch", "double", "ack", expect="handle behind-duplicate 9007199254740993 1\nbatch 1 0 0")
    equal(sql("select attempts from void_bus_outbox where topic='double' order by seq"), "1\n0\n1\n1")
    append("refused", "a", "refused")
    sql("""alter table void_bus_outbox add constraint reject_reservation
             check (topic <> 'refused' or state <> 'reserved')""")
    run("batch", "refused", "forbidden", expect="database")
    equal(sql("select state,attempts,version from void_bus_outbox where topic='refused'"), "pending|0|1")


def batch_event_guard() -> None:
    # Failed mark + saved fence, or saved mark + lost settlement. Either
    # owner takes precedence over dedup, across topics and after restart.
    for topic, failure, fenced, marks in (
        ("lost-mark", "void_bus_processed", "uncertain", "0"),
        ("lost-ack", "void_bus_outbox", "reserved", "1"),
    ):
        append(topic, "a", topic)
        reject = f"event_id <> '{topic}'"
        if failure == "void_bus_outbox":
            reject += " or state <> 'ack'"
        sql(f"alter table {failure} add constraint fixture_reject check ({reject})")
        run("batch", topic, "ack", expect=f"handle {topic} 9007199254740993 1\ndatabase")
        sql(f"alter table {failure} drop constraint fixture_reject")
        equal(sql(f"select state,dispatched_to from void_bus_outbox where topic='{topic}'"), f"{fenced}|billing")
        equal(sql(f"select count(*) from void_bus_processed where event_id='{topic}'"), marks)
        duplicate = f"{topic}-copy"
        append(duplicate, "b", topic)
        run("guard", duplicate, "held")
        idle(duplicate)
        append(duplicate, "b", f"{topic}-tail")
        append(duplicate, "c", f"{topic}-other")
        run("batch-one", duplicate, "billing", "ack",
            expect=f"handle {topic}-other 9007199254740993 1\nbatch 1 1 0")
        equal(sql(f"select state,attempts,version from void_bus_outbox where topic='{duplicate}' order by seq"),
              "pending|0|1\npending|0|1\nack|1|3")
        run("resolve", topic, "ack")
        run("batch-one", duplicate, "billing", "forbidden", expect="batch 0 0 0")
        equal(sql(f"select state,attempts from void_bus_outbox where topic='{duplicate}' order by seq"),
              "ack|0\npending|0\nack|1")

    append("guard-owner", "a", "cross-topic")
    append("guard-copy", "b", "cross-topic")
    append("guard-shipping", "b", "cross-topic")
    run("reserve", "guard-owner")
    run("guard", "guard-copy", "held")
    run("batch-one", "guard-shipping", "shipping", "ack",
        expect="handle cross-topic 9007199254740993 1\nbatch 1 0 0")
    run("resolve", "guard-owner", "requeue")
    run("batch-one", "guard-copy", "billing", "ack",
        expect="handle cross-topic 9007199254740993 1\nbatch 1 0 0")
    run("guard", "guard-owner", "applied")
    run("batch", "guard-owner", "forbidden", expect="batch 0 0 0")
    equal(sql("select subscriber from void_bus_processed where event_id='cross-topic' order by subscriber"),
          "billing\nshipping")

    # The key may be locked before any committed row shows an owner.
    append("competition", "a", "contested")
    append("competition", "b", "uncontested")
    with lock("select pg_advisory_xact_lock(1881172,hashtext('billing'||chr(31)||'contested'))"):
        run("batch-one", "competition", "billing", "ack",
            expect="handle uncontested 9007199254740993 1\nbatch 1 0 0")
    sent("competition", "contested")

    # An unrelated unique violation must not be interpreted as a busy event.
    append("unique", "a", "unique-dead")
    sent("unique", "unique-dead", "dead")
    append("unique", "b", "unique-failure")
    sql("""create unique index fixture_unique on void_bus_outbox (topic)
           where topic='unique' and state in ('dead','reserved')""")
    run("batch", "unique", "forbidden", expect="database")
    equal(sql("select state,attempts from void_bus_outbox where event_id='unique-failure'"), "pending|0")
    sql("drop index fixture_unique")

    append("malformed", "a", "clean")
    sql("update void_bus_outbox set event_id=' contested ' where topic='malformed'")
    run("batch", "malformed", "forbidden", expect="invalid_outbox_row")
    equal(sql("select state,attempts from void_bus_outbox where topic='malformed'"), "pending|0")


def exhausted_duplicate() -> None:
    # The final reservation is explicitly requeued. An unclaimed key is
    # exhausted, but a busy or already applied key needs no further attempt.
    append("exhausted", "b", "final-attempt")
    sql("update void_bus_outbox set attempts=999999999 where topic='exhausted'")
    run("reserve", "exhausted")
    run("resolve", "exhausted", "requeue")
    run("batch", "exhausted", "forbidden", expect="attempt_overflow")
    append("exhausted", "b", "tail")
    append("exhausted", "c", "free")
    append("final-owner", "a", "final-attempt")
    run("reserve", "final-owner")
    run("batch-one", "exhausted", "billing", "ack",
        expect="handle free 9007199254740993 1\nbatch 1 1 0")
    states = "select state,attempts,version from void_bus_outbox where topic='exhausted' order by seq"
    equal(sql(states), "pending|1000000000|4\npending|0|1\nack|1|3")
    run("resolve", "final-owner", "ack")
    run("batch-one", "exhausted", "billing", "forbidden", expect="batch 0 0 0")
    equal(sql(states), "ack|1000000000|5\npending|0|1\nack|1|3")


def stale_before_lock() -> None:
    append("replacement", "a", "replaced")
    sent("replacement", "replaced", "dead")
    # Keep the newer generation locked for the whole call. A stale request
    # must return StaleTransition without trying to acquire that row.
    env = {**os.environ, "DATABASE_URL": os.environ["DATABASE_URL"] + "&lock_timeout=1s"}
    with lock("select seq from void_bus_outbox where topic='replacement' for update"):
        result = subprocess.check_output([APP, "stale", "replacement"], env=env, text=True, timeout=TIMEOUT)
        equal(result, "")
    equal(sql("select state,attempts,version from void_bus_outbox where topic='replacement'"), "dead|1|3")


def external_ledger() -> None:
    append("from-ledger", "a", "prepaid")
    append("after-ledger", "b", "prepaid")
    row = "select state,attempts,version from void_bus_outbox where topic='from-ledger'"
    mark = "select subscriber,processed_at from void_bus_processed where event_id='prepaid'"
    run("external", "from-ledger")
    equal(sql(row), "ack|0|2")
    equal(sql(mark), "billing|111.5")
    run("guard", "after-ledger", "applied")
    run("relay", "after-ledger", "forbidden", "now", expect="deduplicated")
    equal(sql(mark), "billing|111.5")


def external_ledger_rollback() -> None:
    append("ledger-failure", "a", "rollback-dedup")
    for table, reject in (
        ("void_bus_outbox", "topic <> 'ledger-failure' or state <> 'ack'"),
        ("void_bus_processed", "event_id <> 'rollback-dedup'"),
    ):
        sql(f"alter table {table} add constraint reject_external check ({reject})")
        run("external", "ledger-failure", expect="database")
        sql(f"alter table {table} drop constraint reject_external")
        equal(sql("select state,attempts,version from void_bus_outbox where topic='ledger-failure'"), "pending|0|1")
        equal(sql("select count(*) from void_bus_processed where event_id='rollback-dedup'"), "0")


def admission_isolation() -> None:
    # Pin a snapshot before another connection commits and releases both
    # locks. Snapshot isolation must not turn its acknowledgement into a miss.
    append("snapshot-owner", "a", "snapshot-event")
    append("snapshot-copy", "b", "snapshot-event")
    with child(*PSQL) as reader:
        if reader.stdin is None:
            raise RuntimeError("no psql input")
        reader.stdin.write(
            b"begin isolation level repeatable read;\n"
            b"select count(*) from void_bus_processed where event_id='snapshot-event';\n"
            b"\\echo barrier\n")
        reader.stdin.flush()
        barrier(reader, "0\nbarrier")
        sent("snapshot-owner", "snapshot-event")
        finish(reader, "unsupported_isolation",
               b"insert into void_bus_admission(seq,version,attempts,state,subscriber) "
               b"select seq,version,attempts,state,'billing' from void_bus_outbox "
               b"where topic='snapshot-copy' returning verdict;\nrollback;\n")
    url = os.environ["DATABASE_URL"]
    for isolation in ("repeatable%20read", "serializable"):
        env = {**os.environ, "DATABASE_URL": url + "&default_transaction_isolation=" + isolation}
        output = subprocess.check_output(
            [APP, "batch", "snapshot-copy", "forbidden"], env=env, text=True, timeout=TIMEOUT)
        equal(output.strip(), "unsupported_isolation")
    equal(sql("select state,attempts,version from void_bus_outbox where topic='snapshot-copy'"), "pending|0|1")
    run("batch", "snapshot-copy", "forbidden", expect="batch 0 0 0")
    equal(sql("select state,attempts,version from void_bus_outbox where topic='snapshot-copy'"), "ack|0|2")


def store_cases() -> None:
    run("checks")
    equal(sql("select subscriber, processed_at from void_bus_processed where event_id='stale'"), "billing|11.5")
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
    upgrade_cases()
    batch_cases()
    batch_races()
    batch_failures()
    batch_event_guard()
    exhausted_duplicate()
    stale_before_lock()
    external_ledger()
    external_ledger_rollback()
    admission_isolation()
    parallel_cases()
    stale_worker()
    outcome_cases()
    failed_mark()
    store_cases()
    print("bus-pg: transaction, FIFO, crash fence, reconciliation, dedup and CAS passed")


if __name__ == "__main__":
    main()
