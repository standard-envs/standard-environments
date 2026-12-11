"""The measured rule `agy` slugs are validated by (ticket 462).

These assert the *rule*, not a restated model list. A test that pinned the
current slugs would pass whether or not `agy models` had ever actually been
queried -- exactly the failure a frozen list produced: it went stale the day
the account picked up Gemini 3.8 and dropped 3.5. The live parse itself is
covered in ``test_cli_listing.py`` (``parse_tab_separated``), against the
real body recorded on the main VM.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_cli_core.models.model_shapes import agy_model_efforts, is_agy_model_id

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
    from ge_cli_core.models.model_providers import MODEL_PROVIDERS, CatalogSource
    from ge_core.models.credential import CredentialKind, CredentialProvider

    row = MODEL_PROVIDERS["agy"]
    assert row.credential_provider is CredentialProvider.ANTIGRAVITY
    assert row.credential_kinds == (CredentialKind.OAUTH_SUBSCRIPTION,)
    assert row.catalog_source is CatalogSource.USER_LISTED
    assert row.frozen_models == ()
    assert row.admits is is_agy_model_id
    assert row.effort_for_slug is agy_model_efforts
    assert row.effort_required is True
    assert row.effort_values == _EFFORT_VOCABULARY


# --- Base model plus --effort (principal 2026-10-02, stack layer 7) ----------

_FIXTURE = Path(__file__).parent / "fixtures" / "agy-models-2026-09-22.tsv"


def test_a_base_takes_one_of_the_measured_tiers() -> None:
    """Probe 2026-10-02 (agy 1.2.14): `--model gemini-3.8-flash --effort high` runs,
    so a tiered family's base takes a tier; a Claude slug still takes none."""
    assert agy_model_efforts("gemini-3.8-flash") == _EFFORT_VOCABULARY
    assert agy_model_efforts("gpt-oss-120b") == _EFFORT_VOCABULARY
    assert agy_model_efforts("claude-sonnet-4-6") == frozenset()
    assert agy_model_efforts("gemini-3.8-flash-low") == {"low"}


def test_the_listing_folds_each_tiered_slug_into_one_base() -> None:
    """The recorded `agy models` output, as the card shows it: one model per base."""
    from ge_cli_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.cli_listing import parse_tab_separated

    models = parse_tab_separated(_FIXTURE.read_bytes(), MODEL_PROVIDERS["agy"])

    assert [(m.provider_model_id, m.display_name, m.efforts) for m in models] == [
        ("gemini-3.8-flash", "Gemini 3.8 Flash", ("high", "medium", "low")),
        ("gemini-3.7-flash", "Gemini 3.7 Flash", ("high", "medium", "low")),
        ("gemini-3.6-flash", "Gemini 3.6 Flash", ("high", "medium", "low")),
        ("gemini-3.1-pro", "Gemini 3.1 Pro", ("high", "low")),
        ("claude-sonnet-4-6", "Claude Sonnet 4.6 (Thinking)", ()),
        ("claude-opus-4-6-thinking", "Claude Opus 4.6 (Thinking)", ()),
        ("gpt-oss-120b", "GPT-OSS 120B", ("medium",)),
    ]
    assert models[0].harbor_model_name == "antigravity/gemini-3.8-flash"
    assert all(m.default_effort is None for m in models)  # agy has no default tier


def test_the_agy_row_binds_reasoning_effort_to_the_catalog() -> None:
    """The codex shape: Harbor's `reasoning_effort` becomes `--effort`, its choices
    the picked model's listed tiers."""
    from ge_cli_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.harbor.launch_options import user_facing_launch_options

    row = MODEL_PROVIDERS["agy"]
    options = {o.name: o for o in user_facing_launch_options("antigravity-cli")}

    assert row.effort_agent_kwarg == "reasoning_effort"
    assert options["reasoning_effort"].catalog_field == "efforts"
    assert set(options["reasoning_effort"].choices) == _EFFORT_VOCABULARY


def test_an_earlier_runs_suffixed_slug_is_named_by_its_base() -> None:
    """Retries and replays of runs launched before the fold still admit."""
    from ge_cli_core.models.model_providers import MODEL_PROVIDERS
    from ge_core.ports.model_gateway import CatalogModel

    row = MODEL_PROVIDERS["agy"]
    base = CatalogModel(
        provider_model_id="gemini-3.1-pro",
        harbor_model_name="antigravity/gemini-3.1-pro",
        display_name="Gemini 3.1 Pro",
        efforts=("high", "low"),
    )

    assert row.legacy_model_names(base) == (
        "antigravity/gemini-3.1-pro-high",
        "antigravity/gemini-3.1-pro-low",
    )
    assert MODEL_PROVIDERS["codex"].legacy_model_names(base) == ()
