"""The run log lives in the ledger database, which is stored locally.

These tests pin the policy that keeps that file from growing without bound while
still preserving the history an operator needs.
"""

from __future__ import annotations

import datetime as dt

from invoicer import db, scheduler, store
from invoicer.models import Client, JobRun, Project


def _client(session, **overrides) -> Client:
    values = {
        "slug": "acme",
        "name": "Acme",
        "currency": "USD",
        "period_kind": "monthly",
        "billing_start": dt.date(2026, 1, 1),
        "auto_send": True,
    }
    values.update(overrides)
    client = Client(**values)
    session.add(client)
    session.flush()
    session.add(
        Project(
            client_id=client.id,
            hubstaff_org_id=1,
            hubstaff_project_id=2,
            rate_minor=5000,
            rate_unit="hour",
        )
    )
    session.flush()
    return client


def _runs() -> list[JobRun]:
    with db.ledger_session() as session:
        return session.query(JobRun).order_by(JobRun.id).all()


def test_a_quiet_catch_up_tick_writes_no_history(isolated_data):
    """Otherwise the local ledger gains ~100 rows a day of pure noise."""
    quiet = scheduler.InvoiceScheduler()

    quiet.run_once(trigger="catch-up", record=False)

    assert _runs() == []


def test_the_scheduled_tick_is_recorded_even_when_idle(isolated_data):
    """The 09:00 tick is also the heartbeat that proves the job is alive."""
    tick = scheduler.InvoiceScheduler()

    tick.run_once(trigger="cron", record=True)

    runs = _runs()
    assert len(runs) == 1
    assert runs[0].status == "ok"
    assert runs[0].finished_at is not None


def test_a_catch_up_tick_that_acts_is_recorded(isolated_data):
    """A caught-up invoice must be visible in the history, not silently sent."""
    with db.ledger_session() as session:
        _client(session)
        store.save_sender(
            session,
            store.SenderProfile(
                name="Alex Morgan",
                lines=["Example City, US"],
                email="alex@example.com",
            ),
        )

    tick = scheduler.InvoiceScheduler()
    # No Hubstaff token is configured, so the dispatch fails and must be logged.
    tick.run_once(trigger="catch-up", record=False)

    runs = _runs()
    assert len(runs) == 1
    assert "token" in runs[0].detail.lower()


def test_manual_runs_are_always_recorded(isolated_data):
    tick = scheduler.InvoiceScheduler()

    tick.run_once(trigger="manual", record=True)

    assert len(_runs()) == 1


def test_a_run_that_raises_is_recorded_not_propagated(isolated_data, monkeypatch):
    """A background job that throws would otherwise vanish without a trace."""
    def boom(_session):
        raise RuntimeError("hubstaff exploded")

    monkeypatch.setattr(scheduler.pipeline, "dispatch_due", boom)
    tick = scheduler.InvoiceScheduler()

    notes = tick.run_once(trigger="cron", record=True)

    assert any("hubstaff exploded" in note for note in notes)
    runs = _runs()
    assert runs[0].status == "error"


def test_the_history_is_capped(isolated_data, monkeypatch):
    """Keep the local run history bounded."""
    monkeypatch.setattr(scheduler, "MAX_RUN_HISTORY", 5)
    tick = scheduler.InvoiceScheduler()

    for _ in range(9):
        tick.run_once(trigger="cron", record=True)

    runs = _runs()
    assert len(runs) == 5
    # The newest entries are the ones kept.
    assert runs[-1].id == max(run.id for run in runs)


def test_overlapping_ticks_are_skipped_rather_than_queued(isolated_data):
    """Two concurrent passes could both see an invoice as unsent and double-send."""
    tick = scheduler.InvoiceScheduler()
    tick._run_lock.acquire()
    try:
        notes = tick.run_once(trigger="cron", record=True)
    finally:
        tick._run_lock.release()

    assert any("already in progress" in note for note in notes)
    assert _runs() == []
