"""Engine and session factory.

SQLite is a local file, so sessions are synchronous and deliberately short-lived: open,
do one unit of work, close. A session is never held across an upstream call or a stream.
Async code never opens one directly: it hands the unit of work to `run_db`, which runs it on a
worker thread so a slow query or a writer waiting on the lock cannot stall the event loop.
"""

import asyncio
import contextvars
import functools
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _apply_pragmas(dbapi_connection, _record) -> None:  # type: ignore[no-untyped-def]
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def _ensure_parent_dir(url: str) -> None:
    prefix = "sqlite:///"
    if not url.startswith(prefix):
        return
    path = url[len(prefix) :]
    if path and path != ":memory:":
        parent = Path(path).parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(f"Cannot create database directory '{parent}': {exc}") from exc


def build_engine(url: str) -> Engine:
    _ensure_parent_dir(url)
    # hide_parameters: a database error's text otherwise carries the statement's bound values,
    # and those include cached answers, which must never reach a log line.
    engine = create_engine(
        url, connect_args={"check_same_thread": False}, future=True, hide_parameters=True
    )
    event.listen(engine, "connect", _apply_pragmas)
    return engine


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = build_engine(get_settings().database_url)
    return _engine


def set_engine(engine: Engine) -> None:
    """Point the process at another engine. Used by the CLI's --db flag and by tests."""
    global _engine, _session_factory
    _engine = engine
    _session_factory = sessionmaker(bind=engine, expire_on_commit=False)


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _session_factory


@contextmanager
def session_scope() -> Iterator[Session]:
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# One worker: SQLite admits a single writer at a time, so more threads would only queue on its
# lock inside the busy handler, which backs off with sleeps of up to 100 ms between retries.
# Serializing the units of work here keeps them in arrival order with no lock contention.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lgw-db")


async def run_db[**P, T](work: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """Run blocking database work on the database thread and await its result.

    Every session call blocks: a write can wait up to busy_timeout (5 s) for SQLite's lock,
    and on the event loop that wait would freeze every other request and every open stream.
    The caller's context variables, the request id among them, are copied to the thread.
    Once submitted, the work runs to completion even if the caller is cancelled, exactly as a
    direct call would have, so a client that disconnects cannot drop an audit or budget write.
    `work` must not itself call run_db: the single worker would wait on itself forever.
    """
    context = contextvars.copy_context()
    call = functools.partial(context.run, work, *args, **kwargs)
    return await asyncio.shield(asyncio.get_running_loop().run_in_executor(_executor, call))
