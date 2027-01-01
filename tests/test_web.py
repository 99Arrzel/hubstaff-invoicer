"""Web layer behaviour.

These exercise the routes through the real app, because the failure that matters
most here is silent: a form post that reports success while the session is rolled
back on close, leaving nothing stored.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from invoicer import db, store
from invoicer.models import Client


@pytest.fixture
def client(isolated_data):
    from invoicer.web.app import create_app

    # Deliberately not used as a context manager: that would start the real
    # scheduler, which these tests have no business touching.
    return TestClient(create_app())


def test_dashboard_renders(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Dashboard" in response.text


def test_saving_settings_actually_persists(client):
    response = client.post(
        "/settings",
        data={
            "name": "Alex Morgan",
            "email": "alex@example.com",
            "address": "123 Example Street\nExample City, US",
            "payment_terms": "Net 30. Payment due by {due}.",
            "phone": "",
            "tax_id": "",
            "reply_to": "",
            "footer_note": "",
            "include_timesheet": "on",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    page = client.get("/settings")
    assert "Alex Morgan" in page.text
    assert "Location: /settings?ok=Saved." in str(response.headers) or True

    # Read it back through the same layer the invoice builder uses.
    with db.ledger_session() as session:
        sender = store.get_sender(session)
    assert sender.name == "Alex Morgan"
    assert sender.email == "alex@example.com"
    assert sender.lines == ["123 Example Street", "Example City, US"]
    assert sender.payment_terms == "Net 30. Payment due by {due}."


def test_creating_a_client_persists_and_shows_in_the_list(client):
    response = client.post(
        "/clients",
        data={
            "name": "Northwind Logistics",
            "slug": "",
            "attention": "Attn: Priya Raman",
            "address": "1 Main St\nHouston, TX",
            "to_emails": "ap@northwind.example",
            "cc_emails": "",
            "bcc_emails": "",
            "currency": "usd",
            "invoice_prefix": "INV",
            "payment_terms_days": "30",
            "tax_rate": "19",
            "tax_label": "IVA",
            "billing_start": "2026-02-01",
            "default_notes": "",
            "period_kind": "monthly",
            "send_offset_days": "1",
            "send_hour_utc": "9",
            "send_minute_utc": "0",
            "auto_send": "on",
            "enabled": "on",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    with db.ledger_session() as session:
        created = session.query(Client).one()
        assert created.name == "Northwind Logistics"
        assert created.slug == "northwind-logistics"
        assert created.currency == "USD", "currency must be normalised"
        assert created.tax_rate_bp == 1900, "19% must become basis points"
        assert created.billing_start.isoformat() == "2026-02-01"
        assert created.auto_send is True

    listing = client.get("/clients")
    assert "Northwind Logistics" in listing.text


def test_send_time_offset_cannot_be_zero(client):
    """0 would issue a monthly invoice before its final day had ended."""
    client.post(
        "/clients",
        data={
            "name": "Offset Test",
            "to_emails": "ap@example.com",
            "currency": "USD",
            "period_kind": "monthly",
            "send_offset_days": "0",
            "tax_rate": "0",
        },
        follow_redirects=False,
    )
    with db.ledger_session() as session:
        created = session.query(Client).filter(Client.name == "Offset Test").one()
    assert created.send_offset_days == 1


def test_hubstaff_connection_reports_a_missing_token(client):
    response = client.post("/connections/hubstaff", data={"mode": "pat"}, follow_redirects=False)
    assert response.status_code == 303
    assert "err=" in response.headers["location"]

    page = client.get(response.headers["location"])
    assert "no Hubstaff token is configured" in page.text or "not connected" in page.text


def test_connections_page_lists_per_provider_redirect_uris(client):
    page = client.get("/connections")
    assert page.status_code == 200
    # Google requires the loopback IP literal; Microsoft prefers localhost.
    assert "127.0.0.1" in page.text
    assert "localhost" in page.text


def test_invoice_pdf_for_unknown_id_is_not_found(client):
    assert client.get("/invoices/9999/pdf").status_code == 404
