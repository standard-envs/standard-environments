"""Allowance readers: percent left is the complement of percent used."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from ge_cli_core.models.provider_upstreams import provider_upstream
from ge_core.config import get_settings
from ge_core.credentials.usage import (
    _MAX_AMOUNT_DIGITS,
    _MAX_CURRENCY,
    _MAX_LIMIT_NAME,
    _MAX_NAMED_LIMITS,
    _MAX_SDK_EVENTS,
    _MAX_SDK_FIELD,
    _MAX_USAGE_BODY_BYTES,
    CODEX_USAGE_URL,
    GROK_BILLING_URL,
    SPEND_SINCE_READERS,
    USAGE_READERS,
    StatedBalance,
    UsageBalance,
    UsageRead,
    UsageStatus,
    _anthropic_sdk_env,
    _anthropic_sdk_events,
    _capped_body,
    _rate_limit_event,
    _sdk_query,
    parse_anthropic_rate_limits,
    parse_cheaperinference_balance,
    parse_codex_usage,
    parse_deepseek_balance,
    parse_grok_billing,
    parse_openrouter_key,
    read_usage,
    stated_balance_read,
)
from ge_core.models.credential import CredentialKind, CredentialProvider

TOKEN = "sk-ant-oat01-example-token"
DEEPSEEK_KEY = "sk-deepseek-example"


def _client(handler) -> httpx.AsyncClient:
    """An HTTP client whose transport is the test handler."""
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_six_percent_used_is_ninety_four_percent_left() -> None:
    """SDK utilization is a fraction used. The chip is percent left."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "five_hour",
                "utilization": 0.06,
                "resets_at": 1762376399,
                "status": "allowed",
            },
            {
                "rate_limit_type": "seven_day",
                "utilization": 0.35,
                "resets_at": 1762966799,
                "status": "allowed",
            },
        ]
    )
    assert read.status is UsageStatus.OK
    by_label = {window.label: window for window in read.windows}
    assert by_label["5h"].used_percent == 6
    assert by_label["5h"].remaining_percent == 94
    assert by_label["week"].remaining_percent == 65
    assert by_label["5h"].resets_at is not None
    assert by_label["5h"].resets_at.tzinfo is not None
    assert TOKEN not in str(dataclasses.asdict(read))


def test_a_fable_week_is_its_own_chip() -> None:
    """The Fable weekly window is not folded into the all-model week."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "seven_day",
                "utilization": 0.2,
                "status": "allowed",
            },
            {
                "rate_limit_type": "seven_day_overage_included",
                "utilization": 1,
                "status": "rejected",
            },
        ]
    )
    by_label = {window.label: window for window in read.windows}
    assert by_label["week"].remaining_percent == 80
    assert by_label["week · Fable"].remaining_percent == 0
    assert read.detail == "This plan's limit was hit."


def test_model_windows_and_overage_are_their_own_chips() -> None:
    """Opus, Sonnet, and overage stay separate. A missing fraction is skipped."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "seven_day_opus",
                "utilization": 0,
                "resets_at": 1762966799,
                "status": "allowed",
            },
            {
                "rate_limit_type": "seven_day_sonnet",
                "utilization": 0.12,
                "resets_at": 1762966799,
                "status": "allowed",
            },
            {
                "rate_limit_type": "overage",
                "utilization": 0.5,
                "resets_at": 1762966799,
                "status": "allowed_warning",
            },
            {
                "rate_limit_type": "five_hour",
                "utilization": None,
                "status": "allowed",
            },
        ]
    )
    by_label = {window.label: window for window in read.windows}
    assert by_label["week · Opus"].remaining_percent == 100
    assert by_label["week · Sonnet"].remaining_percent == 88
    assert by_label["overage"].remaining_percent == 50
    assert "5h" not in by_label


def test_unified_windows_fill_a_plan_that_omitted_the_fraction() -> None:
    """Below the warning threshold the per-window fractions are still the allowance."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "five_hour",
                "status": "allowed",
                "utilization": None,
                "unified_windows": {
                    "five_hour": {"utilization": 0.24, "resets_at": 1788465600},
                    "seven_day": {"utilization": 0.13, "resets_at": 1789005600},
                    "not_a_window": {"utilization": 0.5, "resets_at": 1},
                },
            }
        ]
    )
    by_label = {window.label: window for window in read.windows}
    assert read.detail == ""
    assert by_label["5h"].remaining_percent == 76
    assert by_label["week"].remaining_percent == 87
    assert by_label["5h"].resets_at == datetime.fromtimestamp(1788465600, UTC)
    assert "not_a_window" not in by_label


def test_a_plan_that_omits_the_fraction_says_so() -> None:
    """A missing utilization fraction is not zero and not a refusal."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "five_hour",
                "utilization": None,
                "status": "allowed",
            }
        ]
    )
    assert read.status is UsageStatus.OK
    assert read.windows == ()
    assert read.detail == "This plan did not report a usage window."


def test_a_hit_window_stays_beside_one_that_reported() -> None:
    """A rejected bucket with no fraction does not hide the windows that did."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "five_hour",
                "utilization": None,
                "status": "rejected",
            },
            {
                "rate_limit_type": "seven_day",
                "utilization": 0.35,
                "resets_at": 1762966799,
                "status": "allowed",
            },
        ]
    )
    assert read.windows[0].label == "week"
    assert read.windows[0].remaining_percent == 65
    assert read.detail == "This plan's limit was hit."


def test_a_rejected_plan_without_a_fraction_says_the_limit_was_hit() -> None:
    """A rejected plan with no fraction still says the limit was hit."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "seven_day",
                "utilization": None,
                "status": "rejected",
            }
        ]
    )
    assert read.status is UsageStatus.OK
    assert read.detail == "This plan's limit was hit."


def test_a_non_object_usage_body_is_unavailable() -> None:
    """A body that is not the documented object is unavailable."""
    assert parse_anthropic_rate_limits({"nope": True}).status is UsageStatus.UNAVAILABLE
    assert parse_openrouter_key({}).status is UsageStatus.UNAVAILABLE
    assert parse_deepseek_balance({"balance_infos": []}).status is (
        UsageStatus.UNAVAILABLE
    )


def test_an_uncapped_openrouter_key_says_so() -> None:
    """A null key cap is spend with no spending cap, not a balance."""
    read = parse_openrouter_key({"data": {"limit": None, "usage": 3}})
    assert read.status is UsageStatus.OK
    assert read.balance is None
    assert read.spent is not None
    assert read.spent.amount == "3"
    assert read.spent.label == "spent"
    assert read.detail == "No spending cap on this key."


def test_an_openrouter_effective_budget_is_what_is_left() -> None:
    """A null key cap still has a budget, and a spent one says it was hit."""
    open_budget = parse_openrouter_key(
        {
            "data": {
                "limit": None,
                "usage": 40,
                "effective_budget": {"remaining_usd": 10, "limit_usd": 50},
            }
        }
    )
    assert open_budget.detail == ""
    assert open_budget.balance is not None
    assert open_budget.balance.amount == "10"
    assert open_budget.balance.label == "budget left"
    assert open_budget.spent is not None
    assert open_budget.spent.amount == "40"
    hit = parse_openrouter_key(
        {
            "data": {
                "limit": None,
                "usage": 52,
                "effective_budget": {"remaining_usd": -2},
            }
        }
    )
    assert hit.detail == "This budget was hit."
    assert hit.balance is not None
    assert hit.balance.amount == "0"


def test_an_openrouter_effective_budget_beats_a_looser_key_cap() -> None:
    """The budget that blocks first wins over a larger per-key remainder."""
    left = parse_openrouter_key(
        {
            "data": {
                "limit": 100,
                "limit_remaining": 70,
                "usage": 30,
                "effective_budget": {"remaining_usd": 4},
            }
        }
    )
    assert left.balance is not None
    assert left.balance.amount == "4"
    assert left.balance.label == "budget left"
    hit = parse_openrouter_key(
        {
            "data": {
                "limit": 100,
                "limit_remaining": 70,
                "usage": 30,
                "effective_budget": {"remaining_usd": 0},
            }
        }
    )
    assert hit.detail == "This budget was hit."
    assert hit.balance is not None
    assert hit.balance.amount == "0"


def test_openrouter_limit_remaining_is_the_balance() -> None:
    """A key cap's remainder is the balance chip, and usage is spend."""
    read = parse_openrouter_key(
        {"data": {"limit": 100, "limit_remaining": 70.5, "usage": 29.5}}
    )
    assert read.balance is not None
    assert read.balance.amount == "70.5"
    assert read.balance.label == "limit remaining"
    assert read.spent is not None
    assert read.spent.amount == "29.5"


async def test_cheaperinference_shows_wallet_left_and_thirty_day_spend() -> None:
    """available_usd is money left. spend_usd with no dates is the last 30 days."""
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/account/balance"):
            return httpx.Response(
                200,
                json={
                    "object": "account.balance",
                    "currency": "USD",
                    "balance_usd": 124.5,
                    "available_usd": 118.02,
                    "reserved_usd": 6.48,
                },
            )
        return httpx.Response(
            200,
            json={"object": "usage.daily", "currency": "USD", "spend_usd": "1.50"},
        )

    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.CHEAPERINFERENCE,
            CredentialKind.API_KEY,
            "ci_live_example",
            http=http,
        )
    assert read.balance is not None
    assert read.balance.amount == "118.02"
    assert read.balance.label == "available"
    assert read.spent is not None
    assert read.spent.amount == "1.5"
    assert read.spent.label == "spent 30d"
    assert {request.url.path for request in seen} == {
        "/v1/account/balance",
        "/v1/usage/daily",
    }
    assert all(
        request.headers["authorization"] == "Bearer ci_live_example" for request in seen
    )


async def test_cheaperinference_asks_for_the_wallet_and_the_spend_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wallet read that waits does not hold the spend read behind it."""
    started: list[str] = []
    release = asyncio.Event()

    async def fake(
        http: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        parse: object,
    ) -> UsageRead:
        """Block the first read until the second one has started."""
        del http, headers, parse
        started.append(url)
        if len(started) == 1:
            await release.wait()
        else:
            release.set()
        if url.endswith("/account/balance"):
            return UsageRead(
                UsageStatus.OK, "", balance=UsageBalance("1", "USD", "available")
            )
        return UsageRead(
            UsageStatus.OK, "", spent=UsageBalance("2", "USD", "spent 30d")
        )

    monkeypatch.setattr("ge_core.credentials.usage._get_json", fake)
    async with _client(_no_http) as http:
        read = await asyncio.wait_for(
            read_usage(
                CredentialProvider.CHEAPERINFERENCE,
                CredentialKind.API_KEY,
                "ci_live_example",
                http=http,
            ),
            timeout=1,
        )
    assert len(started) == 2
    assert read.balance is not None
    assert read.balance.amount == "1"
    assert read.spent is not None
    assert read.spent.amount == "2"


async def test_a_cheaperinference_key_without_the_wallet_scope_says_so() -> None:
    """A 403 that names account:read says the key lacks that scope."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/account/balance"):
            return httpx.Response(403, json={"error": "ci_live_example"})
        return httpx.Response(
            200,
            json={"currency": "USD", "spend_usd": "0"},
        )

    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.CHEAPERINFERENCE,
            CredentialKind.API_KEY,
            "ci_live_example",
            http=http,
        )
    assert read.balance is None
    assert read.spent is not None
    assert read.detail == "This key is missing the account:read scope."


async def test_a_rejected_cheaperinference_key_is_not_a_missing_scope() -> None:
    """A 401 is a rejected key, not a prompt to add account:read."""

    def respond(request: httpx.Request) -> httpx.Response:
        """The wallet route rejects the bearer."""
        del request
        return httpx.Response(401, json={"error": "unauthorized"})

    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.CHEAPERINFERENCE,
            CredentialKind.API_KEY,
            "ci_live_example",
            http=http,
        )
    assert read.detail == "The provider rejected this credential."
    assert "ci_live_example" not in read.detail


def test_deepseek_total_balance_is_what_is_left() -> None:
    """DeepSeek's total_balance is the money still on the key."""
    read = parse_deepseek_balance(
        {
            "is_available": True,
            "balance_infos": [
                {
                    "currency": "USD",
                    "total_balance": "10.00",
                    "granted_balance": "0",
                    "topped_up_balance": "10.00",
                }
            ],
        }
    )
    assert read.balance is not None
    assert read.balance.amount == "10"
    assert read.balance.currency == "USD"
    assert read.detail == ""


@pytest.mark.parametrize(
    ("provider", "kind", "phrase"),
    [
        (CredentialProvider.ANTHROPIC, CredentialKind.API_KEY, "no balance"),
        (CredentialProvider.OPENAI, CredentialKind.API_KEY, "admin key"),
        (CredentialProvider.XAI, CredentialKind.API_KEY, "management key"),
        (CredentialProvider.HUGGINGFACE, CredentialKind.API_KEY, "does not report"),
        (CredentialProvider.LINEAR, CredentialKind.API_KEY, "does not report"),
    ],
)
async def test_a_pair_without_a_reader_is_named_and_not_called(provider, kind, phrase):
    """A pair with no reader says so and makes no HTTP call."""

    def explode(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("unsupported usage must not call the provider")

    async with _client(explode) as http:
        read = await read_usage(provider, kind, "secret-value", http=http)
    assert read.status is UsageStatus.UNSUPPORTED
    assert phrase in read.detail
    assert (provider, kind) not in USAGE_READERS


class _RateLimit:
    """A stand-in for the Agent SDK's rate-limit info."""

    def __init__(self, utilization: float) -> None:
        """One utilization fraction on a stand-in rate-limit event."""
        self.status = "allowed"
        self.rate_limit_type = "five_hour"
        self.utilization = utilization
        self.resets_at = 1762376399


class _RateLimitEvent:
    """A stand-in for the Agent SDK's rate-limit message."""

    def __init__(self, utilization: float) -> None:
        """A message whose rate_limit_info carries this fraction."""
        self.rate_limit_info = _RateLimit(utilization)


def _no_http(request: httpx.Request) -> httpx.Response:
    """Anthropic OAuth must not call the HTTP client."""
    raise AssertionError(f"anthropic oauth must not call {request.url}")


async def test_anthropic_oauth_uses_the_stored_token_with_the_agent_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored sign-in is the only login, and the chip is percent left."""
    seen: list[tuple[str, dict[str, str], str]] = []

    async def fake(prompt: str, env: dict[str, str], cwd: str) -> object:
        seen.append((prompt, dict(env), cwd))
        yield _RateLimitEvent(0.06)

    monkeypatch.setattr("ge_core.credentials.usage._sdk_query", fake)
    async with _client(_no_http) as http:
        read = await read_usage(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            TOKEN,
            http=http,
        )
    prompt, env, cwd = seen[0]
    assert prompt == "Reply with ok."
    assert TOKEN not in prompt
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["CLAUDE_CONFIG_DIR"] == cwd
    assert Path(cwd).is_relative_to(get_settings().cli_home_root.resolve())
    assert read.windows[0].label == "5h"
    assert read.windows[0].remaining_percent == 94
    assert TOKEN not in str(dataclasses.asdict(read))


async def test_allowed_overage_on_the_sdk_event_is_still_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SDK's overage status survives the projection, so pay-as-you-go remains."""

    class _Info:
        """A hit five-hour window whose pay-as-you-go is still allowed."""

        status = "rejected"
        rate_limit_type = "five_hour"
        utilization = 1
        resets_at = 1762376399
        overage_status = "allowed"
        overage_resets_at = 1762966799
        overage_disabled_reason = None

    class _Message:
        """The Agent SDK message that carries that rate-limit info."""

        rate_limit_info = _Info()

    async def fake(prompt: str, env: dict[str, str], cwd: str) -> object:
        """Yield the hit window with overage still allowed."""
        del prompt, env, cwd
        yield _Message()

    monkeypatch.setattr("ge_core.credentials.usage._sdk_query", fake)
    async with _client(_no_http) as http:
        read = await read_usage(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            TOKEN,
            http=http,
        )
    assert read.detail == (
        "This plan's limit was hit. Pay-as-you-go is still available."
    )
    assert TOKEN not in str(dataclasses.asdict(read))


async def test_a_line_break_in_the_anthropic_token_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pasted newline is not part of the token, and must not drop the turn."""
    seen: list[str] = []

    async def fake(prompt: str, env: dict[str, str], cwd: str) -> object:
        del prompt, cwd
        seen.append(env["CLAUDE_CODE_OAUTH_TOKEN"])
        yield _RateLimitEvent(0.08)

    monkeypatch.setattr("ge_core.credentials.usage._sdk_query", fake)
    async with _client(_no_http) as http:
        read = await read_usage(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            TOKEN[:20] + "\r\n" + TOKEN[20:],
            http=http,
        )
    assert seen == [TOKEN]
    assert read.windows[0].remaining_percent == 92


class _AuthFailure(Exception):
    """A stand-in for an Agent SDK authentication refusal."""

    api_error_status = 401


async def test_an_anthropic_turn_stops_after_a_few_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flood of rate-limit events stops the turn at the cap."""
    pulled = 0

    class _Info:
        """One small rate-limit payload."""

        status = "allowed"
        rate_limit_type = "five_hour"
        utilization = 0.1
        resets_at = None

    class _Message:
        """A message whose only content is that payload."""

        rate_limit_info = _Info()

    async def query(prompt: str, env: Mapping[str, str], cwd: str) -> object:
        """Yield more events than a plan reports."""
        nonlocal pulled
        del prompt, env, cwd
        for _ in range(_MAX_SDK_EVENTS + 20):
            pulled += 1
            yield _Message()

    monkeypatch.setattr("ge_core.credentials.usage._sdk_query", query)
    events = await _anthropic_sdk_events("stored-token")
    assert len(events) == _MAX_SDK_EVENTS
    assert pulled == _MAX_SDK_EVENTS


async def test_an_early_sdk_stop_closes_the_inner_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopping at the event cap closes the generator that owns the CLI."""
    closed = False

    class _Info:
        """One small rate-limit payload."""

        status = "allowed"
        rate_limit_type = "five_hour"
        utilization = 0.1
        resets_at = None
        overage_status = None
        overage_resets_at = None
        overage_disabled_reason = None

    class _Message:
        """A message whose only content is that payload."""

        rate_limit_info = _Info()

    class _Client:
        """A client whose turn records that it was closed."""

        def process_query(
            self, *, prompt: str, options: object, transport: object = None
        ) -> object:
            """Yield forever until the caller closes the generator."""
            del prompt, options, transport

            async def gen() -> object:
                """Stay open until aclose, which is the CLI's stop."""
                nonlocal closed
                try:
                    while True:
                        yield _Message()
                finally:
                    closed = True

            return gen()

    monkeypatch.setattr("claude_agent_sdk._internal.client.InternalClient", _Client)
    events = await _anthropic_sdk_events("stored-token")
    assert len(events) == _MAX_SDK_EVENTS
    assert closed


async def test_the_agent_sdk_turn_takes_no_tools_or_inherited_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The usage turn is one reply, with no tools and no other Claude login."""
    captured: dict[str, object] = {}

    class _Options:
        """Records the options the turn builder passes to the SDK."""

        def __init__(self, **kwargs: object) -> None:
            """Keep every option the call constructed."""
            captured.update(kwargs)

    class _Client:
        """A stand-in whose process_query is the generator the turn must close."""

        def process_query(
            self, *, prompt: str, options: object, transport: object = None
        ) -> object:
            """Yield one message and record the prompt."""
            del options, transport
            captured["prompt"] = prompt

            async def gen() -> object:
                """One message, then the turn ends."""
                yield object()

            return gen()

    monkeypatch.setattr("claude_agent_sdk.ClaudeAgentOptions", _Options)
    monkeypatch.setattr("claude_agent_sdk._internal.client.InternalClient", _Client)
    messages = [
        message
        async for message in _sdk_query(
            "Reply with ok.",
            {"CLAUDE_CODE_OAUTH_TOKEN": "stored-token"},
            "/tmp/ge-claude-usage-test",
        )
    ]
    assert messages
    assert captured["prompt"] == "Reply with ok."
    assert captured["tools"] == []
    assert captured["max_turns"] == 1
    assert captured["setting_sources"] == []
    assert captured["strict_mcp_config"] is True
    assert captured["cwd"] == "/tmp/ge-claude-usage-test"
    assert captured["system_prompt"] == "Reply with ok."
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "stored-token"


async def test_an_sdk_auth_failure_hides_the_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An authentication refusal hides the token and rejects the sign-in."""

    async def boom(prompt: str, env: dict[str, str], cwd: str) -> object:
        del prompt, cwd
        raise _AuthFailure(env["CLAUDE_CODE_OAUTH_TOKEN"])
        yield None

    monkeypatch.setattr("ge_core.credentials.usage._sdk_query", boom)
    async with _client(_no_http) as http:
        read = await read_usage(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            TOKEN,
            http=http,
        )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.detail == "The provider rejected this credential."
    assert TOKEN not in read.detail


async def test_an_sdk_outage_is_not_a_rejected_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An SDK failure that is not an auth refusal says it did not answer."""

    async def boom(prompt: str, env: dict[str, str], cwd: str) -> object:
        del prompt, env, cwd
        raise RuntimeError("connection reset")
        yield None

    monkeypatch.setattr("ge_core.credentials.usage._sdk_query", boom)
    async with _client(_no_http) as http:
        read = await read_usage(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            TOKEN,
            http=http,
        )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.detail == "The provider did not answer."


class _LimitHitResult(Exception):
    """The SDK's `ResultError` when a plan's limit was hit: a 429, not an outage."""

    api_error_status = 429


async def test_a_hit_weekly_limit_is_reported_not_called_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live 2026-11-11: a rejected `seven_day` event, then a 429 `ResultError`."""

    class _Info:
        """The event two production sign-ins sent before the turn errored."""

        status = "rejected"
        rate_limit_type = "seven_day"
        utilization = None
        resets_at = 1794560400
        overage_status = None
        overage_resets_at = None
        overage_disabled_reason = None

    class _Message:
        """The Agent SDK message carrying that event."""

        rate_limit_info = _Info()

    async def hit(prompt: str, env: dict[str, str], cwd: str) -> object:
        """Yield the rejection, then end the turn as the CLI does."""
        del prompt, env, cwd
        yield _Message()
        raise _LimitHitResult("Claude Code returned an error result: weekly limit")

    monkeypatch.setattr("ge_core.credentials.usage._sdk_query", hit)
    async with _client(_no_http) as http:
        read = await read_usage(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            TOKEN,
            http=http,
        )
    assert read.status is UsageStatus.OK
    assert read.detail == "This plan's limit was hit."


async def test_a_blank_sign_in_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blank stored sign-in is not sent to the Agent SDK."""

    async def explode(prompt: str, env: dict[str, str], cwd: str) -> object:
        del prompt, env, cwd
        raise AssertionError("a blank sign-in must not start a turn")
        yield None

    monkeypatch.setattr("ge_core.credentials.usage._sdk_query", explode)
    async with _client(_no_http) as http:
        read = await read_usage(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            " \n\t ",
            http=http,
        )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.detail == "The stored sign-in could not be read."


async def test_an_anthropic_turn_that_runs_long_does_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn past the probe timeout says the provider did not answer."""
    monkeypatch.setattr("ge_core.credentials.usage.PROBE_TIMEOUT_SECONDS", 0.01)

    async def hang(prompt: str, env: dict[str, str], cwd: str) -> object:
        del prompt, env, cwd
        await asyncio.sleep(5)
        yield None

    monkeypatch.setattr("ge_core.credentials.usage._sdk_query", hang)
    async with _client(_no_http) as http:
        read = await read_usage(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            TOKEN,
            http=http,
        )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.detail == "The provider did not answer."


async def test_a_timeout_is_unavailable() -> None:
    """A probe that times out is unavailable, not a rejected sign-in."""

    def explode(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    async with _client(explode) as http:
        read = await read_usage(
            CredentialProvider.DEEPSEEK,
            CredentialKind.API_KEY,
            DEEPSEEK_KEY,
            http=http,
        )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.detail == "The provider did not answer."


async def test_deepseek_and_openrouter_use_their_upstream_bases() -> None:
    """DeepSeek and OpenRouter are called on the bases their docs name."""
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path.endswith("/user/balance"):
            return httpx.Response(
                200,
                json={
                    "is_available": False,
                    "balance_infos": [{"currency": "CNY", "total_balance": "1.50"}],
                },
            )
        return httpx.Response(
            500, json={"error": "openrouter down", "key": "sk-or-secret"}
        )

    async with _client(respond) as http:
        deepseek = await read_usage(
            CredentialProvider.DEEPSEEK, CredentialKind.API_KEY, DEEPSEEK_KEY, http=http
        )
        openrouter = await read_usage(
            CredentialProvider.OPENROUTER,
            CredentialKind.API_KEY,
            "sk-or-secret",
            http=http,
        )
    deepseek_base = provider_upstream(CredentialProvider.DEEPSEEK)
    openrouter_base = provider_upstream(CredentialProvider.OPENROUTER)
    assert deepseek_base is not None and openrouter_base is not None
    assert seen[0] == f"{deepseek_base.api_base.rstrip('/')}/user/balance"
    assert sorted(seen[1:]) == [
        f"{openrouter_base.api_base.rstrip('/')}/credits",
        f"{openrouter_base.api_base.rstrip('/')}/key",
    ]
    assert deepseek.balance is not None and deepseek.balance.amount == "1.5"
    assert deepseek.detail == "This balance cannot fund new calls."
    assert openrouter.status is UsageStatus.UNAVAILABLE
    assert "sk-or-secret" not in openrouter.detail
    assert "500" in openrouter.detail


_FIVE_HOUR_RESET = datetime(2026, 11, 5, 18, 59, 59, tzinfo=UTC)
_WEEK_RESET = datetime(2026, 11, 12, 16, 59, 59, tzinfo=UTC)
CODEX_AUTH = json.dumps(
    {"tokens": {"access_token": "codex-access-token", "account_id": "acct-1"}}
)
GROK_SESSION = json.dumps(
    {
        "https://auth.x.ai::client": {
            "key": "grok-access-token",
            "oidc_client_id": "client",
            "oidc_issuer": "https://auth.x.ai",
            "refresh_token": "rt-grok",
            "user_id": "user-1",
        }
    }
)


def test_codex_windows_are_percent_left_and_credits_stay() -> None:
    """11% of the 5h window used is 89% left, and a named extra limit stays."""
    read = parse_codex_usage(
        {
            "plan_type": "plus",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 11,
                    "limit_window_seconds": 18000,
                    "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                },
                "secondary_window": {
                    "used_percent": 18,
                    "limit_window_seconds": 604800,
                    "reset_at": int(_WEEK_RESET.timestamp()),
                },
            },
            "additional_rate_limits": [
                {
                    "limit_name": "Spark",
                    "rate_limit": {
                        "primary_window": {
                            "used_percent": 40,
                            "limit_window_seconds": 604800,
                            "reset_at": int(_WEEK_RESET.timestamp()),
                        }
                    },
                }
            ],
            "credits": {"has_credits": True, "unlimited": False, "balance": 4.5},
        }
    )
    by_label = {window.label: window for window in read.windows}
    assert by_label["5h"].remaining_percent == 89
    assert by_label["5h"].resets_at == _FIVE_HOUR_RESET
    assert by_label["week"].remaining_percent == 82
    assert by_label["week · Spark"].remaining_percent == 60
    assert read.balance is not None
    assert read.balance.amount == "4.5"
    assert read.balance.label == "credits left"


def test_a_codex_credit_balance_may_be_a_string() -> None:
    """Codex encodes a credit balance as a string. It is still money left."""
    read = parse_codex_usage(
        {"credits": {"has_credits": True, "unlimited": False, "balance": "4.5"}}
    )
    assert read.balance is not None
    assert read.balance.amount == "4.5"


def test_an_offset_free_reset_is_utc() -> None:
    """A reset time with no offset is UTC, so the browser can parse it."""
    read = parse_grok_billing(
        {
            "config": {
                "creditUsagePercent": 21,
                "billingPeriodEnd": "2026-11-08T01:53:09",
            }
        }
    )
    assert read.windows[0].resets_at == datetime(2026, 11, 8, 1, 53, 9, tzinfo=UTC)


def test_a_short_codex_window_is_labeled_in_minutes() -> None:
    """1,800 seconds is 30 minutes, not one hour."""
    read = parse_codex_usage(
        {
            "rate_limit": {
                "primary_window": {
                    "used_percent": 10,
                    "limit_window_seconds": 1800,
                    "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                }
            }
        }
    )
    assert read.windows[0].label == "30m"


def test_a_named_codex_limit_keeps_its_second_window() -> None:
    """A named limit's weekly window is not dropped beside its short window."""
    read = parse_codex_usage(
        {
            "additional_rate_limits": [
                {
                    "limit_name": "Spark",
                    "rate_limit": {
                        "primary_window": {
                            "used_percent": 40,
                            "limit_window_seconds": 1800,
                            "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                        },
                        "secondary_window": {
                            "used_percent": 18,
                            "limit_window_seconds": 604800,
                            "reset_at": int(_WEEK_RESET.timestamp()),
                        },
                    },
                }
            ]
        }
    )
    by_label = {window.label: window for window in read.windows}
    assert by_label["30m · Spark"].remaining_percent == 60
    assert by_label["week · Spark"].remaining_percent == 82


def test_a_blocked_named_codex_limit_says_so_beside_its_windows() -> None:
    """A model-specific block is noted while the main plan is still allowed."""
    read = parse_codex_usage(
        {
            "rate_limit": {
                "allowed": True,
                "primary_window": {
                    "used_percent": 11,
                    "limit_window_seconds": 18000,
                    "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                },
            },
            "additional_rate_limits": [
                {
                    "limit_name": "Spark",
                    "rate_limit": {
                        "limit_reached": True,
                        "primary_window": {
                            "used_percent": 40,
                            "limit_window_seconds": 18000,
                            "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                        },
                    },
                }
            ],
        }
    )
    assert read.detail == "This plan's limit was hit."
    assert read.windows[0].label == "5h"
    assert any(window.label == "5h · Spark" for window in read.windows)


def test_a_blocked_codex_plan_says_so_beside_its_windows() -> None:
    """A workspace block stays noted when the percentages are not exhausted."""
    read = parse_codex_usage(
        {
            "rate_limit": {
                "allowed": False,
                "primary_window": {
                    "used_percent": 11,
                    "limit_window_seconds": 18000,
                    "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                },
            },
            "rate_limit_reached_type": "workspace_member_usage_limit_reached",
        }
    )
    assert read.detail == "This plan's limit was hit."
    assert read.windows[0].remaining_percent == 89


def test_a_long_codex_limit_name_is_not_copied() -> None:
    """One oversized limit name is not copied into both window labels."""
    read = parse_codex_usage(
        {
            "rate_limit": {
                "primary_window": {
                    "used_percent": 11,
                    "limit_window_seconds": 18000,
                    "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                }
            },
            "additional_rate_limits": [
                {
                    "limit_name": "x" * (_MAX_LIMIT_NAME + 1),
                    "rate_limit": {
                        "primary_window": {
                            "used_percent": 40,
                            "limit_window_seconds": 18000,
                            "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                        },
                        "secondary_window": {
                            "used_percent": 10,
                            "limit_window_seconds": 604800,
                            "reset_at": int(_WEEK_RESET.timestamp()),
                        },
                    },
                }
            ],
        }
    )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.windows == ()
    assert "x" * (_MAX_LIMIT_NAME + 1) not in str(read)


def test_too_many_named_codex_limits_are_not_expanded() -> None:
    """A capped body packed with named limits is not turned into windows."""
    read = parse_codex_usage(
        {
            "rate_limit": {"allowed": True},
            "additional_rate_limits": [
                {
                    "limit_name": f"model-{index}",
                    "rate_limit": {
                        "primary_window": {
                            "used_percent": 1,
                            "limit_window_seconds": 18000,
                            "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                        }
                    },
                }
                for index in range(_MAX_NAMED_LIMITS + 1)
            ],
        }
    )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.windows == ()
    assert read.detail == "The provider did not answer."


def test_a_nested_codex_reached_type_says_the_limit_was_hit() -> None:
    """The reached type is an object with `type`, and the windows stay."""
    read = parse_codex_usage(
        {
            "rate_limit": {
                "allowed": True,
                "primary_window": {
                    "used_percent": 11,
                    "limit_window_seconds": 18000,
                    "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                },
            },
            "rate_limit_reached_type": {"type": "workspace_member_usage_limit_reached"},
        }
    )
    assert read.detail == "This plan's limit was hit."
    assert read.windows[0].remaining_percent == 89


def test_a_huge_balance_is_not_formatted() -> None:
    """An exponent a chip cannot print is omitted, not expanded."""
    read = parse_codex_usage(
        {
            "credits": {
                "has_credits": True,
                "unlimited": False,
                "balance": "1e100000000",
            }
        }
    )
    assert read.balance is None


def test_a_long_provider_currency_is_not_copied() -> None:
    """A currency string past a short code is not copied into the response."""
    read = parse_cheaperinference_balance(
        {"available_usd": "1.25", "currency": "U" * (_MAX_CURRENCY + 1)}
    )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.balance is None
    assert "U" * (_MAX_CURRENCY + 1) not in str(read)


def test_a_scaled_zero_balance_is_zero() -> None:
    """A fixed-precision zero is an empty wallet, not a dropped read."""
    read = parse_cheaperinference_balance(
        {"available_usd": "0.00000000", "currency": "USD"}
    )
    assert read.status is UsageStatus.OK
    assert read.balance is not None
    assert read.balance.amount == "0"


async def test_an_oversized_usage_body_is_not_parsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider body past the cap is dropped before it is parsed."""
    monkeypatch.setattr("ge_core.credentials.usage._MAX_USAGE_BODY_BYTES", 32)

    def respond(request: httpx.Request) -> httpx.Response:
        """A document larger than the capped usage read."""
        del request
        return httpx.Response(
            200,
            json={
                "balance_infos": [
                    {"currency": "USD", "total_balance": "1" * 80},
                ]
            },
        )

    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.DEEPSEEK,
            CredentialKind.API_KEY,
            DEEPSEEK_KEY,
            http=http,
        )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.detail == "The provider did not answer."


async def test_a_declared_usage_length_past_the_cap_is_not_read() -> None:
    """Content-Length over the cap ends the read before the body is consumed."""

    class _Response:
        """A response whose length header already exceeds the cap."""

        headers = {"content-length": str(_MAX_USAGE_BODY_BYTES + 1)}

        async def aiter_bytes(self) -> object:
            """The body must not be consumed."""
            raise AssertionError("the body was read")
            yield b""

    assert await _capped_body(_Response()) is None  # type: ignore[arg-type]


async def test_a_trickling_usage_body_stops_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One byte at a time cannot hold the read open past the probe deadline."""
    monkeypatch.setattr("ge_core.credentials.usage.PROBE_TIMEOUT_SECONDS", 0.05)

    class _Drip(httpx.AsyncByteStream):
        """A body that keeps the connection alive one byte at a time."""

        async def __aiter__(self) -> object:
            """Yield one byte, then wait longer than the deadline."""
            yield b"{"
            await asyncio.sleep(1)
            yield b"}"

        async def aclose(self) -> None:
            """Nothing to close."""

    def respond(request: httpx.Request) -> httpx.Response:
        """A successful status whose body never finishes in time."""
        del request
        return httpx.Response(200, stream=_Drip())

    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.DEEPSEEK,
            CredentialKind.API_KEY,
            DEEPSEEK_KEY,
            http=http,
        )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.detail == "The provider did not answer."


async def test_a_compressed_usage_body_is_not_decoded() -> None:
    """A gzip response is refused before HTTPX expands the chunk."""

    class _Response:
        """A compressed response the cap must not inflate."""

        headers = {"content-encoding": "gzip", "content-length": "8"}

        async def aiter_bytes(self) -> object:
            """Decoded iteration would expand the gzip chunk first."""
            raise AssertionError("compressed body was decoded")
            yield b""

        async def aiter_raw(self) -> object:
            """The raw gzip bytes must not be inflated either."""
            raise AssertionError("compressed body was read")
            yield b""

    assert await _capped_body(_Response()) is None  # type: ignore[arg-type]


def test_the_agent_sdk_env_blanks_inherited_routing() -> None:
    """Routing variables are blank so the parent process cannot replace the sign-in."""
    env = _anthropic_sdk_env("stored-token", "/tmp/ge-claude-usage")
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "stored-token"
    assert env["ANTHROPIC_BASE_URL"] == ""
    assert env["CLAUDE_CODE_USE_BEDROCK"] == ""
    assert env["CLAUDE_CODE_USE_VERTEX"] == ""
    assert env["CLAUDE_CODE_USE_FOUNDRY"] == ""


async def test_a_fragmented_usage_body_is_one_buffer() -> None:
    """Many one-byte chunks become one buffer, not one object per chunk."""

    class _Response:
        """A body split into single bytes."""

        headers: dict[str, str] = {}

        async def aiter_bytes(self) -> object:
            """Yield the document one byte at a time."""
            for byte in b'{"ok":true}':
                yield bytes((byte,))

    raw = await _capped_body(_Response())  # type: ignore[arg-type]
    assert raw == b'{"ok":true}'


async def test_a_usage_stream_stops_at_the_byte_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A small Content-Length does not allow the decoded body to grow without a cap."""
    monkeypatch.setattr("ge_core.credentials.usage._MAX_USAGE_BODY_BYTES", 32)

    class _Response:
        """Chunks that would pass a tiny declared length and then keep going."""

        headers = {"content-length": "4"}
        reads = 0

        async def aiter_bytes(self) -> object:
            """Yield fixed chunks until the caller stops."""
            while self.reads < 10:
                self.reads += 1
                yield b"x" * 16

    response = _Response()
    assert await _capped_body(response) is None  # type: ignore[arg-type]
    assert response.reads < 10


def test_a_deepseek_balance_too_large_to_print_is_unavailable() -> None:
    """A balance a chip cannot print is not expanded into the response."""
    read = parse_deepseek_balance(
        {
            "is_available": True,
            "balance_infos": [{"currency": "USD", "total_balance": "1e100000000"}],
        }
    )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.balance is None


def test_a_tiny_legacy_grok_usage_stays_a_fraction() -> None:
    """One cent of a thousand is not rounded into a full or empty month."""
    one = parse_grok_billing(
        {"config": {"monthlyLimit": {"val": 1000}, "used": {"val": 1}}}
    )
    assert one.windows[0].used_percent == pytest.approx(0.1)
    assert one.windows[0].remaining_percent == pytest.approx(99.9)
    almost = parse_grok_billing(
        {"config": {"monthlyLimit": {"val": 1000}, "used": {"val": 999}}}
    )
    assert almost.windows[0].remaining_percent == pytest.approx(0.1)


def test_a_long_fraction_is_not_copied() -> None:
    """A fraction with too many digits is dropped before it is formatted."""
    fraction = "0." + "1" * (_MAX_AMOUNT_DIGITS + 1)
    read = parse_cheaperinference_balance(
        {"available_usd": fraction, "currency": "USD"}
    )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.balance is None
    assert fraction not in str(read)


def test_a_legacy_grok_month_is_used_over_the_limit() -> None:
    """Without a percent, used and monthlyLimit are the month still left."""
    read = parse_grok_billing(
        {
            "config": {
                "monthlyLimit": {"val": 2000},
                "used": {"val": 1234},
                "billingPeriodEnd": "2026-12-01T00:00:00Z",
            }
        }
    )
    assert read.windows[0].label == "month"
    assert read.windows[0].used_percent == pytest.approx(61.7)
    assert read.windows[0].remaining_percent == pytest.approx(38.3)
    assert read.windows[0].resets_at == datetime(2026, 12, 1, tzinfo=UTC)


def test_a_later_status_without_a_fraction_drops_the_old_percent() -> None:
    """An allowed update that omits utilization does not keep the exhausted chip."""
    read = parse_anthropic_rate_limits(
        [
            {"rate_limit_type": "five_hour", "utilization": 1, "status": "rejected"},
            {
                "rate_limit_type": "five_hour",
                "utilization": None,
                "status": "allowed",
            },
        ]
    )
    assert read.windows == ()
    assert read.detail == "This plan did not report a usage window."


def test_a_status_only_update_does_not_drop_a_different_window() -> None:
    """A fraction-less update withdraws only the window it names."""
    read = parse_anthropic_rate_limits(
        [
            {"rate_limit_type": "five_hour", "utilization": 1, "status": "rejected"},
            {"rate_limit_type": "seven_day", "utilization": 0.2, "status": "allowed"},
            {
                "rate_limit_type": "five_hour",
                "utilization": None,
                "status": "allowed",
            },
        ]
    )
    assert [window.label for window in read.windows] == ["week"]
    assert read.windows[0].remaining_percent == 80
    assert read.detail == ""


def test_a_later_allowed_window_clears_an_earlier_rejection() -> None:
    """A window that resets during the turn is not still reported as hit."""
    read = parse_anthropic_rate_limits(
        [
            {"rate_limit_type": "five_hour", "utilization": 1, "status": "rejected"},
            {"rate_limit_type": "five_hour", "utilization": 0.1, "status": "allowed"},
        ]
    )
    assert read.detail == ""
    assert len(read.windows) == 1
    assert read.windows[0].remaining_percent == 90


def test_the_later_anthropic_window_replaces_the_earlier_one() -> None:
    """A later event for the same window is the one the chip shows."""
    read = parse_anthropic_rate_limits(
        [
            {"rate_limit_type": "five_hour", "utilization": 0.1, "status": "allowed"},
            {"rate_limit_type": "five_hour", "utilization": 1, "status": "rejected"},
        ]
    )
    assert read.detail == "This plan's limit was hit."
    assert len(read.windows) == 1
    assert read.windows[0].remaining_percent == 0


def test_allowed_overage_is_still_usable_after_the_plan_window() -> None:
    """A rejected plan window with pay-as-you-go still allowed is not blocked."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "five_hour",
                "utilization": 1,
                "status": "rejected",
                "overage_status": "allowed",
                "overage_resets_at": 1762966799,
            }
        ]
    )
    assert read.detail == (
        "This plan's limit was hit. Pay-as-you-go is still available."
    )
    assert read.windows[0].remaining_percent == 0


def test_a_warned_overage_says_pay_as_you_go_is_nearly_used_up() -> None:
    """allowed_warning on overage is nearly used, not still fully available."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "five_hour",
                "utilization": 1,
                "status": "rejected",
                "overage_status": "allowed_warning",
            }
        ]
    )
    assert read.detail == "This plan's limit was hit. Pay-as-you-go is nearly used up."


def test_out_of_credits_names_why_overage_cannot_cover_the_plan() -> None:
    """A rejected overage with no credits says so, instead of a bare plan hit."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "seven_day",
                "utilization": 1,
                "status": "rejected",
                "overage_status": "rejected",
                "overage_disabled_reason": "out_of_credits",
            }
        ]
    )
    assert read.detail == "This plan's limit was hit. Extra usage has no credit left."


def test_a_working_plan_does_not_mention_disabled_overage() -> None:
    """Extra usage being off is normal while the subscription window has room."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "five_hour",
                "utilization": 0.1,
                "status": "allowed",
                "overage_status": "rejected",
                "overage_disabled_reason": "org_level_disabled",
            }
        ]
    )
    assert read.detail == ""
    assert read.windows[0].remaining_percent == 90


def test_a_later_allowed_overage_clears_an_earlier_rejection() -> None:
    """The latest overage status is the one that decides what is left."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "five_hour",
                "utilization": 1,
                "status": "rejected",
                "overage_status": "rejected",
                "overage_disabled_reason": "out_of_credits",
            },
            {
                "rate_limit_type": "five_hour",
                "utilization": 1,
                "status": "rejected",
                "overage_status": "allowed",
            },
        ]
    )
    assert read.detail == (
        "This plan's limit was hit. Pay-as-you-go is still available."
    )


def test_an_overage_window_uses_the_overage_reset_when_it_has_none() -> None:
    """overage_resets_at fills the overage chip when that event omitted resets_at."""
    read = parse_anthropic_rate_limits(
        [
            {
                "rate_limit_type": "overage",
                "utilization": 0.25,
                "status": "allowed",
                "overage_resets_at": 1762966799,
            }
        ]
    )
    assert read.windows[0].label == "overage"
    assert read.windows[0].resets_at == datetime.fromtimestamp(1762966799, UTC)


def test_unified_windows_on_the_sdk_event_are_kept() -> None:
    """The raw unified windows survive the projection, and the rest of raw does not."""
    extra = "x" * (_MAX_SDK_FIELD + 1)

    class _Info:
        """A rate-limit payload whose fractions live under raw.unifiedWindows."""

        status = "allowed"
        rate_limit_type = "five_hour"
        utilization = None
        resets_at = None
        overage_status = None
        overage_resets_at = None
        overage_disabled_reason = None
        raw = {
            "unifiedWindows": {
                "five_hour": {"utilization": 0.24, "resetsAt": 1788465600},
                "seven_day": {"utilization": 0.13, "resetsAt": 1789005600},
            },
            "ignored": extra,
        }

    class _Message:
        """The Agent SDK message that carries that payload."""

        rate_limit_info = _Info()

    event = _rate_limit_event(_Message())
    assert event is not None
    windows = event["unified_windows"]
    assert isinstance(windows, dict)
    assert windows["five_hour"]["utilization"] == 0.24
    assert extra not in str(event)
    read = parse_anthropic_rate_limits([event])
    assert {window.label for window in read.windows} == {"5h", "week"}


def test_a_long_overage_reason_is_not_kept() -> None:
    """An oversized disabled reason is dropped before it is stored."""
    reason = "x" * (_MAX_SDK_FIELD + 1)

    class _Info:
        """A rate-limit payload whose disabled reason is past the field cap."""

        status = "rejected"
        rate_limit_type = "five_hour"
        utilization = 1
        resets_at = None
        overage_status = "rejected"
        overage_resets_at = None
        overage_disabled_reason = reason

    class _Message:
        """A message carrying that payload."""

        rate_limit_info = _Info()

    event = _rate_limit_event(_Message())
    assert event is not None
    assert event["overage_disabled_reason"] is None
    assert reason not in str(event)


def test_an_empty_grok_cent_is_zero_spent() -> None:
    """A zero Cent arrives as an empty object and the cap is still left."""
    read = parse_grok_billing(
        {
            "config": {
                "creditUsagePercent": 0,
                "onDemandCap": {"val": 2000},
                "onDemandUsed": {},
            }
        }
    )
    assert read.balance is not None
    assert read.balance.amount == "20"
    assert read.balance.currency == "USD"
    assert read.balance.label == "pay-as-you-go left"


def test_a_grok_balance_without_a_usage_percent_still_shows() -> None:
    """Prepaid money is shown when the plan omits its usage percent."""
    read = parse_grok_billing({"config": {"prepaidBalance": {"val": 450}}})
    assert read.status is UsageStatus.OK
    assert read.windows == ()
    assert read.balance is not None
    assert read.balance.amount == "4.5"


def test_grok_pay_as_you_go_without_the_settings_flag_still_shows() -> None:
    """A positive cap is the pool, when the credits payload omits the flag."""
    read = parse_grok_billing(
        {
            "config": {
                "creditUsagePercent": None,
                "onDemandCap": {"val": 20},
                "onDemandUsed": {"val": 23.5},
            }
        }
    )
    assert read.balance is not None
    assert read.balance.amount == "0"
    assert read.balance.label == "pay-as-you-go left"


def test_a_reached_workspace_spend_limit_stays_beside_the_windows() -> None:
    """A hit workspace cap is said, and the plan windows stay."""
    read = parse_codex_usage(
        {
            "rate_limit": {
                "primary_window": {
                    "used_percent": 11,
                    "limit_window_seconds": 18000,
                    "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                }
            },
            "spend_control": {"reached": True},
        }
    )
    assert read.detail == "This workspace spend limit was hit."
    assert read.windows[0].remaining_percent == 89


def test_a_codex_plan_with_no_window_says_so() -> None:
    """A Codex body with no window says the plan reported none."""
    read = parse_codex_usage({"rate_limit": {"primary_window": None}})
    assert read.status is UsageStatus.OK
    assert read.detail == "This plan did not report a usage window."


def test_grok_weekly_percent_used_is_percent_left() -> None:
    """21% of the weekly pool used is 79% left, and a zero prepaid is omitted."""
    read = parse_grok_billing(
        {
            "config": {
                "creditUsagePercent": 21,
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "end": "2026-11-08T01:53:09.930537+00:00",
                },
                "prepaidBalance": {"val": 0},
                "onDemandCap": {"val": 0},
                "onDemandUsed": {"val": 0},
            },
            "on_demand_enabled": False,
        }
    )
    assert read.windows[0].label == "week"
    assert read.windows[0].used_percent == 21
    assert read.windows[0].remaining_percent == 79
    assert read.windows[0].resets_at == datetime(
        2026, 11, 8, 1, 53, 9, 930537, tzinfo=UTC
    )
    assert read.balance is None


def test_grok_pay_as_you_go_room_is_cap_minus_used() -> None:
    """Pay-as-you-go left is the cap minus what that pool used."""
    read = parse_grok_billing(
        {
            "config": {
                "creditUsagePercent": None,
                "onDemandCap": {"val": 2000},
                "onDemandUsed": {"val": 350},
            },
            "on_demand_enabled": True,
        }
    )
    assert read.windows == ()
    assert read.balance is not None
    assert read.balance.amount == "16.5"
    assert read.balance.label == "pay-as-you-go left"


def test_grok_without_a_percent_says_the_plan_reported_none() -> None:
    """A grok payload with no percent says the plan reported none."""
    read = parse_grok_billing({"config": {"creditUsagePercent": None}})
    assert read.status is UsageStatus.OK
    assert read.detail == "This plan did not report a usage window."


async def test_codex_and_grok_call_the_routes_their_clis_call() -> None:
    """The stored sign-in is the bearer, and neither token comes back."""
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if str(request.url) == CODEX_USAGE_URL:
            return httpx.Response(
                200,
                json={
                    "rate_limit": {
                        "primary_window": {
                            "used_percent": 11,
                            "limit_window_seconds": 18000,
                            "reset_at": int(_FIVE_HOUR_RESET.timestamp()),
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "config": {
                    "creditUsagePercent": 21,
                    "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY"},
                }
            },
        )

    async with _client(respond) as http:
        codex = await read_usage(
            CredentialProvider.OPENAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            CODEX_AUTH,
            http=http,
        )
        grok = await read_usage(
            CredentialProvider.XAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            GROK_SESSION,
            http=http,
        )
    assert codex.windows[0].remaining_percent == 89
    assert grok.windows[0].remaining_percent == 79
    assert str(seen[0].url) == CODEX_USAGE_URL
    assert seen[0].headers["authorization"] == "Bearer codex-access-token"
    assert seen[0].headers["chatgpt-account-id"] == "acct-1"
    assert str(seen[1].url) == GROK_BILLING_URL
    assert seen[1].headers["authorization"] == "Bearer grok-access-token"
    assert seen[1].headers["x-xai-token-auth"] == "xai-grok-cli"
    assert seen[1].headers["x-grok-client-version"] == "1.0.77"
    assert seen[1].headers["x-userid"] == "user-1"
    rendered = str(dataclasses.asdict(codex)) + str(dataclasses.asdict(grok))
    assert "codex-access-token" not in rendered
    assert "grok-access-token" not in rendered


async def test_a_sign_in_that_is_not_the_cli_file_is_not_sent() -> None:
    """A secret that is not the CLI auth file is not sent."""

    def explode(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("a malformed sign-in must not call the provider")

    async with _client(explode) as http:
        codex = await read_usage(
            CredentialProvider.OPENAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            "not-auth-json",
            http=http,
        )
        grok = await read_usage(
            CredentialProvider.XAI,
            CredentialKind.OAUTH_SUBSCRIPTION,
            "{}",
            http=http,
        )
    assert codex.status is UsageStatus.UNAVAILABLE
    assert grok.status is UsageStatus.UNAVAILABLE
    assert codex.detail == "The stored sign-in could not be read."


# --- Account balances and admin keys (probed 2026-11-11; synthetic ids) ---

#: `GET /api/v1/key` for an inference key with no cap, as OpenRouter answered.
_OPENROUTER_KEY_BODY = {
    "data": {
        "label": "sk-or-v1-abc...123",
        "is_management_key": False,
        "limit": None,
        "limit_remaining": None,
        "effective_budget": None,
        "usage": 250.052307872,
        "usage_monthly": 62.58670918,
    }
}
#: `GET /api/v1/credits` with that same inference key.
_OPENROUTER_CREDITS_BODY = {
    "data": {"total_credits": 260, "total_usage": 250.303701932}
}


def _openrouter_handler(
    key_body: object, credits_status: int = 200
) -> tuple[list[str], object]:
    """A transport answering OpenRouter's `/key` and `/credits` routes."""
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the path; answer `/credits` or `/key` with its body and status."""
        seen.append(request.url.path)
        if request.url.path.endswith("/credits"):
            if credits_status != 200:
                return httpx.Response(credits_status, json={"error": "no"})
            return httpx.Response(200, json=_OPENROUTER_CREDITS_BODY)
        return httpx.Response(200, json=key_body)

    return seen, respond


def test_openrouter_credits_left_is_bought_minus_used_rounded_down() -> None:
    """$260 bought and $250.3037 used leaves $9.69, rounded down."""
    from ge_core.credentials.usage import parse_openrouter_credits

    read = parse_openrouter_credits(_OPENROUTER_CREDITS_BODY)
    assert read.status is UsageStatus.OK
    assert read.balance == UsageBalance("9.69", "USD", "credits left")


async def test_openrouter_shows_account_credits_beside_the_key_spend() -> None:
    """The inference key reads `/credits`, so the row shows the account's balance."""
    seen, respond = _openrouter_handler(_OPENROUTER_KEY_BODY)
    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENROUTER,
            CredentialKind.API_KEY,
            "sk-or-key",
            http=http,
        )
    assert sorted(seen) == ["/api/v1/credits", "/api/v1/key"]
    assert read.status is UsageStatus.OK
    assert read.balance == UsageBalance("9.69", "USD", "credits left")
    assert read.spent == UsageBalance("250.05", "USD", "spent")
    assert read.detail == ""


async def test_openrouter_falls_back_to_the_key_read_when_credits_refuse() -> None:
    """A refused `/credits` falls back to the `/key` answer; the row does not fail."""
    _seen, respond = _openrouter_handler(_OPENROUTER_KEY_BODY, credits_status=403)
    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENROUTER,
            CredentialKind.API_KEY,
            "sk-or-key",
            http=http,
        )
    assert read.status is UsageStatus.OK
    assert read.balance is None
    assert read.detail == "No spending cap on this key."


async def test_an_openrouter_key_cap_is_said_beside_the_account_balance() -> None:
    """A capped key keeps its cap as a sentence; the chip is the account's credits."""
    capped = {
        "data": {**_OPENROUTER_KEY_BODY["data"], "limit": 20, "limit_remaining": 5}
    }
    _seen, respond = _openrouter_handler(capped)
    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENROUTER,
            CredentialKind.API_KEY,
            "sk-or-key",
            http=http,
        )
    assert read.balance == UsageBalance("9.69", "USD", "credits left")
    assert read.detail == "This key's cap has 5 USD left."


async def test_an_openrouter_budget_is_not_called_the_keys_cap() -> None:
    """An `effective_budget` beside the credits is the key's budget, not its cap."""
    for remaining, said in (
        (4, "This key's budget has 4 USD left."),
        (-2, "This key's budget was hit."),
    ):
        budgeted = {
            "data": {
                **_OPENROUTER_KEY_BODY["data"],
                "limit": 100,
                "limit_remaining": 70,
                "effective_budget": {"remaining_usd": remaining, "limit_usd": 50},
            }
        }
        _seen, respond = _openrouter_handler(budgeted)
        async with _client(respond) as http:
            read = await read_usage(
                CredentialProvider.OPENROUTER,
                CredentialKind.API_KEY,
                "sk-or-key",
                http=http,
            )
        assert read.balance == UsageBalance("9.69", "USD", "credits left")
        assert read.detail == said


def _cost_bucket(day: int, results: list[tuple[str | None, float]]) -> dict:
    """One daily bucket of `/v1/organization/costs?group_by=api_key_id`."""
    return {
        "object": "bucket",
        "start_time": 1793491200 + day * 86400,
        "end_time": 1793577600 + day * 86400,
        "results": [
            {
                "object": "organization.costs.result",
                "amount": {"currency": "usd", "value": value},
                "api_key_id": key_id,
                "project_id": None,
                "line_item": None,
            }
            for key_id, value in results
        ],
    }


def _project_key(key_id: str, tail: str) -> dict:
    """One `/projects/{id}/api_keys` item; `redacted_value` shows only the last four."""
    return {
        "id": key_id,
        "object": "organization.project.api_key",
        "name": key_id,
        "redacted_value": "sk-proj-" + "*" * 40 + tail,
    }


def _openai_admin_handler(
    costs: dict, keys: list[dict], *, key_pages: int = 1
) -> tuple[list[httpx.Request], object]:
    """A transport answering the admin key's costs, projects and api_keys routes."""
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the request; answer the costs, projects or api_keys route it names."""
        seen.append(request)
        path = request.url.path
        if path.endswith("/organization/costs"):
            return httpx.Response(200, json=costs)
        if path.endswith("/api_keys"):
            after = request.url.params.get("after")
            size = -(-len(keys) // key_pages)
            start = 0 if after is None else int(after.split("-")[1]) + 1
            page = keys[start : start + size]
            more = start + size < len(keys)
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": page,
                    "has_more": more,
                    "last_id": f"cursor-{start + len(page) - 1}",
                },
            )
        if path.endswith("/organization/projects"):
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [{"id": "proj_example", "name": "Example"}],
                    "has_more": False,
                    "last_id": "proj_example",
                },
            )
        raise AssertionError(f"unexpected {request.url}")

    return seen, respond


async def test_an_openai_admin_key_reads_month_spend_per_key() -> None:
    """Spend sums every bucket; each key's share is found by its last four."""
    costs = {
        "object": "page",
        "has_more": False,
        "data": [
            _cost_bucket(0, [("key_agent", 26.321564999999998), ("key_grader", 0.0)]),
            _cost_bucket(1, [("key_agent", 26.57), ("key_grader", 1.25)]),
            _cost_bucket(2, [(None, 0.5)]),
        ],
    }
    keys = [_project_key("key_agent", "yW8A"), _project_key("key_grader", "LLsA")]
    seen, respond = _openai_admin_handler(costs, keys)
    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY, "sk-admin-x", http=http
        )
    from ge_core.credentials.usage import KeySpend

    assert read.status is UsageStatus.OK
    assert read.spent == UsageBalance("54.64", "USD", "spent this month")
    assert read.detail == "OpenAI reports spend, not a balance."
    assert read.key_spend == (
        KeySpend("LLsA", UsageBalance("1.25", "USD", "spent this month")),
        KeySpend("yW8A", UsageBalance("52.89", "USD", "spent this month")),
    )
    costs_request = seen[0]
    assert costs_request.url.params["group_by"] == "api_key_id"
    assert costs_request.url.params["limit"] == "31"
    month = datetime.fromtimestamp(int(costs_request.url.params["start_time"]), UTC)
    assert (month.day, month.hour, month.minute) == (1, 0, 0)
    assert costs_request.headers["authorization"] == "Bearer sk-admin-x"


async def test_two_org_keys_with_one_last_four_are_not_told_apart() -> None:
    """Keys sharing a last four get no spend, rather than one getting the other's."""
    costs = {
        "object": "page",
        "has_more": False,
        "data": [_cost_bucket(0, [("a", 3.0)])],
    }
    keys = [_project_key("a", "AAAA"), _project_key("b", "AAAA")]
    _seen, respond = _openai_admin_handler(costs, keys)
    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY, "sk-admin-x", http=http
        )
    from ge_core.credentials.usage import KeySpend

    assert read.key_spend == (KeySpend("AAAA", None),)


async def test_openai_key_pages_are_followed_to_the_last() -> None:
    """A key list on several pages is read through `last_id` until `has_more` ends."""
    costs = {"object": "page", "has_more": False, "data": []}
    keys = [_project_key(f"k{i}", f"T{i:03d}") for i in range(5)]
    seen, respond = _openai_admin_handler(costs, keys, key_pages=3)
    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY, "sk-admin-x", http=http
        )
    assert len(read.key_spend) == 5
    assert sum(1 for r in seen if r.url.path.endswith("/api_keys")) == 3


async def test_costs_with_more_pages_are_not_a_partial_month() -> None:
    """A month never needs a second costs page; one that claims to is not summed."""
    costs = {
        "object": "page",
        "has_more": True,
        "data": [_cost_bucket(0, [("a", 1.0)])],
    }
    _seen, respond = _openai_admin_handler(costs, [])
    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY, "sk-admin-x", http=http
        )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.spent is None


async def test_a_project_key_cannot_read_org_costs() -> None:
    """OpenAI refuses a non-admin key saved as admin, and the row says so."""

    def respond(request: httpx.Request) -> httpx.Response:
        """OpenAI's refusal of a project key on an admin route."""
        return httpx.Response(401, json={"error": {"message": "Missing scopes"}})

    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY, "sk-proj-x", http=http
        )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.detail == "The provider rejected this credential."


def test_admin_keys_are_offered_only_where_a_reader_exists() -> None:
    """OpenAI has the one admin reader today; Anthropic's needs a probed key first."""
    from ge_core.credentials.usage import ADMIN_KEY_PROVIDERS

    assert frozenset({CredentialProvider.OPENAI}) == ADMIN_KEY_PROVIDERS


def test_a_key_missing_from_the_admin_listing_names_where_it_looked() -> None:
    """The admin read lists active projects only, so the sentence names them."""
    from ge_core.credentials.usage import KeySpend, assigned_key_read

    spent = UsageBalance("1.00", "USD", "spent this month")
    admin = UsageRead(UsageStatus.OK, "", key_spend=(KeySpend("AAAA", spent),))

    read = assigned_key_read("ZZZZ", "oai_admin", admin)

    assert read.status is UsageStatus.UNSUPPORTED
    assert (
        read.detail == "This key is not in an active project under admin key oai_admin."
    )


async def test_a_failure_after_an_ordinary_event_is_still_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a `rejected` event keeps a failed turn's events; a reset stream does not."""

    class _Info:
        """An ordinary five-hour status, before the stream breaks."""

        status = "allowed"
        rate_limit_type = "five_hour"
        utilization = 0.25
        resets_at = 1794560400
        overage_status = None
        overage_resets_at = None
        overage_disabled_reason = None

    class _Message:
        """The Agent SDK message carrying that event."""

        rate_limit_info = _Info()

    async def broken(prompt: str, env: dict[str, str], cwd: str) -> object:
        """Yield one ordinary event, then lose the connection."""
        del prompt, env, cwd
        yield _Message()
        raise RuntimeError("connection reset")

    monkeypatch.setattr("ge_core.credentials.usage._sdk_query", broken)
    async with _client(_no_http) as http:
        read = await read_usage(
            CredentialProvider.ANTHROPIC,
            CredentialKind.OAUTH_SUBSCRIPTION,
            TOKEN,
            http=http,
        )
    assert read.status is UsageStatus.UNAVAILABLE
    assert read.detail == "The provider did not answer."


def test_money_chips_stop_at_the_cent_and_never_overstate_what_is_left() -> None:
    """Live 2026-11-11 showed `spent 250.11845531 USD`; spend rounds, balance floors."""
    key = parse_openrouter_key(
        {"data": {"usage": 250.11845531, "limit": None, "limit_remaining": None}}
    )
    wallet = parse_cheaperinference_balance(
        {"available_usd": "9.999", "currency": "USD"}
    )

    assert key.spent == UsageBalance("250.12", "USD", "spent")
    assert wallet.balance == UsageBalance("9.99", "USD", "available")


def _stated_balance_handler(
    month: dict, since_pages: list[dict]
) -> tuple[list[httpx.Request], object]:
    """The admin routes, with costs at `limit=180` answered one page per cursor."""
    seen, admin = _openai_admin_handler(month, [_project_key("key_a", "AAAA")])

    def respond(request: httpx.Request) -> httpx.Response:
        """A spend-since page by its `page` cursor; other routes as the admin key."""
        if request.url.params.get("limit") == "180":
            seen.append(request)
            cursor = request.url.params.get("page")
            index = 0 if cursor is None else int(cursor.removeprefix("page_")) + 1
            return httpx.Response(200, json=since_pages[index])
        return admin(request)

    return seen, respond


def _costs_page(buckets: list[dict], *, cursor: int | None) -> dict:
    """One page of `/organization/costs` as the 75-day probe recorded it."""
    return {
        "object": "page",
        "data": buckets,
        "has_more": cursor is not None,
        "next_page": None if cursor is None else f"page_{cursor}",
    }


async def test_a_stated_balance_is_the_amount_less_spend_since_over_every_page() -> (
    None
):
    """The estimate reads spend from the day after the entry, following `next_page`."""
    month = {"object": "page", "data": [_cost_bucket(0, [("key_a", 1.0)])]}
    pages = [
        _costs_page(
            [_cost_bucket(1, [(None, 2.5)]), _cost_bucket(2, [(None, 1.25)])], cursor=0
        ),
        _costs_page([_cost_bucket(3, [(None, 0.75)])], cursor=None),
    ]
    seen, respond = _stated_balance_handler(month, pages)
    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENAI,
            CredentialKind.ADMIN_KEY,
            "sk-admin-key",
            http=http,
            stated=StatedBalance(Decimal("50"), date(2026, 11, 1)),
        )
    assert read.balance == UsageBalance("45.5", "USD", "estimated left")
    assert read.spent == UsageBalance("1", "USD", "spent this month")
    assert (
        "Estimate: 50 USD entered for Nov 1, less 4.5 USD spent since Nov 2."
        in read.detail
    )
    since = [r for r in seen if r.url.params.get("limit") == "180"]
    assert since[0].url.params["start_time"] == str(
        int(datetime(2026, 11, 2, tzinfo=UTC).timestamp())
    )
    assert "page" not in since[0].url.params
    assert since[1].url.params["page"] == "page_0"


def test_a_balance_spent_past_its_amount_says_to_enter_a_new_one() -> None:
    """Spend over the entered amount leaves zero, and the row says to re-enter."""
    read = stated_balance_read(
        UsageRead(UsageStatus.OK, "OpenAI reports spend, not a balance."),
        StatedBalance(Decimal("10"), date(2026, 11, 1)),
        Decimal("12.345"),
    )
    assert read.balance == UsageBalance("0", "USD", "estimated left")
    assert "less 12.35 USD spent since Nov 2." in read.detail
    assert "That balance is used up." in read.detail


async def test_a_balance_entered_today_reads_no_spend_since() -> None:
    """The entered day is not subtracted, so a balance read today asks for nothing."""
    month = {"object": "page", "data": [_cost_bucket(0, [("key_a", 1.0)])]}
    seen, respond = _stated_balance_handler(month, [])
    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENAI,
            CredentialKind.ADMIN_KEY,
            "sk-admin-key",
            http=http,
            stated=StatedBalance(Decimal("20.07"), datetime.now(UTC).date()),
        )
    assert read.balance == UsageBalance("20.07", "USD", "estimated left")
    assert not [r for r in seen if r.url.params.get("limit") == "180"]


async def test_a_failed_spend_since_read_keeps_the_month_spend() -> None:
    """A refused second read names the failed estimate and keeps the month read."""
    month = {"object": "page", "data": [_cost_bucket(0, [("key_a", 1.0)])]}
    _seen, admin = _stated_balance_handler(month, [])

    def respond(request: httpx.Request) -> httpx.Response:
        """A 500 on the spend-since read; the month routes answer as usual."""
        if request.url.params.get("limit") == "180":
            return httpx.Response(500, json={})
        return admin(request)

    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENAI,
            CredentialKind.ADMIN_KEY,
            "sk-admin-key",
            http=http,
            stated=StatedBalance(Decimal("50"), date(2026, 11, 1)),
        )
    assert read.balance is None
    assert read.spent == UsageBalance("1", "USD", "spent this month")
    assert "The estimate failed: The provider answered 500." in read.detail


async def test_a_balance_older_than_openais_cost_history_asks_for_a_new_one() -> None:
    """OpenAI refuses costs older than a year, so the row says so instead of a 400."""
    month = {"object": "page", "data": [_cost_bucket(0, [("key_a", 1.0)])]}
    seen, admin = _stated_balance_handler(month, [])
    refusals: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """The 400 the 2026-11-11 probe recorded for a start more than a year back."""
        if request.url.params.get("limit") == "180":
            refusals.append(request)
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Usage and cost data are available for the past "
                        "year. Earliest supported start date: 2025-11-11 (UTC).",
                        "type": "invalid_request_error",
                    }
                },
            )
        return admin(request)

    read_on = datetime.now(UTC).date() - timedelta(days=800)
    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENAI,
            CredentialKind.ADMIN_KEY,
            "sk-admin-key",
            http=http,
            stated=StatedBalance(Decimal("50"), read_on),
        )

    assert refusals == []
    assert read.balance is None
    assert "OpenAI keeps costs for the past year only" in read.detail
    del seen


@pytest.mark.parametrize("read_on", ["ten days ahead", date(9999, 12, 31)])
async def test_a_balance_day_still_to_come_says_so_instead_of_an_estimate(
    read_on: object,
) -> None:
    """A day after tomorrow (UTC) is a mistyped date; the last day must not overflow."""
    on = (
        datetime.now(UTC).date() + timedelta(days=10)
        if read_on == "ten days ahead"
        else read_on
    )
    month = {"object": "page", "data": [_cost_bucket(0, [("key_a", 1.0)])]}
    seen, admin = _stated_balance_handler(month, [])

    async with _client(admin) as http:
        read = await read_usage(
            CredentialProvider.OPENAI,
            CredentialKind.ADMIN_KEY,
            "sk-admin-key",
            http=http,
            stated=StatedBalance(Decimal("50"), on),
        )

    assert read.balance is None
    assert read.spent == UsageBalance("1", "USD", "spent this month")
    assert "has not come yet" in read.detail
    assert not [r for r in seen if r.url.params.get("limit") == "180"]


async def test_a_balance_read_tomorrow_utc_still_estimates() -> None:
    """East of UTC the owner's today is tomorrow (UTC); that day is accepted."""
    month = {"object": "page", "data": [_cost_bucket(0, [("key_a", 1.0)])]}
    _seen, admin = _stated_balance_handler(month, [])
    tomorrow = datetime.now(UTC).date() + timedelta(days=1)

    async with _client(admin) as http:
        read = await read_usage(
            CredentialProvider.OPENAI,
            CredentialKind.ADMIN_KEY,
            "sk-admin-key",
            http=http,
            stated=StatedBalance(Decimal("50"), tomorrow),
        )

    assert read.balance == UsageBalance("50", "USD", "estimated left")


async def test_a_spend_since_cursor_that_comes_back_is_refused() -> None:
    """A cursor followed once and offered again (A, B, A) ends the read, not a loop."""
    month = {"object": "page", "data": [_cost_bucket(0, [("key_a", 1.0)])]}
    pages = [
        _costs_page([_cost_bucket(0, [("key_a", 1.0)])], cursor=0),
        _costs_page([_cost_bucket(0, [("key_a", 1.0)])], cursor=1),
        _costs_page([_cost_bucket(0, [("key_a", 1.0)])], cursor=0),
    ]
    _seen, admin = _stated_balance_handler(month, pages)
    since: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Stop a looping read after six pages, so a failure cannot hang the test."""
        if request.url.params.get("limit") == "180":
            since.append(request)
            if len(since) > 6:
                return httpx.Response(500, json={})
        return admin(request)

    async with _client(respond) as http:
        read = await read_usage(
            CredentialProvider.OPENAI,
            CredentialKind.ADMIN_KEY,
            "sk-admin-key",
            http=http,
            stated=StatedBalance(
                Decimal("50"), datetime.now(UTC).date() - timedelta(days=30)
            ),
        )

    assert len(since) == 3
    assert "The estimate failed: unexpected usage response" in read.detail


def test_every_admin_key_reader_can_carry_a_stated_balance() -> None:
    """Settings offers a balance on every admin key, so each has a spend-since read."""
    admin = {key for key in USAGE_READERS if key[1] is CredentialKind.ADMIN_KEY}
    assert admin == set(SPEND_SINCE_READERS)
