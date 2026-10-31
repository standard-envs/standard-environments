"""Nested model-group budgets apply before every preview and save operation."""

import json
from uuid import UUID, uuid4

import pytest
from fastapi import Response
from pydantic import ValidationError
from test_custom_benchmark_rounds_api import OWNER
from test_leaderboard_model_groups import _group

from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.testing import as_user


def _body(groups):
    """Build a proposed setup without any saved or observed evidence."""
    return {"version": "current", "task_ids": [str(uuid4())], "groups": groups}


def _sized_groups(size):
    """Fill unique version identifiers to an exact serialized group-byte count."""
    groups = [
        _group(
            harness_versions={
                f"future-cli-{index}": [f"{version:04}" for version in range(256)]
                for index in range(16)
            }
        )
    ]
    remaining = size - len(json.dumps(groups).encode("utf-8"))
    assert remaining >= 0
    for versions in groups[0]["harness_versions"].values():
        for index, value in enumerate(versions):
            extra = min(60, remaining)
            versions[index] = value + "x" * extra
            remaining -= extra
    assert remaining == 0
    assert len(json.dumps(groups).encode("utf-8")) == size
    return groups


def _invalid_groups(case):
    """Exceed one nested bound while retaining otherwise valid group shapes."""
    changes = {
        "harness_count": {
            "harness_versions": {f"cli-{index}": ["1"] for index in range(33)}
        },
        "version_count": {
            "harness_versions": {"future-cli": [str(index) for index in range(257)]}
        },
        "harness_length": {"harness_versions": {"h" * 201: ["1"]}},
        "version_length": {"harness_versions": {"future-cli": ["v" * 65]}},
        "reasoning_length": {"reasoning_effort": "r" * 33},
    }
    if case == "total_bytes":
        return _sized_groups(256 * 1024 + 1)
    if case == "unicode_bytes":
        return [
            _group(
                harness_versions={
                    f"cli-{index}": [
                        f"{version:04}" + "é" * 60 for version in range(256)
                    ]
                    for index in range(4)
                }
            )
        ]
    return [_group(**changes[case])]


INVALID_CASES = [
    "harness_count",
    "version_count",
    "harness_length",
    "version_length",
    "reasoning_length",
    "total_bytes",
    "unicode_bytes",
]


@pytest.mark.parametrize("case", INVALID_CASES)
def test_nested_limits_reject_excessive_filters(case):
    """Each nested dimension and the complete serialized group list are bounded."""
    with pytest.raises(ValidationError):
        LeaderboardModelSettingsWrite.model_validate(_body(_invalid_groups(case)))


@pytest.mark.parametrize("case", ["empty", "normal", "boundaries", "total_bytes"])
def test_nested_limits_accept_supported_filters(case):
    """Empty, future configured and RandomBench-sized setups retain room to grow."""
    body = _accepted_body(case)
    validated = LeaderboardModelSettingsWrite.model_validate(body)
    assert validated.model_dump(mode="json") == body


@pytest.mark.parametrize("case", ["token_length", "task_count"])
def test_outer_limits_reject_excessive_setup(case):
    """Unrelated outer fields cannot bypass the bounded nested group contract."""
    with pytest.raises(ValidationError):
        LeaderboardModelSettingsWrite.model_validate(_oversized_body(case))


def test_outer_limits_preserve_existing_member_capacity():
    """The full existing benchmark membership and token boundaries remain valid."""
    body = {
        "version": "v" * 200,
        "task_ids": [str(UUID(int=index + 1)) for index in range(100_000)],
        "groups": [],
    }
    validated = LeaderboardModelSettingsWrite.model_validate(body)
    assert validated.model_dump(mode="json") == body


def _oversized_body(case):
    """Exceed one outer contract dimension without consuming a service slot."""
    body = _body([_group()])
    if case == "token_length":
        body["version"] = "v" * 201
    else:
        body["task_ids"] = [str(uuid4())] * 100_001
    return body


def _accepted_body(case):
    """Exercise ordinary input, exact nested limits and the aggregate byte edge."""
    if case == "empty":
        return {"version": "current", "task_ids": [], "groups": []}
    if case == "total_bytes":
        return _body(_sized_groups(256 * 1024))
    if case == "boundaries":
        groups = [
            _group(
                f"Model {index}",
                reasoning_effort="r" * 32,
                harness_versions={
                    "h" * 200: [f"{version:04}" + "v" * 60 for version in range(256)]
                },
            )
            for index in range(2)
        ]
        groups.extend(_group(f"Model {index}") for index in range(2, 32))
        groups[-1]["harness_versions"] = {
            f"future-cli-{index}": ["future-release"] for index in range(32)
        }
        return {
            "version": "current",
            "task_ids": [str(uuid4()) for _ in range(258)],
            "groups": groups,
        }
    return _body(
        [
            _group(
                model_provider="future-provider",
                model_name="future-model",
                reasoning_effort=None,
                harness_versions={"future-cli": ["future-release"]},
            )
        ]
    )


@pytest.mark.parametrize(
    ("owner", "kind"),
    [("custom-benchmarks", None), ("datasets", "custom"), ("datasets", "public")],
)
@pytest.mark.parametrize(
    ("method", "suffix"), [("post", "preview"), ("put", "settings")]
)
@pytest.mark.parametrize("case", [*INVALID_CASES, "token_length", "task_count"])
async def test_nested_limits_reject_before_operation(
    client, users, monkeypatch, owner, kind, method, suffix, case
):
    """All six write routes refuse oversized nested filters before service entry."""
    from ge_api.routers import leaderboard_model_groups

    async def forbidden(*args, **kwargs):
        """Fail if rejected input reaches admission, authorization or SQL building."""
        raise AssertionError("oversized nested model filters reached the operation")

    monkeypatch.setattr(leaderboard_model_groups, "_operation", forbidden)
    response = await getattr(client, method)(
        f"/{owner}/{uuid4()}/leaderboard/model-groups/{suffix}",
        headers=as_user(OWNER),
        params={"kind": kind} if kind else {},
        json=_oversized_body(case)
        if case in ("token_length", "task_count")
        else _body(_invalid_groups(case)),
    )
    assert response.status_code == 422, response.text
    field = {"token_length": "version", "task_count": "task_ids"}.get(case, "groups")
    assert response.json()["detail"][0]["loc"][:2] == ["body", field]


@pytest.mark.parametrize(
    ("owner", "kind"),
    [("custom-benchmarks", None), ("datasets", "custom"), ("datasets", "public")],
)
@pytest.mark.parametrize(
    ("method", "suffix"), [("post", "preview"), ("put", "settings")]
)
@pytest.mark.parametrize("case", ["empty", "normal", "boundaries", "total_bytes"])
async def test_nested_limits_accept_before_operation(
    client, users, monkeypatch, owner, kind, method, suffix, case
):
    """All six routes admit supported payloads without requiring observed choices."""
    from ge_api.routers import leaderboard_model_groups

    body = _accepted_body(case)
    seen = []

    async def accepted(*args, **kwargs):
        """Record the fully validated contract at the shared operation boundary."""
        seen.append(kwargs["body"].model_dump(mode="json"))
        return Response(status_code=204)

    monkeypatch.setattr(leaderboard_model_groups, "_operation", accepted)
    response = await getattr(client, method)(
        f"/{owner}/{uuid4()}/leaderboard/model-groups/{suffix}",
        headers=as_user(OWNER),
        params={"kind": kind} if kind else {},
        json=body,
    )
    assert response.status_code == 204, response.text
    assert seen == [body]
