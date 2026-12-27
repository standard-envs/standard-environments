"""Prepare a private archive copy with selected launcher settings."""

import json
import shutil
import stat
import tomllib
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from ge_cli_core.repo_manifest import restore_package
from ge_core.harbor import launcher_inputs
from ge_core.harbor.launch_options import LaunchOption, Scalar
from ge_core.harbor.launcher_inputs import (
    LauncherInput,
    LauncherInputDeclaration,
    LauncherInputError,
)
from ge_core.layer_manifest import tree_entries
from ge_core.task_tree import ManifestTree

_TASK = UUID(int=17)
_ARCHIVE = "sha256:" + "a" * 64
_ORDINARY = b"""# Preserve the authored roster.

[verifier]
timeout_sec = 60

[[metadata.team.members]]
name = "blue"
cli = "codex"
model = "openai/shared" # same model as green
command = "codex --model {model}"

[[metadata.team.members]]
name = "green"
cli = "codex"
model = "openai/shared"

[[metadata.team.members]]
name = "review"
cli = "codex"
model = "openai/shared"
reasoning = "medium"
"""
_SOURCE = "environment/crew.json"
_MIRROR = "team/launcher/settings/crew.json"
_NATIVE = b"""{
  "judge": {"cli": "codex", "model": "openai/shared", "reasoning": "medium"},
  "workers": [
    {"slot": "slot-b", "cli": "codex", "model": "openai/shared"},
    {"slot": "slot-a", "cli": "codex", "model": "openai/shared"}
  ]
}
"""
_REGISTRY = {
    "codex": (LaunchOption("disable_web_search", "bool"),),
    "openhands": (
        LaunchOption("num_retries", "int"),
        LaunchOption("disable_tool_calls", "bool"),
    ),
}


def _archive(root: Path, **files: bytes) -> Path:
    """Write the inert files in the archive layout used by restore_package."""
    for location, raw in {
        "task.toml": _ORDINARY,
        "team/launcher/start.sh": b"#!/bin/sh\nexit 23\n",
        **files,
    }.items():
        path = root / location
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        path.chmod(0o640)
    return root


def _declaration(*sources: LauncherInput) -> LauncherInputDeclaration:
    """Bind the ordinary and supplied native sources to one archive identity."""
    ordinary = LauncherInput.model_validate(
        {
            "path": "task.toml",
            "rosters": [
                {
                    "location": ["metadata", "team", "members"],
                    "name_key": "name",
                    "members": {
                        name: {"name": name, "fields": ["cli", "model", "reasoning"]}
                        for name in ("blue", "green", "review")
                    },
                }
            ],
        }
    )
    return LauncherInputDeclaration(
        task_id=_TASK, archive_digest=_ARCHIVE, inputs=(ordinary, *sources)
    )


def _json_input(*, mirrors: tuple[str, ...] = ()) -> LauncherInput:
    """Bind both named workers and the separate judge object in one input."""
    return LauncherInput.model_validate(
        {
            "path": _SOURCE,
            "mirrors": mirrors,
            "rosters": [
                {
                    "members": {
                        "review": {"name": "judge", "fields": ["model", "reasoning"]},
                    },
                },
                {
                    "location": ["workers"],
                    "name_key": "slot",
                    "members": {
                        name: {
                            "name": slot,
                            "fields": [
                                "cli",
                                "model",
                                "reasoning",
                                "num_retries",
                                "disable_tool_calls",
                            ],
                        }
                        for name, slot in (("blue", "slot-a"), ("green", "slot-b"))
                    },
                },
            ],
        }
    )


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    """Return the exact regular-file bytes and modes in a fixture."""
    return {
        path.relative_to(root).as_posix(): (
            path.read_bytes(),
            stat.S_IMODE(path.stat().st_mode),
        )
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


def test_prepares_one_named_row_and_its_mirror_before_restore(tmp_path: Path) -> None:
    """A model pick keeps omitted effort and the other named rows."""
    ordinary_bytes = _ORDINARY.replace(
        b"command =", b'reasoning = "high"\ncommand =', 1
    )
    native_bytes = _NATIVE.replace(b'"slot-a",', b'"slot-a", "reasoning": "high",')
    bundle = _archive(
        tmp_path / "bundle",
        **{"task.toml": ordinary_bytes, _SOURCE: native_bytes, _MIRROR: native_bytes},
    )
    (bundle / _SOURCE).chmod(0o440)
    (bundle / _MIRROR).chmod(0o600)
    before = _snapshot(bundle)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)

    content = launcher_inputs.prepare_launcher_inputs(
        bundle,
        private,
        _declaration(_json_input(mirrors=(_MIRROR,))),
        task_id=_TASK,
        archive_digest=_ARCHIVE,
        members={"blue": launcher_inputs.MemberValues({"model": "openai/picked"})},
    )
    package = restore_package(content)

    native = package / "task" / _SOURCE
    mirror = package / "settings/crew.json"
    expected = json.loads(native_bytes)
    expected["workers"][1]["model"] = "openai/picked"
    assert json.loads(native.read_bytes()) == expected
    assert mirror.read_bytes() == native.read_bytes()
    ordinary = package / "task/task.toml"
    rows = tomllib.loads(ordinary.read_text())["metadata"]["team"]["members"]
    assert [row["model"] for row in rows] == [
        "openai/picked",
        "openai/shared",
        "openai/shared",
    ]
    assert ordinary.read_bytes() == ordinary_bytes.replace(
        b'"openai/shared" # same model', b'"openai/picked" # same model', 1
    )
    assert {
        path.name: stat.S_IMODE(path.stat().st_mode) for path in (native, ordinary)
    } == {
        "crew.json": 0o440,
        "task.toml": 0o640,
    }
    assert stat.S_IMODE(mirror.stat().st_mode) == 0o600
    assert (package / "start.sh").read_bytes() == b"#!/bin/sh\nexit 23\n"
    assert _snapshot(bundle) == before


def test_renders_archive_paths_and_bytes_on_disk_and_manifest(tmp_path: Path) -> None:
    """Both roots render literal bytes for a source and its environment mirror."""
    mirror = "team/launcher/task/environment/crew.json"
    raw = (
        b'{"workers":[{"slot":"slot-a","model":"openai/shared","budget":1e+20},'
        b'{"slot":"slot-b","model":"openai/shared"}]}'
    )
    updated = (
        b'{"workers": [{"slot": "slot-a", "model": "openai/picked", "budget": 1e+20}, '
        b'{"slot": "slot-b", "model": "openai/shared"}]}\n'
    )
    bundle = _archive(tmp_path / "bundle", **{_MIRROR: raw, mirror: raw})
    before = _snapshot(bundle)
    files = {path: data for path, (data, _) in before.items()}
    manifest = ManifestTree(tuple(tree_entries(bundle)), files)
    declaration = _declaration(
        LauncherInput(path=_MIRROR, mirrors=(mirror,), rosters=_json_input().rosters)
    )
    members = {"blue": launcher_inputs.MemberValues({"model": "openai/picked"})}
    expected = {
        "task.toml": _ORDINARY.replace(
            b'model = "openai/shared" # same model as green',
            b'model = "openai/picked" # same model as green',
            1,
        ),
        _MIRROR: updated,
        mirror: updated,
    }
    for root in (bundle, manifest.root):
        assert (
            launcher_inputs.render_launcher_inputs(
                root,
                declaration,
                task_id=_TASK,
                archive_digest=_ARCHIVE,
                members=members,
            )
            == expected
        )
        assert (
            launcher_inputs.render_launcher_inputs(
                root,
                declaration,
                task_id=_TASK,
                archive_digest=_ARCHIVE,
                members={
                    "blue": launcher_inputs.MemberValues({"model": "openai/shared"})
                },
            )
            == {}
        )
    assert manifest.edits == {}
    assert {path: (manifest.root / path).read_bytes() for path in files} == {
        path: data for path, (data, _) in before.items()
    }

    private = tmp_path / "private"
    private.mkdir()
    content = launcher_inputs.prepare_launcher_inputs(
        bundle,
        private,
        declaration,
        task_id=_TASK,
        archive_digest=_ARCHIVE,
        members=members,
    )
    assert {path: (content / path).read_bytes() for path in expected} == expected
    package = restore_package(content)
    assert (package / "task/environment/crew.json").read_bytes() == updated
    assert _snapshot(bundle) == before


@pytest.mark.parametrize(
    "authored_effort",
    [b'"reasoning": "high", ', b'"reasoning": null, ', b""],
    ids=["concrete", "present-null", "absent"],
)
def test_clears_selected_reasoning_in_restored_rosters(
    tmp_path: Path, authored_effort: bytes
) -> None:
    """A clear removes a present key and keeps an absent key untouched."""
    ordinary_bytes = _ORDINARY.replace(
        b"command =", b'reasoning = "high"\ncommand =', 1
    )
    native_without_effort = _NATIVE.replace(
        b'"slot-a",', b'"slot-a", "command": "codex --model {model}",'
    ).replace(b'"slot-b",', b'"slot-b", "reasoning": "low",')
    native_bytes = native_without_effort.replace(
        b'"slot-a", ', b'"slot-a", ' + authored_effort, 1
    )
    bundle = _archive(
        tmp_path / "bundle",
        **{"task.toml": ordinary_bytes, _SOURCE: native_bytes, _MIRROR: native_bytes},
    )
    (bundle / _SOURCE).chmod(0o440)
    (bundle / _MIRROR).chmod(0o600)
    before = _snapshot(bundle)
    private = tmp_path / "private"
    private.mkdir()

    content = launcher_inputs.prepare_launcher_inputs(
        bundle,
        private,
        _declaration(_json_input(mirrors=(_MIRROR,))),
        task_id=_TASK,
        archive_digest=_ARCHIVE,
        members={"blue": launcher_inputs.MemberValues({"reasoning": None})},
    )
    package = restore_package(content)

    ordinary = package / "task/task.toml"
    native = package / "task" / _SOURCE
    mirror = package / "settings/crew.json"
    assert ordinary.read_bytes() == _ORDINARY
    assert json.loads(native.read_bytes()) == json.loads(native_without_effort)
    if not authored_effort:
        assert native.read_bytes() == native_bytes
    assert mirror.read_bytes() == native.read_bytes()
    assert stat.S_IMODE(ordinary.stat().st_mode) == 0o640
    assert stat.S_IMODE(native.stat().st_mode) == 0o440
    assert stat.S_IMODE(mirror.stat().st_mode) == 0o600
    assert _snapshot(bundle) == before


def test_staged_json_keeps_the_model_and_unselected_number_tokens(
    tmp_path: Path,
) -> None:
    """A named harness change keeps the shared model and admits its own options."""
    deep_settings = b"[" * 600 + b'"keep"' + b"]" * 600
    source = b"""{
      "workers": [
        {"slot": "slot-a", "cli": "codex", "model": "openai/shared",
         "num_retries": 2, "disable_tool_calls": true,
         "budget": 1.2345678901234567890123e+400, "signed_zero": -0},
        {"slot": "slot-b", "cli": "codex", "model": "openai/shared",
         "num_retries": 2, "disable_tool_calls": true}
      ],
      "judge": {"model": "openai/shared", "reasoning": null},
      "extra": DEEP_SETTINGS
    }""".replace(b"DEEP_SETTINGS", deep_settings)
    bundle = _archive(tmp_path / "bundle", **{_SOURCE: source})
    private = tmp_path / "private"
    private.mkdir()
    values: dict[str, Scalar] = {
        "cli": "openhands",
        "num_retries": 0,
        "disable_tool_calls": False,
    }
    content = launcher_inputs.prepare_launcher_inputs(
        bundle,
        private,
        _declaration(_json_input()),
        task_id=_TASK,
        archive_digest=_ARCHIVE,
        members={"blue": launcher_inputs.MemberValues(values, harness="openhands")},
        registry_options=_REGISTRY,
    )
    package = restore_package(content)
    native = package / "task" / _SOURCE
    staged = package / "staged/crew.json"
    assert not staged.exists()
    staged.parent.mkdir()
    shutil.copy2(native, staged)

    result = json.loads(staged.read_bytes(), parse_float=Decimal)
    expected = json.loads(source, parse_float=Decimal)
    expected["workers"][0].update(values)
    assert result == expected
    blue = result["workers"][0]
    assert type(blue["num_retries"]) is int and blue["num_retries"] == 0
    assert blue["disable_tool_calls"] is False
    assert blue["budget"] == Decimal("1.2345678901234567890123e+400")
    assert (
        json.loads(staged.read_bytes(), parse_int=str)["workers"][0]["signed_zero"]
        == "-0"
    )
    assert "reasoning" not in blue
    assert b"num_retries" not in (package / "task/task.toml").read_bytes()
    assert (bundle / _SOURCE).read_bytes() == source


def test_prepares_toml_map_in_a_launcher_override(tmp_path: Path) -> None:
    """Restore moves an updated override into the task and keeps its TOML text."""
    source = "team/launcher/task/profiles/crew.toml"
    mirror = "team/launcher/settings/crew.toml"
    raw = b"""# Settings shared by the launcher.

[crew."worker.blue"]
model = 'openai/shared'
reasoning = "high"
num_retries = 2 # Keep the operator's explanation.
disable_tool_calls = true

[crew."worker.green"]
model = 'openai/shared'
reasoning = "low"
num_retries = 2
"""
    bundle = _archive(tmp_path / "bundle", **{source: raw, mirror: raw})
    private = tmp_path / "private"
    private.mkdir()
    declaration = _declaration(
        LauncherInput.model_validate(
            {
                "path": source,
                "mirrors": (mirror,),
                "rosters": [
                    {
                        "location": ["crew"],
                        "members": {
                            "blue": {
                                "name": "worker.blue",
                                "fields": [
                                    "reasoning",
                                    "num_retries",
                                    "disable_tool_calls",
                                ],
                            },
                        },
                    },
                ],
            }
        )
    )
    content = launcher_inputs.prepare_launcher_inputs(
        bundle,
        private,
        declaration,
        task_id=_TASK,
        archive_digest=_ARCHIVE,
        members={
            "blue": launcher_inputs.MemberValues(
                {"reasoning": None, "num_retries": 0, "disable_tool_calls": False},
                harness="openhands",
            ),
        },
        registry_options=_REGISTRY,
    )
    package = restore_package(content)
    updated = (package / "task/profiles/crew.toml").read_bytes()
    expected = (
        raw.replace(b'reasoning = "high"\n', b"", 1)
        .replace(b"num_retries = 2", b"num_retries = 0", 1)
        .replace(b"disable_tool_calls = true", b"disable_tool_calls = false", 1)
    )
    assert updated == expected == (package / "settings/crew.toml").read_bytes()
    rows = tomllib.loads(updated.decode())["crew"]
    assert type(rows["worker.blue"]["num_retries"]) is int
    assert rows["worker.blue"]["num_retries"] == 0
    assert rows["worker.blue"]["disable_tool_calls"] is False
    assert (package / "task/task.toml").read_bytes() == _ORDINARY
    assert (bundle / source).read_bytes() == (bundle / mirror).read_bytes() == raw


@pytest.mark.parametrize(
    ("task_id", "digest", "native", "message"),
    [
        (UUID(int=18), _ARCHIVE, _NATIVE, "different task version or archive"),
        (_TASK, "sha256:" + "b" * 64, _NATIVE, "different task version or archive"),
        (_TASK, _ARCHIVE, b'{"workers": []}', "slot-a.*missing"),
    ],
    ids=["version", "archive", "missing-member"],
)
def test_refuses_entire_selection_before_changing_files(
    tmp_path: Path, task_id: UUID, digest: str, native: bytes, message: str
) -> None:
    """A matching ordinary field cannot hide stale identity or a missing native row."""
    bundle = _archive(tmp_path / "bundle", **{_SOURCE: native})
    before = _snapshot(bundle)
    private = tmp_path / "private"
    private.mkdir()
    with pytest.raises(LauncherInputError, match=message):
        launcher_inputs.prepare_launcher_inputs(
            bundle,
            private,
            _declaration(_json_input()),
            task_id=task_id,
            archive_digest=digest,
            members={"blue": launcher_inputs.MemberValues({"model": "openai/picked"})},
        )
    assert list(private.iterdir()) == []
    assert _snapshot(bundle) == before


@pytest.mark.parametrize(
    ("field", "value", "harness", "message"),
    [
        ("num_retries", 0, "codex", "unsupported fields num_retries"),
        ("num_retries", False, "openhands", "invalid selected field 'num_retries'"),
        (
            "disable_tool_calls",
            0,
            "openhands",
            "invalid selected field 'disable_tool_calls'",
        ),
        ("model", None, "openhands", "invalid selected field 'model'"),
        ("cli", None, "openhands", "invalid selected field 'cli'"),
        ("num_retries", None, "openhands", "invalid selected field 'num_retries'"),
    ],
    ids=[
        "selected-harness",
        "bool-as-int",
        "int-as-bool",
        "null-model",
        "null-cli",
        "null-option",
    ],
)
def test_refuses_values_that_do_not_match_the_selected_harness(
    tmp_path: Path, field: str, value: bool | int | None, harness: str, message: str
) -> None:
    """Validation uses the chosen registry harness and distinguishes zero and false."""
    native = _NATIVE.replace(
        b'"slot-a",', b'"slot-a", "num_retries": 0, "disable_tool_calls": false,'
    )
    bundle = _archive(tmp_path / "bundle", **{_SOURCE: native})
    private = tmp_path / "private"
    private.mkdir()
    with pytest.raises(LauncherInputError, match=message):
        launcher_inputs.prepare_launcher_inputs(
            bundle,
            private,
            _declaration(_json_input()),
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            members={"blue": launcher_inputs.MemberValues({field: value}, harness)},
            registry_options=_REGISTRY,
        )
    assert list(private.iterdir()) == []


def test_failed_second_write_does_not_publish_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native write failure discards the staged ordinary edits too."""
    bundle = _archive(tmp_path / "bundle", **{_SOURCE: _NATIVE})
    before = _snapshot(bundle)
    private = tmp_path / "private"
    private.mkdir()
    original = Path.replace
    completed = []

    def replace(path: Path, target: Path) -> Path:
        """Allow the ordinary write and fail the native write."""
        if target.name == "crew.json":
            raise OSError("native write failed")
        written = original(path, target)
        completed.append(target.name)
        return written

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(OSError, match="native write failed"):
        launcher_inputs.prepare_launcher_inputs(
            bundle,
            private,
            _declaration(_json_input()),
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            members={"blue": launcher_inputs.MemberValues({"model": "openai/picked"})},
        )
    assert completed == ["task.toml"]
    assert list(private.iterdir()) == []
    assert _snapshot(bundle) == before


def test_no_choice_keeps_the_copy_without_opening_rosters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty pick ignores a stale declaration and leaves the copy byte-identical."""
    bundle = _archive(tmp_path / "bundle", **{_SOURCE: _NATIVE})
    private = tmp_path / "private"
    private.mkdir()

    def unexpected_read(*args: object) -> bytes:
        """Fail on any attempt to resolve a roster."""
        pytest.fail(f"unexpected roster read {args}")

    monkeypatch.setattr(launcher_inputs, "_read", unexpected_read)
    content = launcher_inputs.prepare_launcher_inputs(
        bundle,
        private,
        _declaration(_json_input()),
        task_id=UUID(int=18),
        archive_digest=_ARCHIVE,
        members={"blue": launcher_inputs.MemberValues({})},
    )
    assert content == private / "content"
    assert _snapshot(content) == _snapshot(bundle)


@pytest.mark.parametrize("value", ["changed", None], ids=["replace", "clear"])
def test_command_cannot_be_selected_as_a_harness_option(
    tmp_path: Path, value: str | None
) -> None:
    """The writer leaves authored commands to the package even if declared."""
    bundle = _archive(tmp_path / "bundle")
    private = tmp_path / "private"
    private.mkdir()
    declaration = LauncherInputDeclaration.model_validate(
        {
            "task_id": _TASK,
            "archive_digest": _ARCHIVE,
            "inputs": [
                {
                    "path": "task.toml",
                    "rosters": [
                        {
                            "location": ["metadata", "team", "members"],
                            "name_key": "name",
                            "members": {
                                "blue": {"name": "blue", "fields": ["command"]},
                            },
                        },
                    ],
                },
            ],
        }
    )
    with pytest.raises(LauncherInputError, match="cannot select command"):
        launcher_inputs.prepare_launcher_inputs(
            bundle,
            private,
            declaration,
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            members={
                "blue": launcher_inputs.MemberValues({"command": value}, "codex"),
            },
            registry_options={"codex": (LaunchOption("command", "str"),)},
        )
    assert list(private.iterdir()) == []
    assert (bundle / "task.toml").read_bytes() == _ORDINARY


@pytest.mark.parametrize("both", [False, True])
def test_model_tier_belongs_to_one_source_only(tmp_path: Path, both: bool) -> None:
    """Replay old picks literally, even an explicit pair identical to a fixed model."""
    direct, independent = "more.json", "effort.json"
    template = "gemini-3.8-flash-{reasoning}"
    model = "gemini-3.8-flash-low"
    row = {
        "cli": "agy",
        "command": "agy -m {model}",
        "model": template,
        "reasoning": "high",
    }
    raw = json.dumps({"a": row, "review": row}).encode() + b"\n"
    binding = {"name": "a", "fields": ["model", "reasoning"]}
    source = {"path": _SOURCE, "rosters": [{"members": {"blue": binding}}]}
    files = {
        _SOURCE: raw,
        _MIRROR: raw,
        direct: raw.replace(template.encode(), b"other"),
        independent: raw,
    }
    bundle = _archive(tmp_path, **files)
    effort = {"members": {"blue": {"name": "a", "fields": ["reasoning"]}}}
    inputs = [
        source | {"mirrors": [_MIRROR]},
        source | {"path": direct},
        {"path": independent, "rosters": [effort]},
    ]
    selected = {"model": model}
    if both:
        selected["reasoning"] = "low"
    for proven in (False, True):
        frozen = launcher_inputs.FrozenLauncherInputs.model_validate(
            {
                "declaration": {
                    "task_id": _TASK,
                    "archive_digest": _ARCHIVE,
                    "inputs": inputs,
                },
                "members": {"blue": selected},
                **({"model_tiers": {"blue": {_SOURCE: "low"}}} if proven else {}),
            }
        )
        output = launcher_inputs.render_launcher_inputs(
            bundle,
            frozen.declaration,
            task_id=_TASK,
            archive_digest=_ARCHIVE,
            members=frozen.member_values(),
        )
        expected = raw.replace(b'"high"', b'"low"', 1) if proven or both else raw
        if not proven:
            expected = expected.replace(template.encode(), model.encode(), 1)
        assert output[_SOURCE] == output[_MIRROR] == expected
        assert json.loads(output[direct])["a"] == row | selected
        if both:
            assert output[independent] == raw.replace(b'"high"', b'"low"', 1)
        else:
            assert independent not in output
        if proven:
            for path, data in output.items():
                (bundle / path).write_bytes(data)
            assert (
                launcher_inputs.render_launcher_inputs(
                    bundle,
                    frozen.declaration,
                    task_id=_TASK,
                    archive_digest=_ARCHIVE,
                    members=frozen.member_values(),
                )
                == {}
            )
