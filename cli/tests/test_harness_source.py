"""Harness CLI packaging preserves local source and immutable download identity."""

import errno

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _harness, _push
from ge_core.harness_package import SourceFiles, pack, unpack


def test_init_preserves_existing_project_and_requires_implementation(tmp_path):
    """A starter is explicit and existing project metadata survives initialization."""
    (tmp_path / "se.toml").write_text('schema = 1\n[other]\nvalue = "keep"\n')
    runner = CliRunner()
    result = runner.invoke(_harness.app, ["init", str(tmp_path), "--name", "native"])
    assert result.exit_code == 0, result.output
    assert 'value = "keep"' in (tmp_path / "se.toml").read_text()
    assert "NotImplementedError" in (tmp_path / "ge_harness.py").read_text()
    validation = runner.invoke(_harness.app, ["validate", str(tmp_path)])
    assert validation.exit_code == 0, validation.output
    assert "runtime validation still required" in validation.output
    assert runner.invoke(_harness.app, ["init", str(tmp_path)]).exit_code != 0


def test_push_and_pull_preserve_executable_source(tmp_path, monkeypatch):
    """The CLI uses the archive endpoint and restores executable files on pull."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "se.toml").write_text('[harness]\nname="native"\n')
    script = project / "run.sh"
    script.write_text("#!/bin/sh\necho hello\n")
    script.chmod(0o755)
    (project / ".env").write_text("SECRET=local-only")
    version = "00000000-0000-4000-8000-000000000001"
    captured = []

    def request(request):
        """Persist the uploaded bytes and serve them to the pull command."""
        assert request.headers["authorization"] == "Bearer fixture"
        if request.method == "POST":
            captured.append(request.content)
            return httpx.Response(
                201,
                json={
                    "name": "native",
                    "version_id": version,
                    "digest": "sha256:" + "a" * 64,
                },
            )
        return httpx.Response(200, content=captured[0])

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "fixture")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(request))
    )
    runner = CliRunner()
    pushed = runner.invoke(_harness.app, ["push", str(project)])
    assert pushed.exit_code == 0, pushed.output
    assert f"/harnesses/versions/{version}" in pushed.output
    assert ".env" not in unpack(captured[0])
    destination = tmp_path / "download"
    pulled = runner.invoke(_harness.app, ["pull", version, str(destination)])
    assert pulled.exit_code == 0, pulled.output
    assert (destination / "run.sh").read_bytes() == script.read_bytes()
    assert (destination / "run.sh").stat().st_mode & 0o111


def test_pull_installed_harbor_source(tmp_path, monkeypatch):
    """Native implementations download the exact installed archive without Git."""
    from ge_core.harness_package import SourceFiles, pack

    files = SourceFiles()
    files["agents/terminus_2.py"] = b"class Terminus: pass\n"
    revision = "sha256:" + "a" * 64

    def request(request):
        """Serve the catalog identity and require it on the archive request."""
        if request.url.path.endswith("/tree"):
            return httpx.Response(
                200,
                json={
                    "kind": "harbor",
                    "repository": "Installed Harbor source",
                    "revision": revision,
                    "paths": list(files),
                    "entrypoints": list(files),
                },
            )
        assert request.url.path.endswith("/terminus-2/archive")
        assert request.url.params["revision"] == revision
        assert request.url.params["view"] == "original"
        return httpx.Response(200, content=pack(files))

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "fixture")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(request))
    )
    destination = tmp_path / "native"
    result = CliRunner().invoke(_harness.app, ["pull", "terminus-2", str(destination)])
    assert result.exit_code == 0, result.output
    assert (destination / "agents/terminus_2.py").read_bytes() == files[
        "agents/terminus_2.py"
    ]


def test_worktree_file_selection(tmp_path):
    """Worktree metadata, ignored files, secrets and links never enter uploads."""
    (tmp_path / ".git").write_text("gitdir: /outside/repo")
    (tmp_path / ".gitignore").write_text("ignored.py\n")
    (tmp_path / "ignored.py").write_text("ignored")
    (tmp_path / ".env.local").write_text("secret")
    (tmp_path / "main.py").write_text("print(1)")
    (tmp_path / "linked.py").symlink_to(tmp_path / "main.py")
    assert set(_harness.local_files(tmp_path)) == {".gitignore", "main.py"}


def test_github_pull_checks_out_displayed_commit(tmp_path, monkeypatch):
    """A catalog pull clones upstream and detaches at the resolved source revision."""
    revision = "a" * 40
    commands = []
    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "fixture")
    )

    def tree(request):
        """Resolve the exact revision requested through the CLI HTTP boundary."""
        assert request.url.path == "/api/ge/harnesses/codex/tree"
        assert request.url.params["view"] == "original"
        assert request.url.params.get("revision") == revision
        return httpx.Response(
            200,
            json={
                "kind": "github",
                "repository": "https://github.com/example/source",
                "revision": request.url.params["revision"],
            },
        )

    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(tree))
    )
    monkeypatch.setattr(
        _harness.subprocess, "run", lambda argv, **kwargs: commands.append(argv)
    )
    destination = tmp_path / "clone"
    result = CliRunner().invoke(
        _harness.app, ["pull", "codex", str(destination), "--revision", revision]
    )
    assert result.exit_code == 0, result.output
    assert commands == [
        ["git", "clone", "--", "https://github.com/example/source", str(destination)],
        ["git", "-C", str(destination), "checkout", "--detach", revision],
    ]


def test_pull_adapter_includes_support_files(tmp_path, monkeypatch):
    """Adapter downloads include support modules as well as the entrypoint."""
    revision = "a" * 40
    files = SourceFiles()
    files.update(
        {
            "adapter.py": b"import support",
            "support.py": b"VALUE = 1",
            "run.sh": b"#!/bin/sh\n",
        }
    )
    files.executables.add("run.sh")

    def request(request):
        """Serve source identities and require the adapter's immutable revision."""
        if request.url.path.endswith("/tree"):
            adapter = request.url.params["view"] == "adapter"
            return httpx.Response(
                200,
                json={
                    "kind": "ge" if adapter else "github",
                    "repository": "ge-package"
                    if adapter
                    else "https://github.com/example/source",
                    "revision": revision,
                    "paths": list(files),
                    "entrypoints": ["adapter.py"],
                },
            )
        assert request.url.params["revision"] == revision
        assert request.url.path.endswith("/archive")
        assert request.url.params["view"] == "adapter"
        return httpx.Response(200, content=pack(files))

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test", "fixture")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(request))
    )
    monkeypatch.setattr(_harness.subprocess, "run", lambda *args, **kwargs: None)
    destination = tmp_path / "clone"
    result = CliRunner().invoke(
        _harness.app, ["pull", "native", str(destination), "--adapter"]
    )
    assert result.exit_code == 0, result.output
    for path, data in files.items():
        assert (destination / ".ge-adapter" / path).read_bytes() == data
    assert (destination / ".ge-adapter" / "run.sh").stat().st_mode & 0o111


def test_adapter_pull_refuses_existing_symlink(tmp_path):
    """An upstream symlink cannot redirect adapter files outside the clone."""
    import pytest

    outside = tmp_path / "outside"
    outside.mkdir()
    destination = tmp_path / "clone"
    destination.mkdir()
    (destination / ".ge-adapter").symlink_to(outside, target_is_directory=True)
    files = {"adapter.py": b"source"}

    def answer(request):
        """Serve both transports to expose unsafe destination handling."""
        if request.url.path.endswith("/tree"):
            return httpx.Response(
                200, json={"paths": list(files), "revision": "a" * 40}
            )
        if request.url.path.endswith("/archive"):
            return httpx.Response(200, content=pack(files))
        return httpx.Response(200, content=b"source")

    with (
        httpx.Client(transport=httpx.MockTransport(answer)) as client,
        pytest.raises((OSError, ValueError)),
    ):
        _harness.pull_adapter(
            client, _push.Login("https://ge.test", "fixture"), "native", destination
        )
    assert not (outside / "adapter.py").exists()


def test_nested_ignore_cannot_reinclude_an_excluded_directory(tmp_path):
    """Nested negation cannot publish files beneath a parent excluded by Git."""
    (tmp_path / ".gitignore").write_text("secrets/\n*.txt\n")
    secret = tmp_path / "secrets"
    secret.mkdir()
    (secret / ".gitignore").write_text("!*.txt\n")
    (secret / "token.txt").write_text("private")
    visible = tmp_path / "visible"
    visible.mkdir()
    (visible / ".gitignore").write_text("!public.txt\n")
    (visible / "public.txt").write_text("public")
    files = _harness.local_files(tmp_path)
    assert "secrets/token.txt" not in files
    assert files["visible/public.txt"] == b"public"


def test_adapter_pull_distinguishes_missing_from_temporary_refusals(tmp_path):
    """Only a missing adapter suggests a starter; transient errors retain API detail."""
    import pytest

    for status, detail in (
        (404, "Not found"),
        (429, "Source service is busy; retry shortly"),
        (401, "Sign-in required"),
        (502, "Source unavailable; retry or open upstream"),
    ):

        def answer(request, status=status, detail=detail):
            """Return the selected upstream refusal without archive downloads."""
            assert request.url.path.endswith("/tree")
            return httpx.Response(status, json={"detail": detail})

        with (
            httpx.Client(transport=httpx.MockTransport(answer)) as client,
            pytest.raises(ValueError) as failure,
        ):
            _harness.pull_adapter(
                client,
                _push.Login("https://ge.test", "fixture"),
                "native",
                tmp_path,
            )
        if status == 404:
            assert "no adapter available" in str(failure.value)
        else:
            assert str(failure.value) == detail
            assert "se harness init" not in str(failure.value)


@pytest.mark.parametrize("kind", ["fifo", "socket"])
@pytest.mark.parametrize("ignored", [False, True])
def test_local_files_refuses_special_files_before_reading(
    tmp_path, monkeypatch, kind, ignored
):
    """FIFO and socket entries are never opened; Git exclusions still take priority."""
    import os
    import socket
    from contextlib import ExitStack
    from pathlib import Path
    from unittest.mock import Mock

    monkeypatch.chdir(tmp_path)
    special = tmp_path / "special"
    with ExitStack() as stack:
        if kind == "fifo":
            if not hasattr(os, "mkfifo"):
                pytest.skip("Named pipes are unavailable")
            os.mkfifo(special)
        else:
            if not hasattr(socket, "AF_UNIX"):
                pytest.skip("Unix sockets are unavailable")
            connection = stack.enter_context(socket.socket(socket.AF_UNIX))
            connection.bind("special")
        if ignored:
            (tmp_path / ".gitignore").write_text("special\n")
        original_read = Path.read_bytes

        def guarded_read(path):
            """Fail immediately if code attempts a potentially blocking special read."""
            if path == special:
                raise AssertionError("Special file was opened")
            return original_read(path)

        read = Mock(side_effect=guarded_read)
        monkeypatch.setattr(Path, "read_bytes", lambda path: read(path))
        original_open = os.open

        def guarded_open(path, *args, **kwargs):
            """Fail immediately if code opens the special entry by descriptor."""
            if os.path.basename(os.fspath(path)) == "special":
                raise AssertionError("Special file was opened")
            return original_open(path, *args, **kwargs)

        opened = Mock(side_effect=guarded_open)
        monkeypatch.setattr(os, "open", opened)
        if ignored:
            assert "special" not in _harness.local_files(tmp_path)
        else:
            with pytest.raises(
                ValueError, match="^Source path is not a regular file: special$"
            ):
                _harness.local_files(tmp_path)
        assert all(call.args[0] != special for call in read.call_args_list)
        assert all(
            os.path.basename(os.fspath(call.args[0])) != "special"
            for call in opened.call_args_list
        )


def _swap_before_read(monkeypatch, target, replace, *, folder=False):
    """Run *replace* once, between the collector's checks of *target* and its read, or
    its descent when *target* is a *folder*."""
    from ge_core import harness_package

    checked = harness_package.git_ignored

    def swap(root, path, directory=False):
        """The last check before the read: swap the entry, then answer as before."""
        if path == target and directory == folder:
            replace()
        return checked(root, path, directory=directory)

    monkeypatch.setattr(harness_package, "git_ignored", swap)


def test_local_files_refuses_a_file_swapped_for_a_link_after_its_checks(
    tmp_path, monkeypatch
):
    """A link swapped in after the checks never sends a read outside the tree."""
    source, secret = tmp_path / "source", tmp_path / "secret"
    source.mkdir()
    secret.write_bytes(b"outside\n")
    (source / "main.py").write_bytes(b"inside\n")

    def replace():
        """Swap the checked file for a link to a file outside the tree."""
        (source / "main.py").unlink()
        (source / "main.py").symlink_to(secret)

    _swap_before_read(monkeypatch, source / "main.py", replace)
    with pytest.raises(
        ValueError, match="^Source path changed while collected: main.py$"
    ):
        _harness.local_files(source)


def test_local_files_refuses_a_file_that_grows_after_its_checks(tmp_path, monkeypatch):
    """A file growing in place after its size is charged never reads past that size."""
    (tmp_path / "main.py").write_bytes(b"inside\n")

    def grow():
        """Append to the checked file, keeping its inode."""
        with (tmp_path / "main.py").open("ab") as handle:
            handle.write(b"x" * 4096)

    _swap_before_read(monkeypatch, tmp_path / "main.py", grow)
    with pytest.raises(
        ValueError, match="^Source path changed while collected: main.py$"
    ):
        _harness.local_files(tmp_path)


def test_local_files_refuses_a_file_that_shrinks_after_its_checks(
    tmp_path, monkeypatch
):
    """A file truncated in place after its size is charged is refused, never read
    short."""
    (tmp_path / "main.py").write_bytes(b"inside\n")

    def shrink():
        """Truncate the checked file, keeping its inode."""
        with (tmp_path / "main.py").open("r+b") as handle:
            handle.truncate(2)

    _swap_before_read(monkeypatch, tmp_path / "main.py", shrink)
    with pytest.raises(
        ValueError, match="^Source path changed while collected: main.py$"
    ):
        _harness.local_files(tmp_path)


def _linked_away(source, outside):
    """A tree whose folder `pkg` holds `main.py`, and a function that moves `pkg` aside
    and links its name to *outside*, which holds its own `main.py`."""
    (source / "pkg").mkdir(parents=True)
    outside.mkdir()
    (outside / "main.py").write_bytes(b"outside\n")
    (source / "pkg" / "main.py").write_bytes(b"inside\n")

    def replace():
        """Move the folder aside and link its name to the folder outside."""
        (source / "pkg").rename(source.parent / "moved")
        (source / "pkg").symlink_to(outside)

    return replace


@pytest.mark.parametrize("by_path", [False, True], ids=["fwalk", "by path"])
def test_local_files_refuses_a_folder_swapped_after_its_checks(
    tmp_path, monkeypatch, by_path
):
    """A folder swapped for a link after the filter keeps it is refused on either walk,
    never left out of the tree in silence."""
    import os

    source = tmp_path / "source"
    replace = _linked_away(source, tmp_path / "outside")
    if by_path:
        monkeypatch.delattr(os, "fwalk", raising=False)
    _swap_before_read(monkeypatch, source / "pkg", replace, folder=True)
    with pytest.raises(ValueError, match="^Source path changed while collected: pkg$"):
        _harness.local_files(source)


def test_local_files_refuses_a_folder_swapped_before_the_walk_lists_it(
    tmp_path, monkeypatch
):
    """Walking by path, a folder swapped for a link after `os.walk` checks it but before
    it lists it is refused, never read from outside the tree."""
    import os

    source = tmp_path / "source"
    replace = _linked_away(source, tmp_path / "outside")
    monkeypatch.delattr(os, "fwalk", raising=False)
    islink = os.path.islink
    swapped: list[str] = []

    def checked(path):
        """`os.walk`'s check before it queues `pkg`: answer, then swap it once."""
        answer = islink(path)
        if os.fspath(path) == os.fspath(source / "pkg") and not swapped:
            swapped.append(os.fspath(path))
            replace()
        return answer

    monkeypatch.setattr(os.path, "islink", checked)
    try:
        _harness.local_files(source)
        refused = None
    except ValueError as exc:
        refused = str(exc)
    assert swapped, "os.walk no longer checks islink before it lists a folder"
    assert refused == "Source path changed while collected: pkg"


def test_local_files_refuses_a_parent_swapped_before_a_file_is_checked(
    tmp_path, monkeypatch
):
    """Walking by path, a folder swapped for a link after its descent check but before
    its file is checked is caught by the post-read folder check: the read may open the
    swapped path, but the collection is refused and nothing is returned."""
    import os

    source = tmp_path / "source"
    replace = _linked_away(source, tmp_path / "outside")
    monkeypatch.delattr(os, "fwalk", raising=False)
    lstat = os.lstat
    swapped: list[str] = []

    def checked(path, *args, **kwargs):
        """The file's own check: swap its folder once first, then answer."""
        if os.fspath(path) == os.fspath(source / "pkg" / "main.py") and not swapped:
            swapped.append(os.fspath(path))
            replace()
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", checked)
    try:
        refused = None
        _harness.local_files(source)
    except ValueError as exc:
        refused = str(exc)
    assert swapped, "the collector no longer checks the file by path"
    assert refused == "Source path changed while collected: pkg/main.py"


def test_local_files_walks_by_path_where_the_platform_has_no_fwalk(
    tmp_path, monkeypatch
):
    """Windows has no `os.fwalk`: collection walks by path and keeps its rules."""
    import os

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "main.py").write_bytes(b"inside\n")
    (tmp_path / "linked.py").symlink_to(tmp_path / "pkg" / "main.py")
    monkeypatch.delattr(os, "fwalk", raising=False)
    assert dict(_harness.local_files(tmp_path)) == {"pkg/main.py": b"inside\n"}


@pytest.mark.parametrize("by_path", [False, True], ids=["fwalk", "by path"])
def test_local_files_reads_the_walked_folder_after_a_parent_swap(
    tmp_path, monkeypatch, by_path
):
    """A folder swapped for a link mid-walk still reads the folder the walk opened, or,
    walking by path, refuses the read that the link sends outside the tree."""
    import os

    if not by_path and not hasattr(os, "fwalk"):
        pytest.skip("descriptor walking needs os.fwalk")
    source = tmp_path / "source"
    replace = _linked_away(source, tmp_path / "outside")
    if by_path:
        monkeypatch.delattr(os, "fwalk", raising=False)
    _swap_before_read(monkeypatch, source / "pkg" / "main.py", replace)
    if not by_path:
        assert dict(_harness.local_files(source)) == {"pkg/main.py": b"inside\n"}
        return
    with pytest.raises(
        ValueError, match="^Source path changed while collected: pkg/main.py$"
    ):
        _harness.local_files(source)


def test_root_harness_registration_exposes_authoring_commands(tmp_path):
    """The root CLI dispatches every harness command and creates a starter."""
    from ge_cli.main import app

    runner = CliRunner()
    group = runner.invoke(app, ["harness", "--help"])
    assert group.exit_code == 0, group.output
    for command in ("init", "validate", "push", "pull"):
        help_result = runner.invoke(app, ["harness", command, "--help"])
        assert help_result.exit_code == 0, help_result.output
    result = runner.invoke(
        app, ["harness", "init", str(tmp_path), "--name", "root-dispatch"]
    )
    assert result.exit_code == 0, result.output
    assert 'name = "root-dispatch"' in (tmp_path / "se.toml").read_text()
    assert "NotImplementedError" in (tmp_path / "ge_harness.py").read_text()


@pytest.mark.parametrize("existing_adapter", [False, True])
def test_root_native_init_preserves_project_without_adapter(tmp_path, existing_adapter):
    """Native-only initialization preserves project metadata and adapter files."""
    import tomllib

    from ge_cli.main import app

    project = 'schema = 1\n[project]\nname = "native-project"\n[other]\nkeep = [1, 2]\n'
    (tmp_path / "se.toml").write_text(project)
    adapter = tmp_path / "ge_harness.py"
    original = b"# existing native integration\nVALUE = 42\n"
    if existing_adapter:
        adapter.write_bytes(original)
    result = CliRunner().invoke(
        app, ["harness", "init", str(tmp_path), "--name", "native-only", "--no-adapter"]
    )
    assert result.exit_code == 0, result.output
    written = (tmp_path / "se.toml").read_text()
    assert written.startswith(project)
    assert tomllib.loads(written) == {
        "schema": 1,
        "project": {"name": "native-project"},
        "other": {"keep": [1, 2]},
        "harness": {"name": "native-only"},
    }
    if existing_adapter:
        assert adapter.read_bytes() == original
    else:
        assert not adapter.exists()


def test_archive_path_aliases_are_refused_before_destination_creation(tmp_path):
    """An imported conflicting archive cannot leave a partially extracted clone."""
    import io
    import tarfile

    import pytest

    from ge_cli._harness import write_archive

    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for path in ("Foo.py", "foo.py"):
            member = tarfile.TarInfo(path)
            member.size = 1
            archive.addfile(member, io.BytesIO(b"x"))
    destination = tmp_path / "source"
    with pytest.raises(ValueError, match="collid"):
        write_archive(destination, data.getvalue())
    assert not destination.exists()


@pytest.mark.parametrize(
    "revision",
    [
        "--help",
        "--orphan=unexpected",
        "a" * 39,
        "A" * 40,
        "a" * 40 + "\n",
        None,
        123,
        ["a" * 40],
        {"revision": "a" * 40},
    ],
)
def test_github_pull_refuses_invalid_response_revision_before_git(
    tmp_path, monkeypatch, revision
):
    """An upstream response cannot turn a commit into Git options or partial work."""
    from unittest.mock import Mock

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "fixture")
    )
    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    json={
                        "kind": "github",
                        "repository": "https://github.com/example/source",
                        "revision": revision,
                    },
                ),
            )
        ),
    )
    run = Mock()
    monkeypatch.setattr(_harness.subprocess, "run", run)
    destination = tmp_path / "clone"
    result = CliRunner().invoke(_harness.app, ["pull", "codex", str(destination)])
    assert result.exit_code != 0
    assert "exact lowercase commit" in result.output
    run.assert_not_called()
    assert not destination.exists()


def test_local_files_retains_dotenv_templates_and_excludes_live_credentials(tmp_path):
    """CLI packaging follows the shared dotenv template policy at every depth."""
    templates = {
        ".env.example",
        ".env.sample",
        ".env.template",
        ".env.dist",
        "nested/.env.production.example",
        "nested/.env.sample",
    }
    credentials = {
        ".env",
        ".env.local",
        "nested/.env.production",
        ".env.secrets/key.txt",
    }
    for path in templates | credentials:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("API_KEY=your_api_key\n")
    files = _harness.local_files(tmp_path)
    assert set(files) == templates
    _harness.scan_source(files)


def test_dotenv_template_with_real_credentials_is_still_refused(tmp_path):
    """Keeping template files does not bypass their credential-content scan."""
    (tmp_path / "se.toml").write_text('[harness]\nname="template"\n')
    (tmp_path / ".env.example").write_text("GE_API_KEY=ge-sk-012345abcdef." + "a" * 32)
    result = CliRunner().invoke(_harness.app, ["validate", str(tmp_path)])
    assert result.exit_code != 0
    assert "credentials" in result.output


@pytest.mark.parametrize("error_code", [errno.EACCES, errno.EIO])
def test_local_files_propagates_directory_traversal_errors(
    tmp_path, monkeypatch, error_code
):
    """Unreadable or failing directories cannot silently produce partial uploads."""
    import os

    blocked = tmp_path / "nested"
    blocked.mkdir()
    (blocked / "helper.py").write_text("VALUE = 1\n")
    (tmp_path / "main.py").write_text("from nested import helper\n")
    failure = OSError(error_code, "source traversal failed", str(blocked))
    scandir = os.scandir
    blocked_stat = blocked.stat()

    def read_directory(path):
        """Simulate a filesystem error, by path or descriptor, in the real walk."""
        if os.path.samestat(os.stat(path), blocked_stat):
            raise failure
        return scandir(path)

    monkeypatch.setattr(os, "scandir", read_directory)
    with pytest.raises(OSError) as refused:
        _harness.local_files(tmp_path)
    assert refused.value is failure


def test_init_edits_a_manifest_still_named_ge_toml(tmp_path):
    """A project on the older name keeps one manifest: `init` edits it in place."""
    (tmp_path / "ge.toml").write_text('schema = 1\n[other]\nvalue = "keep"\n')
    result = CliRunner().invoke(
        _harness.app, ["init", str(tmp_path), "--name", "native", "--no-adapter"]
    )
    assert result.exit_code == 0, result.output
    assert 'name = "native"' in (tmp_path / "ge.toml").read_text()
    assert not (tmp_path / "se.toml").exists()


def test_init_writes_se_toml_where_both_names_exist(tmp_path):
    """Beside `ge.toml`, the `se.toml` the platform reads is the one `init` edits."""
    (tmp_path / "ge.toml").write_text("schema = 1\n")
    (tmp_path / "se.toml").write_text("schema = 1\n")
    result = CliRunner().invoke(
        _harness.app, ["init", str(tmp_path), "--name", "native", "--no-adapter"]
    )
    assert result.exit_code == 0, result.output
    assert 'name = "native"' in (tmp_path / "se.toml").read_text()
    assert "[harness]" not in (tmp_path / "ge.toml").read_text()
