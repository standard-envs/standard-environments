"""The executor's GitHub login files, against GitHub's documented `/user` shape."""

import httpx
from step_world import step_module

login = step_module("step.session_login")


def test_the_identity_is_the_tokens_account_with_its_noreply_address() -> None:
    """Commits name the signed-in account, never an address it did not publish."""
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        """GitHub's `/user` for the bearer token."""
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={"login": "octo", "id": 42, "name": "Octo Cat"})

    http = httpx.Client(transport=httpx.MockTransport(answer))
    assert login.identity(http, "gho_x") == ("octo", "Octo Cat", "42+octo@users.noreply.github.com")
    assert seen == ["Bearer gho_x"]


def test_gh_is_signed_in_and_git_asks_gh_for_the_token() -> None:
    """One helper line clears any earlier helper, so only `gh` answers for GitHub."""
    files = login.login_files("gho_x", "octo", "Octo Cat", "42+octo@users.noreply.github.com")
    assert "oauth_token: gho_x" in files[".config/gh/hosts.yml"]
    config = files[".gitconfig"]
    assert "helper =\n    helper = !gh auth git-credential" in config
    assert 'email = "42+octo@users.noreply.github.com"' in config


def test_git_reads_back_a_display_name_with_config_syntax_in_it(tmp_path) -> None:
    """A GitHub name may hold `;`, `#`, quotes or a backslash; git must read back exactly that name."""
    import subprocess

    name = 'Dev; Ops #1 "the" \\ crew'
    files = step_module("step.session_login").login_files("t", "octo", name, "42+octo@users.noreply.github.com")
    config = tmp_path / "gitconfig"
    config.write_text(files[".gitconfig"])
    read = subprocess.run(["git", "config", "--file", str(config), "user.name"], capture_output=True, text=True)
    assert read.stdout.rstrip("\n") == name
