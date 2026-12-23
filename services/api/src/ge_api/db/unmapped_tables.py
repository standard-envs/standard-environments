"""Tables the migrations create that no class here maps, so autogenerate leaves them."""

from __future__ import annotations

from collections.abc import Mapping

#: A build that takes payments or manages shared organizations maps most of these. The
#: migrations here still create and change them, and nothing here drops one.
UNMAPPED_TABLES = frozenset(
    {
        "compute_bill_lines",
        "compute_charge_totals",
        "compute_charges",
        "compute_markups",
        "compute_prices",
        "compute_spend_alerts",
        "compute_usage_amounts",
        "compute_usage_attempt_numbers",
        "compute_usage_attempt_views",
        "compute_usage_day_asks",
        "compute_usage_markup_views",
        "compute_usage_month_asks",
        "compute_usage_month_lines",
        "compute_usage_month_views",
        "compute_usage_number_asks",
        "compute_usage_view_asks",
        "compute_usage_view_state",
        "ledger_entries",
        "organization_billing",
        "organization_invitations",
        "starter_grant",
        "stripe_checkout_sessions",
        "stripe_ledger_events",
        "stripe_usage_deliveries",
        "transfer_ledger_watermarks",
    }
)


def autogenerate_reads(
    name: str | None, type_: str, _parents: Mapping[str, str | None]
) -> bool:
    """Whether autogenerate compares this name from the database with the classes."""
    return type_ != "table" or name not in UNMAPPED_TABLES
