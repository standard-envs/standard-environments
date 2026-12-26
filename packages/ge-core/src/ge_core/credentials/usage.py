"""Provider allowance reads: one registry row per provider and kind."""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from types import MappingProxyType
from typing import cast

import httpx

from ge_cli_core.models.provider_upstreams import provider_upstream
from ge_core.config import get_settings
from ge_core.credentials.grok_session import (
    GrokSessionInvalid,
    grok_access_token,
    grok_user_id,
)
from ge_core.credentials.live_probe import PROBE_TIMEOUT_SECONDS
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.pinned_clis import _mkdir_private

#: One Agent SDK turn. `claude-agent-sdk` 0.2.169 reports plan windows only there.
_ANTHROPIC_SDK_PROMPT = "Reply with ok."
#: Codex CLI 0.166.0 joins this path onto `chatgpt_base_url`.
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
#: grok CLI 1.0.77's billing read. The management API is a different key.
GROK_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
_GROK_CLI_AUTH = "xai-grok-cli"
#: The client version grok 1.0.77 puts on that same billing request.
_GROK_CLIENT_VERSION = "1.0.77"
_OPENROUTER_KEY_PATH = "/key"
#: Account credits; an inference key reads it (probed 2026-11-11).
_OPENROUTER_CREDITS_PATH = "/credits"
_DEEPSEEK_BALANCE_PATH = "/user/balance"
#: Admin-key routes. `/v1/dashboard/billing/credit_grants` needs a browser session.
_OPENAI_COSTS_PATH = "/organization/costs"
_OPENAI_PROJECTS_PATH = "/organization/projects"
OPENAI_NO_BALANCE = "OpenAI reports no balance to API keys."
#: Daily cost buckets; a calendar month has at most this many.
_DAYS_IN_LONGEST_MONTH = 31
#: Daily buckets per page of a spend-since read; 76 days came back on one page at 180.
_OPENAI_COST_PAGE = 180
#: OpenAI serves costs for the past year only: on 2026-11-11 a start before 2025-11-11
#: answered 400 "Usage and cost data are available for the past year".
_OPENAI_COST_HISTORY = timedelta(days=365)
_CENT = Decimal("0.01")

_SDK_WINDOW_LABELS = MappingProxyType(
    {
        "five_hour": "5h",
        "seven_day": "week",
        "seven_day_opus": "week · Opus",
        "seven_day_sonnet": "week · Sonnet",
        "seven_day_overage_included": "week · Fable",
        "overage": "overage",
    }
)
_PLAN_HIT = "This plan's limit was hit."
#: Pay-as-you-go still usable after the subscription window itself is rejected.
_OVERAGE_LEFT = MappingProxyType(
    {
        "allowed": f"{_PLAN_HIT} Pay-as-you-go is still available.",
        "allowed_warning": f"{_PLAN_HIT} Pay-as-you-go is nearly used up.",
    }
)
#: Why a rejected overage cannot cover the hit window. Other reasons stay generic.
_OVERAGE_REASON = MappingProxyType(
    {
        "out_of_credits": f"{_PLAN_HIT} Extra usage has no credit left.",
        "monthly_cap_reached": f"{_PLAN_HIT} The extra-usage cap was hit.",
    }
)


class UsageStatus(StrEnum):
    """Whether a click learned an allowance, or why it did not."""

    OK = "ok"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class UsageWindow:
    """One plan window. `used_percent` is what the provider reported consumed."""

    label: str
    used_percent: float
    remaining_percent: float
    resets_at: datetime | None


@dataclass(frozen=True, slots=True)
class UsageBalance:
    """Money still available, as a decimal string so a float cannot round it."""

    amount: str
    currency: str
    label: str


@dataclass(frozen=True, slots=True)
class KeySpend:
    """One org key's spend by its last four; None when two keys share them."""

    tail: str
    spent: UsageBalance | None


@dataclass(frozen=True, slots=True)
class UsageRead:
    """One provider's answer. No field here is a secret or a request header."""

    status: UsageStatus
    detail: str
    windows: tuple[UsageWindow, ...] = ()
    balance: UsageBalance | None = None
    spent: UsageBalance | None = None
    http_status: int | None = None
    #: An admin key's per-key spend, for the API keys assigned to it.
    key_spend: tuple[KeySpend, ...] = ()


@dataclass(frozen=True, slots=True)
class StatedBalance:
    """A balance the owner copied from the provider's billing page, and the day read."""

    amount: Decimal
    on: date


def _unsupported(detail: str) -> UsageRead:
    """A named no-read: the credential stays, and nothing is called."""
    return UsageRead(UsageStatus.UNSUPPORTED, detail)


def _unavailable(detail: str) -> UsageRead:
    """The read was attempted and did not yield an allowance."""
    return UsageRead(UsageStatus.UNAVAILABLE, detail)


#: Why a stored pair has no allowance read. A new pair is a row here, or a reader.
UNSUPPORTED_USAGE: Mapping[tuple[CredentialProvider, CredentialKind], str] = (
    MappingProxyType(
        {
            (CredentialProvider.ANTHROPIC, CredentialKind.API_KEY): (
                "Anthropic reports no balance to API keys."
            ),
            (CredentialProvider.OPENAI, CredentialKind.API_KEY): (
                f"{OPENAI_NO_BALANCE} "
                "Assign an admin key in Edit to see this key's spend."
            ),
            (CredentialProvider.XAI, CredentialKind.API_KEY): (
                "Prepaid balance needs an xAI management key and a team id, "
                "which an inference key is not."
            ),
            (CredentialProvider.HUGGINGFACE, CredentialKind.API_KEY): (
                "This key proves the Hugging Face account. It does not report credits."
            ),
            (CredentialProvider.LINEAR, CredentialKind.API_KEY): (
                "This key proves the Linear account. It does not report usage."
            ),
            (CredentialProvider.GOOGLE, CredentialKind.API_KEY): (
                "A Gemini API key has no remaining-credit read."
            ),
            (CredentialProvider.GOOGLE, CredentialKind.OAUTH_SUBSCRIPTION): (
                "Gemini subscription usage is not readable from this credential."
            ),
            (CredentialProvider.ANTIGRAVITY, CredentialKind.OAUTH_SUBSCRIPTION): (
                "Antigravity has no usage read on the stored sign-in."
            ),
        }
    )
)


def unsupported_usage(provider: CredentialProvider, kind: CredentialKind) -> UsageRead:
    """The no-read sentence for a pair, or a generic one when none was written."""
    if kind is CredentialKind.API_PROXY:
        return _unsupported(
            "Check usage cannot read proxy quotas. "
            "Use Refresh models to check the connection."
        )
    detail = UNSUPPORTED_USAGE.get(
        (provider, kind),
        f"No usage read for {provider.value} {kind.value}.",
    )
    return _unsupported(detail)


def _percent(value: object) -> tuple[float, float] | None:
    """Percent used and percent left, or None when the number is not 0–100."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    used = Decimal(str(value)) if not isinstance(value, Decimal) else value
    if not used.is_finite() or used < 0 or used > 100:
        return None
    remaining = Decimal(100) - used
    return float(used), float(remaining)


def _moment(value: object) -> datetime | None:
    """An ISO-8601 timestamp, or None when the field is absent or unreadable."""
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _fraction_percent(value: object) -> Decimal | None:
    """A 0–1 utilization as percent used, or None when it is not that fraction."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    used = value if isinstance(value, Decimal) else Decimal(str(value))
    if not used.is_finite() or used < 0 or used > 1:
        return None
    return used * 100


def _window(label: str, used: object, resets: object) -> UsageWindow | None:
    """One window, dropped when its used-percent is not a 0–100 number."""
    percents = _percent(used)
    if percents is None:
        return None
    used_percent, remaining = percents
    return UsageWindow(label, used_percent, remaining, _moment(resets))


#: A chip can show this many digits. A larger exponent or coefficient is not formatted.
_MAX_AMOUNT_EXPONENT = 12
_MIN_AMOUNT_EXPONENT = -6
_MAX_AMOUNT_DIGITS = 16
#: An entered balance must print as a chip; past this, `_money` raised from 1e26 up.
MAX_STATED_BALANCE = Decimal(10) ** (_MAX_AMOUNT_EXPONENT + 1)


def _displayable(amount: Decimal) -> Decimal | None:
    """A non-negative amount a chip can print, or None when it cannot."""
    if not amount.is_finite() or amount < 0:
        return None
    # Any exact zero prints as 0. Its scale must not decide that, or expand.
    if amount == 0:
        return Decimal(0)
    exponent = amount.adjusted()
    if exponent > _MAX_AMOUNT_EXPONENT or exponent < _MIN_AMOUNT_EXPONENT:
        return None
    if len(amount.as_tuple().digits) > _MAX_AMOUNT_DIGITS:
        return None
    return amount


def _plain_amount(value: object) -> Decimal | None:
    """A finite non-negative amount, or None when the field is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        return None
    return _displayable(amount)


#: A currency chip is a short code. A longer provider string is not copied.
_MAX_CURRENCY = 8


def _currency(value: object, *, default: str | None = "USD") -> str | None:
    """A short currency code, or None when the provider string is not one."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if not isinstance(value, str):
        return None
    code = value.strip()
    if len(code) > _MAX_CURRENCY or not code.isascii() or not code.isalnum():
        return None
    return code


def _money_balance(
    value: object, currency: object, label: str, rounding: str = ROUND_DOWN
) -> UsageBalance | None:
    """One money chip, dropped when the amount or the currency is not usable."""
    amount = _plain_amount(value)
    code = _currency(currency)
    if amount is None or code is None:
        return None
    return UsageBalance(_money(amount, rounding), code, label)


def _money(amount: Decimal, rounding: str = ROUND_DOWN) -> str:
    """To the cent, no exponent or trailing zeros; an amount left rounds down so it
    never overstates, and a spend passes `ROUND_HALF_UP`."""
    text = format(amount.quantize(_CENT, rounding=rounding), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _anthropic_detail(rejected: bool, overage: object, reason: object) -> str:
    """The plan sentence, including pay-as-you-go when that is what is left."""
    if not rejected:
        return ""
    continued = _OVERAGE_LEFT.get(overage) if isinstance(overage, str) else None
    if continued:
        return continued
    if overage == "rejected" and isinstance(reason, str):
        return _OVERAGE_REASON.get(reason, _PLAN_HIT)
    return _PLAN_HIT


def _apply_unified_windows(by_label: dict[str, UsageWindow], unified: object) -> None:
    """Fill plan chips from per-window fractions when the top-level one is absent."""
    if not isinstance(unified, Mapping):
        return
    for kind, window in unified.items():
        label = _SDK_WINDOW_LABELS.get(kind) if isinstance(kind, str) else None
        if label is None or not isinstance(window, Mapping):
            continue
        percents = _percent(_fraction_percent(window.get("utilization")))
        if percents is None:
            continue
        used, remaining = percents
        by_label[label] = UsageWindow(
            label, used, remaining, _reset_moment(window.get("resets_at"))
        )


def parse_anthropic_rate_limits(events: object) -> UsageRead:
    """Agent SDK rate-limit events. `utilization` is the fraction already used."""
    if not isinstance(events, list):
        return _unavailable("unexpected usage response")
    by_label: dict[str, UsageWindow] = {}
    latest_status: dict[str, object] = {}
    latest_overage: object = None
    latest_overage_reason: object = None
    latest_overage_reset: object = None
    for event in events:
        if not isinstance(event, Mapping):
            continue
        overage = event.get("overage_status")
        if isinstance(overage, str):
            latest_overage = overage
            latest_overage_reason = event.get("overage_disabled_reason")
        if event.get("overage_resets_at") is not None:
            latest_overage_reset = event.get("overage_resets_at")
        kind = event.get("rate_limit_type")
        label = _SDK_WINDOW_LABELS.get(kind) if isinstance(kind, str) else None
        if label is None:
            continue
        latest_status[label] = event.get("status")
        percents = _percent(_fraction_percent(event.get("utilization")))
        if percents is None:
            # A later status with no fraction withdraws the earlier percent.
            by_label.pop(label, None)
        else:
            used, remaining = percents
            by_label[label] = UsageWindow(
                label, used, remaining, _reset_moment(event.get("resets_at"))
            )
        _apply_unified_windows(by_label, event.get("unified_windows"))
    overage_window = by_label.get("overage")
    if overage_window is not None and overage_window.resets_at is None:
        reset = _reset_moment(latest_overage_reset)
        if reset is not None:
            by_label["overage"] = UsageWindow(
                overage_window.label,
                overage_window.used_percent,
                overage_window.remaining_percent,
                reset,
            )
    windows = list(by_label.values())
    rejected = any(status == "rejected" for status in latest_status.values())
    detail = _anthropic_detail(rejected, latest_overage, latest_overage_reason)
    if windows:
        return UsageRead(UsageStatus.OK, detail, tuple(windows))
    if rejected:
        return UsageRead(UsageStatus.OK, detail)
    return UsageRead(UsageStatus.OK, "This plan did not report a usage window.")


def parse_openrouter_key(body: object) -> UsageRead:
    """The inference key's spend, and the budget that blocks a call first."""
    if not isinstance(body, Mapping) or not isinstance(body.get("data"), Mapping):
        return _unavailable("unexpected usage response")
    data = body["data"]
    spent = _money_balance(data.get("usage"), "USD", "spent", ROUND_HALF_UP)
    detail, remaining = "", None
    if isinstance(data.get("effective_budget"), Mapping):
        detail, remaining = _effective_budget(data["effective_budget"])
        if not detail and remaining is None and data.get("limit") is None:
            return _unavailable("unexpected usage response")
    if remaining is None and not detail and data.get("limit") is not None:
        remaining = _money_balance(
            data.get("limit_remaining"), "USD", "limit remaining"
        )
        if remaining is None:
            return _unavailable("unexpected usage response")
    elif remaining is None and not detail:
        if spent is None:
            return UsageRead(UsageStatus.OK, "No spending cap on this key.")
        detail = "No spending cap on this key."
    if spent is None and remaining is None and not detail:
        return _unavailable("unexpected usage response")
    return UsageRead(UsageStatus.OK, detail, balance=remaining, spent=spent)


def _effective_budget(budget: object) -> tuple[str, UsageBalance | None]:
    """The budget that blocks first. Zero or less left is a hit, not an open key."""
    if not isinstance(budget, Mapping):
        return "", None
    raw = budget.get("remaining_usd")
    if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal, str)):
        return "", None
    try:
        amount = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except InvalidOperation:
        return "", None
    if not amount.is_finite():
        return "", None
    if amount <= 0:
        return "This budget was hit.", UsageBalance("0", "USD", "budget left")
    shown = _displayable(amount)
    if shown is None:
        return "", None
    return "", UsageBalance(_money(shown), "USD", "budget left")


def parse_openrouter_credits(body: object) -> UsageRead:
    """Account credits bought minus used: the balance every key on it draws from."""
    if not isinstance(body, Mapping) or not isinstance(body.get("data"), Mapping):
        return _unavailable("unexpected usage response")
    bought = _finite_amount(body["data"].get("total_credits"))
    used = _finite_amount(body["data"].get("total_usage"))
    if bought is None or used is None:
        return _unavailable("unexpected usage response")
    left = max(bought - used, Decimal(0)).quantize(_CENT, rounding=ROUND_DOWN)
    return UsageRead(
        UsageStatus.OK, "", balance=UsageBalance(_money(left), "USD", "credits left")
    )


def _finite_amount(value: object) -> Decimal | None:
    """A finite non-negative number at full precision, or None when it is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def _key_cap_note(cap: UsageBalance | None) -> str:
    """A sentence naming the OpenRouter key's own cap, or the budget that blocks it
    first, shown with the account credits."""
    if cap is None:
        return ""
    what = "This key's budget" if cap.label == "budget left" else "This key's cap"
    if cap.amount == "0":
        return f"{what} was hit."
    return f"{what} has {cap.amount} {cap.currency} left."


def parse_openai_costs(body: object) -> dict[str | None, Decimal] | None:
    """USD spend per `api_key_id` over the buckets; keyless spend is under None."""
    if not isinstance(body, Mapping) or not isinstance(body.get("data"), list):
        return None
    # Review: no second page is followed. A month is at most 31 daily buckets against
    # `limit=31`, and the live 11-day read was 11 buckets with `has_more` false.
    if body.get("has_more") is True:
        return None
    return _cost_totals(body)


def _cost_totals(body: object) -> dict[str | None, Decimal] | None:
    """USD spend per `api_key_id` over one page of costs buckets."""
    if not isinstance(body, Mapping) or not isinstance(body.get("data"), list):
        return None
    totals: dict[str | None, Decimal] = {}
    for bucket in body["data"]:
        results = bucket.get("results") if isinstance(bucket, Mapping) else None
        if not isinstance(results, list):
            return None
        for result in results:
            amount = result.get("amount") if isinstance(result, Mapping) else None
            if not isinstance(amount, Mapping):
                return None
            value = _finite_amount(amount.get("value"))
            currency = amount.get("currency")
            if value is None or not isinstance(currency, str):
                return None
            if currency.lower() != "usd":
                return None
            key = result.get("api_key_id")
            name = key if isinstance(key, str) and key else None
            totals[name] = totals.get(name, Decimal(0)) + value
    return totals


def _key_tail(item: Mapping[str, object]) -> tuple[str, str] | None:
    """A project key's id and the last four characters of its `redacted_value`."""
    key_id, redacted = item.get("id"), item.get("redacted_value")
    if not isinstance(key_id, str) or not isinstance(redacted, str):
        return None
    tail = redacted[-4:]
    return (key_id, tail) if len(tail) == 4 and "*" not in tail else None


def _month_spend(amount: Decimal) -> UsageBalance:
    """Spend since the first of this month (UTC), to the cent."""
    cents = amount.quantize(_CENT, rounding=ROUND_HALF_UP)
    return UsageBalance(_money(cents), "USD", "spent this month")


def openai_admin_read(
    totals: Mapping[str | None, Decimal], tails: Mapping[str, str]
) -> UsageRead:
    """The org's month spend, and each key's own spend found by its last four."""
    by_tail: dict[str, list[str]] = {}
    for key_id, tail in tails.items():
        by_tail.setdefault(tail, []).append(key_id)
    key_spend = tuple(
        KeySpend(
            tail,
            _month_spend(totals.get(ids[0], Decimal(0))) if len(ids) == 1 else None,
        )
        for tail, ids in sorted(by_tail.items())
    )
    return UsageRead(
        UsageStatus.OK,
        "OpenAI reports spend, not a balance.",
        spent=_month_spend(sum(totals.values(), Decimal(0))),
        key_spend=key_spend,
    )


def _day(day: date) -> str:
    """A calendar day as a row prints it, e.g. Nov 11."""
    return f"{day:%b} {day.day}"


def stated_balance_read(
    read: UsageRead, stated: StatedBalance, spent: Decimal
) -> UsageRead:
    """The read with an estimated balance: the stated amount less the spend since the
    day after it was read, never below zero."""
    left = max(stated.amount - spent, Decimal(0))
    since = stated.on + timedelta(days=1)
    sentence = (
        f"Estimate: {_money(stated.amount)} USD entered for {_day(stated.on)}, less "
        f"{_money(spent, ROUND_HALF_UP)} USD spent since {_day(since)}."
    )
    if spent >= stated.amount:
        sentence += (
            " That balance is used up. If you topped up, enter the new one in Edit."
        )
    return replace(
        read,
        detail=f"{read.detail} {sentence}".strip(),
        balance=UsageBalance(_money(left), "USD", "estimated left"),
    )


def assigned_key_read(
    tail: str | None, admin_label: str, admin: UsageRead | None
) -> UsageRead:
    """An API key's spend read through its assigned admin key; None means revoked."""
    if admin is None:
        return _unsupported(f"Its admin key {admin_label} was revoked.")
    if admin.status is not UsageStatus.OK:
        return _unavailable(f"Admin key {admin_label}: {admin.detail}")
    found = [item for item in admin.key_spend if tail and item.tail == tail]
    if not found:
        # Review: archived projects are not listed (none to probe their `api_keys` with,
        # 2026-11-11), so this names what was searched rather than the whole org.
        return _unsupported(
            f"This key is not in an active project under admin key {admin_label}."
        )
    if found[0].spent is None:
        return _unsupported(
            f"Two keys under admin key {admin_label} end in {tail}, "
            "so their spend cannot be told apart."
        )
    return UsageRead(
        UsageStatus.OK,
        f"Via admin key {admin_label}. The provider reports spend, not a balance.",
        spent=found[0].spent,
    )


def parse_cheaperinference_balance(body: object) -> UsageRead:
    """Wallet money that can still fund a call. `available_usd` is that number."""
    if not isinstance(body, Mapping):
        return _unavailable("unexpected usage response")
    available = _money_balance(
        body.get("available_usd"), body.get("currency"), "available"
    )
    if available is None:
        return _unavailable("unexpected usage response")
    return UsageRead(UsageStatus.OK, "", balance=available)


def parse_cheaperinference_spend(body: object) -> UsageRead:
    """Settled spend. With no dates the API returns the preceding 30 days."""
    if not isinstance(body, Mapping):
        return _unavailable("unexpected usage response")
    spent = _money_balance(
        body.get("spend_usd"), body.get("currency"), "spent 30d", ROUND_HALF_UP
    )
    if spent is None:
        return _unavailable("unexpected usage response")
    return UsageRead(UsageStatus.OK, "", spent=spent)


def parse_deepseek_balance(body: object) -> UsageRead:
    """DeepSeek's balance document: the first currency's total still on the key."""
    if not isinstance(body, Mapping):
        return _unavailable("unexpected usage response")
    infos = body.get("balance_infos")
    if not isinstance(infos, list) or not infos or not isinstance(infos[0], Mapping):
        return _unavailable("unexpected usage response")
    info = infos[0]
    code = _currency(info.get("currency"), default=None)
    total = info.get("total_balance")
    if code is None or not isinstance(total, str):
        return _unavailable("unexpected usage response")
    try:
        amount = Decimal(total)
    except InvalidOperation:
        return _unavailable("unexpected usage response")
    shown = _displayable(amount)
    if shown is None:
        return _unavailable("unexpected usage response")
    detail = (
        ""
        if body.get("is_available") is True
        else ("This balance cannot fund new calls.")
    )
    return UsageRead(
        UsageStatus.OK,
        detail,
        balance=UsageBalance(_money(shown), code, "balance"),
    )


def _unix_moment(value: object) -> datetime | None:
    """A unix time in seconds or milliseconds, or None when it is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    seconds = value / 1000 if value > 10_000_000_000 else value
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _reset_moment(value: object) -> datetime | None:
    """An ISO-8601 string or a unix timestamp, or None when neither parses."""
    if isinstance(value, str):
        return _moment(value)
    return _unix_moment(value)


def _duration_label(seconds: object) -> str | None:
    """The chip label for a Codex window, from its length in seconds."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    if seconds <= 0:
        return None
    if abs(seconds - 5 * 3600) <= 60:
        return "5h"
    days = seconds / 86400
    if abs(days - 7) <= (1 / 24):
        return "week"
    if seconds < 3600:
        return f"{max(1, round(seconds / 60))}m"
    if seconds >= 86400:
        return f"{round(days)}d"
    return f"{max(1, round(seconds / 3600))}h"


def _codex_window(snapshot: object) -> UsageWindow | None:
    """One Codex rate-limit window. Its percent field is already used."""
    if not isinstance(snapshot, Mapping):
        return None
    label = _duration_label(snapshot.get("limit_window_seconds"))
    percents = _percent(snapshot.get("used_percent"))
    if label is None or percents is None:
        return None
    used, remaining = percents
    return UsageWindow(label, used, remaining, _reset_moment(snapshot.get("reset_at")))


def _codex_credits(value: object) -> UsageBalance | None:
    """A finite credit balance, omitted when the plan has none or no cap."""
    if not isinstance(value, Mapping) or value.get("has_credits") is not True:
        return None
    if value.get("unlimited") is True:
        return None
    amount = value.get("balance")
    if isinstance(amount, bool) or not isinstance(amount, (int, float, Decimal, str)):
        return None
    try:
        parsed = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    except InvalidOperation:
        return None
    shown = _displayable(parsed)
    if shown is None:
        return None
    return UsageBalance(_money(shown), "credits", "credits left")


#: A plan has a handful of named limits. More than this is not a usage document.
_MAX_NAMED_LIMITS = 32
#: A limit name is a short chip label. A longer one is not copied into the response.
_MAX_LIMIT_NAME = 64


def parse_codex_usage(body: object) -> UsageRead:
    """Codex `/wham/usage`. Windows are percent used, and the chips are left."""
    if not isinstance(body, Mapping):
        return _unavailable("unexpected usage response")
    extras = body.get("additional_rate_limits")
    names_too_long = isinstance(extras, list) and any(
        _limit_name_too_long(item) for item in extras
    )
    if isinstance(extras, list) and (len(extras) > _MAX_NAMED_LIMITS or names_too_long):
        return _unavailable("The provider did not answer.")
    windows: list[UsageWindow] = []
    rate = body.get("rate_limit")
    if isinstance(rate, Mapping):
        for key in ("primary_window", "secondary_window"):
            window = _codex_window(rate.get(key))
            if window is not None:
                windows.append(window)
    extras = body.get("additional_rate_limits")
    if isinstance(extras, list):
        for item in extras:
            windows.extend(_named_codex_windows(item))
    balance = _codex_credits(body.get("credits"))
    spend = body.get("spend_control")
    reached = isinstance(spend, Mapping) and spend.get("reached") is True
    if reached:
        detail = "This workspace spend limit was hit."
    elif _codex_blocked(body, rate):
        detail = "This plan's limit was hit."
    else:
        detail = ""
    if not windows and balance is None and not detail:
        if isinstance(rate, Mapping):
            return UsageRead(UsageStatus.OK, "This plan did not report a usage window.")
        return _unavailable("unexpected usage response")
    return UsageRead(UsageStatus.OK, detail, tuple(windows), balance)


def _rate_blocked(rate: object) -> bool:
    """Whether this Codex rate object says its own limit was hit."""
    return isinstance(rate, Mapping) and (
        rate.get("allowed") is False or rate.get("limit_reached") is True
    )


def _codex_blocked(body: Mapping[object, object], rate: object) -> bool:
    """Whether Codex says the account cannot spend, apart from the percentages."""
    if _rate_blocked(rate):
        return True
    extras = body.get("additional_rate_limits")
    if isinstance(extras, list) and any(
        _rate_blocked(item.get("rate_limit"))
        for item in extras
        if isinstance(item, Mapping)
    ):
        return True
    return _reached_type(body.get("rate_limit_reached_type"))


def _reached_type(value: object) -> bool:
    """Whether Codex named the limit that was hit, as a string or `{type}`."""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, Mapping):
        kind = value.get("type")
        return isinstance(kind, str) and bool(kind.strip())
    return False


def _limit_name_too_long(item: object) -> bool:
    """Whether one named limit's label would be copied into the response at size."""
    if not isinstance(item, Mapping):
        return False
    name = item.get("limit_name")
    return isinstance(name, str) and len(name) > _MAX_LIMIT_NAME


def _named_codex_windows(item: object) -> tuple[UsageWindow, ...]:
    """An extra Codex limit's primary and secondary windows, named as the CLI does."""
    if not isinstance(item, Mapping):
        return ()
    name = item.get("limit_name")
    nested = item.get("rate_limit")
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name) > _MAX_LIMIT_NAME
        or not isinstance(nested, Mapping)
    ):
        return ()
    label = name.strip()
    windows: list[UsageWindow] = []
    for key in ("primary_window", "secondary_window"):
        window = _codex_window(nested.get(key))
        if window is not None:
            windows.append(
                UsageWindow(
                    f"{window.label} · {label}",
                    window.used_percent,
                    window.remaining_percent,
                    window.resets_at,
                )
            )
    return tuple(windows)


def _legacy_grok_window(config: Mapping[object, object]) -> UsageWindow | None:
    """A month window from the deprecated cent fields, when the percent is absent."""
    limit = _amount_val(config.get("monthlyLimit"))
    used = _amount_val(config.get("used"))
    if limit is None or used is None or limit <= 0:
        return None
    used_percent = min(Decimal(100), used / limit * Decimal(100))
    end = config.get("billingPeriodEnd")
    return UsageWindow(
        "month",
        float(used_percent),
        float(Decimal(100) - used_percent),
        _moment(end) if isinstance(end, str) else None,
    )


def _grok_label(period: object) -> str:
    """`week` or `month`, from the billing period type the CLI shows."""
    kind = period.get("type") if isinstance(period, Mapping) else None
    text = kind.upper() if isinstance(kind, str) else ""
    return "month" if "MONTH" in text else "week"


def _amount_val(value: object) -> Decimal | None:
    """A `{val: n}` amount. An empty Cent object is zero."""
    if isinstance(value, Mapping) and "val" not in value:
        return Decimal(0) if not value else None
    raw = value.get("val") if isinstance(value, Mapping) else value
    if isinstance(raw, bool) or raw is None:
        return None
    if not isinstance(raw, (int, float, Decimal, str)):
        return None
    try:
        amount = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except InvalidOperation:
        return None
    return _displayable(amount)


def _usd_cents(value: object) -> Decimal | None:
    """A Cent `val` as dollars. The billing API counts that field in cents."""
    cents = _amount_val(value)
    if cents is None:
        return None
    return _displayable(cents / Decimal(100))


def _grok_balance(
    body: Mapping[object, object], config: Mapping[object, object]
) -> UsageBalance | None:
    """Pay-as-you-go room when that pool is on, else a positive prepaid balance."""
    cap = _usd_cents(config.get("onDemandCap"))
    used = _usd_cents(config.get("onDemandUsed"))
    enabled = body.get("on_demand_enabled")
    # The credits endpoint omits the flag the CLI reads from settings.
    pool = enabled is True or (
        enabled is not False and cap is not None and used is not None and cap > 0
    )
    if pool and cap is not None and used is not None and cap > 0:
        left = max(cap - used, Decimal(0))
        return UsageBalance(_money(left), "USD", "pay-as-you-go left")
    prepaid = _usd_cents(config.get("prepaidBalance"))
    if prepaid is not None and prepaid > 0:
        return UsageBalance(_money(prepaid), "USD", "prepaid left")
    return None


def parse_grok_billing(body: object) -> UsageRead:
    """grok's credits config. `creditUsagePercent` is used, and the chip is left."""
    if not isinstance(body, Mapping):
        return _unavailable("unexpected usage response")
    wrapped = body.get("config")
    config = wrapped if isinstance(wrapped, Mapping) else body
    has_percent = "creditUsagePercent" in config
    has_money = any(
        key in config for key in ("onDemandCap", "onDemandUsed", "prepaidBalance")
    )
    has_legacy = "monthlyLimit" in config and "used" in config
    if not has_percent and not has_money and not has_legacy:
        return _unavailable("unexpected usage response")
    period = config.get("currentPeriod")
    end = period.get("end") if isinstance(period, Mapping) else None
    if not isinstance(end, str):
        end = config.get("billingPeriodEnd")
    window = (
        _window(_grok_label(period), config.get("creditUsagePercent"), end)
        if has_percent
        else _legacy_grok_window(config)
    )
    balance = _grok_balance(body, config)
    if window is None and balance is None:
        if config.get("creditUsagePercent") is None:
            return UsageRead(UsageStatus.OK, "This plan did not report a usage window.")
        return _unavailable("unexpected usage response")
    windows = (window,) if window is not None else ()
    return UsageRead(UsageStatus.OK, "", windows, balance)


UsageParser = Callable[[object], UsageRead]


def _upstream(provider: CredentialProvider, path: str) -> str:
    """A usage path on the provider's own catalog base, not a second host copy."""
    row = provider_upstream(provider)
    if row is None:
        raise RuntimeError(f"{provider.value} has no upstream row")
    return f"{row.api_base.rstrip('/')}{path}"


def _token(secret: str) -> str:
    """The credential with pasted line breaks removed. They are not part of it."""
    return "".join(secret.split())


#: A usage document is a small JSON object. Anything larger is not decoded.
_MAX_USAGE_BODY_BYTES = 1_048_576


def _profile_scope_refused(raw: bytes) -> bool:
    """True when Anthropic refused because the sign-in lacks `user:profile`."""
    try:
        body = json.loads(raw)
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, Mapping) else None
    if not isinstance(error, Mapping):
        return False
    details = error.get("details")
    scopes = details.get("required_scopes") if isinstance(details, Mapping) else None
    return isinstance(scopes, list) and "user:profile" in scopes


def _usage_stream(response: httpx.Response) -> AsyncIterator[bytes]:
    """Raw bytes. A loaded body is already decoded; a live gzip chunk is not."""
    if hasattr(response, "_content"):
        return response.aiter_bytes()
    raw = getattr(response, "aiter_raw", None)
    if callable(raw):
        return cast(AsyncIterator[bytes], raw())
    return response.aiter_bytes()


async def _capped_body(response: httpx.Response) -> bytes | None:
    """The body, or None when it is compressed or past the usage cap."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding and encoding != "identity":
        return None
    declared = response.headers.get("content-length")
    if (
        declared is not None
        and declared.isdecimal()
        and int(declared) > _MAX_USAGE_BODY_BYTES
    ):
        return None
    body = bytearray()
    async for chunk in _usage_stream(response):
        if len(body) + len(chunk) > _MAX_USAGE_BODY_BYTES:
            return None
        body.extend(chunk)
    return bytes(body)


async def _get_json(
    http: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    parse: UsageParser,
    params: Mapping[str, str | int] | None = None,
) -> UsageRead:
    """GET one allowance document, capped, and do not log its body."""
    body = await _fetch_json(http, url, headers, params)
    return body if isinstance(body, UsageRead) else parse(body)


async def _fetch_json(
    http: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    params: Mapping[str, str | int] | None = None,
) -> object:
    """One decoded JSON body, or the `UsageRead` that says why there is none."""
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            async with http.stream(
                "GET",
                url,
                params=params,
                headers={**headers, "Accept-Encoding": "identity"},
                timeout=PROBE_TIMEOUT_SECONDS,
            ) as response:
                raw = await _capped_body(response)
                status = response.status_code
    except TimeoutError:
        return _unavailable("The provider did not answer.")
    except httpx.HTTPError:
        return _unavailable("The provider did not answer.")
    if raw is None:
        return _unavailable("The provider did not answer.")
    if status == 403 and _profile_scope_refused(raw):
        return _unavailable(
            "This sign-in is missing the profile scope. Connect it again."
        )
    if status in (401, 403):
        return replace(
            _unavailable("The provider rejected this credential."),
            http_status=status,
        )
    if not 200 <= status < 300:
        return _unavailable(f"The provider answered {status}.")
    try:
        return json.loads(raw)
    except ValueError:
        return _unavailable("unexpected usage response")


class _AnthropicSdkRejected(Exception):
    """The stored sign-in was refused. Callers keep its text off the row."""


class _AnthropicSdkUnavailable(Exception):
    """The Agent SDK turn failed for a reason other than the sign-in."""


def _sdk_auth_failure(error: object) -> bool:
    """Whether the SDK named an authentication refusal."""
    return getattr(error, "api_error_status", None) in (401, 403)


def _anthropic_sdk_env(token: str, directory: str) -> dict[str, str]:
    """This stored sign-in only. An inherited API key would replace it."""
    return {
        "CLAUDE_CODE_OAUTH_TOKEN": token,
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_AUTH_TOKEN": "",
        "ANTHROPIC_BASE_URL": "",
        "CLAUDE_CODE_USE_BEDROCK": "",
        "CLAUDE_CODE_USE_VERTEX": "",
        "CLAUDE_CODE_USE_FOUNDRY": "",
        "CLAUDE_CONFIG_DIR": directory,
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "CLAUDECODE": "",
    }


#: One turn reports a handful of windows. More events than this is not a plan.
_MAX_SDK_EVENTS = 32
#: A rate-limit field is a short token or timestamp. A longer string is not kept.
_MAX_SDK_FIELD = 64


def _sdk_field(value: object) -> object:
    """A rate-limit field, with an oversized string dropped before it is stored."""
    if isinstance(value, str) and len(value) > _MAX_SDK_FIELD:
        return None
    return value


def _unified_windows(raw: object) -> dict[str, Mapping[str, object]]:
    """Known plan windows carried when the top-level fraction is omitted."""
    if not isinstance(raw, Mapping):
        return {}
    windows = raw.get("unifiedWindows")
    if not isinstance(windows, Mapping):
        return {}
    found: dict[str, Mapping[str, object]] = {}
    for kind in _SDK_WINDOW_LABELS:
        window = windows.get(kind)
        if not isinstance(window, Mapping):
            continue
        found[kind] = {
            "utilization": _sdk_field(window.get("utilization")),
            "resets_at": _sdk_field(window.get("resetsAt")),
        }
    return found


def _rate_limit_event(message: object) -> Mapping[str, object] | None:
    """One Agent SDK rate-limit event, or None for any other message."""
    info = getattr(message, "rate_limit_info", None)
    if info is None:
        return None
    return {
        "status": _sdk_field(getattr(info, "status", None)),
        "rate_limit_type": _sdk_field(getattr(info, "rate_limit_type", None)),
        "utilization": _sdk_field(getattr(info, "utilization", None)),
        "resets_at": _sdk_field(getattr(info, "resets_at", None)),
        "overage_status": _sdk_field(getattr(info, "overage_status", None)),
        "overage_resets_at": _sdk_field(getattr(info, "overage_resets_at", None)),
        "overage_disabled_reason": _sdk_field(
            getattr(info, "overage_disabled_reason", None)
        ),
        "unified_windows": _unified_windows(getattr(info, "raw", None)),
    }


async def _sdk_query(
    prompt: str, env: Mapping[str, str], cwd: str
) -> AsyncGenerator[object, None]:
    """One Agent SDK turn. No tools, and no login except the given env."""
    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.client import InternalClient

    options = ClaudeAgentOptions(
        tools=[],
        max_turns=1,
        setting_sources=[],
        strict_mcp_config=True,
        cwd=cwd,
        env=dict(env),
        system_prompt=prompt,
    )
    # query() does not close its inner generator (SDK 0.2.169). This one does,
    # and that close is what stops the CLI when the turn ends early.
    turn = cast(
        AsyncGenerator[object, None],
        InternalClient().process_query(prompt=prompt, options=options),
    )
    try:
        async for message in turn:
            yield message
    finally:
        await turn.aclose()


async def _anthropic_sdk_events(token: str) -> list[Mapping[str, object]]:
    """Rate-limit events from one Agent SDK turn for this stored sign-in."""
    events: list[Mapping[str, object]] = []
    refused = False
    root = get_settings().cli_home_root.resolve()
    _mkdir_private(root)
    with tempfile.TemporaryDirectory(prefix="ge-claude-usage-", dir=root) as directory:
        turn = _sdk_query(
            _ANTHROPIC_SDK_PROMPT, _anthropic_sdk_env(token, directory), directory
        )
        try:
            async for message in turn:
                event = _rate_limit_event(message)
                if event is not None:
                    events.append(event)
                    if len(events) >= _MAX_SDK_EVENTS:
                        break
                elif _sdk_auth_failure(message):
                    refused = True
        except Exception as exc:
            if _sdk_auth_failure(exc):
                raise _AnthropicSdkRejected from None
            # A plan whose limit was hit sends a `rejected` event, then ends with a 429.
            # Review: that event is the provider saying the window is spent, so the read
            # stands whatever error ends the turn after it.
            if not any(event.get("status") == "rejected" for event in events):
                raise _AnthropicSdkUnavailable from None
        finally:
            await turn.aclose()
    if refused and not events:
        raise _AnthropicSdkRejected
    return events


async def _anthropic_oauth(secret: str, http: httpx.AsyncClient) -> UsageRead:
    """Plan windows for this stored sign-in, from one Agent SDK turn."""
    del http
    token = _token(secret)
    if not token:
        return _unavailable("The stored sign-in could not be read.")
    try:
        events = await asyncio.wait_for(
            _anthropic_sdk_events(token), PROBE_TIMEOUT_SECONDS
        )
    except TimeoutError:
        return _unavailable("The provider did not answer.")
    except _AnthropicSdkUnavailable:
        return _unavailable("The provider did not answer.")
    except _AnthropicSdkRejected:
        return _unavailable("The provider rejected this credential.")
    return parse_anthropic_rate_limits(events)


def _bearer(provider: CredentialProvider, path: str, parse: UsageParser) -> UsageReader:
    """A bearer-key read on that provider's upstream base."""

    async def read(secret: str, http: httpx.AsyncClient) -> UsageRead:
        """Read this provider's usage URL with the stored bearer."""
        return await _get_json(
            http,
            _upstream(provider, path),
            {"Authorization": f"Bearer {_token(secret)}"},
            parse,
        )

    return read


UsageReader = Callable[[str, httpx.AsyncClient], Awaitable[UsageRead]]


def _codex_material(secret: str) -> tuple[str, str] | None:
    """The access token and ChatGPT account id a Codex auth.json carries."""
    try:
        parsed = json.loads(secret)
    except ValueError:
        return None
    tokens = parsed.get("tokens") if isinstance(parsed, dict) else None
    if not isinstance(tokens, dict):
        return None
    access = tokens.get("access_token")
    account = tokens.get("account_id")
    if not isinstance(access, str) or not access:
        return None
    if not isinstance(account, str) or not account:
        return None
    return access, account


async def _openai_oauth(secret: str, http: httpx.AsyncClient) -> UsageRead:
    """Codex plan windows. The auth.json stays on the server."""
    material = _codex_material(secret)
    if material is None:
        return _unavailable("The stored sign-in could not be read.")
    access, account = material
    return await _get_json(
        http,
        CODEX_USAGE_URL,
        {
            "Authorization": f"Bearer {_token(access)}",
            "ChatGPT-Account-Id": account,
        },
        parse_codex_usage,
    )


def _scope_note(read: UsageRead, scope: str) -> str:
    """A 403 from a scoped route, named as the scope the key is missing."""
    if (
        read.http_status == 403
        and read.detail == "The provider rejected this credential."
    ):
        return f"This key is missing the {scope} scope."
    return read.detail


async def _cheaperinference(secret: str, http: httpx.AsyncClient) -> UsageRead:
    """Wallet left and 30-day spend, read at the same time."""
    token = _token(secret)
    if not token:
        return _unavailable("The stored credential could not be read.")
    headers = {"Authorization": f"Bearer {token}"}
    left, spent_read = await asyncio.gather(
        _get_json(
            http,
            _upstream(CredentialProvider.CHEAPERINFERENCE, "/account/balance"),
            headers,
            parse_cheaperinference_balance,
        ),
        _get_json(
            http,
            _upstream(CredentialProvider.CHEAPERINFERENCE, "/usage/daily"),
            headers,
            parse_cheaperinference_spend,
        ),
    )
    notes: list[str] = []
    if left.balance is None and left.detail:
        notes.append(_scope_note(left, "account:read"))
    if spent_read.spent is None and spent_read.detail:
        notes.append(_scope_note(spent_read, "usage:read"))
    if left.balance is None and spent_read.spent is None:
        return UsageRead(
            left.status,
            notes[0] if notes else left.detail,
        )
    return UsageRead(
        UsageStatus.OK,
        " ".join(notes),
        balance=left.balance,
        spent=spent_read.spent,
    )


async def _xai_oauth(secret: str, http: httpx.AsyncClient) -> UsageRead:
    """The grok plan pool. The session bearer stays in the header."""
    try:
        token = grok_access_token(secret)
        user_id = grok_user_id(secret)
    except GrokSessionInvalid:
        return _unavailable("The stored sign-in could not be read.")
    headers = {
        "Authorization": f"Bearer {_token(token)}",
        "X-XAI-Token-Auth": _GROK_CLI_AUTH,
        "x-grok-client-version": _GROK_CLIENT_VERSION,
    }
    if user_id:
        headers["x-userid"] = user_id
    return await _get_json(http, GROK_BILLING_URL, headers, parse_grok_billing)


async def _openrouter(secret: str, http: httpx.AsyncClient) -> UsageRead:
    """Account credits left and this key's spend; `/key` alone if `/credits` fails."""
    headers = {"Authorization": f"Bearer {_token(secret)}"}
    key_read, credits_read = await asyncio.gather(
        _get_json(
            http,
            _upstream(CredentialProvider.OPENROUTER, _OPENROUTER_KEY_PATH),
            headers,
            parse_openrouter_key,
        ),
        _get_json(
            http,
            _upstream(CredentialProvider.OPENROUTER, _OPENROUTER_CREDITS_PATH),
            headers,
            parse_openrouter_credits,
        ),
    )
    if credits_read.balance is None:
        return key_read
    if key_read.status is not UsageStatus.OK:
        return credits_read
    return UsageRead(
        UsageStatus.OK,
        _key_cap_note(key_read.balance),
        balance=credits_read.balance,
        spent=key_read.spent,
    )


#: OpenAI's admin lists return at most this many items a page.
_OPENAI_PAGE = 100


async def _openai_pages(
    http: httpx.AsyncClient, url: str, headers: dict[str, str]
) -> list[Mapping[str, object]] | UsageRead:
    """Every item of an OpenAI admin list, following `last_id` while `has_more`."""
    items: list[Mapping[str, object]] = []
    after: str | None = None
    while True:
        params: dict[str, str | int] = {"limit": _OPENAI_PAGE}
        if after is not None:
            params["after"] = after
        body = await _fetch_json(http, url, headers, params)
        if isinstance(body, UsageRead):
            return body
        if not isinstance(body, Mapping) or not isinstance(body.get("data"), list):
            return _unavailable("unexpected usage response")
        items.extend(item for item in body["data"] if isinstance(item, Mapping))
        if body.get("has_more") is not True:
            return items
        last = body.get("last_id")
        if not isinstance(last, str) or not last or last == after:
            return _unavailable("unexpected usage response")
        after = last


async def _openai_key_tails(
    http: httpx.AsyncClient, headers: dict[str, str]
) -> dict[str, str] | UsageRead:
    """Each project key's id and last four characters, across the org's projects."""
    projects_url = _upstream(CredentialProvider.OPENAI, _OPENAI_PROJECTS_PATH)
    projects = await _openai_pages(http, projects_url, headers)
    if isinstance(projects, UsageRead):
        return projects
    tails: dict[str, str] = {}
    # Review: projects are read one after another on purpose. The org had one project
    # on 2026-11-11 and no click has been measured slow; widen this with a measurement.
    for project in projects:
        project_id = project.get("id")
        if not isinstance(project_id, str) or not project_id:
            return _unavailable("unexpected usage response")
        keys = await _openai_pages(
            http, f"{projects_url}/{project_id}/api_keys", headers
        )
        if isinstance(keys, UsageRead):
            return keys
        tails.update(pair for key in keys if (pair := _key_tail(key)) is not None)
    return tails


async def _openai_admin(secret: str, http: httpx.AsyncClient) -> UsageRead:
    """Month spend for the org and for each project key, read with its admin key."""
    headers = {"Authorization": f"Bearer {_token(secret)}"}
    start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    body = await _fetch_json(
        http,
        _upstream(CredentialProvider.OPENAI, _OPENAI_COSTS_PATH),
        headers,
        {
            "start_time": int(start.timestamp()),
            "limit": _DAYS_IN_LONGEST_MONTH,
            "group_by": "api_key_id",
        },
    )
    if isinstance(body, UsageRead):
        return body
    totals = parse_openai_costs(body)
    if totals is None:
        return _unavailable("unexpected usage response")
    tails = await _openai_key_tails(http, headers)
    if isinstance(tails, UsageRead):
        return tails
    return openai_admin_read(totals, tails)


async def _openai_spend_since(
    secret: str, http: httpx.AsyncClient, since: date
) -> Decimal | UsageRead:
    """The org's USD spend from the start of `since` (UTC) to now, over every page."""
    earliest = datetime.now(UTC).date() - _OPENAI_COST_HISTORY
    if since < earliest:
        return _unavailable(
            "OpenAI keeps costs for the past year only, so enter a balance read since "
            f"{earliest:%b} {earliest.day}, {earliest.year} in Edit."
        )
    headers = {"Authorization": f"Bearer {_token(secret)}"}
    url = _upstream(CredentialProvider.OPENAI, _OPENAI_COSTS_PATH)
    start = int(datetime(since.year, since.month, since.day, tzinfo=UTC).timestamp())
    total = Decimal(0)
    page: str | None = None
    followed: set[str] = set()
    while True:
        params: dict[str, str | int] = {"start_time": start, "limit": _OPENAI_COST_PAGE}
        if page is not None:
            params["page"] = page
        body = await _fetch_json(http, url, headers, params)
        if isinstance(body, UsageRead):
            return body
        totals = _cost_totals(body)
        if totals is None or not isinstance(body, Mapping):
            return _unavailable("unexpected usage response")
        total += sum(totals.values(), Decimal(0))
        if body.get("has_more") is not True:
            return total
        cursor = body.get("next_page")
        # Review: no page cap. OpenAI refuses a start more than a year back (above), so
        # at 180 days a page a read is at most three pages, each bounded (10 s, 1 MiB);
        # a cursor already followed stops a provider that loops.
        if not isinstance(cursor, str) or not cursor or cursor in followed:
            return _unavailable("unexpected usage response")
        followed.add(cursor)
        page = cursor


def _readers() -> dict[tuple[CredentialProvider, CredentialKind], UsageReader]:
    """The shipped readers. The next provider is a row, not a branch at the call."""
    return {
        (CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY): _openai_admin,
        (CredentialProvider.ANTHROPIC, CredentialKind.OAUTH_SUBSCRIPTION): (
            _anthropic_oauth
        ),
        (CredentialProvider.OPENAI, CredentialKind.OAUTH_SUBSCRIPTION): _openai_oauth,
        (CredentialProvider.XAI, CredentialKind.OAUTH_SUBSCRIPTION): _xai_oauth,
        (CredentialProvider.OPENROUTER, CredentialKind.API_KEY): _openrouter,
        (CredentialProvider.DEEPSEEK, CredentialKind.API_KEY): _bearer(
            CredentialProvider.DEEPSEEK, _DEEPSEEK_BALANCE_PATH, parse_deepseek_balance
        ),
        (CredentialProvider.CHEAPERINFERENCE, CredentialKind.API_KEY): (
            _cheaperinference
        ),
    }


USAGE_READERS: Mapping[tuple[CredentialProvider, CredentialKind], UsageReader] = (
    MappingProxyType(_readers())
)

#: Providers with an admin-key usage reader; Settings offers admin keys only for these.
ADMIN_KEY_PROVIDERS: frozenset[CredentialProvider] = frozenset(
    provider for provider, kind in USAGE_READERS if kind is CredentialKind.ADMIN_KEY
)

#: Spend since a day, for a credential that can carry a balance its owner entered.
SpendSinceReader = Callable[
    [str, httpx.AsyncClient, date], Awaitable[Decimal | UsageRead]
]

SPEND_SINCE_READERS: Mapping[
    tuple[CredentialProvider, CredentialKind], SpendSinceReader
] = MappingProxyType(
    {(CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY): _openai_spend_since}
)


async def read_usage(
    provider: CredentialProvider,
    kind: CredentialKind,
    secret: str,
    *,
    http: httpx.AsyncClient,
    stated: StatedBalance | None = None,
) -> UsageRead:
    """This credential's allowance, or the named reason it cannot be read. A stated
    balance adds an estimate where the credential can read its spend since a day."""
    reader = USAGE_READERS.get((provider, kind))
    if reader is None:
        return unsupported_usage(provider, kind)
    read = await reader(secret, http)
    since_reader = SPEND_SINCE_READERS.get((provider, kind))
    # Review: the spend read follows an OK read, so a refused key is not called twice;
    # when it alone fails, the row keeps its month spend and says the estimate failed.
    if stated is None or since_reader is None or read.status is not UsageStatus.OK:
        return read
    today = datetime.now(UTC).date()
    # The form sends the owner's local date, which east of UTC is a day ahead, so one
    # day past UTC today is accepted; a later day is a mistyped date, not a balance.
    if stated.on > today + timedelta(days=1):
        return replace(
            read,
            detail=f"{read.detail} The estimate failed: {_day(stated.on)} has not come "
            "yet, so enter the day you read the balance in Edit.".strip(),
        )
    since = stated.on + timedelta(days=1)
    spent = Decimal(0) if since > today else await since_reader(secret, http, since)
    if isinstance(spent, UsageRead):
        return replace(
            read, detail=f"{read.detail} The estimate failed: {spent.detail}".strip()
        )
    return stated_balance_read(read, stated, spent)
