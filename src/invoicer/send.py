"""Rendering and delivering one invoice.

Every attempt is recorded as a ``SendEvent`` regardless of outcome, and the
invoice's status is a rollup of those attempts rather than an independent fact.
A failed send is therefore retryable without inventing a new invoice, which is
what keeps the invoice-number series and the ledger honest.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from . import mail, money, store
from .config import settings
from .mail import Attachment, MailError, Message
from .models import INVOICE_FAILED, INVOICE_SENT, Client, Invoice, SendEvent, utcnow
from .pdf import render_from_payload


class SendError(RuntimeError):
    """The invoice could not be delivered."""


@dataclass(slots=True)
class RenderedInvoice:
    pdf: bytes
    sha256: str
    filename: str


def render(invoice: Invoice) -> RenderedInvoice:
    """Rebuild the exact PDF from the invoice's frozen payload."""
    if not invoice.doc_payload:
        raise SendError(
            f"invoice {invoice.number} has no stored document; regenerate it before sending"
        )
    pdf = render_from_payload(invoice.doc_payload)
    return RenderedInvoice(
        pdf=pdf,
        sha256=hashlib.sha256(pdf).hexdigest(),
        filename=f"{invoice.number}.pdf",
    )


def pdf_path(invoice: Invoice, client_slug: str) -> Path:
    return settings.out_dir / client_slug / f"{invoice.number}.pdf"


def write_pdf(invoice: Invoice, client: Client) -> Path:
    """Keep a copy on disk for the user to open, and for evidence of what was sent."""
    rendered = render(invoice)
    path = pdf_path(invoice, client.slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(rendered.pdf)
    invoice.pdf_sha256 = rendered.sha256
    return path


def build_email(invoice: Invoice, client: Client, sender: store.SenderProfile) -> Message:
    payload = invoice.doc_payload
    rendered = render(invoice)
    currency = invoice.currency
    total = money.format_minor(invoice.total_minor, currency)
    period = payload.get("period_label", "")

    subject = f"Invoice {invoice.number} \u2014 {period}"
    greeting = client.attention.split(",")[0].strip() if client.attention else client.name
    sender_name = sender.name or sender.email

    lines_html = "".join(
        f"<tr>"
        f"<td style='padding:6px 0;border-bottom:1px solid #eee'>{line.description}</td>"
        f"<td style='padding:6px 0;border-bottom:1px solid #eee;text-align:right'>"
        f"{_quantity(line, currency)}</td>"
        f"<td style='padding:6px 0;border-bottom:1px solid #eee;text-align:right'>"
        f"{money.format_minor(line.amount_minor, currency)}</td>"
        f"</tr>"
        for line in invoice.lines
    )

    tax_row = ""
    if invoice.tax_rate_bp:
        tax_row = (
            f"<tr><td colspan='2' style='padding:4px 0;text-align:right;color:#666'>"
            f"{invoice.tax_label} {invoice.tax_rate_bp / 100:g}%</td>"
            f"<td style='padding:4px 0;text-align:right'>"
            f"{money.format_minor(invoice.tax_minor, currency)}</td></tr>"
        )

    html = f"""\
<html><body style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;
color:#111827;font-size:14px;line-height:1.5">
<p>Hi {greeting},</p>
<p>Attached is invoice <strong>{invoice.number}</strong> for {period}
totalling <strong>{total}</strong>, due {invoice.due_on.strftime('%d %B %Y')}.</p>
<table style="width:100%;border-collapse:collapse;margin:16px 0">
<thead><tr>
<th style="text-align:left;padding:6px 0;border-bottom:2px solid #111827">Description</th>
<th style="text-align:right;padding:6px 0;border-bottom:2px solid #111827">Qty</th>
<th style="text-align:right;padding:6px 0;border-bottom:2px solid #111827">Amount</th>
</tr></thead>
<tbody>{lines_html}
<tr><td colspan="2" style="padding:8px 0;text-align:right;color:#666">Subtotal</td>
<td style="padding:8px 0;text-align:right">{money.format_minor(invoice.subtotal_minor, currency)}</td></tr>
{tax_row}
<tr><td colspan="2" style="padding:8px 0;text-align:right;font-weight:600">Total due</td>
<td style="padding:8px 0;text-align:right;font-weight:600">{total}</td></tr>
</tbody></table>
<p style="color:#666">{invoice.notes or ''}</p>
<p style="color:#666">{payload.get('payment_terms', '')}</p>
<p>{sender_name}</p>
</body></html>"""

    text = "\n".join(
        [
            f"Hi {greeting},",
            "",
            f"Attached is invoice {invoice.number} for {period}.",
            f"Total due: {total}",
            f"Due date: {invoice.due_on.strftime('%d %B %Y')}",
            "",
            *(
                f"  {line.description}: {_quantity(line, currency)} = "
                f"{money.format_minor(line.amount_minor, currency)}"
                for line in invoice.lines
            ),
            "",
            invoice.notes or "",
            "",
            sender_name,
        ]
    )

    return Message(
        to=list(client.to_emails or []),
        cc=list(client.cc_emails or []),
        bcc=list(client.bcc_emails or []),
        subject=subject,
        html=html,
        text=text,
        attachments=[Attachment(filename=rendered.filename, content=rendered.pdf)],
        from_email=sender.email,
        from_name=sender.name,
        reply_to=sender.reply_to or sender.email,
    )


def _quantity(line, currency: str) -> str:
    if line.rate_unit == "day":
        return f"{line.quantity_days} day" + ("s" if line.quantity_days != 1 else "")
    if line.rate_unit == "fixed":
        return "1"
    return f"{money.format_hours(line.quantity_seconds)} h"


def send_invoice(
    session: Session,
    invoice: Invoice,
    client: Client,
    sender: store.SenderProfile,
    *,
    trigger: str = "manual",
    mailer: mail.Mailer | None = None,
) -> SendEvent:
    """Deliver one invoice and record exactly what happened.

    Raises ``SendError`` after recording the failure, so the caller can decide
    whether to surface it (a button press) or keep going (the scheduler).
    """
    if not client.to_emails:
        raise SendError(f"client {client.slug} has no billing email address")

    message = build_email(invoice, client, sender)
    write_pdf(invoice, client)
    session.flush()

    event = SendEvent(
        invoice_id=invoice.id,
        provider="",
        from_email=sender.email,
        to_emails=list(message.to),
        cc_emails=list(message.cc),
        subject=message.subject,
        trigger=trigger,
        status="sent",
    )

    try:
        # Resolving the mailer is inside the guard on purpose: an unconfigured or
        # expired mailbox is a delivery failure that belongs in the ledger, not an
        # exception that aborts the rest of the run.
        active = mailer or mail.build_mailer(redirect_uri=_redirect_uri())
        event.provider = active.name
        event.from_email = active.sender_address() or sender.email
        message_id = active.send(message)
    except MailError as exc:
        event.status = "failed"
        event.error = str(exc)
        session.add(event)
        invoice.status = INVOICE_FAILED
        session.flush()
        raise SendError(str(exc)) from exc

    event.provider_message_id = message_id
    session.add(event)
    invoice.status = INVOICE_SENT
    invoice.sent_at = utcnow()
    session.flush()

    mail.persist_rotated_token(active)
    return event


def _redirect_uri() -> str:
    provider = mail.active_provider()
    return mail.redirect_uri_for(provider) if provider else ""


__all__ = [
    "RenderedInvoice",
    "SendError",
    "build_email",
    "pdf_path",
    "render",
    "send_invoice",
    "write_pdf",
]
