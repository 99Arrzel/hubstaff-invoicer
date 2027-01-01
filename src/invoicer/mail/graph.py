"""Microsoft Graph ``sendMail`` transport.

Uses the JSON API rather than SMTP because Graph works over HTTPS 443 and takes
the PDF as a base64 file attachment directly, with no MIME assembly.

Personal live.com / outlook.com / hotmail.com accounts work here as long as the
app registration allows personal Microsoft accounts; ``common`` is used as the
authority so both work and personal accounts resolve.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

import httpx

from .base import MailAuthError, MailError, Message
from .oauth import MICROSOFT, OAuthClient, TokenSet

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
SEND_PATH = "/me/sendMail"
PROFILE_PATH = "/me"
# Graph rejects requests above roughly 4 MB once base64 inflates the payload.
MAX_ATTACHMENT_BYTES = 3 * 1024 * 1024


@dataclass(slots=True)
class GraphCredentials:
    client_id: str
    refresh_token: str
    client_secret: str = ""
    account_email: str = ""
    access_token: str = ""
    expires_at = None
    scopes: list[str] | None = None


class GraphMailer:
    name = "graph"

    def __init__(
        self,
        credentials: GraphCredentials,
        *,
        redirect_uri: str = "http://127.0.0.1:8765/oauth/callback",
        timeout: float = 60.0,
    ) -> None:
        self.credentials = credentials
        self.timeout = timeout
        self._client = OAuthClient(
            MICROSOFT,
            client_id=credentials.client_id,
            client_secret=credentials.client_secret,
            redirect_uri=redirect_uri,
        )
        self._tokens: TokenSet | None = None
        self._refreshed_credentials: TokenSet | None = None

    @property
    def last_refresh(self) -> TokenSet | None:
        """Set when a refresh token was rotated, so the caller can persist it."""
        return self._refreshed_credentials

    def sender_address(self) -> str:
        return self.credentials.account_email

    def send(self, message: Message) -> str:
        payload = self._payload(message)
        response = self._request("POST", SEND_PATH, json=payload)
        if response.status_code >= 400:
            raise MailError(_describe_send_error(response))
        # sendMail returns 202 Accepted with no body, so the request id is the
        # only correlation handle available.
        return response.headers.get("request-id", "")

    def verify(self) -> str:
        """Confirm the token works and return the mailbox address."""
        response = self._request("GET", PROFILE_PATH, params={"$select": "mail,userPrincipalName"})
        if response.status_code >= 400:
            raise MailAuthError(_describe_send_error(response))
        body = response.json()
        return body.get("mail") or body.get("userPrincipalName") or ""

    # --- internals -------------------------------------------------------------

    def _payload(self, message: Message) -> dict:
        for attachment in message.attachments:
            if len(attachment.content) > MAX_ATTACHMENT_BYTES:
                raise MailError(
                    f"attachment {attachment.filename} is "
                    f"{len(attachment.content) / 1024 / 1024:.1f} MB; Graph's limit is 3 MB"
                )

        body: dict = {
            "subject": message.subject,
            "body": {"contentType": "HTML", "content": message.html},
            "toRecipients": [_recipient(address) for address in message.to],
        }
        if message.cc:
            body["ccRecipients"] = [_recipient(address) for address in message.cc]
        if message.bcc:
            body["bccRecipients"] = [_recipient(address) for address in message.bcc]
        if message.reply_to:
            body["replyTo"] = [_recipient(message.reply_to)]

        if message.attachments:
            body["attachments"] = [
                {
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": attachment.filename,
                    "contentType": attachment.mime_type,
                    "contentBytes": base64.b64encode(attachment.content).decode("ascii"),
                }
                for attachment in message.attachments
            ]

        return {"message": body, "saveToSentItems": True}

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        token = self._access_token()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        try:
            return httpx.request(
                method, f"{GRAPH_BASE}{path}", headers=headers, timeout=self.timeout, **kwargs
            )
        except httpx.HTTPError as exc:
            raise MailError(f"could not reach Microsoft Graph: {exc}") from exc

    def _access_token(self) -> str:
        if self._tokens and not self._tokens.expired:
            return self._tokens.access_token
        refreshed = self._client.refresh(self.credentials.refresh_token)
        self._tokens = refreshed
        self._refreshed_credentials = refreshed
        if refreshed.refresh_token:
            self.credentials.refresh_token = refreshed.refresh_token
        return refreshed.access_token


def _recipient(address: str) -> dict:
    return {"emailAddress": {"address": address}}


def _describe_send_error(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"Microsoft Graph returned {response.status_code}: {response.text[:300]}"

    error = body.get("error") or {}
    code = error.get("code", "")
    detail = error.get("message", "")

    if response.status_code == 401 or code in {"InvalidAuthenticationToken", "TokenExpired"}:
        return f"Microsoft rejected the stored authorisation ({code}). Reconnect the account."
    if code == "ErrorAccessDenied" or response.status_code == 403:
        return (
            f"Microsoft denied sending ({code}: {detail}). The account may lack "
            "Mail.Send consent, or it is a work account that blocks it."
        )
    if code == "ErrorInvalidRecipients":
        return f"Microsoft rejected a recipient address: {detail}"
    return f"Microsoft Graph send failed ({response.status_code} {code}): {detail}"
