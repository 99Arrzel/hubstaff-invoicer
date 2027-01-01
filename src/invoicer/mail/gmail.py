"""Gmail API transport.

Sends the same RFC 5322 message SMTP would, base64url-encoded into ``raw``.
Using the API rather than SMTP gives a straightforward OAuth path with no
app-password to store.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

import httpx

from .base import MailAuthError, MailError, Message, build_mime
from .oauth import GOOGLE, OAuthClient, TokenSet

GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1"
SEND_PATH = "/users/me/messages/send"
# The plain OAuth2 userinfo endpoint, which answers for the userinfo.email scope.
# The OpenID Connect one would require adding the openid scope.
USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
# Gmail's hard limit is 25 MB for the whole message; base64 inflates by ~33%.
MAX_MESSAGE_BYTES = 18 * 1024 * 1024


@dataclass(slots=True)
class GmailCredentials:
    client_id: str
    refresh_token: str
    client_secret: str = ""
    account_email: str = ""


class GmailMailer:
    name = "gmail"

    def __init__(
        self,
        credentials: GmailCredentials,
        *,
        redirect_uri: str = "http://127.0.0.1:8765/oauth/callback",
        timeout: float = 60.0,
    ) -> None:
        self.credentials = credentials
        self.timeout = timeout
        self._client = OAuthClient(
            GOOGLE,
            client_id=credentials.client_id,
            client_secret=credentials.client_secret,
            redirect_uri=redirect_uri,
        )
        self._tokens: TokenSet | None = None
        self._refreshed_credentials: TokenSet | None = None

    @property
    def last_refresh(self) -> TokenSet | None:
        return self._refreshed_credentials

    def sender_address(self) -> str:
        return self.credentials.account_email

    def send(self, message: Message) -> str:
        wire = build_mime(message, default_from=self.credentials.account_email)
        raw = wire.as_bytes()
        if len(raw) > MAX_MESSAGE_BYTES:
            raise MailError(
                f"message is {len(raw) / 1024 / 1024:.1f} MB before encoding; "
                "Gmail's limit is 25 MB after encoding"
            )

        encoded = base64.urlsafe_b64encode(raw).decode("ascii")
        response = self._request("POST", SEND_PATH, json={"raw": encoded})
        if response.status_code >= 400:
            raise MailError(_describe_send_error(response))
        body = response.json()
        return body.get("id", "")

    def verify(self) -> str:
        """Confirm the token works and return the mailbox address."""
        response = self._request("GET", USERINFO_URL, absolute=True)
        if response.status_code >= 400:
            raise MailAuthError(_describe_send_error(response))
        return response.json().get("email", "")

    # --- internals -------------------------------------------------------------

    def _request(
        self, method: str, path: str, *, absolute: bool = False, **kwargs
    ) -> httpx.Response:
        token = self._access_token()
        url = path if absolute else f"{GMAIL_BASE}{path}"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        try:
            return httpx.request(method, url, headers=headers, timeout=self.timeout, **kwargs)
        except httpx.HTTPError as exc:
            raise MailError(f"could not reach Gmail: {exc}") from exc

    def _access_token(self) -> str:
        if self._tokens and not self._tokens.expired:
            return self._tokens.access_token
        refreshed = self._client.refresh(self.credentials.refresh_token)
        self._tokens = refreshed
        self._refreshed_credentials = refreshed
        if refreshed.refresh_token:
            self.credentials.refresh_token = refreshed.refresh_token
        return refreshed.access_token


def _describe_send_error(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"Gmail returned {response.status_code}: {response.text[:300]}"

    error = body.get("error")
    if isinstance(error, dict):
        message = error.get("message", "")
        status = error.get("status", "")
        reasons = {d.get("reason", "") for d in error.get("errors", []) if isinstance(d, dict)}
    else:
        message = str(error or "")
        status = ""
        reasons = set()

    if response.status_code == 401 or status == "UNAUTHENTICATED":
        return (
            "Google rejected the stored authorisation "
            f"({message or 'invalid credentials'}). Reconnect the account. Note that "
            "refresh tokens for an app left in Testing status expire after 7 days."
        )
    if response.status_code == 403:
        if "insufficientPermissions" in reasons or "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in status:
            return "Google granted the token without the gmail.send scope. Reconnect and approve it."
        return f"Google refused the send ({message or status}). The account may be out of quota."
    if response.status_code == 400 and "Invalid To header" in message:
        return f"Gmail rejected a recipient address: {message}"
    return f"Gmail send failed ({response.status_code} {status}): {message}"
