"""Groups on a public dataset: an admin's public groups every signed-in user reads, and
each user's custom groups only their creator reads, scored from the matching scope."""

import hashlib
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from test_analyze_board_public import _dataset, _round
from test_dataset_reads_api import CURATOR, READER, _run, _score

from ge_api.db.tables import (
    AnalyzeDatasetStats,
    LeaderboardGroup,
    RunGroup,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    RunGroupTask,
    Task,
    Trial,
)
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.testing import as_user, drain_score_queue
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

LAB = "dev-lab"


def _definition(members, name="Codex 1.0", **changes):
    """A group comparing every member under the setup `_round` runs by default."""
    return {
        "group_id": str(uuid4()),
        "name": name,
        "task_ids": [str(task.task_id) for task in members],
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["1.0.0"]},
        **changes,
    }


async def _pool(session):
    """A public dataset with one public round, so its harness version is observed."""
    dataset, members, families = await _dataset(session)
    await _round(session, members)
    await drain_score_queue(session)
    return dataset, members, families


def _groups(dataset):
    """The dataset's group collection route."""
    return f"/datasets/{dataset}/leaderboard/groups"


async def _create(client, dataset, user, definition, kind="custom"):
    """Create one group as `user`."""
    return await client.post(
        _groups(dataset),
        headers=as_user(user),
        json={"kind": kind, "group": definition},
    )


async def _own_round(session, dataset, members, user, *, start=50):
    """A round `user` launched on the dataset as an owner-only run group: its trials,
    which no other viewer may count."""
    digest = "sha256:" + hashlib.sha256(uuid4().bytes).hexdigest()
    group = RunGroup(
        dataset_id=dataset,
        dataset_manifest_digest=digest,
        submitted_by=user,
        idempotency_key=uuid4().hex,
        request_digest=digest,
        task_set_digest=digest,
        n_attempts=1,
        selected_task_count=len(members),
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=len(members),
        environment="docker",
        owner_only=True,
    )
    session.add(group)
    await session.flush()
    session.add(RunGroupTarget(group_id=group.group_id, ordinal=0, harness="codex"))
    session.add(
        RunGroupSampleOrdinal(group_id=group.group_id, sample_ordinal=0, n_attempts=1)
    )
    trials = []
    for index, task in enumerate(members):
        session.add(
            RunGroupTask(
                group_id=group.group_id,
                ordinal=index,
                task_id=task.task_id,
                task_digest=task.digest,
                archive_digest=task.archive_digest,
            )
        )
        job = await _run(session, task, status=RunStatus.SUCCEEDED, submitted_by=user)
        job.harbor_job_config = {"owner_only": True}
        session.add(
            RunGroupJob(
                group_id=group.group_id, task_id=task.task_id, job_id=job.job_id
            )
        )
        trial = await _score(
            session,
            job,
            task,
            seed=f"own-{user}-{start}-{index}",
            config_version="1.0.0",
        )
        trial.owner_only = True
        trials.append(trial)
    await session.flush()
    return trials


async def _page(client, dataset, group_id, user):
    """A group's ranked page as `user` reads it."""
    return await client.get(
        f"{_groups(dataset)}/{group_id}/leaderboard", headers=as_user(user)
    )


def _counted(page):
    """Every trial id the page's rows count, once per row that counts it."""
    return [
        item["trial_id"]
        for row in page.json()["items"]
        for item in row["evidence"]
        if item["included"]
    ]


async def test_an_admin_creates_a_public_group_and_a_user_cannot(
    client, session, users
):
    """Only an admin's create makes a public group; another user's is refused."""
    dataset, members, _ = await _pool(session)
    created = await _create(client, dataset, CURATOR, _definition(members), "public")
    assert created.status_code == 201, created.text
    assert created.json()["kind"] == "public"
    refused = await _create(client, dataset, READER, _definition(members), "public")
    assert refused.status_code == 403


async def test_a_user_cannot_change_or_remove_a_public_group(client, session, users):
    """A non-admin's update or delete of a public group is refused, and it stays."""
    dataset, members, _ = await _pool(session)
    definition = _definition(members)
    group = (await _create(client, dataset, CURATOR, definition, "public")).json()
    path = f"{_groups(dataset)}/{group['group_id']}"
    update = await client.put(
        path,
        headers=as_user(READER),
        json={"version": group["version"], "group": {**definition, "name": "Mine"}},
    )
    assert update.status_code == 403
    assert (await client.delete(path, headers=as_user(READER))).status_code == 403
    listed = (await client.get(_groups(dataset), headers=as_user(READER))).json()
    assert [g["name"] for g in listed["groups"]] == ["Codex 1.0"]


async def test_an_update_cannot_turn_a_custom_group_public(client, session, users):
    """The stored kind wins: a creator sending `public` on update keeps a custom one."""
    dataset, members, _ = await _pool(session)
    definition = _definition(members)
    group = (await _create(client, dataset, READER, definition)).json()
    updated = await client.put(
        f"{_groups(dataset)}/{group['group_id']}",
        headers=as_user(READER),
        json={
            "kind": "public",
            "version": group["version"],
            "group": {**definition, "name": "Renamed"},
        },
    )
    assert updated.status_code == 200, updated.text
    assert (updated.json()["kind"], updated.json()["name"]) == ("custom", "Renamed")


async def test_a_stale_version_is_a_conflict(client, session, users):
    """An update made from an old read of the group is refused, not merged."""
    dataset, members, _ = await _pool(session)
    definition = _definition(members)
    group = (await _create(client, dataset, READER, definition)).json()
    path = f"{_groups(dataset)}/{group['group_id']}"
    first = await client.put(
        path,
        headers=as_user(READER),
        json={"version": group["version"], "group": {**definition, "name": "One"}},
    )
    assert first.status_code == 200
    second = await client.put(
        path,
        headers=as_user(READER),
        json={"version": group["version"], "group": {**definition, "name": "Two"}},
    )
    assert second.status_code == 409


async def test_an_unavailable_custom_group_saves_back_as_read(client, session, users):
    """A creator whose group compares a task that turned private elsewhere can still
    save the group back as read, and its stored definition stands."""
    dataset, members, _ = await _pool(session)
    models = {"codex": {"1.0.0": [["openai", "gpt-test"]]}}
    created = (
        await _create(
            client, dataset, READER, _definition(members, harness_models=models)
        )
    ).json()
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == members[0].task_id)
        .values(visibility=TaskVisibility.PRIVATE, contributor_id=LAB)
    )
    row = await session.scalar(
        sa.select(LeaderboardGroup).where(
            LeaderboardGroup.dataset_id == dataset,
            LeaderboardGroup.group_id == UUID(created["group_id"]),
        )
    )
    stored = dict(row.definition)
    listed = (await client.get(_groups(dataset), headers=as_user(READER))).json()
    [group] = [g for g in listed["groups"] if g["group_id"] == created["group_id"]]
    assert group["unavailable"] is True
    assert "harness_models" not in group
    saved = await client.put(
        f"{_groups(dataset)}/{group['group_id']}",
        headers=as_user(READER),
        json={"version": group["version"], "group": group},
    )
    assert saved.status_code == 200, saved.text
    await session.refresh(row)
    assert row.definition == stored


async def test_a_custom_group_may_share_a_public_groups_name(client, session, users):
    """Names are unique within one kind: the bar labels each group public or yours, so
    a custom group may take a public group's name, but not another of its own."""
    dataset, members, _ = await _pool(session)
    public = _definition(members, name="Shared")
    assert (
        await _create(client, dataset, CURATOR, public, "public")
    ).status_code == 201
    mine = await _create(client, dataset, READER, _definition(members, name="shared"))
    assert mine.status_code == 201, mine.text
    again = await _create(client, dataset, READER, _definition(members, name="Shared"))
    assert again.status_code == 422


async def test_a_lab_account_creates_a_custom_group(client, session, users):
    """Any signed-in role may create its own custom group."""
    dataset, members, _ = await _pool(session)
    created = await _create(client, dataset, LAB, _definition(members))
    assert created.status_code == 201, created.text
    assert created.json()["kind"] == "custom" and created.json()["editable"] is True


async def test_another_users_custom_group_is_not_there(client, session, users):
    """Covers AE3: B's list omits A's custom group, and B's page, update and delete
    of it are 404s."""
    dataset, members, _ = await _dataset(session)
    await _round(session, members)
    await drain_score_queue(session)
    definition = _definition(members)
    group = (await _create(client, dataset, READER, definition)).json()
    listed = (await client.get(_groups(dataset), headers=as_user(LAB))).json()
    assert listed["groups"] == []
    path = f"{_groups(dataset)}/{group['group_id']}"
    assert (await _page(client, dataset, group["group_id"], LAB)).status_code == 404
    update = await client.put(
        path,
        headers=as_user(LAB),
        json={"version": group["version"], "group": definition},
    )
    assert update.status_code == 404
    assert (await client.delete(path, headers=as_user(LAB))).status_code == 404
    assert (await _page(client, dataset, group["group_id"], READER)).status_code == 200


async def test_a_public_group_counts_the_public_pool_only(client, session, users):
    """A public trial counts, and the admin's own owner-only run of the same setup
    does not, even when that admin reads the page."""
    dataset, members, _ = await _dataset(session)
    public = [trial for trial, _ in await _round(session, members)]
    own = await _own_round(session, dataset, members, CURATOR)
    await drain_score_queue(session)
    group = (
        await _create(client, dataset, CURATOR, _definition(members), "public")
    ).json()
    page = await _page(client, dataset, group["group_id"], CURATOR)
    assert page.status_code == 200, page.text
    counted = set(_counted(page))
    assert {str(t) for t in public} <= counted
    assert not {str(t.trial_id) for t in own} & counted


async def test_a_custom_group_counts_the_public_pool_and_its_creators_runs(
    client, session, users
):
    """Covers AE4: the creator's owner-only trials and the public ones each count
    once, and another user's owner-only run counts in neither's group."""
    dataset, members, _ = await _dataset(session)
    public = [trial for trial, _ in await _round(session, members)]
    own = await _own_round(session, dataset, members, READER)
    other = await _own_round(session, dataset, members, LAB, start=80)
    await drain_score_queue(session)
    group = (await _create(client, dataset, READER, _definition(members))).json()
    page = await _page(client, dataset, group["group_id"], READER)
    assert page.status_code == 200, page.text
    counted = _counted(page)
    assert len(counted) == len(set(counted))
    assert set(counted) == {str(t) for t in public} | {str(t.trial_id) for t in own}
    assert not {str(t.trial_id) for t in other} & set(counted)


async def test_a_dataset_groups_page_has_one_partition(client, session, users):
    """The whole pool is one partition, so a page names no run and raises nothing
    on the community pool's key."""
    dataset, members, _ = await _dataset(session)
    await _round(session, members)
    await drain_score_queue(session)
    group = (await _create(client, dataset, READER, _definition(members))).json()
    page = (await _page(client, dataset, group["group_id"], READER)).json()
    [partition] = page["partitions"]
    assert partition["partition_id"] == "" and partition["run_group_ids"] == []
    assert page["partition_id"] == ""
    assert [row["configuration_id"] for row in page["items"]] != []


async def test_separate_task_versions_are_refused_on_a_dataset(client, session, users):
    """The pool has no run to group versions by, so only `combine` is accepted."""
    dataset, members, _ = await _pool(session)
    refused = await _create(
        client, dataset, READER, _definition(members, task_versions="separate")
    )
    assert refused.status_code == 422


async def test_a_model_list_is_refused_when_empty_or_unobserved(client, session, users):
    """A model list names models that ran on its version and is never empty, on a
    public and a custom group alike."""
    dataset, members, _ = await _pool(session)
    for kind, user in (("public", CURATOR), ("custom", READER)):
        for models in ([], [["openai", "never-run"]]):
            definition = _definition(
                members, harness_models={"codex": {"1.0.0": models}}
            )
            refused = await _create(client, dataset, user, definition, kind)
            assert refused.status_code == 422, (kind, models, refused.text)
    listed = {"codex": {"1.0.0": [["openai", "gpt-test"]]}}
    created = await _create(
        client, dataset, READER, _definition(members, harness_models=listed)
    )
    assert created.status_code == 201, created.text
    assert created.json()["harness_models"] == listed


async def test_a_model_list_counts_only_its_models_on_a_dataset(client, session, users):
    """Covers AE1 on a public benchmark: a public and a custom group listing one model
    count it alone, and the other model's attempts show as "Model not allowed"."""
    dataset, members, _ = await _dataset(session)
    await _round(session, members)
    for trial_id, _ in await _round(session, members, start=30):
        trial = await session.get(Trial, trial_id)
        trial.evaluation_config = {
            **trial.evaluation_config,
            "model_provider": "openrouter",
            "model_name": "anthropic/claude-haiku-5.5",
        }
        trial.evaluation_config_digest = canonical_run_group_digest(
            {k: v for k, v in trial.evaluation_config.items() if k != "judge"}
        )
    await session.flush()
    await drain_score_queue(session)
    listed = {"codex": {"1.0.0": [["openai", "gpt-test"]]}}
    for kind, user in (("public", CURATOR), ("custom", READER)):
        definition = _definition(members, name=kind, harness_models=listed)
        group = (await _create(client, dataset, user, definition, kind)).json()
        page = (await _page(client, dataset, group["group_id"], user)).json()
        assert {r["configuration"]["model_name"] for r in page["items"]} == {"gpt-test"}
        assert page["exclusions"]["Model not allowed"] == 2


async def test_a_user_duplicating_a_public_group_owns_a_custom_copy(
    client, session, users
):
    """A copy of a public group's definition saved by a user is that user's custom
    group, beside the public one in their list."""
    dataset, members, _ = await _pool(session)
    public = (
        await _create(client, dataset, CURATOR, _definition(members), "public")
    ).json()
    copy = {
        key: public[key] for key in ("task_ids", "task_version_from", "task_version_to")
    } | {
        "group_id": str(uuid4()),
        "name": "Codex 1.0 (copy)",
        "harness_versions": public["harness_versions"],
    }
    created = await _create(client, dataset, READER, copy)
    assert created.status_code == 201, created.text
    listed = (await client.get(_groups(dataset), headers=as_user(READER))).json()
    kinds = {g["name"]: (g["kind"], g["editable"]) for g in listed["groups"]}
    assert kinds == {
        "Codex 1.0": ("public", False),
        "Codex 1.0 (copy)": ("custom", True),
    }


async def test_exclusions_name_task_version_and_harness_reasons_only(
    client, session, users
):
    """A dataset group's evidence exclusions name task, version and harness reasons,
    and none about runs, since the pool is no run."""
    dataset, members, _ = await _dataset(session)
    await _round(session, members)
    await _round(session, members, version="2.0.0", start=30)
    await drain_score_queue(session)
    group = (await _create(client, dataset, READER, _definition(members[:1]))).json()
    page = (await _page(client, dataset, group["group_id"], READER)).json()
    assert set(page["exclusions"]) == {
        "Task family not selected",
        "Harness version not allowed",
    }
    # Only the setup on the allowed harness version is counted.
    assert [row["configuration"]["harness_version"] for row in page["items"]] == [
        "1.0.0"
    ]


async def test_a_preview_scores_without_saving(client, session, users):
    """A preview of an unsaved custom group returns its page and stores nothing."""
    dataset, members, _ = await _dataset(session)
    await _round(session, members)
    await drain_score_queue(session)
    preview = await client.post(
        f"{_groups(dataset)}/preview",
        headers=as_user(READER),
        json={"kind": "custom", "group": _definition(members)},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["items"]
    listed = (await client.get(_groups(dataset), headers=as_user(READER))).json()
    assert listed["groups"] == []


def _analyze(dataset, group_id):
    """A group's stored Analyze board route."""
    return f"/datasets/{dataset}/analyze?group_id={group_id}"


async def test_saving_a_group_stores_its_board_and_removing_it_drops_it(
    client, session, users
):
    """A save stores the group's board before it returns, with no scored trial to
    wait for; a delete removes that board and leaves no pairing over it."""
    dataset, members, _ = await _pool(session)
    definition = _definition(members)
    created = await _create(client, dataset, CURATOR, definition, kind="public")
    assert created.status_code == 201, created.text
    read = await client.get(
        _analyze(dataset, definition["group_id"]), headers=as_user(READER)
    )
    assert read.status_code == 200, read.text
    assert read.json()["board"]["group"]["kind"] == "public"
    removed = await client.delete(
        f"{_groups(dataset)}/{definition['group_id']}", headers=as_user(CURATOR)
    )
    assert removed.status_code == 204, removed.text
    stored = await session.scalar(
        sa.select(sa.func.count()).where(
            AnalyzeDatasetStats.dataset_id == dataset,
            AnalyzeDatasetStats.group_id == UUID(definition["group_id"]),
        )
    )
    assert stored == 0


async def test_a_custom_groups_board_counts_its_creators_runs_for_its_creator_only(
    client, session, users
):
    """Covers AE4 for the board: the creator's board counts their owner-only trials
    beside the public ones, and another user cannot read that board at all."""
    dataset, members, _ = await _dataset(session)
    public = await _round(session, members)
    own = await _own_round(session, dataset, members, CURATOR)
    await drain_score_queue(session)
    definition = _definition(members)
    created = await _create(client, dataset, CURATOR, definition)
    assert created.status_code == 201, created.text
    url = _analyze(dataset, definition["group_id"])
    read = await client.get(url, headers=as_user(CURATOR))
    assert read.status_code == 200, read.text
    [config] = read.json()["board"]["configurations"]
    counted = set(config["trial_ids"])
    assert {str(t.trial_id) for t in own} <= counted
    assert {str(trial) for trial, _ in public} <= counted
    other = await client.get(url, headers=as_user(READER))
    assert other.status_code == 404
    assert other.json()["detail"] == "no such leaderboard group"
