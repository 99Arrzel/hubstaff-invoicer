"""Invoice ledger, preview, generation and sending."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from .. import billing, db, mail, pipeline, send, store
from ..models import INVOICE_SENT, INVOICE_VOID, Client, Invoice
from ..periods import current_period
from .app import parse_date, redirect, render

router = APIRouter()

STATUS_LABELS = {
    "draft": "Draft",
    "sent": "Sent",
    "failed": "Failed",
    "void": "Void",
}


@router.get("/invoices", response_class=HTMLResponse)
def ledger(
    request: Request,
    client: str = "",
    status: str = "",
    session: Session = Depends(db.get_ledger),
):
    query = session.query(Invoice).order_by(Invoice.period_end.desc(), Invoice.id.desc())
    if client:
        query = query.join(Client).filter(Client.slug == client)
    if status:
        query = query.filter(Invoice.status == status)

    invoices = query.limit(300).all()
    totals = {}
    for invoice in invoices:
        key = invoice.currency
        totals.setdefault(key, {"billed": 0, "sent": 0})
        totals[key]["billed"] += invoice.total_minor
        if invoice.status == INVOICE_SENT:
            totals[key]["sent"] += invoice.total_minor

    return render(
        request,
        "invoices.html",
        active="invoices",
        invoices=invoices,
        clients=session.query(Client).order_by(Client.name).all(),
        filter_client=client,
        filter_status=status,
        status_labels=STATUS_LABELS,
        totals=totals,
    )


@router.get("/invoices/{invoice_id}", response_class=HTMLResponse)
def invoice_detail(
    request: Request,
    invoice_id: int,
    session: Session = Depends(db.get_ledger),
):
    invoice = session.get(Invoice, invoice_id)
    if invoice is None:
        return redirect("/invoices", err="No such invoice.")
    return render(
        request,
        "invoice_detail.html",
        active="invoices",
        invoice=invoice,
        client=invoice.client,
        status_labels=STATUS_LABELS,
        mail_ready=mail.is_connected(),
        provider=mail.active_provider(),
    )


@router.get("/invoices/{invoice_id}/pdf")
def invoice_pdf(invoice_id: int, session: Session = Depends(db.get_ledger), download: int = 0):
    """Regenerate the PDF from the invoice's frozen payload and serve it.

    Rendered on demand rather than stored, so what you see is always the same
    document the client received.
    """
    invoice = session.get(Invoice, invoice_id)
    if invoice is None:
        return Response("No such invoice", status_code=404)

    try:
        rendered = send.render(invoice)
    except send.SendError as exc:
        return Response(str(exc), status_code=409)

    disposition = "attachment" if download else "inline"
    return Response(
        rendered.pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{disposition}; filename="{rendered.filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/invoices/{invoice_id}/send")
def send_now(invoice_id: int, session: Session = Depends(db.get_ledger)):
    invoice = session.get(Invoice, invoice_id)
    if invoice is None:
        return redirect("/invoices", err="No such invoice.")
    if invoice.status == INVOICE_SENT:
        return redirect(f"/invoices/{invoice_id}", err="That invoice was already sent.")

    try:
        send.send_invoice(
            session,
            invoice,
            invoice.client,
            store.get_sender(session),
            trigger="manual",
        )
    except send.SendError as exc:
        return redirect(f"/invoices/{invoice_id}", err=str(exc))

    return redirect(f"/invoices/{invoice_id}", ok=f"Sent to {', '.join(invoice.client.to_emails)}.")


@router.post("/invoices/{invoice_id}/void")
def void_invoice(invoice_id: int, session: Session = Depends(db.get_ledger)):
    invoice = session.get(Invoice, invoice_id)
    if invoice is None:
        return redirect("/invoices", err="No such invoice.")
    invoice.status = INVOICE_VOID
    session.flush()
    return redirect(f"/invoices/{invoice_id}", ok="Marked void. The period can now be reissued.")


@router.post("/invoices/{invoice_id}/reopen")
def reopen_invoice(invoice_id: int, session: Session = Depends(db.get_ledger)):
    """Return a failed invoice to draft so it can be regenerated and retried."""
    invoice = session.get(Invoice, invoice_id)
    if invoice is None:
        return redirect("/invoices", err="No such invoice.")
    if invoice.status == INVOICE_SENT:
        return redirect(f"/invoices/{invoice_id}", err="Sent invoices cannot be reopened.")
    invoice.status = "draft"
    session.flush()
    return redirect(f"/invoices/{invoice_id}", ok="Back to draft.")


# --- preview and generation -----------------------------------------------------


@router.get("/clients/{client_id}/preview", response_class=HTMLResponse)
def preview(
    request: Request,
    client_id: int,
    start: str = "",
    session: Session = Depends(db.get_ledger),
):
    """Show exactly what would be billed, before anything is written or sent."""
    client = session.get(Client, client_id)
    if client is None:
        return redirect("/clients", err="No such client.")

    chosen = parse_date(start)
    period = (
        current_period(client.period_kind, chosen)
        if chosen
        else pipeline.period_for_preview(session, client)
    )

    totals = []
    entries_count = 0
    error = ""
    try:
        entries = pipeline.collect_entries(client, period)
        entries_count = len(entries)
        totals = billing.aggregate(client, entries)
    except pipeline.PipelineError as exc:
        error = str(exc)
    except Exception as exc:  # noqa: BLE001 - Hubstaff errors are shown, not raised
        error = str(exc)

    subtotal = sum(row.amount_minor for row in totals)
    tax = billing.compute_tax(subtotal, client.tax_rate_bp, client.currency)
    existing = billing.existing_invoice(session, client, period)

    return render(
        request,
        "preview.html",
        active="clients",
        client=client,
        period=period,
        details=client.period_kind,
        totals=totals,
        entries_count=entries_count,
        subtotal=subtotal,
        tax=tax,
        total=subtotal + tax,
        error=error,
        existing=existing,
        due_label=pipeline.due_label(client, period),
        billable=pipeline.hubstaff_available(),
    )


@router.post("/clients/{client_id}/generate")
async def generate(
    request: Request,
    client_id: int,
    session: Session = Depends(db.get_ledger),
):
    client = session.get(Client, client_id)
    if client is None:
        return redirect("/clients", err="No such client.")

    form = await request.form()
    period = (
        current_period(client.period_kind, parse_date(str(form.get("start", ""))))
        if parse_date(str(form.get("start", "")))
        else pipeline.period_for_preview(session, client)
    )

    try:
        invoice = pipeline.build_invoice(session, client, period)
    except pipeline.PipelineError as exc:
        return redirect(f"/clients/{client_id}/preview", err=str(exc))

    return redirect(f"/invoices/{invoice.id}", ok=f"Draft {invoice.number} ready to review.")


__all__ = ["router"]
