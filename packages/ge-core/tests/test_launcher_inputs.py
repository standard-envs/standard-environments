"""Resolve declared launcher fields from the archived inputs without editing them."""

import stat
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from ge_core.harbor import launcher_inputs
from ge_core.harbor.launch_options import LaunchOption
from ge_core.harbor.launcher_inputs import (
    LauncherInput,
    LauncherInputDeclaration,
    LauncherInputError,
    MemberPick,
    resolve_launcher_inputs,
)
from ge_core.layer_manifest import tree_entries
from ge_core.storage_stream import SMALL_OBJECT_BYTES
from ge_core.task_tree import ManifestPath, ManifestTree

_TASK = UUID(int=17)
_ARCHIVE = "sha256:" + "a" * 64
_TASK_TOML = b"""
[[metadata.team.members]]
name = "blue"
cli = "openhands"
model = "shared"
command = "openhands --model {model}"

[[metadata.team.members]]
name = "green"
cli = "openhands"
model = "shared"

[[metadata.team.members]]
name = "review"
cli = "codex"
model = "shared"
"""
_NATIVE = "team/launcher/pool/agents.json"


@pytest.mark.parametrize("missing_file", [False, True], ids=["member", "file"])
def test_missing_member_in_second_input_refuses_whole_selection(
    tmp_path: Path, missing_file: bool
) -> None:
    """The ordinary row cannot stand in for a missing native row."""
    ordinary, native = tmp_path / "task.toml", tmp_path / _NATIVE
    ordinary.write_bytes(_TASK_TOML)
    native.parent.mkdir(parents=True)
    source = b'{"workers":{"green":{"model":"shared"},"review":{"model":"shared"}}}'
    if not missing_file:
        native.write_bytes(source)
    declaration = LauncherInputDeclaration.model_validate(
        {
            "task_id": str(_TASK),
            "archive_digest": _ARCHIVE,
            "inputs": [
                {
                    "path": "task.toml",
                    "rosters": [
                        {
                            "location": ["metadata", "team", "members"],
                            "name_key": "name",
                            "members": {"blue": {"name": "blue", "fields": ["model"]}},
                        }
                    ],
                },
                {
                    "path": _NATIVE,
                    "rosters": [
                        {
                            "location": ["workers"],
                            "members": {"blue": {"name": "blue", "fields": ["model"]}},
                        }
                    ],
                },
            ],
        }
    )

    message = "cannot read the archived input" if missing_file else "blue.*missing"
    with pytest.raises(LauncherInputError, match=message):
        resolve_launcher_inputs(
            tmp_path,
            declaration,
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            picks={"blue": MemberPick(frozenset({"model"}))},
        )
    assert ordinary.read_bytes() == _TASK_TOML
    if missing_file:
        assert not native.exists()
    else:
        assert native.read_bytes() == source


@pytest.fixture
def registry() -> dict[str, tuple[LaunchOption, ...]]:
    """Supply option descriptors for the two harnesses used by the fixtures."""
    return {
        "openhands": (
            LaunchOption("num_retries", "int"),
            LaunchOption("disable_tool_calls", "bool"),
        ),
        "codex": (LaunchOption("disable_web_search", "bool"),),
    }


def _source(
    path: str = _NATIVE, *, mirrors: Sequence[str] = (), **roster: object
) -> LauncherInput:
    """Make an input with one native name distinct from the platform member name."""
    return LauncherInput.model_validate(
        {
            "path": path,
            "mirrors": mirrors,
            "rosters": [
                {
                    "location": ["workers"],
                    "members": {
                        "blue": {
                            "name": "slot-a",
                            "fields": [
                                "model",
                                "reasoning",
                                "num_retries",
                                "disable_tool_calls",
                            ],
                        }
                    },
                    **roster,
                }
            ],
        }
    )


def _declaration(source: LauncherInput) -> LauncherInputDeclaration:
    """Bind one input to the test version and archive."""
    return LauncherInputDeclaration(
        task_id=_TASK, archive_digest=_ARCHIVE, inputs=(source,)
    )


def _write_files(root: Path, files: dict[str, bytes]) -> None:
    """Write inert archive files under the test root."""
    for relative, raw in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)


@pytest.mark.parametrize("manifest", [False, True], ids=["directory", "manifest"])
@pytest.mark.parametrize("toml", [False, True], ids=["json-map", "toml-list"])
def test_resolves_declared_location_and_preserves_types(
    tmp_path: Path,
    manifest: bool,
    toml: bool,
    registry: dict[str, tuple[LaunchOption, ...]],
) -> None:
    """Both roots resolve only blue across independent roster shapes."""
    row: int | str
    if toml:
        source = _source(
            "conf/agents.toml", location=["runtime", "crew"], name_key="id"
        )
        raw = b"""
[[runtime.crew]]
id = "slot-b"
model = "shared"

[[runtime.crew]]
id = "slot-a"
model = "shared"
num_retries = 0
disable_tool_calls = false

[[runtime.crew]]
id = "review"
model = "shared"
"""
        row = 1
    else:
        source = _source(mirrors=["mirror/agents.json"])
        raw = b"""{"workers":{
            "slot-b":{"model":"shared"},
            "slot-a":{"model":"shared","num_retries":0,"disable_tool_calls":false,"reasoning":null},
            "review":{"model":"shared"}}}"""
        row = "slot-a"
    files = {
        "task.toml": _TASK_TOML,
        source.path: raw,
        f"decoy/{Path(source.path).name}": b"wrong input",
        **dict.fromkeys(source.mirrors, raw),
    }
    _write_files(tmp_path, files)
    (tmp_path / source.path).chmod(0o640)
    tree = ManifestTree(tuple(tree_entries(tmp_path)), files)
    result = resolve_launcher_inputs(
        tree.root if manifest else tmp_path,
        _declaration(source),
        task_id=_TASK,
        archive_digest=_ARCHIVE,
        picks={
            "blue": MemberPick(
                frozenset({"model", "reasoning", "num_retries", "disable_tool_calls"}),
                harness="openhands",
            )
        },
        registry_options=registry,
    )
    assert result is not None
    fields = {field.field: field for field in result}
    assert fields.keys() == {"model", "reasoning", "num_retries", "disable_tool_calls"}
    assert fields["model"].value == "shared"
    assert fields["model"].location == (*source.rosters[0].location, row, "model")
    assert type(fields["num_retries"].value) is int
    assert fields["num_retries"].value == 0
    assert fields["disable_tool_calls"].value is False
    assert fields["reasoning"].present is not toml
    assert fields["reasoning"].value is None
    for field in result:
        assert (field.member, field.path, field.mirrors) == (
            "blue",
            source.path,
            source.mirrors,
        )
    assert {key: (tmp_path / key).read_bytes() for key in files} == files
    assert stat.S_IMODE((tmp_path / source.path).stat().st_mode) == 0o640
    assert tree.changes() == {}


@pytest.mark.parametrize(
    ("raw", "name_key", "message"),
    [
        (
            b'{"workers":{"slot-a":{"model":"x"},"slot-a":{"model":"y"}}}',
            None,
            "ambiguous",
        ),
        (
            b'{"workers":[{"id":"slot-a","model":"x"},{"id":"slot-a","model":"y"}]}',
            "id",
            "member 'slot-a' is ambiguous",
        ),
        (
            b'{"workers":{"slot-a":{"num_retries":false}}}',
            None,
            "invalid field 'num_retries'",
        ),
        (
            b'{"workers":{"slot-a":{"disable_tool_calls":0}}}',
            None,
            "invalid field 'disable_tool_calls'",
        ),
        (
            b'{"workers":{"slot-a":{"num_retries":"0"}}}',
            None,
            "invalid field 'num_retries'",
        ),
    ],
)
def test_refuses_ambiguity_or_wrong_scalar(
    tmp_path: Path,
    raw: bytes,
    name_key: str | None,
    message: str,
    registry: dict[str, tuple[LaunchOption, ...]],
) -> None:
    """No duplicate name or coerced option value supplies a selected field."""
    _write_files(tmp_path, {"task.toml": _TASK_TOML, _NATIVE: raw})
    with pytest.raises(LauncherInputError, match=message):
        resolve_launcher_inputs(
            tmp_path,
            _declaration(_source(name_key=name_key)),
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            picks={
                "blue": MemberPick(
                    frozenset({"model", "num_retries", "disable_tool_calls"}),
                    "openhands",
                )
            },
            registry_options=registry,
        )


def test_options_follow_the_selected_harness(
    tmp_path: Path, registry: dict[str, tuple[LaunchOption, ...]]
) -> None:
    """A Codex pick cannot resolve an option that only the authored harness offers."""
    _write_files(
        tmp_path,
        {"task.toml": _TASK_TOML, _NATIVE: b'{"workers":{"slot-a":{"num_retries":0}}}'},
    )
    pick = MemberPick(frozenset({"num_retries"}), "openhands")
    declaration = _declaration(_source())
    value = resolve_launcher_inputs(
        tmp_path,
        declaration,
        task_id=_TASK,
        archive_digest=_ARCHIVE,
        picks={"blue": pick},
        registry_options=registry,
    )
    assert value is not None and value[0].value == 0
    with pytest.raises(LauncherInputError, match="supply registered options"):
        resolve_launcher_inputs(
            tmp_path,
            declaration,
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            picks={"blue": pick},
        )
    with pytest.raises(LauncherInputError, match="unsupported fields num_retries"):
        resolve_launcher_inputs(
            tmp_path,
            declaration,
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            picks={"blue": replace(pick, harness="codex")},
            registry_options=registry,
        )


@pytest.mark.parametrize(
    "data", [None, b'{"workers":{"slot-a":{"model":"different"}}}']
)
def test_mirror_must_exist_and_match(tmp_path: Path, data: bytes | None) -> None:
    """Both an absent mirror and a divergent mirror refuse the selected set."""
    mirror = "stage/agents.json"
    files = {
        "task.toml": _TASK_TOML,
        _NATIVE: b'{"workers":{"slot-a":{"model":"shared"}}}',
    }
    if data is not None:
        files[mirror] = data
    _write_files(tmp_path, files)
    with pytest.raises(LauncherInputError, match=mirror):
        resolve_launcher_inputs(
            tmp_path,
            _declaration(_source(mirrors=[mirror])),
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            picks={"blue": MemberPick(frozenset({"model"}))},
        )
    assert {key: (tmp_path / key).read_bytes() for key in files} == files


@pytest.mark.parametrize("manifest", [False, True], ids=["directory", "manifest"])
def test_identity_checked_before_opening_files(tmp_path: Path, manifest: bool) -> None:
    """An empty root proves the identity check happens before file reads."""
    root = ManifestTree((), {}).root if manifest else tmp_path
    picks = {"blue": MemberPick(frozenset({"model"}))}
    declaration = _declaration(_source())
    for task_id, archive in ((_TASK, "sha256:" + "b" * 64), (UUID(int=21), _ARCHIVE)):
        with pytest.raises(
            LauncherInputError, match="different task version or archive"
        ):
            resolve_launcher_inputs(
                root, declaration, task_id=task_id, archive_digest=archive, picks=picks
            )
    assert (
        resolve_launcher_inputs(
            root, declaration, task_id=UUID(int=21), archive_digest=_ARCHIVE, picks={}
        )
        == ()
    )
    assert (
        resolve_launcher_inputs(
            root, None, task_id=_TASK, archive_digest=_ARCHIVE, picks=picks
        )
        is None
    )


@pytest.mark.parametrize(
    "path",
    [
        "../agents.json",
        "/agents.json",
        "team//agents.json",
        r"C:\agents.json",
        "agents.sh",
    ],
)
def test_declaration_refuses_invalid_path(path: str) -> None:
    """Only exact archive-relative JSON and TOML names are admitted."""
    with pytest.raises(ValidationError, match="path"):
        _source(path)


@pytest.mark.parametrize("manifest", [False, True], ids=["directory", "manifest"])
def test_refuses_linked_input(tmp_path: Path, manifest: bool) -> None:
    """The manifest's link flag and disk confinement both refuse a linked roster."""
    files = {
        "task.toml": _TASK_TOML,
        "agents.json": b'{"workers":{"slot-a":{"model":"shared"}}}',
    }
    _write_files(tmp_path, files)
    native = tmp_path / _NATIVE
    native.parent.mkdir(parents=True)
    root: Path | ManifestPath
    if manifest:
        entries = tree_entries(tmp_path)
        target = next(entry for entry in entries if entry.path == "agents.json")
        link = replace(target, path=_NATIVE, link="../../../agents.json")
        root = ManifestTree(
            (*entries, link), {**files, _NATIVE: files["agents.json"]}
        ).root
    else:
        native.symlink_to(tmp_path / "agents.json")
        root = tmp_path
    with pytest.raises(LauncherInputError, match=_NATIVE):
        resolve_launcher_inputs(
            root,
            _declaration(_source()),
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            picks={"blue": MemberPick(frozenset({"model"}))},
        )


def test_refuses_known_but_undeclared_field(tmp_path: Path) -> None:
    """Finding blue in both rosters does not bind an undeclared CLI field."""
    _write_files(
        tmp_path,
        {"task.toml": _TASK_TOML, _NATIVE: b'{"workers":{"slot-a":{"cli":"codex"}}}'},
    )
    with pytest.raises(LauncherInputError, match="undeclared fields cli"):
        resolve_launcher_inputs(
            tmp_path,
            _declaration(_source()),
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            picks={"blue": MemberPick(frozenset({"cli"}))},
        )


def test_declaration_refuses_shared_native_row() -> None:
    """Two platform names cannot both bind to one physical row."""
    with pytest.raises(ValidationError, match="cannot share a row"):
        _source(
            members={
                "blue": {"name": "slot-a", "fields": ["model"]},
                "green": {"name": "slot-a", "fields": ["model"]},
            }
        )


def test_declaration_refuses_shared_mirror_path() -> None:
    """A file cannot serve as a source and another source's mirror."""
    first = _source(mirrors=["mirror/agents.json"])
    second = _source("mirror/agents.json")
    with pytest.raises(ValidationError, match="paths must be unique"):
        LauncherInputDeclaration(
            task_id=_TASK, archive_digest=_ARCHIVE, inputs=(first, second)
        )


def test_resolves_shared_field_in_ordinary_and_native_inputs(tmp_path: Path) -> None:
    """One pick can require distinct locations in the ordinary and native rosters."""
    _write_files(
        tmp_path,
        {
            "task.toml": _TASK_TOML,
            _NATIVE: b'{"workers":{"slot-a":{"model":"native"}}}',
        },
    )
    ordinary = _source(
        "task.toml",
        location=["metadata", "team", "members"],
        name_key="name",
        members={"blue": {"name": "blue", "fields": ["model"]}},
    )
    declaration = LauncherInputDeclaration(
        task_id=_TASK, archive_digest=_ARCHIVE, inputs=(ordinary, _source())
    )
    result = resolve_launcher_inputs(
        tmp_path,
        declaration,
        task_id=_TASK,
        archive_digest=_ARCHIVE,
        picks={"blue": MemberPick(frozenset({"model"}))},
    )
    assert result is not None
    assert [(field.path, field.location, field.value) for field in result] == [
        ("task.toml", ("metadata", "team", "members", 0, "model"), "shared"),
        (_NATIVE, ("workers", "slot-a", "model"), "native"),
    ]


@pytest.mark.parametrize("manifest", [False, True], ids=["directory", "manifest"])
def test_reader_accepts_input_already_available_above_fetch_default(
    tmp_path: Path, manifest: bool
) -> None:
    """A verified view can already hold a roster above the default fetch size."""
    raw = b'{"workers":{"slot-a":{"model":"shared"}}}' + b" " * SMALL_OBJECT_BYTES
    files = {"task.toml": _TASK_TOML, _NATIVE: raw}
    _write_files(tmp_path, files)
    root = (
        ManifestTree(tuple(tree_entries(tmp_path)), files).root
        if manifest
        else tmp_path
    )
    result = resolve_launcher_inputs(
        root,
        _declaration(_source()),
        task_id=_TASK,
        archive_digest=_ARCHIVE,
        picks={"blue": MemberPick(frozenset({"model"}))},
    )
    assert result is not None and len(result) == 1
    assert result[0].value == "shared"


@pytest.mark.parametrize("manifest", [False, True], ids=["directory", "manifest"])
def test_resolves_lead_and_workers_from_one_source(
    tmp_path: Path,
    manifest: bool,
    registry: dict[str, tuple[LaunchOption, ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lead object and named worker list share one source read and mirror check."""
    ordinary = (
        b'[[metadata.team.members]]\nname = "lead"\ncli = "codex"\nmodel = "shared"\n'
    )
    raw = b"""{
      "lead":{"label":"blue-window","cli":"codex","model":"shared"},
      "workers":[
        {"label":"green-window","model":"shared"},
        {"label":"blue-window","model":"shared","num_retries":0,"disable_tool_calls":false},
        {"label":"review","model":"shared"}
      ]
    }"""
    mirror = "stage/agents.json"
    files = {"task.toml": ordinary + _TASK_TOML, _NATIVE: raw, mirror: raw}
    _write_files(tmp_path, files)
    tree = ManifestTree(tuple(tree_entries(tmp_path)), files)
    modes = {path: (tmp_path / path).stat().st_mode for path in files}
    declaration = LauncherInputDeclaration.model_validate(
        {
            "task_id": str(_TASK),
            "archive_digest": _ARCHIVE,
            "inputs": [
                {
                    "path": "task.toml",
                    "rosters": [
                        {
                            "location": ["metadata", "team", "members"],
                            "name_key": "name",
                            "members": {
                                "lead": {"name": "lead", "fields": ["model"]},
                                "blue": {"name": "blue", "fields": ["model"]},
                            },
                        }
                    ],
                },
                {
                    "path": _NATIVE,
                    "mirrors": [mirror],
                    "rosters": [
                        {"members": {"lead": {"name": "lead", "fields": ["model"]}}},
                        {
                            "location": ["workers"],
                            "name_key": "label",
                            "members": {
                                "blue": {
                                    "name": "blue-window",
                                    "fields": [
                                        "model",
                                        "num_retries",
                                        "disable_tool_calls",
                                    ],
                                }
                            },
                        },
                    ],
                },
            ],
        }
    )
    reads: list[str] = []
    real_read = launcher_inputs._read

    def record_read(root: Path | ManifestPath, relative: str) -> bytes:
        """Count exact paths while using the real package reader."""
        reads.append(relative)
        return real_read(root, relative)

    monkeypatch.setattr(launcher_inputs, "_read", record_read)
    result = resolve_launcher_inputs(
        tree.root if manifest else tmp_path,
        declaration,
        task_id=_TASK,
        archive_digest=_ARCHIVE,
        picks={
            "lead": MemberPick(frozenset({"model"})),
            "blue": MemberPick(
                frozenset({"model", "num_retries", "disable_tool_calls"}), "openhands"
            ),
        },
        registry_options=registry,
    )
    assert result is not None and len(result) == 6
    by_field = {(item.path, item.member, item.field): item for item in result}
    assert by_field["task.toml", "lead", "model"].location == (
        "metadata",
        "team",
        "members",
        0,
        "model",
    )
    assert by_field["task.toml", "blue", "model"].location == (
        "metadata",
        "team",
        "members",
        1,
        "model",
    )
    assert by_field[_NATIVE, "lead", "model"].location == ("lead", "model")
    assert by_field[_NATIVE, "blue", "model"].location == ("workers", 1, "model")
    assert type(by_field[_NATIVE, "blue", "num_retries"].value) is int
    assert by_field[_NATIVE, "blue", "num_retries"].value == 0
    assert by_field[_NATIVE, "blue", "disable_tool_calls"].value is False
    assert all(item.mirrors == (mirror,) for item in result if item.path == _NATIVE)
    assert reads == ["task.toml", _NATIVE, mirror]
    assert {path: (tmp_path / path).read_bytes() for path in files} == files
    assert {path: (tmp_path / path).stat().st_mode for path in files} == modes
    assert tree.changes() == {}


@pytest.mark.parametrize(
    ("location", "name_key", "platform_name", "row_name", "message"),
    [
        ([], None, "blue", "slot", "roster locations must be unique"),
        (["workers"], "label", "lead", "slot", "one roster per input"),
        (["lead", "model", "workers"], "label", "blue", "slot", "field overlaps"),
        (["lead"], None, "blue", "model", "field overlaps"),
        (["workers", 0], None, "blue", "slot", r"location\.1"),
    ],
    ids=[
        "same-location",
        "same-member",
        "field-is-container-parent",
        "field-is-row",
        "index",
    ],
)
def test_declaration_rejects_overlapping_roster_ownership(
    location: list[str | int],
    name_key: str | None,
    platform_name: str,
    row_name: str,
    message: str,
) -> None:
    """File-level bindings protect each named row and its literal container path."""
    with pytest.raises(ValidationError, match=message):
        LauncherInput.model_validate(
            {
                "path": _NATIVE,
                "rosters": [
                    {"members": {"lead": {"name": "lead", "fields": ["model"]}}},
                    {
                        "location": location,
                        "name_key": name_key,
                        "members": {
                            platform_name: {"name": row_name, "fields": ["model"]}
                        },
                    },
                ],
            }
        )


@pytest.mark.parametrize(
    ("workers", "error"),
    [
        (b'[{"label":"green-slot","model":"shared"}]', "missing"),
        (
            b'[{"label":"blue-slot","model":"shared"},{"label":"blue-slot","model":"other"}]',
            "ambiguous",
        ),
    ],
    ids=["missing-worker", "duplicate-worker"],
)
def test_invalid_worker_refuses_combined_selection(
    tmp_path: Path, workers: bytes, error: str
) -> None:
    """A resolvable lead cannot produce a partial selection if a worker fails."""
    raw = b'{"lead":{"model":"shared"},"workers":' + workers + b"}"
    files = {"task.toml": _TASK_TOML, _NATIVE: raw}
    _write_files(tmp_path, files)
    declaration = _declaration(
        LauncherInput.model_validate(
            {
                "path": _NATIVE,
                "rosters": [
                    {"members": {"review": {"name": "lead", "fields": ["model"]}}},
                    {
                        "location": ["workers"],
                        "name_key": "label",
                        "members": {"blue": {"name": "blue-slot", "fields": ["model"]}},
                    },
                ],
            }
        )
    )
    picks = dict.fromkeys(("review", "blue"), MemberPick(frozenset({"model"})))
    with pytest.raises(LauncherInputError, match=f"blue-slot.*{error}"):
        resolve_launcher_inputs(
            tmp_path, declaration, task_id=_TASK, archive_digest=_ARCHIVE, picks=picks
        )
    assert {path: (tmp_path / path).read_bytes() for path in files} == files
