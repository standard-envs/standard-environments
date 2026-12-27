"""Team experiments use immutable task versions and saved credential references."""

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli.main import app

TASK = "eaa8e795-7d16-4670-99c9-a1c378b141aa"
BENCHMARK = "11111111-2222-3333-4444-555555555555"
KEY = "c44d6bba-372d-4645-be3d-1867299e9067"
GROUP = "22222222-2222-4333-8444-555555555555"


def test_grid_submission_preserves_choices_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two linked axes and three rounds reach the launch route without secrets."""
    config = tmp_path / "experiment.toml"
    config.write_text(
        "rounds=3\nconcurrency=2\n"
        f'[profile_credentials]\nlead="{KEY}"\n'
        '[judge]\nenv.REWARDKIT_JUDGE="codex"\n'
        '[[axes]]\nseats=["lead"]\nchoices=["lead","worker"]\n'
        '[[axes]]\nseats=["worker","helper"]\nchoices=["lead","worker","helper"]\n'
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Capture the launch and return a created group."""
        requests.append(request)
        return httpx.Response(
            202,
            json={
                "group_id": GROUP,
                "targets": [{"harness": "team-harness"}],
                "attempts": {"total_count": 18},
            },
        )

    monkeypatch.setattr(
        _push,
        "load_login",
        lambda: _push.Login("https://ge.test/api/ge", "secret-token"),
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    args = [
        "task",
        "team-run",
        TASK,
        "--benchmark",
        BENCHMARK,
        "--experiment",
        str(config),
        "--sandbox",
        "docker",
    ]
    first = CliRunner().invoke(app, args)
    second = CliRunner().invoke(app, args)

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    assert [request.url.path for request in requests] == ["/api/ge/run-groups"] * 2
    body = json.loads(requests[0].content)
    assert body["custom_benchmark_id"] == BENCHMARK
    assert body["selection"] == {"mode": "subset", "task_ids": [TASK]}
    assert body["run"]["team_lineup"]["axes"] == [
        {"seats": ["lead"], "choices": ["lead", "worker"]},
        {"seats": ["worker", "helper"], "choices": ["lead", "worker", "helper"]},
    ]
    assert body["run"]["profile_credentials"] == {"lead": KEY}
    assert body["run"]["env"] == {"REWARDKIT_JUDGE": "codex"}
    assert body["run"]["n_attempts"] == 3
    assert body["run"]["max_concurrency"] == 2
    assert body["idempotency_key"] == json.loads(requests[1].content)["idempotency_key"]
    assert b"secret-token" not in requests[0].content
    assert GROUP in first.output


@pytest.mark.parametrize(
    ("experiment", "expected"),
    [
        ("authored=true\n", {"authored": True}),
        ('uniform=["lead"]\n', {"uniform": ["lead"]}),
        ('mixed=[{lead="worker"}]\n', {"mixed": [{"lead": "worker"}]}),
        (
            f'[seats.lead]\ncredential_id="{KEY}"\n',
            {"seats": {"lead": {"credential_id": KEY}}},
        ),
    ],
)
def test_lineup_modes_submit_exact_choices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, experiment: str, expected: dict
) -> None:
    """Authored, uniform, mixed and individual seats retain their API shape."""
    config = tmp_path / "experiment.toml"
    config.write_text(experiment)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Return the fields the command displays from a created group."""
        requests.append(request)
        return httpx.Response(
            202, json={"group_id": GROUP, "targets": [], "attempts": {"total_count": 1}}
        )

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "token")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = CliRunner().invoke(
        app,
        ["task", "team-run", TASK, "--dataset", BENCHMARK, "--experiment", str(config)],
    )
    assert result.exit_code == 0, result.output
    body = json.loads(requests[0].content)
    assert body["dataset_id"] == BENCHMARK
    assert body["run"]["team_lineup"] == expected


def test_authored_dry_run_preserves_profile_key_without_submitting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preview an authored key as its seat credential using only the preview route."""
    config = tmp_path / "experiment.toml"
    config.write_text(f'rounds=2\n[profile_credentials]\nlead="{KEY}"\n')
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Return a single-lineup preview."""
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "tasks": {
                    TASK: {
                        "lineups": "1",
                        "trials": "2",
                        "compute": None,
                        "pricing": None,
                    }
                },
                "trials": "2",
            },
        )

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "token")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = CliRunner().invoke(
        app,
        [
            "task",
            "team-run",
            TASK,
            "--benchmark",
            BENCHMARK,
            "--experiment",
            str(config),
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert [request.url.path for request in requests] == ["/api/ge/tasks/team-plans"]
    assert json.loads(requests[0].content)["tasks"][TASK] == {
        "seats": {"lead": {"credential_id": KEY}}
    }
    assert "Trials: 2" in result.output


def test_grid_dry_run_uses_local_task_without_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A local linked grid counts six lineups and eighteen trials without network."""
    (tmp_path / "task.toml").write_text(
        "".join(
            f'[[metadata.team.members]]\nname="{name}"\ncli="{name}"\n'
            for name in ("lead", "worker", "helper")
        )
    )
    config = tmp_path / "experiment.toml"
    config.write_text(
        'rounds=3\n[[axes]]\nseats=["lead"]\nchoices=["lead","worker"]\n'
        '[[axes]]\nseats=["worker","helper"]\nchoices=["lead","worker","helper"]\n'
    )
    monkeypatch.setattr(
        _push, "client", lambda: pytest.fail("local preview called HTTP")
    )
    result = CliRunner().invoke(
        app,
        [
            "task",
            "team-run",
            TASK,
            "--benchmark",
            BENCHMARK,
            "--experiment",
            str(config),
            "--dry-run",
            "--task-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "6 lineups, 18 trials" in result.output
    assert "unavailable" in result.output


@pytest.mark.parametrize(
    "seat_choice", ["", f'\n[seats.lead]\ncredential_id="{KEY}"\n']
)
def test_empty_authored_dry_run_does_not_preview_a_default_lineup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seat_choice: str
) -> None:
    """An explicit false authored selection cannot preview an authored lineup."""
    config = tmp_path / "experiment.toml"
    config.write_text("authored=false\n" + seat_choice)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Offer the single default lineup the preview endpoint would return."""
        requests.append(request)
        return httpx.Response(
            200,
            json={"tasks": {TASK: {"lineups": "1", "trials": "1"}}, "trials": "1"},
        )

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "token")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = CliRunner().invoke(
        app,
        [
            "task",
            "team-run",
            TASK,
            "--benchmark",
            BENCHMARK,
            "--experiment",
            str(config),
            "--dry-run",
        ],
    )
    assert result.exit_code == 2
    assert "must select at least one lineup" in result.output
    assert requests == []


def test_conflicting_credentials_reach_the_launch_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch API owns the refusal for mixed credential formats."""
    config = tmp_path / "experiment.toml"
    config.write_text(
        f'[profile_credentials]\nlead="{KEY}"\n[seats.lead]\ncredential_id="{KEY}"\n'
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Refuse the combination as the run-group schema does."""
        requests.append(request)
        return httpx.Response(422, json={"detail": "seat selection names its own key"})

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "token")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = CliRunner().invoke(
        app,
        [
            "task",
            "team-run",
            TASK,
            "--benchmark",
            BENCHMARK,
            "--experiment",
            str(config),
        ],
    )
    assert result.exit_code == 2
    assert len(requests) == 1
    assert requests[0].url.path == "/api/ge/run-groups"
    assert "seat selection names its own key" in result.output


def test_provisioning_model_reaches_the_launch_only_when_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flag is sent only when given, and each choice gets its own request key."""
    config = tmp_path / "experiment.toml"
    config.write_text("authored=true\n")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Capture the launch and return a created group."""
        requests.append(request)
        return httpx.Response(
            202, json={"group_id": GROUP, "targets": [], "attempts": {"total_count": 1}}
        )

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "token")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    args = ["task", "team-run", TASK, "--benchmark", BENCHMARK]
    args += ["--experiment", str(config), "--sandbox", "gcpbatch"]
    for choice in (
        [],
        ["--provisioning-model", "spot"],
        ["--provisioning-model", "STANDARD"],
    ):
        result = CliRunner().invoke(app, args + choice)
        assert result.exit_code == 0, result.output

    bodies = [json.loads(request.content) for request in requests]
    assert [body["run"]["sandbox"] for body in bodies] == [
        {"provider": "gcpbatch"},
        {"provider": "gcpbatch", "provisioning_model": "SPOT"},
        {"provider": "gcpbatch", "provisioning_model": "STANDARD"},
    ]
    assert len({body["idempotency_key"] for body in bodies}) == 3


def test_lane_refusal_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 409 refusal reaches the caller without claiming a launch succeeded."""
    config = tmp_path / "experiment.toml"
    config.write_text("authored=true\n")
    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "token")
    )
    monkeypatch.setattr(
        _push,
        "client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    409, json={"detail": "lane does not support teams"}
                )
            )
        ),
    )
    result = CliRunner().invoke(
        app,
        [
            "task",
            "team-run",
            TASK,
            "--benchmark",
            BENCHMARK,
            "--experiment",
            str(config),
        ],
    )
    assert result.exit_code == 2
    assert "lane does not support teams" in result.output
    assert GROUP not in result.output


def test_named_override_round_trips_with_a_catalog_pick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local preview, hosted preview and group launch agree on the two picks."""
    (tmp_path / "task.toml").write_text(
        "".join(
            f'[[metadata.team.members]]\nname="{name}"\ncli="pi"\n'
            'model="openai/old"\nreasoning="low"\n'
            'command="pi -m {model} --effort {reasoning} --fixture-flag keep"\n'
            for name in ("blue", "green")
        )
    )
    green_key = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2"
    config = tmp_path / "experiment.toml"
    config.write_text(
        f'[seats.blue]\ncredential_id="{KEY}"\n[seats.blue.override]\nmodel="openai/new"\n'
        f'[seats.green]\nharness="codex"\nprovider_model_id="sol"\ncredential_id="{green_key}"\n'
        "[seats.green.options]\ntop_k=0\n"
    )
    args = ["--experiment", str(config)]
    local = CliRunner().invoke(app, ["task", "team-plan", str(tmp_path), *args])
    assert local.exit_code == 0, local.output
    [target] = json.loads(local.output)["targets"]
    assert target["members"][0] == {
        "name": "blue",
        "cli": "pi",
        "model": "openai/new",
        "reasoning": "low",
    }
    assert "fixture-flag" not in local.output
    lineup = {
        "seats": {
            "blue": {"credential_id": KEY, "override": {"model": "openai/new"}},
            "green": {
                "harness": "codex",
                "provider_model_id": "sol",
                "credential_id": green_key,
                "options": {"top_k": 0},
            },
        }
    }
    assert target["seats"] == lineup["seats"]
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        """Keep the serialized requests and answer without a server."""
        requests.append(request)
        if request.url.path.endswith("/team-plans"):
            return httpx.Response(
                200, json={"tasks": {TASK: {"lineups": "1", "trials": "1"}}}
            )
        return httpx.Response(
            202, json={"group_id": GROUP, "targets": [], "attempts": {"total_count": 1}}
        )

    monkeypatch.setattr(
        _push, "load_login", lambda: _push.Login("https://ge.test/api/ge", "token")
    )
    monkeypatch.setattr(
        _push, "client", lambda: httpx.Client(transport=httpx.MockTransport(handle))
    )
    run = ["task", "team-run", TASK, "--dataset", BENCHMARK, *args]
    for flags in (["--dry-run"], []):
        result = CliRunner().invoke(app, [*run, *flags])
        assert result.exit_code == 0, result.output
    preview, launch = requests
    assert json.loads(preview.content)["tasks"][TASK] == lineup
    assert json.loads(launch.content)["run"]["team_lineup"] == lineup
