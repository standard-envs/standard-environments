"""Read public GCP SKU list prices from the Cloud Billing Catalog REST API using ADC;
covers Compute Engine, Cloud Run, Cloud Storage, Artifact Registry, and Networking."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from ge_core.adapters.google_rest import AuthorizedHttpSession, AuthorizedJsonClient
from ge_core.metering.pricing import price_region_for, prices_sku
from ge_core.metering.usage import BILL_DAY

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
    "Cloud Storage": "95FF-2EF5-5EA1",
    "Artifact Registry": "149C-F9EC-3994",
    "Networking": "E505-1604-58F8",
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
    effective_date: date | None = None


class PriceCatalogError(RuntimeError):
    """Cloud Billing Catalog API refused a call, named by its status and message."""


class PriceCatalog(AuthorizedJsonClient):
    """Reads list prices for configured services from Catalog REST."""

    def __init__(
        self,
        *,
        services: Mapping[str, str] = CATALOG_SERVICES,
        quota_project: str | None = None,
        session: AuthorizedHttpSession | None = None,
        accept_sku: Callable[[str], bool] = prices_sku,
    ) -> None:
        """Query *services* (`{name: service_id}`) using ADC or *session*, keeping
        SKUs *accept_sku* matches; stored rows also pass the worker's `prices_sku`."""
        super().__init__(
            scopes=SCOPES,
            error_type=PriceCatalogError,
            service_label="Catalog API",
            timeout=TIMEOUT,
            session=session,
        )
        self._services = dict(services)
        self._quota_project = quota_project
        self._accept_sku = accept_sku

    async def _get(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        """One GET off the event loop; returns decoded JSON or raises."""
        headers = (
            {"X-Goog-User-Project": self._quota_project}
            if self._quota_project
            else None
        )
        payload = await self.request_json("GET", url, params=params, headers=headers)
        return payload if isinstance(payload, dict) else {}

    async def prices(self) -> list[CatalogPrice]:
        """Regional prices accepted by the SKU predicate across configured services."""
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
                    found.extend(_parse_sku(raw, self._accept_sku))
                token = page.get("nextPageToken") or None
                if not token:
                    break
        return found


def _tier_usd(tier: Any) -> Decimal | None:
    """One tiered rate's USD price per usage unit, or None when non-USD or malformed."""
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
    price = units + nanos / _NANOS_PER_DOLLAR
    return None if price < 0 else price


def _effective_at(entry: Any) -> datetime | None:
    """Parse one `pricingInfo` entry's ISO `effectiveTime`, or None when absent."""
    if not isinstance(entry, Mapping):
        return None
    raw = entry.get("effectiveTime")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _select_pricing_info(
    entries: list[Any],
) -> tuple[Mapping[str, Any], date | None] | None:
    """Pick the newest `pricingInfo` by `effectiveTime` (later index on ties)."""
    valid = [
        (idx, entry) for idx, entry in enumerate(entries) if isinstance(entry, Mapping)
    ]
    if not valid:
        return None
    dated = [
        (ts, idx, entry)
        for idx, entry in valid
        if (ts := _effective_at(entry)) is not None
    ]
    if dated:
        ts, _, chosen = max(dated, key=lambda item: (item[0], item[1]))
        return chosen, ts.astimezone(BILL_DAY).date()
    return valid[-1][1], None


def _parse_sku(raw: Any, accept_sku: Callable[[str], bool]) -> list[CatalogPrice]:
    """Expand one raw Catalog SKU into one `CatalogPrice` per `serviceRegions` entry."""
    if not isinstance(raw, Mapping):
        return []
    sku = str(raw.get("description") or "")
    sku_id = str(raw.get("skuId") or "")
    if not sku or not sku_id or not accept_sku(sku):
        return []
    pricing_info = raw.get("pricingInfo") or []
    if not isinstance(pricing_info, list) or not pricing_info:
        return []
    selected = _select_pricing_info(pricing_info)
    if selected is None:
        return []
    chosen, effective_date = selected
    expr = chosen.get("pricingExpression") or {}
    unit = str(expr.get("usageUnitDescription") or "")
    tiers = expr.get("tieredRates") or []
    if not unit or not isinstance(tiers, list) or not tiers:
        return []
    prices = [p for tier in tiers if (p := _tier_usd(tier)) is not None]
    if not prices:
        return []
    # Prefer the first positive tier so a free allowance never prices a paid SKU at $0.
    unit_price = next((p for p in prices if p > 0), prices[-1])
    regions = raw.get("serviceRegions") or []
    seen: set[str] = set()
    rows: list[CatalogPrice] = []
    for raw_region in regions:
        if not isinstance(raw_region, str) or not raw_region:
            continue
        region = price_region_for(sku, raw_region) or raw_region
        if region not in seen:
            seen.add(region)
            rows.append(
                CatalogPrice(
                    sku=sku,
                    sku_id=sku_id,
                    region=region,
                    unit=unit,
                    unit_price=unit_price,
                    effective_date=effective_date,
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
