"""Render a demo invoice PDF without any configuration or database.

Useful for checking the layout after a change, and for seeing what the output
looks like before wiring up Hubstaff or email.

    uv run scripts/sample_invoice.py [--timesheet] [--currency EUR]
"""

from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path

from invoicer import money
from invoicer.pdf import InvoiceDoc, Line, Party, TimesheetRow, render_invoice


def build(currency: str, include_timesheet: bool) -> InvoiceDoc:
    rate = 85_00 if currency == "USD" else 75_00
    design_seconds = 63 * 3600 + 45 * 60  # 63.75h
    api_seconds = 31 * 3600 + 12 * 60  # 31.20h

    timesheet = []
    if include_timesheet:
        day = dt.date(2026, 2, 2)
        for i in range(10):
            timesheet.append(
                TimesheetRow(
                    project_label="Platform redesign",
                    day=day + dt.timedelta(days=i),
                    seconds=(6 + (i % 3)) * 3600 + (i * 7 % 60) * 60,
                )
            )
        for i in range(6):
            timesheet.append(
                TimesheetRow(
                    project_label="API integration",
                    day=dt.date(2026, 2, 9) + dt.timedelta(days=i),
                    seconds=(5 + (i % 2)) * 3600 + 15 * 60,
                )
            )

        design_seconds = sum(row.seconds for row in timesheet if row.project_label == "Platform redesign")
        api_seconds = sum(row.seconds for row in timesheet if row.project_label == "API integration")

    design_amount = money.line_amount_minor(rate, design_seconds)
    api_amount = money.line_amount_minor(rate, api_seconds)
    subtotal = design_amount + api_amount
    tax = money.to_minor(money.from_minor(subtotal, currency) * money.to_decimal("0.19"), currency)

    return InvoiceDoc(
        number="INV-2026-0007",
        currency=currency,
        issued_on=dt.date(2026, 3, 1),
        due_on=dt.date(2026, 3, 31),
        period_label="01\u201328 February 2026",
        sender=Party(
            name="Alex Morgan",
            lines=["123 Example Street, Suite 4", "Example City, US"],
            email="alex@example.com",
            tax_id="DEMO-1234",
        ),
        bill_to=Party(
            name="Northwind Logistics Inc.",
            lines=[
                "Attn: Priya Raman, Accounts Payable",
                "4400 Post Oak Blvd, Suite 1200",
                "Houston, TX 77027",
                "United States",
            ],
            email="ap@northwind.example",
        ),
        lines=[
            Line(
                description="Platform redesign",
                detail="Design and front-end implementation",
                quantity_seconds=design_seconds,
                unit_rate_minor=rate,
                amount_minor=design_amount,
            ),
            Line(
                description="API integration",
                detail="Time tracked in Hubstaff against project 101",
                quantity_seconds=api_seconds,
                unit_rate_minor=rate,
                amount_minor=api_amount,
            ),
        ],
        subtotal_minor=subtotal,
        tax_minor=tax,
        total_minor=subtotal + tax,
        tax_rate_bp=1900,
        tax_label="IVA",
        notes="Thank you for your business. Wire details supplied separately on request.",
        payment_terms="Net 30. Payment due by 31 March 2026.",
        timesheet=timesheet,
        include_timesheet=include_timesheet,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--currency", default="USD")
    parser.add_argument("--timesheet", action="store_true")
    parser.add_argument("--out", default="out/sample-invoice.pdf")
    args = parser.parse_args()

    from invoicer import fonts

    resolved = fonts.resolve()
    print(f"font family : {resolved.family}")
    print(f"unicode     : {resolved.unicode}")
    print(f"regular     : {resolved.regular}")

    doc = build(args.currency, args.timesheet)
    data = render_invoice(doc)
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)

    pages = data.count(b"/Type /Page") - data.count(b"/Type /Pages")
    print(f"wrote       : {path} ({len(data):,} bytes, ~{pages} page(s))")
    print(f"total       : {money.format_minor(doc.total_minor, doc.currency)}")


if __name__ == "__main__":
    main()
