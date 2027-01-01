"""The whole chain: tracked time in, PDF out, delivered mail.

This is the test that proves the product works. It runs the real scheduler
dispatch path against a stubbed Hubstaff and a real SMTP server, so aggregation,
rendering, MIME assembly, delivery and the ledger are all exercised together.
"""

from __future__ import annotations

import datetime as dt
import email
import hashlib

import pytest

from invoicer import billing, db, mail, pipeline, send, store
from invoicer.config import settings
from invoicer.hubstaff import HubstaffUser
from invoicer.models import INVOICE_FAILED, INVOICE_SENT, Client, Invoice, Project, SendEvent
from invoicer.periods import Period

FEB = Period(dt.date(2026, 2, 1), dt.date(2026, 2, 28))
ME = 42
OTHER_CONTRACTOR = 99
PROJECT = 100
OTHER_PROJECT = 999


class FakeHubstaff:
    """Stands in for the API, and records what it was asked for."""

    def __init__(self, entries: list[billing.TimeEntry]) -> None:
        self._entries = entries
        self.windows: list[tuple[int, dt.date, dt.date]] = []

    def me(self, organization_id: int) -> HubstaffUser:
        return HubstaffUser(id=ME, name="Alex Morgan", email="alex@example.com")

    def activities(self, organization_id: int, start: dt.date, end: dt.date):
        self.windows.append((organization_id, start, end))
        return [entry for entry in self._entries if start <= entry.day <= end]


def entry(project_id: int, day: dt.date, hours: float, user_id: int = ME) -> billing.TimeEntry:
    return billing.TimeEntry(
        project_id=project_id, day=day, seconds=int(hours * 3600), user_id=user_id
    )


@pytest.fixture
def configured(isolated_data, smtp_server, monkeypatch):
    """A fully configured app: sender, client, project, working SMTP."""
    port, sink = smtp_server

    with db.ledger_session() as session:
        store.save_sender(
            session,
            store.SenderProfile(
                name="Alex Morgan",
                email="alex@example.com",
                lines=["123 Example Street", "Example City, US"],
                tax_id="DEMO-1234",
                payment_terms="Net 30. Payment due by {due}.",
            ),
        )
        client = Client(
            slug="northwind",
            name="Northwind Logistics Inc.",
            attention="Attn: Priya Raman",
            address_lines=["4400 Post Oak Blvd", "Houston, TX 77027"],
            to_emails=["ap@northwind.example"],
            cc_emails=["finance@northwind.example"],
            currency="USD",
            invoice_prefix="INV",
            period_kind="monthly",
            send_offset_days=1,
            send_hour_utc=9,
            payment_terms_days=30,
            billing_start=dt.date(2026, 2, 1),
            auto_send=True,
            enabled=True,
        )
        session.add(client)
        session.flush()
        session.add(
            Project(
                client_id=client.id,
                hubstaff_org_id=7,
                hubstaff_project_id=PROJECT,
                hubstaff_project_name="Platform redesign",
                rate_minor=8500,
                rate_unit="hour",
            )
        )
        session.flush()

    # A real SMTP server, with TLS off because aiosmtpd has no certificate here.
    store.set_secret("smtp.host", "127.0.0.1")
    store.set_secret("smtp.port", str(port))
    store.set_secret("smtp.security", "none")
    store.set_secret("smtp.from", "alex@example.com")
    mail.set_active_provider("smtp")

    fake = FakeHubstaff(
        [
            entry(PROJECT, dt.date(2026, 2, 2), 4.0),
            entry(PROJECT, dt.date(2026, 2, 3), 3.5),
            # Another contractor's time on the same project must not be billed.
            entry(PROJECT, dt.date(2026, 2, 4), 8.0, user_id=OTHER_CONTRACTOR),
            # A different project must not be billed to this client.
            entry(OTHER_PROJECT, dt.date(2026, 2, 5), 5.0),
        ]
    )
    monkeypatch.setattr(pipeline, "make_hubstaff_client", lambda: fake)

    return {"sink": sink, "fake": fake, "port": port}


def _due_now() -> dt.datetime:
    """Just after the period closed and its 09:00 UTC send time passed."""
    return dt.datetime(2026, 3, 1, 10, 0, tzinfo=dt.timezone.utc)


def test_a_closed_period_is_invoiced_and_delivered(configured):
    sink = configured["sink"]

    with db.ledger_session() as session:
        outcome = pipeline.dispatch_due(session, now=_due_now())

    assert any("sent INV-2026-0001" in note for note in outcome.notes), outcome.notes
    assert len(sink.envelopes) == 1, "exactly one invoice email should be delivered"

    envelope = sink.envelopes[0]
    assert envelope.mail_from == "alex@example.com"
    assert sorted(envelope.rcpt_tos) == ["ap@northwind.example", "finance@northwind.example"]

    message = email.message_from_bytes(envelope.content)
    assert "INV-2026-0001" in message["Subject"]

    attachments = [p for p in message.walk() if p.get_content_type() == "application/pdf"]
    assert len(attachments) == 1
    pdf = attachments[0].get_payload(decode=True)
    assert pdf.startswith(b"%PDF")
    assert len(pdf) > 2000


def test_the_billed_amount_covers_only_this_contractors_time(configured):
    with db.ledger_session() as session:
        pipeline.dispatch_due(session, now=_due_now())
        invoice = session.query(Invoice).one()

        # 4.0h + 3.5h at 85.00/h, excluding the other contractor's 8h and project 999.
        assert invoice.subtotal_minor == 637_50
        assert invoice.total_minor == 637_50
        assert invoice.total_seconds == int(7.5 * 3600)
        assert len(invoice.lines) == 1
        assert len(invoice.work_logs) == 2
        assert {log.day for log in invoice.work_logs} == {
            dt.date(2026, 2, 2),
            dt.date(2026, 2, 3),
        }


def test_the_invoice_records_which_message_was_sent_and_to_whom(configured):
    with db.ledger_session() as session:
        pipeline.dispatch_due(session, now=_due_now())
        invoice = session.query(Invoice).one()
        event = session.query(SendEvent).one()

        assert invoice.status == INVOICE_SENT
        assert invoice.sent_at is not None
        assert event.status == "sent"
        assert event.provider == "smtp"
        assert event.trigger == "scheduled"
        assert event.to_emails == ["ap@northwind.example"]
        assert event.cc_emails == ["finance@northwind.example"]
        assert invoice.pdf_sha256 == hashlib.sha256(send.render(invoice).pdf).hexdigest()


def test_the_attached_pdf_is_byte_identical_to_the_one_served_later(configured):
    """What the client received must be reproducible from the local ledger."""
    sink = configured["sink"]

    with db.ledger_session() as session:
        pipeline.dispatch_due(session, now=_due_now())
        invoice = session.query(Invoice).one()
        delivered = email.message_from_bytes(sink.envelopes[0].content)
        attached = next(
            p.get_payload(decode=True)
            for p in delivered.walk()
            if p.get_content_type() == "application/pdf"
        )
        # send.render is what the /invoices/{id}/pdf route serves.
        assert attached == send.render(invoice).pdf


def test_the_pdf_is_written_to_disk_for_the_user(configured):
    with db.ledger_session() as session:
        pipeline.dispatch_due(session, now=_due_now())
        invoice = session.query(Invoice).one()
        path = settings.out_dir / "northwind" / "INV-2026-0001.pdf"
        assert path.exists()
        assert path.read_bytes() == send.render(invoice).pdf


def test_the_same_period_is_never_billed_twice(configured):
    """The most expensive possible bug: a client billed twice for one month."""
    sink = configured["sink"]

    with db.ledger_session() as session:
        pipeline.dispatch_due(session, now=_due_now())
    with db.ledger_session() as session:
        pipeline.dispatch_due(session, now=_due_now() + dt.timedelta(hours=6))
    with db.ledger_session() as session:
        pipeline.dispatch_due(session, now=_due_now() + dt.timedelta(days=3))

    assert len(sink.envelopes) == 1, "repeat runs must not resend a sent invoice"

    with db.ledger_session() as session:
        assert session.query(Invoice).count() == 1
        assert session.query(SendEvent).count() == 1


def test_nothing_is_sent_before_the_scheduled_time(configured):
    sink = configured["sink"]

    with db.ledger_session() as session:
        # The period ended 28 Feb and the send time is 09:00 UTC on 1 March, so
        # 08:00 on 1 March is inside the window where it must not go out yet.
        outcome = pipeline.dispatch_due(session, now=dt.datetime(2026, 3, 1, 8, 0, tzinfo=dt.timezone.utc))
        assert session.query(Invoice).count() == 0

    assert sink.envelopes == []
    assert any("not yet due" in note for note in outcome.notes), outcome.notes


def test_nothing_is_attempted_before_the_period_has_closed(configured):
    sink = configured["sink"]

    with db.ledger_session() as session:
        # February is still running, so there is no closed period to invoice.
        pipeline.dispatch_due(session, now=dt.datetime(2026, 2, 28, 23, 0, tzinfo=dt.timezone.utc))
        assert session.query(Invoice).count() == 0

    assert sink.envelopes == []


def test_a_period_with_no_tracked_time_produces_no_invoice(configured):
    configured["fake"]._entries = []

    with db.ledger_session() as session:
        outcome = pipeline.dispatch_due(session, now=_due_now())
        assert session.query(Invoice).count() == 0

    assert configured["sink"].envelopes == []
    assert any("no tracked time" in note for note in outcome.notes), outcome.notes


def test_a_mail_failure_is_recorded_and_retried_on_the_next_run(configured, monkeypatch):
    """A broken mailbox must leave an audit trail, not a silent gap."""
    sink = configured["sink"]

    def exploding_mailer(*args, **kwargs):
        raise mail.MailError("mailbox refused the connection")

    real_build = mail.build_mailer
    monkeypatch.setattr(mail, "build_mailer", exploding_mailer)

    with db.ledger_session() as session:
        outcome = pipeline.dispatch_due(session, now=_due_now())
        invoice = session.query(Invoice).one()
        assert invoice.status == INVOICE_FAILED
        event = session.query(SendEvent).one()
        assert event.status == "failed"
        assert "refused the connection" in event.error

    assert any("send failed" in note for note in outcome.notes), outcome.notes
    assert sink.envelopes == []

    # The mailbox comes back; the same invoice goes out on the next tick, and the
    # ledger keeps both the failed attempt and the successful one.
    monkeypatch.setattr(mail, "build_mailer", real_build)
    with db.ledger_session() as session:
        pipeline.dispatch_due(session, now=_due_now() + dt.timedelta(hours=6))

    assert len(sink.envelopes) == 1
    with db.ledger_session() as session:
        invoice = session.query(Invoice).one()
        assert invoice.status == INVOICE_SENT
        assert session.query(Invoice).count() == 1, "the failure must not spawn a new invoice"
        assert [e.status for e in session.query(SendEvent).order_by(SendEvent.id)] == [
            "failed",
            "sent",
        ]


def test_manual_preview_matches_what_the_scheduler_would_send(configured):
    """The preview the user sees must equal the amounts the automatic run bills."""
    with db.ledger_session() as session:
        client = session.query(Client).one()
        period = pipeline.period_for_preview(session, client, today=dt.date(2026, 3, 1))
        totals = pipeline.preview(session, client, period)

    assert period == FEB
    preview_subtotal = sum(row.amount_minor for row in totals)
    assert preview_subtotal == 637_50

    with db.ledger_session() as session:
        pipeline.dispatch_due(session, now=_due_now())
        invoice = session.query(Invoice).one()
        assert invoice.subtotal_minor == preview_subtotal
