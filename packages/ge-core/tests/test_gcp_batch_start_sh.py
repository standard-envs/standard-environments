"""A Batch phase that starts a team package's own `start.sh`, with a fake `docker`."""

from __future__ import annotations

import asyncio
import json
import os
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from ge_cli_core.repo_manifest import package_version
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.bundle import bundle_path
from ge_core.gcp_batch.client import (
    FAILED,
    RUNNING,
    SUCCEEDED,
    SecretVersionMissing,
)
from ge_core.gcp_batch.handle import GcpBatchHandle, batch_job_id
from ge_core.gcp_batch.manifest import (
    GRADED_IN_PLACE,
    TASK_PATH_SCHEME,
    BatchPhase,
    CasLocation,
    PhaseDone,
    PhaseManifest,
    SecretPayload,
    manifest_object,
    usage_object,
)
from ge_core.gcp_batch.objects import LocalNamedObjectStore, NamedObjectMissing
from ge_core.gcp_batch.registry import ObservedLayerBytes
from ge_core.gcp_batch.runner import PhaseSetupError, _build_spec, run_phase
from ge_core.gcp_batch.start_sh import (
    _write_env,
    adopt_job_folder,
    launched_folder,
    literal_start_sh_args,
    start_sh_args,
)
from ge_core.gcp_batch.testing import Harness
from ge_core.gcp_batch.usage import PhaseUsage
from ge_core.harbor.launcher_inputs import LauncherInputError
from ge_core.live import vm
from ge_core.live_relay import LiveRelayReader
from ge_core.models.credential import CredentialMaterial, CredentialSource
from ge_core.ports.gateway_route import GatewayRuntime
from ge_core.ports.runner import JobSpec, RunStatus

CONTAINER = "a" * 64
#: `create` keeps its argv; `start` does what a launcher does in the created folder.
DOCKER = """\
#!/bin/sh
echo "$1" >> {state}/calls
case "$1" in
create) printf '%s\\n' "$@" > {state}/argv; echo {container};;
start)
  [ "$2 $3" = "--attach {container}" ] || exit 9
  package=$(grep -A1 -x -e --workdir {state}/argv | tail -1)
  cd "$package" || exit 9
  find . -type f | sort > {state}/package
  [ ! -f .env ] || {{ ls -l .env | cut -c1-10; cat .env; }} > {state}/dotenv
  echo SECRET=made-up-value > .env
  mkdir -p "jobs/{folder}/task__one"
  echo '{{"id": "x"}}' > "jobs/{folder}/result.json"
  {then};;
esac
"""


def _docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, folder: str, then: str
) -> Path:
    """Put the fake `docker` first on PATH; its record is in the returned folder."""
    state = tmp_path / "state"
    state.mkdir()
    binary = tmp_path / "bin" / "docker"
    binary.parent.mkdir()
    binary.write_text(
        DOCKER.format(state=state, container=CONTAINER, folder=folder, then=then)
    )
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary.parent}:{os.environ['PATH']}")
    return state


async def _phase(
    tmp_path: Path,
    *,
    args: list[str],
    literal_args: bool = False,
    launcher: bool = True,
    phase: BatchPhase = BatchPhase.AGENT,
    stop: asyncio.Event | None = None,
    named: LocalNamedObjectStore | None = None,
    env: dict[str, dict[str, str]] | None = None,
    secret: SecretPayload | None = None,
    task_toml: str = 'schema_version = "1.4"\n',
    members: dict[str, dict[str, str | None]] | None = None,
    launcher_inputs: dict[str, Any] | None = None,
    launcher_files: dict[str, str] | None = None,
    replay: bool = False,
    verifier: dict[str, bool] | None = None,
    gateway_seats: dict[str, Any] | None = None,
) -> tuple[PhaseManifest, PhaseDone, list[str]]:
    """Run one stored package's phase; its manifest, result and shipped paths."""
    view = tmp_path / "view"
    files = {
        "task.toml": task_toml,
        # An unapproved build, which an ordinary phase refuses to stage.
        "environment/Dockerfile": "FROM registry.example/unapproved:1\n",
    }
    if launcher:
        files |= {
            "team/launcher/start.sh": "#!/bin/sh\n",
            "team/launcher/task/.env.example": "SECRET=\n",
        }
    for name, text in (files | (launcher_files or {})).items():
        (view / name).parent.mkdir(parents=True, exist_ok=True)
        (view / name).write_text(text)
        (view / name).chmod(0o644)
    cas = LocalFileStorage(tmp_path / "cas")
    named = named or LocalNamedObjectStore(tmp_path / "named")
    digest = (await cas.put_dir_layered(view)).digest
    location = CasLocation(bucket="cas", project="p")
    manifest = PhaseManifest(
        job_id=uuid4(),
        phase=phase,
        harbor_job_config={
            "tasks": [{"path": f"{TASK_PATH_SCHEME}{digest}"}],
            "agents": [{"name": "team-harness"}],
            "n_attempts": 1,
            "start_sh": {"args": args}
            | ({"literal_args": True} if literal_args else {})
            | ({"env": env} if env else {})
            | ({"members": members} if members else {})
            | ({"gateway_seats": gateway_seats} if gateway_seats else {}),
        }
        | ({"verifier": verifier} if verifier else {}),
        task_archive_digests=[digest],
        task_cas=location,
        tree_cas=location,
        images={"unapproved:1": "registry.example/unapproved@sha256:" + "b" * 64},
    )
    if launcher_files:
        runner = Harness(tmp_path).runner
        config = manifest.harbor_job_config
        if launcher_inputs:
            declaration = launcher_inputs["declaration"]
            launcher_inputs = (
                {"task_id": declaration["task_id"]}
                | launcher_inputs
                | {"declaration": {"archive_digest": digest} | declaration}
            )
            config["start_sh"]["launcher_inputs"] = launcher_inputs
        spec = JobSpec(
            job_id=manifest.job_id, harbor_job_config=config, environment="gcpbatch"
        )
        if replay:
            spec = JobSpec.model_validate_json(spec.model_dump_json())
        agent = runner._agent_config(spec, [digest])
        manifest = runner._phase_manifest(spec, phase, agent, [digest], {})
        grader = runner._phase_manifest(
            spec, BatchPhase.GRADER, runner._grader_config(agent), [digest], {}
        )
        assert "launcher_inputs" not in grader.model_dump_json()
        assert "start_sh" not in grader.harbor_job_config
        if launcher_inputs:
            assert (
                spec.harbor_job_config["start_sh"]["launcher_inputs"] == launcher_inputs
            )
        else:
            assert "launcher_inputs" not in manifest.model_dump_json()
    await named.write(
        manifest_object(manifest.job_id, phase), manifest.model_dump_json().encode()
    )

    def staged(images: dict[str, str]) -> None:
        """No image is pulled for a launcher that builds its own."""
        assert images == {}

    done = await run_phase(
        job_id=manifest.job_id,
        phase=phase,
        named=named,
        task_cas_for=lambda _: cas,
        work=tmp_path / "work",
        secret=secret,
        runner_image="runner:1",
        poll_seconds=0.02,
        stop=stop,
        stage=staged,
        collect_image_digests=lambda _dir, _refs, **_kw: {},
    )
    shipped = tmp_path / "shipped"
    await cas.materialise_dir(done.output_digest, shipped)
    paths = [p.relative_to(shipped).as_posix() for p in shipped.rglob("*")]
    return manifest, done, paths


async def test_the_launcher_runs_and_only_its_job_folder_ships(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The package is laid out as written; it and its `.env` stay on the machine."""
    state = _docker(tmp_path, monkeypatch, folder="its-own-name", then="exit 0")
    manifest, done, paths = await _phase(tmp_path, args=["--preflight"])
    assert (done.status, done.harbor_exit_code) == (RunStatus.SUCCEEDED, 0)
    # The launcher's Harbor is not ours, so our commit would be a wrong one.
    assert done.harbor_commit is None
    assert (state / "package").read_text().split() == [
        "./start.sh",
        "./task/.env.example",
        "./task/environment/Dockerfile",
        "./task/task.toml",
    ]
    assert f"jobs/{manifest.job_id}/result.json" in paths
    assert not [p for p in paths if ".env" in p or "start.sh" in p]
    assert not [p for p in (tmp_path / "work").iterdir() if "operator" in p.name]
    argv = (state / "argv").read_text().splitlines()
    assert argv[-2:] == ["start.sh", "--preflight"]
    assert not [arg for arg in argv if "SECRET" in arg]


async def test_a_start_sh_stored_without_its_execute_bit_still_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An author who starts it as `bash start.sh` may have committed it as 0644."""
    _docker(tmp_path, monkeypatch, folder="any", then="[ -x start.sh ] || exit 126")
    _manifest, done, _paths = await _phase(tmp_path, args=[])
    assert (tmp_path / "view/team/launcher/start.sh").stat().st_mode & 0o777 == 0o644
    assert (done.status, done.harbor_exit_code) == (RunStatus.SUCCEEDED, 0)


async def test_the_picked_names_reach_the_launcher_in_a_private_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`.env` stands beside `start.sh`, readable by its owner alone; the login in it is
    in no Docker argument and in no shipped file."""
    state = _docker(tmp_path, monkeypatch, folder="any", then="exit 0")
    _manifest, done, paths = await _phase(
        tmp_path,
        args=[],
        env={
            "PROXY_KEY": {"credential": str(uuid4()), "part": "key"},
            "JUDGE": {"value": "claude-code"},
        },
        gateway_seats={"seat-1": {}},
        secret=SecretPayload(
            task_secrets={
                "PROXY_KEY": "made-up-login",
                "TEAM_SEAT_SEAT_1_URL": "https://inference.example",
                "TEAM_SEAT_SEAT_1_KEY": "made-up-gateway-key",
                "TEAM_SEAT_SEAT_1_AUTH": "bearer",
            }
        ),
    )
    assert done.status is RunStatus.SUCCEEDED
    assert (state / "dotenv").read_text().splitlines() == [
        "-rw-------",
        "PROXY_KEY=made-up-login",
        "JUDGE=claude-code",
        "TEAM_SEAT_SEAT_1_AUTH=bearer",
        "TEAM_SEAT_SEAT_1_KEY=made-up-gateway-key",
        "TEAM_SEAT_SEAT_1_URL=https://inference.example",
    ]
    assert "made-up-login" not in (state / "argv").read_text()
    assert not [p for p in paths if ".env" in p]
    shipped = [p for p in (tmp_path / "shipped").rglob("*") if p.is_file()]
    assert not [p for p in shipped if b"made-up-login" in p.read_bytes()]
    assert all(b"made-up-gateway-key" not in p.read_bytes() for p in shipped)


def test_an_env_the_version_already_holds_is_replaced_and_made_private(
    tmp_path: Path,
) -> None:
    """A version not made by an import can hold a readable `.env` of its author's."""
    held = tmp_path / ".env"
    held.write_text("OLD=author\n" * 9)
    held.chmod(0o644)
    _write_env(tmp_path, "PROXY_KEY=made-up-login\n")
    assert held.read_text() == "PROXY_KEY=made-up-login\n"
    assert held.stat().st_mode & 0o777 == 0o600


#: A roster as an author writes it: comments, odd spacing and one agent's own command.
ROSTER = """schema_version = "1.4"  # kept

[metadata.team]
name = "crew"

[[metadata.team.members]]
name = "lead"
cli = "claude"
model   = "claude-haiku-5-5"
command = "claude --model {model}"

[[metadata.team.members]]
name = "build"   # the second one
cli = "codex"
model = "gpt-6-terra"
reasoning = "high"
command = "codex --model {model}"
"""


@pytest.mark.parametrize(
    ("members", "edits"),
    [
        (None, {}),
        (
            {"build": {"model": "gpt-6-luna", "reasoning": "low"}},
            {'"gpt-6-terra"': '"gpt-6-luna"', '"high"': '"low"'},
        ),
        (
            {"build": {"cli": "claude", "reasoning": None, "command": None}},
            {
                'cli = "codex"': 'cli = "claude"',
                'reasoning = "high"\n': "",
                'command = "codex --model {model}"\n': "",
            },
        ),
    ],
)
async def test_a_picked_agent_changes_only_its_own_lines_of_the_runs_task_toml(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    members: dict[str, dict[str, str | None]] | None,
    edits: dict[str, str],
) -> None:
    """The launcher finds the picks in its roster, and with none the stored bytes."""
    seen = tmp_path / "seen.toml"
    _docker(tmp_path, monkeypatch, folder="any", then=f"cp task/task.toml {seen}")
    _manifest, done, _paths = await _phase(
        tmp_path, args=[], task_toml=ROSTER, members=members
    )
    assert done.status is RunStatus.SUCCEEDED
    expected = ROSTER
    for old, new in edits.items():
        assert expected.count(old) == 1
        expected = expected.replace(old, new)
    assert seen.read_bytes() == expected.encode()
    assert (tmp_path / "view/task.toml").read_text() == ROSTER


SCRIPT_ROSTER = """schema_version = "1.4"  # authored

[metadata.team]
name = "language-team"

[[metadata.team.members]]
name = "translate"
cli = "script"
model = "chosen"

[[metadata.team.members]]
name = "check"
cli = "script"
model = "native"

[[metadata.team.members]]
name = "review"
cli = "script"
model = "native"
"""

NATIVE_LIST = """[[pipeline.roles]]
role = "translator"
model = "native"
reasoning = "low"

[[pipeline.roles]]
role = "checker"
model = "native"

[[pipeline.roles]]
role = "reviewer"
model = "native"
"""

NATIVE_PATH = "team/launcher/inputs/roles.toml"
MIRROR_PATH = "team/launcher/task/environment/roles.toml"


def _native_list_inputs() -> dict[str, Any]:
    """An admitted model equal to the ordinary value, with an exact archive mirror."""
    return {
        "declaration": {
            "task_id": str(uuid4()),
            "inputs": [
                {
                    "path": NATIVE_PATH,
                    "mirrors": [MIRROR_PATH],
                    "rosters": [
                        {
                            "location": ["pipeline", "roles"],
                            "name_key": "role",
                            "members": {
                                "translate": {"name": "translator", "fields": ["model"]}
                            },
                        }
                    ],
                }
            ],
        },
        "members": {"translate": {"values": {"model": "chosen"}}},
    }


@pytest.mark.parametrize("picked", [True, False], ids=["explicit", "omitted"])
async def test_frozen_model_reaches_the_native_list_and_its_restored_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, picked: bool
) -> None:
    """The named script role changes even with the same ordinary model."""
    received = tmp_path / "received"
    received.mkdir()
    _docker(
        tmp_path,
        monkeypatch,
        folder="any",
        then=(
            f'cp -p inputs/roles.toml "{received}/native.toml" && '
            f'cp -p task/environment/roles.toml "{received}/mirror.toml" && '
            f'cp -p task/task.toml "{received}/task.toml"'
        ),
    )
    stamped = package_version(SCRIPT_ROSTER.encode(), []).decode()
    manifest, done, _paths = await _phase(
        tmp_path,
        args=[],
        task_toml=stamped,
        launcher_inputs=_native_list_inputs() if picked else None,
        launcher_files={NATIVE_PATH: NATIVE_LIST, MIRROR_PATH: NATIVE_LIST},
    )
    assert done.status is RunStatus.SUCCEEDED
    actual = received / "native.toml"
    expected = tomllib.loads(NATIVE_LIST)
    if picked:
        expected["pipeline"]["roles"][0]["model"] = "chosen"
    else:
        assert actual.read_bytes() == NATIVE_LIST.encode()
    assert tomllib.loads(actual.read_text()) == expected
    assert (received / "mirror.toml").read_bytes() == actual.read_bytes()
    assert (received / "task.toml").read_bytes() == SCRIPT_ROSTER.encode()
    for file in received.iterdir():
        assert file.stat().st_mode & 0o777 == 0o644
    bundle = bundle_path(
        tmp_path / "work" / "bundles", manifest.task_archive_digests[0]
    )
    for name in (NATIVE_PATH, MIRROR_PATH):
        assert (bundle / name).read_bytes() == NATIVE_LIST.encode()
    assert (bundle / "task.toml").read_bytes() == stamped.encode()


@pytest.mark.parametrize("replay", [False, True], ids=["first", "replay"])
async def test_native_map_replays_beside_legacy_member_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replay: bool
) -> None:
    """Replay the same native map edit alongside an ordinary patch."""
    task_id = str(uuid4())
    native = '{"seats":{"leader":{"model":"alpha","reasoning":"low"},'
    native += '"builder":{"model":"alpha","reasoning":"low"}}}'
    frozen: dict[str, Any] = {
        "declaration": {
            "task_id": task_id,
            "inputs": [
                {
                    "path": "team/launcher/crew.json",
                    "mirrors": [],
                    "rosters": [
                        {
                            "location": ["seats"],
                            "name_key": None,
                            "members": {
                                "lead": {
                                    "name": "leader",
                                    "fields": [
                                        "reasoning",
                                        "cli",
                                        "num_retries",
                                        "disable_tool_calls",
                                    ],
                                }
                            },
                        }
                    ],
                }
            ],
        },
        "members": {
            "lead": {
                "harness": "openhands",
                "values": {
                    "cli": "openhands",
                    "reasoning": None,
                    "num_retries": 0,
                    "disable_tool_calls": False,
                },
            }
        },
        "option_kinds": {
            "openhands": {"num_retries": "int", "disable_tool_calls": "bool"}
        },
    }
    expected = json.loads(native)
    expected["seats"]["leader"] = {
        "model": "alpha",
        "cli": "openhands",
        "num_retries": 0,
        "disable_tool_calls": False,
    }
    ordinary = ROSTER.replace('command = "codex --model {model}"\n', "")
    _docker(
        tmp_path,
        monkeypatch,
        folder="any",
        then="cp crew.json jobs/any/seen.json && cp task/task.toml jobs/any/task.toml",
    )
    manifest, done, _paths = await _phase(
        tmp_path,
        args=["--preflight"],
        task_toml=ROSTER,
        members={"build": {"command": None}},
        launcher_inputs=frozen,
        replay=replay,
        launcher_files={"team/launcher/crew.json": native},
    )
    assert done.status is RunStatus.SUCCEEDED
    received = tmp_path / "shipped" / "jobs" / str(manifest.job_id)
    assert json.loads((received / "seen.json").read_text()) == expected
    assert (received / "task.toml").read_bytes() == ordinary.encode()
    assert "launcher_inputs" not in manifest.harbor_job_config["start_sh"]
    saved = manifest.model_dump(mode="json")["launcher_inputs"]
    assert saved["members"]["lead"]["values"]["disable_tool_calls"] is False
    assert type(saved["members"]["lead"]["values"]["num_retries"]) is int
    assert saved == frozen | {
        "task_id": task_id,
        "declaration": frozen["declaration"]
        | {"archive_digest": manifest.task_archive_digests[0]},
    }


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("digest", "different task version or archive"),
        ("version", "different task version or archive"),
        ("mirror", "mirror differs"),
    ],
)
async def test_failed_frozen_inputs_are_cleaned_up_before_container_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, error: str
) -> None:
    """A mismatched manifest binding or mirror cannot leave a launch copy behind."""
    state = _docker(tmp_path, monkeypatch, folder="any", then="exit 0")
    inputs = _native_list_inputs()
    files = {NATIVE_PATH: NATIVE_LIST, MIRROR_PATH: NATIVE_LIST}
    if failure == "digest":
        inputs["declaration"]["archive_digest"] = "sha256:" + "f" * 64
    elif failure == "version":
        inputs["task_id"] = str(uuid4())
    else:
        files[MIRROR_PATH] += "\n"
    with pytest.raises(LauncherInputError, match=error):
        await _phase(
            tmp_path,
            args=[],
            task_toml=SCRIPT_ROSTER,
            launcher_inputs=inputs,
            launcher_files=files,
        )
    assert (state / "calls").read_text().splitlines() == ["ps", "ps"]
    assert not list((tmp_path / "work").glob(".operator-*"))


async def test_a_launch_without_arguments_starts_a_live_run_under_the_jobs_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default arguments name the folder, so the trial files under this job."""
    state = _docker(tmp_path, monkeypatch, folder="any", then="exit 3")
    manifest, done, _paths = await _phase(tmp_path, args=[])
    argv = (state / "argv").read_text().splitlines()
    assert argv[-4:] == ["start.sh", "--yes", "--job-name", str(manifest.job_id)]
    assert (done.status, done.harbor_exit_code) == (RunStatus.FAILED, 3)


@pytest.mark.parametrize(
    ("args", "literal_args", "expected"),
    [
        ([], False, ["--disable-verification"]),
        ([], True, []),
        (["--preflight"], False, ["--preflight"]),
    ],
)
async def test_a_launcher_whose_run_is_graded_apart_is_told_not_to_grade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    literal_args: bool,
    expected: list[str],
) -> None:
    """Default arguments get `--disable-verification`; literal ones (including `[]`)
    stay word for word."""
    state = _docker(tmp_path, monkeypatch, folder="any", then="exit 0")
    await _phase(
        tmp_path, args=args, literal_args=literal_args, verifier={"disable": True}
    )
    argv = (state / "argv").read_text().splitlines()
    after = argv[argv.index("start.sh") + 1 :]
    if expected:
        assert after[-1:] == expected
    else:
        assert after == []
    assert (after[:2] == ["--yes", "--job-name"]) is (not args and not literal_args)


@pytest.mark.parametrize(
    ("args", "literal_args", "expected"),
    [
        ([], True, []),
        (["--group", "one two", "", "λ"], False, ["--group", "one two", "", "λ"]),
    ],
    ids=["explicit-empty", "nonempty-special-tokens"],
)
async def test_literal_args_reach_the_staged_script_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    literal_args: bool,
    expected: list[str],
) -> None:
    """Running the real `/bin/sh -c` entrypoint passes exact argv and adopts results."""
    recorded = tmp_path / "recorded.txt"
    state = tmp_path / "state"
    state.mkdir()
    binary = tmp_path / "bin" / "docker"
    binary.parent.mkdir()
    save_cmd = (
        'import json, sys; open(sys.argv[1], "w").write(json.dumps(sys.argv[2:]))'
    )
    run_cmd = (
        "import json, subprocess, sys; "
        "cmd = json.load(open(sys.argv[1])); "
        'wd = cmd[cmd.index("--workdir") + 1]; '
        'i = cmd.index("-c"); '
        'strip = "tar -xf /opt/ge/hub-runtime.tar -C / '
        'opt/multi-agent-harness/bin/uv && "; '
        'entry = cmd[i + 1].replace(strip, ""); '
        'sys.exit(subprocess.call(["/bin/sh", "-c", entry, *cmd[i + 2:]], cwd=wd))'
    )
    binary.write_text(
        f"""#!/bin/sh
case "$1" in
create)
  python3 -c '{save_cmd}' {state}/cmd.json "$@"
  echo {CONTAINER}
  ;;
start)
  python3 -c '{run_cmd}' {state}/cmd.json
  ;;
esac
"""
    )
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary.parent}:{os.environ['PATH']}")
    view = tmp_path / "view"
    (view / "team/launcher").mkdir(parents=True)
    (view / "task.toml").write_text('schema_version = "1.4"\n')
    (view / "team/launcher/start.sh").write_text(
        f"""#!/bin/sh
python3 -c '{save_cmd}' {recorded} "$@"
mkdir -p jobs/plain-run/task__one
echo '{{"id": "plain"}}' > jobs/plain-run/result.json
"""
    )
    cas = LocalFileStorage(tmp_path / "cas")
    named = LocalNamedObjectStore(tmp_path / "named")
    digest = (await cas.put_dir_layered(view)).digest
    location = CasLocation(bucket="cas", project="p")
    manifest = PhaseManifest(
        job_id=uuid4(),
        phase=BatchPhase.AGENT,
        harbor_job_config={
            "tasks": [{"path": f"{TASK_PATH_SCHEME}{digest}"}],
            "agents": [{"name": "team-harness"}],
            "n_attempts": 1,
            "start_sh": {"args": args}
            | ({"literal_args": True} if literal_args else {}),
        },
        task_archive_digests=[digest],
        task_cas=location,
        tree_cas=location,
    )
    await named.write(
        manifest_object(manifest.job_id, BatchPhase.AGENT),
        manifest.model_dump_json().encode(),
    )
    done = await run_phase(
        job_id=manifest.job_id,
        phase=BatchPhase.AGENT,
        named=named,
        task_cas_for=lambda _: cas,
        work=tmp_path / "work",
        secret=None,
        runner_image="runner:1",
        poll_seconds=0.02,
        usage=Mock(stop=AsyncMock(return_value=PhaseUsage())),
        observe_registry=AsyncMock(return_value=ObservedLayerBytes({}, frozenset())),
        collect_image_digests=lambda _dir, _refs, **_kw: {},
    )
    assert (done.status, done.harbor_exit_code) == (RunStatus.SUCCEEDED, 0)
    usage = PhaseUsage.model_validate_json(
        await named.read(usage_object(manifest.job_id, BatchPhase.AGENT))
    )
    assert usage.cas_read_bytes
    assert usage.registry_pull_bytes is None
    assert usage.registry_pull_bytes_by_region is None
    import json

    assert json.loads(recorded.read_text()) == expected
    shipped = tmp_path / "shipped"
    await cas.materialise_dir(done.output_digest, shipped)
    assert (shipped / f"jobs/{manifest.job_id}/result.json").read_text().strip() == (
        '{"id": "plain"}'
    )


def test_literal_start_sh_args_distinguishes_legacy_empty_from_explicit_empty() -> None:
    """Legacy `args: []` uses defaults; `literal_args` and nonempty are literal."""
    assert literal_start_sh_args({}) is None
    assert literal_start_sh_args({"args": []}) is None
    assert literal_start_sh_args({"args": [], "literal_args": False}) is None
    assert literal_start_sh_args({"args": [], "literal_args": True}) == []
    assert literal_start_sh_args({"args": [""]}) == [""]
    assert literal_start_sh_args({"args": ["--group", "one two", "", "λ"]}) == [
        "--group",
        "one two",
        "",
        "λ",
    ]


async def test_stop_ends_the_launcher_and_ships_what_it_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopped launch is cancelled, its container removed and its folder kept."""
    stop = asyncio.Event()
    state = _docker(
        tmp_path, monkeypatch, folder="any", then=f"touch {tmp_path}/up; exec sleep 60"
    )

    async def press() -> None:
        """Press Stop once the launcher is up."""
        async with asyncio.timeout(5):
            while not (tmp_path / "up").exists():
                await asyncio.sleep(0.01)
        stop.set()

    pressed = asyncio.create_task(press())
    manifest, done, paths = await _phase(tmp_path, args=[], stop=stop)
    await pressed
    assert done.status is RunStatus.CANCELLED
    assert f"jobs/{manifest.job_id}/result.json" in paths
    # Looked for before the create and again after the launcher ended.
    assert (state / "calls").read_text().split() == ["ps", "create", "start", "ps"]


class _LiveStore(LocalNamedObjectStore):
    """Let the launcher go on once its first live step is published."""

    def __init__(self, root: Path, go: Path) -> None:
        """Keep the file the launcher waits for."""
        super().__init__(root)
        self._go = go

    async def write(self, name: str, data: bytes) -> None:
        """Store the object; a live batch lets the launcher finish."""
        await super().write(name, data)
        if "/batches/" in name:
            self._go.touch()


@pytest.mark.parametrize("own_name", [True, False])
async def test_the_live_steps_follow_the_folder_the_launcher_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own_name: bool
) -> None:
    """A step shows while the launcher runs, and its last one after it ended, whether
    the folder has the launcher's own name or the job's."""
    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 0)
    go, seen = tmp_path / "go", tmp_path / "seen"
    folder = "its-own-name" if own_name else f"$(tail -1 {tmp_path}/state/argv)"
    trial = f"jobs/{folder}/task__one"
    then = f"""\
mkdir "{trial}/agent"
  echo '{{"agent": {{"name": "antigravity-cli"}}}}' > "{trial}/config.json"
  echo first > "{trial}/agent/antigravity-cli.txt"
  n=0; while [ ! -e {go} ] && [ $n -lt 200 ]; do n=$((n+1)); sleep 0.01; done
  [ ! -e {go} ] || touch {seen}
  echo last >> "{trial}/agent/antigravity-cli.txt"
  exit 0"""
    _docker(tmp_path, monkeypatch, folder=folder, then=then)
    named = _LiveStore(tmp_path / "named", go)
    args = ["--preflight"] if own_name else []
    manifest, done, paths = await _phase(tmp_path, args=args, named=named)
    assert done.status is RunStatus.SUCCEEDED
    assert seen.exists()
    reader = LiveRelayReader(named, job_id=manifest.job_id, phase="agent")
    steps, _ = await reader.steps("task__one", after_sequence=0, after_step=0)
    assert "last" in str(steps[-1]["message"])
    assert f"jobs/{manifest.job_id}/task__one/config.json" in paths


@pytest.mark.parametrize(
    "login",
    ["made-up-ordinary-key", "made-up's-$old-`key`", 'made-up\'s-"old"-key\\'],
)
async def test_a_login_the_launcher_prints_is_masked_in_the_live_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: str
) -> None:
    """The machine masks a login both as its `.env` line escapes it and as a launcher
    that sources the file reads it, with nothing of either left over."""
    monkeypatch.setattr(vm, "_EVENT_BATCH_SECONDS", 0)
    trial = "jobs/its-own-name/task__one"
    then = f"""\
mkdir "{trial}/agent"
  echo '{{"agent": {{"name": "antigravity-cli"}}}}' > "{trial}/config.json"
  tail -n +2 {tmp_path}/state/dotenv > {tmp_path}/state/env
  . {tmp_path}/state/env
  {{ cat {tmp_path}/state/env; printf 'read %s.\\n' "$KEY"; }} \\
    > "{trial}/agent/antigravity-cli.txt"
  exit 0"""
    state = _docker(tmp_path, monkeypatch, folder="its-own-name", then=then)
    named = LocalNamedObjectStore(tmp_path / "named")
    manifest, done, _ = await _phase(
        tmp_path,
        args=[],
        named=named,
        env={"KEY": {"credential": str(uuid4()), "part": "key"}},
        secret=SecretPayload(task_secrets={"KEY": login}),
    )
    assert done.status is RunStatus.SUCCEEDED
    assert "made-up" in (state / "env").read_text()
    reader = LiveRelayReader(named, job_id=manifest.job_id, phase="agent")
    steps, _ = await reader.steps("task__one", after_sequence=0, after_step=0)
    # The reader may catch the file between the launcher's two writes, as two steps.
    line, read = "\n".join(str(step["message"]) for step in steps).splitlines()
    assert line.replace('"', "") == "KEY=[redacted:credential]"
    assert read == "read [redacted:credential]."
    for file in (tmp_path / "named").rglob("*"):
        assert file.is_dir() or b"made-up" not in file.read_bytes(), file.name


@pytest.mark.parametrize(
    ("launcher", "phase", "error"),
    [
        (False, BatchPhase.AGENT, ValueError),
        (True, BatchPhase.GRADER, PhaseSetupError),
    ],
)
async def test_nothing_starts_without_a_launcher_or_in_a_grading_phase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launcher: bool,
    phase: BatchPhase,
    error: type[Exception],
) -> None:
    """Neither falls back to running Harbor on the task."""
    state = _docker(tmp_path, monkeypatch, folder="any", then="exit 0")
    with pytest.raises(error, match=r"start\.sh"):
        await _phase(tmp_path, args=[], launcher=launcher, phase=phase)
    calls = (state / "calls").read_text().split() if (state / "calls").exists() else []
    assert not {"create", "start"} & set(calls)


async def test_the_key_and_the_named_machine_reach_the_one_batch_job(
    tmp_path: Path,
) -> None:
    """The VM learns of the launch from its manifest; no grader VM follows."""
    h = Harness(tmp_path)
    spec = h.spec(**{GRADED_IN_PLACE: True, "machine_type": "e2-custom-8-16384"})
    spec.harbor_job_config["start_sh"] = {"args": ["--x"]}
    await h.launch(spec)
    manifest = PhaseManifest.model_validate_json(
        await h.named.read(manifest_object(spec.job_id, BatchPhase.AGENT))
    )
    assert start_sh_args(manifest.harbor_job_config) == ["--x"]
    [request] = h.batch.requests
    assert request.machine_type == "e2-custom-8-16384"
    with pytest.raises(NamedObjectMissing):
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))


async def test_a_launch_our_grader_can_grade_gets_a_grader_that_starts_no_launcher(
    tmp_path: Path,
) -> None:
    """The first machine runs the launcher ungraded; the second only grades."""
    h = Harness(tmp_path)
    spec = h.spec()
    spec.harbor_job_config["start_sh"] = {"args": []}
    await h.launch(spec)
    agent, grader = [
        PhaseManifest.model_validate_json(
            await h.named.read(manifest_object(spec.job_id, phase))
        ).harbor_job_config
        for phase in (BatchPhase.AGENT, BatchPhase.GRADER)
    ]
    assert start_sh_args(agent) == []
    assert literal_start_sh_args(agent["start_sh"]) is None
    assert agent["verifier"]["disable"] is True
    assert not {"start_sh", "agents"} & grader.keys()
    assert "disable" not in grader["verifier"]
    assert [source["action"] for source in grader["source_jobs"]] == ["regrade"]


async def test_an_ordinary_harbor_job_without_start_sh_keeps_normal_two_phase_launch(
    tmp_path: Path,
) -> None:
    """Regression: normal Harbor jobs without `start_sh` launch unchanged."""
    h = Harness(tmp_path)
    spec = h.spec()
    await h.launch(spec)
    agent, grader = [
        PhaseManifest.model_validate_json(
            await h.named.read(manifest_object(spec.job_id, phase))
        ).harbor_job_config
        for phase in (BatchPhase.AGENT, BatchPhase.GRADER)
    ]
    assert start_sh_args(agent) is None
    assert "start_sh" not in agent
    assert agent["verifier"]["disable"] is True
    assert "start_sh" not in grader
    assert [source["action"] for source in grader["source_jobs"]] == ["regrade"]


def _judged(h: Harness, login: str, **kwargs: object) -> JobSpec:
    """A `start.sh` job whose picked judge has a login of this kind."""
    spec = h.spec(**kwargs)
    spec.harbor_job_config["start_sh"] = {"args": []}
    spec.task_secrets = {"TEAM_SEAT_A_KEY": "seat"}
    if login == "gateway key":
        spec.judge_gateway_runtime = GatewayRuntime(
            key="made-up-judge", base_url="https://gw.test"
        )
        return spec
    # A sign-in that is a file travels as one variable that holds its text.
    name = "CODEX_AUTH_JSON" if login == "file sign-in" else "OPENAI_API_KEY"
    spec.judge_credential = CredentialMaterial(
        env={name: "made-up-judge"}, source=CredentialSource.BYO_API_KEY
    )
    return spec


@pytest.mark.parametrize("judge, cancel", [(False, False), (True, False), (True, True)])
async def test_the_grader_cannot_read_the_launchers_gateway_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, judge: bool, cancel: bool
) -> None:
    """Move to the held grader secret even when there is no judge to isolate."""
    h = Harness(tmp_path)
    ensure = h.secrets.ensure_secret

    async def ensure_with_canonical_project(*args: Any, **kwargs: Any) -> str:
        """Secret Manager can return a project number for a project ID request."""
        version = await ensure(*args, **kwargs)
        if kwargs.get("existing_version") is not None:
            return version
        return version.replace("projects/proj/", "projects/123456789012/", 1)

    monkeypatch.setattr(h.secrets, "ensure_secret", ensure_with_canonical_project)
    spec = _judged(h, "key")
    if not judge:
        spec.judge_credential = None
    spec.harbor_job_config["start_sh"]["gateway_seats"] = {"a": {}}
    spec.task_secrets |= {
        "TEAM_SEAT_A_KEY": "made-up-launcher-key",
        "TEAM_SEAT_A_URL": "https://inference.example",
        "TEAM_SEAT_A_AUTH": "bearer",
        "HF_TOKEN": "made-up-task-key",
    }
    first, held = f"ge-job-{spec.job_id}", f"ge-job-{spec.job_id}-grader"
    agent_version = f"projects/proj/secrets/{first}/versions/1"
    handle = await h.launch(spec)
    assert h.secrets.accessors[held] is None
    assert b"made-up-launcher-key" not in h.secrets.payloads[held]
    assert b"made-up-task-key" in h.secrets.payloads[held]
    assert (b"made-up-judge" in h.secrets.payloads[held]) is judge
    assert b"made-up-judge" not in h.secrets.payloads[first]

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    write = h.runner._write_handle
    interrupted = False

    async def fail_once(typed: GcpBatchHandle) -> None:
        """Stop after retiring the agent secret, before the grader can launch."""
        nonlocal interrupted
        if typed.phase is BatchPhase.GRADER and not interrupted:
            interrupted = True
            raise RuntimeError("interrupted at grader handoff")
        await write(typed)

    monkeypatch.setattr(h.runner, "_write_handle", fail_once)
    with pytest.raises(RuntimeError, match="interrupted at grader handoff"):
        await h.runner.status(handle)
    assert len(h.batch.requests) == 1
    assert first not in h.secrets.versions
    assert h.secrets.accessors[held] == h.batch.requests[0].service_account
    with pytest.raises(SecretVersionMissing):
        await h.secrets.resolve_secret_version(agent_version)

    if cancel:
        assert (await h.runner.cancel(handle)).status is RunStatus.CANCELLED
        assert len(h.batch.requests) == 1
        assert h.secrets.payloads == {}
        return
    adds = h.secrets.version_adds
    handle = await h.runner.status(handle)
    assert h.secrets.version_adds == adds
    grader_version = h.batch.requests[1].plain_env["GE_BATCH_SECRET_VERSION"]
    assert grader_version == f"projects/proj/secrets/{held}/versions/1"
    assert b"made-up-launcher-key" not in await h.secrets.read_secret_version(
        grader_version
    )

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    assert (await h.runner.status(handle)).status is RunStatus.SUCCEEDED
    assert h.secrets.payloads == {}


@pytest.mark.parametrize("login", ["key", "file sign-in", "gateway key"])
async def test_the_judges_login_is_closed_to_the_launchers_machine_until_it_ended(
    tmp_path: Path, login: str
) -> None:
    """The script controls its machine, which reads whatever the runner account may."""
    h = Harness(tmp_path)
    spec = _judged(h, login)
    first, held = f"ge-job-{spec.job_id}", f"ge-job-{spec.job_id}-grader"
    runner = h.settings.runner_service_account

    handle = await h.launch(spec)
    [agent] = h.batch.requests
    assert agent.plain_env["GE_BATCH_SECRET_VERSION"].split("/")[3] == first
    opened = {name for name, who in h.secrets.accessors.items() if who == runner}
    assert opened == {first}
    assert b"made-up-judge" not in h.secrets.payloads[first]
    assert b"seat" in h.secrets.payloads[first]

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), RUNNING)
    handle = await h.runner.status(handle)
    assert h.secrets.accessors[held] is None

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    grader = h.batch.requests[1]
    grader_ver = grader.plain_env["GE_BATCH_SECRET_VERSION"]
    assert grader_ver.split("/")[3] == first
    assert not grader_ver.endswith("/versions/latest")
    # Held `-grader` is promoted onto `ge-job-<uuid>` and deleted; runner never reads.
    assert held not in h.secrets.payloads
    assert held in h.secrets.deleted
    assert h.secrets.accessors[held] is None
    assert h.secrets.accessors[first] == runner
    assert b"made-up-judge" in await h.secrets.read_secret_version(grader_ver)
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None
    assert typed.grader_secret_id is None
    assert typed.grader_secret_version == grader_ver

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.GRADER), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert h.secrets.payloads == {}


@pytest.mark.parametrize("gateway", [False, True])
async def test_a_run_that_stops_before_grading_leaves_no_judge_login(
    tmp_path: Path,
    gateway: bool,
) -> None:
    """A failed launcher ends the job, and the login nobody read goes with it."""
    h = Harness(tmp_path)
    spec = _judged(h, "key")
    if gateway:
        spec.harbor_job_config["start_sh"]["gateway_seats"] = {"a": {}}
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), FAILED)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert h.secrets.payloads == {}


async def test_the_sweep_removes_a_lost_jobs_judge_login(tmp_path: Path) -> None:
    """A job that ended here with its secrets left behind loses only exact names."""
    h = Harness(tmp_path)
    ended, live = _judged(h, "key"), _judged(h, "key")
    unknown = uuid4()
    await h.launch(ended)
    await h.launch(live)
    # Unrelated suffixes on a known inactive UUID and non-canonical UUIDs must stay.
    unrelated = [
        f"ge-job-{ended.job_id}-other",
        f"ge-job-{ended.job_id}-grader-extra",
        f"ge-job-{ended.job_id.hex}",
        f"ge-job-{unknown}-grader",
    ]
    for name in unrelated:
        h.secrets.payloads[name] = b"keep"
    report = await h.runner.reconcile(
        active_job_ids=[live.job_id], known_job_ids=[live.job_id, ended.job_id]
    )
    names = {f"ge-job-{ended.job_id}", f"ge-job-{ended.job_id}-grader"}
    assert set(report.deleted_secrets) == names
    assert set(h.secrets.payloads) == {
        f"ge-job-{live.job_id}",
        f"ge-job-{live.job_id}-grader",
        *unrelated,
    }


def _old_worker_reconcile(
    payloads: dict[str, bytes], *, active: set[str], known: set[str]
) -> list[str]:
    """Simulate an `origin/main` worker's secret sweep (`removeprefix('ge-job-')`)."""
    deleted = []
    for secret_id in list(payloads):
        if not secret_id.startswith("ge-job-"):
            continue
        job_id = secret_id.removeprefix("ge-job-")
        if job_id in active or job_id not in known:
            continue
        del payloads[secret_id]
        deleted.append(secret_id)
    return deleted


async def test_old_worker_rollback_cleanup_across_promotion_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify old-worker cleanup before promotion, during interrupted advance,
    and after durable GRADER transition."""
    # 1. Before promotion (during AGENT): `-grader` is strictly worker-only; an old
    #    worker deletes only `ge-job-<uuid>` and never gets runner access to `-grader`.
    h1 = Harness(tmp_path / "before")
    s1 = _judged(h1, "key")
    await h1.launch(s1)
    first1, held1 = f"ge-job-{s1.job_id}", f"ge-job-{s1.job_id}-grader"
    assert h1.secrets.accessors[held1] is None
    assert _old_worker_reconcile(
        h1.secrets.payloads, active=set(), known={str(s1.job_id)}
    ) == [first1]
    assert set(h1.secrets.payloads) == {held1}
    assert h1.secrets.accessors[held1] is None

    # 2. Interrupted after promoting v2 before deleting `-grader`: retry reuses v2
    #    without adding v3 and deletes `-grader`; runner never reads `-grader`.
    h2 = Harness(tmp_path / "interrupted_delete")
    s2 = _judged(h2, "key")
    handle2 = await h2.launch(s2)
    first2, held2 = f"ge-job-{s2.job_id}", f"ge-job-{s2.job_id}-grader"
    h2.batch.set_state(h2.job_name(s2.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h2.ship_done(s2.job_id, BatchPhase.AGENT)
    real_delete = h2.secrets.delete_secret
    failed_once = False

    async def fail_first_delete(secret_id: str) -> None:
        """Fail the first delete of `-grader` to simulate an interrupted advance."""
        nonlocal failed_once
        if secret_id == held2 and not failed_once:
            failed_once = True
            raise RuntimeError("interrupted before deleting held grader secret")
        await real_delete(secret_id)

    monkeypatch.setattr(h2.secrets, "delete_secret", fail_first_delete)
    with pytest.raises(RuntimeError, match="interrupted before deleting"):
        await h2.runner.status(handle2)
    assert b"made-up-judge" in h2.secrets.payloads[first2]
    assert h2.secrets.accessors[held2] is None
    adds_after_promote = h2.secrets.version_adds
    # Retry reuses v2 without adding v3, deletes `-grader`, places GRADER (never AGENT).
    handle2 = await h2.runner.status(handle2)
    assert h2.secrets.version_adds == adds_after_promote
    assert held2 not in h2.secrets.payloads
    assert len(h2.secrets.versions[first2]) == 2
    v1 = await h2.secrets.read_secret_version(
        f"projects/proj/secrets/{first2}/versions/1"
    )
    latest = await h2.secrets.read_secret_version(
        f"projects/proj/secrets/{first2}/versions/latest"
    )
    assert b"made-up-judge" not in v1
    assert b"made-up-judge" in latest
    assert [r.job_id for r in h2.batch.requests] == [
        batch_job_id(s2.job_id, BatchPhase.AGENT),
        batch_job_id(s2.job_id, BatchPhase.GRADER),
    ]

    # 3. Interrupted after deleting `-grader` before saving GRADER handle: retry
    #    finishes with concrete version and old worker leaves zero orphans.
    h3 = Harness(tmp_path / "interrupted_handle")
    s3 = _judged(h3, "key")
    handle3 = await h3.launch(s3)
    first3, held3 = f"ge-job-{s3.job_id}", f"ge-job-{s3.job_id}-grader"
    h3.batch.set_state(h3.job_name(s3.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h3.ship_done(s3.job_id, BatchPhase.AGENT)
    real_write = h3.runner._write_handle
    wrote_failed = False

    async def fail_grader_handle_write(typed: object) -> None:
        """Fail the first GRADER handle write after `-grader` was deleted."""
        nonlocal wrote_failed
        if getattr(typed, "phase", None) is BatchPhase.GRADER and not wrote_failed:
            wrote_failed = True
            raise RuntimeError("interrupted before writing grader handle")
        await real_write(typed)  # type: ignore[arg-type]

    monkeypatch.setattr(h3.runner, "_write_handle", fail_grader_handle_write)
    with pytest.raises(RuntimeError, match="interrupted before writing grader handle"):
        await h3.runner.status(handle3)
    assert held3 not in h3.secrets.payloads
    assert b"made-up-judge" in h3.secrets.payloads[first3]
    adds_before_retry3 = h3.secrets.version_adds
    handle3 = await h3.runner.status(handle3)
    assert h3.secrets.version_adds == adds_before_retry3
    assert [r.job_id for r in h3.batch.requests] == [
        batch_job_id(s3.job_id, BatchPhase.AGENT),
        batch_job_id(s3.job_id, BatchPhase.GRADER),
    ]
    # 4. Durable GRADER transition: old worker reads `ge-job-<uuid>/versions/latest`
    #    and cleans up `ge-job-<uuid>` leaving zero orphans.
    typed3 = await h3.runner.read_typed_handle(s3.job_id)
    assert typed3 is not None and typed3.grader_secret_id is None
    assert typed3.grader_secret_version is not None
    assert not typed3.grader_secret_version.endswith("/versions/latest")
    assert _old_worker_reconcile(
        h3.secrets.payloads, active=set(), known={str(s3.job_id)}
    ) == [first3]
    assert h3.secrets.payloads == {}


async def test_grader_pins_exact_promoted_version_across_alias_lag_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Grader requests carry the exact promoted version across durable retries and
    missing-held recovery even when `/versions/latest` lags behind promotion."""
    h = Harness(tmp_path / "lag")
    spec = _judged(h, "key")
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)
    selected = h.batch.requests[1].plain_env["GE_BATCH_SECRET_VERSION"]
    secret_key = selected.split("/")[3]
    assert not selected.endswith("/versions/latest")

    async def lagging_read(name: str) -> bytes:
        """Simulate transient alias lag where `/versions/latest` still reads v1."""
        return await h.secrets.read_secret_version(
            name.replace("/versions/latest", "/versions/1")
        )

    assert await lagging_read(selected) == h.secrets.versions[secret_key][-1]
    assert b"made-up-judge" in await lagging_read(selected)

    # Durable retry: a fresh runner reading the persisted GRADER handle re-places with
    # the exact same pinned version rather than `/versions/latest`.
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None and typed.grader_secret_version == selected
    assert await h.runner._secret_version(typed) == selected
    reloaded = typed.model_copy(
        update={
            "grader": typed.grader.model_copy(update={"job_name": None, "attempt": 1})  # type: ignore[union-attr]
        }
    )
    await h.runner._write_handle(reloaded)
    await h.runner.status(handle)
    assert h.batch.requests[2].plain_env["GE_BATCH_SECRET_VERSION"] == selected

    # Missing-held recovery under alias lag refuses unpromoted v1 instead of advancing.
    h2 = Harness(tmp_path / "lag_recovery")
    s2 = _judged(h2, "key")
    handle2 = await h2.launch(s2)
    held2 = f"ge-job-{s2.job_id}-grader"
    h2.batch.set_state(h2.job_name(s2.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h2.ship_done(s2.job_id, BatchPhase.AGENT)
    real_write = h2.runner._write_handle
    wrote_once = False

    async def fail_handle_once(item: object) -> None:
        """Abort right after deleting `-grader` before saving the GRADER handle."""
        nonlocal wrote_once
        if getattr(item, "phase", None) is BatchPhase.GRADER and not wrote_once:
            wrote_once = True
            raise RuntimeError("interrupted before handle write")
        await real_write(item)  # type: ignore[arg-type]

    monkeypatch.setattr(h2.runner, "_write_handle", fail_handle_once)
    with pytest.raises(RuntimeError, match="interrupted before handle write"):
        await h2.runner.status(handle2)
    assert held2 not in h2.secrets.payloads
    real_resolve = h2.secrets.resolve_secret_version

    async def stale_alias(name: str) -> tuple[str, bytes]:
        """Return v1 for `/versions/latest` to simulate stale alias during recovery."""
        return await real_resolve(name.replace("/versions/latest", "/versions/1"))

    monkeypatch.setattr(h2.secrets, "resolve_secret_version", stale_alias)
    with pytest.raises(SecretVersionMissing):
        await h2.runner.status(handle2)
    assert len(h2.batch.requests) == 1

    # Once the alias catches up, recovery pins the exact concrete version and advances.
    monkeypatch.setattr(h2.secrets, "resolve_secret_version", real_resolve)
    await h2.runner.status(handle2)
    recovered_ver = h2.batch.requests[1].plain_env["GE_BATCH_SECRET_VERSION"]
    assert not recovered_ver.endswith("/versions/latest")
    typed2 = await h2.runner.read_typed_handle(s2.job_id)
    assert typed2 is not None and typed2.grader_secret_version == recovered_ver


async def test_promotion_refuses_unrelated_payload_and_never_recreates_cancelled_secret(
    tmp_path: Path,
) -> None:
    """Promotion enforces exact expected-prior equality and refuses missing secrets."""
    # Unrelated payload in `ge-job-<uuid>` conflicts and leaves `-grader` intact.
    h1 = Harness(tmp_path / "conflict")
    s1 = _judged(h1, "key")
    handle1 = await h1.launch(s1)
    first1, held1 = f"ge-job-{s1.job_id}", f"ge-job-{s1.job_id}-grader"
    h1.secrets.payloads[first1] = b'{"unrelated":"payload"}'
    h1.batch.set_state(h1.job_name(s1.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h1.ship_done(s1.job_id, BatchPhase.AGENT)
    with pytest.raises(ValueError, match="conflict"):
        await h1.runner.status(handle1)
    assert h1.secrets.payloads[first1] == b'{"unrelated":"payload"}'
    assert held1 in h1.secrets.payloads

    # Missing `ge-job-<uuid>` after cancellation is never recreated.
    h2 = Harness(tmp_path / "cancelled")
    s2 = _judged(h2, "key")
    handle2 = await h2.launch(s2)
    first2 = f"ge-job-{s2.job_id}"
    await h2.secrets.delete_secret(first2)
    h2.batch.set_state(h2.job_name(s2.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h2.ship_done(s2.job_id, BatchPhase.AGENT)
    with pytest.raises(SecretVersionMissing):
        await h2.runner.status(handle2)
    assert first2 not in h2.secrets.payloads

    # Missing `-grader` while `ge-job-<uuid>` is still ungraded fails loudly.
    h3 = Harness(tmp_path / "unpromoted_missing")
    s3 = _judged(h3, "key")
    handle3 = await h3.launch(s3)
    held3 = f"ge-job-{s3.job_id}-grader"
    await h3.secrets.delete_secret(held3)
    h3.batch.set_state(h3.job_name(s3.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h3.ship_done(s3.job_id, BatchPhase.AGENT)
    with pytest.raises(SecretVersionMissing):
        await h3.runner.status(handle3)
    assert len(h3.batch.requests) == 1

    # Transport fault right after promote writes v2: retry reuses v2 cleanly.
    h4 = Harness(tmp_path / "retry_after_v2")
    s4 = _judged(h4, "key")
    handle4 = await h4.launch(s4)
    first4, held4 = f"ge-job-{s4.job_id}", f"ge-job-{s4.job_id}-grader"
    h4.batch.set_state(h4.job_name(s4.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h4.ship_done(s4.job_id, BatchPhase.AGENT)
    h4.secrets.fail_after_version = True
    with pytest.raises(OSError):
        await h4.runner.status(handle4)
    assert len(h4.secrets.versions[first4]) == 2
    assert held4 in h4.secrets.payloads
    adds_before_retry4 = h4.secrets.version_adds
    handle4 = await h4.runner.status(handle4)
    assert h4.secrets.version_adds == adds_before_retry4
    assert held4 not in h4.secrets.payloads
    assert len(h4.secrets.versions[first4]) == 2


def test_secret_payload_from_stored_round_trips_uncompressed_and_lzma() -> None:
    """`SecretPayload.from_stored` decodes plain JSON and lzma-packed team payloads
    deterministically so `_advance_to_grader` computes the exact `expected_prior`."""
    from ge_core.gcp_batch.manifest import COMPRESSED_PREFIX
    from ge_core.ports.runner import TeamRolePayload

    job_id = uuid4()
    plain_team = SecretPayload(
        team_roles=TeamRolePayload(
            schema_version=1,
            job_id=job_id,
            roster={"members": []},
            seats={},
        ),
        judge_credential=CredentialMaterial(
            env={"OPENAI_API_KEY": "k"}, source=CredentialSource.BYO_API_KEY
        ),
    )
    packed = plain_team.stored()
    assert packed.startswith(COMPRESSED_PREFIX)
    unpacked = SecretPayload.from_stored(packed)
    assert unpacked == plain_team
    ungraded_a = plain_team.model_copy(
        update={"judge_credential": None, "judge_gateway_runtime": None}
    ).stored()
    ungraded_b = unpacked.model_copy(
        update={"judge_credential": None, "judge_gateway_runtime": None}
    ).stored()
    assert ungraded_a == ungraded_b
    plain_json = SecretPayload(
        judge_credential=CredentialMaterial(
            env={"OPENAI_API_KEY": "k"}, source=CredentialSource.BYO_API_KEY
        ),
    )
    assert not plain_json.stored().startswith(COMPRESSED_PREFIX)
    assert SecretPayload.from_stored(plain_json.stored()) == plain_json


@pytest.mark.parametrize(
    "why",
    [
        "an ordinary run",
        "the script grades",
        "literal empty args",
        "nonempty args",
        "no judge login",
    ],
)
async def test_a_run_whose_agent_phase_needs_the_judge_keeps_one_secret(
    tmp_path: Path, why: str
) -> None:
    """A task's Compose service, literal-arg in-place launcher, or unjudged run keeps
    one secret without a distinct held grader secret."""
    h = Harness(tmp_path)
    in_place = {GRADED_IN_PLACE: True} if why == "the script grades" else {}
    spec = _judged(h, "key", **in_place)
    if why == "an ordinary run":
        del spec.harbor_job_config["start_sh"]
    elif why == "literal empty args":
        spec.harbor_job_config["start_sh"] = {"args": [], "literal_args": True}
        spec.harbor_job_config["start_sh"]["gateway_seats"] = {"a": {}}
    elif why == "nonempty args":
        spec.harbor_job_config["start_sh"] = {"args": ["--preflight"]}
    elif why == "no judge login":
        spec.judge_credential = None
        spec.judge_gateway_runtime = None
    await h.launch(spec)
    assert set(h.secrets.payloads) == {f"ge-job-{spec.job_id}"}
    if why == "no judge login":
        assert b"made-up-judge" not in h.secrets.payloads[f"ge-job-{spec.job_id}"]
        assert await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))
    else:
        assert b"made-up-judge" in h.secrets.payloads[f"ge-job-{spec.job_id}"]
    if why in ("literal empty args", "nonempty args"):
        with pytest.raises(NamedObjectMissing):
            await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))


@pytest.mark.parametrize("phase", [BatchPhase.AGENT, BatchPhase.GRADER])
def test_a_launchers_logins_never_reach_the_grader(phase: BatchPhase) -> None:
    """The grader's secret holds them too; it keeps the task's own names alone."""
    saved = {"HF_TOKEN": "hf", "TEAM_SEAT_A_KEY": "k", "JUDGE_ENV_OPENAI_API_KEY": "j"}
    manifest = PhaseManifest(
        job_id=uuid4(),
        phase=phase,
        harbor_job_config={},
        task_cas=CasLocation(bucket="cas", project="p"),
    )
    spec = _build_spec(manifest, {}, SecretPayload(task_secrets=saved))
    grades = phase is BatchPhase.GRADER
    assert spec.task_secrets == ({"HF_TOKEN": "hf"} if grades else saved)


def test_two_job_folders_are_left_as_they_are(tmp_path: Path) -> None:
    """Only a single folder is the job's; a guess would file one run as another."""
    job_id = uuid4()
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    adopt_job_folder(tmp_path, job_id)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["one", "two"]
    assert launched_folder(tmp_path, job_id) == tmp_path / str(job_id)


def test_the_jobs_own_folder_wins_over_another(tmp_path: Path) -> None:
    """A launcher that keeps something beside the job's folder is still followed."""
    job_id = uuid4()
    for name in ("one", str(job_id)):
        (tmp_path / name).mkdir()
    assert launched_folder(tmp_path, job_id) == tmp_path / str(job_id)
