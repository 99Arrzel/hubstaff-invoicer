"""In-process scheduling of the invoice run.

Two jobs call the same idempotent function:

* a cron job at 09:00 UTC, so the send happens at the requested time;
* a periodic catch-up, so a tick missed while the host was asleep or the app was
  closed still results in the invoice going out when the app next runs.

Both are safe to run back to back because ``dispatch_due`` only ever sends a
period that is due and has no live sent invoice.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

from . import db, pipeline
from .config import settings
from .models import JobRun, utcnow

logger = logging.getLogger("invoicer.scheduler")

SEND_HOUR_UTC = 9
CATCH_UP_JOB = "invoice-catch-up"
CRON_JOB = "invoice-nine-am"

# The run log lives in the ledger database, which is stored locally, so it is
# capped rather than allowed to grow forever.
MAX_RUN_HISTORY = 400


class InvoiceScheduler:
    """Owns the background jobs. One instance per process."""

    def __init__(self) -> None:
        self._scheduler = BackgroundScheduler(timezone="UTC")
        # A tick is skipped rather than queued if one is still running, so two
        # overlapping ticks cannot both decide an invoice is unsent.
        self._run_lock = threading.Lock()
        self.last_summary: list[str] = []
        self.last_run_at: dt.datetime | None = None

    def start(self) -> None:
        self._scheduler.add_job(
            self._tick_scheduled,
            CronTrigger(hour=SEND_HOUR_UTC, minute=0, timezone="UTC"),
            id=CRON_JOB,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.add_job(
            self._tick_catch_up,
            IntervalTrigger(minutes=max(1, settings.scheduler_interval_minutes)),
            id=CATCH_UP_JOB,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            # Run shortly after startup so a period missed while the app was closed
            # is caught up immediately rather than at the next interval.
            next_run_time=dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=15),
        )
        self._scheduler.start()
        logger.info("scheduler started; invoice run at %02d:00 UTC", SEND_HOUR_UTC)

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    @property
    def running(self) -> bool:
        return bool(self._scheduler.running)

    def next_run(self) -> dt.datetime | None:
        job = self._scheduler.get_job(CRON_JOB)
        return job.next_run_time if job else None

    # --- jobs -----------------------------------------------------------------

    def _tick_scheduled(self) -> list[str]:
        """The 09:00 UTC tick. Always appears in the run log as a heartbeat."""
        return self.run_once(trigger="cron", record=True)

    def _tick_catch_up(self) -> list[str]:
        """Frequent safety net. Recorded only when it actually does something."""
        return self.run_once(trigger="catch-up", record=False)

    # --- running --------------------------------------------------------------

    def run_once(self, trigger: str = "manual", *, record: bool = True) -> list[str]:
        """One pass over every auto-send client. Never raises."""
        if not self._run_lock.acquire(blocking=False):
            return ["a run is already in progress; skipped"]
        try:
            return self._run_recorded(trigger, record)
        finally:
            self._run_lock.release()

    def _run_recorded(self, trigger: str, record: bool) -> list[str]:
        with db.ledger_session() as session:
            run = JobRun(job_name="invoice_tick", status="running")
            session.add(run)
            session.flush()
            run_id = run.id

            try:
                outcome = pipeline.dispatch_due(session)
                status = "ok"
            except Exception as exc:  # noqa: BLE001 - a background job must not die
                logger.exception("invoice run failed")
                outcome = pipeline.RunOutcome(notes=[f"run failed: {exc}"], failed=1)
                status = "error"

            row = session.get(JobRun, run_id)
            if row is not None:
                if record or outcome.noteworthy:
                    row.status = status
                    row.detail = "; ".join(outcome.notes)[:4000]
                    row.finished_at = utcnow()
                    self._prune(session)
                else:
                    # Nothing happened on this catch-up tick. Keeping a row would
                    # grow the local ledger by ~100 rows a day for no benefit.
                    session.delete(row)

        self.last_summary = outcome.notes
        self.last_run_at = dt.datetime.now(dt.timezone.utc)
        return outcome.notes

    def _prune(self, session) -> None:
        cutoff = session.scalar(
            select(JobRun.id).order_by(JobRun.id.desc()).offset(MAX_RUN_HISTORY).limit(1)
        )
        if cutoff is not None:
            session.query(JobRun).filter(JobRun.id <= cutoff).delete(synchronize_session=False)


_scheduler: InvoiceScheduler | None = None


def get_scheduler() -> InvoiceScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = InvoiceScheduler()
    return _scheduler


def run_now() -> list[str]:
    """Trigger a pass from the UI or the CLI, reusing the process-wide instance."""
    return get_scheduler().run_once(trigger="manual", record=True)


__all__ = ["InvoiceScheduler", "get_scheduler", "run_now"]
