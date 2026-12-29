"""The first profile submission and the account projection agree on the answers."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm.evaluator import _EvaluatorCompiler

from ge_api.db.tables.identity import User
from ge_api.profile_schemas import PersonNameRead, ProfileRead, ProfileWrite
from ge_api.services.profile import save_profile
from ge_core.ports.identity import Role


@pytest.mark.parametrize(
    ("answers", "building", "heard_about"),
    [
        (
            {"building": "  O'Brien's 評価  ", "heard_about": " Ada "},
            "O'Brien's 評価",
            "Ada",
        ),
        ({"heard_about": "a friend"}, None, "a friend"),
        ({"building": " ", "heard_about": ""}, None, None),
    ],
)
async def test_first_submission_is_private_and_consumes_the_prompt(
    answers: dict[str, str], building: str | None, heard_about: str | None
) -> None:
    """Only a pending account can save, even when both answers are blank."""
    session = AsyncMock()
    saved = User(
        user_id="me",
        role=Role.CONTRIBUTOR,
        first_name="Jo",
        last_name="Lee",
        display_name="Jo Lee",
        github_username="jo",
        building=building,
        heard_about=heard_about,
        onboarding_pending=False,
    )
    session.scalar.side_effect = ["Jo Lee", saved]
    draft = ProfileWrite.model_validate(
        {"first_name": "Jo", "last_name": "Lee", "onboarding": answers}
    )
    await save_profile(session, "me", draft)
    update = session.scalar.await_args_list[1].args[0]
    matches = _EvaluatorCompiler(User).process(update.whereclause)
    for user_id, pending, allowed in (
        ("me", True, True),
        ("me", False, False),
        ("me", None, False),
        ("other", True, False),
    ):
        account = User(user_id=user_id, role=Role.CONTRIBUTOR)
        account.onboarding_pending = pending
        assert bool(matches(account)) is allowed
    values = update.compile(dialect=postgresql.dialect()).params
    assert not {"github_username", "linkedin_url", "website_url"} & values.keys()
    projection = session.execute.await_args.args[0].compile(
        dialect=postgresql.dialect()
    )
    for params in (values, projection.params):
        assert params["building"] == building
        assert params["heard_about"] == heard_about
        assert params["onboarding_pending"] is False


@pytest.mark.parametrize(
    ("field", "typed", "expected"),
    [
        ("github_username", "https://github.com/jo", "jo"),
        ("linkedin_url", "https://linkedin.com/in/jo", "https://linkedin.com/in/jo"),
        ("website_url", "https://jo.example", "https://jo.example"),
        ("website_url", None, None),
    ],
)
async def test_first_submission_updates_only_supplied_links(
    field: str, typed: str | None, expected: str | None
) -> None:
    """A mixed submission can set or clear a link without clearing the others."""
    draft = ProfileWrite.model_validate(
        {
            "first_name": "Jo",
            "last_name": "Lee",
            "onboarding": {"building": "Robotics"},
            field: typed,
        }
    )
    session = AsyncMock()
    session.scalar.side_effect = [
        "Jo Lee",
        User(
            user_id="me",
            role=Role.CONTRIBUTOR,
            first_name="Jo",
            last_name="Lee",
            building="Robotics",
            onboarding_pending=False,
            **{field: expected},
        ),
    ]
    await save_profile(session, "me", draft)
    update = session.scalar.await_args.args[0].compile(dialect=postgresql.dialect())
    links = {"github_username", "linkedin_url", "website_url"}
    assert links.intersection(update.params) == {field}
    assert update.params[field] == expected
    assert update.params["building"] == "Robotics"
    assert update.params["onboarding_pending"] is False


async def test_repeat_submission_returns_the_first_answers() -> None:
    """A stale tab cannot replace an earlier response or send it back to the form."""
    session = AsyncMock()
    stored = User(user_id="me", role=Role.CONTRIBUTOR, first_name="Jo", last_name="Lee")
    stored.building = "Original"
    stored.heard_about = "Ada"
    stored.onboarding_pending = False
    session.scalar.side_effect = ["Jo Lee", None, stored]
    draft = ProfileWrite.model_validate(
        {"first_name": "Jo", "last_name": "Lee", "onboarding": {"building": "Later"}}
    )
    result = await save_profile(session, "me", draft)
    assert result is not None
    own = ProfileRead.model_validate(result).model_dump()
    assert own["building"] == "Original"
    assert own["heard_about"] == "Ada"
    assert own["onboarding_pending"] is False
    assert own["profile_complete"] is True
    public = PersonNameRead.model_validate({**own, "user_id": "me", "name": "Jo Lee"})
    assert set(public.model_dump()) == {"user_id", "name", "role"}
    session.execute.assert_not_awaited()


async def test_no_account_stays_missing_on_submission() -> None:
    """A missed one-time update still distinguishes a missing account from a skip."""
    session = AsyncMock()
    session.scalar.return_value = None
    draft = ProfileWrite.model_validate(
        {"first_name": "Jo", "last_name": "Lee", "onboarding": {}}
    )
    assert await save_profile(session, "gone", draft) is None
    session.execute.assert_not_awaited()
