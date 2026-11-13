"""The shipped external plugin loads from its manifest alone, as the image ships it."""

import shutil
from pathlib import Path

from ge_core.run_plugins import plugin


def test_the_card_loads_from_its_manifest_alone(tmp_path):
    """The hosted image holds an external plugin's `plugin.toml` and nothing else."""
    source = Path(__file__).resolve().parents[1]
    (tmp_path / "open-code-review").mkdir()
    shutil.copy(source / "plugin.toml", tmp_path / "open-code-review")

    found = plugin("open-code-review", tmp_path)

    assert found.manifest.external is True
    assert found.role_names == ("reviewer",)
    assert found.manifest.roles[0].harnesses == (
        "codex",
        "claude-code",
        "antigravity-cli",
    )


REPO = Path(__file__).resolve().parents[4]
PLUGINS = REPO / "packages" / "plugins"


def _review_tool():  # noqa: ANN202
    """The code-review tool's runner registry module, imported from its own source folder."""
    import sys

    sys.path.insert(0, str(PLUGINS / "code-review" / "src"))
    from review_core.launcher import runners

    return runners


def _agent_cli():  # noqa: ANN202
    """This plugin's command builder, loaded from its file as the workflow runs it."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("agent_cli", PLUGINS / "open-code-review/agent_cli.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_cli_a_review_card_offers_has_a_runner_row_and_a_session_command():
    """A CLI added to either card without its rows would fail every review that picks it."""
    import tomllib

    runners, agent_cli = _review_tool(), _agent_cli()
    registry = runners.load_registry()
    pins = tomllib.loads((REPO / "packages/ge-core/src/ge_core/pinned_clis.toml").read_text())
    # A pinned row is named for its binary; `harbor_agent` is the name a card's pick carries.
    runs = [row.get("run", {}) for row in pins["cli"]]
    takes_a_key = {run.get("harbor_agent") for run in runs if "api_key_env" in run}
    for name in ("code-review", "open-code-review"):
        for harness in plugin(name, PLUGINS).manifest.roles[0].harnesses:
            for kind in ("sign_in", *(["api_key"] if harness in takes_a_key else [])):
                row = runners.row_for(registry, harness, kind)
                # The platform's own switch keeps each CLI at the version the row installs.
                assert row.install and pins["update_off"][harness].items() <= row.env.items()
            for name_, value in pins["update_off"][harness].items():
                assert f"{name_}={value} " in agent_cli.command(harness, "high")
            assert "{model}" in agent_cli.command(harness, "high")
    table = tomllib.loads((PLUGINS / "open-code-review/agent-cli.toml").read_text())
    assert set(table) == set(plugin("open-code-review", PLUGINS).manifest.roles[0].harnesses)


def test_the_cards_effort_reaches_the_session_command_as_one_shell_word(tmp_path):
    """Open Code Review runs the command in a shell, so the effort is quoted; none means high."""
    agent_cli = _agent_cli()

    assert "--effort medium --prompt={prompt}" in agent_cli.command("antigravity-cli", "medium")
    assert "model_reasoning_effort='x; rm' {prompt}" in agent_cli.command("codex", "x; rm")
    assert "--effort high -- {prompt}" in agent_cli.command("claude-code", None)
    facts = tmp_path / "order.json"
    facts.write_text('{"harness": "codex", "effort": "xhigh"}')
    assert agent_cli.main([str(facts)]) == 0


def test_the_antigravity_row_installs_the_release_the_platform_pins():
    """The review tool carries its own copy of the pin, so it must name the platform's."""
    import tomllib

    pins = tomllib.loads((REPO / "packages/ge-core/src/ge_core/pinned_clis.toml").read_text())
    (agy,) = [r for r in pins["cli"] if r.get("run", {}).get("harbor_agent") == "antigravity-cli"]
    install = _review_tool().load_registry()["agy-ci"].install

    for artifact in agy["artifacts"].values():
        asset = artifact["url"].rsplit("/", 1)[-1].removesuffix(".tar.gz")
        assert f"/download/{agy['version']}/$asset.tar.gz" in install and f"asset={asset} " in install
        assert artifact["digest"].removeprefix("sha256:") in install


def test_the_workflow_reads_the_card_and_no_repository_variable():
    """The card is the only switch and the only source of the model, effort and credential."""
    import yaml

    text = (REPO / ".github/workflows/open-code-review.yml").read_text()
    job = yaml.safe_load(text)["jobs"]["review"]
    card, _, review = job["steps"][1:]

    assert "vars." not in text and "CODEX_AUTH_JSON_B64" not in text
    # The job holds an admin's SE key, so it runs for exactly the pull requests code-review does.
    guarded = yaml.safe_load((REPO / ".github/workflows/code-review.yml").read_text())
    assert " ".join(job["if"].split()) == " ".join(guarded["jobs"]["review"]["if"].split())
    # No pull request is skipped by its branch name: alert triage's `bot/` branches are reviewed.
    assert "head.ref" not in job["if"]
    assert card["env"]["SE_API_KEY"] == "${{ secrets.SE_API_KEY }}"
    assert "--plugin open-code-review" in card["run"] and "agent_cli.py" in card["run"]
    assert review["if"] == "steps.card.outputs.off != 'true'"
    assert review["with"]["llm_model"] == "${{ steps.card.outputs.model }}"
