"""The browser ends stored compute usage months on the bill day's calendar."""

import re
from pathlib import Path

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
