"""Tests for the guard that stops any test reaching a real credential source, added
after a failing credentials-import test printed a real Claude token (STA-141)."""

from __future__ import annotations

import builtins
import contextlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ge_api import testing
from ge_api.services import credential_files, credential_import
from ge_api.testing import CredentialGuard, RealCredentialRead

#: A synthetic Claude Code sign-in with the real file's shape.
SIGN_IN = json.dumps(
    {"claudeAiOauth": {"accessToken": "sk-ant-oat01-" + "A9x_Kd3" * 8}}
)


def test_the_guard_covers_the_real_claude_and_codex_folders(
    credential_guard: CredentialGuard,
) -> None:
    """Each real file the import reads is refused with no test pointing the guard at
    it; the hook is called directly, so nothing is opened."""
    home = Path.home()
    files = [
        home / ".claude" / ".credentials.json",
        home / ".codex-platform" / "auth.json",
        home / ".codex" / "auth.json",
    ]
    for path in files:
        with pytest.raises(RealCredentialRead):
            credential_guard.audit("open", (str(path), "r", 0))

    assert credential_guard.take() == [str(path) for path in files]


def test_a_test_reaching_a_real_credential_source_fails_before_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """Running the guarded `security` or opening a file in a guarded folder raises
    before anything is read, and each refusal is recorded for the fixture to fail on."""
    home = tmp_path / "home"
    claude = home / ".claude" / ".credentials.json"
    platform = home / ".codex-platform" / "auth.json"
    for path, content in (
        (claude, SIGN_IN),
        (platform, json.dumps({"OPENAI_API_KEY": "sk-proj-platform-key"})),
    ):
        path.parent.mkdir(parents=True)
        path.write_text(content)
    security = tmp_path / "bin" / "security"
    security.parent.mkdir()
    security.write_text(f"#!/bin/sh\ncat '{claude}'\n")
    security.chmod(0o755)
    monkeypatch.setenv("PATH", f"{security.parent}{os.pathsep}{os.environ['PATH']}")
    folders = tuple(f"{path.parent}{os.sep}" for path in (claude, platform))
    monkeypatch.setattr(credential_guard, "dirs", folders)
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))
    monkeypatch.setattr(credential_import, "CLAUDE_CREDENTIALS_FILE", claude)
    monkeypatch.setattr(credential_import, "CODEX_AUTH_FILE", platform)

    with pytest.raises(RealCredentialRead):
        credential_import._discover_claude()
    monkeypatch.setattr(credential_import.shutil, "which", lambda name: None)
    with pytest.raises(RealCredentialRead):
        credential_import._discover_claude()
    with pytest.raises(RealCredentialRead):
        credential_import._discover_codex()

    refused = [os.path.realpath(security), str(claude), str(platform)]
    assert credential_guard.take() == refused


def test_a_file_outside_the_guarded_folders_still_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """A sibling whose name only starts like a guarded folder is not refused."""
    guarded = tmp_path / ".claude"
    sibling = tmp_path / ".claude-other" / "notes.json"
    sibling.parent.mkdir()
    sibling.write_text("{}")
    monkeypatch.setattr(credential_guard, "dirs", (f"{guarded}{os.sep}",))

    assert sibling.read_text() == "{}"
    assert credential_guard.take() == []


def _stand_in_security(folder: Path) -> Path:
    """A `security` in *folder* that exits without reading anything."""
    security = folder / "security"
    security.write_text("#!/bin/sh\nexit 0\n")
    security.chmod(0o755)
    return security


def test_a_resolved_or_relative_path_into_a_symlinked_folder_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """With `~/.claude` a symlink, opening the file through its target, or by a relative
    path from inside it, is refused like opening it by its named path."""
    real = tmp_path / "dotfiles" / "claude"
    real.mkdir(parents=True)
    (real / ".credentials.json").write_text(SIGN_IN)
    link = tmp_path / "home" / ".claude"
    link.parent.mkdir()
    link.symlink_to(real)
    monkeypatch.setattr(
        credential_files, "CLAUDE_CREDENTIALS_FILE", link / ".credentials.json"
    )
    monkeypatch.setattr(credential_guard, "dirs", testing._credential_guard().dirs)

    with pytest.raises(RealCredentialRead):
        (real / ".credentials.json").read_text()
    monkeypatch.chdir(link)
    with pytest.raises(RealCredentialRead):
        Path(".credentials.json").read_text()

    resolved = os.path.join(os.path.realpath(real), ".credentials.json")
    assert credential_guard.take() == [str(real / ".credentials.json"), resolved]


def test_a_symlink_kept_outside_the_guarded_folders_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """A link elsewhere to a guarded file, or to a guarded folder, is refused, since the
    path it opens resolves into a guarded folder."""
    guarded = tmp_path / ".claude"
    guarded.mkdir()
    (guarded / ".credentials.json").write_text(SIGN_IN)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "sign-in.json").symlink_to(guarded / ".credentials.json")
    (elsewhere / "folder").symlink_to(guarded)
    monkeypatch.setattr(credential_guard, "dirs", (f"{guarded}{os.sep}",))

    with pytest.raises(RealCredentialRead):
        (elsewhere / "sign-in.json").read_text()
    with pytest.raises(RealCredentialRead):
        (elsewhere / "folder" / ".credentials.json").read_text()

    linked = [elsewhere / "sign-in.json", elsewhere / "folder" / ".credentials.json"]
    assert credential_guard.take() == [str(path) for path in linked]


def test_a_path_up_from_a_link_into_a_guarded_folder_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """The kernel resolves `link/..` from the link's target, so the guard resolves the
    path as opened, before `abspath` drops the `..`."""
    guarded = tmp_path / "home" / ".claude"
    guarded.mkdir(parents=True)
    (guarded / ".credentials.json").write_text(SIGN_IN)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "link").symlink_to(guarded)
    monkeypatch.setattr(credential_guard, "dirs", (f"{guarded}{os.sep}",))

    with pytest.raises(RealCredentialRead):
        Path(f"{elsewhere / 'link'}/../.claude/.credentials.json").read_text()

    assert credential_guard.take() == [str(elsewhere / ".claude" / ".credentials.json")]


def test_a_hard_link_to_a_guarded_credentials_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """A hard link outside the guarded folders opens the same credentials file, so the
    guard compares the file it opens with the three files it guards."""
    guarded = tmp_path / "home" / ".claude"
    guarded.mkdir(parents=True)
    real = guarded / ".credentials.json"
    real.write_text(SIGN_IN)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.link(real, elsewhere / "copy.json")
    monkeypatch.setattr(credential_files, "CLAUDE_CREDENTIALS_FILE", real)
    built = testing._credential_guard()
    monkeypatch.setattr(credential_guard, "dirs", built.dirs)
    monkeypatch.setattr(credential_guard, "files", built.files)

    with pytest.raises(RealCredentialRead):
        (elsewhere / "copy.json").read_text()

    assert credential_guard.take() == [str(elsewhere / "copy.json")]


def test_a_hard_link_reached_up_from_a_symlink_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """`link/../copy.json` opens a hard link beside the link's target, which `abspath`
    would miss, so the hard-link check stats the path as the test names it."""
    guarded = tmp_path / "home" / ".claude"
    guarded.mkdir(parents=True)
    real = guarded / ".credentials.json"
    real.write_text(SIGN_IN)
    copies = tmp_path / "copies"
    (copies / "subdir").mkdir(parents=True)
    os.link(real, copies / "copy.json")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "link").symlink_to(copies / "subdir")
    monkeypatch.setattr(credential_files, "CLAUDE_CREDENTIALS_FILE", real)
    built = testing._credential_guard()
    monkeypatch.setattr(credential_guard, "dirs", built.dirs)
    monkeypatch.setattr(credential_guard, "files", built.files)

    with pytest.raises(RealCredentialRead):
        (outside / "link" / ".." / "copy.json").read_text()

    assert credential_guard.take() == [str(outside / "copy.json")]


@pytest.mark.parametrize("move", ["rename out", "link out", "replace in"])
def test_moving_or_linking_a_file_across_a_guarded_folder_is_refused(
    move: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    credential_guard: CredentialGuard,
) -> None:
    """A file moved or linked out of a guarded folder would open under a path the guard
    never matches, and one moved in would replace a real login, so both are refused."""
    guarded = tmp_path / ".claude"
    guarded.mkdir()
    real = guarded / ".credentials.json"
    real.write_text(SIGN_IN)
    other = tmp_path / "other.json"
    other.write_text(SIGN_IN)
    monkeypatch.setattr(credential_guard, "dirs", (f"{guarded}{os.sep}",))

    with pytest.raises(RealCredentialRead):
        if move == "rename out":
            real.rename(tmp_path / "moved.json")
        elif move == "link out":
            os.link(real, tmp_path / "linked.json")
        else:
            other.replace(real)

    assert credential_guard.take() == [str(real)]


def test_a_guarded_folder_named_in_another_case_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """A macOS volume ignores case, so `~/.CLAUDE` opens `~/.claude` and is refused; the
    volume is faked so the test runs the same on a case-sensitive one."""
    guarded = tmp_path / ".claude"
    guarded.mkdir()
    real_stat = os.stat
    folder = tmp_path / ".CLAUDE"
    monkeypatch.setattr(
        testing,
        "_stat",
        lambda path: real_stat(guarded if path == str(folder) else path),
    )
    monkeypatch.setattr(credential_guard, "dirs", (f"{guarded}{os.sep}",))
    upper = folder / ".credentials.json"

    with pytest.raises(RealCredentialRead):
        credential_guard.audit("open", (str(upper), "r", 0))

    assert credential_guard.take() == [str(upper)]


def test_another_case_of_a_guarded_folder_is_allowed_where_the_volume_keeps_it_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """On a case-sensitive volume `~/.CLAUDE` is a folder of its own, so a file in it is
    not refused; the volume is faked so the test runs the same on macOS."""
    guarded = tmp_path / ".claude"
    other = tmp_path / "other"
    guarded.mkdir()
    other.mkdir()
    real_stat = os.stat
    folder = tmp_path / ".CLAUDE"
    monkeypatch.setattr(
        testing, "_stat", lambda path: real_stat(other if path == str(folder) else path)
    )
    monkeypatch.setattr(credential_guard, "dirs", (f"{guarded}{os.sep}",))

    credential_guard.audit("open", (str(folder / "notes.txt"), "r", 0))

    assert credential_guard.take() == []


def test_a_refusal_the_code_under_test_catches_still_fails_the_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """The fixture fails the test at teardown when the code under test swallowed the
    refusal, so a caught `RealCredentialRead` cannot pass unseen."""
    guarded = tmp_path / ".claude"
    guarded.mkdir()
    (guarded / ".credentials.json").write_text(SIGN_IN)
    monkeypatch.setattr(credential_guard, "dirs", (f"{guarded}{os.sep}",))
    run = testing.credential_guard.__wrapped__()
    next(run)

    with contextlib.suppress(RealCredentialRead):
        (guarded / ".credentials.json").read_text()
    with pytest.raises(pytest.fail.Exception, match="reached a real credential source"):
        next(run)


def test_spawning_the_guarded_security_directly_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """`os.posix_spawn` of the guarded `security` is refused as `subprocess` is."""
    security = _stand_in_security(tmp_path)
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))

    with pytest.raises(RealCredentialRead):
        os.posix_spawn(security, [str(security)], {})

    assert credential_guard.take() == [os.path.realpath(security)]


def test_execing_the_guarded_security_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """An `os.exec` of the guarded `security` is refused; the hook is called directly,
    so pytest's own process is never replaced."""
    security = _stand_in_security(tmp_path)
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))

    with pytest.raises(RealCredentialRead):
        credential_guard.audit("os.exec", (str(security), [str(security)], {}))

    assert credential_guard.take() == [os.path.realpath(security)]


def _real_and_shadow(folder: Path) -> tuple[Path, Path]:
    """The guarded stand-in `security`, and a folder holding a different one."""
    (folder / "real").mkdir()
    (folder / "shadow").mkdir()
    _stand_in_security(folder / "shadow")
    return _stand_in_security(folder / "real"), folder / "shadow"


@pytest.mark.parametrize("event", ["os.exec", "os.posix_spawn"])
def test_a_bare_name_run_directly_from_the_working_folder_is_refused(
    event: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    credential_guard: CredentialGuard,
) -> None:
    """`execv` and `posix_spawn` run a bare `security` from the working folder, not from
    `PATH`, so the guard looks there too."""
    security, shadow = _real_and_shadow(tmp_path)
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))
    monkeypatch.setenv("PATH", str(shadow))
    monkeypatch.chdir(security.parent)

    with pytest.raises(RealCredentialRead):
        credential_guard.audit(event, ("security", ["security"], {}))

    assert credential_guard.take() == [os.path.realpath(security)]


def test_building_the_guard_leaves_the_importer_and_its_database_layer_unloaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every suite builds the guard, so it reads the import's paths without importing
    `credential_import`, whose database layer listens on every SQLAlchemy Session."""
    asked: list[str] = []
    real_import = builtins.__import__

    def recording_import(name: str, *args: Any, **kwargs: Any) -> Any:
        """Record each module named, with what is taken from it, then import it."""
        fromlist = kwargs.get("fromlist", args[2] if len(args) > 2 else ()) or ()
        asked.extend([name, *(f"{name}.{item}" for item in fromlist)])
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", recording_import)
    testing._credential_guard()

    assert "ge_api.services.credential_import" not in asked


def test_an_empty_child_environment_finds_security_on_the_default_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """`Popen` with `env={}` runs `security` from the default path, as the hook now
    looks it up, even with a different `security` first on this process's `PATH`."""
    security, shadow = _real_and_shadow(tmp_path)
    monkeypatch.setattr(os, "defpath", str(security.parent))
    monkeypatch.setenv("PATH", f"{shadow}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))

    with pytest.raises(RealCredentialRead):
        credential_guard.audit("subprocess.Popen", (None, ["security"], None, {}))

    assert credential_guard.take() == [os.path.realpath(security)]


def test_posix_spawnp_finds_security_on_this_process_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """`posix_spawnp` searches the caller's `PATH`, not the child's, so a child `PATH`
    naming a different `security` does not hide the guarded one."""
    security, shadow = _real_and_shadow(tmp_path)
    monkeypatch.setenv("PATH", f"{security.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))

    with pytest.raises(RealCredentialRead):
        credential_guard.audit(
            "os.posix_spawn", ("security", ["security"], {"PATH": str(shadow)})
        )

    assert credential_guard.take() == [os.path.realpath(security)]


def _security_away_from_cwd(
    folder: Path, monkeypatch: pytest.MonkeyPatch, guard: CredentialGuard
) -> Path:
    """A guarded stand-in `security` in its own folder, with the test run elsewhere."""
    (folder / "bin").mkdir()
    (folder / "elsewhere").mkdir()
    monkeypatch.chdir(folder / "elsewhere")
    security = _stand_in_security(folder / "bin")
    monkeypatch.setattr(guard, "security", os.path.realpath(security))
    return security


def test_a_relative_path_under_popens_cwd_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """The guard looks for `./security` in Popen's `cwd`, where the child runs it,
    and not in the test's own folder."""
    security = _security_away_from_cwd(tmp_path, monkeypatch, credential_guard)

    with pytest.raises(RealCredentialRead):
        credential_guard.audit(
            "subprocess.Popen", (None, ["./security"], str(security.parent), None)
        )

    assert credential_guard.take() == [os.path.realpath(security)]


def test_a_relative_path_entry_under_popens_cwd_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """The guard resolves a relative `PATH` entry such as `.` against Popen's `cwd`, as
    the child does, so a bare `security` found there is refused."""
    security = _security_away_from_cwd(tmp_path, monkeypatch, credential_guard)

    with pytest.raises(RealCredentialRead):
        credential_guard.audit(
            "subprocess.Popen",
            (None, ["security"], str(security.parent), {"PATH": "."}),
        )

    assert credential_guard.take() == [os.path.realpath(security)]


def test_a_link_to_the_guarded_security_under_another_name_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """Running the guarded `security` through a link with another name is refused, by
    path and by bare name on `PATH`, since the resolved program is what is compared."""
    security = _stand_in_security(tmp_path)
    links = tmp_path / "links"
    links.mkdir()
    (links / "keychain").symlink_to(security)
    monkeypatch.setenv("PATH", f"{links}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))

    with pytest.raises(RealCredentialRead):
        subprocess.run([str(links / "keychain")], check=False)
    with pytest.raises(RealCredentialRead):
        subprocess.run(["keychain"], check=False)

    assert credential_guard.take() == [os.path.realpath(security)] * 2


def test_a_hard_link_to_the_guarded_security_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """A hard link is the guarded `security` under a path `realpath` keeps, so the guard
    compares the files themselves, not their paths."""
    security = _stand_in_security(tmp_path)
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))
    keychain = tmp_path / "keychain"
    os.link(security, keychain)

    with pytest.raises(RealCredentialRead):
        credential_guard.audit("subprocess.Popen", (None, [str(keychain)], None, None))

    assert credential_guard.take() == [os.path.realpath(security)]


def test_security_named_in_another_case_is_refused_on_a_volume_ignoring_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """On a volume that ignores case, as macOS's does, `Security` runs `security` and is
    refused; the volume is faked so the test runs the same on a case-sensitive one."""
    security = _stand_in_security(tmp_path)
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))
    real_stat = os.stat
    upper = tmp_path / "Security"
    monkeypatch.setattr(
        testing,
        "_stat",
        lambda path: real_stat(security if path == str(upper) else path),
    )

    with pytest.raises(RealCredentialRead):
        credential_guard.audit("subprocess.Popen", (None, [str(upper)], None, None))

    assert credential_guard.take() == [os.path.realpath(security)]


def test_the_guard_built_at_import_finds_security_on_the_starting_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guard built as at import, with `security` first on `PATH`, refuses running it
    by name, with nothing pointing the guard at it by hand."""
    security = _stand_in_security(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    guard = testing._credential_guard()
    guard.armed = True

    with pytest.raises(RealCredentialRead):
        guard.audit("subprocess.Popen", (None, ["security"], None, None))

    assert guard.take() == [os.path.realpath(security)]


def test_a_test_stubbing_shutil_which_does_not_break_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_guard: CredentialGuard
) -> None:
    """With `shutil.which` stubbed to take one argument, running `security` by name is
    still refused, where before the guard's own lookup raised `TypeError`."""
    security = _stand_in_security(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(credential_guard, "security", os.path.realpath(security))
    monkeypatch.setattr(shutil, "which", lambda name: None)

    with pytest.raises(RealCredentialRead):
        subprocess.run(["security"], check=False)

    assert credential_guard.take() == [os.path.realpath(security)]
