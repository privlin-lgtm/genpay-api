"""
create_db_engine on a file-backed SQLite database, the dev default
(sqlite:///./genpay.db). The suite's other tests use :memory: with one shared
connection, which can't show lock behaviour between connections.
"""

import threading
from contextlib import suppress

from sqlalchemy import text

from app.database.db import create_db_engine


def test_concurrent_read_then_write_transactions_both_commit(tmp_path):
    """
    With a deferred BEGIN, two transactions that each read and then write
    deadlock on the lock upgrade and one fails at once with "database is
    locked". BEGIN IMMEDIATE makes the second wait for the first instead.
    """
    engine = create_db_engine(f"sqlite:///{tmp_path / 'locks.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (x INTEGER)"))

    errors: list[str] = []
    both_read = threading.Barrier(2)

    def read_then_write(i: int) -> None:
        try:
            for n in range(20):
                with engine.begin() as conn:
                    conn.execute(text("SELECT COUNT(*) FROM t")).scalar_one()
                    if n == 0:
                        # The first round lines both up after their reads where the
                        # engine allows it; with IMMEDIATE only one gets here at a time.
                        with suppress(threading.BrokenBarrierError):
                            both_read.wait(timeout=0.5)
                    conn.execute(text("INSERT INTO t VALUES (:i)"), {"i": i})
        except Exception as exc:  # recorded for the assertion
            errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=read_then_write, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert errors == []
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM t")).scalar_one() == 40
    engine.dispose()


def test_released_savepoint_is_undone_by_outer_rollback_on_a_file_database(tmp_path):
    engine = create_db_engine(f"sqlite:///{tmp_path / 'sp.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (x INTEGER)"))

    with engine.connect() as conn:
        conn.begin()
        with conn.begin_nested():
            conn.execute(text("INSERT INTO t VALUES (1)"))
        conn.rollback()

    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM t")).scalar_one() == 0
    engine.dispose()
