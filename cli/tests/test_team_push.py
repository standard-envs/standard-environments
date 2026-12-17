"""Team exports are nested below a wrapper that can also hold an installed CLI."""

import io
import tarfile
from pathlib import Path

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


def test_bad_collection_never_falls_back_to_publishing_the_whole_checkout(
    tmp_path: Path,
) -> None:
    """The author intended to upload one folder, even if its path is invalid."""
    import pytest

    (tmp_path / "se.toml").write_text(
        'schema=1\n[tasks]\nroot="../outside"\nkind="team"'
    )
    (tmp_path / "private").mkdir()
    (tmp_path / "private/task.toml").write_text("[task]")
    with pytest.raises(_push.PushRefused, match="tasks.root"):
        _push.task_dirs([tmp_path])


def test_nested_plugin_symlink_is_not_read(tmp_path: Path) -> None:
    """A symlink in a plugin cannot include the operator's files during packing."""
    import pytest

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
