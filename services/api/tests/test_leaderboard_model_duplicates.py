"""Model-group duplicate rules stay enforced at every preview and save route."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import ADMIN, OWNER
from leaderboard_groups_support import seed_comparison_evidence
from test_analyze_board_public import _dataset, _round
from test_leaderboard_model_groups import _body, _group, _settings, _url

from ge_api.db.tables import LeaderboardModelGroup, LeaderboardModelSettings
from ge_api.services import leaderboard_model_groups
from ge_api.testing import as_user, drain_score_queue


@pytest.mark.parametrize("collision", ["group_id", "casefolded_name"])
@pytest.mark.parametrize("audience", ["benchmark", "custom", "public"])
@pytest.mark.parametrize(
    ("method", "suffix"), [("post", "preview"), ("put", "settings")]
)
async def test_duplicate_model_groups_reject_and_preserve_settings(
    client, session, users, monkeypatch, collision, audience, method, suffix
):
    """Reject duplicate identities before preview scoring or saved-group writes."""
    if audience == "benchmark":
        benchmark, _versions, _runs = await seed_comparison_evidence(session)
        url, params, user = _url(benchmark), {}, OWNER
        valid_group = _group()
    else:
        dataset, tasks, _families = await _dataset(session, tasks=1)
        await _round(session, tasks, rewards=(0.75,))
        url = f"/datasets/{dataset}/leaderboard/model-groups"
        params = {"kind": audience}
        user = ADMIN if audience == "public" else OWNER
        valid_group = _group(model_name="gpt-test")

    settings = await _settings(client, url, user, **params)
    saved = await client.put(
        f"{url}/settings",
        headers=as_user(user),
        params=params,
        json=_body(settings, [valid_group]),
    )
    assert saved.status_code == 200, saved.text
    before = saved.json()
    await drain_score_queue(session)
    first = before["groups"][0]
    if collision == "group_id":
        duplicate = {**first, "name": f"{first['name']} second"}
    else:
        duplicate = {
            **first,
            "group_id": str(uuid4()),
            "name": f" {first['name'].swapcase()} ",
        }
    calls = []
    original_score_samples = leaderboard_model_groups.score_samples

    async def observe_score_samples(*args, **kwargs):
        """Record scorer entry while preserving the real scoring operation."""
        calls.append(True)
        return await original_score_samples(*args, **kwargs)

    monkeypatch.setattr(
        leaderboard_model_groups, "score_samples", observe_score_samples
    )
    writes = []

    def observe_model_group_flush(sync_session, *_args):
        """Record any flush that changes model-group settings or rows."""
        changed = sync_session.new | sync_session.dirty | sync_session.deleted
        if any(
            isinstance(row, (LeaderboardModelSettings, LeaderboardModelGroup))
            for row in changed
        ):
            writes.append(True)

    sa.event.listen(session.sync_session, "before_flush", observe_model_group_flush)
    try:
        rejected = await getattr(client, method)(
            f"{url}/{suffix}",
            headers=as_user(user),
            params=params,
            json=_body(before, [first, duplicate]),
        )
    finally:
        sa.event.remove(session.sync_session, "before_flush", observe_model_group_flush)

    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["detail"] == "use unique group names and identities"
    assert calls == []
    assert writes == []
    assert await _settings(client, url, user, **params) == before
