"""Team exports are nested below a wrapper that can also hold an installed CLI."""

import io
import subprocess
import tarfile
import tomllib
from pathlib import Path

import pytest

from ge_cli import _push


def test_team_discovery_ignores_installed_templates(tmp_path: Path) -> None:
    """Only the task inside the requested collection is eligible for upload."""
    (tmp_path / "se.toml").write_text('schema=1\n[tasks]\nroot="cases"\nkind="team"\n')
    root = tmp_path / "cases" / "rex"
    for folder in (
        root / "task",
        root / ".eval-venv" / "lib" / "template",
        tmp_path / "other",
    ):
        folder.mkdir(parents=True)
        (folder / "task.toml").write_text('[task]\nname="a/b"')
    assert _push.task_dirs([root]) == [root / "task"]
    assert _push.task_dirs([tmp_path]) == [root / "task"]


def test_team_plugin_files_travel_with_the_declaring_task(tmp_path: Path) -> None:
    """Keep the plugin selected by the group without collecting neighboring files."""
    (tmp_path / "task.toml").write_text(
        '[[metadata.team.plugins]]\nname="example"\nsource="team/plugins/example"\n'
    )
    plugin = tmp_path / "team/plugins/example"
    plugin.mkdir(parents=True)
    (plugin / "se.toml").write_text("schema = 2")
    (tmp_path / "team/private.env").write_text("local")
    with tarfile.open(fileobj=io.BytesIO(_push.pack(tmp_path))) as archive:
        assert sorted(archive.getnames()) == [
            "task.toml",
            "team/plugins/example/se.toml",
        ]


@pytest.mark.parametrize("kind", ["team", "team-package"])
@pytest.mark.parametrize("size", [1, 2, 11, 40])
def test_a_team_of_any_size_is_pushed_as_written(
    tmp_path: Path, kind: str, size: int
) -> None:
    """The stored task.toml holds every agent and lead its author wrote."""
    lines = ['[task]\nname="a/b"\n[metadata.team]', f'ends_when=["bee-{size - 1}"]']
    for n in range(size):
        lines += ["[[metadata.team.members]]", f'name="bee-{n}"', 'cli="codex"']
        lines += ['model="sol"', 'command="codex --model {model}"']
    text = "\n".join(lines)
    (tmp_path / "se.toml").write_text(f'schema=1\n[tasks]\nroot="cases"\nkind="{kind}"')
    root = tmp_path / "cases" / "example"
    (root / "task").mkdir(parents=True)
    (root / "task/task.toml").write_text(text)
    (root / "start.sh").write_text("start")
    git = ["git", "-c", "user.name=test", "-c", "user.email=test@example.org"]
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "fixture"]):
        subprocess.run([*git, *args], cwd=tmp_path, check=True)
    [(folder, package)] = _push.push_targets([tmp_path]).items()
    with _push.staged(folder, package) as task:
        bundle = _push.pack(task, package=kind == "team-package")
    with tarfile.open(fileobj=io.BytesIO(bundle)) as archive:
        stored = archive.extractfile("task.toml")
        assert stored is not None
        assert tomllib.loads(stored.read().decode()) == tomllib.loads(text)


def test_bad_collection_never_falls_back_to_publishing_the_whole_checkout(
    tmp_path: Path,
) -> None:
    """The author intended to upload one folder, even if its path is invalid."""
    (tmp_path / "se.toml").write_text(
        'schema=1\n[tasks]\nroot="../outside"\nkind="team"'
    )
    (tmp_path / "private").mkdir()
    (tmp_path / "private/task.toml").write_text("[task]")
    with pytest.raises(_push.PushRefused, match="tasks.root"):
        _push.task_dirs([tmp_path])


def test_nested_plugin_symlink_is_not_read(tmp_path: Path) -> None:
    """A symlink in a plugin cannot include the operator's files during packing."""
    root = tmp_path / "task"
    directory = root / "team/plugins/example"
    directory.mkdir(parents=True)
    (root / "task.toml").write_text(
        '[[metadata.team.plugins]]\nsource="team/plugins/example"'
    )
    (tmp_path / "other").write_text("local")
    (directory / "link").symlink_to(tmp_path / "other")
    with pytest.raises(_push.PushRefused, match="link"):
        _push.pack(root)


def test_linked_collection_never_traverses_another_checkout_folder(tmp_path: Path):
    """A link in an intermediate component cannot redirect collection discovery."""
    (tmp_path / "se.toml").write_text(
        'schema=1\n[tasks]\nroot="alias/cases"\nkind="team"'
    )
    tasks = tmp_path / "other/cases"
    tasks.mkdir(parents=True)
    (tasks / "task.toml").write_text("[task]")
    (tmp_path / "alias").symlink_to("other", target_is_directory=True)
    with pytest.raises(_push.PushRefused, match="tasks.root"):
        _push.task_dirs([tmp_path])


def test_plugin_native_separators_never_leave_the_declared_tree():
    """A POSIX declaration cannot turn into a parent traversal on Windows."""
    from ge_cli_core.team import plugin_sources

    raw = b"""[[metadata.team.plugins]]
source='team/plugins/x\\..\\..\\docs'
"""
    assert plugin_sources(raw) == ()


def test_plugin_extension_under_team_is_packed_when_declared(tmp_path: Path):
    """Take the authored plugin subtree and leave neighboring files alone."""
    (tmp_path / "task.toml").write_text(
        '[[metadata.team.plugins]]\nsource="team/extensions/sample"'
    )
    folder = tmp_path / "team/extensions/sample"
    folder.mkdir(parents=True)
    (folder / "run.sh").write_bytes(b"exit 0")
    (folder.parent / "notes").write_bytes(b"private")
    with tarfile.open(fileobj=io.BytesIO(_push.pack(tmp_path))) as archive:
        assert sorted(archive.getnames()) == [
            "task.toml",
            "team/extensions/sample/run.sh",
        ]


def test_linked_manifest_never_broadens_the_collection(tmp_path: Path) -> None:
    """A link in either manifest position must not expose an unrelated task."""
    for name in ("se.toml", "ge.toml"):
        root = tmp_path / name.removesuffix(".toml")
        for folder in (root / "cases", root / "private"):
            folder.mkdir(parents=True)
            (folder / "task.toml").write_text("[task]")
        (root / "collection.toml").write_text(
            'schema=1\n[tasks]\nroot="cases"\nkind="team"'
        )
        (root / name).symlink_to("collection.toml")
        with pytest.raises(_push.PushRefused, match=name):
            _push.task_dirs([root])


@pytest.mark.parametrize("name", ["se.toml", "ge.toml"])
def test_relative_collection_discovery(tmp_path: Path, monkeypatch, name: str) -> None:
    """Push from '.' honors a collection even when a workflow owns se.toml."""
    monkeypatch.chdir(tmp_path)
    if name == "ge.toml":
        Path("se.toml").write_text('schema=2\n[team]\nlead="lead"')
    Path(name).write_text('schema=1\n[tasks]\nroot="cases"\nkind="team"')
    for directory in ("cases", "other"):
        Path(directory).mkdir()
        (Path(directory) / "task.toml").write_text("[task]")
    assert _push.task_dirs([Path(".")]) == [tmp_path.resolve() / "cases"]


def test_float_schema_cannot_expand_collection_to_all_tasks(tmp_path):
    """A floating point schema is malformed even beside a team table."""
    (tmp_path / "se.toml").write_text("schema=2.0\n[team]\n")
    (tmp_path / "unrelated").mkdir()
    (tmp_path / "unrelated/task.toml").write_text("[task]")
    with pytest.raises(_push.PushRefused, match="schema"):
        _push.task_dirs([tmp_path])


def test_committed_packages_round_trip_without_local_state(tmp_path):
    """Keep the declared plugin, without local staging output or secrets."""
    from ge_cli import _task_archive

    root = tmp_path / "cases" / "example"
    (tmp_path / "se.toml").write_text(
        'schema=1\n[tasks]\nroot="cases"\nkind="team-package"\n'
        'launcher_files=["tests/docker-compose.yaml"]'
    )
    files = {
        "task/task.toml": (
            '[task]\nname="a/b"\n[[metadata.team.plugins]]\nsource="team/plugins/x"'
        ),
        "task/runner/main.py": "run",
        "task/team/plugins/x/se.toml": "schema = 2",
        "task/tests/docker-compose.yaml": "local",
        "start.sh": "start",
        "runtime/tool": "helper",
    }
    for name, data in {
        **files,
        "jobs/a": "log",
        "gate.json": "{}",
        "task/.env": "key",
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(data)
    (root / "start.sh").chmod(0o755)
    for args in (
        ["init", "-q"],
        ["add", "."],
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "fixture",
        ],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    (root / "task/local").write_text("private")
    (root / "start.sh").write_text("edited")
    (tmp_path / "cases/retired/task").mkdir(parents=True)
    (tmp_path / "se.toml").write_text(
        'schema=1\n[tasks]\nroot="stale"\nkind="team-package"'
    )
    packages = _push.push_targets([tmp_path])
    assert list(packages) == [root]
    with _push.staged(root, packages[root]) as task:
        assert b"# se-team-package-sha256=" in (task / "task.toml").read_bytes()
        bundle = _push.pack(task, package=True)
    archive = tmp_path / "task.tar.gz"
    archive.write_bytes(bundle)
    content = tmp_path / "content"
    content.mkdir()
    _task_archive._extract_archive(archive, content)
    assert (content / "task.toml").is_file()
    assert (content / "team/plugins/x/se.toml").is_file()
    assert not (content / "tests/docker-compose.yaml").exists()
    pulled = _task_archive._restore_package(content)
    assert {
        f.relative_to(pulled).as_posix(): f.read_text()
        for f in pulled.rglob("*")
        if f.is_file()
    } == files
    assert (pulled / "start.sh").stat().st_mode & 0o111
