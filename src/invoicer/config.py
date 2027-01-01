"""Application settings: infrastructure only.

Business data (clients, invoices, sender identity) lives in the database and is
edited through the web UI. This module holds only things that must exist before
the database is reachable.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_prefix="INVOICER_",
        extra="ignore",
    )

    # Where the two SQLite files live.
    data_dir: Path = Field(default=REPO_ROOT / "data")

    # Generated invoice PDFs.
    out_dir: Path = Field(default=REPO_ROOT / "out")

    # Local-only bind. Do not expose this app to a network: it holds mail tokens
    # and has no authentication of its own.
    host: str = "127.0.0.1"
    port: int = 8765

    # Base URL used to build the OAuth redirect_uri. Must byte-for-byte match what
    # is registered with the identity provider, including port and scheme.
    public_base_url: str | None = None

    # Scheduler tick timezone. Invoice periods and 09:00 send times are UTC.
    timezone: str = "UTC"

    # Background catch-up loop interval, in minutes.
    scheduler_interval_minutes: int = 15

    @property
    def ledger_db_path(self) -> Path:
        """Business data. Back up the ledger privately."""
        return self.data_dir / "invoicer.db"

    @property
    def secrets_db_path(self) -> Path:
        """OAuth refresh tokens + provider credentials. Gitignored, never committed."""
        return self.data_dir / "secrets.db"

    @property
    def base_url(self) -> str:
        """Origin the UI is reached on, for building links."""
        return self.public_base_url or f"http://localhost:{self.port}"

    def oauth_redirect_uri(self, provider: str) -> str:
        """The callback URI to register with an identity provider.

        Providers disagree about loopback hosts:

        * Microsoft matches ``http://localhost`` regardless of port, so the URI
          stays valid if the port changes, and it accepts that form in the portal.
        * Google's native-app flow requires the loopback *IP literal*
          (``127.0.0.1``) and does not accept ``localhost``.

        Both must be byte-identical to what is registered, so they are built here
        once rather than at each call site.
        """
        if self.public_base_url:
            return f"{self.public_base_url.rstrip('/')}/oauth/callback"
        host = "127.0.0.1" if provider == "gmail" else "localhost"
        return f"http://{host}:{self.port}/oauth/callback"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()
