"""Unit tests for the Cloud Billing Catalog API adapter (STA-66 PR 2)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ge_core.adapters.price_catalog import (
    CATALOG_SERVICES,
    CatalogPrice,
    PriceCatalog,
    PriceCatalogError,
)


@dataclass
class _Response:
    """Minimal stand-in for `requests.Response`."""

    status_code: int
    payload: Any

    @property
    def content(self) -> bytes:
        """Non-empty bytes whenever a payload is present."""
        return b"{}" if self.payload is not None else b""

    def json(self) -> Any:
        """Return the configured JSON payload."""
        return self.payload


class _FakeSession:
    """Serves canned Catalog API pages and records every request."""

    def __init__(self, pages: dict[tuple[str, str | None], _Response]) -> None:
        """Map `(url, pageToken)` to responses."""
        self._pages = pages
        self.calls: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        timeout: Any = None,
    ) -> _Response:
        """Record the GET call and return the matching canned response."""
        del timeout
        assert method == "GET", f"expected GET, got {method}"
        p = dict(params or {})
        h = dict(headers or {})
        self.calls.append((method, url, p, h))
        return self._pages[(url, p.get("pageToken"))]


async def test_default_catalog_reads_paginated_artifact_registry_prices() -> None:
    """Catalog pages retain paid rates and drop entries with no price."""
    base = "https://cloudbilling.googleapis.com/v1/services/"
    ar_url = f"{base}149C-F9EC-3994/skus"
    sku = (
        "Artifact Registry Network Inter Region Egress Intercontinental (Excl Oceania)"
    )
    gcs_sku = "GCP Storage Data Transfer between Northern America and Europe"
    pages: dict[tuple[str, str | None], _Response] = {
        (f"{base}{service_id}/skus", None): _Response(200, {"skus": []})
        for service_id in (
            "6F81-5844-456A",
            "152E-C115-5142",
            "95FF-2EF5-5EA1",
            "E505-1604-58F8",
        )
    }
    pages[(ar_url, None)] = _Response(
        200,
        {
            "skus": [
                {
                    "skuId": "87E5-9097-2DD4",
                    "description": "Artifact Registry Network Inter Region Egress "
                    "Intercontinental to/from Africa",
                    "serviceRegions": ["global"],
                }
            ],
            "nextPageToken": "next",
        },
    )
    pages[(ar_url, "next")] = _Response(
        200,
        {
            "skus": [
                {
                    "skuId": "F867-73D9-ACCD",
                    "description": sku,
                    "serviceRegions": ["global"],
                    "pricingInfo": [
                        {
                            "effectiveTime": "2026-12-14T08:00:00Z",
                            "pricingExpression": {
                                "usageUnit": "GiBy",
                                "usageUnitDescription": "gibibyte",
                                "baseUnit": "By",
                                "baseUnitConversionFactor": 1073741824,
                                "displayQuantity": 1,
                                "tieredRates": [
                                    {
                                        "startUsageAmount": 0,
                                        "unitPrice": {
                                            "currencyCode": "USD",
                                            "nanos": 80000000,
                                        },
                                    },
                                ],
                            },
                        }
                    ],
                }
            ]
        },
    )
    pages[(f"{base}95FF-2EF5-5EA1/skus", None)] = _Response(
        200,
        {
            "skus": [
                {
                    "skuId": "C7FF-4F9E-C0DB",
                    "description": gcs_sku,
                    "serviceRegions": ["global"],
                    "pricingInfo": [
                        {
                            "effectiveTime": "2026-12-14T08:00:00Z",
                            "pricingExpression": {
                                "usageUnit": "GiBy",
                                "usageUnitDescription": "gibibyte",
                                "baseUnit": "By",
                                "baseUnitConversionFactor": 1073741824,
                                "displayQuantity": 1,
                                "tieredRates": [
                                    {
                                        "startUsageAmount": 0,
                                        "unitPrice": {"currencyCode": "USD"},
                                    },
                                    {
                                        "startUsageAmount": 100,
                                        "unitPrice": {
                                            "currencyCode": "USD",
                                            "nanos": 50000000,
                                        },
                                    },
                                ],
                            },
                        }
                    ],
                }
            ]
        },
    )
    session = _FakeSession(pages)
    assert await PriceCatalog(session=session).prices() == [
        CatalogPrice(
            gcs_sku,
            "C7FF-4F9E-C0DB",
            "global",
            "gibibyte",
            Decimal("0.05"),
            date(2026, 12, 14),
        ),
        CatalogPrice(
            sku,
            "F867-73D9-ACCD",
            "global",
            "gibibyte",
            Decimal("0.08"),
            date(2026, 12, 14),
        ),
    ]


async def test_catalog_reads_networking_cloud_nat_processing_only() -> None:
    """Verified Networking row yields 0.045/GiB globally; four NAT negatives drop."""
    assert CATALOG_SERVICES["Networking"] == "E505-1604-58F8"
    fixture = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "price_catalog"
            / "networking_nat_skus.json"
        ).read_text()
    )
    url = "https://cloudbilling.googleapis.com/v1/services/E505-1604-58F8/skus"
    session = _FakeSession({(url, None): _Response(200, fixture)})
    got = await PriceCatalog(
        services={"Networking": "E505-1604-58F8"}, session=session
    ).prices()
    assert got == [
        CatalogPrice(
            "Networking Cloud Nat Data Processing",
            "015F-5732-FFF0",
            "global",
            "gibibyte",
            Decimal("0.045"),
            date(2026, 12, 14),
        )
    ]
    assert session.calls == [("GET", url, {"pageSize": 5000}, {})]


def _raw_sku(sku_id: str, description: str, region: str, nanos: int) -> dict[str, Any]:
    """One Catalog `skus[]` entry with a single USD per-gibibyte tier."""
    return {
        "skuId": sku_id,
        "description": description,
        "serviceRegions": [region],
        "pricingInfo": [
            {
                "effectiveTime": "2026-12-14T08:00:00Z",
                "pricingExpression": {
                    "usageUnitDescription": "gibibyte",
                    "displayQuantity": 1,
                    "tieredRates": [
                        {
                            "startUsageAmount": 0,
                            "unitPrice": {
                                "currencyCode": "USD",
                                "units": "0",
                                "nanos": nanos,
                            },
                        }
                    ],
                },
            }
        ],
    }


async def test_catalog_keeps_a_transfer_sku_only_under_its_kinds_service() -> None:
    """The API egress name listed by Networking at an equal price is dropped; Compute
    Engine's listing and Networking's own NAT SKU are kept."""
    americas = "Network Internet Data Transfer Out from Americas to Americas"
    base = "https://cloudbilling.googleapis.com/v1/services/"
    ce_id, net_id = CATALOG_SERVICES["Compute Engine"], CATALOG_SERVICES["Networking"]
    session = _FakeSession(
        {
            (f"{base}{ce_id}/skus", None): _Response(
                200,
                {
                    "skus": [
                        _raw_sku("F274-1692-F213", americas, "us-east1", 120_000_000)
                    ]
                },
            ),
            (f"{base}{net_id}/skus", None): _Response(
                200,
                {
                    "skus": [
                        _raw_sku("NET-AMERICAS", americas, "us-east1", 120_000_000),
                        _raw_sku(
                            "015F-5732-FFF0",
                            "Networking Cloud Nat Data Processing",
                            "us-east1",
                            45_000_000,
                        ),
                    ]
                },
            ),
        }
    )

    got = await PriceCatalog(
        services={"Compute Engine": ce_id, "Networking": net_id}, session=session
    ).prices()

    assert [(row.sku_id, row.region, row.unit_price) for row in got] == [
        ("F274-1692-F213", "us-east1", Decimal("0.12")),
        ("015F-5732-FFF0", "global", Decimal("0.045")),
    ]


async def test_catalog_expands_multi_region_skus_and_filters_unpriced() -> None:
    """Multi-region SKUs expand per region, unpriced SKUs drop, pagination continues."""
    ce_url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Compute Engine']}/skus"
    )
    cr_url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Cloud Run']}/skus"
    )
    cs_url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Cloud Storage']}/skus"
    )
    ar_url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Artifact Registry']}/skus"
    )
    net_url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Networking']}/skus"
    )
    session = _FakeSession(
        {
            (ce_url, None): _Response(
                200,
                {
                    "skus": [
                        {
                            "skuId": "A88A-5A60-E821",
                            "description": "Nvidia L4 GPU running in Americas",
                            "serviceRegions": ["us-central1", "us-east1"],
                            "pricingInfo": [
                                {
                                    "pricingExpression": {
                                        "usageUnitDescription": "hour",
                                        "displayQuantity": 1,
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "0",
                                                    "nanos": 560040239,
                                                },
                                            }
                                        ],
                                    }
                                }
                            ],
                        },
                        {
                            "skuId": "SNAP-1",
                            "description": "Storage PD Snapshot",
                            "serviceRegions": ["us-east1"],
                            "pricingInfo": [
                                {
                                    "pricingExpression": {
                                        "usageUnitDescription": "gibibyte month",
                                        "displayQuantity": 1,
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "0",
                                                    "nanos": 26000000,
                                                },
                                            }
                                        ],
                                    }
                                }
                            ],
                        },
                    ],
                    "nextPageToken": "page-2",
                },
            ),
            (ce_url, "page-2"): _Response(
                200,
                {
                    "skus": [
                        {
                            "skuId": "6AE1-525F-8B80",
                            "description": "Balanced PD Capacity",
                            "serviceRegions": ["us-east1"],
                            "pricingInfo": [
                                {
                                    "pricingExpression": {
                                        "usageUnitDescription": "gibibyte month",
                                        "displayQuantity": 1,
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "0",
                                                    "nanos": 100000000,
                                                },
                                            }
                                        ],
                                    }
                                }
                            ],
                        }
                    ]
                },
            ),
            (cr_url, None): _Response(
                200,
                {
                    "skus": [
                        {
                            "skuId": "05C9-C781-2F53",
                            "description": "Jobs CPU in us-east1",
                            "serviceRegions": ["us-east1"],
                            "pricingInfo": [
                                {
                                    "pricingExpression": {
                                        "usageUnitDescription": "second",
                                        "displayQuantity": 1,
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "0",
                                                    "nanos": 18000,
                                                },
                                            }
                                        ],
                                    }
                                }
                            ],
                        }
                    ]
                },
            ),
            (ar_url, None): _Response(200, {"skus": []}),
            (net_url, None): _Response(200, {"skus": []}),
            (cs_url, None): _Response(
                200,
                {
                    "skus": [
                        {
                            "skuId": "GCS-EGRESS-1",
                            "description": (
                                "Download Worldwide Destinations "
                                "(excluding Asia & Australia)"
                            ),
                            "serviceRegions": ["us-east1", "us-central1"],
                            "pricingInfo": [
                                {
                                    "pricingExpression": {
                                        "usageUnitDescription": "gibibyte",
                                        "displayQuantity": 1,
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "0",
                                                    "nanos": 120000000,
                                                },
                                            }
                                        ],
                                    }
                                }
                            ],
                        }
                    ]
                },
            ),
        }
    )

    catalog = PriceCatalog(quota_project="ge-proj", session=session)
    got = await catalog.prices()

    assert CATALOG_SERVICES == {
        "Compute Engine": "6F81-5844-456A",
        "Cloud Run": "152E-C115-5142",
        "Cloud Storage": "95FF-2EF5-5EA1",
        "Artifact Registry": "149C-F9EC-3994",
        "Networking": "E505-1604-58F8",
    }
    assert got == [
        CatalogPrice(
            sku="Nvidia L4 GPU running in Americas",
            sku_id="A88A-5A60-E821",
            region="us-central1",
            unit="hour",
            unit_price=Decimal("0.560040239"),
        ),
        CatalogPrice(
            sku="Nvidia L4 GPU running in Americas",
            sku_id="A88A-5A60-E821",
            region="us-east1",
            unit="hour",
            unit_price=Decimal("0.560040239"),
        ),
        CatalogPrice(
            sku="Balanced PD Capacity",
            sku_id="6AE1-525F-8B80",
            region="us-east1",
            unit="gibibyte month",
            unit_price=Decimal("0.1"),
        ),
        CatalogPrice(
            sku="Jobs CPU in us-east1",
            sku_id="05C9-C781-2F53",
            region="us-east1",
            unit="second",
            unit_price=Decimal("0.000018"),
        ),
        CatalogPrice(
            sku="Download Worldwide Destinations (excluding Asia & Australia)",
            sku_id="GCS-EGRESS-1",
            region="global",
            unit="gibibyte",
            unit_price=Decimal("0.12"),
        ),
    ]
    assert all(h == {"X-Goog-User-Project": "ge-proj"} for _, _, _, h in session.calls)


async def test_catalog_raises_on_http_error() -> None:
    """Non-200 responses raise `PriceCatalogError` with status and message."""
    url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Cloud Run']}/skus"
    )
    session = _FakeSession(
        {(url, None): _Response(429, {"error": {"message": "rate limited"}})}
    )
    catalog = PriceCatalog(
        services={"Cloud Run": CATALOG_SERVICES["Cloud Run"]}, session=session
    )
    with pytest.raises(PriceCatalogError, match="429: rate limited"):
        await catalog.prices()


async def test_catalog_skips_free_tier_and_malformed_numbers() -> None:
    """A free first tier yields the paid tier; malformed numeric fields are skipped."""
    url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Cloud Run']}/skus"
    )
    session = _FakeSession(
        {
            (url, None): _Response(
                200,
                {
                    "skus": [
                        {
                            "skuId": "TIERED-1",
                            "description": "Jobs CPU in us-east1",
                            "serviceRegions": ["us-east1"],
                            "pricingInfo": [
                                {
                                    "pricingExpression": {
                                        "usageUnitDescription": "second",
                                        "displayQuantity": 1,
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "0",
                                                    "nanos": 0,
                                                },
                                            },
                                            {
                                                "startUsageAmount": 180000,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "0",
                                                    "nanos": 18000,
                                                },
                                            },
                                        ],
                                    }
                                }
                            ],
                        },
                        {
                            "skuId": "BAD-1",
                            "description": "Jobs Memory in us-east1",
                            "serviceRegions": ["us-east1"],
                            "pricingInfo": [
                                {
                                    "pricingExpression": {
                                        "usageUnitDescription": "gibibyte second",
                                        "displayQuantity": 1,
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "not-a-number",
                                                    "nanos": 0,
                                                },
                                            }
                                        ],
                                    }
                                }
                            ],
                        },
                    ]
                },
            )
        }
    )
    catalog = PriceCatalog(
        services={"Cloud Run": CATALOG_SERVICES["Cloud Run"]}, session=session
    )
    got = await catalog.prices()
    assert got == [
        CatalogPrice(
            sku="Jobs CPU in us-east1",
            sku_id="TIERED-1",
            region="us-east1",
            unit="second",
            unit_price=Decimal("0.000018"),
        )
    ]


async def test_catalog_ignores_display_quantity_for_unit_price() -> None:
    """`displayQuantity` is display-only; `unitPrice` already prices one usageUnit."""
    url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Cloud Run']}/skus"
    )
    session = _FakeSession(
        {
            (url, None): _Response(
                200,
                {
                    "skus": [
                        {
                            "skuId": "DISP-1",
                            "description": "Jobs CPU in us-east1",
                            "serviceRegions": ["us-east1"],
                            "pricingInfo": [
                                {
                                    "pricingExpression": {
                                        "usageUnitDescription": "second",
                                        "displayQuantity": 1000,
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "0",
                                                    "nanos": 18000,
                                                },
                                            }
                                        ],
                                    }
                                }
                            ],
                        }
                    ]
                },
            )
        }
    )
    catalog = PriceCatalog(
        services={"Cloud Run": CATALOG_SERVICES["Cloud Run"]}, session=session
    )
    assert await catalog.prices() == [
        CatalogPrice(
            sku="Jobs CPU in us-east1",
            sku_id="DISP-1",
            region="us-east1",
            unit="second",
            unit_price=Decimal("0.000018"),
        )
    ]


async def test_catalog_rejects_non_usd_prices() -> None:
    """Non-USD Catalog tiers are dropped rather than stored as dollar rates."""
    url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Cloud Run']}/skus"
    )
    session = _FakeSession(
        {
            (url, None): _Response(
                200,
                {
                    "skus": [
                        {
                            "skuId": "EUR-1",
                            "description": "Jobs CPU in us-east1",
                            "serviceRegions": ["us-east1"],
                            "pricingInfo": [
                                {
                                    "pricingExpression": {
                                        "usageUnitDescription": "second",
                                        "displayQuantity": 1,
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "EUR",
                                                    "units": "0",
                                                    "nanos": 18000,
                                                },
                                            }
                                        ],
                                    }
                                }
                            ],
                        }
                    ]
                },
            )
        }
    )
    catalog = PriceCatalog(
        services={"Cloud Run": CATALOG_SERVICES["Cloud Run"]}, session=session
    )
    assert await catalog.prices() == []


async def test_catalog_picks_latest_pricing_info_and_effective_date() -> None:
    """Multiple `pricingInfo` entries select the latest `effectiveTime`."""
    from datetime import date

    url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Cloud Run']}/skus"
    )
    session = _FakeSession(
        {
            (url, None): _Response(
                200,
                {
                    "skus": [
                        {
                            "skuId": "MULTI-1",
                            "description": "Jobs CPU in us-east1",
                            "serviceRegions": ["us-east1"],
                            "pricingInfo": [
                                {
                                    # Newer entry first (01:00 UTC Dec 2 -> Dec 1).
                                    "effectiveTime": "2026-12-02T01:00:00Z",
                                    "pricingExpression": {
                                        "usageUnitDescription": "second",
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "0",
                                                    "nanos": 25000,
                                                },
                                            }
                                        ],
                                    },
                                },
                                {
                                    "effectiveTime": "2026-11-01T12:00:00Z",
                                    "pricingExpression": {
                                        "usageUnitDescription": "second",
                                        "tieredRates": [
                                            {
                                                "startUsageAmount": 0,
                                                "unitPrice": {
                                                    "currencyCode": "USD",
                                                    "units": "0",
                                                    "nanos": 10000,
                                                },
                                            }
                                        ],
                                    },
                                },
                            ],
                        }
                    ]
                },
            )
        }
    )
    catalog = PriceCatalog(
        services={"Cloud Run": CATALOG_SERVICES["Cloud Run"]}, session=session
    )
    assert await catalog.prices() == [
        CatalogPrice(
            sku="Jobs CPU in us-east1",
            sku_id="MULTI-1",
            region="us-east1",
            unit="second",
            unit_price=Decimal("0.000025"),
            effective_date=date(2026, 12, 1),
        )
    ]


async def test_catalog_handles_non_mapping_error_json() -> None:
    """Non-object JSON error bodies raise `PriceCatalogError`, not `AttributeError`."""
    url = (
        "https://cloudbilling.googleapis.com/v1/services/"
        f"{CATALOG_SERVICES['Cloud Run']}/skus"
    )
    for body in (["unexpected list"], {"error": "string error"}):
        session = _FakeSession({(url, None): _Response(503, body)})
        catalog = PriceCatalog(
            services={"Cloud Run": CATALOG_SERVICES["Cloud Run"]}, session=session
        )
        with pytest.raises(PriceCatalogError, match="Catalog API 503: no message"):
            await catalog.prices()
