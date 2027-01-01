"""Engine and session wiring for the two SQLite files.

Journal mode is set per database and the difference is deliberate:

* Ledger uses the default rollback journal, so ``invoicer.db`` is always a single
  self-contained file when closed.
* Secrets uses WAL, which tolerates the scheduler reading while a request writes.
  It is never committed, so sidecar files are harmless.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import settings
from .models import LedgerBase, SecretsBase

_engines: dict[str, Engine] = {}
_factories: dict[str, sessionmaker[Session]] = {}


def _build_engine(path: Path, *, wal: bool) -> Engine:
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite+pysqlite:///{path}", future=True)

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _record) -> None:  # pragma: no cover - driver hook
        cursor = dbapi_connection.cursor()
        # Without this SQLite silently ignores ON DELETE CASCADE.
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL" if wal else "PRAGMA journal_mode=DELETE")
        cursor.execute("PRAGMA synchronous=FULL" if not wal else "PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    return engine


def ledger_engine() -> Engine:
    if "ledger" not in _engines:
        _engines["ledger"] = _build_engine(settings.ledger_db_path, wal=False)
    return _engines["ledger"]


def secrets_engine() -> Engine:
    if "secrets" not in _engines:
        _engines["secrets"] = _build_engine(settings.secrets_db_path, wal=True)
    return _engines["secrets"]


def _factory(name: str) -> sessionmaker[Session]:
    if name not in _factories:
        engine = ledger_engine() if name == "ledger" else secrets_engine()
        _factories[name] = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    return _factories[name]


def init_db() -> None:
    settings.ensure_dirs()
    LedgerBase.metadata.create_all(ledger_engine())
    SecretsBase.metadata.create_all(secrets_engine())


@contextmanager
def ledger_session() -> Iterator[Session]:
    """Transactional ledger session. Rolls back on any exception."""
    session = _factory("ledger")()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def secrets_session() -> Iterator[Session]:
    session = _factory("secrets")()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_ledger() -> Iterator[Session]:
    """FastAPI dependency: one transactional ledger session per request.

    Commits when the request handler completes. Without the commit the handler's
    flushes are discarded when the session closes, and every write silently
    appears to succeed while changing nothing.
    """
    session = _factory("ledger")()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_secrets() -> Iterator[Session]:
    session = _factory("secrets")()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
