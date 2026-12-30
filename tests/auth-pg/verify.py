"""Real, cross-process PostgreSQL checks for the Go throttle adapter."""

from __future__ import annotations

import base64
import hmac
import json
import os
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator

HERE = Path(__file__).resolve().parent
BIN = HERE / "dist/flick-main"
TABLE = "void_auth_throttle_buckets"
IP, OTHER_IP = "192.0.2.41", "192.0.2.42"
NAME, OTHER_NAME = "private@example.invalid", "another@example.invalid"
SECRET = b"fixture-only-independent-secret-1234"
CONTAINER = os.environ["PG_CONTAINER"]
PSQL = [
    "docker", "exec", "-i", CONTAINER, "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
    "-U", os.environ["PGUSER"], "-d", os.environ["PGDATABASE"],
]


def equal(actual: object, expected: object, case: str) -> None:
    if actual != expected:
        raise AssertionError(f"{case}: expected {expected!r}, got {actual!r}")


def private(text: str) -> None:
    for value in (IP, OTHER_IP, NAME, OTHER_NAME, SECRET.decode(), "fixture-password",
                  "fixture-wrong", "fixture-hash", "private-error", "$pbkdf2-"):
        if value in text:
            raise AssertionError("private value in diagnostic or persistence boundary")


def sql(statement: str) -> str:
    return subprocess.check_output(PSQL, input=statement, text=True, timeout=8).strip()


def digest(key: str) -> str:
    data = hmac.digest(SECRET, key.encode(), "sha256")
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


CLIENT = digest(f"client:ip4:{IP}")
ACCOUNT = digest(f"account:{NAME}")
PAIR = digest(f"pair:{len('ip4:' + IP)}:ip4:{IP}:{NAME}")


def rows() -> dict[str, list[float | None]]:
    text = sql(f"SELECT row_to_json(b) FROM {TABLE} b")
    private(text)
    result = {}
    for line in text.splitlines():
        item = json.loads(line)
        result[item["bucket"]] = [item[k] for k in ("failures", "last_failed_at", "blocked_until", "expires_at")]
    return result


@contextmanager
def start(*args: str) -> Iterator[subprocess.Popen[str]]:
    with subprocess.Popen([BIN, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def finish(proc: subprocess.Popen[str]) -> list[str]:
    out, err = proc.communicate(timeout=18)
    private(out + err)
    if "private-driver" in out + err:
        raise AssertionError("raw server diagnostic reached consumer")
    equal(proc.returncode, 0, "consumer exit status")
    equal(err, "", "unexpected consumer diagnostic")
    return out.strip().splitlines()


def invoke(*args: str) -> list[str]:
    with start(*args) as proc:
        return finish(proc)


def request(mode: str, shape: str = "all", now: str = "100.25") -> list[str]:
    return invoke(mode, shape, IP, NAME, now)


def waiting(fragment: str, count: int) -> None:
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        observed = sql(f"""
            SELECT count(*) FROM pg_stat_activity WHERE application_name = 'auth-pg'
              AND wait_event = 'advisory' AND query LIKE '%{fragment}%'
        """)
        if int(observed) == count:
            return
    raise AssertionError(f"did not observe {count} blocked {fragment} calls")


@contextmanager
def barrier() -> Iterator[None]:
    # Hold a different lock from the adapter's locks. The verifier takes this
    # lock on its existing transaction connection; pg_locks is the handshake.
    with subprocess.Popen(PSQL, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True) as owner:
        try:
            if owner.stdin is None:
                raise AssertionError("missing psql input")
            owner.stdin.write("SELECT pg_advisory_lock(7199, 41);\n")
            owner.stdin.flush()
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                if sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=7199 AND objid=41 AND granted") == "1":
                    yield
                    return
            raise AssertionError("gate acquisition failed")
        finally:
            owner.communicate(timeout=5)
            equal(owner.returncode, 0, "gate release")


def burst(shape: str, peer: str, account: str, contenders: int) -> None:
    sql(f"TRUNCATE {TABLE}")
    with ExitStack() as stack:
        with barrier():
            held = "held-unknown" if shape == "account" else "held"
            first = stack.enter_context(start(held, shape, IP, NAME, "100.25"))
            waiting("auth_pg_gate", 1)
            others = [stack.enter_context(start("unknown", shape, peer, account, "100.25")) for _ in range(contenders)]
            waiting("void_auth_throttle_lock", contenders)
            equal(rows(), {}, "no early or uncommitted writes")
            # An unrelated login must finish before the first verifier is released.
            equal(invoke("good", shape, OTHER_IP, OTHER_NAME, "100.25"), ["lookup", "real", "signed-in"], "independent keys")
        equal(finish(first), ["lookup", "dummy" if held == "held-unknown" else "real", "bad"], "first verifier")
        replies = [finish(proc) for proc in others]
        budget = 1 if shape == "pair" else 0
        expected = [["lookup", "dummy", "bad"]] * budget + [["limited:5"]] * (contenders - budget)
        equal(sorted(replies), sorted(expected), f"{shape} exact lookups and verifications")
    state = rows()
    keys = {PAIR} if shape == "pair" else {PAIR, CLIENT if shape == "client" else ACCOUNT}
    equal(state, {key: [1 + budget, 100.25, 105.25, 120.25] for key in keys}, "settled counters")


def cooldown() -> None:
    sql(f"TRUNCATE {TABLE}")
    equal(request("bad"), ["lookup", "real", "bad"], "failure")
    equal(request("good", now="104.75"), ["limited:0.5"], "no lookup while blocked")
    equal(request("unknown", now="105.25"), ["lookup", "dummy", "bad"], "cooldown boundary")
    blocked = [2, 105.25, 115.25, 125.25]
    equal(rows(), {k: blocked for k in (CLIENT, ACCOUNT, PAIR)}, "backoff")
    equal(request("good", now="115.25"), ["lookup", "real", "signed-in"], "success")
    equal(rows(), {CLIENT: blocked}, "success keeps client only")
    equal(request("bad", now="125.25"), ["lookup", "real", "bad"], "window expiry")
    equal(rows(), {k: [1, 125.25, 130.25, 145.25] for k in (CLIENT, ACCOUNT, PAIR)}, "decayed counts")
    equal(invoke("purge", "145.24", "3"), ["Ok 0"], "live state")
    with ExitStack() as stack:
        with barrier():
            first = stack.enter_context(start("held", "all", IP, NAME, "145.25"))
            waiting("auth_pg_gate", 1)
            equal(invoke("purge", "145.25", "3"), ["Ok 0"], "skip expired locked rows")
        equal(finish(first), ["lookup", "real", "bad"], "settlement racing cleanup")
    equal(invoke("purge", "145.25", "3"), ["Ok 0"], "renewed rows")
    equal(invoke("purge", "165.25", "2"), ["Ok 2"], "bounded batch")
    equal(invoke("purge", "165.25", "2"), ["Ok 1"], "remainder")
    equal(rows(), {}, "purged")


def failures() -> None:
    equal(request("exhaust"), ["BackendFailure"], "pool acquisition before lookup")
    equal(request("error"), ["lookup", "real", "verification-error"], "verifier failure")
    equal(rows(), {}, "no penalty on verifier failure")
    sql("ALTER VIEW auth_pg_candidates RENAME TO inaccessible")
    equal(request("bad"), ["lookup", "BackendFailure"], "lookup failure is not a miss")
    sql("ALTER VIEW inaccessible RENAME TO auth_pg_candidates")
    sql(f"ALTER TABLE {TABLE} ADD CONSTRAINT refuse_account CHECK (bucket <> '{ACCOUNT}')")
    equal(request("bad"), ["lookup", "real", "BackendFailure"], "flush failure")
    equal(rows(), {}, "rollback earlier writes")
    sql(f"ALTER TABLE {TABLE} DROP CONSTRAINT refuse_account")
    equal(request("bad"), ["lookup", "real", "bad"], "recovery")
    before = rows()
    sql(f"""
      CREATE FUNCTION auth_pg_fail_delete() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN RAISE EXCEPTION 'private-driver'; END $$;
      CREATE TRIGGER reject_success BEFORE DELETE ON {TABLE}
      FOR EACH ROW WHEN (OLD.bucket = '{ACCOUNT}') EXECUTE FUNCTION auth_pg_fail_delete();
    """)
    equal(request("good", now="105.25"), ["lookup", "real", "BackendFailure"], "no sign-in on write failure")
    equal(rows(), before, "success rollback")
    sql(f"DROP TRIGGER reject_success ON {TABLE}; TRUNCATE {TABLE}")
    with ExitStack() as stack:
        with barrier():
            first = stack.enter_context(start("held", "all", IP, NAME, "100.25"))
            waiting("auth_pg_gate", 1)
            equal(request("good"), ["BackendFailure"], "bounded lock contention")
            equal(sql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name='auth-pg' AND wait_event='advisory'"), "t", "connection outage")
        # The verifier catches the failed gate query as a crypto failure. The
        # subsequent COMMIT on a broken connection has no confirmed outcome.
        equal(finish(first), ["lookup", "real", "CommitUnknown"], "lost connection")
    equal(rows(), {}, "outage did not settle")
    sql(f"ALTER TABLE {TABLE} RENAME TO unavailable")
    equal(request("good"), ["BackendFailure"], "unavailable store before lookup")
    sql(f"ALTER TABLE unavailable RENAME TO {TABLE}")


def main() -> None:
    for args in (["install", "--locked", "--offline"], ["fmt", "--check"],
                 ["build", "--offline", "--target", "go", "--warnings-as-errors"]):
        subprocess.run(["flick", *args], cwd=HERE, check=True, timeout=150)
    equal(invoke("migrate"), ["ready"], "migration")
    equal(invoke("migrate"), ["ready"], "migration replay")
    sql("""
        CREATE VIEW auth_pg_gate AS SELECT true AS ready FROM pg_advisory_xact_lock(7199, 41);
        CREATE VIEW auth_pg_candidates AS SELECT 42 AS id;
    """)
    burst("pair", IP, NAME, 4)
    burst("client", IP, OTHER_NAME, 2)
    burst("account", OTHER_IP, NAME, 2)
    cooldown()
    failures()
    equal(request("real-good"), ["lookup", "signed-in"], "PBKDF2 success")
    equal(request("real-bad"), ["lookup", "bad"], "PBKDF2 mismatch")
    equal(request("real-unknown", now="105.25"), ["lookup", "bad"], "PBKDF2 dummy")
    logs = subprocess.check_output(["docker", "logs", CONTAINER], stderr=subprocess.STDOUT, text=True, timeout=8)
    private(logs)
    print("auth-pg: PG17 cross-process barriers, cooldown, cleanup, rollback, privacy and PBKDF2 passed")


if __name__ == "__main__":
    main()
