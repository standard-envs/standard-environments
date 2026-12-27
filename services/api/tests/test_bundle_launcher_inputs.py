"""Register package-owned launcher metadata at the shared bundle indexer."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, ValidityGateResult
from ge_api.services import bundles
from ge_api.services.canonical_task_counts import refresh_canonical_member_readiness
from ge_api.services.task_taxonomy import ResolvedTaxonomy
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

_OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
_TASK_ID = UUID(int=71)
_OLDER_ARCHIVE = "sha256:" + "7" * 64
_TEAM = """
[[metadata.team.members]]
name = "worker"
cli = "codex"

[[metadata.team.members]]
name = "reviewer"
cli = "codex"
"""
_KEYED_INPUT = """
[[metadata.launcher_inputs]]
path = "team/launcher/crew.json"

[[metadata.launcher_inputs.rosters]]
location = ["pool"]
members.worker = {name = "w", fields = ["model"]}
"""
_SCRIPTED_TEAM = """
[[metadata.team.members]]
name = "planner"
cli = "script"

[[metadata.team.members]]
name = "translator"
cli = "script"

[[metadata.team.members]]
name = "checker"
cli = "script"
"""
_LIST_INPUT = """
[[metadata.launcher_inputs]]
path = "team/launcher/params.toml"

[[metadata.launcher_inputs.rosters]]
location = ["project", "people"]
name_key = "id"
members.translator = {name = "tr", fields = ["model"]}
"""


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Mock indexer database I/O and assign the row ID when it first flushes."""
    session = Mock(spec=AsyncSession)
    no_drafts = Mock(tuples=Mock(return_value=()))
    session.execute.side_effect = [no_drafts, ()]
    session.scalars.return_value = []

    def assign_task_id() -> None:
        """Model the primary-key default applied by the first flush."""
        for row in session.add_all.call_args.args[0]:
            if row.task_id is None:
                row.task_id = _TASK_ID

    session.flush.side_effect = assign_task_id
    monkeypatch.setattr(bundles, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(bundles, "org_refusals", AsyncMock(return_value=[None]))
    monkeypatch.setattr(
        bundles,
        "resolve_taxonomies",
        AsyncMock(return_value=[ResolvedTaxonomy(None, None, ())]),
    )
    return session


def _write_package(
    root: Path,
    *,
    mapping: str = _KEYED_INPUT,
    team: str = _TEAM,
    start_sh: str = "file",
    launcher_data: tuple[str, str] = (
        "crew.json",
        '{"pool":{"w":{"model":"same"},"r":{"model":"same"}}}',
    ),
) -> None:
    """Add authored team metadata and inert launcher files to the task."""
    task_toml = root / "task.toml"
    task_toml.write_text(task_toml.read_text() + team + mapping)
    launcher = root / "team/launcher"
    launcher.mkdir(parents=True)
    if start_sh == "file":
        (launcher / "start.sh").write_text("# inert")
    elif start_sh == "directory":
        (launcher / "start.sh").mkdir()
    filename, contents = launcher_data
    (launcher / filename).write_text(contents)


async def _prepare(
    root: Path, storage: ObjectStorage
) -> tuple[bundles.PreparedBundle, str]:
    """Stage an inert archive through the preparation used by both import routes."""
    upload = await storage.put_dir_layered(root)
    prepared = await bundles.prepare_stored_bundle(
        storage, upload.digest, unpacked_bytes=upload.size_bytes
    )
    return prepared, upload.digest


async def test_new_package_registers_its_authored_roster_on_the_stored_archive(
    bundle_dir: Path, bundle_storage: ObjectStorage, session: Mock
) -> None:
    """Bind the keyed roster to the new row and the post-stamp archive."""
    _write_package(bundle_dir)
    prepared, uploaded_digest = await _prepare(bundle_dir, bundle_storage)
    result = await bundles.index_prepared_bundle(session, _OWNER, prepared)

    assert result.created
    assert result.task.archive_digest == result.archive_digest != uploaded_digest
    assert result.task.launcher_input_declaration == {
        "task_id": str(_TASK_ID),
        "archive_digest": result.task.archive_digest,
        "inputs": [
            {
                "path": "team/launcher/crew.json",
                "mirrors": [],
                "rosters": [
                    {
                        "location": ["pool"],
                        "name_key": None,
                        "members": {"worker": {"name": "w", "fields": ["model"]}},
                    }
                ],
            }
        ],
    }


async def test_a_package_with_scripted_roles_registers_a_nested_toml_roster(
    bundle_dir: Path, bundle_storage: ObjectStorage, session: Mock
) -> None:
    """The same registration accepts named rows in a nested list."""
    _write_package(
        bundle_dir,
        mapping=_LIST_INPUT,
        team=_SCRIPTED_TEAM,
        launcher_data=(
            "params.toml",
            '[project]\npeople = [{id="chk",model="same"},'
            '{id="tr",model="same"},{id="pl",model="same"}]\n',
        ),
    )
    prepared, _ = await _prepare(bundle_dir, bundle_storage)
    result = await bundles.index_prepared_bundle(session, _OWNER, prepared)
    binding = result.task.launcher_input_declaration
    assert binding is not None
    assert binding["inputs"] == [
        {
            "path": "team/launcher/params.toml",
            "mirrors": [],
            "rosters": [
                {
                    "location": ["project", "people"],
                    "name_key": "id",
                    "members": {"translator": {"name": "tr", "fields": ["model"]}},
                }
            ],
        }
    ]


@pytest.mark.parametrize(
    ("mapping", "team", "start_sh"),
    [
        ("", _TEAM, "file"),
        (
            '\n[[metadata.launcher_inputs]]\npath = "team/launcher/crew.json"\n'
            "rosters = []\n",
            _TEAM,
            "file",
        ),
        (_KEYED_INPUT, "", "file"),
        (_KEYED_INPUT, _TEAM, "missing"),
        (_KEYED_INPUT, _TEAM, "directory"),
        (_KEYED_INPUT.replace("team/launcher/", "../"), _TEAM, "file"),
        (
            _KEYED_INPUT.replace("path =", 'task_id = "untrusted"\npath ='),
            _TEAM,
            "file",
        ),
        (
            _KEYED_INPUT.replace("path =", 'credential = "fixture"\npath ='),
            _TEAM,
            "file",
        ),
    ],
    ids=[
        "omitted",
        "empty-roster-list",
        "non-team-package",
        "plain-team",
        "launcher-directory",
        "parent-path",
        "author-supplied-task-id",
        "credential-field",
    ],
)
async def test_ineligible_or_invalid_metadata_leaves_the_new_version_unbound(
    bundle_dir: Path,
    bundle_storage: ObjectStorage,
    session: Mock,
    mapping: str,
    team: str,
    start_sh: str,
) -> None:
    """Keep an ordinary successful import when there is no valid package mapping."""
    _write_package(bundle_dir, mapping=mapping, team=team, start_sh=start_sh)
    prepared, _ = await _prepare(bundle_dir, bundle_storage)
    result = await bundles.index_prepared_bundle(session, _OWNER, prepared)
    assert result.created
    assert result.task.launcher_input_declaration is None


@pytest.mark.parametrize(
    ("old_archive", "externally_registered"),
    [(False, False), (False, True), (True, True)],
    ids=["unbound", "external", "external-on-older-archive"],
)
async def test_reused_digest_keeps_its_original_archive_and_declaration(
    bundle_dir: Path,
    bundle_storage: ObjectStorage,
    session: Mock,
    monkeypatch: pytest.MonkeyPatch,
    old_archive: bool,
    externally_registered: bool,
) -> None:
    """A relink preserves an external binding or the absence of one."""
    _write_package(bundle_dir)
    prepared, _ = await _prepare(bundle_dir, bundle_storage)
    archive = _OLDER_ARCHIVE if old_archive else prepared.archive_digest
    external = (
        {
            "task_id": str(_TASK_ID),
            "archive_digest": archive,
            "inputs": [
                {
                    "path": "team/launcher/external.json",
                    "rosters": [
                        {"members": {"worker": {"name": "w", "fields": ["model"]}}}
                    ],
                }
            ],
        }
        if externally_registered
        else None
    )
    existing = Task(
        task_id=_TASK_ID,
        org=prepared.metadata.org,
        name=prepared.metadata.name,
        version=1,
        digest=prepared.digest,
        archive_digest=archive,
        contributor_id="original-owner",
        tags=["team-harness"],
        launcher_input_declaration=deepcopy(external),
    )
    session.scalars.side_effect = [[existing], [ValidityGateResult(task_id=_TASK_ID)]]
    monkeypatch.setattr(bundles, "org_refusals", AsyncMock(return_value=[]))
    monkeypatch.setattr(bundles, "resolve_taxonomies", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.refresh_canonical_member_readiness",
        AsyncMock(spec=refresh_canonical_member_readiness),
    )

    result = await bundles.index_prepared_bundle(session, _OWNER, prepared)
    assert not result.created
    assert result.task.task_id == _TASK_ID
    assert result.task.archive_digest == archive
    assert result.task.launcher_input_declaration == external


@pytest.mark.parametrize("fork_line", [False, True], ids=["direct", "fork-line"])
async def test_fresh_version_binds_only_for_a_direct_team_package(
    bundle_dir: Path,
    bundle_storage: ObjectStorage,
    session: Mock,
    monkeypatch: pytest.MonkeyPatch,
    fork_line: bool,
) -> None:
    """A new direct version has its own binding. A derived fork line stays unbound."""
    _write_package(bundle_dir)
    prepared, _ = await _prepare(bundle_dir, bundle_storage)
    prior = SimpleNamespace(
        org=prepared.metadata.org,
        name=prepared.metadata.name,
        version=1,
        forked_from_digest=_OLDER_ARCHIVE if fork_line else None,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    session.execute.side_effect = [Mock(tuples=Mock(return_value=())), (prior,)]
    monkeypatch.setattr(bundles, "_supersede", AsyncMock())

    result = await bundles.index_prepared_bundle(session, _OWNER, prepared)
    assert result.created
    assert result.task.version == 2
    if fork_line:
        assert result.task.launcher_input_declaration is None
    else:
        binding = result.task.launcher_input_declaration
        assert binding is not None
        assert binding["task_id"] == str(_TASK_ID)
        assert binding["archive_digest"] == prepared.archive_digest


async def test_catalog_publication_does_not_register_launcher_inputs(
    bundle_dir: Path, bundle_storage: ObjectStorage, session: Mock
) -> None:
    """Catalog provenance keeps the direct-import registration inactive."""
    _write_package(bundle_dir)
    prepared, _ = await _prepare(bundle_dir, bundle_storage)
    result = await bundles.index_prepared_bundle(
        session, _OWNER, prepared, provenance=TaskProvenance.BENCHMARK_REFERENCE
    )
    assert result.created
    assert result.task.launcher_input_declaration is None


async def test_local_directory_ingest_keeps_its_existing_registration_behavior(
    bundle_dir: Path, bundle_storage: ObjectStorage, session: Mock
) -> None:
    """A preparation from local disk does not extract an archive declaration."""
    _write_package(bundle_dir)

    prepared = await bundles.prepare_bundle(bundle_storage, bundle_dir)
    result = await bundles.index_prepared_bundle(session, _OWNER, prepared)

    assert result.created
    assert result.task.launcher_input_declaration is None
