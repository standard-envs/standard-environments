"""`build_job_env` selector validation -- no DB required (101, 022, 425)."""

from __future__ import annotations

import pytest

from ge_api.services.job_env import JobEnvRefused, build_job_env


def test_cheaperinference_judge_route_is_an_approved_job_env() -> None:
    """425: the row flip's REWARDKIT_JUDGE shape reaches submission's gate."""
    rows = build_job_env({"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"})
    assert {row.name: row.value for row in rows} == {
        "REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"
    }


def test_cheaperinference_judge_route_refuses_an_unwrapped_value() -> None:
    """The bare `cheaperinference/<slug>` shape litellm cannot route (425
    finding): only the `openai/`-wrapped route is an approved selector."""
    with pytest.raises(JobEnvRefused, match="not an approved selector"):
        build_job_env({"REWARDKIT_JUDGE": "cheaperinference/glm-5.3-flash"})


def test_cheaperinference_judge_route_refuses_a_leaked_secret_shape() -> None:
    with pytest.raises(JobEnvRefused, match="not an approved selector"):
        build_job_env({"REWARDKIT_JUDGE": "openai/cheaperinference/sk-leak"})


def test_cheaperinference_judge_route_never_pairs_with_rewardkit_model() -> None:
    """A provider-route judge names its model in REWARDKIT_JUDGE itself;
    REWARDKIT_MODEL is reviewed only for the CLI judges (job_env.py)."""
    with pytest.raises(JobEnvRefused, match="unsupported selector combination"):
        build_job_env(
            {
                "REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash",
                "REWARDKIT_MODEL": "glm-5.3-flash",
            }
        )


def test_a_refused_judge_level_names_every_level_selector_rule() -> None:
    """A routed level beside a CLI judge is refused with the rules for each selector."""
    with pytest.raises(JobEnvRefused) as refused:
        build_job_env(
            {
                "REWARDKIT_JUDGE": "claude-code",
                "REWARDKIT_MODEL": "claude-haiku-5-5",
                "REWARDKIT_JUDGE_EFFORT": "medium",
            }
        )
    message = str(refused.value)
    assert "unsupported selector combination: REWARDKIT_JUDGE_EFFORT;" in message
    assert "CLAUDE_CODE_MODEL_EFFORT=" in message
    assert "REWARDKIT_JUDGE_EFFORT sets a provider LLM judge's level" in message


_AGY_CASES = [
    ("gemini-3.8-flash", "high", True),
    ("gemini-3.8-flash", None, False),
    ("gemini-3.8-flash-low", "low", True),
    ("gemini-3.8-flash-low", "high", False),
    ("claude-sonnet-4-6", None, True),
    ("claude-sonnet-4-6", "high", False),
]


def _agy_env(model: str, effort: str | None) -> dict[str, str]:
    """An agy judge mapping for `model`, with `effort` when given."""
    env = {"REWARDKIT_JUDGE": "agy", "REWARDKIT_MODEL": model}
    return env | ({"AGY_MODEL_EFFORT": effort} if effort is not None else {})


@pytest.mark.parametrize(("model", "effort", "admitted"), _AGY_CASES)
def test_the_selector_pairs_an_agy_judge_model_with_its_tier(
    model: str, effort: str | None, admitted: bool
) -> None:
    """Probe 2026-10-02: a base needs `--effort`; an earlier suffixed slug keeps its."""
    if admitted:
        build_job_env(_agy_env(model, effort))
    else:
        with pytest.raises(JobEnvRefused):
            build_job_env(_agy_env(model, effort))


@pytest.mark.parametrize(("model", "effort", "admitted"), _AGY_CASES)
def test_the_database_pairs_an_agy_judge_model_with_its_tier(
    migrated_database: str, model: str, effort: str | None, admitted: bool
) -> None:
    """The `enforce_job_env_complete_mapping` trigger agrees with the selector."""
    from uuid import uuid4

    import sqlalchemy as sa

    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    job_id = uuid4()

    def write() -> None:
        """One pending job carrying the mapping, committed as the API commits it."""
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions (job_id, status, harbor_job_config) "
                    "VALUES (:job_id, 'pending', '{}'::jsonb)"
                ),
                {"job_id": job_id},
            )
            for name, value in _agy_env(model, effort).items():
                connection.execute(
                    sa.text(
                        "INSERT INTO job_env (job_id, name, value) "
                        "VALUES (:job_id, :name, :value)"
                    ),
                    {"job_id": job_id, "name": name, "value": value},
                )

    try:
        if admitted:
            write()
        else:
            with pytest.raises(sa.exc.IntegrityError, match="AGY_MODEL_EFFORT"):
                write()
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :job_id"),
                {"job_id": job_id},
            )
        engine.dispose()


@pytest.mark.parametrize(
    "selector",
    [
        "openai/byok/anthropic/claude-opus-5-5",
        "openai/byok/openrouter/anthropic/claude-opus-5-5",
        "openai/byok/cheaperinference/glm-5.3-flash",
    ],
)
def test_the_request_schema_admits_every_saved_key_judge(selector: str) -> None:
    """The request schema admits every own-key judge selector unchanged."""
    from ge_api.schemas import JobEnvSelectors

    mapping = JobEnvSelectors.from_mapping({"REWARDKIT_JUDGE": selector}).as_mapping()

    assert mapping == {"REWARDKIT_JUDGE": selector}


def test_the_request_schema_refuses_a_saved_key_judge_the_gateway_cannot_serve() -> (
    None
):
    """An own-key route for a provider without an upstream row fails validation."""
    from pydantic import ValidationError

    from ge_api.schemas import JobEnvSelectors

    with pytest.raises(ValidationError):
        JobEnvSelectors.from_mapping(
            {"REWARDKIT_JUDGE": "openai/byok/google/gemini-3.1-pro"}
        )


LEGACY_JUDGE = {"REWARDKIT_JUDGE": "openrouter/anthropic/claude-opus-4.7"}


def test_a_typed_openrouter_judge_with_a_key_takes_the_gateway_when_it_is_on() -> None:
    """A typed OpenRouter judge named with a key moves to its own-key route."""
    from uuid import uuid4

    from ge_api.services.jobs import _judge_key_through_gateway

    assert _judge_key_through_gateway(
        LEGACY_JUDGE, judge_credential_id=uuid4(), gateway_on=True
    ) == {"REWARDKIT_JUDGE": "openai/byok/openrouter/anthropic/claude-opus-4.7"}


def test_a_platform_cheaperinference_judge_with_a_key_takes_the_own_key_route() -> None:
    """Codex on PR 1703: a key named beside the platform route is the caller's key."""
    from uuid import uuid4

    from ge_api.services.jobs import _judge_key_through_gateway

    assert _judge_key_through_gateway(
        {"REWARDKIT_JUDGE": "openai/cheaperinference/glm-5.3-flash"},
        judge_credential_id=uuid4(),
        gateway_on=True,
    ) == {"REWARDKIT_JUDGE": "openai/byok/cheaperinference/glm-5.3-flash"}


def test_an_own_key_judge_route_is_left_as_it_is() -> None:
    """A selector that is already an own-key route is not rewritten."""
    from uuid import uuid4

    from ge_api.services.jobs import _judge_key_through_gateway

    for judge in (
        "openai/byok/openrouter/anthropic/claude-opus-4.7",
        "openai/byok/anthropic/claude-haiku-5-5",
    ):
        assert _judge_key_through_gateway(
            {"REWARDKIT_JUDGE": judge}, judge_credential_id=uuid4(), gateway_on=True
        ) == {"REWARDKIT_JUDGE": judge}


@pytest.mark.parametrize(
    ("has_key", "gateway_on"), [(True, False), (False, True), (False, False)]
)
def test_a_typed_openrouter_judge_stays_put_without_a_key_or_a_gateway(
    has_key: bool, gateway_on: bool
) -> None:
    """Without both a key and own-key routing, the typed route is kept."""
    from uuid import uuid4

    from ge_api.services.jobs import _judge_key_through_gateway

    assert (
        _judge_key_through_gateway(
            LEGACY_JUDGE,
            judge_credential_id=uuid4() if has_key else None,
            gateway_on=gateway_on,
        )
        == LEGACY_JUDGE
    )


def test_other_judges_are_left_alone_on_the_way_to_the_gateway() -> None:
    """A CLI judge, or no env at all, passes through unchanged."""
    from uuid import uuid4

    from ge_api.services.jobs import _judge_key_through_gateway

    codex = {"REWARDKIT_JUDGE": "codex"}
    assert (
        _judge_key_through_gateway(codex, judge_credential_id=uuid4(), gateway_on=True)
        == codex
    )
    assert (
        _judge_key_through_gateway(None, judge_credential_id=uuid4(), gateway_on=True)
        is None
    )


#: Each judge level selector, with the judge it belongs to and one it does not.
_LEVEL_CASES = [
    (
        {"REWARDKIT_JUDGE": "openrouter/openai/gpt-6-luna"},
        "REWARDKIT_JUDGE_EFFORT",
        True,
    ),
    (
        {"REWARDKIT_JUDGE": "openai/byok/anthropic/claude-opus-5-5"},
        "REWARDKIT_JUDGE_EFFORT",
        True,
    ),
    (
        {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-6-luna"},
        "REWARDKIT_JUDGE_EFFORT",
        False,
    ),
    (
        {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "claude-opus-5-5"},
        "CLAUDE_CODE_MODEL_EFFORT",
        True,
    ),
    (
        {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-6-luna"},
        "CLAUDE_CODE_MODEL_EFFORT",
        False,
    ),
    ({"REWARDKIT_JUDGE": "openrouter/openai/gpt-6-luna"}, "CODEX_MODEL_EFFORT", False),
    # A self-hosted endpoint's frozen reasoning is its level; the launch sets none.
    (
        {"REWARDKIT_JUDGE": "openai/sh-1a2b3c4d-gemma-4-2b"},
        "REWARDKIT_JUDGE_EFFORT",
        False,
    ),
]


@pytest.mark.parametrize(("judge", "selector", "admitted"), _LEVEL_CASES)
def test_a_judge_level_pairs_with_its_own_judge_only(
    judge: dict[str, str], selector: str, admitted: bool
) -> None:
    """A judge's level selector is admitted beside that judge, refused elsewhere."""
    env = {**judge, selector: "high"}
    if admitted:
        build_job_env(env)
    else:
        with pytest.raises(JobEnvRefused):
            build_job_env(env)


@pytest.mark.parametrize(("judge", "selector", "admitted"), _LEVEL_CASES)
def test_the_database_pairs_a_judge_level_with_its_own_judge_only(
    migrated_database: str, judge: dict[str, str], selector: str, admitted: bool
) -> None:
    """The CHECK and `enforce_job_env_complete_mapping` agree with the selector."""
    from uuid import uuid4

    import sqlalchemy as sa

    engine = sa.create_engine(migrated_database.replace("+asyncpg", "+psycopg"))
    job_id = uuid4()

    def write() -> None:
        """One pending job carrying the mapping, committed as the API commits it."""
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO job_submissions (job_id, status, harbor_job_config) "
                    "VALUES (:job_id, 'pending', '{}'::jsonb)"
                ),
                {"job_id": job_id},
            )
            for name, value in {**judge, selector: "high"}.items():
                connection.execute(
                    sa.text(
                        "INSERT INTO job_env (job_id, name, value) "
                        "VALUES (:job_id, :name, :value)"
                    ),
                    {"job_id": job_id, "name": name, "value": value},
                )

    try:
        if admitted:
            write()
        else:
            with pytest.raises(sa.exc.IntegrityError, match=selector):
                write()
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM job_submissions WHERE job_id = :job_id"),
                {"job_id": job_id},
            )
        engine.dispose()


def test_a_regrade_that_picks_a_judge_gets_medium_and_an_inherited_one_does_not() -> (
    None
):
    """Retries and regrades keep the judge rows they stored; a new pick takes medium."""
    from ge_api.db.tables import JobEnv
    from ge_api.services.jobs import regrade_env

    stored = [
        JobEnv(name="REWARDKIT_JUDGE", value="codex"),
        JobEnv(name="REWARDKIT_MODEL", value="gpt-5.6-sol"),
    ]
    kept = {row.name: row.value for row in regrade_env(stored, None)}
    picked = {
        row.name: row.value
        for row in regrade_env(
            stored,
            {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "claude-opus-5-5"},
        )
    }

    assert kept == {"REWARDKIT_JUDGE": "codex", "REWARDKIT_MODEL": "gpt-5.6-sol"}
    assert picked == {
        "REWARDKIT_JUDGE": "claude-code",
        "REWARDKIT_MODEL": "claude-opus-5-5",
        "CLAUDE_CODE_MODEL_EFFORT": "medium",
    }
