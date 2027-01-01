"""PDF rendering.

The invoice's ``pdf_sha256`` is only meaningful as an audit fingerprint if the
same document always renders to the same bytes, so determinism is asserted here
rather than assumed.
"""

from __future__ import annotations

import datetime as dt

from invoicer import fonts
from invoicer.pdf import InvoiceDoc, Line, Party, TimesheetRow, doc_from_payload, doc_to_payload, render_invoice


def sample(**overrides) -> InvoiceDoc:
    values = {
        "number": "INV-2026-0001",
        "currency": "USD",
        "issued_on": dt.date(2026, 3, 1),
        "due_on": dt.date(2026, 3, 31),
        "period_label": "01\u201328 February 2026",
        "sender": Party(name="Alex Morgan", lines=["Example City"], email="alex@example.com"),
        "bill_to": Party(name="Northwind", lines=["Houston"], email="ap@example.com"),
        "lines": [
            Line(
                description="Platform redesign",
                detail="15 days tracked",
                quantity_seconds=int(94.25 * 3600),
                unit_rate_minor=8500,
                amount_minor=801_125,
            )
        ],
        "subtotal_minor": 801_125,
        "total_minor": 801_125,
        "payment_terms": "Net 30.",
        "timesheet": [TimesheetRow(project_label="Platform", day=dt.date(2026, 2, 2), seconds=22500)],
        "include_timesheet": True,
    }
    values.update(overrides)
    return InvoiceDoc(**values)


def test_rendering_the_same_invoice_twice_gives_identical_bytes():
    """Otherwise the stored fingerprint and the reissued PDF disagree."""
    first = render_invoice(sample())
    second = render_invoice(sample())

    assert first == second
    assert first.startswith(b"%PDF")


def test_rerendering_from_the_stored_payload_is_reproducible():
    payload = doc_to_payload(sample())
    assert render_invoice(doc_from_payload(payload)) == render_invoice(sample())


def test_a_changed_amount_changes_the_bytes():
    other = sample(total_minor=801_126, subtotal_minor=801_126)
    assert render_invoice(other) != render_invoice(sample())


def test_payload_round_trip_preserves_every_printed_field():
    original = sample()
    restored = doc_from_payload(doc_to_payload(original))

    assert restored == original


def test_a_pdf_without_a_timesheet_is_a_single_page():
    data = render_invoice(sample(include_timesheet=False, timesheet=[]))
    assert data.count(b"/Type /Page") - data.count(b"/Type /Pages") == 1


def test_the_timesheet_appends_a_page():
    without = render_invoice(sample(include_timesheet=False, timesheet=[]))
    with_sheet = render_invoice(sample())
    assert len(with_sheet) > len(without)
    assert with_sheet.count(b"/Type /Page") - with_sheet.count(b"/Type /Pages") == 2


def test_core_font_fallback_folds_typographic_dashes(monkeypatch):
    """A missing font pack must not stop invoices being issued.

    fpdf2 encodes built-in-font text as latin-1 and raises mid-render on an en
    dash, which every ``period_label`` contains. Folding makes it behave as the
    plain hyphen instead of aborting the run.
    """
    monkeypatch.setattr(fonts, "resolve", lambda: fonts.CORE_FALLBACK)

    folded = render_invoice(sample(period_label="01\u201328 February 2026"))
    plain = render_invoice(sample(period_label="01-28 February 2026"))

    assert folded == plain


def test_core_font_fallback_renders_a_currency_it_cannot_encode(monkeypatch):
    """The euro sign is outside latin-1 and used to abort the render outright."""
    monkeypatch.setattr(fonts, "resolve", lambda: fonts.CORE_FALLBACK)

    data = render_invoice(sample(currency="EUR"))

    assert data.startswith(b"%PDF")


def test_core_font_fallback_renders_accented_names(monkeypatch):
    """Accented latin-1 names are fine and must keep their accents."""
    monkeypatch.setattr(fonts, "resolve", lambda: fonts.CORE_FALLBACK)

    accented = render_invoice(sample(sender=Party(name="Al\u00e9x Morgan")))
    stripped = render_invoice(sample(sender=Party(name="Alex Morgan")))

    assert accented.startswith(b"%PDF")
    assert accented != stripped
