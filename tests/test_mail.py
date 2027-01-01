"""Mail delivery.

The SMTP test runs a real SMTP server in-process and reads back what actually
arrived, so the MIME structure and attachment integrity are verified rather than
assumed. Graph and Gmail are checked against their documented wire formats.
"""

from __future__ import annotations

import base64
import email
import json
from email.message import Message as MimeMessage

import httpx
import pytest
import respx

from invoicer.mail import Attachment, Message, build_mime
from invoicer.mail.base import MailAuthError, MailError
from invoicer.mail.gmail import SEND_PATH as GMAIL_SEND_PATH
from invoicer.mail.gmail import GmailCredentials, GmailMailer
from invoicer.mail.graph import SEND_PATH as GRAPH_SEND_PATH
from invoicer.mail.graph import GraphCredentials, GraphMailer
from invoicer.mail.oauth import MICROSOFT, OAuthClient, challenge_for
from invoicer.mail.smtp import SmtpConfig, SmtpMailer

PDF = b"%PDF-1.4\n%fake invoice bytes\n%%EOF\n"


def sample_message(**overrides) -> Message:
    values = {
        "to": ["ap@northwind.example"],
        "cc": ["finance@northwind.example"],
        "subject": "Invoice INV-2026-0007",
        "html": "<p>Please find attached invoice INV-2026-0007.</p>",
        "text": "Please find attached invoice INV-2026-0007.",
        "attachments": [Attachment(filename="INV-2026-0007.pdf", content=PDF)],
        "from_name": "Alex Morgan",
    }
    values.update(overrides)
    return Message(**values)


# --- MIME construction ---------------------------------------------------------


def test_mime_has_alternative_body_and_attachment():
    wire = build_mime(sample_message(), default_from="alex@example.com")

    assert wire["From"] == "Alex Morgan <alex@example.com>"
    assert wire["To"] == "ap@northwind.example"
    assert wire["Cc"] == "finance@northwind.example"
    assert wire.is_multipart()

    types = [part.get_content_type() for part in wire.walk()]
    assert "text/plain" in types
    assert "text/html" in types

    payloads = [p.get_payload(decode=True) for p in wire.walk() if p.get_content_type() == "application/pdf"]
    assert payloads == [PDF], "attachment bytes must survive encoding exactly"


def test_mime_includes_message_id_and_date_so_providers_do_not_add_them():
    wire = build_mime(sample_message(), default_from="alex@example.com")
    assert wire["Message-ID"] and wire["Message-ID"].startswith("<")
    assert wire["Date"]


def test_mime_uses_the_default_from_when_none_is_given():
    wire = build_mime(sample_message(), default_from="fallback@example.com")
    assert "fallback@example.com" in wire["From"]


def test_mime_without_a_sender_is_an_error():
    with pytest.raises(MailError, match="no sender address"):
        build_mime(sample_message(), default_from="")


# --- SMTP, against a real server -----------------------------------------------


def _mailer_for(port: int) -> SmtpMailer:
    return SmtpMailer(
        SmtpConfig(
            host="127.0.0.1",
            port=port,
            from_email="alex@example.com",
            from_name="Alex Morgan",
            use_starttls=False,
        )
    )


def test_smtp_delivers_the_invoice_with_its_attachment(smtp_server):
    port, sink = smtp_server

    _mailer_for(port).send(sample_message())

    assert len(sink.envelopes) == 1
    envelope = sink.envelopes[0]
    assert envelope.mail_from == "alex@example.com"
    assert sorted(envelope.rcpt_tos) == ["ap@northwind.example", "finance@northwind.example"]

    received: MimeMessage = email.message_from_bytes(envelope.content)
    assert received["Subject"] == "Invoice INV-2026-0007"

    attachments = [
        part for part in received.walk() if part.get_content_type() == "application/pdf"
    ]
    assert len(attachments) == 1
    assert attachments[0].get_filename() == "INV-2026-0007.pdf"
    assert attachments[0].get_payload(decode=True) == PDF


def test_smtp_keeps_blind_recipients_out_of_the_headers(smtp_server):
    port, sink = smtp_server

    _mailer_for(port).send(sample_message(bcc=["audit@example.com"]))

    envelope = sink.envelopes[0]
    assert "audit@example.com" in envelope.rcpt_tos, "Bcc must still receive the mail"
    received = email.message_from_bytes(envelope.content)
    assert received["Bcc"] is None, "Bcc must not be visible to other recipients"


def test_smtp_reports_an_unreachable_host_clearly(unused_port):
    mailer = SmtpMailer(
        SmtpConfig(
            host="127.0.0.1",
            port=unused_port,
            from_email="alex@example.com",
            use_starttls=False,
        )
    )
    with pytest.raises(MailError, match="could not reach|delivery failed"):
        mailer.send(sample_message())


def test_smtp_without_a_host_explains_itself():
    with pytest.raises(MailError, match="host is not configured"):
        SmtpMailer(SmtpConfig(host="")).send(sample_message())


# --- Microsoft Graph -----------------------------------------------------------


def graph_mailer() -> GraphMailer:
    return GraphMailer(
        GraphCredentials(
            client_id="client-id",
            refresh_token="refresh-1",
            account_email="alex@example.com",
        )
    )


def _token_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={"access_token": "access-1", "refresh_token": "refresh-2", "expires_in": 3600},
    )


@respx.mock
def test_graph_sends_a_file_attachment_and_labels_recipients():
    token = respx.post(MICROSOFT.token_endpoint).mock(return_value=_token_response())
    send = respx.post(f"https://graph.microsoft.com/v1.0{GRAPH_SEND_PATH}").mock(
        return_value=httpx.Response(202, headers={"request-id": "req-123"})
    )

    message_id = graph_mailer().send(sample_message())

    assert token.called
    body = json.loads(send.calls[0].request.content)
    assert body["saveToSentItems"] is True

    payload = body["message"]
    assert payload["subject"] == "Invoice INV-2026-0007"
    assert payload["body"]["contentType"] == "HTML"
    assert payload["toRecipients"] == [{"emailAddress": {"address": "ap@northwind.example"}}]
    assert payload["ccRecipients"] == [{"emailAddress": {"address": "finance@northwind.example"}}]

    attachment = payload["attachments"][0]
    assert attachment["@odata.type"] == "#microsoft.graph.fileAttachment"
    assert attachment["name"] == "INV-2026-0007.pdf"
    assert attachment["contentType"] == "application/pdf"
    assert base64.b64decode(attachment["contentBytes"]) == PDF
    assert message_id == "req-123"


@respx.mock
def test_graph_reuses_its_access_token_across_sends():
    token = respx.post(MICROSOFT.token_endpoint).mock(return_value=_token_response())
    respx.post(f"https://graph.microsoft.com/v1.0{GRAPH_SEND_PATH}").mock(
        return_value=httpx.Response(202)
    )
    mailer = graph_mailer()

    mailer.send(sample_message())
    mailer.send(sample_message())

    assert token.call_count == 1, "a valid token must not be re-fetched per send"


@respx.mock
def test_graph_surfaces_a_denied_consent_actionably():
    respx.post(MICROSOFT.token_endpoint).mock(return_value=_token_response())
    respx.post(f"https://graph.microsoft.com/v1.0{GRAPH_SEND_PATH}").mock(
        return_value=httpx.Response(
            403,
            json={"error": {"code": "ErrorAccessDenied", "message": "Access is denied."}},
        )
    )
    with pytest.raises(MailError, match="denied sending"):
        graph_mailer().send(sample_message())


@respx.mock
def test_graph_refuses_an_oversized_attachment_before_sending():
    respx.post(MICROSOFT.token_endpoint).mock(return_value=_token_response())
    route = respx.post(f"https://graph.microsoft.com/v1.0{GRAPH_SEND_PATH}")
    huge = sample_message(attachments=[Attachment("big.pdf", b"x" * (4 * 1024 * 1024))])

    with pytest.raises(MailError, match="Graph's limit"):
        graph_mailer().send(huge)
    assert not route.called


@respx.mock
def test_graph_learns_the_mailbox_address_from_the_profile():
    respx.post(MICROSOFT.token_endpoint).mock(return_value=_token_response())
    respx.get("https://graph.microsoft.com/v1.0/me").mock(
        return_value=httpx.Response(200, json={"mail": "alex@example.com"})
    )
    assert graph_mailer().verify() == "alex@example.com"


# --- Gmail ---------------------------------------------------------------------


def gmail_mailer() -> GmailMailer:
    return GmailMailer(
        GmailCredentials(
            client_id="client-id",
            refresh_token="refresh-1",
            account_email="alex@example.com",
        )
    )


@respx.mock
def test_gmail_sends_base64url_encoded_mime_with_the_pdf():
    respx.post("https://oauth2.googleapis.com/token").mock(return_value=_token_response())
    send = respx.post(f"https://gmail.googleapis.com/gmail/v1{GMAIL_SEND_PATH}").mock(
        return_value=httpx.Response(200, json={"id": "msg-1"})
    )

    message_id = gmail_mailer().send(sample_message())

    body = json.loads(send.calls[0].request.content)
    raw = base64.urlsafe_b64decode(body["raw"])
    parsed: MimeMessage = email.message_from_bytes(raw)

    assert parsed["Subject"] == "Invoice INV-2026-0007"
    attachments = [p for p in parsed.walk() if p.get_content_type() == "application/pdf"]
    assert attachments[0].get_payload(decode=True) == PDF
    assert message_id == "msg-1"


@respx.mock
def test_gmail_explains_a_seven_day_token_expiry():
    respx.post("https://oauth2.googleapis.com/token").mock(
        return_value=httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "Token has been expired"}
        )
    )
    with pytest.raises(MailAuthError, match="expired or been revoked"):
        gmail_mailer().send(sample_message())


# --- OAuth ---------------------------------------------------------------------


def test_authorize_url_carries_pkce_state_and_scopes():
    client = OAuthClient(
        MICROSOFT,
        client_id="client-id",
        redirect_uri="http://127.0.0.1:8765/oauth/callback",
    )
    url = client.authorize_url(state="state-1", verifier="verifier-1")

    assert url.startswith(MICROSOFT.authorize_endpoint)
    assert "code_challenge_method=S256" in url
    assert "state=state-1" in url
    assert "offline_access" in url
    assert "redirect_uri" in url
    # The verifier itself must never travel in the authorize request.
    assert "verifier-1" not in url


def test_pkce_challenge_is_deterministic_and_unpadded():
    challenge = challenge_for("verifier-1")
    assert challenge == challenge_for("verifier-1")
    assert challenge != challenge_for("verifier-2")
    assert "=" not in challenge


def test_missing_client_id_is_reported_as_a_configuration_problem():
    with pytest.raises(MailError, match="register an application"):
        OAuthClient(MICROSOFT, client_id="", redirect_uri="http://127.0.0.1:1/cb")


@respx.mock
def test_invalid_grant_on_refresh_tells_the_user_to_reconnect():
    respx.post(MICROSOFT.token_endpoint).mock(
        return_value=httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "AADSTS70000: expired"},
        )
    )
    client = OAuthClient(
        MICROSOFT, client_id="client-id", redirect_uri="http://127.0.0.1:1/cb"
    )
    with pytest.raises(MailAuthError, match="reconnect the account"):
        client.refresh("stale-refresh-token")


def test_refreshing_without_a_token_says_so():
    client = OAuthClient(
        MICROSOFT, client_id="client-id", redirect_uri="http://127.0.0.1:1/cb"
    )
    with pytest.raises(MailAuthError, match="no stored refresh token"):
        client.refresh("")
