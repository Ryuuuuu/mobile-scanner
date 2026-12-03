"""Exercise the publish/revoke contract against a dedicated PostgreSQL test DB."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import psycopg
from psycopg import sql


MANIFEST = "a" * 64
PUBLIC_REPORT = """
    SELECT r.verdict FROM reports r JOIN run_heads h
    USING (run_id, epoch, manifest)
    WHERE h.run_id = %s AND h.state = 'READY'
"""


def commit(conn, run, operation, locked=None, release=None):
    with conn.transaction():
        conn.execute("SET LOCAL lock_timeout = '8s'")
        head = conn.execute(
            "SELECT epoch, manifest, state FROM run_heads WHERE run_id=%s FOR UPDATE", (run,)
        ).fetchone()
        if locked is not None:
            locked.set()
            if not release.wait(6):
                raise TimeoutError("Lock test did not release the transaction")
        job = conn.execute(
            "SELECT state, lease FROM jobs WHERE run_id=%s FOR UPDATE", (run,)
        ).fetchone()
        if head != (1, MANIFEST, "READY"):
            return "STALE_INPUT"
        if operation == "revoke":
            conn.execute("UPDATE run_heads SET epoch=epoch+1, state='REVOKED' WHERE run_id=%s", (run,))
            conn.execute("UPDATE jobs SET state='CANCELED' WHERE run_id=%s AND state='OPEN'", (run,))
            return "REVOKED"
        if job[1] != 1:
            return "LEASE_EXPIRED"
        if job[0] == "DONE":
            return "ALREADY_ACCEPTED"
        conn.execute("INSERT INTO reports VALUES (%s, 1, %s, 'PASS')", (run, MANIFEST))
        conn.execute("UPDATE jobs SET state='DONE' WHERE run_id=%s", (run,))
        return "PUBLISHED"


def seed(conn, run):
    with conn.transaction():
        conn.execute("INSERT INTO run_heads VALUES (%s,1,%s,'READY')", (run, MANIFEST))
        conn.execute("INSERT INTO jobs VALUES (%s,'OPEN',1)", (run,))


def run_trials(control, first, second, trials=50):
    with ThreadPoolExecutor(max_workers=2) as pool:
        for run in range(trials):
            seed(control, run)
            operations = ("publish", "revoke") if run % 2 else ("revoke", "publish")
            locked, release = Event(), Event()
            winner = pool.submit(commit, first, run, operations[0], locked, release)
            try:
                assert locked.wait(5), "First transaction did not acquire the head"
                waiter = pool.submit(commit, second, run, operations[1])
                deadline = time.monotonic() + 4
                while True:
                    blockers = control.execute("SELECT pg_blocking_pids(%s)",
                                               (second.info.backend_pid,)).fetchone()[0]
                    if first.info.backend_pid in blockers:
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError("No actual lock contention observed")
                    time.sleep(0.01)
            finally:
                release.set()
            expected = ("PUBLISHED", "REVOKED") if run % 2 else ("REVOKED", "STALE_INPUT")
            assert (winner.result(), waiter.result()) == expected
            assert control.execute(PUBLIC_REPORT, (run,)).fetchall() == []
            n = control.execute("SELECT count(*) FROM reports WHERE run_id=%s", (run,)).fetchone()[0]
            assert n == run % 2, "Published history must survive revocation"
    seed(control, trials)
    assert commit(first, trials, "publish") == "PUBLISHED"
    assert commit(second, trials, "publish") == "ALREADY_ACCEPTED"
    assert control.execute(PUBLIC_REPORT, (trials,)).fetchall() == [("PASS",)]
    seed(control, trials + 1)
    control.execute("UPDATE jobs SET lease=2 WHERE run_id=%s", (trials + 1,))
    assert commit(second, trials + 1, "publish") == "LEASE_EXPIRED"
    assert control.execute(PUBLIC_REPORT, (trials + 1,)).fetchall() == []


def main():
    dsn = os.environ["MOBILE_CONTRACT_TEST_DSN"]
    schema = sql.Identifier("contract_" + uuid4().hex)
    with (psycopg.connect(dsn, autocommit=True) as control,
          psycopg.connect(dsn, autocommit=True) as first,
          psycopg.connect(dsn, autocommit=True) as second):
        control.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            for conn in (control, first, second):
                conn.execute(sql.SQL("SET search_path TO {}").format(schema))
            control.execute("CREATE TABLE run_heads (run_id int PRIMARY KEY, epoch int, manifest text, state text)")
            control.execute("CREATE TABLE jobs (run_id int PRIMARY KEY, state text, lease int)")
            control.execute("CREATE TABLE reports (run_id int, epoch int, manifest text, verdict text,"
                            " PRIMARY KEY (run_id,epoch,manifest))")
            run_trials(control, first, second)
            print("50 contended publish/revoke trials passed; duplicate and expired-lease checks passed.")
        finally:
            # Only these three tables in the disposable, unique test schema.
            for name in ("reports", "jobs", "run_heads"):
                control.execute(sql.SQL("DROP TABLE IF EXISTS {}.{}").format(schema, sql.Identifier(name)))
            control.execute(sql.SQL("DROP SCHEMA {}").format(schema))


if __name__ == "__main__":
    main()
