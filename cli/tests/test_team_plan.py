"""An experiment varies the CLI configuration without changing the workflow."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ge_cli.main import app
from ge_cli_core.team import Experiment, lineups


def _team():
    """A scripted member and three agents with distinct startup and messaging rules."""
    return {
        "members": [
            {
                "name": "lead",
                "cli": "a",
                "model": "one",
                "command": "a {model}",
                "start": "now",
                "env": {"PRIVATE": "do-not-print"},
            },
            {
                "name": "left",
                "cli": "b",
                "model": "two",
                "command": "b {model}",
                "start": "on_message",
                "role": "reviewer",
            },
            {"name": "right", "cli": "c", "model": "three", "prompt": "retain me"},
            {"name": "watch", "cli": "script", "command": "observe"},
        ],
        "ends_when": ["lead"],
    }


def test_team_grid_preserves_linked_workers_and_retry_identity():
    """Two lead choices times three linked worker choices produce six full teams."""
    team = _team()
    axes = [
        {"seats": ["lead"], "choices": ["lead", "left", "lead"]},
        {"seats": ["left", "right"], "choices": ["left", "lead", "right"]},
    ]
    variants = list(lineups(team, Experiment.model_validate({"axes": axes})))
    assert len(variants) == 6
    assert [v[0] for v in variants] == [
        v[0] for v in lineups(team, Experiment.model_validate({"axes": axes[::-1]}))
    ]
    assert len(set(v[0] for v in variants)) == 6
    for _, effective in variants:
        lead, left, right, watch = effective["members"]
        assert left["model"] == right["model"]
        assert (left["role"], left["start"], right["prompt"]) == (
            "reviewer",
            "on_message",
            "retain me",
        )
        assert watch == team["members"][-1]
        assert effective["ends_when"] == ["lead"]
        assert lead["command"].startswith(lead["cli"] + " ")
    assert team["members"][0]["model"] == "one"


def test_authored_uniform_and_mixed_are_distinct():
    """Defaults and repeated choices collapse, while an effort override survives."""
    team = _team()
    plan = Experiment.model_validate(
        {
            "authored": True,
            "uniform": ["left"],
            "mixed": [{"lead": "lead"}, {"left": "other"}],
            "profiles": {
                "other": {"source": "lead", "model": "four", "reasoning": "low"}
            },
        }
    )
    baseline, uniform, mixed = [v for _, v in lineups(team, plan)]
    assert baseline == team
    assert [m.get("model") for m in uniform["members"]] == ["two", "two", "two", None]
    assert mixed["members"][1]["command"] == "a {model}"
    assert mixed["members"][1]["reasoning"] == "low"
    assert mixed["members"][1]["model"] == "four"
    assert mixed["members"][2] == team["members"][2]


@pytest.mark.parametrize("seats", [["left", "left"], ["missing"], ["watch"]])
def test_invalid_grid_does_not_silently_change_the_roster(seats):
    """A seat may vary on one axis, and only model-backed seats can vary."""
    with pytest.raises(ValueError, match="seat"):
        list(
            lineups(
                _team(),
                Experiment.model_validate(
                    {"axes": [{"seats": seats, "choices": ["lead"]}]}
                ),
            )
        )


def test_cli_preview_counts_trials_without_printing_task_secrets(tmp_path: Path):
    """Preview slots and concurrency without invoking a runner."""
    (tmp_path / "task.toml").write_text(
        "".join(
            f'[[metadata.team.members]]\nname="{member["name"]}"\ncli="{member["cli"]}"\ncommand="do-not-print"\n'
            for member in _team()["members"]
        )
    )
    config = tmp_path / "plan.toml"
    config.write_text(
        'rounds=3\nconcurrency=3\n[[axes]]\nseats=["lead"]\nchoices=["lead","left"]\n[[axes]]\nseats=["left","right"]\nchoices=["left","right","lead"]\n'
    )
    result = CliRunner().invoke(
        app, ["task", "team-plan", str(tmp_path), "--experiment", str(config)]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert (len(payload["targets"]), payload["trials"], payload["concurrency"]) == (
        6,
        18,
        3,
    )
    assert "do-not-print" not in result.stdout


@pytest.mark.parametrize(
    "malformed",
    [
        'metadata = "text"',
        '[metadata]\nteam = "not a roster"',
        '[[metadata.team.members]]\nname=["array"]\ncli="agent"',
    ],
)
def test_invalid_team_plan_describes_the_expected_roster(
    tmp_path: Path, malformed: str
):
    """Malformed metadata gets an actionable CLI error."""
    (tmp_path / "task.toml").write_text(malformed)
    result = CliRunner().invoke(app, ["task", "team-plan", str(tmp_path)])
    assert result.exit_code == 2
    assert "metadata.team.members" in result.output


@pytest.mark.parametrize("field", ["start", "model"])
def test_team_plan_date_is_a_parameter_error(tmp_path, field):
    """TOML dates cannot be written as JSON values in a preview."""
    (tmp_path / "task.toml").write_text(
        f'[[metadata.team.members]]\nname="seat"\ncli="a"\n{field}=2026-12-17'
    )
    result = CliRunner().invoke(app, ["task", "team-plan", str(tmp_path)])
    assert result.exit_code == 2
    assert "date" in result.output.lower()
    assert not result.stdout.startswith("{")


def test_team_summary_counts_without_expanding_the_product(tmp_path, monkeypatch):
    """Count a billion targets without visiting them."""
    from types import SimpleNamespace

    from ge_cli_core import team

    def forbidden(*args):
        """Any Cartesian iteration here would defeat the summary."""
        raise AssertionError("enumerated grid")

    monkeypatch.setattr(team, "itertools", SimpleNamespace(product=forbidden))
    (tmp_path / "task.toml").write_text(
        "".join(
            f'[[metadata.team.members]]\nname="s{i}"\ncli="c{i}"\n' for i in range(30)
        )
    )
    plan = tmp_path / "plan.toml"
    plan.write_text(
        'rounds=3\nauthored=true\nuniform=["s0","s1"]\n'
        '[profiles.alias]\nsource="s0"\n'
        + "".join(
            f'[[axes]]\nseats=["s{i}"]\nchoices=["s0","alias","s1"]\n'
            for i in range(30)
        )
    )
    result = CliRunner().invoke(
        app,
        ["task", "team-plan", str(tmp_path), "--experiment", str(plan), "--summary"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["lineups"] == 2**30 + 1
    assert payload["trials"] == 3 * (2**30 + 1)
    assert "targets" not in payload


def test_streamed_targets_begin_before_the_last_combination(monkeypatch, tmp_path):
    """The CLI can deliver a target while subsequent grid combinations are pending."""
    import itertools
    from types import SimpleNamespace

    from ge_cli_core import team

    (tmp_path / "task.toml").write_text(
        '[[metadata.team.members]]\nname="x"\ncli="a"\n'
        '[[metadata.team.members]]\nname="y"\ncli="b"\n'
    )
    plan = tmp_path / "plan.toml"
    plan.write_text('[[axes]]\nseats=["x"]\nchoices=["x","y"]\n')
    output = []

    def interleave(*args):
        """The first target must reach the output before producing the second."""
        pairs = itertools.product(*args)
        yield next(pairs)
        assert '"digest"' in "".join(output)
        yield from pairs

    def write(data, **kwargs):
        """Record the actual output boundaries."""
        output.append(data)

    monkeypatch.setattr(team, "itertools", SimpleNamespace(product=interleave))
    from ge_cli import main as cli_main

    monkeypatch.setattr(cli_main.typer, "echo", write)
    cli_main.team_plan(tmp_path, plan)
    assert len(json.loads("".join(output))["targets"]) == 2


@pytest.mark.parametrize(
    ("command", "model", "expected"),
    [
        ("a {model}", "one", 1),
        ("a {model} {reasoning}", "one", 2),
        ("a {model}", "one-{reasoning}", 2),
        ("a fixed", "one-{reasoning}", 1),
    ],
)
def test_effort_only_counts_when_used(command, model, expected):
    """An ignored reasoning setting must not multiply an axis."""
    team = _team()
    team["members"][0].update(command=command, model=model, reasoning="high")
    plan = Experiment.model_validate(
        {
            "profiles": {"other": {"source": "lead", "reasoning": "low"}},
            "axes": [{"seats": ["lead"], "choices": ["lead", "other"]}],
        }
    )
    targets = list(lineups(team, plan))
    assert len(targets) == expected
    assert targets[0][1] == team


def test_fixed_command_keeps_original_seat_metadata():
    """Equivalent commands collapse without overwriting the authored roster."""
    team = _team()
    team["members"][0].update(command="a fixed", reasoning="high")
    team["members"][1].update(cli="a", command="a fixed", reasoning="low")
    plan = Experiment.model_validate(
        {
            "authored": True,
            "uniform": ["lead", "left"],
            "profiles": {"other": {"source": "lead", "model": "unused"}},
            "mixed": [{"lead": "other"}],
        }
    )
    targets = list(lineups(team, plan))
    assert len(targets) == 2
    assert targets[0][1] == team


def test_sparse_choices_do_not_retain_roster_per_lineup():
    """Keep only changed seats and one label per uniform choice while counting."""
    from ge_cli_core.team import LineupPlan

    names = [f"s{i}" for i in range(100)]
    team = {"members": [{"name": name, "cli": name} for name in names]}
    plan = LineupPlan(
        team,
        Experiment(uniform=names, mixed=[{}] * 100 + [{name: "s0"} for name in names]),
    )
    assert plan.count == 200
    assert sum(1 if isinstance(row, str) else len(row) for row in plan.explicit) == 199


def test_sparse_choices_overlap_linked_and_fixed_seats():
    """Repair a split linked group or change a fixed seat and check the union."""
    from ge_cli_core.team import LineupPlan

    plan = LineupPlan(
        _team(),
        Experiment.model_validate(
            {
                "authored": True,
                "uniform": ["right", "left"],
                "axes": [
                    {"seats": ["lead", "left"], "choices": ["lead", "left", "right"]}
                ],
                "mixed": [
                    {"lead": "left"},
                    {"right": "left"},
                    {"lead": "right", "left": "right"},
                    {"left": "lead"},
                ],
            }
        ),
    )
    assert plan.count == 6
    assert len({digest for digest, _ in plan.targets()}) == 6


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_nonfinite_seat_options_fail_before_streaming(value):
    """A hand-written TOML plan cannot produce nonstandard JSON number tokens."""
    from ge_cli_core.team import preview

    task = b'[[metadata.team.members]]\nname="lead"\ncli="a"\n'
    experiment = f'[seats.lead]\nharness="other"\noptions.reasoning_effort={value}\n'
    with pytest.raises(ValueError, match="finite"):
        next(preview(task, experiment.encode()))


def test_named_override_reset_restores_the_unmodified_task():
    """Dropping the override returns to the saved login and original runtime."""
    team = _team()
    login = {"credential_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"}
    swap = {"harness": "codex", "provider_model_id": "sol"}

    def resolve(name, fields):
        """Use the same source team for each edit."""
        pick = {**login, **fields}
        plan = Experiment.model_validate({"seats": {name: pick, "right": swap}})
        return next(lineups(team, plan))

    before, _ = resolve("lead", {})
    edit, changed = resolve("lead", {"override": {"model": "new"}})
    after, reset = resolve("lead", {})
    assert before == after != edit
    assert changed["members"][0] == {**_team()["members"][0], "model": "new"}
    assert reset["members"][0] == _team()["members"][0]
    assert team == _team()
    with pytest.raises(ValueError, match="unknown or scripted seats"):
        resolve("watch", {"override": {"model": "new"}})


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"model": None},
        {"model": ""},
        {"reasoning": 0},
        {"model": "new", "source": "left"},
        {"model": "new", "command": "other"},
        {"reasoning": "high", "image": "other"},
    ],
)
def test_named_override_accepts_only_selected_inputs(fields):
    """An override supplies a model or effort on the named seat's own command."""
    with pytest.raises(ValueError):
        Experiment.model_validate({"seats": {"lead": {"override": fields}}})
