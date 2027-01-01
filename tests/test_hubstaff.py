"""Hubstaff integration.

Checked against the documented wire format with mocked HTTP. Two of these guard
mistakes that would silently produce wrong invoices rather than errors: the
exclusive ``time_slot[stop]`` boundary, and filtering tracked time per user.
"""

from __future__ import annotations

import datetime as dt

import httpx
import pytest
import respx

from invoicer.hubstaff import (
    ACCOUNT_URL,
    BASE_URL,
    MODE_ORG_TOKEN,
    MODE_PAT,
    HubstaffAuth,
    HubstaffAuthError,
    HubstaffClient,
    HubstaffError,
    HubstaffTokens,
)

ORGS = f"{BASE_URL}/organizations"
ACTIVITIES = f"{BASE_URL}/organizations/7/activities"


def _exchange(token="at-1", refresh="pat-2", expires_in=86400):
    return httpx.Response(
        200,
        json={
            "access_token": token,
            "token_type": "bearer",
            "expires_in": expires_in,
            "refresh_token": refresh,
        },
    )


def _client(*, seeded: bool = True, **overrides) -> tuple[HubstaffClient, list[str]]:
    """A client with a valid cached access token unless a test wants the exchange.

    Seeding by default keeps each test focused on one behaviour instead of
    re-mocking authentication everywhere.
    """
    auth = HubstaffAuth(mode=MODE_PAT, pat="pat-1", **overrides)
    if seeded:
        auth.access_token = "at-seeded"
        auth.access_expires_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)
    rotated: list[str] = []
    tokens = HubstaffTokens(auth, on_refresh=rotated.append)
    return HubstaffClient(auth, tokens=tokens), rotated


# --- authentication ------------------------------------------------------------


@respx.mock
def test_personal_access_token_is_exchanged_not_used_directly():
    exchange = respx.post(ACCOUNT_URL).mock(return_value=_exchange())
    respx.get(ORGS).mock(return_value=httpx.Response(200, json={"organizations": [{"id": 7, "name": "Acme"}]}))
    client, rotated = _client(seeded=False)

    result = client.organizations()

    assert [org.id for org in result] == [7]

    form = exchange.calls[0].request.content.decode()
    assert "grant_type=refresh_token" in form
    assert "refresh_token=pat-1" in form
    # Hubstaff rejects the exchange if client credentials are attached.
    assert "client_id" not in form
    assert "client_secret" not in form

    # The API call itself uses the exchanged access token.
    assert respx.routes[1].calls[0].request.headers["Authorization"] == "Bearer at-1"
    assert rotated == ["pat-2"], "a rotated refresh token must be handed back for storage"


@respx.mock
def test_access_token_is_reused_across_calls():
    exchange = respx.post(ACCOUNT_URL).mock(return_value=_exchange())
    respx.get(ORGS).mock(return_value=httpx.Response(200, json={"organizations": []}))
    client, _ = _client(seeded=False)

    client.organizations()
    client.organizations()

    assert exchange.call_count == 1, "a valid access token must not be re-exchanged per call"


@respx.mock
def test_org_token_is_used_directly_with_no_exchange():
    exchange = respx.post(ACCOUNT_URL).mock(return_value=_exchange())
    route = respx.get(ORGS).mock(return_value=httpx.Response(200, json={"organizations": []}))
    auth = HubstaffAuth(mode=MODE_ORG_TOKEN, org_token="hsoat-xyz")
    client = HubstaffClient(auth)

    client.organizations()

    assert not exchange.called
    assert route.calls[0].request.headers["Authorization"] == "Bearer hsoat-xyz"


@respx.mock
def test_rejected_refresh_token_tells_the_user_what_to_do():
    respx.post(ACCOUNT_URL).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    client, _ = _client(seeded=False)
    with pytest.raises(HubstaffAuthError, match="personal access token"):
        client.organizations()


@respx.mock
def test_expired_access_token_is_re_exchanged_once_before_failing():
    """A cached token can age out mid-process; that must not need user action."""
    exchange = respx.post(ACCOUNT_URL).mock(return_value=_exchange(token="at-2", refresh="pat-1"))
    respx.get(ORGS).mock(
        side_effect=[
            httpx.Response(401, json={"error": "unauthorized"}),
            httpx.Response(200, json={"organizations": [{"id": 3, "name": "Retry"}]}),
        ]
    )
    client, _ = _client()

    assert [org.id for org in client.organizations()] == [3]
    assert exchange.call_count == 1, "exactly one re-exchange should be attempted"


@respx.mock
def test_persistent_rejection_raises_auth_error():
    respx.post(ACCOUNT_URL).mock(return_value=_exchange())
    respx.get(ORGS).mock(return_value=httpx.Response(403, json={"error": "forbidden"}))
    client, _ = _client()
    with pytest.raises(HubstaffAuthError, match="rejected the token"):
        client.organizations()


def test_a_client_without_a_token_is_rejected_up_front():
    with pytest.raises(HubstaffAuthError, match="no Hubstaff token"):
        HubstaffClient(HubstaffAuth(mode=MODE_PAT, pat=""))


# --- activities ----------------------------------------------------------------


@respx.mock
def test_activities_use_exclusive_stop_so_the_final_day_is_included():
    """The whole last day of a period is dropped if stop is sent as the end date.

    The range is fetched in windows, so the property that matters is that the
    windows tile the period with a half-open interval and the last stop lands one
    day past the period end.
    """
    respx.get(ACTIVITIES).mock(return_value=httpx.Response(200, json={"activities": []}))
    client, _ = _client()

    client.activities(7, dt.date(2026, 2, 1), dt.date(2026, 2, 28))

    windows = [
        (
            call.request.url.params["time_slot[start]"],
            call.request.url.params["time_slot[stop]"],
        )
        for call in respx.routes[0].calls
    ]

    assert windows[0][0] == "2026-02-01T00:00:00Z"
    assert windows[-1][1] == "2026-03-01T00:00:00Z", "the final window must reach past 28 Feb"

    # Half-open windows must tile exactly: no gaps, no double counting.
    for (_, previous_stop), (next_start, _) in zip(windows, windows[1:], strict=False):
        assert previous_stop == next_start


@respx.mock
def test_activities_windows_cover_a_leap_day():
    respx.get(ACTIVITIES).mock(return_value=httpx.Response(200, json={"activities": []}))
    client, _ = _client()

    client.activities(7, dt.date(2024, 2, 1), dt.date(2024, 2, 29))

    windows = [
        (
            call.request.url.params["time_slot[start]"],
            call.request.url.params["time_slot[stop]"],
        )
        for call in respx.routes[0].calls
    ]
    assert windows[-1][1] == "2024-03-01T00:00:00Z"


@respx.mock
def test_activities_are_paginated_to_exhaustion():
    def responder(request):
        start_id = request.url.params.get("page_start_id")
        if start_id is None:
            return httpx.Response(
                200,
                json={
                    "activities": [{"project_id": 1, "tracked": 600, "date": "2026-02-02", "user_id": 42}],
                    "pagination": {"page_start_id": 500},
                },
            )
        return httpx.Response(
            200,
            json={"activities": [{"project_id": 1, "tracked": 900, "date": "2026-02-03", "user_id": 42}]},
        )

    route = respx.get(ACTIVITIES).mock(side_effect=responder)
    client, _ = _client()

    entries = client.activities(7, dt.date(2026, 2, 1), dt.date(2026, 2, 3))

    assert [entry.seconds for entry in entries] == [600, 900]
    assert route.call_count == 2
    assert route.calls[1].request.url.params["page_start_id"] == "500"


@respx.mock
def test_a_pagination_loop_cannot_spin_forever():
    route = respx.get(ACTIVITIES).mock(
        return_value=httpx.Response(
            200,
            json={
                "activities": [{"project_id": 1, "tracked": 60, "date": "2026-02-02"}],
                "pagination": {"page_start_id": 500},
            },
        )
    )
    client, _ = _client()

    client.activities(7, dt.date(2026, 2, 1), dt.date(2026, 2, 1))

    # The repeated cursor is detected and the walk stops instead of looping.
    assert route.call_count == 2


@respx.mock
def test_a_rejected_range_is_split_rather_than_failing():
    calls: list[str] = []

    def responder(request):
        start = request.url.params["time_slot[start]"]
        stop = request.url.params["time_slot[stop]"]
        calls.append(f"{start}..{stop}")
        # Refuse the wide window the way a server-side range cap would.
        if start.startswith("2026-02-01") and stop.startswith("2026-02-08"):
            return httpx.Response(400, json={"error": "range too wide"})
        return httpx.Response(
            200,
            json={"activities": [{"project_id": 1, "tracked": 3600, "date": "2026-02-03"}]},
        )

    respx.get(ACTIVITIES).mock(side_effect=responder)
    client, _ = _client()

    entries = client.activities(7, dt.date(2026, 2, 1), dt.date(2026, 2, 7))

    assert len(calls) > 1, "the range should have been split"
    assert entries, "the halves should still return data"
    assert all(entry.seconds == 3600 for entry in entries)


@respx.mock
def test_activity_parsing_uses_tracked_seconds_and_drops_running_timers():
    respx.get(ACTIVITIES).mock(
        return_value=httpx.Response(
            200,
            json={
                "activities": [
                    {"id": 1, "project_id": 100, "tracked": 5400, "date": "2026-02-02", "user_id": 42},
                    # A running timer reports zero and must not be billed.
                    {"id": 2, "project_id": 100, "tracked": 0, "date": "2026-02-02", "user_id": 42},
                    # Time not attached to a project cannot be billed to a client.
                    {"id": 3, "project_id": None, "tracked": 1800, "date": "2026-02-02", "user_id": 42},
                ]
            },
        )
    )
    client, _ = _client()

    entries = client.activities(7, dt.date(2026, 2, 1), dt.date(2026, 2, 2))

    assert len(entries) == 1
    assert entries[0].seconds == 5400
    assert entries[0].day == dt.date(2026, 2, 2)
    assert entries[0].project_id == 100
    assert entries[0].user_id == 42


@respx.mock
def test_activity_day_falls_back_to_the_start_timestamp_in_utc():
    respx.get(ACTIVITIES).mock(
        return_value=httpx.Response(
            200,
            json={
                "activities": [
                    {
                        "project_id": 100,
                        "tracked": 600,
                        "starts_at": "2026-02-02T23:50:00Z",
                        "user_id": 42,
                    }
                ]
            },
        )
    )
    client, _ = _client()
    entries = client.activities(7, dt.date(2026, 2, 1), dt.date(2026, 2, 2))
    assert entries[0].day == dt.date(2026, 2, 2)


@respx.mock
def test_projects_and_user_profile_are_read():
    respx.get(f"{BASE_URL}/organizations/7/projects").mock(
        return_value=httpx.Response(
            200,
            json={"projects": [{"id": 100, "name": "Platform", "status": "active", "bill_rate": 8500}]},
        )
    )
    respx.get(f"{BASE_URL}/organizations/7/users/me").mock(
        return_value=httpx.Response(200, json={"user": {"id": 42, "name": "Alex", "email": "alex@example.com"}})
    )
    client, _ = _client()

    projects = client.projects(7)
    me = client.me(7)

    assert projects[0].label == "Platform (#100)"
    assert projects[0].bill_rate == 8500
    assert me.id == 42


@respx.mock
def test_a_404_names_the_organisation_as_the_likely_cause():
    respx.get(ACTIVITIES).mock(return_value=httpx.Response(404, text="not found"))
    client, _ = _client()
    with pytest.raises(HubstaffError, match="organisation id"):
        client.activities(7, dt.date(2026, 2, 1), dt.date(2026, 2, 2))


@respx.mock
def test_the_request_never_asks_hubstaff_to_filter_by_project():
    """Filtering is done locally because the array query encoding is ambiguous."""
    respx.get(ACTIVITIES).mock(return_value=httpx.Response(200, json={"activities": []}))
    client, _ = _client()

    client.activities(7, dt.date(2026, 2, 1), dt.date(2026, 2, 2))

    params = respx.routes[0].calls[0].request.url.params
    assert "project_ids" not in params
    assert "user_ids" not in params
    assert params["page_limit"] == "500"
