"""Private, idempotent import of checked-in documentation guides."""

import json
import tomllib
from pathlib import Path

import pytest
from test_docs_pages import ADMIN, READER, block, create, edit, publish

from ge_api.analysis_targets import PluginLaunch
from ge_api.routers.judges import OWNERS_JUDGE_REASON
from ge_api.services.docs_seed import SEED_MEDIA, load_seed_guides
from ge_api.services.owner_key_spend import OWNER_KEYS_SPEND_REFUSAL
from ge_api.services.plugin_runs import NO_OWN_CREDENTIAL, plugin_launch
from ge_api.services.run_group_lanes import EXECUTION_LANES
from ge_core.config import RunnerEnvironment
from ge_core.lanes import LANES
from ge_core.metering.payer import (
    OUTCOME_PAYERS,
    PAYER_ROWS,
    PLATFORM_FAILURE_REASONS,
    Payer,
)
from ge_core.ports.identity import Role
from ge_core.run_plugins import load_plugins, plugins_root

GUIDES = len(load_seed_guides())


@pytest.fixture(autouse=True)
def authenticated_requests_only(api_app, monkeypatch):
    """Exercise the real identity checks without the dev anonymous fallback."""
    identity = api_app.state.services.identity
    original = identity.authenticate

    async def explicit(headers):
        """Pass only requests that supply credentials to the dev provider."""
        if not any(key.lower() in {"authorization", "x-dev-user"} for key in headers):
            return None
        return await original(headers)

    monkeypatch.setattr(identity, "authenticate", explicit)


async def test_published_guides_play_their_checked_in_video(client, users):
    """A guide's video block plays for readers from the file under docs_seed/media."""
    media = next((SEED_MEDIA).glob("*.mp4"))
    url = f"/docs/videos/{media.stem}"
    assert (await client.get(url, headers=READER)).status_code == 404
    assert (await _update(client, publish=True)).status_code == 200
    played = await client.get(url, headers=READER)
    assert played.status_code == 200
    assert played.headers["content-type"] == "video/mp4"
    assert played.content == media.read_bytes()


async def test_import_is_idempotent_and_private(client, users):
    """Reimport retains every draft identity and does not publish them."""
    assert (await client.post("/docs/seed", headers=READER)).status_code == 403
    first = await client.post("/docs/seed", headers=ADMIN)
    assert first.status_code == 200, first.text
    created = first.json()["created"]
    assert len(created) == GUIDES
    edited = await edit(client, created[0], title="Private operator edit")
    repeated = await client.post("/docs/seed", headers=ADMIN)
    assert repeated.json() == {
        "created": [],
        "skipped": GUIDES,
        "existing": [p["id"] for p in created],
    }
    current = await client.get(
        f"/docs/pages/by-id/{created[0]['id']}?view=draft", headers=ADMIN
    )
    assert current.json()["revision_id"] == edited["revision_id"]
    assert current.json()["title"] == "Private operator edit"
    assert (await client.get("/docs/pages", headers=READER)).json()["total"] == 0


def test_credentials_guide_says_where_a_saved_key_or_sign_in_goes():
    """The guide names the native-key path and makes no API-returns-nothing claim."""
    guide = next(g for g in load_seed_guides() if g["slug"] == "settings-credentials")
    text = {
        block["id"]: "".join(item.get("text", "") for item in block["content"])
        for block in guide["blocks"]
        if isinstance(block["content"], list)
    }
    receives = text["settings-credentials-what-a-run-receives-p"]
    assert (
        "a harness that can only use its provider's own key is given yours" in receives
    )
    assert "never your provider key" not in receives
    kept = text["settings-credentials-how-secrets-are-kept-p"]
    assert "no page shows one again" in kept
    assert "no page or API returns one" not in kept


async def test_import_context_targets_point_to_their_named_sections(client, users):
    """Campaign, run, and review help opens the corresponding guide headings."""
    result = await client.post("/docs/seed", headers=ADMIN)
    assert result.status_code == 200, result.text
    expected = {
        "campaigns": "Start or join",
        "runs": "Runs and results",
        "review": "Review outputs",
        "task-qa": "Task QA",
    }
    found = {}
    for page in result.json()["created"]:
        blocks = {block["id"]: block for block in page["blocks"]}
        for target in page["targets"]:
            if target["key"] in expected:
                heading = blocks[target["block_id"]]
                assert heading["type"] == "heading"
                found[target["key"]] = "".join(
                    item["text"] for item in heading["content"]
                )
    assert found == expected


async def test_concurrent_first_imports_create_each_guide_once(
    isolated_engine, monkeypatch, bundle_storage
):
    """Separate imports serialize their read-and-create work under the write lock."""
    import asyncio

    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.db.tables.docs import DocPage
    from ge_api.services import docs_pages, docs_seed
    from ge_core.ports.identity import Principal, Role

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session, session.begin():
        session.add(User(user_id="seed-operator", role=Role.ADMIN))
    principal = Principal(user_id="seed-operator", role=Role.ADMIN)

    original = docs_pages.write_lock
    first_locked, second_waiting, release = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    calls = 0
    backends = set()

    async def held_lock(session):
        """Pause the first importer after it holds the real transaction lock."""
        nonlocal calls
        backends.add(await session.scalar(sa.text("select pg_backend_pid()")))
        calls += 1
        first = calls == 1
        if not first:
            second_waiting.set()
        await original(session)
        if first:
            first_locked.set()
            await release.wait()

    monkeypatch.setattr(docs_pages, "write_lock", held_lock)

    async def run_import():
        """Run the real importer with a separate database session."""
        async with factory() as session:
            return await docs_seed.import_guides(session, principal, bundle_storage)

    first = asyncio.create_task(run_import())
    second = None
    try:
        await asyncio.wait_for(first_locked.wait(), 5)
        second = asyncio.create_task(run_import())
        await asyncio.wait_for(second_waiting.wait(), 5)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(second), 0.1)
        release.set()
        created, skipped = await asyncio.gather(first, second)
    finally:
        release.set()
        await asyncio.gather(
            *(task for task in (first, second) if task is not None),
            return_exceptions=True,
        )
    assert len(backends) == 2
    assert len(created["created"]) == GUIDES
    assert skipped == {
        "created": [],
        "skipped": GUIDES,
        "existing": [page["id"] for page in created["created"]],
    }
    async with factory() as session:
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(DocPage))
            == GUIDES
        )


async def test_import_respects_historical_published_alias(client, users):
    """A renamed published guide keeps its identity and operator-authored draft."""
    original = (await client.post("/docs/seed", headers=ADMIN)).json()["created"][0]
    await publish(client, original)
    renamed = await edit(
        client, original, slug="renamed-seed-guide", title="Operator title"
    )
    await publish(client, renamed)
    repeated = await client.post("/docs/seed", headers=ADMIN)
    assert repeated.json()["created"] == []
    assert repeated.json()["existing"][0] == original["id"]
    current = await client.get(
        f"/docs/pages/by-id/{original['id']}?view=draft", headers=ADMIN
    )
    assert current.json()["revision_id"] == renamed["revision_id"]
    assert current.json()["title"] == "Operator title"


async def test_import_resolves_renamed_parent_for_new_child(client, users, monkeypatch):
    """A historical parent slug still resolves to its original stable identity."""
    from ge_api.services import docs_seed

    source = [{"slug": "seed-parent", "title": "Parent", "blocks": [block()]}]
    seed_root = Path(docs_seed.__file__).parents[1]
    seed_path = seed_root / "docs_seed.json"
    original_read = Path.read_text

    def seed_source(path, *args, **kwargs):
        """Use the evolving test source only at the configured seed paths."""
        if path == seed_path:
            return json.dumps([f"docs_seed/{item['slug']}.json" for item in source])
        by_path = {
            seed_root / f"docs_seed/{item['slug']}.json": item for item in source
        }
        return (
            json.dumps(by_path[path])
            if path in by_path
            else original_read(path, *args, **kwargs)
        )

    monkeypatch.setattr(Path, "read_text", seed_source)
    parent = (await client.post("/docs/seed", headers=ADMIN)).json()["created"][0]
    await publish(client, parent)
    await publish(client, await edit(client, parent, slug="renamed-parent"))
    source.append(
        {
            "slug": "seed-child",
            "title": "Child",
            "parent_slug": "seed-parent",
            "blocks": [block()],
        }
    )
    result = await client.post("/docs/seed", headers=ADMIN)
    assert result.status_code == 200, result.text
    assert result.json()["existing"] == [parent["id"]]
    assert result.json()["created"][0]["parent_id"] == parent["id"]


async def test_import_keeps_existing_context_bindings(client, users):
    """Import missing guides without taking contextual keys from existing drafts."""
    original = await create(
        client, slug="custom", targets=[{"key": "settings", "block_id": "intro"}]
    )
    result = await client.post("/docs/seed", headers=ADMIN)
    assert result.status_code == 200, result.text
    assert len(result.json()["created"]) == GUIDES
    credentials = next(
        page for page in result.json()["created"] if page["slug"] == "credentials"
    )
    assert all(target["key"] != "settings" for target in credentials["targets"])
    current = await client.get(
        f"/docs/pages/by-id/{original['id']}?view=draft", headers=ADMIN
    )
    assert current.json()["targets"] == original["targets"]


async def test_import_rejects_one_page_consuming_two_seed_slugs(client, users):
    """Report ambiguous historical aliases without creating or changing guides."""
    original = await create(client, slug="getting-started")
    await publish(client, original)
    renamed = await edit(client, original, slug="benchmarks")
    await publish(client, renamed)
    result = await client.post("/docs/seed", headers=ADMIN)
    assert result.status_code == 409, result.text
    assert "multiple starter guide" in result.json()["detail"]
    pages = await client.get("/docs/pages?view=draft", headers=ADMIN)
    assert pages.json()["total"] == 1


async def test_import_creates_no_registry_guide_or_binding(client, users):
    """Import no guide for the removed Registry page and bind none to its key."""
    result = await client.post("/docs/seed", headers=ADMIN)
    assert result.status_code == 200, result.text
    created = result.json()["created"]
    assert "registry" not in {page["slug"] for page in created}
    assert not [
        page["slug"]
        for page in created
        for target in page["targets"]
        if target["key"] == "registry"
    ]


async def test_import_migrates_legacy_combined_tasks_and_harnesses_guide(client, users):
    """Retire split route targets from a legacy combined guide while keeping edits."""
    published_blocks = [block("Published legacy body")]
    draft_blocks = [block("Operator draft body")]
    legacy = await create(
        client,
        slug="tasks-and-harnesses",
        title="Custom Tasks and Harnesses",
        blocks=published_blocks,
        targets=[
            {"key": "tasks", "block_id": "intro"},
            {"key": "harnesses", "block_id": "intro"},
            {"key": "contribute", "block_id": "intro"},
        ],
    )
    await publish(client, legacy)
    edited_legacy = await edit(
        client, legacy, title="Operator draft title", blocks=draft_blocks
    )
    result = await client.post("/docs/seed", headers=ADMIN)
    assert result.status_code == 200, result.text
    created = {page["slug"]: page for page in result.json()["created"]}
    assert "tasks" in created and "harnesses" in created
    assert created["tasks"]["published_revision_id"] is None
    assert created["harnesses"]["published_revision_id"] is None
    assert any(t["key"] == "tasks" for t in created["tasks"]["targets"])
    assert any(t["key"] == "harnesses" for t in created["harnesses"]["targets"])
    legacy_pub_before = (
        await client.get(
            f"/docs/pages/by-id/{legacy['id']}?view=published", headers=READER
        )
    ).json()
    assert legacy_pub_before["targets"] == [
        {"key": "tasks", "block_id": "intro"},
        {"key": "harnesses", "block_id": "intro"},
        {"key": "contribute", "block_id": "intro"},
    ]
    await publish(client, created["tasks"])
    legacy_pub_after_tasks = (
        await client.get(
            f"/docs/pages/by-id/{legacy['id']}?view=published", headers=READER
        )
    ).json()
    assert legacy_pub_after_tasks["targets"] == [
        {"key": "harnesses", "block_id": "intro"},
        {"key": "contribute", "block_id": "intro"},
    ]
    await publish(client, created["harnesses"])
    legacy_draft = (
        await client.get(f"/docs/pages/by-id/{legacy['id']}?view=draft", headers=ADMIN)
    ).json()
    assert legacy_draft["title"] == edited_legacy["title"]
    assert legacy_draft["blocks"] == draft_blocks
    assert legacy_draft["targets"] == [{"key": "contribute", "block_id": "intro"}]
    legacy_pub = (
        await client.get(
            f"/docs/pages/by-id/{legacy['id']}?view=published", headers=READER
        )
    ).json()
    assert legacy_pub["title"] == "Custom Tasks and Harnesses"
    assert legacy_pub["blocks"] == published_blocks
    assert legacy_pub["targets"] == [{"key": "contribute", "block_id": "intro"}]


async def test_import_preserves_draft_when_only_published_legacy_has_split_targets(
    client, users
):
    """Keep the operator draft pointer when a newer draft already dropped split keys."""
    legacy = await create(
        client,
        slug="tasks-and-harnesses",
        title="Published Combined Guide",
        targets=[
            {"key": "tasks", "block_id": "intro"},
            {"key": "harnesses", "block_id": "intro"},
            {"key": "contribute", "block_id": "intro"},
        ],
    )
    await publish(client, legacy)
    edited_legacy = await edit(
        client,
        legacy,
        slug="tasks",
        title="Renamed To Tasks",
        targets=[
            {"key": "tasks", "block_id": "intro"},
            {"key": "contribute", "block_id": "intro"},
        ],
    )
    result = await client.post("/docs/seed", headers=ADMIN)
    assert result.status_code == 200, result.text
    created = {page["slug"]: page for page in result.json()["created"]}
    assert "tasks" not in created and "harnesses" in created
    assert any(t["key"] == "harnesses" for t in created["harnesses"]["targets"])
    await publish(client, created["harnesses"])
    legacy_draft = (
        await client.get(f"/docs/pages/by-id/{legacy['id']}?view=draft", headers=ADMIN)
    ).json()
    assert legacy_draft["revision_id"] == edited_legacy["revision_id"]
    assert legacy_draft["title"] == "Renamed To Tasks"
    assert legacy_draft["targets"] == [
        {"key": "tasks", "block_id": "intro"},
        {"key": "contribute", "block_id": "intro"},
    ]
    legacy_pub = (
        await client.get(
            f"/docs/pages/by-id/{legacy['id']}?view=published", headers=READER
        )
    ).json()
    assert legacy_pub["title"] == "Published Combined Guide"
    assert legacy_pub["targets"] == [
        {"key": "tasks", "block_id": "intro"},
        {"key": "contribute", "block_id": "intro"},
    ]


async def test_import_migrates_legacy_runs_and_campaigns_split_targets(client, users):
    """Transfer runs, run-setup, campaigns, and task-qa keys from legacy guides."""
    starting_runs = await create(
        client,
        slug="starting-runs",
        title="Starting Runs",
        targets=[
            {"key": "run-agent", "block_id": "intro"},
            {"key": "run-grading", "block_id": "intro"},
            {"key": "run-execution", "block_id": "intro"},
        ],
    )
    results = await create(
        client,
        slug="results",
        title="Reading Results",
        targets=[
            {"key": "runs", "block_id": "intro"},
            {"key": "review", "block_id": "intro"},
        ],
    )
    benchmarks = await create(
        client,
        slug="benchmarks",
        title="Custom Benchmarks",
        blocks=[
            block("Intro"),
            {
                "id": "benchmarks-section-2",
                "type": "heading",
                "props": {"level": 2},
                "content": [
                    {"type": "text", "text": "Custom benchmarks", "styles": {}}
                ],
                "children": [],
            },
        ],
        targets=[
            {"key": "benchmarks", "block_id": "intro"},
            {"key": "campaigns", "block_id": "intro"},
        ],
    )
    task_qa = await create(
        client,
        slug="task-qa",
        title="Task QA",
        targets=[{"key": "task-qa", "block_id": "intro"}],
    )
    await publish(client, starting_runs)
    await publish(client, results)
    await publish(client, benchmarks)
    await publish(client, task_qa)
    await edit(
        client,
        benchmarks,
        title="Custom Benchmarks",
        targets=[{"key": "benchmarks", "block_id": "intro"}],
    )
    existing_campaigns = await create(
        client, slug="campaigns", title="Campaigns", targets=[]
    )
    existing_tasks = await create(
        client,
        slug="tasks",
        title="Tasks",
        targets=[
            {"key": "tasks", "block_id": "intro"},
            {"key": "tasks-custom-benchmarks", "block_id": "intro"},
        ],
    )
    result = await client.post("/docs/seed", headers=ADMIN)
    assert result.status_code == 200, result.text
    created = {page["slug"]: page for page in result.json()["created"]}
    assert "runs" in created and existing_campaigns["id"] in result.json()["existing"]
    tasks_draft = (
        await client.get(
            f"/docs/pages/by-id/{existing_tasks['id']}?view=draft", headers=ADMIN
        )
    ).json()
    assert {t["key"] for t in tasks_draft["targets"]} >= {
        "tasks",
        "tasks-custom-benchmarks",
        "tasks-create-benchmark",
        "tasks-build-agent",
    }
    trimmed_tasks = await edit(
        client,
        tasks_draft,
        title="Tasks",
        targets=[t for t in tasks_draft["targets"] if t["key"] != "tasks-build-agent"],
    )
    repeated = await client.post("/docs/seed", headers=ADMIN)
    assert repeated.status_code == 200, repeated.text
    tasks_after_reimport = (
        await client.get(
            f"/docs/pages/by-id/{existing_tasks['id']}?view=draft", headers=ADMIN
        )
    ).json()
    assert tasks_after_reimport["revision_id"] == trimmed_tasks["revision_id"]
    assert tasks_after_reimport["targets"] == trimmed_tasks["targets"]
    run_targets = {t["key"]: t["block_id"] for t in created["runs"]["targets"]}
    assert run_targets == {"runs": "runs-section-0"}
    assert {t["key"]: t["block_id"] for t in created["run-setup"]["targets"]} == {
        "run-agent": "run-setup-agent",
        "run-grading": "run-setup-grading",
        "run-execution": "run-setup-execution",
    }
    assert {t["key"]: t["block_id"] for t in created["review"]["targets"]} == {
        "review": "review-review-outputs",
    }
    campaigns_draft = (
        await client.get(
            f"/docs/pages/by-id/{existing_campaigns['id']}?view=draft", headers=ADMIN
        )
    ).json()
    assert [t["key"] for t in campaigns_draft["targets"]] == ["campaigns"]
    trimmed_campaigns = await edit(
        client, campaigns_draft, title="Campaigns", targets=[]
    )
    repeated_campaigns = await client.post("/docs/seed", headers=ADMIN)
    assert repeated_campaigns.status_code == 200, repeated_campaigns.text
    campaigns_after_reimport = (
        await client.get(
            f"/docs/pages/by-id/{existing_campaigns['id']}?view=draft", headers=ADMIN
        )
    ).json()
    assert campaigns_after_reimport["revision_id"] == trimmed_campaigns["revision_id"]
    assert campaigns_after_reimport["targets"] == []
    campaigns_draft = await edit(
        client,
        campaigns_after_reimport,
        title="Campaigns",
        targets=[{"key": "campaigns", "block_id": None}],
    )
    benchmarks_draft = (
        await client.get(
            f"/docs/pages/by-id/{benchmarks['id']}?view=draft", headers=ADMIN
        )
    ).json()
    assert benchmarks_draft["title"] == "Custom Benchmarks"
    assert benchmarks_draft["blocks"] == benchmarks["blocks"]
    assert benchmarks_draft["source_refs"] == benchmarks["source_refs"]
    assert {t["key"]: t["block_id"] for t in benchmarks_draft["targets"]} == {
        "benchmarks": "intro",
        "task-qa": None,
    }
    await publish(client, created["runs"])
    await publish(client, created["run-setup"])
    await publish(client, created["review"])
    await publish(client, campaigns_draft)
    await publish(client, benchmarks_draft)
    starting_runs_pub = (
        await client.get(
            f"/docs/pages/by-id/{starting_runs['id']}?view=published", headers=READER
        )
    ).json()
    assert starting_runs_pub["targets"] == []
    results_pub = (
        await client.get(
            f"/docs/pages/by-id/{results['id']}?view=published", headers=READER
        )
    ).json()
    assert results_pub["targets"] == []
    benchmarks_pub = (
        await client.get(
            f"/docs/pages/by-id/{benchmarks['id']}?view=published", headers=READER
        )
    ).json()
    assert {t["key"] for t in benchmarks_pub["targets"]} == {"benchmarks", "task-qa"}
    task_qa_pub = (
        await client.get(
            f"/docs/pages/by-id/{task_qa['id']}?view=published", headers=READER
        )
    ).json()
    assert task_qa_pub["targets"] == []


def _guide(slug, *targets, text="Body", title=None, parent=None):
    """Build one seed entry in the shape the checked-in guide files use."""
    return {
        "slug": slug,
        "title": title or slug.title(),
        "position": 0,
        "blocks": [block(text)],
        "targets": [{"key": key, "block_id": "intro"} for key in targets],
        "source_refs": ["okf/architectures/in-app-docs.md"],
        **({"parent_slug": parent} if parent else {}),
    }


def _seed(monkeypatch, *entries):
    """Make the update read these guides instead of the checked-in files."""
    from ge_api.services import docs_seed

    monkeypatch.setattr(docs_seed, "load_seed_guides", lambda: list(entries))


async def _update(client, publish=False, headers=ADMIN):
    """Call the operator update route."""
    return await client.post(
        "/docs/seed/update", headers=headers, json={"publish": publish}
    )


async def _draft(client, slug):
    """Read an operator's current draft of one guide."""
    response = await client.get(f"/docs/pages/{slug}?view=draft", headers=ADMIN)
    assert response.status_code == 200, response.text
    return response.json()


async def test_update_replaces_a_draft_and_keeps_the_old_one_in_history(
    client, users, monkeypatch
):
    """An operator's edit is replaced by the file and stays restorable."""
    _seed(monkeypatch, _guide("alpha", text="First"))
    assert (await _update(client, headers=READER)).status_code == 403
    assert (await _update(client)).json()["created"] == ["alpha"]
    edited = await edit(client, await _draft(client, "alpha"), title="Operator edit")
    _seed(monkeypatch, _guide("alpha", text="Second"))
    result = await _update(client)
    assert result.status_code == 200, result.text
    assert result.json()["updated"] == ["alpha"]
    current = await _draft(client, "alpha")
    assert current["title"] == "Alpha"
    assert current["blocks"][0]["content"][0]["text"] == "Second"
    history = await client.get(f"/docs/pages/{current['id']}/history", headers=ADMIN)
    assert edited["revision_id"] in {r["id"] for r in history.json()["items"]}
    assert (await client.get("/docs/pages", headers=READER)).json()["total"] == 0


async def test_update_writes_nothing_on_a_second_run(client, users, monkeypatch):
    """An unchanged guide appends no revision and publishes nothing again."""
    _seed(monkeypatch, _guide("alpha"), _guide("beta", "runs"))
    assert (await _update(client, publish=True)).status_code == 200
    before = (await _draft(client, "beta"))["revision_id"]
    repeated = (await _update(client, publish=True)).json()
    assert repeated == {
        "created": [],
        "updated": [],
        "unchanged": ["alpha", "beta"],
        "published": [],
    }
    assert (await _draft(client, "beta"))["revision_id"] == before


@pytest.mark.parametrize(
    ("first", "second"), [("alpha", "beta"), ("beta", "alpha")], ids=["down", "up"]
)
async def test_update_moves_a_target_between_guides_in_either_order(
    client, users, monkeypatch, first, second
):
    """A key can move to a guide before or after its old owner in the manifest."""
    _seed(monkeypatch, _guide(first, "campaigns"), _guide(second))
    assert (await _update(client, publish=True)).status_code == 200
    _seed(monkeypatch, _guide(first), _guide(second, "campaigns"))
    moved = await _update(client, publish=True)
    assert moved.status_code == 200, moved.text
    published = await client.get("/docs/pages", headers=READER)
    owners = {
        p["slug"]: [t["key"] for t in p["targets"]] for p in published.json()["items"]
    }
    assert owners == {first: [], second: ["campaigns"]}


async def test_update_publishes_the_checked_in_guides(client, users):
    """The real guide files publish together, then leave nothing to write."""
    first = await _update(client, publish=True)
    assert first.status_code == 200, first.text
    assert len(first.json()["created"]) == len(first.json()["published"]) == GUIDES
    repeated = (await _update(client, publish=True)).json()
    assert len(repeated["unchanged"]) == GUIDES
    assert repeated["published"] == []


async def test_import_leaves_a_moved_key_until_update_moves_it(
    client, users, monkeypatch
):
    """Import keeps a key on the guide holding it; only the update hands it over."""
    _seed(monkeypatch, _guide("alpha", "campaigns"))
    assert (await _update(client, publish=True)).status_code == 200
    _seed(monkeypatch, _guide("alpha"), _guide("beta", "campaigns"))
    imported = await client.post("/docs/seed", headers=ADMIN)
    assert imported.status_code == 200, imported.text
    assert (await _draft(client, "beta"))["targets"] == []
    held = (await _draft(client, "alpha"))["targets"]
    assert [target["key"] for target in held] == ["campaigns"]
    assert (await _update(client, publish=True)).status_code == 200
    moved = (await _draft(client, "beta"))["targets"]
    assert [target["key"] for target in moved] == ["campaigns"]


async def _retire_page(session, page_id):
    """Leave a page as production holds it: slug history but no draft or live copy."""
    from uuid import UUID

    from ge_api.db.tables.docs import DocPage

    page = await session.get_one(DocPage, UUID(page_id))
    page.revision_id = page.published_revision_id = None
    await session.flush()


async def test_update_brings_a_guide_back_on_the_retired_page_holding_its_slug(
    client, users, session, monkeypatch
):
    """A retired page keeps its slug, so the guide returns on that same page."""
    old = await create(client, slug="alpha", targets=[])
    await publish(client, old)
    await _retire_page(session, old["id"])
    _seed(monkeypatch, _guide("alpha", "campaigns"), _guide("beta", parent="alpha"))
    result = await _update(client, publish=True)
    assert result.status_code == 200, result.text
    assert result.json()["created"] == ["alpha", "beta"]
    assert result.json()["published"] == ["alpha", "beta"]
    assert (await _draft(client, "alpha"))["id"] == old["id"]
    assert (await _update(client, publish=True)).json()["unchanged"] == [
        "alpha",
        "beta",
    ]


async def test_import_handles_retired_pages_holding_guide_and_legacy_slugs(
    client, users, session, monkeypatch
):
    """Import revives a guide's retired page and skips a retired legacy one."""
    guide = await create(client, slug="alpha", targets=[])
    legacy = await create(client, slug="starting-runs", targets=[])
    await publish(client, guide)
    await publish(client, legacy)
    await _retire_page(session, guide["id"])
    await _retire_page(session, legacy["id"])
    _seed(monkeypatch, _guide("alpha", "run-agent"))
    imported = await client.post("/docs/seed", headers=ADMIN)
    assert imported.status_code == 200, imported.text
    assert [page["id"] for page in imported.json()["created"]] == [guide["id"]]
    held = (await _draft(client, "alpha"))["targets"]
    assert [target["key"] for target in held] == ["run-agent"]


async def test_update_refuses_one_page_matching_two_guides(client, users, monkeypatch):
    """A page renamed onto another guide's slug stops the update before any write."""
    page = await create(client, slug="alpha", targets=[])
    await publish(client, page)
    renamed = await edit(client, page, slug="beta")
    _seed(monkeypatch, _guide("alpha", text="First"), _guide("beta", text="Second"))
    result = await _update(client, publish=True)
    assert result.status_code == 409, result.text
    assert (await _draft(client, "beta"))["revision_id"] == renamed["revision_id"]


async def test_publishing_a_guide_after_update_drafts_takes_its_key(
    client, users, monkeypatch
):
    """A key that moved in a draft-only update publishes without a conflict."""
    _seed(monkeypatch, _guide("alpha", "campaigns"), _guide("beta"))
    assert (await _update(client, publish=True)).status_code == 200
    _seed(monkeypatch, _guide("alpha"), _guide("beta", "campaigns"))
    assert (await _update(client, publish=False)).status_code == 200
    await publish(client, await _draft(client, "beta"))
    published = await client.get("/docs/pages", headers=READER)
    owners = {
        p["slug"]: [t["key"] for t in p["targets"]] for p in published.json()["items"]
    }
    assert owners == {"alpha": [], "beta": ["campaigns"]}


async def test_publishing_touches_only_pages_holding_its_keys(
    client, users, monkeypatch
):
    """Publishing reads target metadata and rewrites only the page holding the key."""
    from ge_api.services import docs_pages

    _seed(monkeypatch, _guide("alpha", "campaigns"), _guide("beta"), _guide("gamma"))
    assert (await _update(client, publish=True)).status_code == 200
    _seed(monkeypatch, _guide("alpha"), _guide("beta", "campaigns"), _guide("gamma"))
    assert (await _update(client, publish=False)).status_code == 200
    original = docs_pages.retire_published_targets
    touched = []

    async def spy(session, principal, page, keys):
        """Record which page the publish rewrites."""
        touched.append(str(page.id))
        await original(session, principal, page, keys)

    monkeypatch.setattr(docs_pages, "retire_published_targets", spy)
    await publish(client, await _draft(client, "beta"))
    assert touched == [(await _draft(client, "alpha"))["id"]]


async def test_update_releases_a_target_held_by_a_page_outside_the_files(
    client, users, monkeypatch
):
    """An operator page that held the key gives it up on both sides."""
    other = await create(client, slug="operator-page", targets=[])
    other = await edit(
        client, other, targets=[{"key": "campaigns", "block_id": "intro"}]
    )
    await publish(client, other)
    _seed(monkeypatch, _guide("alpha", "campaigns"))
    result = await _update(client, publish=True)
    assert result.status_code == 200, result.text
    published = await client.get("/docs/pages", headers=READER)
    owners = {
        p["slug"]: [t["key"] for t in p["targets"]] for p in published.json()["items"]
    }
    assert owners == {"operator-page": [], "alpha": ["campaigns"]}


async def test_update_publishes_a_child_guide_with_its_parent(
    client, users, monkeypatch
):
    """A new nested guide publishes in the same step as its new parent."""
    _seed(monkeypatch, _guide("alpha"), _guide("child", parent="alpha"))
    result = await _update(client, publish=True)
    assert result.status_code == 200, result.text
    assert result.json()["published"] == ["alpha", "child"]
    pages = (await client.get("/docs/pages", headers=READER)).json()["items"]
    parent = next(p for p in pages if p["slug"] == "alpha")
    assert next(p for p in pages if p["slug"] == "child")["parent_id"] == parent["id"]


async def test_update_changes_nothing_when_any_guide_fails(
    isolated_engine, monkeypatch, bundle_storage
):
    """One invalid guide leaves every committed draft and publication as it was."""
    import sqlalchemy as sa
    from fastapi import HTTPException
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import User
    from ge_api.db.tables.docs import DocPage
    from ge_api.services import docs_pages, docs_seed
    from ge_core.ports.identity import Principal, Role

    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session, session.begin():
        session.add(User(user_id="seed-operator", role=Role.ADMIN))
    principal = Principal(user_id="seed-operator", role=Role.ADMIN)
    _seed(monkeypatch, _guide("alpha", text="First"))
    async with factory() as session:
        await docs_seed.update_guides(session, principal, bundle_storage, publish=True)
    _seed(monkeypatch, _guide("alpha", "runs", text="Second"), _guide("beta", "runs"))
    async with factory() as session:
        with pytest.raises(HTTPException) as failure:
            await docs_seed.update_guides(
                session, principal, bundle_storage, publish=True
            )
    assert failure.value.status_code == 409
    async with factory() as session:
        pages = list(await session.scalars(sa.select(DocPage)))
        assert len(pages) == 1
        _, draft = await docs_pages.page_revision(session, pages[0].id, "draft")
        assert json.loads(draft.blocks)[0]["content"][0]["text"] == "First"


async def test_update_names_a_guide_video_with_no_checked_in_file(
    client, users, monkeypatch
):
    """A guide naming media missing from docs_seed/media is refused by its digest."""
    sha = "e" * 64
    guide = _guide("alpha")
    guide["blocks"].append(
        {
            "id": "alpha-video",
            "type": "video",
            "props": {"url": f"/api/ge/docs/videos/{sha}", "caption": "Missing"},
            "children": [],
        }
    )
    _seed(monkeypatch, guide)
    response = await _update(client, publish=True)
    assert response.status_code == 422
    assert sha in response.json()["detail"]


def _block(slug: str, block_id: str) -> dict:
    """One block of a seeded guide, by id."""
    guide = next(g for g in load_seed_guides() if g["slug"] == slug)
    return next(b for b in guide["blocks"] if b["id"] == block_id)


def _inline(content: list) -> str:
    """Join inline runs, following a link into its text."""
    return "".join(i.get("text") or _inline(i.get("content", [])) for i in content)


def _table(slug: str, block_id: str) -> dict[str, str]:
    """A seeded table's body rows: each first cell to the rest of its row."""
    rows = _block(slug, block_id)["content"]["rows"][1:]
    cells = [[_inline(c["content"]) for c in row["cells"]] for row in rows]
    return {row[0]: " | ".join(row[1:]) for row in cells}


def test_getting_started_defines_a_round_and_says_who_can_read_a_run():
    """Round is a core term, the roles table has every role, readers end at visitors."""
    core = _table("getting-started", "getting-started-core-concepts-table")
    assert core["Round"].startswith("One attempt at every evaluation")
    roles = _table("getting-started", "getting-started-roles-table")
    assert set(roles) == {role.value for role in Role}
    readers = list(_table("getting-started", "getting-started-run-readers-table"))
    assert readers[0] == "The account that launched it"
    assert readers[-1] == "A signed-out visitor"
    owner_only = _block("getting-started", "getting-started-run-readers-owner-only")
    assert "admins and devs included" in _inline(owner_only["content"])


def test_run_setup_run_on_row_names_every_execution_lane():
    """A lane added to EXECUTION_LANES fails here until the Run on row names it."""
    run_on = _table("run-setup", "run-setup-execution-table")["Run on"]
    for lane in EXECUTION_LANES:
        assert lane.label in run_on


def test_analyze_guide_says_where_a_finished_report_opens():
    """SE analyze names the report page and the controls that link to it."""
    where = _inline(_block("analyze", "analyze-se-analyze-where")["content"])
    assert "/benchmarks/analyses/" in where
    assert "View analysis" in where


# Like test_product_name.py, these tests read web sources
# to pin the labels a guide quotes.
ROOT = Path(__file__).resolve().parents[3]
WEB = ROOT / "web" / "src"
AGENTS = ROOT / "services" / "api" / "src" / "ge_api" / "services" / "agents.py"

#: What the agent roster says of a route on the owner's keys (services/agents.py).
ROSTER_OWNER_REASON = "This harness runs only on the owner's own key."

_PAYER_WORDS = {Payer.USER: "You", Payer.PLATFORM: "The platform"}

#: The words the platform's failure row uses for each reason the platform pays.
#: The payer test's set check fails when a reason has no words here.
_PLATFORM_REASON_WORDS = {
    "sandbox_startup_loss": "sandbox did not start",
    "worker_lease_loss": "lost its lease",
    "capacity_unavailable": "no capacity",
    "platform_failure": "the platform itself failed",
    "runner_image_stale": "was stale",
    "runner_image_preparation_failed": "could not be prepared",
    "runner_code_unavailable": "runner code was missing",
    "gpu_shape_mismatch": "GPU shape did not fit",
    "terminal_result_processing_failed": "could not be processed",
    "run_result_missing": "ended with no result",
}

#: The same for the catch-all row, one entry per reason the user pays in PAYER_ROWS.
_USER_REASON_WORDS = {
    "rate_limit": "rate limit or error",
    "transient_provider_5xx": "rate limit or error",
    "authentication_failure": "configuration or credential",
    "configuration_failure": "configuration or credential",
    "schema_failure": "task or schema fault",
    "task_contract_failure": "task or schema fault",
    "void_trial": "void",
    "cancelled_trial": "cancelled trial",
    "cancelled": "cancelled trial",
    "model_failure": "model failure",
    "valid_zero_score": "zero score",
    "verifier_rejection": "verifier's rejection",
    "completed_unscored": "nothing scored",
}


def _text(block: dict) -> str:
    """A block's text: its inline runs, or every cell of a table in row order."""
    content = block.get("content") or []
    if isinstance(content, dict):
        rows = content["rows"]
        return " ".join(_inline(c["content"]) for r in rows for c in r["cells"])
    return _inline(content)


def _section(slug: str, heading_id: str) -> str:
    """The text under a heading, up to the next heading of its level or above."""
    blocks = next(g for g in load_seed_guides() if g["slug"] == slug)["blocks"]
    start = next(i for i, b in enumerate(blocks) if b["id"] == heading_id)
    level = blocks[start]["props"]["level"]
    text = []
    for each in blocks[start + 1 :]:
        if each["type"] == "heading" and each["props"]["level"] <= level:
            break
        text.append(_text(each))
    return " ".join(text)


def test_run_setup_who_pays_table_follows_each_lane_and_cost():
    """Each lane reads metered as LANES says, and every cost has a row."""
    rows = _table("run-setup", "run-setup-who-pays-table")
    # There is no gke row on purpose: LANES has none, as the docker lane serves gke
    # (ge_core/lanes.py), so the Local Docker row covers it.
    for lane in EXECUTION_LANES:
        metered = LANES[RunnerEnvironment(lane.provider)].meters_compute
        row = next(v for k, v in rows.items() if lane.label in k)
        assert row.startswith("Metered" if metered else "Not metered"), lane.label
    assert rows["Model calls on your own sign-in or API key"].startswith("You")
    assert rows["Model calls on the owner's keys"].startswith("The owner")
    assert rows["Model calls on a self-hosted server"].startswith("No one")
    assert rows["Plugin runs and Task QA chats"].startswith("Metered")


def test_run_setup_payer_table_follows_the_payer_rule():
    """Outcomes name their payers, and the platform's failure row every reason."""
    rows = _table("run-setup", "run-setup-attempt-payer-table")
    for outcome, payer in OUTCOME_PAYERS.items():
        row = rows[outcome.value.replace("_", " ").capitalize()]
        assert row.startswith(_PAYER_WORDS[payer]), outcome
    by_platform = {r.reason for r in PAYER_ROWS if r.payer is Payer.PLATFORM}
    assert by_platform | PLATFORM_FAILURE_REASONS == set(_PLATFORM_REASON_WORDS)
    platform_row = rows["Failed because of the platform"]
    assert platform_row.startswith(_PAYER_WORDS[Payer.PLATFORM])
    for words in _PLATFORM_REASON_WORDS.values():
        assert words in platform_row, words
    by_user = {r.reason for r in PAYER_ROWS if r.payer is Payer.USER}
    assert by_user == set(_USER_REASON_WORDS)
    other = rows["Failed for any other reason"]
    assert other.startswith(_PAYER_WORDS[Payer.USER])
    assert "any failure the platform did not cause" in other.lower()
    for words in _USER_REASON_WORDS.values():
        assert words in other, words
    assert rows["Launched by no account"].startswith(_PAYER_WORDS[Payer.PLATFORM])


def test_run_setup_quotes_each_refusal_of_the_owners_keys():
    """The words each surface shows for the owner's keys are in the guide as written."""
    # The guide says only the owner: may_spend_owner_keys also lets a local dev-header
    # fixture spend, a mode with no accounts to read a guide.
    text = _section("run-setup", "run-setup-owner-keys")
    refusals = (
        OWNER_KEYS_SPEND_REFUSAL,
        OWNERS_JUDGE_REASON,
        ROSTER_OWNER_REASON,
        NO_OWN_CREDENTIAL,
    )
    for refusal in refusals:
        assert refusal in text, refusal
    # agents.py raises the roster's reason as an inline literal, so read it there.
    assert ROSTER_OWNER_REASON in AGENTS.read_text()


def test_credentials_guide_sends_compute_questions_to_who_pays():
    """Credentials links Who pays rather than restating how compute is metered."""
    lead = _block("settings-credentials", "settings-credentials-p")["content"]
    assert any(run.get("href") == "/docs/run-setup" for run in lead)
    assert "meters container compute" not in _inline(lead)


def test_compute_usage_guide_names_what_the_page_shows():
    """Each label the Compute usage page draws is in the guide where it is explained."""
    page = (WEB / "app" / "(app)" / "settings" / "compute-usage.tsx").read_text()
    client = (WEB / "data" / "compute-usage-client.ts").read_text()
    parts = _table("settings-admin", "settings-admin-compute-usage-table")
    lines = _table("settings-admin", "settings-admin-compute-usage-lines")
    states = _table("settings-admin", "settings-admin-compute-usage-states")
    close = _inline(
        _block("settings-admin", "settings-admin-compute-usage-close")["content"]
    )
    assert set(parts) == {
        "Lines",
        "People",
        "Estimate accuracy",
        "Cloud Run by day",
        "Attempts",
    }
    assert set(lines) == {
        "Charged to people", "Platform", "Always-on", "Unattributed",
        "Credits", "Carried in", "Cent rounding", "Gap on billed",
    }  # fmt: skip
    assert set(states) == {
        "running", "unpriced", "pending export", "not billed per run", "no bill line",
    }  # fmt: skip
    for label in (*parts, *lines):
        assert label in page, label
    for label in states:
        assert label in client, label
    for label in ("Close month", "Invoice", "Difference", "Credits difference"):
        assert label in page and label in close, label
    assert all(word in parts["People"] for word in ("running", "unpriced", "unmatched"))
    text = _section("settings-admin", "settings-admin-compute-usage")
    assert text.startswith("Owner only")


def test_cli_guide_says_se_runs_from_a_checkout_with_the_python_it_declares():
    """Install says se is not published and names the Python floor ge-cli declares."""
    declared = tomllib.loads((ROOT / "cli" / "pyproject.toml").read_text())
    floor = declared["project"]["requires-python"].removeprefix(">=")
    install = _inline(_block("cli", "cli-set-up-p")["content"])
    assert "not published" in install
    assert f"Python {floor}" in install
    assert "docker" in _inline(_block("cli", "cli-set-up-p-2")["content"])


def test_plugins_guide_says_how_skill_refinement_is_reached():
    """Switch defaults match plugin_launch, and the controls named exist in the UI."""
    root = plugins_root()
    assert root is not None
    found = {p.manifest.title: p for p in load_plugins(root)}
    names = {
        PluginLaunch.EVERYONE: "Everyone",
        PluginLaunch.ADMINS: "Admins only",
        PluginLaunch.OFF: "Off",
    }
    rows = _table("settings-plugins", "settings-plugins-skill-refinement-table")
    for title in ("Task QA", "Skill refinement"):
        default = names[plugin_launch(found[title], None)]
        assert rows[title].startswith(default), title
    chat = (WEB / "components" / "task-qa" / "conversation.tsx").read_text()
    panel = (WEB / "components" / "task-qa" / "refinement.tsx").read_text()
    text = _section("settings-plugins", "settings-plugins-skill-refinement")
    for control, source in (
        ("Refine skills", chat),
        ("Prepare proposal", chat),
        ("Launch refinement", panel),
    ):
        assert control in source and control in text, control
