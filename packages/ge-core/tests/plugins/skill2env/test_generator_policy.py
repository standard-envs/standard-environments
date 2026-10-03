"""Generator login state has no shell exemptions and stays within owned state."""

from ge_core.plugins.skill2env._upstream.generator import ContainerizedCodexRunner


def runner_for(tmp_path):
    """Use only fake authentication beneath the test-owned state tree."""
    auth = tmp_path / "auth.json"
    auth.write_text('{"canary":"NOT_A_CREDENTIAL"}')
    return ContainerizedCodexRunner(auth_json=auth, image="pinned-image")


def test_shared_home_has_no_shell_approval_exemptions(tmp_path):
    """Every shell tool remains subject to the native-login filesystem deny."""
    runner = runner_for(tmp_path)
    home = runner._ensure_shared_codex_home()
    assert not list(home.rglob("*.rules"))


def test_shared_home_is_beneath_owned_state_and_removed_on_close(tmp_path):
    """The runner releases its private CLI state after generation stops."""
    runner = runner_for(tmp_path)
    home = runner._ensure_shared_codex_home()
    assert home.is_relative_to(tmp_path)
    runner.close()
    assert not home.exists()
    runner.close()
