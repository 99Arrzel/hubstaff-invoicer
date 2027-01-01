"""Web UI over the invoicing pipeline.

Binds to loopback only. The app holds mail credentials and has no authentication
of its own, so exposing it on a network interface would hand away mailbox access.
``Settings.host`` defaults accordingly and must not be changed casually.
"""

from __future__ import annotations

import datetime as dt
import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import db, money
from ..config import settings
from ..mail.oauth import PendingAuthorization
from ..scheduler import get_scheduler

WEB_DIR = Path(__file__).resolve().parent

templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))


def _money_filter(minor: object, currency: str = "USD") -> str:
    try:
        value = int(minor)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        value = 0
    return money.format_minor(value, currency or "USD")


templates.env.filters["money"] = _money_filter
templates.env.filters["hours"] = money.format_hours
templates.env.filters["hm"] = money.format_hm
templates.env.filters["day"] = lambda value: value.strftime("%d %b %Y") if value else "\u2014"
templates.env.filters["stamp"] = (
    lambda value: value.strftime("%d %b %Y %H:%M") if value else "\u2014"
)


def render(request: Request, name: str, **context) -> HTMLResponse:
    context.setdefault("active", "")
    context.setdefault("today", dt.datetime.now(dt.timezone.utc).date())
    return templates.TemplateResponse(request, name, context)


def redirect(url: str, *, ok: str = "", err: str = "") -> RedirectResponse:
    """Post/redirect/get with a one-shot banner instead of session state."""
    query = urlencode({key: value for key, value in (("ok", ok), ("err", err)) if value})
    return RedirectResponse(f"{url}?{query}" if query else url, status_code=303)


def split_list(raw: str | None) -> list[str]:
    """Parse a comma/semicolon/newline separated field into a clean list."""
    if not raw:
        return []
    return [part.strip() for part in re.split(r"[,;\n]+", raw) if part.strip()]


def split_lines(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [line.strip() for line in raw.splitlines() if line.strip()]


def parse_date(raw: str | None) -> dt.date | None:
    if not raw:
        return None
    try:
        return dt.date.fromisoformat(raw.strip())
    except ValueError:
        return None


def parse_int(raw: object, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def parse_money_minor(raw: object, currency: str = "USD") -> int:
    """Accept '85', '85.00' or '1,234.50' and return minor units."""
    text = str(raw or "").strip().replace(",", "")
    if not text:
        return 0
    return money.to_minor(money.to_decimal(text), currency)


class PendingStore:
    """OAuth state held between the redirect out and the callback.

    In-process on purpose: the app is a single-user loopback process, and state
    surviving a restart has no value because the user simply retries.
    """

    def __init__(self) -> None:
        self._items: dict[str, PendingAuthorization] = {}
        self._lock = threading.Lock()

    def put(self, pending: PendingAuthorization) -> None:
        with self._lock:
            self._prune()
            self._items[pending.state] = pending

    def take(self, state: str) -> PendingAuthorization | None:
        with self._lock:
            self._prune()
            return self._items.pop(state, None)

    def _prune(self) -> None:
        for state, item in list(self._items.items()):
            if not item.is_fresh():
                del self._items[state]


pending_authorizations = PendingStore()


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.ensure_dirs()
        db.init_db()
        scheduler = get_scheduler()
        scheduler.start()
        try:
            yield
        finally:
            scheduler.shutdown()

    app = FastAPI(
        title="invoicer",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")

    from . import clients, invoices, pages

    app.include_router(pages.router)
    app.include_router(clients.router)
    app.include_router(invoices.router)
    return app


__all__ = [
    "create_app",
    "parse_date",
    "parse_int",
    "parse_money_minor",
    "pending_authorizations",
    "redirect",
    "render",
    "split_lines",
    "split_list",
    "templates",
]
