"""Hubstaff API v2 client.

Only what this app needs: authenticate, list organisations and projects, identify
the signed-in user, and read tracked time for a date range.

Two things about this API are easy to get wrong and are handled explicitly here:

1. There is no *readable* time-entry endpoint. Tracked time is served by the
   ``activities`` endpoint, which returns fixed 10-minute blocks whose ``tracked``
   field is the total seconds worked in that block.

2. ``time_slot[stop]`` is **exclusive**. A naive ``start=1st, stop=28th`` query
   silently omits the whole final day of the period, so the range end is advanced
   by one day at the call site.

Authentication: a Hubstaff *personal access token* is not itself a bearer token.
It is a refresh token that must be exchanged at ``account.hubstaff.com/access_tokens``
for a short-lived access token. Organisation access tokens (``hsoat_...``) are
used directly with no exchange.
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from .billing import TimeEntry

BASE_URL = "https://api.hubstaff.com/v2"
ACCOUNT_URL = "https://account.hubstaff.com/access_tokens"
DEFAULT_TIMEOUT = 30.0

# Access tokens last ~24h; renew a little early so a request never races expiry.
EXPIRY_SKEW_SECONDS = 300

# The activities endpoint is fetched in windows. Hubstaff does not document a hard
# range cap, so windows are split automatically if the API rejects one rather than
# trusting a number.
WINDOW_DAYS = 7
MAX_PAGE_SIZE = 500  # documented default 100, maximum 500
MAX_PAGES = 200  # guards against a pagination loop
MAX_RETRIES = 3

MODE_PAT = "pat"
MODE_ORG_TOKEN = "org_token"
MODES = (MODE_PAT, MODE_ORG_TOKEN)


class HubstaffError(RuntimeError):
    """Something went wrong talking to Hubstaff."""


class HubstaffAuthError(HubstaffError):
    """The token was rejected. Re-entering it is the fix."""


class HubstaffRateLimited(HubstaffError):
    """Retries were exhausted while being throttled."""


@dataclass(slots=True)
class HubstaffAuth:
    """Stored Hubstaff credentials.

    ``pat`` is the personal access token string, which acts as a refresh token.
    ``org_token`` is an organisation access token, used directly.
    """

    mode: str = MODE_PAT
    pat: str = ""
    org_token: str = ""
    access_token: str = ""
    access_expires_at: dt.datetime | None = None

    def is_usable(self) -> bool:
        if self.mode == MODE_ORG_TOKEN:
            return bool(self.org_token)
        return bool(self.pat)


@dataclass(frozen=True, slots=True)
class HubstaffProject:
    id: int
    name: str
    status: str = ""
    organization_id: int = 0
    bill_rate: int = 0
    pay_rate: int = 0

    @property
    def label(self) -> str:
        return f"{self.name} (#{self.id})"


@dataclass(frozen=True, slots=True)
class HubstaffOrganization:
    id: int
    name: str

    @property
    def label(self) -> str:
        return f"{self.name} (#{self.id})"


@dataclass(frozen=True, slots=True)
class HubstaffUser:
    id: int
    name: str = ""
    email: str = ""


@dataclass(slots=True)
class HubstaffTokens:
    """Exchanges and caches access tokens.

    ``on_refresh`` is called with the new refresh token whenever Hubstaff returns
    one, so a rotated personal access token is persisted immediately instead of
    being lost with the process.
    """

    auth: HubstaffAuth
    account_url: str = ACCOUNT_URL
    timeout: float = DEFAULT_TIMEOUT
    on_refresh: Callable[[str], None] | None = None
    _exchanging: bool = field(default=False, repr=False)

    def headers(self) -> dict[str, str]:
        if self.auth.mode == MODE_ORG_TOKEN:
            if not self.auth.org_token:
                raise HubstaffAuthError("no Hubstaff organisation token is configured")
            return {"Authorization": f"Bearer {self.auth.org_token}"}

        if not self.auth.pat:
            raise HubstaffAuthError("no Hubstaff personal access token is configured")
        return {"Authorization": f"Bearer {self._access_token()}"}

    def _access_token(self) -> str:
        cached = self.auth.access_token
        expires_at = self.auth.access_expires_at
        if cached and expires_at and dt.datetime.now(dt.timezone.utc) < expires_at:
            return cached
        return self._exchange()

    def _exchange(self) -> str:
        if self.auth.mode == MODE_ORG_TOKEN:
            raise HubstaffAuthError("organisation tokens are used directly and never exchanged")

        # A personal access token is a refresh token. No client id or secret is
        # sent: Hubstaff rejects requests that include them.
        payload = {"grant_type": "refresh_token", "refresh_token": self.auth.pat}
        try:
            response = httpx.post(
                self.account_url,
                data=payload,
                headers={"Accept": "application/json"},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise HubstaffError(f"could not reach Hubstaff to exchange the token: {exc}") from exc

        if response.status_code in (400, 401, 403):
            raise HubstaffAuthError(
                "Hubstaff rejected the personal access token "
                f"(HTTP {response.status_code}: {response.text[:200]}). Create a new one at "
                "https://developer.hubstaff.com/account/personal-access-tokens with the "
                "hubstaff:read scope and paste it in Connections."
            )
        if response.status_code >= 400:
            raise HubstaffError(
                f"Hubstaff token exchange failed (HTTP {response.status_code}): "
                f"{response.text[:200]}"
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise HubstaffError("Hubstaff returned non-JSON from the token exchange") from exc

        access_token = body.get("access_token", "")
        if not access_token:
            raise HubstaffError(f"Hubstaff returned no access token: {body!r}")

        self.auth.access_token = access_token
        expires_in = body.get("expires_in")
        if isinstance(expires_in, (int, float, str)):
            try:
                seconds = max(0, int(expires_in) - EXPIRY_SKEW_SECONDS)
            except (TypeError, ValueError):
                seconds = 3600
            self.auth.access_expires_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
                seconds=seconds
            )

        rotated = body.get("refresh_token", "")
        # Hubstaff's portal says the refresh token rotates; its FAQ says it does
        # not. Storing the returned value is correct under either behaviour.
        if rotated and rotated != self.auth.pat:
            self.auth.pat = rotated
            if self.on_refresh is not None:
                self.on_refresh(rotated)

        return access_token


class HubstaffClient:
    def __init__(
        self,
        auth: HubstaffAuth,
        *,
        base_url: str = BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        tokens: HubstaffTokens | None = None,
        time_zone: str = "UTC",
    ) -> None:
        if not auth.is_usable():
            raise HubstaffAuthError("no Hubstaff token is configured")
        self.auth = auth
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.tokens = tokens or HubstaffTokens(auth, timeout=timeout)
        self.time_zone = time_zone

    # --- low level ----------------------------------------------------------

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        url = f"{self.base_url}{path}"
        attempt = 0
        while True:
            headers = {"Accept": "application/json", **self.tokens.headers()}
            try:
                response = httpx.get(url, params=params, headers=headers, timeout=self.timeout)
            except httpx.HTTPError as exc:
                raise HubstaffError(f"could not reach Hubstaff: {exc}") from exc

            if response.status_code in (429, 503) or response.status_code >= 500:
                if attempt >= MAX_RETRIES:
                    raise HubstaffRateLimited(
                        f"Hubstaff is throttling or unavailable (HTTP {response.status_code}) "
                        f"for {path}"
                    )
                time.sleep(_retry_delay(response, attempt))
                attempt += 1
                continue

            if response.status_code in (401, 403):
                # A stored access token may simply have aged out; retry once with
                # a fresh exchange before asking the user to intervene.
                if attempt == 0 and self.auth.mode == MODE_PAT:
                    self.auth.access_token = ""
                    self.auth.access_expires_at = None
                    attempt += 1
                    continue
                raise HubstaffAuthError(
                    f"Hubstaff rejected the token (HTTP {response.status_code}) for {path}. "
                    "Check the token's scope and that it can see this organisation."
                )
            if response.status_code >= 400:
                raise HubstaffError(_describe_error(response, path, params))

            try:
                payload = response.json()
            except ValueError as exc:
                raise HubstaffError(f"Hubstaff returned non-JSON for {path}") from exc
            return payload if isinstance(payload, dict) else {}

    # --- endpoints ----------------------------------------------------------

    def organizations(self) -> list[HubstaffOrganization]:
        payload = self._get("/organizations")
        return [
            HubstaffOrganization(id=int(item["id"]), name=str(item.get("name", "")))
            for item in payload.get("organizations", [])
            if item.get("id") is not None
        ]

    def projects(self, organization_id: int) -> list[HubstaffProject]:
        result: list[HubstaffProject] = []
        for item in self._paginate(
            f"/organizations/{organization_id}/projects", {"status": "active"}
        ):
            if item.get("id") is None:
                continue
            result.append(
                HubstaffProject(
                    id=int(item["id"]),
                    name=str(item.get("name", "")),
                    status=str(item.get("status", "")),
                    organization_id=organization_id,
                    bill_rate=_as_int(item.get("bill_rate")),
                    pay_rate=_as_int(item.get("pay_rate")),
                )
            )
        return sorted(result, key=lambda project: project.name.lower())

    def me(self, organization_id: int) -> HubstaffUser:
        payload = self._get(f"/organizations/{organization_id}/users/me")
        user = payload.get("user") or payload
        return HubstaffUser(
            id=_as_int(user.get("id")),
            name=str(user.get("name", "")),
            email=str(user.get("email", "")),
        )

    def activities(
        self,
        organization_id: int,
        start: dt.date,
        end: dt.date,
    ) -> list[TimeEntry]:
        """Tracked time for an inclusive UTC date range.

        No project or user filter is sent: the documented query encoding for array
        parameters is ambiguous, and filtering client-side removes that risk
        entirely. Callers narrow the result by project and user.
        """
        entries: list[TimeEntry] = []
        for window_start, window_end in _windows(start, end, WINDOW_DAYS):
            entries.extend(self._activities_in_window(organization_id, window_start, window_end))
        return entries

    def _activities_in_window(
        self, organization_id: int, start: dt.date, end: dt.date
    ) -> list[TimeEntry]:
        # time_slot[stop] is exclusive, so the day after the window end is sent.
        params: dict[str, Any] = {
            "time_slot[start]": _iso(start),
            "time_slot[stop]": _iso(end + dt.timedelta(days=1)),
        }
        if self.time_zone:
            params["time_zone"] = self.time_zone

        path = f"/organizations/{organization_id}/activities"
        try:
            return [
                parsed
                for raw in self._paginate(path, params)
                if (parsed := _parse_activity(raw)) is not None
            ]
        except HubstaffError as exc:
            if start >= end or "HTTP 400" not in str(exc):
                raise
            # The range was rejected: halve it and try each half.
            midpoint = start + (end - start) / 2
            return [
                *self._activities_in_window(organization_id, start, midpoint),
                *self._activities_in_window(
                    organization_id, midpoint + dt.timedelta(days=1), end
                ),
            ]

    def _paginate(self, path: str, params: dict[str, Any]) -> Iterator[dict]:
        """Yield every item across pages, following page_start_id."""
        page_start_id: int | None = None
        seen: set[int] = set()

        for _ in range(MAX_PAGES):
            page_params = dict(params)
            page_params["page_limit"] = MAX_PAGE_SIZE
            if page_start_id is not None:
                page_params["page_start_id"] = page_start_id

            payload = self._get(path, page_params)
            items = _items_of(payload)
            yield from items

            next_id = _next_page_start_id(payload)
            if next_id is None or next_id in seen:
                return
            seen.add(next_id)
            page_start_id = next_id


# --- helpers -------------------------------------------------------------------


def _items_of(payload: dict) -> list[dict]:
    """The list a response carries, whichever collection this endpoint uses."""
    for key in ("activities", "projects", "organizations"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _next_page_start_id(payload: dict) -> int | None:
    pagination = payload.get("pagination")
    if not isinstance(pagination, dict):
        return None
    for key in ("page_start_id", "next_page_start_id"):
        value = pagination.get(key)
        if value in (None, "", 0):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _iso(day: dt.date) -> str:
    return f"{day.isoformat()}T00:00:00Z"


def _windows(start: dt.date, end: dt.date, days: int) -> Iterator[tuple[dt.date, dt.date]]:
    cursor = start
    while cursor <= end:
        window_end = min(cursor + dt.timedelta(days=max(1, days) - 1), end)
        yield cursor, window_end
        cursor = window_end + dt.timedelta(days=1)


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _parse_activity(raw: dict) -> TimeEntry | None:
    """Normalise one Hubstaff activity block.

    Blocks with no tracked seconds and blocks outside a project are dropped: a
    running timer reports zero, and billing a running timer would produce an
    amount that changes a second later.
    """
    seconds = _as_int(raw.get("tracked"))
    if seconds <= 0:
        return None

    project_id = raw.get("project_id")
    if project_id is None:
        return None

    day = _activity_day(raw)
    if day is None:
        return None

    return TimeEntry(
        project_id=int(project_id),
        day=day,
        seconds=seconds,
        user_id=_as_int(raw.get("user_id")),
        billable=bool(raw.get("billable", True)),
        task_id=int(raw["task_id"]) if raw.get("task_id") is not None else None,
        task_name=str(raw.get("task_name") or ""),
        note=str(raw.get("note") or ""),
    )


def _activity_day(raw: dict) -> dt.date | None:
    """The day an activity belongs to.

    Prefers Hubstaff's own ``date``, which is the organisation-local day and
    therefore matches the period boundaries when ``time_zone=UTC`` is requested.
    Falls back to the start timestamp in UTC.
    """
    explicit = raw.get("date")
    if isinstance(explicit, str) and len(explicit) >= 10:
        try:
            return dt.date.fromisoformat(explicit[:10])
        except ValueError:
            pass

    for key in ("starts_at", "time_slot", "created_at"):
        parsed = _parse_timestamp(raw.get(key))
        if parsed is not None:
            return parsed.astimezone(dt.timezone.utc).date()
    return None


def _parse_timestamp(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    header = response.headers.get("Retry-After", "")
    try:
        return min(float(header), 30.0)
    except (TypeError, ValueError):
        return min(2.0**attempt, 8.0)


def _describe_error(response: httpx.Response, path: str, params: dict | None) -> str:
    detail = response.text[:300]
    if response.status_code == 400:
        return f"Hubstaff rejected the request (HTTP 400) for {path} with {params or {}}: {detail}"
    if response.status_code == 404:
        return (
            f"Hubstaff has no {path}: check the organisation id, and that this "
            f"token can see it. {detail}"
        )
    return f"Hubstaff error HTTP {response.status_code} for {path}: {detail}"


__all__ = [
    "ACCOUNT_URL",
    "BASE_URL",
    "MODE_ORG_TOKEN",
    "MODE_PAT",
    "MODES",
    "HubstaffAuth",
    "HubstaffAuthError",
    "HubstaffClient",
    "HubstaffError",
    "HubstaffOrganization",
    "HubstaffProject",
    "HubstaffRateLimited",
    "HubstaffTokens",
    "HubstaffUser",
]
