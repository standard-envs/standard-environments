"""Stored funding provenance and roster display for package launches."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from session_reads_support import Rows
from test_run_group_skill_overlay_visibility import (
    NOW,
    SHARE_USER_ID,
    _group,
    _sample_read,
)

from ge_api.db.tables import RunGroup, RunGroupSummary
from ge_api.schemas import RunGroupSeatRead, RunGroupTargetRead
from ge_api.services import run_group_summaries as summaries
from ge_api.services.evaluation_config_lineage import package_credential_sources
from ge_api.services.run_groups import _package_target_rosters
from ge_core.models.credential import (
    CredentialKind,
    CredentialMaterial,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import JobSpec


def _member(name: str, planned: str, observed: str | None = None) -> dict[str, Any]:
    """Build a retained package member for group roster reads."""
    return {
        "seat_name": name,
        "role": "reviewer",
        "labels": {"rung": "HIGH"},
        "planned_cli": "claude",
        "planned_model": planned,
        "planned_reasoning": None,
        "observed_cli": "claude-code" if observed else None,
        "observed_model": observed,
        "observed_version": None,
        "observed_reasoning": None,
    }


@pytest.mark.parametrize("second_roster", ["same", "different", "missing", "unusable"])
async def test_package_group_target_uses_only_an_agreed_lineup(
    second_roster: str,
) -> None:
    """Every finished execution needs the same usable lineup."""
    group_id, first, second, other = (uuid4() for _ in range(4))
    member = _member("agent1", "claude-haiku-5-5")
    roster = {
        "same": member,
        "different": _member("agent1", "claude-sonnet-5-6"),
        "missing": None,
        "unusable": {**member, "planned_cli": None},
    }[second_roster]

    async def read(statement: Any) -> Rows:
        """Return selected member rows, including empty trials with an outer join."""
        records = [(0, first, member), (1, other, member)]
        if roster is not None or "LEFT OUTER JOIN trial_team_members" in str(statement):
            records.append((0, second, roster or dict.fromkeys(member)))
        columns = set(statement.selected_columns.keys())
        return Rows(
            SimpleNamespace(
                group_id=group_id,
                target_ordinal=ordinal,
                trial_id=trial,
                _mapping={
                    name: value for name, value in row.items() if name in columns
                },
            )
            for ordinal, trial, row in records
        )

    session = AsyncMock()
    session.execute.side_effect = read
    rosters = await _package_target_rosters(session, {(group_id, 0), (group_id, 1)})
    assert ((group_id, 0) in rosters) == (second_roster == "same")
    digest, seats = rosters[(group_id, 1)]
    assert digest.startswith("sha256:")
    assert [(seat.seat_name, seat.model, seat.role) for seat in seats] == [
        ("agent1", "claude-haiku-5-5", "reviewer")
    ]
    assert seats[0].labels == {"rung": "HIGH"}


@pytest.mark.parametrize(
    ("override", "role", "labels"),
    [
        ({"role": "planner"}, None, {"rung": "HIGH"}),
        ({"labels": {"rung": "LOW"}}, "reviewer", {}),
    ],
)
async def test_agreed_package_lineup_returns_only_consistent_metadata(
    override: dict[str, Any], role: str | None, labels: dict[str, str]
) -> None:
    """Different display metadata leaves lineup identity and agreeing fields intact."""
    group_id = uuid4()
    member = _member("agent1", "claude-haiku-5-5")
    session = AsyncMock()
    session.execute.return_value = Rows(
        SimpleNamespace(
            group_id=group_id, target_ordinal=0, trial_id=uuid4(), _mapping=row
        )
        for row in (member, {**member, **override})
    )
    rosters = await _package_target_rosters(session, {(group_id, 0)})
    digest, [seat] = rosters[(group_id, 0)]
    assert digest.startswith("sha256:")
    assert seat.seat_name == "agent1"
    assert seat.model == "claude-haiku-5-5"
    assert seat.role == role
    assert seat.labels == labels


async def test_package_funding_precedence_uses_only_agent_bindings() -> None:
    """A judge, address-only pick or deleted agent login cannot prove agent funding."""
    oauth, api, owner, judge_only, missing = (uuid4() for _ in range(5))
    oauth_key, api_key, judge_key, missing_key = (uuid4() for _ in range(4))
    session = AsyncMock()
    session.execute.return_value = Rows(
        [
            (
                oauth,
                oauth_key,
                CredentialKind.OAUTH_SUBSCRIPTION,
                CredentialProvider.ANTHROPIC,
            ),
            (oauth, api_key, CredentialKind.API_KEY, CredentialProvider.OPENAI),
            (api, api_key, CredentialKind.API_PROXY, CredentialProvider.OPENAI),
            (
                judge_only,
                judge_key,
                CredentialKind.OAUTH_SUBSCRIPTION,
                CredentialProvider.ANTHROPIC,
            ),
        ]
    )
    sources = await package_credential_sources(
        session,
        {
            oauth: {
                "env": {
                    "AGENT_TOKEN": {"credential": str(oauth_key)},
                    "AGENT_KEY": {"credential": str(api_key)},
                }
            },
            api: {"env": {"PROXY_KEY": {"credential": str(api_key)}}},
            owner: {},
            judge_only: {
                "env": {
                    "JUDGE_ENV_ANTHROPIC_API_KEY": {"credential": str(judge_key)},
                    "PROXY_ADDRESS": {"credential": str(judge_key), "part": "address"},
                    "LITERAL": {"value": "setting"},
                }
            },
            missing: {"env": {"AGENT_TOKEN": {"credential": str(missing_key)}}},
        },
        {oauth: CredentialSource.OWNER_KEYS, owner: CredentialSource.OWNER_KEYS},
    )
    assert sources == {
        oauth: CredentialSource.BYO_OAUTH,
        api: CredentialSource.BYO_API_KEY,
        owner: CredentialSource.OWNER_KEYS,
        judge_only: CredentialSource.UNKNOWN,
        missing: CredentialSource.UNKNOWN,
    }


@pytest.mark.parametrize(
    ("gateway", "expected"),
    [
        (None, CredentialSource.UNKNOWN),
        (CredentialSource.OWNER_KEYS, CredentialSource.OWNER_KEYS),
    ],
)
async def test_a_package_task_secret_does_not_establish_model_funding(
    gateway: CredentialSource | None, expected: CredentialSource
) -> None:
    """A saved data token neither proves user funding nor masks platform funding."""
    job_id, token = uuid4(), uuid4()
    session = AsyncMock()
    row = {
        "job_id": job_id,
        "credential_id": token,
        "kind": CredentialKind.API_KEY,
        "provider": CredentialProvider.HUGGINGFACE,
    }

    async def read(statement: Any) -> Rows:
        """Read one credential with the columns the resolver selects."""
        return Rows([tuple(row[column.key] for column in statement.selected_columns)])

    session.execute.side_effect = read
    sources = await package_credential_sources(
        session,
        {job_id: {"env": {"HF_TOKEN": {"credential": str(token)}}}},
        {job_id: gateway} if gateway is not None else {},
    )
    assert sources[job_id] is expected


@pytest.mark.parametrize(
    ("package_source", "gateway_judge", "expected"),
    [
        (CredentialSource.UNKNOWN, False, CredentialSource.BYO_OAUTH),
        (CredentialSource.UNKNOWN, True, CredentialSource.BYO_API_KEY),
        (CredentialSource.BYO_API_KEY, False, CredentialSource.BYO_API_KEY),
    ],
)
def test_package_funding_preserves_judge_fallback(
    package_source: CredentialSource, gateway_judge: bool, expected: CredentialSource
) -> None:
    """Known package funding wins, otherwise the grader's funding still counts."""
    spec = JobSpec(
        job_id=uuid4(),
        harbor_job_config={"start_sh": {}},
        package_credential_source=package_source,
        judge_credential=(
            None
            if gateway_judge
            else CredentialMaterial(source=CredentialSource.BYO_OAUTH)
        ),
        judge_gateway_runtime=(
            GatewayRuntime(key="fixture", base_url="https://judge.example")
            if gateway_judge
            else None
        ),
    )
    assert spec.credential_source is expected


async def test_stored_package_roster_is_hidden_when_trial_access_is_revoked() -> None:
    """Revoking trial access hides the derived roster and keeps the frozen target."""
    group = _group()
    read = await _sample_read(group)
    seat = RunGroupSeatRead(seat_name="lead", cli="codex", model="gpt-6.1-terra")
    frozen = RunGroupTargetRead(
        harness="team-harness",
        model_name=None,
        lineup_digest="sha256:" + "c" * 64,
        seat_summary=[seat],
    )
    package = frozen.model_copy(update={"lineup_digest": "sha256:" + "d" * 64})
    read.targets = [frozen, package]
    read._trial_lineup_targets = frozenset({1})
    summary, detail = summaries._parts(read)
    assert summary["targets"][0] == frozen.model_dump(mode="json")
    assert summary["targets"][1]["lineup_digest"] is None
    assert summary["targets"][1]["seat_summary"] == []
    stored = RunGroupSummary(summary=summary, detail=detail, shape=summaries.SHAPE)
    restored = summaries._stored_read(group.group_id, stored, NOW)
    assert restored is not None
    assert restored.targets == [frozen, package]

    withheld = summaries._viewer_read(
        cast(RunGroup, group),
        restored,
        principal=Principal(user_id=SHARE_USER_ID, role=Role.CONTRIBUTOR),
        can_read_trials=False,
    )
    assert withheld.targets[0] == frozen
    assert withheld.targets[1].lineup_digest is None
    assert withheld.targets[1].seat_summary == []
    assert summaries._parts(withheld)[0]["targets"][1]["seat_summary"] == []
