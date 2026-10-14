"""Round subsets cannot claim gateway totals copied from a larger job."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from run_groups_api_support import _benchmark
from test_trial_artifacts_api import RUNNER, STRANGER, _run, _task

from ge_api.db.tables import CompletedRound
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize(
    ("scope", "multiple_trials", "retained"),
    [("job", True, False), ("trial", True, True), ("job", False, True)],
)
# Python recognizes each test's first body string below as its docstring.
async def test_round_subset_uses_full_job_gateway_cardinality(
    client, session, users, tmp_path, scope, multiple_trials, retained
):
    """Copied totals require a single-trial job; hidden siblings remain unexposed."""
    dataset, _ = await _benchmark(session, count=1)
    member_task = await _task(
        session, name="gateway-round-member", visibility=TaskVisibility.BENCHMARK
    )
    member = await _run(session, tmp_path, task=member_task)
    usage = {"scope": scope, "requests": 17, "failed_requests": 3}
    member.harbor_payload = {"_ge_gateway_usage": usage}
    sibling = None
    if multiple_trials:
        private_task = await _task(
            session, name="gateway-private-sibling", visibility=TaskVisibility.PRIVATE
        )
        private_task.contributor_id = STRANGER
        sibling = await _run(
            session, tmp_path, task=private_task, submitted_by=STRANGER
        )
        sibling.job_id = member.job_id
        sibling.harbor_payload = {"_ge_gateway_usage": usage}
    round_id = uuid4()
    session.add(
        CompletedRound(
            round_id=round_id,
            dataset_id=dataset,
            config_digest="gateway-config",
            round_pool="community",
            round_number=1,
            member_trial_ids=[member.trial_id],
            membership_digest="sha256:" + "a" * 64,
            completed_at=datetime.now(UTC),
        )
    )
    await session.flush()
    response = await client.get(
        f"/observability/round/{round_id}", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert list(body["trials"]) == [str(member.trial_id)]
    assert body["jobs"][str(member.job_id)]["trial_ids"] == [str(member.trial_id)]
    payload = body["trials"][str(member.trial_id)]["harbor_payload"]
    if retained:
        assert payload["_ge_gateway_usage"] == usage
    else:
        assert "_ge_gateway_usage" not in payload
    if sibling is not None:
        assert str(sibling.trial_id) not in response.text
        assert str(sibling.task_id) not in response.text
