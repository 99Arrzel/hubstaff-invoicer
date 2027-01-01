"""SMTP transport.

Works with any provider that still accepts a username and password, including a
local debug server. Kept as the fallback path because it needs no OAuth app
registration: if a provider's OAuth flow is ever unavailable, invoices can still
go out.
"""

from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass

from .base import MailAuthError, MailError, Message, build_mime


@dataclass(slots=True)
class SmtpConfig:
    host: str
    port: int = 587
    username: str = ""
    password: str = ""
    from_email: str = ""
    from_name: str = ""
    use_starttls: bool = True
    use_ssl: bool = False
    timeout: float = 30.0

    @property
    def effective_from(self) -> str:
        return self.from_email or self.username


class SmtpMailer:
    name = "smtp"

    def __init__(self, config: SmtpConfig) -> None:
        self.config = config

    def sender_address(self) -> str:
        return self.config.effective_from

    def send(self, message: Message) -> str:
        if not self.config.host:
            raise MailError("SMTP host is not configured")
        if not self.config.effective_from:
            raise MailError("SMTP needs a From address or a username")

        wire = build_mime(message, default_from=self.config.effective_from)
        try:
            with self._connect() as client:
                if self.config.username:
                    client.login(self.config.username, self.config.password)
                # send_message reads To/Cc/Bcc for the envelope and removes the
                # Bcc header, so blind recipients stay blind.
                client.send_message(wire)
        except smtplib.SMTPAuthenticationError as exc:
            raise MailAuthError(f"SMTP authentication failed: {exc.smtp_error!r}") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise MailError(f"SMTP delivery failed: {exc}") from exc
        return wire.get("Message-ID", "")

    def verify(self) -> None:
        """Connect and authenticate without sending. Used by the UI's test button."""
        try:
            with self._connect() as client:
                if self.config.username:
                    client.login(self.config.username, self.config.password)
        except smtplib.SMTPAuthenticationError as exc:
            raise MailAuthError(f"SMTP authentication failed: {exc.smtp_error!r}") from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise MailError(f"could not reach {self.config.host}:{self.config.port}: {exc}") from exc

    def _connect(self) -> smtplib.SMTP:
        context = ssl.create_default_context()
        if self.config.use_ssl:
            return smtplib.SMTP_SSL(
                self.config.host,
                self.config.port,
                timeout=self.config.timeout,
                context=context,
            )
        client = smtplib.SMTP(self.config.host, self.config.port, timeout=self.config.timeout)
        client.ehlo()
        if self.config.use_starttls:
            client.starttls(context=context)
            client.ehlo()
        return client
