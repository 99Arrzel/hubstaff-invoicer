"""Invoice construction: per-project aggregation, persistence and the guards that
stop a period being billed twice.
"""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy.exc import IntegrityError

from invoicer import billing, store
from invoicer.models import (
    INVOICE_DRAFT,
    INVOICE_FAILED,
    INVOICE_SENT,
    INVOICE_VOID,
    Client,
    Invoice,
    Project,
)
from invoicer.periods import Period

FEB = Period(dt.date(2026, 2, 1), dt.date(2026, 2, 28))
SENDER = store.SenderProfile(name="Alex Morgan", email="alex@example.com")


def make_client(session, **overrides) -> Client:
    values = {
        "slug": "acme",
        "name": "Acme Corp",
        "to_emails": ["ap@acme.test"],
        "address_lines": ["1 Main St"],
        "currency": "USD",
        "invoice_prefix": "INV",
        "period_kind": "monthly",
        "send_offset_days": 1,
        "payment_terms_days": 30,
        "billing_start": dt.date(2026, 1, 1),
    }
    values.update(overrides)
    client = Client(**values)
    session.add(client)
    session.flush()
    return client


def make_project(session, client, **overrides) -> Project:
    values = {
        "client_id": client.id,
        "hubstaff_org_id": 1,
        "hubstaff_project_id": 100,
        "hubstaff_project_name": "Platform redesign",
        "rate_minor": 8500,
        "rate_unit": "hour",
    }
    values.update(overrides)
    project = Project(**values)
    session.add(project)
    session.flush()
    return project


def entry(project_id: int, day: dt.date, hours: float, **kw) -> billing.TimeEntry:
    return billing.TimeEntry(project_id=project_id, day=day, seconds=int(hours * 3600), **kw)


# --- aggregation ---------------------------------------------------------------


def test_hourly_totals_sum_seconds_and_count_distinct_days(session):
    client = make_client(session)
    project = make_project(session, client)
    entries = [
        entry(100, dt.date(2026, 2, 2), 4),
        entry(100, dt.date(2026, 2, 2), 2.5),
        entry(100, dt.date(2026, 2, 3), 8),
    ]

    totals = billing.summarise(project, entries)

    assert totals.seconds == int(14.5 * 3600)
    assert len(totals.days) == 2
    assert totals.seconds_by_day[dt.date(2026, 2, 2)] == int(6.5 * 3600)
    assert totals.amount_minor == 8500 * 145 // 10


def test_entries_for_other_projects_are_ignored(session):
    client = make_client(session)
    project = make_project(session, client)
    totals = billing.summarise(project, [entry(999, dt.date(2026, 2, 2), 8)])
    assert totals.seconds == 0
    assert totals.amount_minor == 0


def test_day_rate_charges_per_distinct_day_not_per_second(session):
    client = make_client(session)
    project = make_project(session, client, rate_unit="day", rate_minor=60_000)
    entries = [
        entry(100, dt.date(2026, 2, 2), 1),
        entry(100, dt.date(2026, 2, 2), 6),
        entry(100, dt.date(2026, 2, 3), 2),
    ]

    totals = billing.summarise(project, entries)

    assert totals.amount_minor == 120_000  # 2 days x 600.00
    assert totals.days == {dt.date(2026, 2, 2), dt.date(2026, 2, 3)}


def test_fixed_rate_charges_once_even_with_no_tracked_time(session):
    client = make_client(session)
    project = make_project(session, client, rate_unit="fixed", rate_minor=500_000)
    totals = billing.summarise(project, [])
    assert totals.seconds == 0
    assert totals.amount_minor == 500_000


def test_billable_only_project_excludes_non_billable_time(session):
    client = make_client(session)
    project = make_project(session, client, billable_only=True)
    entries = [
        entry(100, dt.date(2026, 2, 2), 3, billable=True),
        entry(100, dt.date(2026, 2, 2), 5, billable=False),
    ]
    assert billing.summarise(project, entries).seconds == 3 * 3600


def test_aggregate_skips_disabled_and_zero_value_projects(session):
    client = make_client(session)
    billed = make_project(session, client, hubstaff_project_id=100)
    make_project(session, client, hubstaff_project_id=101, enabled=False)
    make_project(session, client, hubstaff_project_id=102)  # no time tracked

    totals = billing.aggregate(client, [entry(100, dt.date(2026, 2, 2), 8)])

    assert [t.project.id for t in totals] == [billed.id]


def test_aggregate_includes_flat_fee_project_without_time(session):
    client = make_client(session)
    make_project(session, client, hubstaff_project_id=100, rate_unit="fixed", rate_minor=100_00)
    totals = billing.aggregate(client, [])
    assert len(totals) == 1


def test_unknown_rate_unit_is_rejected(session):
    client = make_client(session)
    project = make_project(session, client, rate_unit="fortnight")
    with pytest.raises(billing.InvoiceError, match="unknown rate unit"):
        billing.summarise(project, [entry(100, dt.date(2026, 2, 2), 1)])


# --- tax -----------------------------------------------------------------------


def test_tax_is_computed_on_the_subtotal_and_rounded_half_up():
    assert billing.compute_tax(807_075, 1900, "USD") == 153_344  # 153344.25 -> up
    assert billing.compute_tax(0, 1900, "USD") == 0
    assert billing.compute_tax(100_00, 0, "USD") == 0


# --- persistence ---------------------------------------------------------------


def build(session, client, period=FEB, entries=None, **kw):
    entries = entries if entries is not None else [entry(100, dt.date(2026, 2, 2), 8)]
    totals = billing.aggregate(client, entries)
    return billing.create_invoice(
        session,
        client=client,
        period=period,
        totals=totals,
        entries=entries,
        sender=SENDER,
        **kw,
    )


def test_created_invoice_reconciles_and_freezes_its_payload(session):
    client = make_client(session)
    make_project(session, client, rate_minor=10_000)
    invoice = build(session, client, entries=[entry(100, dt.date(2026, 2, 2), 10)])

    assert invoice.status == INVOICE_DRAFT
    assert invoice.number == "INV-2026-0001"
    assert invoice.subtotal_minor == 100_000
    assert invoice.tax_minor == 0
    assert invoice.total_minor == 100_000
    assert invoice.issued_on == dt.date(2026, 3, 1)
    assert invoice.due_on == dt.date(2026, 3, 31)
    assert invoice.doc_payload["total_minor"] == 100_000
    assert invoice.doc_payload["number"] == invoice.number


def test_timesheet_records_every_tracked_day(session):
    """Regression: the timesheet was previously built from an empty mapping."""
    client = make_client(session)
    make_project(session, client)
    entries = [
        entry(100, dt.date(2026, 2, 2), 4),
        entry(100, dt.date(2026, 2, 2), 2),
        entry(100, dt.date(2026, 2, 5), 6),
    ]
    invoice = build(session, client, entries=entries, include_timesheet=True)

    rows = invoice.doc_payload["timesheet"]
    assert len(rows) == 2
    assert {r["day"] for r in rows} == {"2026-02-02", "2026-02-05"}
    assert sum(r["seconds"] for r in rows) == 12 * 3600

    logs = sorted(invoice.work_logs, key=lambda log: log.day)
    assert [log.seconds for log in logs] == [6 * 3600, 6 * 3600]
    assert [log.entry_count for log in logs] == [2, 1]


def test_subtotal_equals_sum_of_line_amounts(session):
    client = make_client(session, tax_rate_bp=1900)
    make_project(session, client, hubstaff_project_id=100, rate_minor=8500)
    make_project(session, client, hubstaff_project_id=101, rate_unit="fixed", rate_minor=50_000)
    entries = [entry(100, dt.date(2026, 2, 2), 7.25)]

    invoice = build(session, client, entries=entries)

    assert invoice.subtotal_minor == sum(line.amount_minor for line in invoice.lines)
    assert invoice.total_minor == invoice.subtotal_minor + invoice.tax_minor


def test_regenerating_a_draft_replaces_its_lines_instead_of_appending(session):
    client = make_client(session)
    make_project(session, client)
    first = build(session, client, entries=[entry(100, dt.date(2026, 2, 2), 8)])
    second = build(session, client, entries=[entry(100, dt.date(2026, 2, 2), 12)])

    assert first.id == second.id
    assert len(second.lines) == 1
    assert second.subtotal_minor == 12 * 8500
    assert len(second.work_logs) == 1


def test_a_sent_invoice_is_never_rewritten(session):
    client = make_client(session)
    make_project(session, client)
    invoice = build(session, client)
    invoice.status = INVOICE_SENT
    session.flush()

    with pytest.raises(billing.InvoiceError, match="already sent"):
        build(session, client, entries=[entry(100, dt.date(2026, 2, 2), 40)])


def test_invoice_numbers_increment_and_never_restart(session):
    client = make_client(session)
    make_project(session, client)
    march = Period(dt.date(2026, 3, 1), dt.date(2026, 3, 31))
    april = Period(dt.date(2026, 4, 1), dt.date(2026, 4, 30))

    february_invoice = build(session, client, period=FEB)
    march_invoice = build(session, client, period=march)
    april_invoice = build(session, client, period=april)

    assert [i.number for i in (february_invoice, march_invoice, april_invoice)] == [
        "INV-2026-0001",
        "INV-2026-0002",
        "INV-2026-0003",
    ]


def test_a_period_cannot_hold_two_live_invoices(session):
    """The database itself rejects double-billing a period."""
    client = make_client(session)
    make_project(session, client)
    build(session, client)
    session.add(
        Invoice(
            client_id=client.id,
            number="INV-2026-9999",
            period_start=FEB.start,
            period_end=FEB.end,
            issued_on=dt.date(2026, 3, 1),
            due_on=dt.date(2026, 3, 31),
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()


def test_a_voided_period_can_be_reissued(session):
    client = make_client(session)
    make_project(session, client)
    invoice = build(session, client)
    invoice.status = INVOICE_VOID
    session.flush()

    assert billing.existing_invoice(session, client, FEB) is None
    reissued = build(session, client)
    assert reissued.id != invoice.id
    assert reissued.number == "INV-2026-0002"


def test_nothing_to_bill_raises_rather_than_writing_an_empty_invoice(session):
    client = make_client(session)
    make_project(session, client)
    with pytest.raises(billing.InvoiceError, match="nothing to bill"):
        build(session, client, entries=[])


# --- scheduling ------------------------------------------------------------------


def test_payable_period_walks_back_to_an_unbilled_month(session):
    """A machine that was off for two months still issues the missed invoices."""
    client = make_client(session)
    make_project(session, client)
    february = build(session, client, period=FEB)
    february.status = INVOICE_SENT
    session.flush()

    assert billing.payable_period(session, client, dt.date(2026, 4, 2)) == Period(
        dt.date(2026, 3, 1), dt.date(2026, 3, 31)
    )


def test_payable_period_is_none_when_everything_is_billed(session):
    client = make_client(session, billing_start=dt.date(2026, 2, 1))
    make_project(session, client)
    march = Period(dt.date(2026, 3, 1), dt.date(2026, 3, 31))
    build(session, client, period=FEB)
    build(session, client, period=march)
    for invoice in session.query(Invoice).all():
        invoice.status = INVOICE_SENT
    session.flush()

    assert billing.payable_period(session, client, dt.date(2026, 4, 2)) is None


def test_a_failed_invoice_makes_its_period_outstanding_again(session):
    """Otherwise a failed delivery is never retried and the month is lost."""
    client = make_client(session, billing_start=dt.date(2026, 2, 1))
    make_project(session, client)
    invoice = build(session, client)
    invoice.status = INVOICE_FAILED
    session.flush()

    assert billing.payable_period(session, client, dt.date(2026, 3, 5)) == FEB


def test_a_draft_invoice_makes_its_period_outstanding(session):
    client = make_client(session, billing_start=dt.date(2026, 2, 1))
    make_project(session, client)
    build(session, client)  # left as a draft

    assert billing.payable_period(session, client, dt.date(2026, 3, 5)) == FEB


def test_a_sent_invoice_takes_its_period_out_of_play(session):
    client = make_client(session, billing_start=dt.date(2026, 2, 1))
    make_project(session, client)
    invoice = build(session, client)
    invoice.status = INVOICE_SENT
    session.flush()

    assert billing.payable_period(session, client, dt.date(2026, 3, 5)) is None


def test_payable_period_never_reaches_back_before_the_client_onboarded(session):
    """A client onboarded in March must not be billed for January."""
    client = make_client(session, billing_start=dt.date(2026, 3, 1))
    make_project(session, client)

    assert billing.payable_period(session, client, dt.date(2026, 4, 2)) == Period(
        dt.date(2026, 3, 1), dt.date(2026, 3, 31)
    )
    # Once March is billed and sent there is nothing left to chase.
    march = build(session, client, period=Period(dt.date(2026, 3, 1), dt.date(2026, 3, 31)))
    march.status = INVOICE_SENT
    session.flush()
    assert billing.payable_period(session, client, dt.date(2026, 4, 2)) is None


def test_invoice_is_not_due_until_after_the_period_closes_and_the_hour_passes(session):
    client = make_client(session)
    assert not billing.is_due(client, FEB, dt.datetime(2026, 2, 28, 9, 0, tzinfo=dt.timezone.utc))
    assert not billing.is_due(client, FEB, dt.datetime(2026, 3, 1, 8, 59, tzinfo=dt.timezone.utc))
    assert billing.is_due(client, FEB, dt.datetime(2026, 3, 1, 9, 0, tzinfo=dt.timezone.utc))
