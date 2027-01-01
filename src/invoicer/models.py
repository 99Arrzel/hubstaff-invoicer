"""Database schema.

Two separate SQLite files, deliberately:

* ``data/invoicer.db``  -- ledger. Clients, invoices, line items, send history.
  Keep private backups of the ledger outside version control.
* ``data/secrets.db``   -- OAuth refresh tokens and provider credentials.
  Gitignored. Refresh tokens are long-lived bearer credentials; committing them
  to GitHub would hand mailbox-send access to anyone who can read the repo.

Money is stored as integer minor units (cents) and time as integer seconds.
SQLite has no decimal type, so floats would creep in and invoice totals would
stop reconciling to the cent.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# --- status vocabularies (plain strings; no DB enum so migrations stay trivial) ---

INVOICE_DRAFT = "draft"
INVOICE_SENT = "sent"
INVOICE_FAILED = "failed"
INVOICE_VOID = "void"

RATE_HOURLY = "hour"
RATE_DAILY = "day"
RATE_FIXED = "fixed"


class LedgerBase(DeclarativeBase):
    pass


class SecretsBase(DeclarativeBase):
    pass


def utcnow() -> dt.datetime:
    """Current UTC time as a naive datetime, for storage.

    Timestamp columns are naive ``DateTime``. Storing an aware value in SQLite
    would embed an offset that later comparisons do not expect, so the tzinfo is
    dropped here in one place rather than at every call site.
    """
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


class Client(LedgerBase):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    attention: Mapped[str] = mapped_column(String(200), default="")
    address_lines: Mapped[list[str]] = mapped_column(JSON, default=list)
    to_emails: Mapped[list[str]] = mapped_column(JSON, default=list)
    cc_emails: Mapped[list[str]] = mapped_column(JSON, default=list)
    bcc_emails: Mapped[list[str]] = mapped_column(JSON, default=list)

    currency: Mapped[str] = mapped_column(String(3), default="USD")
    tax_rate_bp: Mapped[int] = mapped_column(Integer, default=0)  # basis points: 1900 = 19%
    tax_label: Mapped[str] = mapped_column(String(40), default="VAT")
    payment_terms_days: Mapped[int] = mapped_column(Integer, default=30)
    invoice_prefix: Mapped[str] = mapped_column(String(18), default="INV")

    # Billing schedule.
    period_kind: Mapped[str] = mapped_column(String(20), default="monthly")
    # Days after the period's last day before the invoice is issued and sent.
    # Must be >= 1: with 0, a monthly period ending 28 Feb would come due at
    # 09:00 on 28 Feb, before the last day had finished being tracked.
    send_offset_days: Mapped[int] = mapped_column(Integer, default=1)
    send_hour_utc: Mapped[int] = mapped_column(Integer, default=9)
    send_minute_utc: Mapped[int] = mapped_column(Integer, default=0)
    auto_send: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # Earliest period this client should ever be invoiced for. Without it, the
    # catch-up scan would try to bill every month since the beginning of time for
    # a client that was only onboarded last week.
    billing_start: Mapped[dt.date | None] = mapped_column(Date, nullable=True)

    default_notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())

    projects: Mapped[list[Project]] = relationship(
        back_populates="client", cascade="all, delete-orphan", order_by="Project.id"
    )
    invoices: Mapped[list[Invoice]] = relationship(
        back_populates="client", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Client {self.slug}>"


class Project(LedgerBase):
    """A Hubstaff project, and the rate it is billed at."""

    __tablename__ = "projects"
    __table_args__ = (UniqueConstraint("client_id", "hubstaff_project_id", name="uq_client_project"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)

    hubstaff_org_id: Mapped[int] = mapped_column(Integer)
    hubstaff_project_id: Mapped[int] = mapped_column(Integer, index=True)
    hubstaff_project_name: Mapped[str] = mapped_column(String(200), default="")

    # Optional narrowing. Empty means "everyone's tracked time on this project".
    hubstaff_user_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    hubstaff_task_ids: Mapped[list[int]] = mapped_column(JSON, default=list)

    invoice_label: Mapped[str] = mapped_column(String(200), default="")
    rate_minor: Mapped[int] = mapped_column(Integer, default=0)
    rate_unit: Mapped[str] = mapped_column(String(10), default=RATE_HOURLY)
    billable_only: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    client: Mapped[Client] = relationship(back_populates="projects")

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Project hs={self.hubstaff_project_id} rate={self.rate_minor}>"


class Invoice(LedgerBase):
    __tablename__ = "invoices"
    __table_args__ = (
        # At most one live invoice per client per period. Voided invoices are
        # excluded so a mistake can be reissued, but a period can never be billed
        # twice by accident -- the failure mode that actually costs money.
        Index(
            "uq_invoice_period",
            "client_id",
            "period_start",
            "period_end",
            unique=True,
            sqlite_where=text("status != 'void'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    number: Mapped[str] = mapped_column(String(40), unique=True)

    period_start: Mapped[dt.date] = mapped_column(Date)
    period_end: Mapped[dt.date] = mapped_column(Date)
    issued_on: Mapped[dt.date] = mapped_column(Date)
    due_on: Mapped[dt.date] = mapped_column(Date)

    currency: Mapped[str] = mapped_column(String(3), default="USD")
    subtotal_minor: Mapped[int] = mapped_column(Integer, default=0)
    tax_minor: Mapped[int] = mapped_column(Integer, default=0)
    total_minor: Mapped[int] = mapped_column(Integer, default=0)
    tax_rate_bp: Mapped[int] = mapped_column(Integer, default=0)
    tax_label: Mapped[str] = mapped_column(String(40), default="VAT")

    status: Mapped[str] = mapped_column(String(12), default=INVOICE_DRAFT, index=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    total_seconds: Mapped[int] = mapped_column(Integer, default=0)

    # Frozen copy of everything printed on the PDF. Lets a sent invoice be
    # reproduced byte-for-byte later, even after rates or the client address
    # have changed -- which is what makes the local ledger a real audit trail.
    doc_payload: Mapped[dict] = mapped_column(JSON, default=dict)

    pdf_sha256: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
    sent_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)

    client: Mapped[Client] = relationship(back_populates="invoices")
    lines: Mapped[list[InvoiceLine]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan", order_by="InvoiceLine.id"
    )
    work_logs: Mapped[list[WorkLog]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan"
    )
    send_events: Mapped[list[SendEvent]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan", order_by="SendEvent.id"
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Invoice {self.number} {self.status}>"


class InvoiceLine(LedgerBase):
    __tablename__ = "invoice_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )

    description: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str] = mapped_column(Text, default="")
    # Hourly lines bill on seconds; day-rate lines bill on whole days; fixed-fee
    # lines bill as a single unit. Keeping the exact integer for each mode avoids
    # a lossy "quantity" float that would not reconcile.
    quantity_seconds: Mapped[int] = mapped_column(Integer, default=0)
    quantity_days: Mapped[int] = mapped_column(Integer, default=0)
    unit_rate_minor: Mapped[int] = mapped_column(Integer, default=0)
    rate_unit: Mapped[str] = mapped_column(String(10), default=RATE_HOURLY)
    amount_minor: Mapped[int] = mapped_column(Integer, default=0)

    invoice: Mapped[Invoice] = relationship(back_populates="lines")


class WorkLog(LedgerBase):
    """Per-day tracked time behind an invoice line. The audit trail.

    Kept so a disputed invoice can be traced back to specific days without
    re-querying Hubstaff, whose data retention is outside our control.
    """

    __tablename__ = "work_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    hubstaff_project_id: Mapped[int] = mapped_column(Integer, default=0)

    day: Mapped[dt.date] = mapped_column(Date, index=True)
    seconds: Mapped[int] = mapped_column(Integer, default=0)
    entry_count: Mapped[int] = mapped_column(Integer, default=0)

    invoice: Mapped[Invoice] = relationship(back_populates="work_logs")


class SendEvent(LedgerBase):
    """One delivery attempt. Never deleted: failed attempts matter as much as sent."""

    __tablename__ = "send_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoices.id", ondelete="CASCADE"), index=True)

    provider: Mapped[str] = mapped_column(String(20))
    from_email: Mapped[str] = mapped_column(String(320), default="")
    to_emails: Mapped[list[str]] = mapped_column(JSON, default=list)
    cc_emails: Mapped[list[str]] = mapped_column(JSON, default=list)
    subject: Mapped[str] = mapped_column(String(400), default="")
    status: Mapped[str] = mapped_column(String(12))
    provider_message_id: Mapped[str] = mapped_column(String(400), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    trigger: Mapped[str] = mapped_column(String(20), default="manual")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())

    invoice: Mapped[Invoice] = relationship(back_populates="send_events")


class JobRun(LedgerBase):
    """Background scheduler ticks, so 'did the 09:00 run actually happen' is answerable."""

    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_name: Mapped[str] = mapped_column(String(60), index=True)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="running")
    detail: Mapped[str] = mapped_column(Text, default="")


class Setting(LedgerBase):
    """Non-secret app settings edited in the UI: sender identity, defaults."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)


class OAuthCredential(SecretsBase):
    """One connected mailbox. Lives in secrets.db only."""

    __tablename__ = "oauth_credentials"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(20), unique=True)
    account_email: Mapped[str] = mapped_column(String(320), default="")
    access_token: Mapped[str] = mapped_column(Text, default="")
    refresh_token: Mapped[str] = mapped_column(Text, default="")
    token_type: Mapped[str] = mapped_column(String(30), default="Bearer")
    scopes: Mapped[list[str]] = mapped_column(JSON, default=list)
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    extra: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())


class Secret(SecretsBase):
    """Provider client ids/secrets and the Hubstaff API token. secrets.db only."""

    __tablename__ = "secrets"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, server_default=func.now())
