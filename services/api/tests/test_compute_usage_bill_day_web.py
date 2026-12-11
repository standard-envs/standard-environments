"""The browser mirrors compute usage and charge constants from the API and the
bill day calendar."""

import re
from pathlib import Path

from ge_api.routers.charges import PAGE_SIZE as CHARGE_RUNS_PAGE_SIZE
from ge_api.routers.compute_usage import PAGE_SIZE
from ge_core.metering.usage import BILL_DAY


def test_the_browser_ends_stored_months_in_the_bill_days_zone():
    """Zero pages compute `ended` without the API, so `compute-usage-stored.ts` copies
    `BILL_DAY`'s zone, and the copy must equal it."""
    stored = (
        Path(__file__).resolve().parents[3] / "web/src/data/compute-usage-stored.ts"
    )
    zone = re.search(
        r'^export const BILL_TIME_ZONE = "([^"]+)";$', stored.read_text(), re.M
    )
    assert zone
    assert zone[1] == BILL_DAY.key


def test_the_browser_uses_the_api_attempts_page_size():
    """Zero drill-down slicing must use the same page size as REST `PAGE_SIZE`."""
    client = (
        Path(__file__).resolve().parents[3] / "web/src/data/compute-usage-client.ts"
    )
    size = re.search(
        r"^export const USAGE_ATTEMPTS_PAGE_SIZE = (\d+);$", client.read_text(), re.M
    )
    assert size
    assert int(size[1]) == PAGE_SIZE


def test_the_browser_uses_the_api_charge_runs_page_size():
    """Zero charge run pages must slice by the same size as REST `PAGE_SIZE`."""
    client = Path(__file__).resolve().parents[3] / "web/src/data/charges-client.ts"
    size = re.search(
        r"^export const CHARGE_PAGE_SIZE = (\d+);$", client.read_text(), re.M
    )
    assert size
    assert int(size[1]) == CHARGE_RUNS_PAGE_SIZE
