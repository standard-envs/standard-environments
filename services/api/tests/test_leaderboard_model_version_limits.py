"""Model-group task versions fit the integer column used by evidence queries."""

import httpx
import pytest
from custom_benchmark_leaderboard_support import _launch
from custom_benchmark_rounds_api_support import ADMIN, OWNER, _benchmark, _trial
from leaderboard_model_groups_support import _body, _group, _settings, _url
from pydantic import ValidationError
from test_analyze_board_public import _dataset, _round

from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.testing import as_user

MAX_TASK_VERSION = 2_147_483_647


@pytest.mark.parametrize("field", ["task_version_from", "task_version_to"])
@pytest.mark.parametrize("value", [-1, 0, MAX_TASK_VERSION + 1, 10**30])
def test_model_task_version_rejects_values_outside_column_range(field, value):
    """Both boundaries reject nonpositive and out-of-column-range integers."""
    with pytest.raises(ValidationError) as raised:
        LeaderboardModelSettingsWrite.model_validate(
            {"version": "current", "task_ids": [], "groups": [_group(**{field: value})]}
        )
    error = raised.value.errors()[0]
    assert error["loc"] == ("groups", 0, field)
    assert error["type"] == ("greater_than_equal" if value < 1 else "less_than_equal")


@pytest.mark.parametrize("field", ["task_version_from", "task_version_to"])
@pytest.mark.parametrize("value", [1, MAX_TASK_VERSION])
def test_model_task_version_accepts_column_range_edges(field, value):
    """The complete positive PostgreSQL integer range remains available."""
    body = {
        "version": "current",
        "task_ids": [],
        "groups": [_group(**{field: value})],
    }
    assert (
        LeaderboardModelSettingsWrite.model_validate(body).model_dump(mode="json")
        == body
    )


async def _scored_owner(session, audience):
    """Seed one version-one scored task using production-shaped run fixtures."""
    if audience == "benchmark":
        benchmark, tasks = await _benchmark(session, 1)
        run = await _launch(session, benchmark, tasks, tasks)
        await _trial(session, run, tasks[0], reward=1)
        return _url(benchmark), {}, OWNER, _group()
    dataset, tasks, _ = await _dataset(session, tasks=1)
    await _round(session, tasks, rewards=(1,))
    return (
        f"/datasets/{dataset}/leaderboard/model-groups",
        {"kind": audience},
        ADMIN if audience == "public" else OWNER,
        _group(model_name="gpt-test"),
    )


@pytest.mark.parametrize("audience", ["benchmark", "custom", "public"])
@pytest.mark.parametrize(
    ("method", "suffix"), [("post", "preview"), ("put", "settings")]
)
@pytest.mark.parametrize("field", ["task_version_from", "task_version_to"])
async def test_oversized_task_versions_reject_before_operation_and_preserve_settings(
    client, session, users, monkeypatch, audience, method, suffix, field
):
    """All six routes reject either oversized bound before operation dispatch."""
    from ge_api.routers import leaderboard_model_groups

    url, params, user, group = await _scored_owner(session, audience)
    settings = await _settings(client, url, user, **params)
    saved = await client.put(
        f"{url}/settings",
        headers=as_user(user),
        params=params,
        json=_body(settings, [group]),
    )
    assert saved.status_code == 200, saved.text
    before = saved.json()
    page = await client.get(url, headers=as_user(user), params=params)
    assert page.status_code == 200, page.text
    assert page.json()["items"][0]["mean_score"] == 1

    async def forbidden(*args, **kwargs):
        """Fail if invalid input reaches operation dispatch or SQL execution."""
        raise AssertionError("oversized task version reached operation or database")

    invalid = {**group, field: MAX_TASK_VERSION + 1}
    with monkeypatch.context() as patch:
        # The request fixture projects score queues before yielding its session.
        # Suppress that unrelated worker simulation for the rejection assertion.
        patch.setitem(session.info, "score_projector", False)
        patch.setattr(leaderboard_model_groups, "_operation", forbidden)
        patch.setattr(session, "execute", forbidden)
        rejected = await getattr(client, method)(
            f"{url}/{suffix}",
            headers=as_user(user),
            params=params,
            json=_body(before, [invalid]),
        )
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["detail"] == [
        {
            "loc": ["body", "groups", 0, field],
            "type": "less_than_equal",
            "msg": f"Input should be less than or equal to {MAX_TASK_VERSION}",
        }
    ]
    assert await _settings(client, url, user, **params) == before
    after = await client.get(url, headers=as_user(user), params=params)
    assert after.status_code == 200, after.text
    assert after.json() == page.json()


@pytest.mark.parametrize(
    ("method", "suffix"), [("post", "preview"), ("put", "settings")]
)
async def test_real_oversized_version_requests_keep_saved_page_readable(
    api_app, client, session, users, method, suffix
):
    """Real dispatch rejects overflow and preserves readable saved pages."""
    url, params, user, group = await _scored_owner(session, "benchmark")
    settings = await _settings(client, url, user, **params)
    saved = await client.put(
        f"{url}/settings", headers=as_user(user), json=_body(settings, [group])
    )
    assert saved.status_code == 200, saved.text
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as raw:
        rejected = await getattr(raw, method)(
            f"{url}/{suffix}",
            headers=as_user(user),
            json=_body(
                saved.json(), [{**group, "task_version_to": MAX_TASK_VERSION + 1}]
            ),
        )
        page = await raw.get(url, headers=as_user(user))
    print(
        f"real overflow {method} {suffix}: request={rejected.status_code}, "
        f"saved GET={page.status_code}"
    )
    assert rejected.status_code == 422, rejected.text
    assert page.status_code == 200, page.text
    assert page.json()["items"][0]["mean_score"] == 1
    assert await _settings(client, url, user) == saved.json()


@pytest.mark.parametrize("audience", ["benchmark", "custom", "public"])
@pytest.mark.parametrize("lower", [1, MAX_TASK_VERSION])
async def test_largest_legal_version_bound_previews_saves_and_scores(
    client, session, users, audience, lower
):
    """Maximum legal bounds bind safely while version-one evidence keeps its score."""
    url, params, user, group = await _scored_owner(session, audience)
    settings = await _settings(client, url, user, **params)
    group.update(task_version_from=lower, task_version_to=MAX_TASK_VERSION)
    body = _body(settings, [group])
    preview = await client.post(
        f"{url}/preview", headers=as_user(user), params=params, json=body
    )
    assert preview.status_code == 200, preview.text
    row = preview.json()["items"][0]
    assert row["completed_rounds"] == (1 if lower == 1 else 0)
    assert row["mean_score"] == (1 if lower == 1 else None)
    assert {item["task_version"] for item in row["evidence"]} == (
        {1} if lower == 1 else set()
    )
    saved = await client.put(
        f"{url}/settings", headers=as_user(user), params=params, json=body
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["groups"] == [group]
    assert await _settings(client, url, user, **params) == saved.json()
    page = await client.get(url, headers=as_user(user), params=params)
    assert page.status_code == 200, page.text
    # Every audience's saved setup is stored, personal ones too.
    assert page.json()["computed_at"] is not None
    assert preview.json()["computed_at"] is None
    assert {**page.json(), "computed_at": None} == preview.json()
