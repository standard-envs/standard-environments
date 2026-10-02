"""The measured rule `agy` slugs are validated by (ticket 462).

These assert the *rule*, not a restated model list. A test that pinned the
current slugs would pass whether or not `agy models` had ever actually been
queried -- exactly the failure a frozen list produced: it went stale the day
the account picked up Gemini 3.8 and dropped 3.5. The live parse itself is
covered in ``test_cli_listing.py`` (``parse_tab_separated``), against the
real body recorded on the main VM.
"""

from __future__ import annotations

import pytest

from ge_core.models.model_shapes import agy_model_efforts, is_agy_model_id

#: Efforts `agy --effort` will parse at all. Anything outside this is
#: rejected before a model is chosen, so it is not a per-slug question.
_EFFORT_VOCABULARY = frozenset({"low", "medium", "high"})


@pytest.mark.parametrize(
    "slug",
    [
        "gemini-3.8-flash-high",
        "gemini-3.1-pro-low",
        "claude-sonnet-4-6",
        "claude-opus-4-6-thinking",
        "gpt-oss-120b-medium",
    ],
)
def test_measured_slug_shapes_are_admitted(slug: str) -> None:
    assert is_agy_model_id(slug)


@pytest.mark.parametrize(
    "value", ["Not_A_Slug", "sk-or-v1-secret", "../../etc/passwd", ""]
)
def test_unshaped_values_are_refused(value: str) -> None:
    assert not is_agy_model_id(value)


def test_a_slugs_effort_matches_the_tier_baked_into_its_name() -> None:
    """The measured rule: effort is a property of the slug, not a free axis.

    `agy` accepts `--effort` only when it repeats what the slug already says
    -- `gemini-3.1-pro-high --effort low` is refused. So a slug ending in a
    tier must accept exactly that tier, and one that does not must accept
    none. This catches a hand-edit that adds an effort the probe never
    confirmed.
    """
    cases = {
        "gemini-3.8-flash-high": {"high"},
        "gemini-3.8-flash-medium": {"medium"},
        "gemini-3.8-flash-low": {"low"},
        "gemini-3.1-pro-high": {"high"},
        "gemini-3.1-pro-low": {"low"},
        "claude-sonnet-4-6": set(),
        "claude-opus-4-6-thinking": set(),
        "gpt-oss-120b-medium": {"medium"},
    }
    for slug, expected in cases.items():
        assert agy_model_efforts(slug) == frozenset(expected), slug


def test_the_claude_slugs_accept_no_effort() -> None:
    """Named explicitly, because it is the asymmetry a reader will doubt.

    Measured 2026-08-26: `--model claude-sonnet-4-6 --effort high` returns
    'invalid model selection ... --effort is not supported for model
    "claude-sonnet-4-6"'.
    """
    assert agy_model_efforts("claude-sonnet-4-6") == frozenset()
    assert agy_model_efforts("claude-opus-4-6-thinking") == frozenset()
    assert agy_model_efforts("gpt-oss-120b-medium") == {"medium"}


def test_efforts_come_from_agys_own_vocabulary() -> None:
    """`--effort` parses only low/medium/high, so nothing else is derivable."""
    for suffix in _EFFORT_VOCABULARY:
        assert agy_model_efforts(f"whatever-tier-{suffix}") == {suffix}
    assert agy_model_efforts("whatever-tier-extreme") == frozenset()


def test_the_provider_row_is_wired_to_the_measured_rule_not_a_list() -> None:
    """Derive-and-compare (138.A/462): the row carries the shape and the
    effort rule, never a second copy of the enumeration."""
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.models.model_providers import MODEL_PROVIDERS, CatalogSource

    row = MODEL_PROVIDERS["agy"]
    assert row.credential_provider is CredentialProvider.ANTIGRAVITY
    assert row.credential_kinds == (CredentialKind.OAUTH_SUBSCRIPTION,)
    assert row.catalog_source is CatalogSource.USER_LISTED
    assert row.frozen_models == ()
    assert row.admits is is_agy_model_id
    assert row.effort_for_slug is agy_model_efforts
    assert row.effort_required is True
    assert row.effort_values == _EFFORT_VOCABULARY
