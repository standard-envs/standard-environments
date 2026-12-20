"""Unit tests for a campaign's setup, refusals and reads, with no database."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from custom_benchmarks_unit_support import EARLIER, LATER, OWNER, Result
from selected_reads_support import Reads, bound

from ge_api.db.tables import Campaign, CampaignTask, UserCredential
from ge_api.schemas import (
    ModelTargetRequest,
    RunGroupLaunchRequest,
    RunGroupTaskDraft,
    SandboxSelection,
)
from ge_api.services import campaigns
from ge_api.services.campaign_source import CampaignSource
from ge_api.services.run_groups import ExecutionSnapshot
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

MODEL = "openai/gpt-5.5"


def launch(**fields: Any) -> RunGroupLaunchRequest:
    """A campaign launch of one harness on one model and a saved key, with *fields*."""
    values: dict[str, Any] = {
        "agents": ["codex"],
        "models": [MODEL],
        "sandbox": SandboxSelection(),
        "credential_id": uuid4(),
    }
    return RunGroupLaunchRequest(**(values | fields))


def credential(provider: CredentialProvider, kind: CredentialKind) -> UserCredential:
    """A saved credential of the owner's, as its row holds it."""
    return UserCredential(
        credential_id=uuid4(),
        user_id=OWNER.user_id,
        provider=provider,
        kind=kind,
        label="mine",
        secret_ref=f"credentials/{uuid4()}",
        fingerprint="sha256:0",
        hint="…abcd",
    )


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The credentials `read_credential` finds by id, and each (id, user) asked for."""
    state = SimpleNamespace(rows={}, read=[])

    async def read_credential(
        _session: object, *, credential_id: UUID, user_id: str
    ) -> UserCredential:
        """The saved row under *credential_id*, keeping who asked for it."""
        state.read.append((credential_id, user_id))
        return state.rows[credential_id]

    monkeypatch.setattr(campaigns, "read_credential", read_credential)
    return state


@pytest.mark.parametrize(
    ("provider", "kind"),
    [
        (CredentialProvider.SELF_HOSTED, CredentialKind.API_KEY),
        (CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY),
    ],
)
async def test_a_self_hosted_or_admin_credential_cannot_run_a_campaign(
    saved: SimpleNamespace, provider: CredentialProvider, kind: CredentialKind
) -> None:
    """Only an API key or a sign-in runs a campaign, and a refused key's judge
    credential is never read."""
    key = credential(provider, kind)
    saved.rows[key.credential_id] = key
    run = launch(credential_id=key.credential_id, judge_credential_id=uuid4())

    with pytest.raises(campaigns.CampaignRefused, match="an API key or a sign-in"):
        await campaigns._refuse_unsupported(Reads({}), OWNER, run, MODEL)

    assert saved.read == [(key.credential_id, OWNER.user_id)]


@pytest.mark.parametrize(
    ("fields", "model", "refusal"),
    [
        ({"skill_overlay_id": uuid4()}, MODEL, "a private skill overlay"),
        ({"use_active_skill": True}, MODEL, "a private skill overlay"),
        (
            {
                "task_drafts": {
                    uuid4(): RunGroupTaskDraft(
                        draft_id=uuid4(), expected_revision_id=uuid4()
                    )
                }
            },
            MODEL,
            "a task draft",
        ),
        ({}, "self-hosted/qwen3-coder", "a self-hosted model"),
        ({}, "sh-0123abcd-qwen3", "a self-hosted model"),
        (
            {"env": {"REWARDKIT_JUDGE": "openai/sh-0123abcd-judge"}},
            MODEL,
            "a self-hosted judge",
        ),
        ({"env": {"REWARDKIT_JUDGE": "claude-code"}}, MODEL, "a named judge model"),
        ({"credential_id": None}, MODEL, "your own API key or sign-in"),
    ],
)
async def test_what_a_campaign_cannot_lock_is_refused_before_a_credential_is_read(
    saved: SimpleNamespace, fields: dict[str, Any], model: str, refusal: str
) -> None:
    """An overlay, a draft, a self-hosted model or judge, or no credential is refused
    with its own reason, and no credential is looked up."""
    with pytest.raises(campaigns.CampaignRefused, match=refusal):
        await campaigns._refuse_unsupported(Reads({}), OWNER, launch(**fields), model)

    assert saved.read == []


@pytest.mark.parametrize(
    "kind", [CredentialKind.API_KEY, CredentialKind.OAUTH_SUBSCRIPTION]
)
async def test_a_key_or_sign_in_passes_and_its_judge_credential_is_read_as_its_owner(
    saved: SimpleNamespace, kind: CredentialKind
) -> None:
    """A key or sign-in passes, and a named judge credential is read for the same
    person, so another person's judge key is refused by its own lookup."""
    key = credential(CredentialProvider.OPENAI, kind)
    judge = credential(CredentialProvider.ANTHROPIC, CredentialKind.API_KEY)
    saved.rows |= {key.credential_id: key, judge.credential_id: judge}
    run = launch(
        credential_id=key.credential_id, judge_credential_id=judge.credential_id
    )

    await campaigns._refuse_unsupported(Reads({}), OWNER, run, MODEL)

    assert saved.read == [
        (key.credential_id, OWNER.user_id),
        (judge.credential_id, OWNER.user_id),
    ]


@pytest.mark.parametrize(
    ("fields", "named"),
    [
        ({}, ("codex", "openai", "gpt-5.5")),
        ({"models": ["gpt-5.5"]}, ("codex", "openai", "gpt-5.5")),
        (
            {"agents": ["opencode"], "models": ["openrouter/qwen3"]},
            ("opencode", "openrouter", "qwen3"),
        ),
        (
            {
                "agents": [],
                "models": None,
                "targets": [
                    ModelTargetRequest(
                        harness="claude-code",
                        provider_model_id="anthropic/claude-sonnet-5-5",
                    )
                ],
            },
            ("claude-code", "anthropic", "claude-sonnet-5-5"),
        ),
    ],
    ids=["named", "bare model", "no provider row", "one target"],
)
def test_a_launch_names_one_harness_and_its_model_by_provider(
    fields: dict[str, Any], named: tuple[str, str, str]
) -> None:
    """A bare model takes its harness's provider, so a key and a sign-in name one
    setup; a harness with no provider row splits the model at its prefix."""
    harness, target = campaigns._launch_target(launch(**fields))

    assert (harness, *campaigns.neutral_model(harness, target)) == named


@pytest.mark.parametrize(
    "fields",
    [
        {"agents": ["codex", "claude-code"]},
        {"models": [MODEL, "openai/gpt-6-luna"]},
        {"agents": ["opencode"], "models": ["qwen3"]},
    ],
    ids=["two harnesses", "two models", "no provider"],
)
def test_a_launch_of_several_setups_or_an_unnamed_provider_is_refused(
    fields: dict[str, Any],
) -> None:
    """A campaign locks one harness on one model whose provider is known."""
    run = launch(**fields)

    with pytest.raises(campaigns.CampaignRefused, match="one harness|its provider"):
        harness, target = campaigns._launch_target(run)
        campaigns.neutral_model(harness, target)


def snapshot(**fields: Any) -> ExecutionSnapshot:
    """A codex job's resolved identity, as a run group stores it, with *fields*."""
    values: dict[str, Any] = {
        "targets": (("codex", MODEL),),
        "credentials": (),
        "env": tuple(CODEX_JUDGE.items()),
        "gateway": None,
        "n_attempts": 1,
        "environment": "gcp-batch",
        "sandbox_project_id": None,
        "sandbox_region": None,
        "sandbox_machine_type": None,
        "sandbox_provisioning_model": None,
        "agent_kwargs": (("reasoning_effort", "high"), ("verbosity", "low")),
        "harness_versions": (("codex", "0.50.0"),),
    }
    return ExecutionSnapshot(**(values | fields))


#: A codex CLI judge; the same judge is named again with its model's provider.
CODEX_JUDGE = {
    "REWARDKIT_JUDGE": "codex",
    "REWARDKIT_MODEL": "gpt-5.5",
    "CODEX_MODEL_EFFORT": "high",
}


def setup_of(job: ExecutionSnapshot) -> dict[str, Any]:
    """*job*'s lockable setup on the campaign's provider and model."""
    return campaigns.resolved_setup(job, provider="openai", model="gpt-5.5")


def test_a_job_resolves_to_its_lockable_setup() -> None:
    """The lock keeps the harness version, effort, other options, attempts, judge and
    lane, and leaves out credentials and the sandbox's placement."""
    job = snapshot(credentials=((CredentialRole.AGENT, uuid4()),), sandbox_region="x")

    assert setup_of(job) == {
        "compaction": None,
        "context_length": None,
        "harness": "codex",
        "harness_version": "0.50.0",
        "provider": "openai",
        "model": "gpt-5.5",
        "reasoning_effort": "high",
        "options": {"verbosity": "low"},
        "n_attempts": 1,
        "judge": CODEX_JUDGE,
        "lane": "gcp-batch",
    }


def test_a_compacting_start_locks_its_compaction_both_ways() -> None:
    """A join that does not compact differs from a compacting lock, and one that does
    from a lock that did not; a lock from before compaction reached own keys has no
    such fields and still matches a join that froze none."""
    compacting = setup_of(
        snapshot(model_build=(("compaction", "codex"), ("context_length", 32_768)))
    )
    plain = setup_of(snapshot())

    assert campaigns._differences(compacting, plain) == ["compaction", "context_length"]
    assert campaigns._differences(plain, compacting) == ["compaction", "context_length"]
    older = {
        k: v for k, v in plain.items() if k not in {"compaction", "context_length"}
    }
    assert campaigns._differences(older, plain) == []


def test_a_join_takes_the_locks_compaction() -> None:
    """A join compacts only when the start did, whatever its own form sent; a start,
    with no lock yet, keeps its own pick."""
    joined = launch(compaction={"codex": False})

    assert (
        campaigns.locked_compaction(joined, "codex", {"compaction": "codex"}).compaction
        == {}
    )
    assert campaigns.locked_compaction(
        launch(), "codex", {"lane": "gcp-batch"}
    ).compaction == {"codex": False}
    assert campaigns.locked_compaction(joined, "codex", None) is joined


@pytest.mark.parametrize(
    ("fields", "differences"),
    [
        ({"sandbox_region": "us-east1", "gateway": "edge"}, []),
        (
            {
                "env": tuple(
                    (CODEX_JUDGE | {"REWARDKIT_MODEL": "openai/gpt-5.5"}).items()
                )
            },
            [],
        ),
        (
            {"env": tuple((CODEX_JUDGE | {"CODEX_MODEL_EFFORT": "low"}).items())},
            ["judge"],
        ),
        (
            {"agent_kwargs": (("reasoning_effort", "low"),), "n_attempts": 3},
            ["n_attempts", "options", "reasoning_effort"],
        ),
        ({"harness_versions": (("codex", "0.51.0"),)}, ["harness_version"]),
    ],
    ids=["placement", "judge respelled", "judge level", "effort", "version"],
)
def test_a_job_differs_from_the_lock_only_in_what_a_trial_records(
    fields: dict[str, Any], differences: list[str]
) -> None:
    """Each differing field is named once; a judge counts as the same when it is the
    same model at the same level, however its selectors spell it."""
    found = campaigns._differences(setup_of(snapshot()), setup_of(snapshot(**fields)))
    assert found == differences


#: The dataset count read: every member, then the public ones.
COUNTS = ("count", "_no_label")
#: The published read: the benchmark's own id while it is published and live.
PUBLISHED = ("benchmark_id",)
#: A published benchmark's member count.
MEMBERS = ("count",)
# Review finding shown invalid in part: a gate's operators and IS NULL tests stay
# unpinned, as only the SQL text shows them (STA-264). The values each gate binds are
# pinned, so a gate dropped from a read fails its test.
#: What the public-task rule binds: the task states it lets into public reads.
PUBLIC_TASK = {TaskVisibility.BENCHMARK, TaskVisibility.LISTED, ReviewState.ACCEPTED}
#: The pin's copy of a benchmark's members onto its campaign.
PIN = ("insert", "CampaignTask")


@pytest.mark.parametrize(
    ("counts", "refusal"),
    [
        ((0, 0), "no benchmark"),
        ((3, 2), "only a public benchmark"),
    ],
)
async def test_an_empty_or_partly_private_dataset_has_no_campaign(
    counts: tuple[int, int], refusal: str
) -> None:
    """A dataset with no members is missing, and one with a private member refused."""
    dataset = uuid4()
    session = Reads({COUNTS: [[counts]]})

    with pytest.raises(
        (campaigns.CampaignNotFound, campaigns.CampaignRefused), match=refusal
    ):
        await campaigns._task_total(session, CampaignSource(dataset_id=dataset))

    assert set(bound(session.asked[COUNTS][0])) == {dataset, *PUBLIC_TASK}


async def test_a_public_dataset_counts_every_member() -> None:
    """A dataset whose members are all public runs all of them."""
    session = Reads({COUNTS: [[(3, 3)]]})

    assert await campaigns._task_total(session, CampaignSource(dataset_id=uuid4())) == 3


@pytest.mark.parametrize(
    ("published", "members", "outcome"),
    [
        (False, None, (campaigns.CampaignNotFound, "no Community benchmark")),
        (True, 0, (campaigns.CampaignRefused, "has no tasks")),
        (True, 5, 5),
    ],
    ids=["not published", "no members", "published"],
)
async def test_a_custom_benchmark_runs_only_when_published_with_members(
    published: bool, members: int | None, outcome: Any
) -> None:
    """A private, archived or deleting benchmark answers as missing; a published one
    counts its members, and none of the dataset's counts are read."""
    source = CampaignSource(custom_benchmark_id=uuid4())
    # The published read selects the benchmark's own id, or None when it is not live.
    found = source.custom_benchmark_id if published else None
    session = Reads({}, scalar=[found, members])

    if isinstance(outcome, int):
        assert await campaigns._task_total(session, source) == outcome
    else:
        with pytest.raises(outcome[0], match=outcome[1]):
            await campaigns._task_total(session, source)
    assert session.asked[COUNTS] == []
    (published_read,) = session.asked[PUBLISHED]
    assert set(bound(published_read)) == {source.custom_benchmark_id, "public"}
    if published:
        assert bound(session.asked[MEMBERS][0]) == [source.custom_benchmark_id]


async def test_pinning_copies_the_benchmark_members_and_counts_them() -> None:
    """The pin copies this benchmark's members onto this campaign in one write, and
    its count is the campaign's task total."""
    campaign, benchmark = uuid4(), uuid4()
    session = Reads({PIN: [Result([], rowcount=4)]})

    assert await campaigns._pin(session, campaign, benchmark) == 4
    (pin,) = session.asked[PIN]
    # Review finding shown invalid in part: `Reads` answers do not run the pin's insert,
    # so the columns it copies and its join on each task's version are SQL text only
    # (STA-264). Its binds are pinned: this campaign and benchmark, the open state, and
    # the 1 taken off each row number so ordinals start at 0.
    assert set(bound(pin)) == {campaign, benchmark, "open", 1}


#: A campaign read with its benchmark's name and org.
NAMED = ("Campaign", "coalesce", "org")
#: The list's count of readable campaigns.
TOTAL = ("count",)
#: The task pages' check that the campaign is readable.
FOUND = ("campaign_id",)
#: What the readable rule binds: a started campaign on public members, or on a
#: published benchmark.
READABLE = {"starting", "public", *PUBLIC_TASK}
VIEWER = Principal(user_id="viewer-2", role=Role.CONTRIBUTOR)


def stored(status: str, **fields: Any) -> Campaign:
    """A campaign row as a start writes it, started by OWNER."""
    values: dict[str, Any] = {
        "campaign_id": uuid4(),
        "dataset_id": uuid4(),
        "custom_benchmark_id": None,
        "started_by": OWNER.user_id,
        "status": status,
        "setup": setup_of(snapshot()),
        "harness": "codex",
        "harness_version": "0.50.0",
        "provider": "openai",
        "model": "gpt-5.5",
        "reasoning_effort": "high",
        "task_total": 3,
        "finished_count": 0,
        "running_count": 0,
        "claimed_count": 0,
        "contributor_count": 1,
        "created_at": EARLIER,
        "updated_at": LATER,
    }
    return Campaign(**(values | fields))


async def test_the_campaign_list_pages_its_rows_and_names_no_user() -> None:
    """Each listed campaign carries its benchmark's name and org, the total is every
    readable campaign, and no user id reaches the reader."""
    first = stored("filling")
    second = stored("ended", dataset_id=None, custom_benchmark_id=uuid4())
    session = Reads(
        {NAMED: [[(first, "swe-bench", "princeton"), (second, "mine", None)]]},
        scalar=[7],
    )

    page = await campaigns.list_campaigns(session, limit=2, offset=4)

    assert [(c.campaign_id, c.benchmark, c.benchmark_org) for c in page.items] == [
        (first.campaign_id, "swe-bench", "princeton"),
        (second.campaign_id, "mine", None),
    ]
    assert [(c.dataset_id, c.custom_benchmark_id) for c in page.items] == [
        (first.dataset_id, None),
        (None, second.custom_benchmark_id),
    ]
    assert (page.total, page.limit, page.offset) == (7, 2, 4)
    assert READABLE | {2, 4} <= set(bound(session.asked[NAMED][0]))
    assert set(bound(session.asked[TOTAL][0])) == READABLE
    assert OWNER.user_id not in page.model_dump_json()


@pytest.mark.parametrize(
    ("status", "viewer", "someone_else", "may_end"),
    [
        ("filling", OWNER, [], True),
        ("filling", VIEWER, [], False),
        ("open", OWNER, [False], True),
        ("open", OWNER, [True], False),
        ("ended", OWNER, [], False),
    ],
    ids=["filling starter", "filling viewer", "open alone", "open joined", "ended"],
)
async def test_a_viewer_reads_its_own_groups_and_whether_it_may_end(
    status: str, viewer: Principal, someone_else: list[bool], may_end: bool
) -> None:
    """A starter may end a filling campaign, or an open one nobody else joined; an
    ended one, or another viewer, may not."""
    campaign, group = stored(status), uuid4()
    session = Reads(
        {NAMED: [[(campaign, "swe-bench", "princeton")]]},
        scalar=someone_else,
        scalars=[[group]],
    )

    read = await campaigns.read_campaign(session, viewer, campaign.campaign_id)

    assert (read.viewer_group_ids, read.viewer_can_end) == ([group], may_end)
    assert read.viewer_ref == campaigns.contributor_ref(
        campaign.campaign_id, viewer.user_id
    )
    assert bound(session.asked[NAMED][0])[0] == campaign.campaign_id
    assert set(bound(session.asked[NAMED][0])) >= READABLE


async def test_a_campaign_the_reader_cannot_see_reads_as_missing() -> None:
    """A hidden or deleted campaign reads as missing, with no groups or tasks read; the
    read that found nothing carried the readable rule."""
    read, tasks = Reads({}), Reads({})
    with pytest.raises(campaigns.CampaignNotFound):
        await campaigns.read_campaign(read, OWNER, uuid4())
    with pytest.raises(campaigns.CampaignNotFound):
        await campaigns.list_campaign_tasks(tasks, uuid4(), limit=10, offset=0)

    assert set(bound(read.asked[NAMED][0])) >= READABLE
    assert set(bound(tasks.asked[FOUND][0])) >= READABLE


async def test_a_campaign_lists_its_tasks_in_pages_with_no_holder_id() -> None:
    """Each task carries its holder's opaque ref, never the user id behind it."""
    campaign = uuid4()
    tasks = [
        CampaignTask(
            campaign_id=campaign,
            task_id=uuid4(),
            ordinal=ordinal,
            task_name=f"task-{ordinal}",
            state="claimed",
            contributor_user_id=VIEWER.user_id,
            contributor_ref=campaigns.contributor_ref(campaign, VIEWER.user_id),
            contributor_label="viewer",
            return_count=0,
            claimed_at=EARLIER,
            updated_at=LATER,
        )
        for ordinal in (4, 5)
    ]
    session = Reads({}, scalar=[campaign, 9], scalars=[tasks])

    page = await campaigns.list_campaign_tasks(session, campaign, limit=2, offset=4)

    # Review finding shown invalid: the page's ordinal order is the query's ORDER BY,
    # which `Reads` does not run, so checking it would assert SQL text (STA-264); the
    # rows come back as queued, and paging and the opaque holder ref are what is pinned.
    assert [(t.task_id, t.ordinal, t.contributor_ref) for t in page.items] == [
        (row.task_id, row.ordinal, row.contributor_ref) for row in tasks
    ]
    assert (page.total, page.limit, page.offset) == (9, 2, 4)
    assert VIEWER.user_id not in page.model_dump_json()


async def test_a_campaign_gone_before_its_starter_answer_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A campaign deleted while its lock was awaited is left alone."""

    async def lock_campaigns(*_args: object, **_kwargs: object) -> None:
        """Take no lock: there is no database."""

    monkeypatch.setattr(campaigns, "lock_campaigns", lock_campaigns)
    session = Reads({})

    await campaigns.store_starter_may_end(session, uuid4())

    assert session.asked[("update", "Campaign")] == []
