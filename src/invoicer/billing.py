"""Turning tracked time into invoice lines.

Deliberately free of HTTP: it takes plain ``TimeEntry`` values (produced by the
Hubstaff client) and ``Project`` rows, and returns the numbers that will be
printed. That makes the arithmetic testable without a network or a database.

Billing modes:

* ``hour``  -- sum tracked seconds, charge rate x hours.
* ``day``   -- count distinct days with any tracked time, charge rate x days.
* ``fixed`` -- charge the flat amount once per invoice, regardless of time.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import select

from . import money, store
from .models import (
    INVOICE_DRAFT,
    INVOICE_FAILED,
    INVOICE_SENT,
    INVOICE_VOID,
    RATE_DAILY,
    RATE_FIXED,
    RATE_HOURLY,
    Client,
    Invoice,
    InvoiceLine,
    Project,
    WorkLog,
)
from .pdf import InvoiceDoc, Line, Party, TimesheetRow, doc_to_payload
from .periods import Period, closed_periods, send_time_utc


@dataclass(frozen=True, slots=True)
class TimeEntry:
    """One tracked activity block, already normalised by the Hubstaff client."""

    project_id: int
    day: dt.date
    seconds: int
    user_id: int = 0
    billable: bool = True
    task_id: int | None = None
    task_name: str = ""
    note: str = ""


@dataclass(slots=True)
class ProjectTotals:
    project: Project
    seconds: int = 0
    amount_minor: int = 0
    days: set[dt.date] = field(default_factory=set)
    seconds_by_day: dict[dt.date, int] = field(default_factory=dict)
    entry_count_by_day: dict[dt.date, int] = field(default_factory=dict)


class InvoiceError(RuntimeError):
    """Raised when an invoice cannot be built or was already finalised."""


def summarise(project: Project, entries: list[TimeEntry]) -> ProjectTotals:
    """Aggregate one project's entries into seconds, distinct days and a charge."""
    totals = ProjectTotals(project=project)

    for entry in entries:
        if entry.project_id != project.hubstaff_project_id:
            continue
        if project.billable_only and not entry.billable:
            continue
        if entry.seconds <= 0:
            continue
        totals.seconds += entry.seconds
        totals.days.add(entry.day)
        totals.seconds_by_day[entry.day] = totals.seconds_by_day.get(entry.day, 0) + entry.seconds
        totals.entry_count_by_day[entry.day] = totals.entry_count_by_day.get(entry.day, 0) + 1

    if project.rate_unit == RATE_HOURLY:
        totals.amount_minor = money.line_amount_minor(project.rate_minor, totals.seconds)
    elif project.rate_unit == RATE_DAILY:
        totals.amount_minor = project.rate_minor * len(totals.days)
    elif project.rate_unit == RATE_FIXED:
        totals.amount_minor = project.rate_minor
    else:
        raise InvoiceError(f"project {project.id}: unknown rate unit {project.rate_unit!r}")

    return totals


def project_label(project: Project) -> str:
    return (
        project.invoice_label
        or project.hubstaff_project_name
        or f"Project {project.hubstaff_project_id}"
    )


def _detail_line(totals: ProjectTotals) -> str:
    """Sub-heading under the line description."""
    if totals.project.rate_unit == RATE_FIXED:
        return ""
    days = len(totals.days)
    if days <= 0:
        return ""
    noun = "day" if days == 1 else "days"
    return f"{days} {noun} tracked"


def build_line(totals: ProjectTotals) -> Line:
    return Line(
        description=project_label(totals.project),
        detail=_detail_line(totals),
        quantity_seconds=totals.seconds,
        quantity_days=len(totals.days),
        unit_rate_minor=totals.project.rate_minor,
        amount_minor=totals.amount_minor,
        rate_unit=totals.project.rate_unit,
    )


def compute_tax(subtotal_minor: int, tax_rate_bp: int, currency: str) -> int:
    """Tax on the subtotal, rounded half-up to the currency's minor unit."""
    if tax_rate_bp <= 0:
        return 0
    subtotal = money.from_minor(subtotal_minor, currency)
    rate = money.to_decimal(tax_rate_bp) / money.to_decimal(10000)
    return money.to_minor(subtotal * rate, currency)


def build_doc(
    *,
    client: Client,
    totals: list[ProjectTotals],
    period: Period,
    number: str,
    sender: store.SenderProfile,
    include_timesheet: bool,
) -> InvoiceDoc:
    """Assemble the printable representation. Pure function of its inputs.

    Dates are derived from the period, not from "now", so regenerating an invoice
    for the same period always produces identical output.
    """
    currency = client.currency.upper()
    lines = [build_line(t) for t in totals]
    subtotal = sum(line.amount_minor for line in lines)
    tax = compute_tax(subtotal, client.tax_rate_bp, currency)

    issued_on = period.end + dt.timedelta(days=client.send_offset_days)
    due_on = issued_on + dt.timedelta(days=client.payment_terms_days)

    terms = (sender.payment_terms or "").strip()
    if "{due}" in terms:
        terms = terms.format(due=due_on.strftime("%d %B %Y"))
    elif not terms:
        terms = f"Net {client.payment_terms_days}."

    timesheet = [
        TimesheetRow(
            project_label=project_label(row.project),
            day=day,
            seconds=seconds,
            rate_unit=row.project.rate_unit,
        )
        for row in totals
        for day, seconds in sorted(row.seconds_by_day.items())
    ]

    return InvoiceDoc(
        number=number,
        currency=currency,
        issued_on=issued_on,
        due_on=due_on,
        period_label=period.label_long,
        sender=Party(
            name=sender.name,
            lines=list(sender.lines),
            email=sender.email,
            phone=sender.phone,
            tax_id=sender.tax_id,
        ),
        bill_to=Party(
            name=client.name,
            lines=list(client.address_lines or []),
            email=(client.to_emails or [""])[0],
        ),
        lines=lines,
        subtotal_minor=subtotal,
        tax_minor=tax,
        total_minor=subtotal + tax,
        tax_rate_bp=client.tax_rate_bp,
        tax_label=client.tax_label or "VAT",
        notes=client.default_notes,
        payment_terms=terms,
        timesheet=timesheet,
        include_timesheet=include_timesheet,
        footer_note=sender.footer_note,
    )


def aggregate(
    client: Client, entries: list[TimeEntry], projects: list[Project] | None = None
) -> list[ProjectTotals]:
    """Per-project totals for every enabled project that needs billing on this run.

    A flat-fee project is billed whether or not time was tracked; an hourly or
    day-rate project with no tracked time contributes nothing.
    """
    selected = projects if projects is not None else list(client.projects)
    totals: list[ProjectTotals] = []
    for project in selected:
        if not project.enabled:
            continue
        summary = summarise(project, entries)
        if summary.amount_minor <= 0:
            continue
        totals.append(summary)
    return totals


# --- persistence ---------------------------------------------------------------


def existing_invoice(session, client: Client, period: Period) -> Invoice | None:
    """The live (non-void) invoice for a client and period, if any."""
    return session.scalar(
        select(Invoice).where(
            Invoice.client_id == client.id,
            Invoice.period_start == period.start,
            Invoice.period_end == period.end,
            Invoice.status != INVOICE_VOID,
        )
    )


def create_invoice(
    session,
    *,
    client: Client,
    period: Period,
    totals: list[ProjectTotals],
    entries: list[TimeEntry],
    sender: store.SenderProfile,
    include_timesheet: bool = True,
) -> Invoice:
    """Create or refresh the invoice for one client and period.

    An already-sent invoice is never rewritten: the client already holds a PDF,
    and silently changing the numbers would make the ledger disagree with what
    was actually delivered.
    """
    if not totals:
        raise InvoiceError("nothing to bill for this period")

    invoice = existing_invoice(session, client, period)
    if invoice is not None and invoice.status == INVOICE_SENT:
        raise InvoiceError(f"invoice {invoice.number} was already sent for this period")

    number = (
        invoice.number
        if invoice is not None
        else store.invoice_number_for(session, client, year=period.end.year)
    )

    doc = build_doc(
        client=client,
        totals=totals,
        period=period,
        number=number,
        sender=sender,
        include_timesheet=include_timesheet,
    )

    if invoice is None:
        invoice = Invoice(
            client_id=client.id,
            number=doc.number,
            period_start=period.start,
            period_end=period.end,
            issued_on=doc.issued_on,
            due_on=doc.due_on,
            currency=doc.currency,
        )
        session.add(invoice)
        session.flush()
    else:
        # Regenerating a draft: drop the old rows so stale lines cannot linger.
        for line in list(invoice.lines):
            session.delete(line)
        for log in list(invoice.work_logs):
            session.delete(log)
        session.flush()

    invoice.issued_on = doc.issued_on
    invoice.due_on = doc.due_on
    invoice.subtotal_minor = doc.subtotal_minor
    invoice.tax_minor = doc.tax_minor
    invoice.total_minor = doc.total_minor
    invoice.tax_rate_bp = doc.tax_rate_bp
    invoice.tax_label = doc.tax_label
    invoice.notes = doc.notes
    invoice.currency = doc.currency
    invoice.total_seconds = sum(row.seconds for row in totals)
    invoice.status = INVOICE_DRAFT
    invoice.doc_payload = doc_to_payload(doc)

    for row in totals:
        line = build_line(row)
        session.add(
            InvoiceLine(
                invoice_id=invoice.id,
                project_id=row.project.id,
                description=line.description,
                detail=line.detail,
                quantity_seconds=line.quantity_seconds,
                quantity_days=line.quantity_days,
                unit_rate_minor=line.unit_rate_minor,
                rate_unit=line.rate_unit,
                amount_minor=line.amount_minor,
            )
        )

    for row in totals:
        for day, seconds in sorted(row.seconds_by_day.items()):
            session.add(
                WorkLog(
                    invoice_id=invoice.id,
                    project_id=row.project.id,
                    hubstaff_project_id=row.project.hubstaff_project_id,
                    day=day,
                    seconds=seconds,
                    entry_count=row.entry_count_by_day.get(day, 0),
                )
            )

    session.flush()
    return invoice


def payable_period(session, client: Client, today: dt.date) -> Period | None:
    """Newest closed period that still needs an invoice, or needs one re-sent.

    A period whose invoice exists but is a draft or has failed is still
    outstanding. Treating any existing invoice as final would mean a failed
    delivery was never retried, and the client would simply never be billed.

    Scans back several periods so a machine that was switched off at the start of
    the month still issues the invoice when it comes back, rather than silently
    under-billing.
    """
    for period in closed_periods(client.period_kind, today):
        if client.billing_start and period.end < client.billing_start:
            # Periods are newest-first, so everything after this is older too.
            break
        invoice = existing_invoice(session, client, period)
        if invoice is None or invoice.status in (INVOICE_DRAFT, INVOICE_FAILED):
            return period
    return None


def is_due(client: Client, period: Period, now: dt.datetime) -> bool:
    return now >= send_time_utc(
        period,
        hour=client.send_hour_utc,
        minute=client.send_minute_utc,
        offset_days=client.send_offset_days,
    )


def mark_failed(session, invoice: Invoice, error: str) -> None:
    invoice.status = INVOICE_FAILED
    session.flush()


__all__ = [
    "InvoiceError",
    "ProjectTotals",
    "TimeEntry",
    "aggregate",
    "build_doc",
    "build_line",
    "compute_tax",
    "create_invoice",
    "existing_invoice",
    "is_due",
    "mark_failed",
    "payable_period",
    "project_label",
    "summarise",
]
