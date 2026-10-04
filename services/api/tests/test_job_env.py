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
