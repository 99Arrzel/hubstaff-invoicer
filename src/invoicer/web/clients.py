"""Client and Hubstaff-project management."""

from __future__ import annotations

import datetime as dt
import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import db, hubstaff, money, pipeline
from ..models import RATE_DAILY, RATE_FIXED, RATE_HOURLY, Client, Invoice, Project
from ..periods import PERIOD_KINDS
from .app import parse_date, parse_int, parse_money_minor, redirect, render, split_lines, split_list

router = APIRouter(prefix="/clients")

RATE_UNITS = {
    RATE_HOURLY: "Per hour",
    RATE_DAILY: "Per day",
    RATE_FIXED: "Flat fee",
}


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug[:60] or "client"


def _unique_slug(session: Session, desired: str, *, exclude_id: int | None = None) -> str:
    taken = {slug for (slug,) in session.execute(select(Client.slug)).all()}
    if exclude_id is not None:
        current = session.get(Client, exclude_id)
        if current is not None:
            taken.discard(current.slug)
    if desired not in taken:
        return desired
    index = 2
    while f"{desired}-{index}" in taken:
        index += 1
    return f"{desired}-{index}"


def _apply_form(client: Client, form: dict, session: Session) -> None:
    client.name = str(form.get("name", "")).strip() or client.name
    client.slug = _unique_slug(
        session,
        str(form.get("slug", "")).strip() or _slugify(client.name),
        exclude_id=client.id,
    )
    client.attention = str(form.get("attention", "")).strip()
    client.address_lines = split_lines(str(form.get("address", "")))
    client.to_emails = split_list(str(form.get("to_emails", "")))
    client.cc_emails = split_list(str(form.get("cc_emails", "")))
    client.bcc_emails = split_list(str(form.get("bcc_emails", "")))

    client.currency = (str(form.get("currency", "USD")).strip() or "USD").upper()[:3]
    client.tax_rate_bp = round(money.to_decimal(str(form.get("tax_rate", "0")).strip() or "0") * 100)
    client.tax_label = str(form.get("tax_label", "VAT")).strip() or "VAT"
    client.payment_terms_days = max(0, parse_int(form.get("payment_terms_days"), 30))
    client.invoice_prefix = (str(form.get("invoice_prefix", "INV")).strip() or "INV")[:18]

    period_kind = str(form.get("period_kind", "monthly")).strip()
    client.period_kind = period_kind if period_kind in PERIOD_KINDS else "monthly"
    # At least 1: an offset of 0 would bill a period before its last day ended.
    client.send_offset_days = max(1, parse_int(form.get("send_offset_days"), 1))
    client.send_hour_utc = min(23, max(0, parse_int(form.get("send_hour_utc"), 9)))
    client.send_minute_utc = min(59, max(0, parse_int(form.get("send_minute_utc"), 0)))

    client.auto_send = form.get("auto_send") == "on"
    client.enabled = form.get("enabled") == "on"
    client.billing_start = parse_date(str(form.get("billing_start", "")))
    client.default_notes = str(form.get("default_notes", "")).strip()


@router.get("", response_class=HTMLResponse)
def list_clients(request: Request, session: Session = Depends(db.get_ledger)):
    clients = session.query(Client).order_by(Client.name).all()
    counts = {
        client.id: session.query(Invoice).filter(Invoice.client_id == client.id).count()
        for client in clients
    }
    return render(
        request,
        "clients.html",
        active="clients",
        clients=clients,
        counts=counts,
    )


@router.get("/new", response_class=HTMLResponse)
def new_client(request: Request):
    return render(
        request,
        "client_form.html",
        active="clients",
        client=None,
        period_kinds=PERIOD_KINDS,
        rate_units=RATE_UNITS,
        today=dt.datetime.now(dt.timezone.utc).date(),
    )


@router.post("")
async def create_client(request: Request, session: Session = Depends(db.get_ledger)):
    form = await request.form()
    name = str(form.get("name", "")).strip()
    if not name:
        return redirect("/clients/new", err="A client name is required.")

    client = Client(name=name, slug="pending")
    _apply_form(client, form, session)
    session.add(client)
    session.flush()
    return redirect(f"/clients/{client.id}", ok=f"Added {client.name}.")


@router.get("/{client_id}", response_class=HTMLResponse)
def client_detail(
    request: Request,
    client_id: int,
    session: Session = Depends(db.get_ledger),
):
    client = session.get(Client, client_id)
    if client is None:
        return redirect("/clients", err="No such client.")

    today = dt.datetime.now(dt.timezone.utc).date()
    period = pipeline.period_for_preview(session, client, today)

    available: list[hubstaff.HubstaffProject] = []
    hubstaff_error = ""
    if pipeline.hubstaff_available():
        known = {(p.hubstaff_org_id, p.hubstaff_project_id) for p in client.projects}
        try:
            remote = pipeline.make_hubstaff_client()
            for organization in remote.organizations():
                for project in remote.projects(organization.id):
                    if (organization.id, project.id) not in known:
                        available.append(project)
        except hubstaff.HubstaffError as exc:
            hubstaff_error = str(exc)

    invoices = (
        session.query(Invoice)
        .filter(Invoice.client_id == client.id)
        .order_by(Invoice.period_end.desc())
        .all()
    )
    return render(
        request,
        "client_detail.html",
        active="clients",
        client=client,
        projects=list(client.projects),
        available=available,
        hubstaff_error=hubstaff_error,
        invoices=invoices,
        period=period,
        period_kinds=PERIOD_KINDS,
        rate_units=RATE_UNITS,
        due_label=pipeline._due_label(client, period) if period else "",
    )


@router.post("/{client_id}")
async def update_client(
    request: Request,
    client_id: int,
    session: Session = Depends(db.get_ledger),
):
    client = session.get(Client, client_id)
    if client is None:
        return redirect("/clients", err="No such client.")
    form = await request.form()
    _apply_form(client, form, session)
    session.flush()
    return redirect(f"/clients/{client.id}", ok="Saved.")


@router.post("/{client_id}/delete")
def delete_client(client_id: int, session: Session = Depends(db.get_ledger)):
    client = session.get(Client, client_id)
    if client is None:
        return redirect("/clients", err="No such client.")
    sent = session.query(Invoice).filter(
        Invoice.client_id == client_id, Invoice.status == "sent"
    ).count()
    if sent:
        return redirect(
            f"/clients/{client_id}",
            err=f"{sent} invoice(s) were already sent. Disable the client instead of deleting it.",
        )
    session.delete(client)
    return redirect("/clients", ok="Client deleted.")


# --- projects -------------------------------------------------------------------


@router.post("/{client_id}/projects")
async def add_project(
    request: Request,
    client_id: int,
    session: Session = Depends(db.get_ledger),
):
    client = session.get(Client, client_id)
    if client is None:
        return redirect("/clients", err="No such client.")

    form = await request.form()
    raw = str(form.get("hubstaff_project", "")).strip()
    try:
        org_id, project_id = (int(part) for part in raw.split(":", 1))
    except (TypeError, ValueError):
        return redirect(f"/clients/{client_id}", err="Pick a Hubstaff project to bill.")

    name = str(form.get("project_name", "")).strip()
    if not name:
        try:
            remote = pipeline.make_hubstaff_client()
            name = next(
                (p.name for p in remote.projects(org_id) if p.id == project_id),
                f"Project {project_id}",
            )
        except hubstaff.HubstaffError:
            name = f"Project {project_id}"

    rate_unit = str(form.get("rate_unit", RATE_HOURLY)).strip()
    project = Project(
        client_id=client.id,
        hubstaff_org_id=org_id,
        hubstaff_project_id=project_id,
        hubstaff_project_name=name,
        invoice_label=str(form.get("invoice_label", "")).strip(),
        rate_minor=parse_money_minor(form.get("rate", "0"), client.currency),
        rate_unit=rate_unit if rate_unit in RATE_UNITS else RATE_HOURLY,
        billable_only=form.get("billable_only") == "on",
    )
    session.add(project)
    session.flush()
    return redirect(f"/clients/{client_id}", ok=f"Now billing {name}.")


@router.post("/{client_id}/projects/{project_id}")
async def update_project(
    request: Request,
    client_id: int,
    project_id: int,
    session: Session = Depends(db.get_ledger),
):
    project = session.get(Project, project_id)
    if project is None or project.client_id != client_id:
        return redirect(f"/clients/{client_id}", err="No such project.")

    client = session.get(Client, client_id)
    form = await request.form()
    project.invoice_label = str(form.get("invoice_label", "")).strip()
    project.rate_minor = parse_money_minor(form.get("rate", "0"), client.currency)
    rate_unit = str(form.get("rate_unit", RATE_HOURLY)).strip()
    project.rate_unit = rate_unit if rate_unit in RATE_UNITS else RATE_HOURLY
    project.billable_only = form.get("billable_only") == "on"
    project.enabled = form.get("enabled") == "on"
    session.flush()
    return redirect(f"/clients/{client_id}", ok="Project updated.")


@router.post("/{client_id}/projects/{project_id}/delete")
def delete_project(
    client_id: int,
    project_id: int,
    session: Session = Depends(db.get_ledger),
):
    project = session.get(Project, project_id)
    if project is not None and project.client_id == client_id:
        session.delete(project)
    return redirect(f"/clients/{client_id}", ok="Project removed.")


__all__ = ["router"]
