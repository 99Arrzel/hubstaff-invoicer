"""Invoice PDF rendering.

Takes plain dataclasses rather than ORM objects so the layout can be exercised in
tests and previewed from fixture data without touching the database.
"""

from __future__ import annotations

import datetime as dt
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from io import BytesIO

from fpdf import FPDF, XPos, YPos
from fpdf.enums import TableBordersLayout, TableCellFillMode
from fpdf.fonts import FontFace

from . import fonts, money
from .models import RATE_DAILY, RATE_FIXED, RATE_HOURLY

LEFT = 18.0
RIGHT = 18.0
TOP = 16.0
PAGE_W = 210.0
CONTENT_W = PAGE_W - LEFT - RIGHT  # 174mm

INK = (17, 24, 39)
MUTED = (110, 116, 128)
RULE = (222, 226, 230)
BAND = (243, 244, 246)


@dataclass(frozen=True, slots=True)
class Party:
    name: str
    lines: list[str] = field(default_factory=list)
    email: str = ""
    tax_id: str = ""
    phone: str = ""


@dataclass(frozen=True, slots=True)
class Line:
    description: str
    detail: str = ""
    quantity_seconds: int = 0
    quantity_days: int = 0
    unit_rate_minor: int = 0
    amount_minor: int = 0
    rate_unit: str = RATE_HOURLY


@dataclass(frozen=True, slots=True)
class TimesheetRow:
    project_label: str
    day: date
    seconds: int
    rate_unit: str = RATE_HOURLY


@dataclass(frozen=True, slots=True)
class InvoiceDoc:
    number: str
    currency: str
    issued_on: date
    due_on: date
    period_label: str
    sender: Party
    bill_to: Party
    lines: list[Line]
    subtotal_minor: int = 0
    tax_minor: int = 0
    total_minor: int = 0
    tax_rate_bp: int = 0
    tax_label: str = "VAT"
    notes: str = ""
    payment_terms: str = ""
    timesheet: list[TimesheetRow] = field(default_factory=list)
    include_timesheet: bool = False
    footer_note: str = ""


# Characters that carry meaning but cannot be drawn by the built-in PDF fonts.
# Folding them keeps a period label or a client name from aborting the render.
_FOLD = str.maketrans(
    {
        "\u2013": "-",
        "\u2014": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2026": "...",
        "\u00a0": " ",
        "\u2212": "-",
        "\u2022": "-",
    }
)


def _ascii_fold(text: str) -> str:
    """Best-effort ASCII for text destined for a built-in PDF font."""
    text = text.translate(_FOLD)
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return text


class _InvoicePDF(FPDF):
    """An FPDF that degrades gracefully when only the built-in fonts exist.

    fpdf2 normalizes every piece of drawn text through this method, so folding
    here covers cells, multi-cells and anything added later, instead of relying
    on each call site to sanitize its own strings.
    """

    def __init__(self, *args, unicode_font: bool = True, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._unicode_font = unicode_font

    def normalize_text(self, text: str) -> str:
        if not self._unicode_font:
            text = _ascii_fold(text)
        return super().normalize_text(text)


def render_invoice(doc: InvoiceDoc) -> bytes:
    font = fonts.resolve()
    pdf = _InvoicePDF(orientation="P", unit="mm", format="A4", unicode_font=font.unicode)
    pdf.set_margins(LEFT, TOP, RIGHT)
    pdf.set_auto_page_break(auto=True, margin=22)
    # Pin the document timestamp to the invoice date. Left to default, fpdf2
    # stamps the current time, which makes the same invoice render to different
    # bytes on every call and would defeat the payload fingerprint we store.
    pdf.set_creation_date(dt.datetime.combine(doc.issued_on, dt.time.min))
    _register_fonts(pdf, font)

    pdf.add_page()
    _header(pdf, doc, font)
    _parties(pdf, doc, font)
    _lines(pdf, doc, font)
    _totals(pdf, doc, font)
    _closing(pdf, doc, font)
    if doc.include_timesheet and doc.timesheet:
        _timesheet(pdf, doc, font)

    buffer = BytesIO()
    pdf.output(buffer)
    return buffer.getvalue()


# --- internals -----------------------------------------------------------------


def _register_fonts(pdf: FPDF, font: fonts.FontSet) -> None:
    if font.unicode and font.regular and font.bold:
        pdf.add_font(font.family, "", str(font.regular))
        pdf.add_font(font.family, "B", str(font.bold))


def _set(pdf: FPDF, font: fonts.FontSet, size: float, style: str = "") -> None:
    if style == "B" and not font.unicode:
        pdf.set_font(font.family, "B", size)
    else:
        pdf.set_font(font.family, style, size)


def _text(
    pdf: FPDF,
    height: float,
    body: str,
    *,
    align: str = "L",
    width: float = 0.0,
    x: float | None = None,
) -> None:
    if x is not None:
        pdf.set_x(x)
    pdf.cell(
        w=width or CONTENT_W,
        h=height,
        text=body,
        align=align,
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
    )


def _label(pdf: FPDF, font: fonts.FontSet, body: str, size: float = 7.5) -> None:
    """Small letter-spaced section label."""
    _set(pdf, font, size)
    pdf.set_text_color(*MUTED)
    pdf.set_char_spacing(0.5)
    pdf.cell(w=CONTENT_W, h=5, text=body.upper(), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_char_spacing(0)


def _rule(pdf: FPDF, gap_before: float = 1.5, gap_after: float = 4.0) -> None:
    pdf.ln(gap_before)
    pdf.set_draw_color(*RULE)
    pdf.set_line_width(0.3)
    y = pdf.get_y()
    pdf.line(LEFT, y, PAGE_W - RIGHT, y)
    pdf.ln(gap_after)


def _header(pdf: FPDF, doc: InvoiceDoc, font: fonts.FontSet) -> None:
    top = pdf.get_y()
    right_x = PAGE_W - RIGHT

    # Sender block, left column.
    _set(pdf, font, 14, "B")
    pdf.set_text_color(*INK)
    _text(pdf, 7, doc.sender.name, width=110)

    _set(pdf, font, 8.5)
    pdf.set_text_color(*MUTED)
    for line in doc.sender.lines:
        _text(pdf, 4.6, line, width=110)
    if doc.sender.email:
        _text(pdf, 4.6, doc.sender.email, width=110)
    if doc.sender.phone:
        _text(pdf, 4.6, doc.sender.phone, width=110)
    if doc.sender.tax_id:
        _text(pdf, 4.6, f"Tax ID {doc.sender.tax_id}", width=110)

    # Meta block, right column, drawn from the same top line.
    pdf.set_xy(right_x - 70, top)
    _set(pdf, font, 20, "B")
    pdf.set_text_color(*INK)
    _text(pdf, 9, "INVOICE", align="R", width=70, x=right_x - 70)

    meta = [
        ("Number", doc.number),
        ("Issued", doc.issued_on.strftime("%d %b %Y")),
        ("Due", doc.due_on.strftime("%d %b %Y")),
        ("Period", doc.period_label),
    ]
    for key, value in meta:
        y = pdf.get_y()
        _set(pdf, font, 8.5)
        pdf.set_text_color(*MUTED)
        pdf.set_xy(right_x - 70, y)
        pdf.cell(w=20, h=4.6, text=key, align="L", new_x=XPos.RIGHT, new_y=YPos.TOP)
        _set(pdf, font, 8.5, "B")
        pdf.set_text_color(*INK)
        pdf.cell(w=50, h=4.6, text=value, align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    pdf.set_xy(LEFT, max(pdf.get_y(), top + 40))
    _rule(pdf)


def _parties(pdf: FPDF, doc: InvoiceDoc, font: fonts.FontSet) -> None:
    _label(pdf, font, "Bill to")
    _set(pdf, font, 11, "B")
    pdf.set_text_color(*INK)
    _text(pdf, 5.4, doc.bill_to.name)

    _set(pdf, font, 8.5)
    pdf.set_text_color(*MUTED)
    if doc.bill_to.lines:
        for line in doc.bill_to.lines:
            _text(pdf, 4.2, line)
    if doc.bill_to.tax_id:
        _text(pdf, 4.2, f"Tax ID {doc.bill_to.tax_id}")
    if doc.bill_to.email:
        _text(pdf, 4.2, doc.bill_to.email)
    pdf.ln(3)


def _quantity_cell(line: Line) -> str:
    if line.rate_unit == RATE_DAILY:
        return f"{line.quantity_days:g}"
    if line.rate_unit == RATE_FIXED:
        return "1"
    return money.format_hours(line.quantity_seconds)


def _rate_cell(line: Line, currency: str, unicode_ok: bool) -> str:
    unit = {"hour": "/hr", "day": "/day", "fixed": ""}.get(line.rate_unit, "")
    return money.format_minor(line.unit_rate_minor, currency, unicode_ok=unicode_ok) + unit


def _lines(pdf: FPDF, doc: InvoiceDoc, font: fonts.FontSet) -> None:
    unicode_ok = font.unicode
    headings = ("Description", "Qty", "Rate", "Amount")
    face = FontFace(emphasis="BOLD", size_pt=8, color=INK, fill_color=BAND)

    with pdf.table(
        width=CONTENT_W,
        col_widths=(90.0, 24.0, 30.0, 30.0),
        text_align=("LEFT", "RIGHT", "RIGHT", "RIGHT"),
        borders_layout=TableBordersLayout.MINIMAL,
        cell_fill_mode=TableCellFillMode.NONE,
        headings_style=face,
        line_height=5.6,
        padding=(1.8, 2.0, 1.8, 2.0),
        first_row_as_headings=True,
    ) as table:
        row = table.row()
        for heading in headings:
            row.cell(heading)

        for line in doc.lines:
            row = table.row()
            row.cell(line.description + (f"\n{line.detail}" if line.detail else ""))
            row.cell(_quantity_cell(line))
            row.cell(_rate_cell(line, doc.currency, unicode_ok))
            row.cell(money.format_minor(line.amount_minor, doc.currency, unicode_ok=unicode_ok))

    pdf.ln(4)


def _totals(pdf: FPDF, doc: InvoiceDoc, font: fonts.FontSet) -> None:
    unicode_ok = font.unicode
    label_w = 42.0
    value_w = 38.0
    x = PAGE_W - RIGHT - label_w - value_w

    def row(label: str, value: str, *, bold: bool = False, size: float = 9.0) -> None:
        y = pdf.get_y()
        _set(pdf, font, size, "B" if bold else "")
        pdf.set_text_color(*(INK if bold else MUTED))
        pdf.set_xy(x, y)
        pdf.cell(w=label_w, h=6 if bold else 5.4, text=label, align="R", new_x=XPos.RIGHT, new_y=YPos.TOP)
        pdf.set_text_color(*INK)
        _set(pdf, font, size, "B" if bold else "")
        pdf.cell(w=value_w, h=6 if bold else 5.4, text=value, align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    row("Subtotal", money.format_minor(doc.subtotal_minor, doc.currency, unicode_ok=unicode_ok))
    if doc.tax_rate_bp:
        pct = doc.tax_rate_bp / 100
        row(
            f"{doc.tax_label} {pct:g}%",
            money.format_minor(doc.tax_minor, doc.currency, unicode_ok=unicode_ok),
        )

    pdf.ln(0.8)
    pdf.set_draw_color(*RULE)
    y = pdf.get_y()
    pdf.line(x, y, PAGE_W - RIGHT, y)
    pdf.ln(1.6)

    row("Total due", money.format_minor(doc.total_minor, doc.currency, unicode_ok=unicode_ok), bold=True, size=11)

    _set(pdf, font, 8)
    pdf.set_text_color(*MUTED)
    words = money.amount_words(money.from_minor(doc.total_minor, doc.currency), doc.currency)
    pdf.set_x(x - 20)
    pdf.multi_cell(
        w=label_w + value_w + 20,
        h=4.4,
        text=f"{words}",
        align="R",
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
    )
    pdf.ln(5)


def _closing(pdf: FPDF, doc: InvoiceDoc, font: fonts.FontSet) -> None:
    pdf.set_x(LEFT)
    if doc.payment_terms:
        _label(pdf, font, "Payment terms")
        _set(pdf, font, 9)
        pdf.set_text_color(*INK)
        pdf.set_x(LEFT)
        pdf.multi_cell(w=CONTENT_W, h=4.6, text=doc.payment_terms, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(2.5)

    if doc.notes:
        _label(pdf, font, "Notes")
        _set(pdf, font, 9)
        pdf.set_text_color(*MUTED)
        pdf.set_x(LEFT)
        pdf.multi_cell(w=CONTENT_W, h=4.6, text=doc.notes, new_x=XPos.LMARGIN, new_y=YPos.NEXT)


def _timesheet(pdf: FPDF, doc: InvoiceDoc, font: fonts.FontSet) -> None:
    pdf.add_page()
    _set(pdf, font, 13, "B")
    pdf.set_text_color(*INK)
    _text(pdf, 8, f"Timesheet {doc.period_label}")
    _set(pdf, font, 8.5)
    pdf.set_text_color(*MUTED)
    _text(pdf, 5, f"Invoice {doc.number}")
    pdf.ln(3)

    rows = sorted(doc.timesheet, key=lambda r: (r.project_label, r.day))
    totals: dict[str, int] = {}
    for row in rows:
        totals[row.project_label] = totals.get(row.project_label, 0) + row.seconds

    single_project = len(totals) <= 1

    with pdf.table(
        width=CONTENT_W,
        col_widths=(30.0, 124.0, 20.0),
        text_align=("LEFT", "LEFT", "RIGHT"),
        borders_layout=TableBordersLayout.MINIMAL,
        cell_fill_mode=TableCellFillMode.ROWS,
        cell_fill_color=BAND,
        line_height=5.4,
        padding=(1.4, 2.0, 1.4, 2.0),
        headings_style=FontFace(emphasis="BOLD", size_pt=8, color=INK),
    ) as table:
        row = table.row()
        row.cell("Date")
        row.cell("Project")
        row.cell("Hours")

        for entry in rows:
            row = table.row()
            row.cell(entry.day.strftime("%a %d %b %Y"))
            row.cell(entry.project_label if not single_project else entry.project_label)
            row.cell(money.format_hours(entry.seconds))

        for label, seconds in sorted(totals.items()):
            row = table.row()
            row.cell("")
            row.cell(f"Subtotal \u2014 {label}")
            row.cell(money.format_hours(seconds))

        row = table.row()
        row.cell("")
        row.cell("Total")
        row.cell(money.format_hours(sum(totals.values())))


def render_from_payload(payload: dict) -> bytes:
    """Render from the JSON-safe payload stored with an invoice.

    Lets a sent invoice's exact PDF be reproduced later for an audit, even after
    the client's rates or address have changed.
    """
    return render_invoice(doc_from_payload(payload))


def doc_from_payload(payload: dict) -> InvoiceDoc:
    return InvoiceDoc(
        number=payload["number"],
        currency=payload["currency"],
        issued_on=date.fromisoformat(payload["issued_on"]),
        due_on=date.fromisoformat(payload["due_on"]),
        period_label=payload["period_label"],
        sender=Party(**payload["sender"]),
        bill_to=Party(**payload["bill_to"]),
        lines=[Line(**line) for line in payload.get("lines", [])],
        subtotal_minor=payload.get("subtotal_minor", 0),
        tax_minor=payload.get("tax_minor", 0),
        total_minor=payload.get("total_minor", 0),
        tax_rate_bp=payload.get("tax_rate_bp", 0),
        tax_label=payload.get("tax_label", "VAT"),
        notes=payload.get("notes", ""),
        payment_terms=payload.get("payment_terms", ""),
        timesheet=[
            TimesheetRow(
                project_label=row["project_label"],
                day=date.fromisoformat(row["day"]),
                seconds=row["seconds"],
                rate_unit=row.get("rate_unit", RATE_HOURLY),
            )
            for row in payload.get("timesheet", [])
        ],
        include_timesheet=payload.get("include_timesheet", False),
    )


def doc_to_payload(doc: InvoiceDoc) -> dict:
    return {
        "number": doc.number,
        "currency": doc.currency,
        "issued_on": doc.issued_on.isoformat(),
        "due_on": doc.due_on.isoformat(),
        "period_label": doc.period_label,
        "sender": {
            "name": doc.sender.name,
            "lines": doc.sender.lines,
            "email": doc.sender.email,
            "tax_id": doc.sender.tax_id,
            "phone": doc.sender.phone,
        },
        "bill_to": {
            "name": doc.bill_to.name,
            "lines": doc.bill_to.lines,
            "email": doc.bill_to.email,
            "tax_id": doc.bill_to.tax_id,
            "phone": doc.bill_to.phone,
        },
        "lines": [
            {
                "description": line.description,
                "detail": line.detail,
                "quantity_seconds": line.quantity_seconds,
                "quantity_days": line.quantity_days,
                "unit_rate_minor": line.unit_rate_minor,
                "amount_minor": line.amount_minor,
                "rate_unit": line.rate_unit,
            }
            for line in doc.lines
        ],
        "subtotal_minor": doc.subtotal_minor,
        "tax_minor": doc.tax_minor,
        "total_minor": doc.total_minor,
        "tax_rate_bp": doc.tax_rate_bp,
        "tax_label": doc.tax_label,
        "notes": doc.notes,
        "payment_terms": doc.payment_terms,
        "timesheet": [
            {
                "project_label": row.project_label,
                "day": row.day.isoformat(),
                "seconds": row.seconds,
                "rate_unit": row.rate_unit,
            }
            for row in doc.timesheet
        ],
        "include_timesheet": doc.include_timesheet,
    }
