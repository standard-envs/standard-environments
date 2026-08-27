"""The measured agy enumeration, and what depends on it being measured.

These assert the *shape and provenance* of the record, not a second copy of
the list. A test that restated the 14 slugs would pass whether or not anybody
had ever run `agy models`, which is exactly the failure the record exists to
prevent: the first catalog was inferred from model names and died live on
`invalid model selection ... not recognized as a known model`.
"""

from __future__ import annotations

import pytest

from ge_core.harbor.agy_models import (
    AGY_MODELS,
    ANTIGRAVITY_ROUTE_PREFIX,
    agy_route_names,
)

#: Efforts `agy --effort` will parse at all. Anything outside this is rejected
#: before a model is chosen, so it is not a per-slug question.
_EFFORT_VOCABULARY = frozenset({"low", "medium", "high"})


def test_every_slug_is_unique_and_non_empty() -> None:
    slugs = [model.slug for model in AGY_MODELS]
    assert slugs, "the enumeration is empty; nothing was measured"
    assert len(slugs) == len(set(slugs))
    assert all(slug and not slug.isspace() for slug in slugs)
    assert all(model.display_name for model in AGY_MODELS)


def test_efforts_come_from_agys_own_vocabulary() -> None:
    """`--effort` parses only low/medium/high, so nothing else can be accepted."""
    for model in AGY_MODELS:
        assert model.efforts <= _EFFORT_VOCABULARY, model.slug


def test_a_slugs_effort_matches_the_tier_baked_into_its_name() -> None:
    """The measured rule: effort is a property of the slug, not a free axis.

    `agy` accepts `--effort` only when it repeats what the slug already says --
    `gemini-3.1-pro-high --effort low` is refused. So a slug ending in a tier
    must accept exactly that tier, and one that does not must accept none. This
    catches a hand-edit that adds an effort the probe never confirmed.
    """
    for model in AGY_MODELS:
        suffix = model.slug.rsplit("-", 1)[-1]
        if suffix in _EFFORT_VOCABULARY:
            assert model.efforts == {suffix}, (
                f"{model.slug} names tier {suffix!r} but records {model.efforts}"
            )
        else:
            assert model.efforts == frozenset(), (
                f"{model.slug} names no tier but records {model.efforts}; "
                "agy answers '--effort is not supported for model ...' here"
            )


def test_the_claude_slugs_accept_no_effort() -> None:
    """Named explicitly, because it is the asymmetry a reader will doubt.

    Measured 2026-08-26: `--model claude-sonnet-4-6 --effort high` returns
    'invalid model selection ... --effort is not supported for model
    "claude-sonnet-4-6"'.
    """
    by_slug = {model.slug: model for model in AGY_MODELS}
    assert by_slug["claude-sonnet-4-6"].efforts == frozenset()
    assert by_slug["claude-opus-4-6-thinking"].efforts == frozenset()
    assert by_slug["gpt-oss-120b-medium"].efforts == {"medium"}


def test_routes_are_harbor_shaped_and_derived_from_the_slugs() -> None:
    """Harbor splits on `/` and keeps the tail, so the tail must be the slug."""
    routes = agy_route_names()
    assert len(routes) == len(AGY_MODELS)
    for model, route in zip(AGY_MODELS, routes, strict=True):
        provider, separator, tail = route.partition("/")
        assert separator == "/"
        assert provider == ANTIGRAVITY_ROUTE_PREFIX
        assert tail == model.slug


def test_the_offered_catalog_is_exactly_the_measured_enumeration() -> None:
    """Derive-and-compare: the platform offers what was measured, in that order.

    Repointed at the provider table by 138.A -- the settings catalog it used to
    read was the second copy of this list, and is gone.
    """
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.models.model_providers import MODEL_PROVIDERS

    row = MODEL_PROVIDERS["agy"]
    assert row.credential_provider is CredentialProvider.ANTIGRAVITY
    assert row.credential_kinds == (CredentialKind.OAUTH_SUBSCRIPTION,)
    assert [row.harbor_model_name(model.slug) for model in row.frozen_models] == list(
        agy_route_names()
    )


@pytest.mark.parametrize(
    "family",
    ["gemini", "claude", "gpt-oss"],
)
def test_all_three_families_the_subscription_exposes_are_offered(family: str) -> None:
    """The principal's decision of 2026-08-26, asserted rather than assumed.

    The Claude and GPT-OSS slugs were deliberately withheld while the licensing
    posture was unresearched. The account owner decided to offer them, so a
    silent regression back to Gemini-only should fail here rather than show up
    as a missing option in the picker.
    """
    assert any(model.slug.startswith(family) for model in AGY_MODELS)


def test_the_first_offered_route_is_a_cheap_tier() -> None:
    """The ordering is agy's own, and it is kept for a reason worth checking.

    A client that defaults to `choices[0]` should land on the cheapest tier,
    not the most expensive. Flash leads in agy's own output, so keeping that
    order costs nothing and buys a safe default. A reorder that puts Pro or
    Opus first should have to argue for itself here rather than slip through.
    """
    first = AGY_MODELS[0]
    assert "flash" in first.slug, (
        f"the first offered route is {first.slug!r}; a first-entry-defaulting "
        "client would land on it, so it should be a cheap tier"
    )
