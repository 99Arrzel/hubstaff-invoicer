"""Shared test fixtures.

The ledger schema is created on a single shared in-memory SQLite connection.
Without ``StaticPool`` each connection would get its own private empty database,
which is the classic in-memory-SQLite trap.
"""

from __future__ import annotations

import socket
import threading

import pytest
from aiosmtpd.controller import Controller
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from invoicer import db
from invoicer.config import settings
from invoicer.models import LedgerBase


@pytest.fixture
def session() -> Session:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        future=True,
    )
    LedgerBase.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    active = factory()
    try:
        yield active
    finally:
        active.close()
        engine.dispose()


def reset_engines() -> None:
    """Drop cached engines so the next access uses the current settings paths."""
    db._engines.clear()
    db._factories.clear()


@pytest.fixture
def isolated_data(tmp_path, monkeypatch):
    """Point both databases and the PDF output at a throwaway directory."""
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "out_dir", tmp_path / "out")
    reset_engines()
    settings.ensure_dirs()
    db.init_db()
    try:
        yield tmp_path
    finally:
        reset_engines()


class SmtpSink:
    """Collects what actually arrived over SMTP."""

    def __init__(self) -> None:
        self.envelopes: list = []

    async def handle_DATA(self, server, session, envelope):  # noqa: N802 - aiosmtpd API
        self.envelopes.append(envelope)
        return "250 Message accepted for delivery"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def unused_port() -> int:
    """A port nothing is listening on, for exercising connection failures."""
    return free_port()


@pytest.fixture
def smtp_server():
    """A real SMTP server in-process, so delivery is observed rather than assumed."""
    sink = SmtpSink()
    port = free_port()
    controller = Controller(sink, hostname="127.0.0.1", port=port)
    controller.start()
    try:
        yield port, sink
    finally:
        controller.stop()
        # stop() does not join its thread; wait so a later test cannot collide.
        for thread in threading.enumerate():
            if "aiosmtpd" in thread.name:
                thread.join(timeout=2)
