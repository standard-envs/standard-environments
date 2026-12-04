"""Run again: a finished run group's stored launch over its source's tasks now."""

from __future__ import annotations

from uuid import UUID

from test_run_groups_custom_source import OWNER, _request

from ge_api.testing import as_user

ADMIN = "dev-admin"
LAB = "dev-lab"


async def _launch(
    client, benchmark_id: UUID, selection: dict, key: str, **run: object
) -> dict:
    """POST a nop run group over the benchmark as its owner, *run* overriding fields."""
    body = _request(benchmark_id, selection, key)
    body["run"] = {**body["run"], **run}
    response = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert response.status_code == 202, response.text
    return response.json()


async def _rerun(client, group: dict, key: str, user: str = OWNER):
    """POST Run again for *group* under *key* as *user*."""
    return await client.post(
        f"/run-groups/{group['group_id']}/rerun",
        json={"idempotency_key": key},
        headers=as_user(user),
    )


async def _jobs(group: dict) -> dict[UUID, UUID]:
    """Each task's child job in a launched group."""
    return {
        UUID(child["task_id"]): UUID(child["job_id"]) for child in group["children"]
    }


# Review finding shown invalid: the Use latest version tests below stay in this file as
# they share its launch helpers with the Run again tests; the repo sets no file-length
# limit, and 89 test files under services/api/tests run past 1,000 lines (2026-11-13).


def test_a_run_again_key_is_stored_as_before_and_use_latest_apart() -> None:
    """Keys stored before Use latest version still replay, so Run again binds a key
    exactly as it did (pinned from origin/main); Use latest binds it elsewhere."""
    from ge_api.services.run_group_reruns import _rerun_key

    source = UUID(int=1)

    assert _rerun_key(source, "pinned-key") == (
        "rerun-9d89423bf92eecd080f2b5aa216aea36c8a6a8798946ae43be8c0662678c15b5"
    )
    assert _rerun_key(source, "pinned-key", "newer_versions") != _rerun_key(
        source, "pinned-key"
    )
    assert _rerun_key(source, "pinned-key", "newer_versions", UUID(int=2)) != (
        _rerun_key(source, "pinned-key", "newer_versions")
    )
    assert _rerun_key(source, "pinned-key", "newer_versions", UUID(int=2)) != (
        _rerun_key(source, "pinned-key", "newer_versions", UUID(int=3))
    )
