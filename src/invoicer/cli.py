"""Command line entry point.

The web UI is the main interface; these commands exist for first-run setup,
for running the send pass from an OS-level scheduler instead of the in-process
one, and for checking state without opening a browser.
"""

from __future__ import annotations

import argparse
import sys

from . import db, mail, pipeline, store
from .config import settings


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    settings.ensure_dirs()
    db.init_db()

    banner = (
        f"\n  invoicer  ->  {settings.base_url}\n"
        f"  ledger     {settings.ledger_db_path}\n"
        f"  secrets    {settings.secrets_db_path}  (never committed)\n"
        f"  invoices   {settings.out_dir}\n"
    )
    print(banner, flush=True)

    if args.reload:
        # Reload needs an import string so the worker can re-import the app.
        uvicorn.run(
            "invoicer.web.app:create_app",
            factory=True,
            host=args.host or settings.host,
            port=args.port or settings.port,
            reload=True,
        )
    else:
        from .web.app import create_app

        uvicorn.run(create_app(), host=args.host or settings.host, port=args.port or settings.port)
    return 0


def _run(_args: argparse.Namespace) -> int:
    """Send everything that is due, then exit. For cron or systemd timers."""
    from .scheduler import get_scheduler

    settings.ensure_dirs()
    db.init_db()

    notes = get_scheduler().run_once(trigger="cli")
    if not notes:
        print("nothing was due")
        return 0
    for note in notes:
        print(f"  {note}")
    return 0


def _status(_args: argparse.Namespace) -> int:
    from .models import Client

    settings.ensure_dirs()
    db.init_db()

    with db.ledger_session() as session:
        sender = store.get_sender(session)
        clients = session.query(Client).count()

    connection = mail.describe_state()
    rows = [
        ("sender name", sender.name or "NOT SET"),
        ("sender email", sender.email or "NOT SET"),
        (
            "mailbox",
            f"{connection['label']} ({'connected' if connection['connected'] else 'not connected'})",
        ),
        ("mailbox account", connection.get("account_email") or "-"),
        ("hubstaff token", "stored" if pipeline.hubstaff_available() else "NOT SET"),
        ("clients", str(clients)),
        ("scheduler send time", "09:00 UTC"),
        ("ledger", str(settings.ledger_db_path)),
        ("secrets", str(settings.secrets_db_path)),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name.ljust(width)}  {value}")
    return 0


def _sample(args: argparse.Namespace) -> int:
    import datetime as dt
    from pathlib import Path

    from . import money
    from .pdf import InvoiceDoc, Line, Party, render_invoice

    rate = 85_00
    seconds = int(63.75 * 3600)
    amount = money.line_amount_minor(rate, seconds)
    doc = InvoiceDoc(
        number="INV-2026-0001",
        currency="USD",
        issued_on=dt.date(2026, 3, 1),
        due_on=dt.date(2026, 3, 31),
        period_label="01\u201328 February 2026",
        sender=Party(
            name="Your Name",
            lines=["Your address", "Your city"],
            email="you@example.com",
        ),
        bill_to=Party(
            name="Example Client",
            lines=["1 Main St", "Springfield"],
            email="ap@example.com",
        ),
        lines=[
            Line(
                description="Platform redesign",
                detail="22 days tracked",
                quantity_seconds=seconds,
                unit_rate_minor=rate,
                amount_minor=amount,
            )
        ],
        subtotal_minor=amount,
        tax_minor=0,
        total_minor=amount,
        payment_terms="Net 30.",
        include_timesheet=False,
    )
    data = render_invoice(doc)
    path = Path(args.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    print(f"wrote {path} ({len(data):,} bytes)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="invoicer",
        description="Hubstaff tracked hours to PDF invoices, emailed over OAuth.",
    )
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="run the web UI (default)")
    serve.add_argument("--host", help=f"bind address (default {settings.host})")
    serve.add_argument("--port", type=int, help=f"port (default {settings.port})")
    serve.add_argument("--reload", action="store_true", help="auto-reload on code changes")
    serve.set_defaults(func=_serve)

    run = sub.add_parser("run", help="send any due invoices now, then exit")
    run.set_defaults(func=_run)

    status = sub.add_parser("status", help="show what is and is not configured")
    status.set_defaults(func=_status)

    sample = sub.add_parser("sample", help="render a demo invoice PDF")
    sample.add_argument("--out", default="out/sample-invoice.pdf")
    sample.set_defaults(func=_sample)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        args = parser.parse_args(["serve", *(argv or [])])
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
