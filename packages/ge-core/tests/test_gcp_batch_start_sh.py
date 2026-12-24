"""A Batch phase that starts a team package's own `start.sh`, with a fake `docker`."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.gcp_batch.manifest import (
    GRADED_IN_PLACE,
    TASK_PATH_SCHEME,
    BatchPhase,
    CasLocation,
    PhaseDone,
    PhaseManifest,
    manifest_object,
)
from ge_core.gcp_batch.objects import LocalNamedObjectStore, NamedObjectMissing
from ge_core.gcp_batch.runner import PhaseSetupError, run_phase
from ge_core.gcp_batch.start_sh import adopt_job_folder, start_sh_args
from ge_core.gcp_batch.testing import Harness
from ge_core.ports.runner import RunStatus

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
    launcher: bool = True,
    phase: BatchPhase = BatchPhase.AGENT,
    stop: asyncio.Event | None = None,
) -> tuple[PhaseManifest, PhaseDone, list[str]]:
    """Run one stored package's phase; its manifest, result and shipped paths."""
    view = tmp_path / "view"
    files = {
        "task.toml": 'schema_version = "1.4"\n',
        # An unapproved build, which an ordinary phase refuses to stage.
        "environment/Dockerfile": "FROM registry.example/unapproved:1\n",
    }
    if launcher:
        files |= {
            "team/launcher/start.sh": "#!/bin/sh\n",
            "team/launcher/task/.env.example": "SECRET=\n",
        }
    for name, text in files.items():
        (view / name).parent.mkdir(parents=True, exist_ok=True)
        (view / name).write_text(text)
    cas = LocalFileStorage(tmp_path / "cas")
    named = LocalNamedObjectStore(tmp_path / "named")
    digest = (await cas.put_dir_layered(view)).digest
    location = CasLocation(bucket="cas", project="p")
    manifest = PhaseManifest(
        job_id=uuid4(),
        phase=phase,
        harbor_job_config={
            "tasks": [{"path": f"{TASK_PATH_SCHEME}{digest}"}],
            "agents": [{"name": "team-harness"}],
            "n_attempts": 1,
            "start_sh": {"args": args},
        },
        task_archive_digests=[digest],
        task_cas=location,
        tree_cas=location,
        images={"unapproved:1": "registry.example/unapproved@sha256:" + "b" * 64},
    )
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
        secret=None,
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


async def test_a_launch_without_arguments_starts_a_live_run_under_the_jobs_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default arguments name the folder, so the trial files under this job."""
    state = _docker(tmp_path, monkeypatch, folder="any", then="exit 3")
    manifest, done, _paths = await _phase(tmp_path, args=[])
    argv = (state / "argv").read_text().splitlines()
    assert argv[-4:] == ["start.sh", "--yes", "--job-name", str(manifest.job_id)]
    assert (done.status, done.harbor_exit_code) == (RunStatus.FAILED, 3)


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


def test_two_job_folders_are_left_as_they_are(tmp_path: Path) -> None:
    """Only a single folder is the job's; a guess would file one run as another."""
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    adopt_job_folder(tmp_path, uuid4())
    assert sorted(p.name for p in tmp_path.iterdir()) == ["one", "two"]
