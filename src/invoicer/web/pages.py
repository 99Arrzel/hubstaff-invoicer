"""Dashboard, sender settings, connections and the OAuth callback."""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import billing, db, hubstaff, mail, pipeline, store
from ..models import Client, Invoice, JobRun
from ..scheduler import get_scheduler
from .app import (
    pending_authorizations,
    redirect,
    render,
    split_lines,
)

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, session: Session = Depends(db.get_ledger)):
    today = dt.datetime.now(dt.timezone.utc).date()
    now = dt.datetime.now(dt.timezone.utc)
    sender = store.get_sender(session)
    connection = mail.describe_state()

    rows = []
    for client in session.query(Client).order_by(Client.enabled.desc(), Client.name).all():
        try:
            period = billing.payable_period(session, client, today)
            due = billing.is_due(client, period, now) if period else False
            existing = billing.existing_invoice(session, client, period) if period else None
        except Exception as exc:  # noqa: BLE001 - surface, do not break the page
            rows.append({"client": client, "error": str(exc)})
            continue
        rows.append(
            {
                "client": client,
                "period": period,
                "due": due,
                "invoice": existing,
                "due_label": _due_label(client, period) if period else "",
            }
        )

    warnings = _warnings(session, sender, connection)
    recent = (
        session.query(Invoice)
        .order_by(Invoice.created_at.desc(), Invoice.id.desc())
        .limit(8)
        .all()
    )

    scheduler = get_scheduler()
    return render(
        request,
        "dashboard.html",
        active="dashboard",
        rows=rows,
        warnings=warnings,
        recent=recent,
        connection=connection,
        sender=sender,
        scheduler_running=scheduler.running,
        next_run=scheduler.next_run(),
        last_summary=scheduler.last_summary,
        hubstaff_ready=pipeline.hubstaff_available(),
    )


def _warnings(session: Session, sender: store.SenderProfile, connection: dict) -> list[str]:
    messages: list[str] = []
    if not sender.is_complete:
        messages.append("Your own name and email are not set. Fill them in under Settings.")
    if not pipeline.hubstaff_available():
        messages.append("Hubstaff has no token yet. Add one under Connections.")
    if not connection.get("connected"):
        messages.append("No mailbox is connected, so invoices cannot be emailed yet.")
    if not session.query(Client).count():
        messages.append("No clients yet. Add one to start tracking billable hours.")
    return messages


def _due_label(client: Client, period) -> str:
    from ..periods import send_time_utc

    when = send_time_utc(
        period,
        hour=client.send_hour_utc,
        minute=client.send_minute_utc,
        offset_days=client.send_offset_days,
    )
    return when.strftime("%d %b %Y %H:%M UTC")


# --- settings -------------------------------------------------------------------


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, session: Session = Depends(db.get_ledger)):
    return render(
        request,
        "settings.html",
        active="settings",
        sender=store.get_sender(session),
        prefs=store.get_preferences(session),
    )


@router.post("/settings")
async def save_settings(request: Request, session: Session = Depends(db.get_ledger)):
    form = await request.form()
    profile = store.SenderProfile(
        name=str(form.get("name", "")).strip(),
        email=str(form.get("email", "")).strip(),
        phone=str(form.get("phone", "")).strip(),
        tax_id=str(form.get("tax_id", "")).strip(),
        reply_to=str(form.get("reply_to", "")).strip(),
        payment_terms=str(form.get("payment_terms", "")).strip(),
        footer_note=str(form.get("footer_note", "")).strip(),
        lines=split_lines(str(form.get("address", ""))),
    )
    store.save_sender(session, profile)

    prefs = store.get_preferences(session)
    prefs.include_timesheet = form.get("include_timesheet") == "on"
    store.save_preferences(session, prefs)

    return redirect("/settings", ok="Saved.")


# --- connections ----------------------------------------------------------------


@router.get("/connections", response_class=HTMLResponse)
def connections_page(request: Request):
    return render(
        request,
        "connections.html",
        active="connections",
        state=mail.describe_state(),
        providers=mail.PROVIDER_LABELS,
        redirect_uris={
            "graph": mail.redirect_uri_for("graph"),
            "gmail": mail.redirect_uri_for("gmail"),
        },
        secret_used={"graph": mail.uses_client_secret("graph"), "gmail": mail.uses_client_secret("gmail")},
        hubstaff_mode=store.get_secret("hubstaff.mode") or hubstaff.MODE_PAT,
        hubstaff_status=store.secret_status("hubstaff.token"),
        hubstaff_org_status=store.secret_status("hubstaff.org_token"),
        hubstaff_time_zone=store.get_secret("hubstaff.time_zone") or "UTC",
        ms_client=store.secret_status("ms.client_id"),
        google_client=store.secret_status("google.client_id"),
        smtp_host=store.secret_status("smtp.host"),
        smtp_username=store.get_secret("smtp.username"),
        smtp_from=store.get_secret("smtp.from"),
        smtp_port=store.get_secret("smtp.port") or "587",
        smtp_security=store.get_secret("smtp.security") or "",
    )


@router.post("/connections/provider")
async def set_provider(request: Request):
    form = await request.form()
    provider = str(form.get("provider", "")).strip()
    try:
        mail.set_active_provider(provider)
    except mail.MailError as exc:
        return redirect("/connections", err=str(exc))
    return redirect("/connections", ok=f"Using {mail.PROVIDER_LABELS.get(provider, provider)}.")


@router.post("/connections/oauth")
async def save_oauth_app(request: Request):
    """Store the app registration, then send the user to the provider."""
    form = await request.form()
    provider = str(form.get("provider", "")).strip()
    client_id = str(form.get("client_id", "")).strip()
    client_secret = str(form.get("client_secret", "")).strip()

    if provider not in ("graph", "gmail"):
        return redirect("/connections", err="Unsupported provider.")

    store.set_secret(mail.client_id_secret_name(provider), client_id)
    store.set_secret(mail.client_secret_secret_name(provider), client_secret)

    if not client_id:
        return redirect("/connections", err="A client id is required to start the consent flow.")
    return redirect(f"/oauth/start?provider={provider}")


@router.get("/oauth/start")
def oauth_start(request: Request, provider: str):
    if provider not in ("graph", "gmail"):
        return redirect("/connections", err="Unsupported provider.")

    oauth_provider = mail.provider_oauth(provider)
    redirect_uri = mail.redirect_uri_for(provider)
    client = mail.oauth.OAuthClient(
        oauth_provider,
        client_id=store.get_secret(mail.client_id_secret_name(provider)),
        client_secret=store.get_secret(mail.client_secret_secret_name(provider)),
        redirect_uri=redirect_uri,
    )
    return _begin_authorization(client, provider, redirect_uri)


def _begin_authorization(client, provider: str, redirect_uri: str):
    from fastapi.responses import RedirectResponse

    from ..mail.oauth import PendingAuthorization, generate_verifier, new_state

    verifier = generate_verifier()
    state = new_state()
    try:
        url = client.authorize_url(state=state, verifier=verifier)
    except mail.MailError as exc:
        return redirect("/connections", err=str(exc))

    pending_authorizations.put(
        PendingAuthorization(
            state=state,
            verifier=verifier,
            provider_key=provider,
            redirect_uri=redirect_uri,
        )
    )
    return RedirectResponse(url, status_code=302)


@router.get("/oauth/callback")
def oauth_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
):
    if error:
        return redirect("/connections", err=f"{error}: {error_description or 'consent was not granted'}")

    pending = pending_authorizations.take(state)
    if pending is None:
        return redirect("/connections", err="That sign-in link expired or was already used. Try again.")
    if not code:
        return redirect("/connections", err="The provider returned no authorization code.")

    provider = pending.provider_key
    oauth_provider = mail.provider_oauth(provider)
    client = mail.oauth.OAuthClient(
        oauth_provider,
        client_id=store.get_secret(mail.client_id_secret_name(provider)),
        client_secret=store.get_secret(mail.client_secret_secret_name(provider)),
        redirect_uri=pending.redirect_uri,
    )

    try:
        tokens = client.exchange_code(code, pending.verifier)
    except mail.MailError as exc:
        return redirect("/connections", err=str(exc))

    # Confirm the token actually works and learn which mailbox it belongs to,
    # before declaring the connection healthy.
    account_email = ""
    try:
        probe = _probe_mailer(
            provider,
            client_id=store.get_secret(mail.client_id_secret_name(provider)),
            client_secret=store.get_secret(mail.client_secret_secret_name(provider)),
            refresh_token=tokens.refresh_token,
            redirect_uri=pending.redirect_uri,
        )
        account_email = probe.verify()
    except mail.MailError as exc:
        return redirect("/connections", err=f"Signed in, but the mailbox check failed: {exc}")

    store.save_credential(
        oauth_provider.key,
        account_email=account_email,
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_at=tokens.expires_at,
        scopes=tokens.scopes or list(oauth_provider.scopes),
        token_type=tokens.token_type,
    )
    mail.set_active_provider(provider)
    return redirect("/connections", ok=f"Connected {account_email or oauth_provider.label}.")


def _probe_mailer(provider: str, *, client_id: str, client_secret: str, refresh_token: str, redirect_uri: str):
    """Build a mailer from freshly issued tokens, before they are persisted."""
    if provider == "graph":
        return mail.GraphMailer(
            mail.GraphCredentials(
                client_id=client_id,
                # Public native client: no secret is sent to Microsoft.
                client_secret="",
                refresh_token=refresh_token,
                account_email="",
            ),
            redirect_uri=redirect_uri,
        )
    return mail.GmailMailer(
        mail.GmailCredentials(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            account_email="",
        ),
        redirect_uri=redirect_uri,
    )


@router.post("/connections/disconnect")
async def disconnect(request: Request):
    form = await request.form()
    provider = str(form.get("provider", "")).strip()
    if provider in ("graph", "gmail"):
        store.delete_credential(mail.provider_oauth(provider).key)
    return redirect("/connections", ok="Disconnected.")


@router.post("/connections/test")
async def test_connection(request: Request):
    try:
        provider = mail.active_provider()
        mailer = mail.build_mailer(redirect_uri=mail.redirect_uri_for(provider) if provider else "")
        if hasattr(mailer, "verify"):
            address = mailer.verify()
            return redirect("/connections", ok=f"Mailbox OK{f': {address}' if address else ''}.")
        return redirect("/connections", ok=f"{mailer.name} is configured.")
    except mail.MailError as exc:
        return redirect("/connections", err=str(exc))


@router.post("/connections/smtp")
async def save_smtp(request: Request):
    form = await request.form()
    store.set_secret("smtp.host", str(form.get("host", "")).strip())
    store.set_secret("smtp.port", str(form.get("port", "587")).strip() or "587")
    security = str(form.get("security", "")).strip().lower()
    if security in ("starttls", "ssl", "none"):
        store.set_secret("smtp.security", security)
    store.set_secret("smtp.username", str(form.get("username", "")).strip())
    password = str(form.get("password", ""))
    if password:
        # An empty box means "leave the stored password alone".
        store.set_secret("smtp.password", password)
    store.set_secret("smtp.from", str(form.get("from_email", "")).strip())
    if store.get_secret("smtp.host"):
        mail.set_active_provider("smtp")
    return redirect("/connections", ok="SMTP settings saved.")


@router.post("/connections/hubstaff")
async def save_hubstaff(request: Request):
    form = await request.form()
    mode = str(form.get("mode", hubstaff.MODE_PAT)).strip()
    if mode not in hubstaff.MODES:
        mode = hubstaff.MODE_PAT
    store.set_secret("hubstaff.mode", mode)
    store.set_secret("hubstaff.time_zone", str(form.get("time_zone", "UTC")).strip() or "UTC")

    if mode == hubstaff.MODE_ORG_TOKEN:
        token = str(form.get("org_token", ""))
        if token:
            store.set_secret("hubstaff.org_token", token)
    else:
        # An empty box means "keep the stored token", so a re-save cannot wipe it.
        pat = str(form.get("pat", ""))
        if pat:
            store.set_secret("hubstaff.token", pat)

    try:
        client = pipeline.make_hubstaff_client()
        organizations = client.organizations()
        project_count = sum(len(client.projects(org.id)) for org in organizations)
    except (pipeline.PipelineError, hubstaff.HubstaffError) as exc:
        return redirect("/connections", err=f"Saved, but the token failed: {exc}")

    if not organizations:
        return redirect(
            "/connections",
            err="The token works but sees no organisations. Check it belongs to your account.",
        )

    names = ", ".join(org.label for org in organizations[:3])
    return redirect(
        "/connections",
        ok=f"Hubstaff connected: {len(organizations)} organisation(s), "
        f"{project_count} active project(s). {names}",
    )


@router.post("/connections/hubstaff/forget")
async def forget_hubstaff():
    for key in ("hubstaff.token", "hubstaff.org_token"):
        store.delete_secret(key)
    return redirect("/connections", ok="Hubstaff token removed.")


# --- run log --------------------------------------------------------------------


@router.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request, session: Session = Depends(db.get_ledger)):
    runs = session.scalars(select(JobRun).order_by(JobRun.id.desc()).limit(60)).all()
    scheduler = get_scheduler()
    return render(
        request,
        "runs.html",
        active="runs",
        runs=runs,
        scheduler_running=scheduler.running,
        next_run=scheduler.next_run(),
        last_summary=scheduler.last_summary,
    )


@router.post("/run-now")
def run_now():
    notes = get_scheduler().run_once(trigger="manual")
    return redirect("/runs", ok=" | ".join(notes) if notes else "Nothing was due.")
