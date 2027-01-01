"""Mail provider interface and shared MIME construction.

Everything a provider needs to know about an outbound invoice email lives in
``Message``. Providers differ only in transport: Microsoft Graph takes JSON,
Gmail and SMTP take the same RFC 5322 bytes, which is why the MIME builder is
shared rather than duplicated per provider.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Protocol, runtime_checkable

PDF_MIME = "application/pdf"


class MailError(RuntimeError):
    """Delivery failed for a reason the user can usually act on."""


class MailNotConnected(MailError):
    """No provider is connected yet."""


class MailAuthError(MailError):
    """Credentials were rejected. Reconnecting is the fix."""


@dataclass(slots=True)
class Attachment:
    filename: str
    content: bytes
    mime_type: str = PDF_MIME

    @property
    def maintype(self) -> str:
        return self.mime_type.split("/", 1)[0]

    @property
    def subtype(self) -> str:
        parts = self.mime_type.split("/", 1)
        return parts[1] if len(parts) > 1 else "octet-stream"


@dataclass(slots=True)
class Message:
    to: list[str]
    subject: str
    html: str
    text: str
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    from_email: str = ""
    from_name: str = ""
    reply_to: str = ""

    @property
    def recipients(self) -> list[str]:
        """Everyone who must receive a copy, for the SMTP envelope."""
        return [*self.to, *self.cc, *self.bcc]


@runtime_checkable
class Mailer(Protocol):
    """A way to send mail. One implementation per provider."""

    name: str

    def sender_address(self) -> str:
        """The address mail will appear to come from."""

    def send(self, message: Message) -> str:
        """Deliver, returning the provider's message id."""


def build_mime(message: Message, *, default_from: str) -> EmailMessage:
    """Build the wire format shared by SMTP and Gmail.

    Structure is multipart/mixed containing multipart/alternative, so clients
    that cannot render HTML still show readable text.
    """
    sender = message.from_email or default_from
    if not sender:
        raise MailError("no sender address: connect a mailbox or set a From address")

    root = EmailMessage()
    root["From"] = formataddr((message.from_name, sender)) if message.from_name else sender
    root["To"] = ", ".join(message.to)
    if message.cc:
        root["Cc"] = ", ".join(message.cc)
    if message.bcc:
        # Kept in the header for providers that use it as the envelope; smtplib
        # strips it before transmission.
        root["Bcc"] = ", ".join(message.bcc)
    root["Subject"] = message.subject
    if message.reply_to:
        root["Reply-To"] = message.reply_to
    root["Date"] = formatdate(localtime=False)
    root["Message-ID"] = make_msgid(domain=sender.split("@")[-1] or None)

    root.set_content(message.text)
    root.add_alternative(message.html, subtype="html")

    for attachment in message.attachments:
        root.add_attachment(
            attachment.content,
            maintype=attachment.maintype,
            subtype=attachment.subtype,
            filename=attachment.filename,
        )
    return root
