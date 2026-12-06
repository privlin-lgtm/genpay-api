from collections.abc import Generator
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings


def create_db_engine(url: str, **kwargs: Any) -> Engine:
    """
    create_engine() plus the SQLite fix that makes SAVEPOINTs safe.

    Python's sqlite3 driver (pysqlite), in its default legacy transaction mode,
    sends BEGIN only before INSERT/UPDATE/DELETE, never before SAVEPOINT. So a
    db.begin_nested() as the first statement opens the transaction *as* the
    savepoint, and releasing it commits for real: a later ROLLBACK has nothing
    to undo. That was the actual cause of incident 3 (docs/incidents.md).

    The workaround is the one SQLAlchemy documents for this dialect: turn off
    the driver's own transaction handling (isolation_level = None) and emit
    BEGIN ourselves whenever SQLAlchemy starts a transaction (IMMEDIATE; see
    _emit_begin). See
    https://docs.sqlalchemy.org/en/20/dialects/sqlite.html#serializable-isolation-savepoints-transactional-ddl
    Postgres needs none of this.
    """
    if not url.startswith("sqlite"):
        return create_engine(url, **kwargs)

    connect_args = {"check_same_thread": False, **kwargs.pop("connect_args", {})}
    sqlite_engine = create_engine(url, connect_args=connect_args, **kwargs)

    @event.listens_for(sqlite_engine, "connect")
    def _disable_pysqlite_transactions(dbapi_connection: Any, _record: Any) -> None:
        dbapi_connection.isolation_level = None

    @event.listens_for(sqlite_engine, "begin")
    def _emit_begin(conn: Any) -> None:
        # IMMEDIATE, not a plain (deferred) BEGIN: a deferred transaction takes
        # a SHARED lock on its first read, and two requests that both read and
        # then write deadlock on the upgrade, so SQLite fails one at once with
        # "database is locked". IMMEDIATE takes the write lock up front, so a
        # second request waits (up to the driver's 5 s busy timeout) instead.
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return sqlite_engine


engine = create_db_engine(settings.database_url)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    """
    One request = one transaction. Repositories only flush(); this is the single
    place that commits. Any exception raised anywhere during the request —
    including an HTTPException raised deliberately by a route — rolls back
    everything written so far, so a partially-applied purchase or ledger posting
    can never be left committed to disk.

    Every route must declare it as Depends(get_db, scope="function"). FastAPI's
    default scope for a yield dependency runs the code after `yield` only after
    the response has been sent, so a commit that failed there still left the
    client holding a 200 and a receipt for a purchase that was never saved
    (validation finding 1, 6 Dec 2026). "function" commits before the response
    goes out, so a failed commit is a 500. tests/test_commit_before_response.py
    checks every route.
    """
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
