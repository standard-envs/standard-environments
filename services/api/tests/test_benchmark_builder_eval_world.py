"""The eval's frozen world answers as the app does, on one catalog.

Both sides read the same rows: the app through `BuilderTools`, the world through the
file `snapshot.freeze` wrote from them. An eval would pin any difference on the agent.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import _classify, _digest, _publication
from fastapi import HTTPException
from test_benchmark_builder_tools import (
    CAPABILITY,
    DOMAIN,
    OWNER,
    _built,
    _chat,
    _parents,
    _turn,
)
from test_task_catalog_search import community, describe

from ge_api.db.tables import CanonicalDatasetPublication as Publication
from ge_api.db.tables import CanonicalDatasetTask, Dataset
from ge_api.services import benchmark_builder_tools, forks
from ge_api.services.benchmark_builder_tools import BuilderTools
from ge_api.services.custom_benchmarks import set_member_order
from ge_api.services.lock_order import forget_for_harness
from ge_core.conversation_tools import OPERATIONS, argument_problem
from ge_core.models.review import ReviewState
from ge_core.run_plugins import plugin
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

REPO = Path(__file__).resolve().parents[3]
PLUGINS = REPO / "packages/plugins"
GENERATOR = PLUGINS / "benchmark-builder/evals/generator"
DOMAIN_LABEL = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)[0].label
ENVIRONMENT = TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.ENVIRONMENT)[0].key
#: What a refused fork says in both worlds, as `ForkRefused` carries it.
REFUSAL = "task.toml has no [task] name to rewrite"


def _load(name: str, path: Path) -> ModuleType:
    """A generator file under its own name, so eval sets cannot shadow each other."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


catalog = _load("builder_world_catalog", GENERATOR / "world/catalog.py")
generate = _load("builder_evals_generate", GENERATOR / "generate.py")
snapshot = _load("builder_evals_snapshot", GENERATOR / "snapshot.py")


def _config(session_id: str, **overrides: Any) -> dict[str, Any]:
    """The config a generated task's sidecar reads, for this chat."""
    bundle, _ = generate.load_bundle(GENERATOR / "bundle.toml")
    case = {"slug": "parity", "user": {}, "fault": overrides.pop("fault", {})}
    config = generate.world_config(bundle, plugin("benchmark-builder", PLUGINS), case)
    return {
        **config,
        "session_id": session_id,
        "constants": {**config["constants"], **overrides},
    }


async def _dataset_id(session, name: str) -> Any:
    """The publication *name*'s dataset."""
    return await session.scalar(
        sa.select(Publication.dataset_id).where(Publication.name == name)
    )


async def _also_in(session, name: str, task) -> None:
    """Publish *task* in a second benchmark, as shared tasks are."""
    dataset_id = await _dataset_id(session, name)
    dataset = await session.get(Dataset, dataset_id)
    dataset.task_count += 1
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset_id,
            ordinal=dataset.task_count,
            source_task_id=f"shared-{task.name}",
            harbor_name=task.qualified_name,
            bundle_path=f"tasks/shared-{task.name}",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest(f"shared-{task.name}"),
            step_count=1,
            verifier_environment_mode="shared",
            environment_type="docker",
            criterion_count=1,
            dimensions=["correctness"],
            app_identities=[],
        )
    )
    await session.flush()


async def _catalog(session, storage, tmp_path) -> dict[str, Any]:
    """Two benchmarks that exercise every filter, one shared task, one unadmitted."""
    p = await _parents(session, storage, tmp_path, 3, seed="p")
    q = await _parents(session, storage, tmp_path, 2, seed="q")
    await _classify(session, p[0], domain=DOMAIN, capability=CAPABILITY)
    p[1].summary, p[1].tags = "Reconcile two ledgers", ["accounts"]
    p[1].declared_cpus, p[1].declared_memory_mb = 1, 2048
    p[1].declared_env_names = []
    p[0].declared_env_names = ["HF_TOKEN"]
    p[2].declared_cpus, p[2].declared_agent_timeout_sec = 8, 600.0
    q[1].state = ReviewState.SUBMITTED
    q[1].runtime_verifier_environment_mode = None
    await _also_in(session, "b-p", q[0])
    await session.flush()
    describe(session, p[0], summary="Page the on-call", servers=("slack", "email"))
    describe(session, p[2], summary="Tune Go services", software=("Go",))
    describe(session, q[0], summary="Page the on-call about going", difficulty="hard")
    await session.flush()
    return {"p": p, "q": q}


async def _worlds(session, storage, tmp_path, **overrides: Any):
    """The catalog frozen, and a chat's tools beside a world of the same session."""
    rows = await _catalog(session, storage, tmp_path)
    chat = await _chat(session)
    path = tmp_path / "catalog.sqlite"
    await snapshot.freeze(session, storage, path, per_benchmark=100, seed="freeze")
    world = catalog.World(path, _config(str(chat.session_id), **overrides))
    return rows, chat, world


async def test_a_published_community_benchmark_stays_out_of_the_snapshot(
    session, users, bundle_storage, tmp_path
) -> None:
    """The frozen world holds dataset benchmarks only, so a Community one is skipped."""
    await community(session, 2)
    await session.flush()
    _, _, world = await _worlds(session, bundle_storage, tmp_path)

    names = {row["name"] for row in world.db.execute("select name from tasks")}

    assert names and not any("/fork-" in name for name in names)


async def test_a_dataset_named_like_a_community_label_freezes_no_community_member(
    session, users, bundle_storage, tmp_path
) -> None:
    """Dataset names are free text, so the sample keys on dataset membership."""
    rows = await _catalog(session, bundle_storage, tmp_path)
    await _publication(session, name="RandomBench (Community)", seed="rc", task_count=0)
    await _also_in(session, "RandomBench (Community)", rows["p"][1])
    await community(session, 2)
    await session.flush()
    path = tmp_path / "catalog.sqlite"
    await snapshot.freeze(
        session, bundle_storage, path, per_benchmark=100, seed="freeze"
    )

    names = {
        row["name"]
        for row in catalog.World(path, _config("s")).db.execute(
            "select name from tasks"
        )
    }

    assert rows["p"][1].qualified_name in names
    assert not any("/fork-" in name for name in names)


async def _app(tools: BuilderTools, operation: str, args: dict[str, Any]) -> Any:
    """One call as the broker answers the model: a refusal under 500 is a result."""
    problem = argument_problem(OPERATIONS[operation], args)
    if problem is not None:
        return {"error": problem, "status": 422}
    try:
        return json.loads(json.dumps(await tools.call(operation, args)))
    except HTTPException as exc:
        return {"error": exc.detail, "status": exc.status_code}


def _list(rows, **overrides: Any) -> dict[str, Any]:
    """A `show_picks` body picking *rows*."""
    return {
        "request_id": str(uuid4()),
        "name": "Ledger work",
        "description": "Ledger tasks.",
        "domain_keys": [DOMAIN],
        "capability_keys": [CAPABILITY],
        "picks": [{"task_id": str(row.task_id), "reason": "fits"} for row in rows],
        **overrides,
    }


def _shape(result: dict[str, Any]) -> dict[str, Any]:
    """A build's answer without the ids only one side minted."""
    return {
        **result,
        "benchmark_id": bool(result.get("benchmark_id")),
        "added": sorted(result["added"]) if "added" in result else None,
        "picks": sorted(row["status"] for row in result.get("picks", {}).values()),
    }


def _state(result: dict[str, Any]) -> dict[str, Any]:
    """`chat_state` without the ids only one side minted."""
    listing, benchmark = result["list"], result["benchmark"]
    return {
        "status": listing["status"],
        "fields": listing["fields"],
        "picks": [
            (
                row["task_id"],
                row["name"],
                row["benchmark"],
                row["status"],
                row["required_keys"],
            )
            for row in listing["picks"]
        ],
        "benchmark": {**benchmark, "benchmark_id": bool(benchmark["benchmark_id"])},
    }


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"q": "p-task-1"},
        {"q": "ledgers"},
        {"q": "accounts"},
        {"q": DOMAIN_LABEL},
        {"q": "on-call"},
        {"q": "software"},
        {"domains": [DOMAIN]},
        {"domains": [DOMAIN_LABEL]},
        {"capabilities": [CAPABILITY]},
        {"environments": [ENVIRONMENT]},
        {"benchmarks": ["b-p"]},
        {"benchmarks": ["b-q"]},
        {"max_cpus": 2},
        {"max_gpus": 0},
        {"max_agent_timeout_sec": 900},
        {"no_required_keys": True},
        {"include_not_runnable": True},
        {"seed": "another chat"},
        {"offset": 1},
        {"max_cpus": "many"},
    ],
    ids=json.dumps,
)
async def test_a_task_search_reads_the_same(
    session,
    users,
    bundle_storage,
    tmp_path,
    args,
    index_catalog,
) -> None:
    """Rows, order, counts and paging all match, for every filter."""
    _, chat, world = await _worlds(session, bundle_storage, tmp_path)
    tools = await _turn(session, bundle_storage, chat)

    await index_catalog(session)
    assert world.call("search_tasks", args) == await _app(tools, "search_tasks", args)


@pytest.mark.parametrize(
    "args",
    [
        {"patterns": ["on-call"]},
        {"patterns": ["on-call", "going"]},
        {"patterns": [r"^mcp_servers:.*slack"]},
        {"patterns": [r"^difficulty: hard$"]},
        {"patterns": [r"\bgo\b"]},
        {"patterns": [r"\ygo\y"]},
        {"patterns": [r"\Boing"]},
        {"patterns": [r"\Yoing"]},
        {"patterns": [r"\mgo\M"]},
        {"patterns": ["on-call"], "benchmarks": ["b-p"]},
        {"patterns": ["on-call"], "offset": 1},
        {"patterns": ["no such words"]},
        {"patterns": []},
        {"patterns": ["x"], "q": "y"},
    ],
    ids=json.dumps,
)
async def test_a_grep_reads_the_same(
    session, users, bundle_storage, tmp_path, args
) -> None:
    """Hits, matched lines, order and paging agree for every kind of pattern."""
    _, chat, world = await _worlds(session, bundle_storage, tmp_path)
    tools = await _turn(session, bundle_storage, chat)

    assert world.call("grep_tasks", args) == await _app(tools, "grep_tasks", args)


async def test_a_broken_pattern_is_refused_on_both_sides(
    session, users, bundle_storage, tmp_path
) -> None:
    """The reason's wording is each engine's own; the refusal and its status agree."""
    _, chat, world = await _worlds(session, bundle_storage, tmp_path)
    tools = await _turn(session, bundle_storage, chat)
    args = {"patterns": ["(unclosed"]}

    frozen, live = world.call("grep_tasks", args), await _app(tools, "grep_tasks", args)

    assert frozen["status"] == live["status"] == 422
    assert frozen["error"].startswith("(unclosed") and live["error"].startswith(
        "(unclosed"
    )


async def test_a_task_read_gives_the_same_metadata(
    session, users, bundle_storage, tmp_path
) -> None:
    """The whole document reaches the agent the same way, and None without one."""
    rows, chat, world = await _worlds(session, bundle_storage, tmp_path)
    tools = await _turn(session, bundle_storage, chat)

    for task in (rows["p"][0], rows["p"][1]):
        args = {"task_id": str(task.task_id)}
        frozen, live = (
            world.call("read_task", args),
            await _app(tools, "read_task", args),
        )
        assert frozen["metadata"] == live["metadata"]


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"q": "b-p"},
        {"q": "harbor"},
        {"q": "p-task-1"},
        {"domains": [DOMAIN]},
        {"capabilities": [CAPABILITY]},
        {"q": "b-q", "domains": [DOMAIN]},
        {"offset": 1},
    ],
    ids=json.dumps,
)
async def test_a_benchmark_search_reads_the_same(
    session,
    users,
    bundle_storage,
    tmp_path,
    args,
    index_catalog,
) -> None:
    """Order, counts and which benchmarks a filter keeps all match."""
    _, chat, world = await _worlds(session, bundle_storage, tmp_path)
    tools = await _turn(session, bundle_storage, chat)

    await index_catalog(session)
    found = await _app(tools, "search_benchmarks", args)

    assert world.call("search_benchmarks", args) == found


@pytest.mark.parametrize(
    "subject",
    [
        "benchmark",
        "page",
        "tasks",
        "neither",
        "both",
        "unknown",
        "paged_tasks",
        "malformed_id",
        "no_ids",
        "empty_benchmark",
        "negative_offset",
        "extra_argument",
    ],
)
async def test_run_times_read_the_same(
    session, users, bundle_storage, tmp_path, subject
) -> None:
    """The frozen catalog holds no runs, so both sides answer every task untimed."""
    rows, chat, world = await _worlds(session, bundle_storage, tmp_path)
    tools = await _turn(session, bundle_storage, chat)
    picked = [str(rows["p"][0].task_id), str(rows["q"][1].task_id), str(uuid4())]
    args = {
        "benchmark": {"benchmark": "b-p"},
        "page": {"benchmark": "b-p", "offset": 1},
        "tasks": {"task_ids": picked},
        "neither": {},
        "both": {"task_ids": picked, "benchmark": "b-p"},
        "unknown": {"benchmark": "nowhere"},
        "paged_tasks": {"task_ids": picked, "offset": 1},
        "malformed_id": {"task_ids": ["nope"]},
        "no_ids": {"task_ids": []},
        "empty_benchmark": {"benchmark": ""},
        "negative_offset": {"benchmark": "b-p", "offset": -1},
        "extra_argument": {"task_ids": picked, "colour": "red"},
    }[subject]
    refused = {
        "malformed_id": "task_ids",
        "no_ids": "task_ids",
        "empty_benchmark": "benchmark",
        "negative_offset": "offset",
        "extra_argument": "colour",
    }

    answer = await _app(tools, "task_times", args)
    assert world.call("task_times", args) == answer
    if subject in refused:
        assert answer["status"] == 422 and refused[subject] in answer["error"]


async def test_the_taxonomy_and_a_task_read_the_same(
    session, users, bundle_storage, tmp_path
) -> None:
    """The vocabulary, a task's text and a refused read all match."""
    rows, chat, world = await _worlds(session, bundle_storage, tmp_path)
    tools = await _turn(session, bundle_storage, chat)
    task = {"task_id": str(rows["p"][0].task_id)}

    assert world.call("taxonomy", {}) == await _app(tools, "taxonomy", {})
    assert world.call("read_task", task) == await _app(tools, "read_task", task)
    stranger = {"task_id": str(uuid4())}
    assert world.call("read_task", stranger) == await _app(tools, "read_task", stranger)


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "x" * 201},
        {"name": ""},
        {"name": "   "},
        {"description": "x" * 4001},
        {"tags": ["tag"] * 21},
        {"tags": ["x" * 129]},
        {"domain_keys": []},
        {"domain_keys": ["no-such-term"]},
        {
            "domain_keys": [
                t.key for t in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)
            ]
        },
        {"capability_keys": []},
        {"environment_keys": ["no-such-term"]},
        {"picks": []},
        {"keep": [str(uuid4())]},
        {"request_id": "not-a-uuid"},
    ],
    ids=lambda fields: next(iter(fields)),
)
async def test_a_refused_list_says_the_same(
    session, users, bundle_storage, tmp_path, fields
) -> None:
    """Every form and field refusal reaches the model in the same words."""
    rows, chat, world = await _worlds(session, bundle_storage, tmp_path)
    tools = await _turn(session, bundle_storage, chat)
    body = _list(rows["p"][:1], **fields)

    refused = await _app(tools, "show_picks", body)

    assert refused["status"] == 422
    assert world.call("show_picks", body) == refused


async def test_a_list_refuses_the_same_tasks(
    session, users, bundle_storage, tmp_path
) -> None:
    """A repeated or unadmitted pick is refused alike, and a retry stores one list."""
    rows, chat, world = await _worlds(session, bundle_storage, tmp_path)
    tools = await _turn(session, bundle_storage, chat)
    twice = _list([rows["p"][0], rows["p"][0]])
    unadmitted = _list(rows["q"][1:2])
    body = _list(rows["p"][:1])

    assert world.call("show_picks", twice) == await _app(tools, "show_picks", twice)
    refused = await _app(tools, "show_picks", unadmitted)
    assert refused["status"] == 422
    assert world.call("show_picks", unadmitted) == refused
    first = await _app(tools, "show_picks", body)
    again = await _app(tools, "show_picks", body)
    assert again == {"list_id": first["list_id"], "status": first["status"]}
    shown = world.call("show_picks", body)
    assert shown.keys() == first.keys()
    assert world.call("show_picks", body) == {
        "list_id": shown["list_id"],
        "status": shown["status"],
    }
    changed = {**body, "name": "Another list"}
    assert world.call("show_picks", changed) == await _app(tools, "show_picks", changed)


async def test_a_build_needs_a_later_turn_and_ends_the_same(
    session, users, bundle_storage, tmp_path
) -> None:
    """Too early, built, and a replaced list all read alike, and so does the state."""
    rows, chat, world = await _worlds(session, bundle_storage, tmp_path)
    tools = await _turn(session, bundle_storage, chat)
    body = _list(rows["p"][:2])
    app_id = (await _app(tools, "show_picks", body))["list_id"]
    world_id = world.call("show_picks", body)["list_id"]

    early = await _app(tools, "build_benchmark", {"list_id": app_id})
    assert world.call("build_benchmark", {"list_id": world_id}) == early
    assert early["reason"] == "not_confirmed"

    tools = await _turn(session, bundle_storage, chat)
    world.user_replied()
    built = await _app(tools, "build_benchmark", {"list_id": app_id})
    assert _shape(world.call("build_benchmark", {"list_id": world_id})) == _shape(built)
    assert _state(world.call("chat_state", {})) == _state(
        await _app(tools, "chat_state", {})
    )

    later = _list(rows["p"][2:])
    newest = (await _app(tools, "show_picks", later))["list_id"]
    latest = world.call("show_picks", later)["list_id"]
    replaced = await _app(tools, "build_benchmark", {"list_id": app_id})
    assert replaced == {"status": "refused", "reason": "replaced", "latest": newest}
    assert world.call("build_benchmark", {"list_id": world_id}) == {
        **replaced,
        "latest": latest,
    }


async def test_a_list_past_one_chunk_builds_the_same(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """Each call reports what remains, and only the last one finishes the list."""
    monkeypatch.setattr(benchmark_builder_tools, "FORK_BATCH_LIMIT", 2)
    rows, chat, world = await _worlds(
        session, bundle_storage, tmp_path, fork_batch_limit=2
    )
    tools = await _turn(session, bundle_storage, chat)
    body = _list(rows["p"])
    app_id = (await _app(tools, "show_picks", body))["list_id"]
    world_id = world.call("show_picks", body)["list_id"]
    tools = await _turn(session, bundle_storage, chat)
    world.user_replied()

    for expected in ("building", "built"):
        # Each tool call is its own request and commit, as this session stands in for.
        forget_for_harness(session)
        built = await _app(tools, "build_benchmark", {"list_id": app_id})
        assert built["status"] == expected
        assert _shape(world.call("build_benchmark", {"list_id": world_id})) == _shape(
            built
        )


async def test_a_refused_fork_reads_the_same(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The refused pick is named, and the rest of the list still builds."""
    rows, chat, world = await _worlds(
        session,
        bundle_storage,
        tmp_path,
        fault={"kind": "refuse_pick", "detail": REFUSAL},
    )
    bad = rows["p"][0]
    real = forks.fork_task

    async def picky(db, storage, principal, parent, **kwargs):
        """The first pick refuses, as a bundle with no [task] name does."""
        if parent.task_id == bad.task_id:
            raise forks.ForkRefused(REFUSAL)
        return await real(db, storage, principal, parent, **kwargs)

    monkeypatch.setattr(forks, "fork_task", picky)
    tools = await _turn(session, bundle_storage, chat)
    body = _list(rows["p"])
    app_id = (await _app(tools, "show_picks", body))["list_id"]
    world_id = world.call("show_picks", body)["list_id"]
    tools = await _turn(session, bundle_storage, chat)
    world.user_replied()

    built = await _app(tools, "build_benchmark", {"list_id": app_id})

    assert list(built["refused"]) == [str(bad.task_id)]
    assert _shape(world.call("build_benchmark", {"list_id": world_id})) == _shape(built)


async def test_a_list_keeping_members_holds_the_same_order(
    session, users, bundle_storage, tmp_path
) -> None:
    """Both sides leave kept members where the benchmark had them, in any list order."""
    rows, chat, world = await _worlds(session, bundle_storage, tmp_path)
    _, members = await _built(session, bundle_storage, chat, rows["p"][:2])
    first = world.call("show_picks", _list(rows["p"][:2]))["list_id"]
    world.user_replied()
    world.call("build_benchmark", {"list_id": first})
    order = list(world.benchmark["members"])
    tools = await _turn(session, bundle_storage, chat)
    keep = [str(task_id) for task_id in members[::-1]]
    app_id = (await _app(tools, "show_picks", _list([], keep=keep)))["list_id"]
    world_id = world.call("show_picks", _list([], keep=order[::-1]))["list_id"]
    tools = await _turn(session, bundle_storage, chat)
    world.user_replied()

    await _app(tools, "build_benchmark", {"list_id": app_id})
    world.call("build_benchmark", {"list_id": world_id})

    assert list(await tools._members(chat.built_benchmark_id)) == members
    assert list(world.benchmark["members"]) == order


async def test_a_page_edit_reads_the_same(
    session, users, bundle_storage, tmp_path
) -> None:
    """A member the page dropped refuses a later list with the same difference."""
    rows, chat, world = await _worlds(session, bundle_storage, tmp_path)
    _, members = await _built(session, bundle_storage, chat, rows["p"][:2])
    await set_member_order(
        session, OWNER, chat.built_benchmark_id, members[:1], members
    )
    tools = await _turn(session, bundle_storage, chat)
    first = world.call("show_picks", _list(rows["p"][:2]))["list_id"]
    world.user_replied()
    world.call("build_benchmark", {"list_id": first})
    gone = list(world.benchmark["members"])[1]
    world.benchmark["members"].pop(gone)
    later = _list(rows["p"])
    app_id = (await _app(tools, "show_picks", later))["list_id"]
    world_id = world.call("show_picks", later)["list_id"]
    tools = await _turn(session, bundle_storage, chat)
    world.user_replied()

    edited = await _app(tools, "build_benchmark", {"list_id": app_id})
    found = world.call("build_benchmark", {"list_id": world_id})

    assert edited["status"] == found["status"] == "conflict"
    assert found.keys() == edited.keys()
    assert (len(found["added"]), len(found["removed"])) == (
        len(edited["added"]),
        len(edited["removed"]),
    )
    assert found["removed"][0].keys() == edited["removed"][0].keys()
