"""Read Google's detailed billing export through BigQuery's REST API (KTD8).

No BigQuery client library: `jobs.query` and `getQueryResults` over an authorized
session, as `cloud_run_jobs` calls Cloud Run. Response shapes were recorded live on
2026-10-18 (`tests/fixtures/billing_export`).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol

import requests
from google.auth.exceptions import GoogleAuthError

from ge_core.metering.usage import BILL_DAY

API = "https://bigquery.googleapis.com/bigquery/v2"
SCOPES = ("https://www.googleapis.com/auth/bigquery.readonly",)
#: Connect and read seconds per request; a slow query is polled, not waited on.
TIMEOUT = (10, 90)
#: How long one `jobs.query` call waits for the query before returning a job to poll.
QUERY_WAIT_MS = 60_000

#: Money is summed as NUMERIC: `cost` is FLOAT64, and a float sum drifts off the
#: micro-dollar (344.36599999999908 for September 2026's 344.366, probe 2026-10-18).
#: Every new export row since *since*, summed per import key. The partition filter is
#: ingestion-day based, a day wide on each side, so a row exported at midnight is kept.
QUERY = """
SELECT
  FORMAT_DATE('%Y-%m-%d', DATE(usage_start_time, '{zone}')) AS usage_date,
  invoice.month AS invoice_month,
  service.description AS service,
  sku.description AS sku,
  sku.id AS sku_id,
  location.region AS region,
  resource.name AS resource_name,
  (SELECT value FROM UNNEST(labels) WHERE key = 'batch-job-id') AS batch_job_id,
  (SELECT value FROM UNNEST(labels) WHERE key = 'ge-job-id') AS ge_job_id,
  (SELECT value FROM UNNEST(labels) WHERE key = 'ge-phase') AS ge_phase,
  usage.pricing_unit AS usage_unit,
  CAST(SUM(usage.amount_in_pricing_units) AS STRING) AS usage_amount,
  CAST(SUM(CAST(cost AS NUMERIC)) AS STRING) AS cost,
  CAST(SUM(IFNULL((SELECT SUM(CAST(c.amount AS NUMERIC)) FROM UNNEST(credits) c), 0))
    AS STRING) AS credits,
  FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%E6S+00:00', MAX(export_time)) AS exported_at
FROM `{table}`
WHERE _PARTITIONTIME >= TIMESTAMP_SUB(TIMESTAMP_TRUNC(@since, DAY), INTERVAL 1 DAY)
  AND _PARTITIONTIME <= TIMESTAMP_ADD(TIMESTAMP_TRUNC(@until, DAY), INTERVAL 1 DAY)
  AND export_time > @since
  AND export_time <= @until
GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11
"""

#: One invoice month's whole gross cost and credits, as Google totals the invoice.
INVOICE_QUERY = """
SELECT
  CAST(SUM(CAST(cost AS NUMERIC)) AS STRING) AS cost,
  CAST(SUM(IFNULL((SELECT SUM(CAST(c.amount AS NUMERIC)) FROM UNNEST(credits) c), 0))
    AS STRING) AS credits
FROM `{table}`
WHERE _PARTITIONTIME
    >= TIMESTAMP_SUB(TIMESTAMP(PARSE_DATE('%Y%m', @month)), INTERVAL 1 DAY)
  AND invoice.month = @month
"""


@dataclass(frozen=True, slots=True)
class ExportLine:
    """One import key's new rows, summed; money in micro-dollars."""

    usage_date: date
    invoice_month: str
    service: str
    sku: str
    sku_id: str
    region: str | None
    resource_name: str | None
    batch_job_id: str | None
    ge_job_id: str | None
    ge_phase: str | None
    usage_unit: str
    usage_amount: Decimal
    cost_micros: int
    credits_micros: int
    exported_at: datetime


class BillingExportError(RuntimeError):
    """BigQuery refused a call, named by its status and message."""


class _Session(Protocol):
    """The part of `google.auth.transport.requests.AuthorizedSession` this uses."""

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        """Send one authorized request."""
        ...


class BillingExport:
    """Reads one project's detailed billing export table."""

    def __init__(
        self, *, project: str, table: str, session: _Session | None = None
    ) -> None:
        """Query *table* (`project.dataset.table`), billing jobs to *project*."""
        self._project = project
        self._table = table
        self._session = session

    def _authorized(self) -> _Session:
        """The session, made from the ambient credentials on first use."""
        if self._session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession

            credentials, _ = google.auth.default(scopes=list(SCOPES))
            session: _Session = AuthorizedSession(credentials)
            self._session = session
            return session
        return self._session

    async def _call(
        self, method: str, url: str, body: Any = None, params: Any = None
    ) -> Any:
        """One request off the event loop; its decoded body, or an error."""
        try:
            # Credential discovery may call the metadata server, so it is off the loop.
            session = await asyncio.to_thread(self._authorized)
            response = await asyncio.to_thread(
                session.request,
                method,
                url,
                json=body,
                params=params,
                timeout=TIMEOUT,
            )
        except (requests.RequestException, GoogleAuthError) as exc:
            raise BillingExportError(
                f"BigQuery request failed: {type(exc).__name__}: {exc}"
            ) from exc
        try:
            payload = response.json() if response.content else {}
        except ValueError as exc:
            raise BillingExportError(
                f"BigQuery {response.status_code}: body is not JSON"
            ) from exc
        if response.status_code != 200:
            message = ((payload or {}).get("error") or {}).get("message")
            raise BillingExportError(
                f"BigQuery {response.status_code}: {message or 'no message'}"
            )
        return payload

    async def invoice_total(self, month: str) -> tuple[int, int]:
        """The invoice month's (`YYYY-MM`) gross cost and credits, in micro-dollars."""
        body = {
            "query": INVOICE_QUERY.format(table=self._table),
            "useLegacySql": False,
            "parameterMode": "NAMED",
            "queryParameters": [
                {
                    "name": "month",
                    "parameterType": {"type": "STRING"},
                    "parameterValue": {"value": month.replace("-", "")},
                }
            ],
            "timeoutMs": QUERY_WAIT_MS,
        }
        page = await self._call("POST", f"{API}/projects/{self._project}/queries", body)
        job = page.get("jobReference") or {}
        while not page.get("jobComplete"):
            page = await self._call(
                "GET",
                f"{API}/projects/{self._project}/queries/{job['jobId']}",
                params={"timeoutMs": QUERY_WAIT_MS, "location": job.get("location")},
            )
        cost, credits = _values(page["rows"][0])
        return _micros(cost), _micros(credits)

    async def pages(
        self, since: datetime, until: datetime
    ) -> AsyncIterator[list[ExportLine]]:
        """Each import key with rows exported in (*since*, *until*], page by page."""
        body = {
            "query": QUERY.format(table=self._table, zone=BILL_DAY.key),
            "useLegacySql": False,
            "parameterMode": "NAMED",
            "queryParameters": [
                _timestamp_param("since", since),
                _timestamp_param("until", until),
            ],
            "timeoutMs": QUERY_WAIT_MS,
        }
        page = await self._call("POST", f"{API}/projects/{self._project}/queries", body)
        job = page.get("jobReference") or {}
        while True:
            if page.get("jobComplete"):
                fields = [f["name"] for f in page["schema"]["fields"]]
                yield [
                    _line(dict(zip(fields, _values(row), strict=True)))
                    for row in page.get("rows") or []
                ]
                token = page.get("pageToken")
                if not token:
                    return
                params = {"pageToken": token}
            else:
                params = {"timeoutMs": QUERY_WAIT_MS}
            params["location"] = job.get("location")
            page = await self._call(
                "GET",
                f"{API}/projects/{self._project}/queries/{job['jobId']}",
                params=params,
            )


def _timestamp_param(name: str, value: datetime) -> dict[str, Any]:
    """A named TIMESTAMP query parameter."""
    return {
        "name": name,
        "parameterType": {"type": "TIMESTAMP"},
        "parameterValue": {"value": value.isoformat()},
    }


def _values(row: dict[str, Any]) -> Iterator[str | None]:
    """The cell values of one REST result row."""
    return (cell.get("v") for cell in row["f"])


def _micros(raw: str | None) -> int:
    """A dollar amount (`12.3456789`) in whole micro-dollars."""
    return int((Decimal(raw or "0") * 1_000_000).to_integral_value())


def _line(cells: dict[str, str | None]) -> ExportLine:
    """One result row as an `ExportLine`."""
    month = cells["invoice_month"] or ""
    return ExportLine(
        usage_date=date.fromisoformat(cells["usage_date"] or ""),
        invoice_month=f"{month[:4]}-{month[4:]}",
        service=cells["service"] or "",
        sku=cells["sku"] or "",
        sku_id=cells["sku_id"] or "",
        region=cells["region"],
        resource_name=cells["resource_name"],
        batch_job_id=cells["batch_job_id"],
        ge_job_id=cells["ge_job_id"],
        ge_phase=cells["ge_phase"],
        usage_unit=cells["usage_unit"] or "",
        usage_amount=Decimal(cells["usage_amount"] or "0"),
        cost_micros=_micros(cells["cost"]),
        credits_micros=_micros(cells["credits"]),
        exported_at=datetime.fromisoformat(cells["exported_at"] or ""),
    )
