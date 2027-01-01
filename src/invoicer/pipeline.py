"""The Hubstaff to invoice flow, shared by the web UI and the scheduler.

Both entry points must behave identically: the same hours, the same rounding, the
same guards. Keeping one implementation is what makes the manual "generate" button
and the unattended 09:00 UTC run agree.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from . import billing, hubstaff, mail, send, store
from .billing import InvoiceError, TimeEntry
from .models import Client, Invoice, Project
from .periods import Period, closed_periods, current_period, send_time_utc
from .send import SendError


class PipelineError(RuntimeError):
    """The flow could not proceed for a reason worth showing the user."""


def hubstaff_auth() -> hubstaff.HubstaffAuth:
    mode = store.get_secret("hubstaff.mode") or hubstaff.MODE_PAT
    if mode not in hubstaff.MODES:
        mode = hubstaff.MODE_PAT
    return hubstaff.HubstaffAuth(
        mode=mode,
        pat=store.get_secret("hubstaff.token"),
        org_token=store.get_secret("hubstaff.org_token"),
    )


def hubstaff_available() -> bool:
    return hubstaff_auth().is_usable()


def make_hubstaff_client() -> hubstaff.HubstaffClient:
    auth = hubstaff_auth()
    if not auth.is_usable():
        raise PipelineError(
            "Hubstaff is not connected. Add a personal access token on the Connections page."
        )
    tokens = hubstaff.HubstaffTokens(
        auth,
        # Hubstaff may hand back a replacement token on exchange; store it at once
        # so a rotation is never lost with the process.
        on_refresh=lambda rotated: store.set_secret("hubstaff.token", rotated),
    )
    return hubstaff.HubstaffClient(
        auth,
        tokens=tokens,
        time_zone=store.get_secret("hubstaff.time_zone") or "UTC",
    )


def collect_entries(
    client: Client,
    period: Period,
    *,
    hubstaff_client: hubstaff.HubstaffClient | None = None,
    projects: list[Project] | None = None,
) -> list[TimeEntry]:
    """Pull tracked time for this client's projects, for the signed-in user only.

    A project may name specific Hubstaff user ids to bill. When it names none, the
    authenticated user is assumed, because a shared project's time belongs to
    whoever tracked it and only one of them is invoicing this client.
    """
    selected = [p for p in (projects if projects is not None else client.projects) if p.enabled]
    if not selected:
        return []

    remote = hubstaff_client or make_hubstaff_client()

    by_org: dict[int, list[Project]] = {}
    for project in selected:
        by_org.setdefault(project.hubstaff_org_id, []).append(project)

    entries: list[TimeEntry] = []
    for organization_id, organization_projects in by_org.items():
        project_ids = {p.hubstaff_project_id for p in organization_projects}

        allowed_users: set[int] = set()
        for project in organization_projects:
            allowed_users.update(project.hubstaff_user_ids or [])
        if not allowed_users:
            try:
                me = remote.me(organization_id)
            except hubstaff.HubstaffError:
                me = None
            if me is not None and me.id:
                allowed_users = {me.id}

        for entry in remote.activities(organization_id, period.start, period.end):
            if entry.project_id not in project_ids:
                continue
            if allowed_users and entry.user_id not in allowed_users:
                continue
            entries.append(entry)

    return entries


def period_for_preview(session: Session, client: Client, today: dt.date | None = None) -> Period:
    """The period a preview should show: the newest unbilled closed one if there
    is one, otherwise the period currently in progress."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    payable = billing.payable_period(session, client, today)
    return payable or current_period(client.period_kind, today)


def preview(session: Session, client: Client, period: Period) -> list[billing.ProjectTotals]:
    """Dry run: fetch time and compute totals without writing anything."""
    entries = collect_entries(client, period)
    return billing.aggregate(client, entries)


def build_invoice(
    session: Session,
    client: Client,
    period: Period,
) -> Invoice:
    """Create or refresh the draft invoice for a client and period."""
    sender = store.get_sender(session)
    if not sender.is_complete:
        raise PipelineError(
            "Your own name and email are not set yet. Fill them in on the Settings page."
        )

    entries = collect_entries(client, period)
    totals = billing.aggregate(client, entries)
    if not totals:
        raise PipelineError(
            f"no tracked time for {client.name} between {period.label}. "
            "Check the Hubstaff project and that the period has finished."
        )

    prefs = store.get_preferences(session)
    try:
        invoice = billing.create_invoice(
            session,
            client=client,
            period=period,
            totals=totals,
            entries=entries,
            sender=sender,
            include_timesheet=prefs.include_timesheet,
        )
    except InvoiceError as exc:
        raise PipelineError(str(exc)) from exc
    return invoice


@dataclass(slots=True)
class RunOutcome:
    """What one dispatch pass did, plus a human-readable trace of it."""

    notes: list[str] = field(default_factory=list)
    sent: int = 0
    failed: int = 0

    @property
    def noteworthy(self) -> bool:
        """True when something happened that belongs in the run history.

        The catch-up tick fires every few minutes and usually has nothing to do;
        recording those would bloat the local ledger forever.
        """
        return bool(self.sent or self.failed)


def dispatch_due(session: Session, *, now: dt.datetime | None = None) -> RunOutcome:
    """Send every invoice that has come due. Idempotent.

    Each client is committed independently. A failure on one client must not roll
    back another client's already-sent invoice -- that would make the invoice
    unsent in the ledger and cause it to be mailed a second time on the next tick.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    today = now.date()
    sender = store.get_sender(session)
    outcome = RunOutcome()

    if not sender.is_complete:
        outcome.notes.append("sender profile is incomplete; nothing was sent")
        return outcome

    clients = [
        client
        for client in session.query(Client).filter(Client.enabled.is_(True)).order_by(Client.id)
        if client.auto_send
    ]
    if not clients:
        outcome.notes.append("no clients have automatic sending enabled")
        return outcome

    for client in clients:
        try:
            period = billing.payable_period(session, client, today)
        except Exception as exc:  # noqa: BLE001 - one bad client must not stop the run
            outcome.notes.append(f"{client.slug}: could not determine the period ({exc})")
            outcome.failed += 1
            continue

        if period is None:
            continue
        if not billing.is_due(client, period, now):
            outcome.notes.append(
                f"{client.slug}: {period.label} is billed on "
                f"{due_label(client, period)}; not yet due"
            )
            continue

        # Phase 1: establish the draft. Atomic, so a partial build leaves nothing
        # behind that would block the next attempt.
        try:
            with session.begin_nested():
                invoice = build_invoice(session, client, period)
            session.commit()
        except (PipelineError, hubstaff.HubstaffError) as exc:
            outcome.notes.append(f"{client.slug}: {exc}")
            outcome.failed += 1
            continue

        # Phase 2: deliver. send_invoice records the attempt whether it succeeds
        # or fails, so the failure is committed rather than discarded.
        try:
            send.send_invoice(session, invoice, client, sender, trigger="scheduled")
            session.commit()
            outcome.notes.append(f"{client.slug}: sent {invoice.number} for {period.label}")
            outcome.sent += 1
        except (SendError, mail.MailError) as exc:
            session.commit()
            outcome.notes.append(f"{client.slug}: send failed - {exc}")
            outcome.failed += 1

    return outcome


def due_label(client: Client, period: Period) -> str:
    """When this period's invoice is scheduled to go out."""
    return send_time_utc(
        period,
        hour=client.send_hour_utc,
        minute=client.send_minute_utc,
        offset_days=client.send_offset_days,
    ).strftime("%d %b %Y %H:%M UTC")


def upcoming_periods(client: Client, today: dt.date | None = None, limit: int = 3) -> list[Period]:
    today = today or dt.datetime.now(dt.timezone.utc).date()
    return closed_periods(client.period_kind, today, limit=limit)


__all__ = [
    "PipelineError",
    "RunOutcome",
    "build_invoice",
    "collect_entries",
    "dispatch_due",
    "due_label",
    "hubstaff_auth",
    "hubstaff_available",
    "make_hubstaff_client",
    "period_for_preview",
    "preview",
    "upcoming_periods",
]
