"""Review regressions isolate model setup policy, validation and version bounds."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import seed_comparison_evidence
from test_analyze_board_public import _dataset, _round
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER, _digest
from test_leaderboard_model_groups import _body, _group, _settings, _url

from ge_api.db.tables import Task
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility


async def test_public_model_setup_uses_public_scoring_task_policy(
    client, session, users
):
    """Listed accepted families score publicly without disclosing private versions."""
    dataset, members, _ = await _dataset(session, tasks=3)
    members[0].visibility = TaskVisibility.LISTED
    members[0].state = ReviewState.ACCEPTED
    members[1].visibility = TaskVisibility.PRIVATE
    members[1].state = ReviewState.ACCEPTED
    members[2].visibility = TaskVisibility.SHARED
    members[2].state = ReviewState.DRAFT
    hidden = Task(
        org=members[0].org,
        name=members[0].name,
        version=2,
        digest=_digest("hidden-family-version"),
        archive_digest=_digest("hidden-family-archive"),
        contributor_id=ADMIN,
        title="Private family version",
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(hidden)
    await session.flush()
    await _round(session, members[:1], rewards=(0.75,))
    url = f"/datasets/{dataset}/leaderboard/model-groups"
    for user in (ADMIN, STRANGER):
        settings = await _settings(client, url, user, kind="public")
        assert [task["task_id"] for task in settings["tasks"]] == [
            str(members[0].task_id)
        ]
        assert settings["tasks"][0]["versions"] == [1]
    saved = await client.put(
        f"{url}/settings",
        params={"kind": "public"},
        headers=as_user(ADMIN),
        json=_body(settings, [_group(model_name="gpt-test")]),
    )
    assert saved.status_code == 200, saved.text
    page = await client.get(url, params={"kind": "public"}, headers=as_user(STRANGER))
    assert page.status_code == 200, page.text
    assert page.json()["items"][0]["mean_score"] == 0.75
    for task in members[1:]:
        invalid = _body(saved.json(), [_group(model_name="gpt-test")])
        invalid["task_ids"] = [str(task.task_id)]
        refused = await client.put(
            f"{url}/settings",
            params={"kind": "public"},
            headers=as_user(ADMIN),
            json=invalid,
        )
        assert refused.status_code == 422, refused.text
    assert (await _settings(client, url, ADMIN, kind="public"))[
        "version"
    ] == saved.json()["version"]


@pytest.mark.parametrize(
    "changes",
    [
        {"task_version_from": 3, "task_version_to": 1},
        {"harness_versions": {}},
        {"harness_versions": {"codex": []}},
        {"harness_versions": {"codex": ["1.0.0", "1.0.0"]}},
    ],
)
@pytest.mark.parametrize("audience", ["benchmark", "custom", "public"])
@pytest.mark.parametrize(
    ("method", "suffix"), [("post", "preview"), ("put", "settings")]
)
async def test_invalid_model_rules_preserve_saved_setup(
    client, session, users, changes, audience, method, suffix
):
    """Invalid ranges and harness selections fail before replacing a saved setup."""
    if audience == "benchmark":
        benchmark, _, _ = await seed_comparison_evidence(session)
        url, params, user = _url(benchmark), {}, OWNER
    else:
        dataset, _, _ = await _dataset(session, tasks=1)
        url, params, user = (
            f"/datasets/{dataset}/leaderboard/model-groups",
            {"kind": audience},
            ADMIN,
        )
    settings = await _settings(client, url, user, **params)
    saved = await client.put(
        f"{url}/settings",
        params=params,
        headers=as_user(user),
        json=_body(settings, [_group()]),
    )
    assert saved.status_code == 200, saved.text
    before = saved.json()
    rejected = await getattr(client, method)(
        f"{url}/{suffix}",
        params=params,
        headers=as_user(user),
        json=_body(before, [_group(**changes)]),
    )
    assert rejected.status_code == 422, rejected.text
    assert await _settings(client, url, user, **params) == before


@pytest.mark.parametrize("audience", ["benchmark", "custom", "public"])
@pytest.mark.parametrize(
    ("method", "suffix"), [("post", "preview"), ("put", "settings")]
)
async def test_model_write_routes_require_body_before_dispatch(
    client, users, monkeypatch, audience, method, suffix
):
    """FastAPI rejects absent preview/save bodies before the fixed-mode dispatcher."""
    from ge_api.routers import leaderboard_model_groups

    async def forbidden(*args, **kwargs):
        """Reject any attempt to dispatch a write without its required body."""
        raise AssertionError("missing body reached model dispatcher")

    monkeypatch.setattr(leaderboard_model_groups, "_operation", forbidden)
    owner = "custom-benchmarks" if audience == "benchmark" else "datasets"
    response = await getattr(client, method)(
        f"/{owner}/{uuid4()}/leaderboard/model-groups/{suffix}",
        headers=as_user(OWNER),
        params={} if audience == "benchmark" else {"kind": audience},
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body"]


async def test_model_task_version_range_excludes_otherwise_matching_evidence(
    client, session, users
):
    """Changing only the range removes matching model/reasoning/harness rounds."""
    benchmark, _, _ = await seed_comparison_evidence(session)
    url = _url(benchmark)
    settings = await _settings(client, url)
    groups = [
        _group("Only v1", task_version_from=1, task_version_to=1),
        _group("Only v2", task_version_from=2, task_version_to=2),
    ]
    response = await client.post(
        f"{url}/preview", headers=as_user(OWNER), json=_body(settings, groups)
    )
    assert response.status_code == 200, response.text
    rows = {row["model_group_name"]: row for row in response.json()["items"]}
    assert rows["Only v1"]["completed_rounds"] == 1
    assert rows["Only v1"]["mean_score"] == 0.2
    assert {e["task_version"] for e in rows["Only v1"]["evidence"]} == {1}
    assert rows["Only v2"]["completed_rounds"] == 2
    assert rows["Only v2"]["mean_score"] == pytest.approx(0.7)
    assert {e["task_version"] for e in rows["Only v2"]["evidence"]} == {2}


async def test_evidence_fingerprint_is_compact_and_tracks_live_authorized_changes(
    session, users, monkeypatch
):
    """A bounded SQL digest changes for regrades, new evidence and viewer privacy."""
    from test_analyze_board import _scored
    from test_custom_benchmark_leaderboard import _launch
    from test_custom_benchmark_rounds_api import _trial
    from test_leaderboard_model_refresh import _settings as store_settings

    from ge_api.db.tables import Trial, TrialReward
    from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
    from ge_api.services import leaderboard_model_groups as groups
    from ge_api.testing import drain_score_queue
    from ge_core.ports.identity import Principal, Role

    benchmark, tasks, _ = await _scored(session)
    await drain_score_queue(session, rebuild=False)
    _, context = await store_settings(session, benchmark, tasks)
    scalar = session.scalar
    returned = []

    async def compact(statement, *args, **kwargs):
        """Record the scalar crossing the database boundary for the evidence digest."""
        result = await scalar(statement, *args, **kwargs)
        if "sha256" in str(statement):
            returned.append(result)
        return result

    monkeypatch.setattr(session, "scalar", compact)
    first = await groups._fingerprint(session, context)
    assert len(returned) == 1 and len(returned[0]) == 64
    assert isinstance(returned[0], str)
    trial = await session.scalar(sa.select(Trial).limit(1))
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trial.trial_id)
        .values(value=0.17)
    )
    await drain_score_queue(session, rebuild=False)
    regraded = await groups._fingerprint(session, context)
    assert regraded != first
    run = await _launch(session, benchmark, tasks, tasks)
    _, added = await _trial(session, run, tasks[0], reward=0.35)
    await drain_score_queue(session, rebuild=False)
    new_evidence = await groups._fingerprint(session, context)
    assert new_evidence != regraded
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    await session.flush()
    reader = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        benchmark,
        can_edit=False,
    )
    shared = await groups.model_group_context(session, reader)
    assert await groups._fingerprint(session, shared) == new_evidence
    added.owner_only = True
    await session.flush()
    assert await groups._fingerprint(session, shared) == regraded
    assert await groups._fingerprint(session, context) == new_evidence
