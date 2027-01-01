"""Persistence helpers: settings, secrets, OAuth credentials, invoice numbering.

Two rules this module exists to enforce:

1. Provider credentials and refresh tokens are read and written *only* through
   ``secrets.db``. Anything that could send mail as the user never lands in the
   ledger database, which is stored locally.
2. Invoice numbers are monotonic per client per year. They are derived from the
   highest existing number rather than a row count, so voiding or deleting an
   invoice can never cause a number to be reused.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from datetime import date, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import db
from .models import Invoice, OAuthCredential, Secret, Setting, utcnow

SENDER_KEY = "sender"
PREFERENCES_KEY = "preferences"

# Secret names that may also be supplied through the environment, so a headless
# run needs no UI interaction. The database always wins over the environment.
ENV_KEYS: dict[str, str] = {
    # The personal access token is a refresh token, exchanged for an access token.
    "hubstaff.token": "INVOICER_HUBSTAFF_TOKEN",
    "hubstaff.mode": "INVOICER_HUBSTAFF_MODE",
    "hubstaff.org_token": "INVOICER_HUBSTAFF_ORG_TOKEN",
    "hubstaff.time_zone": "INVOICER_HUBSTAFF_TIME_ZONE",
    "ms.client_id": "INVOICER_MS_CLIENT_ID",
    "ms.client_secret": "INVOICER_MS_CLIENT_SECRET",
    "ms.tenant": "INVOICER_MS_TENANT",
    "google.client_id": "INVOICER_GOOGLE_CLIENT_ID",
    "google.client_secret": "INVOICER_GOOGLE_CLIENT_SECRET",
    "smtp.host": "INVOICER_SMTP_HOST",
    "smtp.port": "INVOICER_SMTP_PORT",
    "smtp.security": "INVOICER_SMTP_SECURITY",
    "smtp.username": "INVOICER_SMTP_USERNAME",
    "smtp.password": "INVOICER_SMTP_PASSWORD",
    "smtp.from": "INVOICER_SMTP_FROM",
}


@dataclass
class SenderProfile:
    """The freelancer's own identity, printed top-left on every invoice."""

    name: str = ""
    lines: list[str] = field(default_factory=list)
    email: str = ""
    phone: str = ""
    tax_id: str = ""
    reply_to: str = ""
    payment_terms: str = "Net 30."
    footer_note: str = ""

    @property
    def is_complete(self) -> bool:
        return bool(self.name and self.email)


@dataclass
class Preferences:
    include_timesheet: bool = True
    notify_email: str = ""


# --- generic non-secret settings ----------------------------------------------


def get_setting(session: Session, key: str, default: dict | None = None) -> dict:
    row = session.get(Setting, key)
    return dict(row.value) if row and row.value else dict(default or {})


def put_setting(session: Session, key: str, value: dict) -> None:
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value
    session.flush()


def get_sender(session: Session) -> SenderProfile:
    raw = get_setting(session, SENDER_KEY)
    known = {f: raw[f] for f in SenderProfile.__dataclass_fields__ if f in raw}
    return SenderProfile(**known)


def save_sender(session: Session, profile: SenderProfile) -> None:
    put_setting(session, SENDER_KEY, asdict(profile))


def get_preferences(session: Session) -> Preferences:
    raw = get_setting(session, PREFERENCES_KEY)
    known = {f: raw[f] for f in Preferences.__dataclass_fields__ if f in raw}
    return Preferences(**known)


def save_preferences(session: Session, prefs: Preferences) -> None:
    put_setting(session, PREFERENCES_KEY, asdict(prefs))


# --- secrets (separate database) ----------------------------------------------


def get_secret(key: str) -> str:
    """Read a credential. Database first, then environment."""
    with db.secrets_session() as session:
        row = session.get(Secret, key)
        if row and row.value:
            return row.value
    return os.environ.get(ENV_KEYS.get(key, ""), "")


def set_secret(key: str, value: str) -> None:
    with db.secrets_session() as session:
        row = session.get(Secret, key)
        if row is None:
            session.add(Secret(key=key, value=value, updated_at=utcnow()))
        else:
            row.value = value
            row.updated_at = utcnow()


def delete_secret(key: str) -> None:
    with db.secrets_session() as session:
        row = session.get(Secret, key)
        if row is not None:
            session.delete(row)


def secret_status(key: str) -> tuple[bool, str]:
    """(is_set, source) for the UI. Never returns the value itself."""
    with db.secrets_session() as session:
        row = session.get(Secret, key)
        if row and row.value:
            return True, "database"
    if os.environ.get(ENV_KEYS.get(key, "")):
        return True, "environment"
    return False, ""


# --- OAuth credentials --------------------------------------------------------


def load_credential(provider: str) -> OAuthCredential | None:
    with db.secrets_session() as session:
        return session.scalar(
            select(OAuthCredential).where(OAuthCredential.provider == provider)
        )


def save_credential(
    provider: str,
    *,
    account_email: str,
    access_token: str,
    refresh_token: str,
    expires_at: datetime | None,
    scopes: list[str],
    token_type: str = "Bearer",
    extra: dict | None = None,
) -> None:
    """Upsert a token set.

    Providers omit the refresh token on subsequent grants, so an empty incoming
    value must not wipe a good stored one -- that would silently break sending a
    day later.
    """
    with db.secrets_session() as session:
        row = session.scalar(select(OAuthCredential).where(OAuthCredential.provider == provider))
        if row is None:
            row = OAuthCredential(provider=provider)
            session.add(row)
        row.account_email = account_email or row.account_email
        row.access_token = access_token or row.access_token
        if refresh_token:
            row.refresh_token = refresh_token
        row.expires_at = expires_at
        row.scopes = scopes or row.scopes or []
        row.token_type = token_type or "Bearer"
        if extra:
            merged = dict(row.extra or {})
            merged.update(extra)
            row.extra = merged
        row.updated_at = utcnow()


def delete_credential(provider: str) -> None:
    with db.secrets_session() as session:
        row = session.scalar(select(OAuthCredential).where(OAuthCredential.provider == provider))
        if row is not None:
            session.delete(row)


# --- invoice numbering --------------------------------------------------------


def next_invoice_number(session: Session, client_id: int, prefix: str, year: int) -> str:
    """Next number in the INV-<year>-<seq> series for one client."""
    stem = f"{prefix}-{year}-"
    highest = session.scalar(
        select(func.max(Invoice.number)).where(
            Invoice.client_id == client_id, Invoice.number.like(f"{stem}%")
        )
    )
    sequence = 1
    if highest:
        try:
            sequence = int(highest.rsplit("-", 1)[1]) + 1
        except (IndexError, ValueError):
            # A manually edited number that does not parse; fall back to counting.
            sequence = (
                session.scalar(
                    select(func.count())
                    .select_from(Invoice)
                    .where(Invoice.client_id == client_id, Invoice.number.like(f"{stem}%"))
                )
                or 0
            ) + 1
    return f"{stem}{sequence:04d}"


def invoice_number_for(session: Session, client, *, year: int | None = None) -> str:
    return next_invoice_number(
        session, client.id, client.invoice_prefix, year or date.today().year
    )
