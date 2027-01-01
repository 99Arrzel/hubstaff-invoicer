"""Choosing and constructing the active mail provider.

One mailbox is connected at a time. The choice lives in the ledger settings;
the credentials live in secrets.db.
"""

from __future__ import annotations

from .. import db, store
from ..config import settings
from .base import (
    Attachment,
    MailAuthError,
    Mailer,
    MailError,
    MailNotConnected,
    Message,
    build_mime,
)
from .gmail import GmailCredentials, GmailMailer
from .graph import GraphCredentials, GraphMailer
from .oauth import GOOGLE, MICROSOFT, MICROSOFT_TENANT, OAuthProvider, microsoft_provider
from .smtp import SmtpConfig, SmtpMailer

MAIL_KEY = "mail"

# Credential records are keyed by OAuth provider key, which is also what the
# OAuth callback stores under.
CREDENTIAL_KEY = {"graph": MICROSOFT.key, "gmail": GOOGLE.key}

PROVIDER_LABELS = {
    "graph": "Microsoft Outlook (live.com / outlook.com)",
    "gmail": "Google Gmail",
    "smtp": "SMTP with a username and password",
}


def active_provider() -> str:
    with db.ledger_session() as session:
        return str(store.get_setting(session, MAIL_KEY, {"provider": ""}).get("provider", ""))


def set_active_provider(provider: str) -> None:
    if provider and provider not in PROVIDER_LABELS:
        raise MailError(f"unknown mail provider {provider!r}")
    with db.ledger_session() as session:
        settings = store.get_setting(session, MAIL_KEY)
        settings["provider"] = provider
        store.put_setting(session, MAIL_KEY, settings)


def provider_oauth(provider: str) -> OAuthProvider:
    """The OAuth provider for a mail provider key."""
    if provider == "graph":
        tenant = store.get_secret("ms.tenant") or MICROSOFT_TENANT
        return microsoft_provider(tenant)
    if provider == "gmail":
        return GOOGLE
    raise MailError(f"{provider} does not use OAuth")


def client_id_secret_name(provider: str) -> str:
    return {"graph": "ms.client_id", "gmail": "google.client_id"}[provider]


def redirect_uri_for(provider: str) -> str:
    """The exact callback URI to register with a provider. See Settings.oauth_redirect_uri."""
    return settings.oauth_redirect_uri(provider)


def client_secret_secret_name(provider: str) -> str:
    """Where a client secret would live, or '' for providers that must not use one.

    Microsoft treats a public native client as unauthenticated and rejects a
    supplied secret with AADSTS700025, so none is ever read for it.
    """
    return {"gmail": "google.client_secret"}.get(provider, "")


def uses_client_secret(provider: str) -> bool:
    try:
        return provider_oauth(provider).uses_secret
    except MailError:
        return False


def is_connected(provider: str | None = None) -> bool:
    provider = provider or active_provider()
    if not provider:
        return False
    if provider == "smtp":
        return bool(store.get_secret("smtp.host"))
    credential = store.load_credential(CREDENTIAL_KEY[provider])
    return bool(credential and credential.refresh_token)


def describe_state() -> dict:
    """What the Connections page needs to render, without leaking any secret."""
    provider = active_provider()
    credential = store.load_credential(CREDENTIAL_KEY[provider]) if provider in CREDENTIAL_KEY else None

    return {
        "provider": provider,
        "label": PROVIDER_LABELS.get(provider, "not connected"),
        "connected": is_connected(provider),
        "account_email": credential.account_email if credential else "",
        "client_id_set": bool(store.get_secret(client_id_secret_name(provider)))
        if provider in CREDENTIAL_KEY
        else False,
        "smtp_host_set": bool(store.get_secret("smtp.host")),
        "smtp_from": store.get_secret("smtp.from"),
    }


def build_mailer(provider: str | None = None, *, redirect_uri: str = "") -> Mailer:
    """Construct the configured provider, or explain precisely what is missing."""
    provider = provider or active_provider()
    if not provider:
        raise MailNotConnected("No mail provider is connected yet. Open Connections to set one up.")

    if not redirect_uri and provider in CREDENTIAL_KEY:
        redirect_uri = redirect_uri_for(provider)

    if provider == "graph":
        return _graph_mailer(redirect_uri)
    if provider == "gmail":
        return _gmail_mailer(redirect_uri)
    if provider == "smtp":
        return _smtp_mailer()
    raise MailError(f"unknown mail provider {provider!r}")


def _graph_mailer(redirect_uri: str) -> GraphMailer:
    client_id = store.get_secret("ms.client_id")
    if not client_id:
        raise MailNotConnected("Microsoft is not configured: no application (client) id stored.")
    credential = store.load_credential(MICROSOFT.key)
    if credential is None or not credential.refresh_token:
        raise MailNotConnected("Microsoft is not connected yet. Use Connect on the Connections page.")
    return GraphMailer(
        GraphCredentials(
            client_id=client_id,
            # Deliberately empty: this is a public native client.
            client_secret="",
            refresh_token=credential.refresh_token,
            account_email=credential.account_email,
        ),
        redirect_uri=redirect_uri or "http://localhost:8765/oauth/callback",
    )


def _gmail_mailer(redirect_uri: str) -> GmailMailer:
    client_id = store.get_secret("google.client_id")
    if not client_id:
        raise MailNotConnected("Google is not configured: no client id stored.")
    credential = store.load_credential(GOOGLE.key)
    if credential is None or not credential.refresh_token:
        raise MailNotConnected("Google is not connected yet. Use Connect on the Connections page.")
    return GmailMailer(
        GmailCredentials(
            client_id=client_id,
            client_secret=store.get_secret("google.client_secret"),
            refresh_token=credential.refresh_token,
            account_email=credential.account_email,
        ),
        redirect_uri=redirect_uri or "http://localhost:8765/oauth/callback",
    )


def _smtp_mailer() -> SmtpMailer:
    host = store.get_secret("smtp.host")
    if not host:
        raise MailNotConnected("SMTP is not configured: no host stored.")
    port_raw = store.get_secret("smtp.port") or "587"
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise MailError(f"SMTP port {port_raw!r} is not a number") from exc

    # Explicit so a local relay or debugging server can be used without TLS,
    # which is otherwise impossible to express with only host and port.
    security = (store.get_secret("smtp.security") or "").lower()
    if security not in ("starttls", "ssl", "none"):
        security = "ssl" if port == 465 else "starttls"

    username = store.get_secret("smtp.username")
    return SmtpMailer(
        SmtpConfig(
            host=host,
            port=port,
            username=username,
            password=store.get_secret("smtp.password"),
            from_email=store.get_secret("smtp.from") or username,
            use_ssl=security == "ssl",
            use_starttls=security == "starttls",
        )
    )


def persist_rotated_token(mailer: Mailer) -> None:
    """Save a rotated refresh token after a send.

    Providers rotate refresh tokens; losing the new one would break the next send
    with an invalid_grant the user cannot explain.
    """
    refreshed = getattr(mailer, "last_refresh", None)
    if refreshed is None or not refreshed.refresh_token:
        return
    credential_key = CREDENTIAL_KEY.get(mailer.name)
    if not credential_key:
        return
    existing = store.load_credential(credential_key)
    if existing is None or existing.refresh_token == refreshed.refresh_token:
        return
    store.save_credential(
        credential_key,
        account_email=existing.account_email,
        access_token=refreshed.access_token,
        refresh_token=refreshed.refresh_token,
        expires_at=refreshed.expires_at,
        scopes=refreshed.scopes,
        token_type=refreshed.token_type,
    )


__all__ = [
    "Attachment",
    "GmailCredentials",
    "GmailMailer",
    "GraphCredentials",
    "GraphMailer",
    "MailAuthError",
    "MailError",
    "MailNotConnected",
    "Mailer",
    "Message",
    "PROVIDER_LABELS",
    "SmtpConfig",
    "SmtpMailer",
    "active_provider",
    "build_mailer",
    "build_mime",
    "describe_state",
    "is_connected",
    "persist_rotated_token",
    "provider_oauth",
    "redirect_uri_for",
    "set_active_provider",
]
