"""OAuth 2.0 authorization-code flow with PKCE, plus token refresh.

Applies to both Microsoft Graph and Google, which differ only in endpoint URLs,
scope strings and a couple of authorize parameters.

PKCE without a client secret is used by default. Both providers accept a public
client for a loopback redirect, which means no secret has to be stored or
rotated; a secret is still accepted for providers or registrations that demand
one.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx

from .base import MailAuthError, MailError

# Renew this many seconds before actual expiry, so a request never races the clock.
EXPIRY_SKEW_SECONDS = 120


@dataclass(frozen=True, slots=True)
class OAuthProvider:
    key: str
    label: str
    authorize_endpoint: str
    token_endpoint: str
    scopes: tuple[str, ...]
    # Extra query parameters on the authorize URL. Google needs both to hand back
    # a refresh token and to re-issue one on every later consent.
    authorize_params: dict[str, str] = field(default_factory=dict)
    # A native/public client must NOT present a secret. Microsoft rejects one with
    # AADSTS700025, so the field is not even offered for that provider.
    uses_secret: bool = True

    @property
    def scope_string(self) -> str:
        return " ".join(self.scopes)


# Personal Microsoft accounts live in the ``consumers`` tenant. ``common`` would
# also work for an app registered to accept personal accounts, but it additionally
# admits organisational accounts, which is not what this app is for.
MICROSOFT_TENANT = "consumers"


def microsoft_provider(tenant: str = MICROSOFT_TENANT) -> OAuthProvider:
    base = f"https://login.microsoftonline.com/{tenant or MICROSOFT_TENANT}/oauth2/v2.0"
    return OAuthProvider(
        key="microsoft",
        label="Microsoft (Outlook / live.com)",
        authorize_endpoint=f"{base}/authorize",
        token_endpoint=f"{base}/token",
        scopes=(
            "offline_access",
            "https://graph.microsoft.com/Mail.Send",
            "https://graph.microsoft.com/User.Read",
        ),
        uses_secret=False,
    )


MICROSOFT = microsoft_provider()

GOOGLE = OAuthProvider(
    key="google",
    label="Google (Gmail)",
    authorize_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
    token_endpoint="https://oauth2.googleapis.com/token",
    scopes=(
        # Send-only. Gmail's users.getProfile does not accept gmail.send on its
        # own, so the account's address comes from the userinfo endpoint instead.
        "https://www.googleapis.com/auth/gmail.send",
        "https://www.googleapis.com/auth/userinfo.email",
    ),
    authorize_params={
        "access_type": "offline",
        # Without prompt=consent Google only returns a refresh token on the very
        # first consent for a client, so reconnecting silently yields no token.
        "prompt": "consent",
        "include_granted_scopes": "true",
    },
    # Google issues a client secret for Desktop clients but treats it as
    # non-confidential; sending it is optional and some registrations expect it.
    uses_secret=True,
)

PROVIDERS: dict[str, OAuthProvider] = {p.key: p for p in (MICROSOFT, GOOGLE)}


@dataclass(slots=True)
class TokenSet:
    access_token: str
    refresh_token: str = ""
    expires_at: datetime | None = None
    scopes: list[str] = field(default_factory=list)
    token_type: str = "Bearer"
    id_token: str = ""

    @property
    def expired(self) -> bool:
        if self.expires_at is None:
            return False
        return datetime.now(timezone.utc) >= self.expires_at


def generate_verifier() -> str:
    return secrets.token_urlsafe(64)


def challenge_for(verifier: str) -> str:
    """S256 challenge: base64url of the SHA-256 digest, padding stripped."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def new_state() -> str:
    return secrets.token_urlsafe(24)


class OAuthClient:
    """Talks to one provider's authorize and token endpoints."""

    def __init__(
        self,
        provider: OAuthProvider,
        *,
        client_id: str,
        client_secret: str = "",
        redirect_uri: str,
        timeout: float = 30.0,
    ) -> None:
        if not client_id:
            raise MailError(
                f"{provider.label} is not configured: register an application and "
                "paste its client id in Connections."
            )
        self.provider = provider
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.timeout = timeout

    def authorize_url(self, *, state: str, verifier: str) -> str:
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": self.provider.scope_string,
            "state": state,
            "code_challenge": challenge_for(verifier),
            "code_challenge_method": "S256",
            "response_mode": "query",
            **self.provider.authorize_params,
        }
        return f"{self.provider.authorize_endpoint}?{urlencode(params)}"

    def exchange_code(self, code: str, verifier: str) -> TokenSet:
        return self._post(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
                "client_id": self.client_id,
                "code_verifier": verifier,
            }
        )

    def refresh(self, refresh_token: str) -> TokenSet:
        if not refresh_token:
            raise MailAuthError(f"{self.provider.label} has no stored refresh token; reconnect")
        tokens = self._post(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self.client_id,
                "scope": self.provider.scope_string,
            }
        )
        # Providers may rotate the refresh token or omit it; keep the old one then.
        if not tokens.refresh_token:
            tokens.refresh_token = refresh_token
        return tokens

    def _post(self, data: dict[str, str]) -> TokenSet:
        payload = dict(data)
        # Native/public clients must not present a secret: Microsoft answers with
        # AADSTS700025 if one is sent.
        if self.client_secret and self.provider.uses_secret:
            payload["client_secret"] = self.client_secret

        try:
            response = httpx.post(
                self.provider.token_endpoint,
                data=payload,
                headers={"Accept": "application/json"},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise MailError(f"could not reach {self.provider.label}: {exc}") from exc

        body = _json_or_empty(response)
        if response.status_code >= 400:
            raise MailAuthError(_describe_token_error(self.provider, body, response))

        access_token = body.get("access_token", "")
        if not access_token:
            raise MailAuthError(f"{self.provider.label} returned no access token: {body!r}")

        expires_in = body.get("expires_in")
        expires_at = None
        if expires_in:
            expires_at = datetime.now(timezone.utc) + timedelta(
                seconds=max(0, int(expires_in) - EXPIRY_SKEW_SECONDS)
            )

        scopes = body.get("scope", "")
        return TokenSet(
            access_token=access_token,
            refresh_token=body.get("refresh_token", ""),
            expires_at=expires_at,
            scopes=scopes.split() if isinstance(scopes, str) and scopes else [],
            token_type=body.get("token_type", "Bearer"),
            id_token=body.get("id_token", ""),
        )


def _json_or_empty(response: httpx.Response) -> dict:
    try:
        parsed = response.json()
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _describe_token_error(provider: OAuthProvider, body: dict, response: httpx.Response) -> str:
    """Turn an OAuth error into something the user can act on."""
    error = str(body.get("error", "")).lower()
    detail = body.get("error_description") or response.text[:300]

    if error == "invalid_grant":
        return (
            f"{provider.label} rejected the saved authorisation ({detail}). "
            "It has expired or been revoked - reconnect the account."
        )
    if error in {"invalid_client", "unauthorized_client"}:
        return (
            f"{provider.label} rejected the application registration ({detail}). "
            "Check the client id, and that the redirect URI matches exactly."
        )
    if error in {"interaction_required", "consent_required", "invalid_scope"}:
        return f"{provider.label} needs you to grant consent again ({detail})."
    return f"{provider.label} authorisation failed ({response.status_code}): {detail}"


@dataclass(slots=True)
class PendingAuthorization:
    """Short-lived state held between the redirect out and the callback."""

    state: str
    verifier: str
    provider_key: str
    redirect_uri: str
    created_at: float = field(default_factory=time.monotonic)

    def is_fresh(self, max_age_seconds: float = 600.0) -> bool:
        return (time.monotonic() - self.created_at) < max_age_seconds
