"""The billing export reader against BigQuery bodies recorded live on 2026-10-18."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ge_core.adapters.billing_export import TIMEOUT, BillingExport

RECORDED = Path(__file__).parent / "fixtures" / "billing_export"
TABLE = "general-envs-poc-20260824.billing_export.gcp_billing_export_resource_v1_x"


class _Response:
    """A recorded response as `AuthorizedSession` returns it."""

    def __init__(self, name: str) -> None:
        """The response recorded under *name*."""
        recorded = json.loads((RECORDED / f"{name}.json").read_text())
        self.status_code = recorded["status"]
        self._body = recorded["body"]
        self.content = json.dumps(self._body).encode()

    def json(self) -> Any:
        """The recorded body."""
        return self._body


class _Session:
    """Answers each call with the next recorded response and keeps what was sent."""

    def __init__(self, *names: str) -> None:
        """Answer with the responses recorded under *names*, in order."""
        self.responses = [_Response(name) for name in names]
        self.calls: list[tuple[str, str, Any, Any, Any]] = []

    def request(self, method: str, url: str, **kw: Any) -> _Response:
        """Record the call; return the next recorded response."""
        self.calls.append(
            (method, url, kw.get("json"), kw.get("params"), kw.get("timeout"))
        )
        return self.responses.pop(0)


async def test_lines_reads_every_page_of_the_query() -> None:
    """The first page and the job's next page are read; money lands in micro-dollars."""
    session = _Session("query-first-page", "query-last-page")
    export = BillingExport(
        project="general-envs-poc-20260824", table=TABLE, session=session
    )
    since = datetime(2026, 10, 15, tzinfo=UTC)

    until = datetime(2026, 10, 15, 6, tzinfo=UTC)
    lines = [line async for page in export.pages(since, until) for line in page]

    assert len(lines) == 80
    first = lines[0]
    assert (first.usage_date, first.invoice_month, first.service) == (
        date(2026, 10, 14),
        "2026-10",
        "Compute Engine",
    )
    assert first.batch_job_id == "ge-c50ca9ba-6026-41cb-9d33-11a235d6316e-agent-r1"
    assert (first.ge_job_id, first.ge_phase) == (
        "c50ca9ba-6026-41cb-9d33-11a235d6316e",
        "agent",
    )
    assert first.usage_amount == Decimal("0.394594992")
    assert first.exported_at.tzinfo is not None
    method, url, body, _, timeout = session.calls[0]
    assert (method, url) == (
        "POST",
        "https://bigquery.googleapis.com/bigquery/v2/projects/"
        "general-envs-poc-20260824/queries",
    )
    assert TABLE in body["query"] and "_PARTITIONTIME" in body["query"]
    assert body["queryParameters"][0]["parameterValue"]["value"] == since.isoformat()
    _, page_url, _, params, _ = session.calls[1]
    assert page_url.endswith("/queries/job_oZHrUq9PZh7LHklU1-7_HYEpI59w")
    assert params["location"] == "US" and params["pageToken"]
    assert timeout == TIMEOUT


async def test_cost_and_credits_are_whole_micro_dollars() -> None:
    """Fractional-cent cost survives import: a line keeps its micro-dollars exactly."""
    session = _Session("query-first-page", "query-last-page")
    export = BillingExport(project="p", table=TABLE, session=session)
    window = datetime(2026, 10, 15, tzinfo=UTC), datetime(2026, 10, 15, 6, tzinfo=UTC)
    lines = [line async for page in export.pages(*window) for line in page]
    recorded = json.loads((RECORDED / "query-first-page.json").read_text())["body"]
    fields = [f["name"] for f in recorded["schema"]["fields"]]
    costs = [
        Decimal(dict(zip(fields, [c["v"] for c in row["f"]], strict=True))["cost"])
        for row in recorded["rows"]
    ]
    assert sum(line.cost_micros for line in lines[:40]) == int(sum(costs) * 1_000_000)


def test_the_window_query_bounds_its_partitions_on_both_sides() -> None:
    """Unbounded above, a window scanned every later partition (3.36 MB, 2026-10-18)."""
    from ge_core.adapters.billing_export import QUERY

    assert "_PARTITIONTIME >= TIMESTAMP_SUB(TIMESTAMP_TRUNC(@since, DAY)" in QUERY
    assert (
        "_PARTITIONTIME <= TIMESTAMP_ADD(TIMESTAMP_TRUNC(@until, DAY), INTERVAL 1 DAY)"
        in QUERY
    )


def test_window_money_is_summed_as_numeric() -> None:
    """PR 1049 review: `cost` is FLOAT64, so each value is cast before the sum."""
    from ge_core.adapters.billing_export import QUERY

    assert "SUM(CAST(cost AS NUMERIC))" in QUERY
    assert "SUM(CAST(c.amount AS NUMERIC))" in QUERY


async def test_credentials_are_found_off_the_event_loop() -> None:
    """PR 1049 review: `google.auth.default()` may call the metadata server, so the
    first authorized session is built in the worker thread, not on the loop."""
    import threading

    loop_thread = threading.current_thread()
    seen: list[threading.Thread] = []
    session = _Session("query-first-page", "query-last-page")
    export = BillingExport(project="p", table=TABLE)

    def authorized() -> _Session:
        """Note the thread that discovers credentials."""
        seen.append(threading.current_thread())
        return session

    export._authorized = authorized  # type: ignore[method-assign]
    window = datetime(2026, 10, 15, tzinfo=UTC), datetime(2026, 10, 15, 6, tzinfo=UTC)
    _ = [line async for page in export.pages(*window) for line in page]

    assert seen and all(thread is not loop_thread for thread in seen)


async def test_a_timeout_reaches_callers_as_an_export_error() -> None:
    """PR 1053 review: a BigQuery timeout is the likeliest outage, and it surfaces as
    `BillingExportError` like a refused call, so the close answers 502 for it too."""
    import pytest
    import requests

    from ge_core.adapters.billing_export import BillingExportError

    class _TimingOut:
        """A session whose every request times out."""

        def request(self, method: str, url: str, **kw: Any) -> Any:
            """Time out."""
            raise requests.Timeout("read timed out")

    export = BillingExport(project="p", table=TABLE, session=_TimingOut())
    with pytest.raises(BillingExportError, match="Timeout"):
        await export.invoice_total("2026-09")


async def test_a_malformed_body_reaches_callers_as_an_export_error() -> None:
    """PR 1053 review: a body that is not JSON is an unreadable invoice, so it surfaces
    as `BillingExportError` and the close answers 502 for it too."""
    import pytest

    from ge_core.adapters.billing_export import BillingExportError

    class _Garbled:
        """A 200 whose body does not decode."""

        status_code = 200
        content = b"<html>gateway</html>"

        def json(self) -> Any:
            """Fail to decode, as `requests` does."""
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

    class _Session:
        """Answers every request with the garbled body."""

        def request(self, method: str, url: str, **kw: Any) -> Any:
            """The garbled response."""
            return _Garbled()

    export = BillingExport(project="p", table=TABLE, session=_Session())
    with pytest.raises(BillingExportError, match="not JSON"):
        await export.invoice_total("2026-09")
