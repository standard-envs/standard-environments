"""Read Google Cloud's public SKU list prices via the Cloud Billing Catalog REST API.

Uses ambient ADC (`AuthorizedSession`) with no API key and no extra client library,
matching `billing_export.py`. Service IDs verified live on 2026-12-01.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

import requests
from google.auth.exceptions import GoogleAuthError

from ge_core.metering.pricing import prices_sku

API = "https://cloudbilling.googleapis.com/v1"
SCOPES = ("https://www.googleapis.com/auth/cloud-billing.readonly",)
#: Connect and read seconds per Catalog REST page.
TIMEOUT = (10, 90)
#: Cloud Billing Catalog API's maximum page size per request.
PAGE_SIZE = 5000
#: Verified Cloud Billing Catalog service IDs for the services estimates price.
CATALOG_SERVICES: dict[str, str] = {
    "Compute Engine": "6F81-5844-456A",
    "Cloud Run": "152E-C115-5142",
}
_NANOS_PER_DOLLAR = Decimal(1_000_000_000)


@dataclass(frozen=True, slots=True)
class CatalogPrice:
    """One regional SKU list price from the Cloud Billing Catalog API."""

    sku: str
    sku_id: str
    region: str
    unit: str
    unit_price: Decimal


class PriceCatalogError(RuntimeError):
    """Cloud Billing Catalog API refused a call, named by its status and message."""


class _Session(Protocol):
    """The part of `google.auth.transport.requests.AuthorizedSession` this uses."""

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        """Send one authorized HTTP request."""
        ...


class PriceCatalog:
    """Reads Compute Engine and Cloud Run list prices from the Catalog REST API."""

    def __init__(
        self,
        *,
        services: Mapping[str, str] = CATALOG_SERVICES,
        quota_project: str | None = None,
        session: _Session | None = None,
    ) -> None:
        """Query *services* (`{name: service_id}`) using ADC or *session*."""
        self._services = dict(services)
        self._quota_project = quota_project
        self._session = session

    def _authorized(self) -> _Session:
        """The session, created from ambient ADC credentials on first use."""
        if self._session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession

            credentials, _ = google.auth.default(scopes=list(SCOPES))
            session: _Session = AuthorizedSession(credentials)
            self._session = session
            return session
        return self._session

    async def _get(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        """One GET off the event loop; returns decoded JSON or raises."""
        headers = (
            {"X-Goog-User-Project": self._quota_project}
            if self._quota_project
            else None
        )
        try:
            session = await asyncio.to_thread(self._authorized)
            response = await asyncio.to_thread(
                session.request,
                "GET",
                url,
                params=params,
                headers=headers,
                timeout=TIMEOUT,
            )
        except (requests.RequestException, GoogleAuthError) as exc:
            raise PriceCatalogError(
                f"Catalog API request failed: {type(exc).__name__}: {exc}"
            ) from exc
        try:
            payload = response.json() if response.content else {}
        except ValueError as exc:
            raise PriceCatalogError(
                f"Catalog API {response.status_code}: body is not JSON"
            ) from exc
        if response.status_code != 200:
            message = ((payload or {}).get("error") or {}).get("message")
            raise PriceCatalogError(
                f"Catalog API {response.status_code}: {message or 'no message'}"
            )
        return payload if isinstance(payload, dict) else {}

    async def prices(self) -> list[CatalogPrice]:
        """All regional prices matching `prices_sku()` across configured services."""
        found: list[CatalogPrice] = []
        for service_id in self._services.values():
            url = f"{API}/services/{service_id}/skus"
            token: str | None = None
            while True:
                params: dict[str, Any] = {"pageSize": PAGE_SIZE}
                if token:
                    params["pageToken"] = token
                page = await self._get(url, params)
                for raw in page.get("skus") or []:
                    found.extend(_parse_sku(raw))
                token = page.get("nextPageToken") or None
                if not token:
                    break
        return found


def _tier_usd(tier: Any, display_qty: Decimal) -> Decimal | None:
    """One tiered rate's USD unit price, or None when non-USD or malformed."""
    if not isinstance(tier, Mapping):
        return None
    money = tier.get("unitPrice") or {}
    if not isinstance(money, Mapping) or money.get("currencyCode") != "USD":
        return None
    try:
        units = Decimal(str(money.get("units") or "0"))
        nanos = Decimal(str(money.get("nanos") or 0))
    except InvalidOperation:
        return None
    price = (units + nanos / _NANOS_PER_DOLLAR) / display_qty
    return None if price < 0 else price


def _parse_sku(raw: Any) -> list[CatalogPrice]:
    """Expand one raw Catalog SKU into one `CatalogPrice` per `serviceRegions` entry."""
    if not isinstance(raw, Mapping):
        return []
    sku = str(raw.get("description") or "")
    sku_id = str(raw.get("skuId") or "")
    if not sku or not sku_id or not prices_sku(sku):
        return []
    pricing_info = raw.get("pricingInfo") or []
    if not isinstance(pricing_info, list) or not pricing_info:
        return []
    expr = (pricing_info[-1] or {}).get("pricingExpression") or {}
    unit = str(expr.get("usageUnitDescription") or "")
    tiers = expr.get("tieredRates") or []
    if not unit or not isinstance(tiers, list) or not tiers:
        return []
    try:
        display_qty = Decimal(str(expr.get("displayQuantity") or 1))
    except InvalidOperation:
        return []
    if display_qty <= 0:
        return []
    prices = [p for tier in tiers if (p := _tier_usd(tier, display_qty)) is not None]
    if not prices:
        return []
    # Prefer the first positive tier so a free allowance never prices a paid SKU at $0.
    unit_price = next((p for p in prices if p > 0), prices[-1])
    regions = raw.get("serviceRegions") or []
    seen: set[str] = set()
    rows: list[CatalogPrice] = []
    for region in regions:
        if isinstance(region, str) and region and region not in seen:
            seen.add(region)
            rows.append(
                CatalogPrice(
                    sku=sku,
                    sku_id=sku_id,
                    region=region,
                    unit=unit,
                    unit_price=unit_price,
                )
            )
    return rows


__all__ = [
    "API",
    "CATALOG_SERVICES",
    "CatalogPrice",
    "PAGE_SIZE",
    "PriceCatalog",
    "PriceCatalogError",
    "SCOPES",
]
