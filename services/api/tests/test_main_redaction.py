"""The relay plugin secret rides in a URL path; no log line may keep it."""

from __future__ import annotations

import logging

from ge_api.main import RedactRelayPluginPath


def _record(msg: str, args: object) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, msg, args, None
    )


def test_the_plugin_secret_is_redacted_from_tuple_dict_and_message_forms() -> None:
    redact = RedactRelayPluginPath()
    as_tuple = _record(
        '%s "%s %s" %s', ("1.2.3.4", "POST", "/relay/plugin/s3cret", 200)
    )
    as_dict = _record(
        "%(method)s %(path)s", ({"method": "POST", "path": "/relay/plugin/s3cret?x=1"},)
    )
    in_message = _record("rejected POST /relay/plugin/s3cret from 1.2.3.4", ())
    for record in (as_tuple, as_dict, in_message):
        assert redact.filter(record)
        rendered = record.getMessage()
        assert "s3cret" not in rendered and "/relay/plugin/[redacted]" in rendered


def test_install_attaches_one_filter_per_logger() -> None:
    RedactRelayPluginPath.install("ge_api.test-redaction", "ge_api.test-redaction")
    RedactRelayPluginPath.install("ge_api.test-redaction")
    filters = logging.getLogger("ge_api.test-redaction").filters
    assert sum(isinstance(f, RedactRelayPluginPath) for f in filters) == 1
