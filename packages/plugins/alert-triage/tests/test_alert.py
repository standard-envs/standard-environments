"""The alert triage reads: the email's headers and text, and the links that name its issue."""

from __future__ import annotations

from alert_triage.alert import alert_for, error_group_ref

SEARCH_CONSOLE = {
    "gmail_message_id": "19a6c2f0d1e2b3a4",
    "mailbox": "recipient@example.com",
    "sender": "sc-noreply@google.com",
    "auth_result": "dmarc=pass header.from=google.com",
    "source": "search-console",
    "source_ref": None,
    "subject": "New reasons prevent pages from being indexed on site standardenvs.com",
    "received_at": "2026-11-09T14:00:00+00:00",
    "text": "Search Console has identified that some pages on your site are not being indexed.",
    "links": ["https://search.google.com/search-console/index?resource_id=sc-domain:standardenvs.com"],
}


def test_a_source_with_no_link_reference_keeps_every_link() -> None:
    """With no issue id to match, the message id names no link, so dropping by it would lose them all."""
    alert = alert_for(SEARCH_CONSOLE)
    assert SEARCH_CONSOLE["links"][0] in alert.text


def test_a_google_alert_keeps_its_error_reporting_link() -> None:
    """A Monitoring alert may link both its incident and the Error Reporting group."""
    event = {
        **SEARCH_CONSOLE,
        "source_ref": "0.oex726qkyyoz",
        "links": [
            "https://console.cloud.google.com/monitoring/alerting/alerts/0.oex726qkyyoz",
            "https://console.cloud.google.com/errors/abc123",
            "https://example.test/unrelated",
        ],
    }
    text = alert_for(event).text
    assert "errors/abc123" in text and "unrelated" not in text


def test_a_link_reference_keeps_only_the_links_naming_it() -> None:
    """Aikido's own issue link survives and its other links do not."""
    event = {
        **SEARCH_CONSOLE,
        "source_ref": "52083655",
        "links": ["https://app.aikido.dev/issues/52083655", "https://aikido.dev/blog"],
    }
    text = alert_for(event).text
    assert "issues/52083655" in text and "aikido.dev/blog" not in text


def test_the_error_group_is_read_from_the_console_link() -> None:
    """The mail's own console link, not the model, names the group the tool may read."""
    text = "Error group https://console.cloud.google.com/errors/detail/abc123?project=p fired"
    assert error_group_ref(text) == "abc123"
    assert error_group_ref("https://console.cloud.google.com/errors/abc123#fragment") == "abc123"
    assert error_group_ref("no link") is None
