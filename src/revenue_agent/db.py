from __future__ import annotations

import sqlite3
from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import NullPool, StaticPool


class Base(DeclarativeBase):
    pass


def build_engine(database_url: str) -> Engine:
    kwargs: dict[str, object] = {"pool_pre_ping": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if database_url in {"sqlite://", "sqlite:///:memory:"}:
            kwargs["poolclass"] = StaticPool
    return create_engine(database_url, **kwargs)


def build_read_only_engine(database_url: str) -> Engine:
    """Return an engine on which the database itself refuses writes.

    SQLite files are opened with `mode=ro`, so a missing database is an error rather than
    being created. Postgres sessions default to read-only transactions; for a shared
    deployment also connect with a role that only holds SELECT.
    """
    url = make_url(database_url)
    backend = url.get_backend_name()
    if backend == "sqlite":
        if not url.database or url.database == ":memory:" or url.database.startswith("file:"):
            raise ValueError("Read-only access needs a plain SQLite database file path")
        path = Path(url.database).resolve()
        if not path.is_file():
            raise ValueError(f"No database at {path}. Run 'revenue-agent pipeline' first.")
        uri = f"{path.as_uri()}?mode=ro"
        return create_engine(
            "sqlite://",
            creator=lambda: sqlite3.connect(uri, uri=True, check_same_thread=False),
            poolclass=NullPool,
        )
    if backend == "postgresql":
        return create_engine(url, pool_pre_ping=True).execution_options(postgresql_readonly=True)
    raise ValueError(f"Read-only access is not implemented for {backend}")


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def session_dependency(factory: sessionmaker[Session]) -> Generator[Session, None, None]:
    session = factory()
    try:
        yield session
    finally:
        session.close()
