"""137.5: a trial's traces are listed and served, bounded and scrubbed.

Three axes, because each one has already failed somewhere in this repo:

1. **What is listed** -- only files Harbor actually wrote, whatever the grading
   outcome. An ungraded trial with no `verifier/reward-details.json` still has
   an agent transcript, and the principal's requirement is exactly that case:
   "even if it doesnt grade it should show the trajectory if it completed".
2. **Who may read** -- own always, public-task always, nothing private at
   any status (rulings 7 and 13-14). The negative direction is
   tested too: a stranger reading a *running* run on a private task is the
   case the widening must not swallow.
3. **What comes back** -- every byte through `ge_cli_core.scrubber.scrub`, a name
   outside the closed catalog refused before it reaches the filesystem, and a
   symlinked trace refused rather than followed.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tarfile
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Job, JobSubmission, Task, Trial
from ge_api.services.trial_artifacts import (
    MAX_ARTIFACT_BYTES,
    ResolvedTrialArtifacts,
    download_filename,
    read_retained_reward_details,
)
from ge_core.models.market import CredentialSource
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.runner import RunStatus

RUNNER = "dev-contributor"
STRANGER = "dev-reviewer"
ADMIN = "dev-admin"

AGENT = "antigravity-cli"
#: A real OpenAI-shaped key. The scrubber must mask this before publication --
#: an agent echoing its own environment into its transcript is the leak the
#: raw-tail floor would otherwise widen.
LEAKED = "sk-proj-" + "A1b2C3d4E5f6G7h8" * 4


def _private(path: Path) -> Path:
    """Make a synthetic artifact satisfy the production reader's file contract."""
    path.chmod(0o600)
    return path


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _task(
    session: AsyncSession, *, name: str, visibility: TaskVisibility
) -> Task:
    task = Task(
        org="acme",
        name=name,
        version=1,
        digest=_digest(name),
        contributor_id=RUNNER,
        title=name.title(),
        domain="office",
        difficulty="medium",
        state=ReviewState.DRAFT,
        provenance=(
            TaskProvenance.BENCHMARK_REFERENCE
            if visibility is TaskVisibility.BENCHMARK
            else TaskProvenance.CONTRIBUTED
        ),
    )
    task.visibility = visibility
    session.add(task)
    await session.flush()
    return task


def _write_trial_tree(root: Path, job_id: UUID, trial_name: str) -> Path:
    """The layout `ge_core.adapters.local_runner` actually produces on disk."""
    job_dir = root / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    trial_dir = output_dir / trial_name
    (trial_dir / "agent").mkdir(parents=True)
    (trial_dir / "verifier").mkdir(parents=True)
    harbor_log = job_dir / "harbor.log"
    harbor_log.write_text("harbor: launching trial\n")
    _private(harbor_log)
    transcript = trial_dir / "agent" / f"{AGENT}.txt"
    transcript.write_text(
        f"thinking about the task\nexport OPENAI_API_KEY={LEAKED}\ndone\n"
    )
    _private(transcript)
    trajectory = trial_dir / "agent" / "trajectory.json"
    trajectory.write_text(
        '{"schema_version":"ATIF-v1.7","agent":{"name":"antigravity-cli"},"steps":[]}'
    )
    _private(trajectory)
    return output_dir


def _write_output_archive(
    trial_dir: Path,
    *,
    nested: bool = False,
    binary: bool | bytes = False,
    payload: bytes | None = None,
) -> bytes:
    if payload is None:
        payload = f"# Answer\n\nThe retained result.\n\nkey={LEAKED}\n".encode()
    archive = trial_dir / "artifacts" / "tmp" / "apex_final.tar.gz"
    archive.parent.mkdir(parents=True)
    with tarfile.open(archive, "w:gz") as bundle:
        member = tarfile.TarInfo("app/answer.md")
        member.size = len(payload)
        bundle.addfile(member, io.BytesIO(payload))
        if nested:
            nested_payload = b"not opened"
            nested_member = tarfile.TarInfo("app/bundle.zip")
            nested_member.size = len(nested_payload)
            bundle.addfile(nested_member, io.BytesIO(nested_payload))
        if binary:
            binary_payload = b"\x00\xffsecret=" + LEAKED.encode() + b"\x01"
            if isinstance(binary, bytes):
                binary_payload = binary
            binary_member = tarfile.TarInfo("app/result.bin")
            binary_member.size = len(binary_payload)
            bundle.addfile(binary_member, io.BytesIO(binary_payload))
    manifest = trial_dir / "artifacts" / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "source": "/tmp/apex_final.tar.gz",
                    "destination": "artifacts/tmp/apex_final.tar.gz",
                    "type": "file",
                    "status": "ok",
                    "service": None,
                }
            ]
        )
    )
    _private(manifest)
    _private(archive)
    return payload


async def _run(
    session: AsyncSession,
    tmp_path: Path,
    *,
    task: Task | None,
    submitted_by: str = RUNNER,
    status: RunStatus = RunStatus.SUCCEEDED,
    trial_name: str = "widget__abc1234",
) -> Trial:
    job_id = uuid4()
    output_dir = _write_trial_tree(tmp_path, job_id, trial_name)
    session.add(
        JobSubmission(
            job_id=job_id,
            task_id=task.task_id if task is not None else None,
            env=[],
            credentials=[],
            submitted_by=submitted_by,
            status=status,
            environment="docker",
            harbor_job_config={},
            output_dir=str(output_dir),
            external_ref="4242",
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name=trial_name,
        trial_uri=f"file://{output_dir}/{trial_name}",
        task_id=task.task_id if task is not None else None,
        task_name=f"acme/{task.name}" if task is not None else "acme/unindexed",
        task_digest=task.digest if task is not None else None,
        agent_name=AGENT,
        model_name="gemini-3.7-flash-medium",
        model_provider="antigravity",
        cost_usd=None,
        submitted_by=submitted_by,
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    return trial


def test_safe_cut_covers_every_multiline_scrub_shape() -> None:
    """Streamed downloads cut only where no scrub pattern can straddle; this
    pins that exactly the shapes _safe_cut guards can cross a newline."""
    import re

    from ge_cli_core.scrubber import _KEY_POLICY

    newline_capable = {
        shape["name"]
        for shape in _KEY_POLICY["shapes"]
        if re.search(r"\\s|\\S|\\n|\[\^", shape["pattern"])
        or "(?s)" in shape["pattern"]
    }
    assert newline_capable == {"bearer", "private-key"}, (
        "a new multi-line scrub shape must teach trial_artifacts._safe_cut its "
        "straddle rule before streamed downloads may cut inside it"
    )


def test_output_member_name_cannot_inject_a_download_header() -> None:
    trial_id = uuid4()

    filename = download_filename(trial_id, 'app/"answer"\r\nX-Evil: yes.md')

    assert filename == f"{trial_id}-app-answer-X-Evil-yes.md"


@pytest.mark.parametrize(
    "failure", ["malformed", "missing", "symlink", "duplicate", "oversized"]
)
def test_retained_details_refuse_incomplete_step_collections(
    tmp_path: Path, failure: str
):
    root_detail = {
        "mean_score": {"score": 0, "criteria": [], "note": "judge not invoked"}
    }
    verifier = tmp_path / "verifier"
    verifier.mkdir()
    if failure == "duplicate":
        root_detail = {"step-1/mean_score": root_detail["mean_score"]}
    (verifier / "reward-details.json").write_text(json.dumps(root_detail))
    step = tmp_path / "steps" / "step-1" / "verifier"
    step.mkdir(parents=True)
    detail_file = step / "reward-details.json"
    document = json.dumps({"mean_score": {"score": 1, "criteria": []}})
    if failure == "symlink":
        target = tmp_path / "other-details.json"
        target.write_text(document)
        detail_file.symlink_to(target)
    elif failure != "missing":
        detail_file.write_text(
            "{"
            if failure == "malformed"
            else " " * MAX_ARTIFACT_BYTES + document
            if failure == "oversized"
            else document
        )
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, AGENT)
    assert read_retained_reward_details(resolved) is None


def test_retained_details_namespace_root_and_step_grades(tmp_path: Path):
    detail = {"mean_score": {"score": 0, "criteria": [], "note": "judge not invoked"}}
    for directory in [
        tmp_path / "verifier",
        tmp_path / "steps" / "step-1" / "verifier",
    ]:
        directory.mkdir(parents=True)
        (directory / "reward-details.json").write_text(json.dumps(detail))
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, AGENT)
    assert read_retained_reward_details(resolved) == {
        "mean_score": detail["mean_score"],
        "step-1/mean_score": detail["mean_score"],
    }


def test_retained_details_refuse_mutation_during_attestation(tmp_path: Path):
    verifier = tmp_path / "verifier"
    verifier.mkdir()
    path = verifier / "reward-details.json"
    path.write_text('{"score":{"score":0,"criteria":[],"note":"judge not invoked"}}')
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, AGENT)

    def validate():
        path.write_text(
            '{"score":{"score":1,"criteria":[],"note":"judge did run now"}}'
        )
        return True

    assert read_retained_reward_details(resolved, validate=validate) is None


def test_retained_details_refuse_a_rewrite_their_stat_identity_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """STA-742: within one Linux timer tick a same-size rewrite keeps every stat
    field, so each file's first stat is served again here."""
    verifier = tmp_path / "verifier"
    verifier.mkdir()
    path = verifier / "reward-details.json"
    path.write_text('{"score":{"score":0,"criteria":[],"note":"judge not invoked"}}')
    resolved = ResolvedTrialArtifacts(uuid4(), tmp_path, tmp_path, AGENT)
    real_fstat = os.fstat
    first: dict[tuple[int, int], os.stat_result] = {}

    def frozen_fstat(descriptor: int) -> os.stat_result:
        """The first stat this test saw for the descriptor's file."""
        info = real_fstat(descriptor)
        return first.setdefault((info.st_dev, info.st_ino), info)

    def validate():
        path.write_text(
            '{"score":{"score":1,"criteria":[],"note":"judge did run now"}}'
        )
        return True

    monkeypatch.setattr(os, "fstat", frozen_fstat)
    assert read_retained_reward_details(resolved, validate=validate) is None


def _write_run_folder(trial: Trial) -> Path:
    """451: the rest of a Harbor job folder, as job 55380b97's grader tree held it."""
    trial_dir = Path(str(trial.trial_uri).removeprefix("file://"))
    harbor_job = trial_dir.parent
    files = {
        harbor_job / "result.json": '{"n_total_trials": 1}',
        harbor_job / "config.json": f'{{"env": "OPENAI_API_KEY={LEAKED}"}}',
        trial_dir / "result.json": '{"trial_name": "widget__abc1234"}',
        trial_dir / "verifier" / "grade_details.json": '{"verifier_results": []}',
        trial_dir / "verifier" / "test-stdout.txt": "[grade] running\n",
        trial_dir / "agent" / "sessions" / "one.jsonl": '{"type":"user"}\n',
        # Above Harbor's folder, beside a sibling trial, or hidden: never offered.
        harbor_job.parent.parent / "handle.json": '{"uid": "ge-1"}',
        harbor_job.parent.parent / "evidence" / ".harbor-state-1" / "hmac.key": "k",
        harbor_job / "other__zzz9999" / "result.json": '{"trial_name": "other"}',
        trial_dir / ".hidden": "nope",
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        _private(path)
    return trial_dir


def test_one_file_is_found_without_walking_the_folder(tmp_path, monkeypatch) -> None:
    """ce-code-review #4: a read resolves its path; only the listing walks."""
    from ge_api.services import trial_artifacts
    from ge_api.services.trial_artifacts import ResolvedTrialArtifacts, read_run_file

    trial_dir = tmp_path / "jobs" / "j1" / "widget__abc1234"
    (trial_dir / "verifier").mkdir(parents=True)
    (trial_dir / "verifier" / "reward.json").write_text('{"reward": 1.0}')
    _private(trial_dir / "verifier" / "reward.json")
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=trial_dir, job_dir=tmp_path, agent_name=AGENT
    )

    def no_walk(*args, **kwargs):
        raise AssertionError("a single read walked the folder")

    monkeypatch.setattr(trial_artifacts.os, "walk", no_walk)

    content = read_run_file(resolved, "widget__abc1234/verifier/reward.json")

    assert content is not None and content.text == '{"reward": 1.0}'
    for outside in ("../x", "widget__abc1234/../../x", "other/reward.json", "/abs"):
        assert read_run_file(resolved, outside) is None


def _resolved_folder(tmp_path: Path, files: dict[str, str]):
    from ge_api.services.trial_artifacts import ResolvedTrialArtifacts

    trial_dir = tmp_path / "jobs" / "j1" / "widget__abc1234"
    for name, text in files.items():
        path = trial_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        _private(path)
    return ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=trial_dir, job_dir=tmp_path, agent_name=AGENT
    )


def test_files_below_the_depth_limit_mark_the_listing_cut(
    tmp_path, monkeypatch
) -> None:
    """PR 445 round 2, N1: a pruned directory is a cut, not a complete listing."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "_MAX_RUN_DEPTH", 1)
    resolved = _resolved_folder(tmp_path, {"a/keep.txt": "k", "a/b/deep.txt": "d"})

    listing = trial_artifacts.list_run_files(resolved)

    assert [row.path for row in listing.files] == ["widget__abc1234/a/keep.txt"]
    assert listing.truncated is True


def test_enumeration_stops_at_the_cap_instead_of_reading_every_name(
    tmp_path, monkeypatch
) -> None:
    """PR 445 round 2, N2/N5: one huge directory must not be read to the end."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "MAX_RUN_FILES", 3)
    resolved = _resolved_folder(tmp_path, {f"out/f{i:03}.txt": "x" for i in range(50)})
    seen = 0
    real_scandir = os.scandir

    def counting_scandir(path):
        class Counted:
            def __enter__(self):
                self.inner = real_scandir(path)
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def __iter__(self):
                nonlocal seen
                for item in self.inner:
                    seen += 1
                    yield item

        return Counted()

    monkeypatch.setattr(trial_artifacts.os, "scandir", counting_scandir)

    listing = trial_artifacts.list_run_files(resolved)

    assert len(listing.files) == 3 and listing.truncated is True
    assert seen < 20


@pytest.mark.parametrize("name", ["pay\\..\\..\\out.txt", "bell\x07.txt", "nl\n.txt"])
def test_a_name_unsafe_on_another_platform_is_never_listed_or_packed(
    tmp_path, name: str
) -> None:
    """PR 445 round 2, N6: a backslash is a separator to a Windows extractor."""
    from ge_api.services.trial_artifacts import list_run_files, read_run_file

    resolved = _resolved_folder(tmp_path, {name: "x", "ok.txt": "fine"})

    assert [row.path for row in list_run_files(resolved).files] == [
        "widget__abc1234/ok.txt"
    ]
    assert read_run_file(resolved, f"widget__abc1234/{name}") is None


def test_a_credential_shaped_name_is_never_listed(tmp_path) -> None:
    """PR 445 round 3: a path is served verbatim, so it must survive the scrubber."""
    from ge_api.services.trial_artifacts import list_run_files, read_run_file

    resolved = _resolved_folder(tmp_path, {f"{LEAKED}.txt": "x", "ok.txt": "fine"})

    listing = list_run_files(resolved)

    assert [row.path for row in listing.files] == ["widget__abc1234/ok.txt"]
    assert read_run_file(resolved, f"widget__abc1234/{LEAKED}.txt") is None


def test_compressed_bytes_under_an_innocent_suffix_are_not_served(tmp_path) -> None:
    """PR 445 round 3: the container is known by its magic bytes, not its name."""
    import gzip

    from ge_api.services.trial_artifacts import list_run_files, open_run_file_download

    resolved = _resolved_folder(tmp_path, {"ok.txt": "fine"})
    hidden = resolved.trial_dir / "notes.dat"
    hidden.write_bytes(gzip.compress(f"key={LEAKED}".encode()))
    _private(hidden)

    rows = {row.path: row for row in list_run_files(resolved).files}

    assert rows["widget__abc1234/notes.dat"].downloadable is False
    assert open_run_file_download(resolved, "widget__abc1234/notes.dat") is None
    assert rows["widget__abc1234/ok.txt"].downloadable is True


def test_an_unreadable_subtree_marks_the_listing_cut(tmp_path) -> None:
    """PR 445 round 4, C2: a directory the API cannot read is a gap, not absence."""
    from ge_api.services.trial_artifacts import list_run_files

    resolved = _resolved_folder(tmp_path, {"ok.txt": "fine", "locked/in.txt": "x"})
    locked = resolved.trial_dir / "locked"
    locked.chmod(0o000)
    try:
        listing = list_run_files(resolved)
    finally:
        locked.chmod(0o700)

    assert [row.path for row in listing.files] == ["widget__abc1234/ok.txt"]
    assert listing.truncated is True


def test_directories_count_against_the_scan_so_empty_ones_cannot_stall_it(
    tmp_path, monkeypatch
) -> None:
    """PR 445 round 4, C7."""
    from ge_api.services import trial_artifacts

    monkeypatch.setattr(trial_artifacts, "MAX_RUN_FILES", 2)
    resolved = _resolved_folder(tmp_path, {"ok.txt": "fine"})
    for index in range(40):
        (resolved.trial_dir / f"empty{index:02}").mkdir()
    scanned: list[str] = []
    real_scandir = os.scandir

    def recording_scandir(path):
        scanned.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(trial_artifacts.os, "scandir", recording_scandir)

    listing = trial_artifacts.list_run_files(resolved)

    assert listing.truncated is True
    assert len(scanned) < 15


class _Surrogate:
    """`os.scandir`'s answer for a name the filesystem encoding cannot decode.

    APFS refuses to create one, so the entry is injected; ext4 does not refuse.
    """

    name = "latin\udcff.txt"

    def is_file(self, follow_symlinks: bool = True) -> bool:
        return True

    def is_dir(self, follow_symlinks: bool = True) -> bool:
        return False

    def stat(self, follow_symlinks: bool = True):
        return os.stat(__file__)


def test_a_name_that_is_not_utf8_is_cut_from_the_walk_never_serialized(
    tmp_path, monkeypatch
) -> None:
    """PR 445 late finding: a surrogate name would fail the response encoding."""
    from ge_api.services import trial_artifacts

    resolved = _resolved_folder(tmp_path, {"ok.txt": "fine"})
    real_scandir = os.scandir

    class _WithSurrogate:
        def __init__(self, path) -> None:
            self.path = path

        def __enter__(self):
            self.inner = real_scandir(self.path)
            return self

        def __exit__(self, *exc) -> None:
            self.inner.close()

        def __iter__(self):
            yield from self.inner
            yield _Surrogate()

    monkeypatch.setattr(trial_artifacts.os, "scandir", _WithSurrogate)

    listing = trial_artifacts.list_run_files(resolved)

    assert [row.path for row in listing.files] == ["widget__abc1234/ok.txt"]
    assert listing.truncated is True
    assert json.dumps(listing.model_dump(mode="json"))


def test_a_manifest_name_that_is_not_utf8_is_cut_from_the_listing() -> None:
    """PR 445 late finding, the manifest half: a lone escape decodes to a
    surrogate that `json.dumps` cannot encode."""
    from pathlib import PurePosixPath
    from uuid import uuid4

    from ge_api.services.run_outputs import StoredTree
    from ge_api.services.trial_artifacts import (
        ResolvedTrialArtifacts,
        _manifest_run_rows,
    )
    from ge_core.layer_manifest import LayerEntry

    entries = (
        LayerEntry(path="jobs/j1/widget/ok.txt", digest=_digest("ok"), size=3),
        LayerEntry(path="jobs/j1/widget/la\udcfft.txt", digest=_digest("bad"), size=3),
    )
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=PurePosixPath("jobs/j1/widget"),
        job_dir=PurePosixPath("."),
        agent_name="agent",
        tree=StoredTree(None, {entry.path: entry for entry in entries}),  # type: ignore[arg-type]
    )

    rows, cuts = _manifest_run_rows(resolved)

    assert [row.path for row in rows] == ["widget/ok.txt"]
    assert cuts == ["widget/la\udcfft.txt"]


def test_fixture_files_are_not_group_writable_whatever_the_host_umask(
    tmp_path: Path,
) -> None:
    """The safety checks refuse group-writable artifacts, so fixtures must not be.

    Red only on a 002-umask host by design: the bug is that host umask leaking in, and a
    child pytest forcing 002 is the pattern #638 drops for timing out the gate.
    """
    path = tmp_path / "reward-details.json"
    path.write_text("{}")

    assert stat.S_IMODE(path.stat().st_mode) & 0o022 == 0


async def test_stored_step_report_is_catalogued_and_normalized(tmp_path):
    """A shipped manifest exposes step reports with their own rubric companions."""
    import asyncio
    from pathlib import PurePosixPath

    from ge_api.services.retained_grading import normalize_retained_grading
    from ge_api.services.run_outputs import StoredTree
    from ge_api.services.trial_artifacts import list_artifacts
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest

    root = tmp_path / "shipped"
    path = root / "trial/steps/research/verifier/grade_details.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "verifier_results": [
                    {"verifier_id": "city", "score": 1, "status": "ok"}
                ],
                "scoring_results": {"final_score": 1},
            }
        )
    )
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(root)
    entries = decode_layer_manifest(await read_layer_manifest(storage, stored.digest))
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=PurePosixPath("trial"),
        job_dir=PurePosixPath("."),
        agent_name="agent",
        tree=StoredTree(storage, {entry.path: entry for entry in entries}),
    )
    artifacts = await asyncio.to_thread(list_artifacts, resolved)
    names = [item.name for item in artifacts if item.kind == "reward-details"]
    assert names == ["steps/research/verifier/grade_details.json"]
    result = await asyncio.to_thread(
        normalize_retained_grading,
        resolved,
        names,
        {
            "steps/research/tests/grading_config.json": {
                "verifiers": [
                    {
                        "verifier_id": "city",
                        "verifier_values": {"criteria": "Step wording"},
                    }
                ],
            },
        },
    )
    assert (
        result.details["research/reward"]["criteria"][0]["description"]
        == "Step wording"
    )
    await resolved.aclose()


def test_truncated_grading_report_is_incomplete(tmp_path):
    """A bounded partial read must never masquerade as absent reasoning."""
    from ge_api.services.retained_grading import normalize_retained_grading
    from ge_core.harbor.verifier_details import MAX_DETAILS_BYTES

    path = tmp_path / "verifier/reward-details.json"
    path.parent.mkdir()
    path.write_bytes(b" " * (MAX_DETAILS_BYTES + 1))
    _private(path)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=tmp_path,
        job_dir=tmp_path,
        agent_name="agent",
    )
    result = normalize_retained_grading(resolved, ["verifier/reward-details.json"], {})
    assert result.status == "incomplete"
    assert result.details is None
    assert result.errors


@pytest.mark.parametrize("stored", [False, True], ids=["local", "stored"])
@pytest.mark.parametrize("oversized", [False, True], ids=["within-limit", "over-limit"])
async def test_retained_grading_uses_detail_size_bound(tmp_path, stored, oversized):
    """Local and shipped reports use the ingest limit and still scrub explanations."""
    import asyncio
    from pathlib import PurePosixPath

    from ge_api.services.retained_grading import normalize_retained_grading
    from ge_api.services.run_outputs import StoredTree
    from ge_api.services.trial_artifacts import list_artifacts, read_artifact
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.harbor.verifier_details import MAX_DETAILS_BYTES
    from ge_core.layer_manifest import decode_layer_manifest, read_layer_manifest

    root = tmp_path / "source"
    path = root / "trial/verifier/grade_details.json"
    path.parent.mkdir(parents=True)
    document = {
        "verifier_results": [
            {
                "verifier_id": "city",
                "score": 1,
                "status": "ok",
                "verifier_result_values": {"grade_rationale": f"Evidence {LEAKED}"},
            }
        ],
        "scoring_results": {"final_score": 1},
    }
    size = MAX_DETAILS_BYTES + 1 if oversized else MAX_ARTIFACT_BYTES + 1
    payload = json.dumps(document).encode()
    path.write_bytes(payload + b" " * (size - len(payload)))
    _private(path)
    tree = None
    if stored:
        storage = LocalFileStorage(tmp_path / "cas")
        layer = await storage.put_dir_layered(root)
        entries = decode_layer_manifest(
            await read_layer_manifest(storage, layer.digest)
        )
        tree = StoredTree(storage, {entry.path: entry for entry in entries})
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(),
        trial_dir=PurePosixPath("trial") if stored else root / "trial",
        job_dir=PurePosixPath(".") if stored else root,
        agent_name="agent",
        tree=tree,
    )
    try:
        result = await asyncio.to_thread(
            normalize_retained_grading, resolved, ["verifier/grade_details.json"], {}
        )
        artifact = await asyncio.to_thread(
            read_artifact, resolved, "verifier/grade_details.json"
        )
        listing = await asyncio.to_thread(list_artifacts, resolved)
        listed = next(
            item for item in listing if item.name == "verifier/grade_details.json"
        )
        assert artifact is not None
        assert artifact.truncated == listed.truncated == oversized
        if oversized:
            assert result.status == "incomplete"
            assert result.details is None
            assert result.errors
        else:
            assert result.status == "available"
            assert result.errors == []
            reasoning = result.details["reward"]["criteria"][0]["reasoning"]
            assert "Evidence" in reasoning
            assert LEAKED not in reasoning
    finally:
        await resolved.aclose()


def test_step_scan_race_preserves_root_artifact_catalog(tmp_path, monkeypatch):
    """A disappearing local steps directory must not hide safe root reports."""
    from ge_api.services.trial_artifacts import list_artifacts, read_artifact

    (tmp_path / "steps").mkdir()
    path = tmp_path / "verifier/reward-details.json"
    path.parent.mkdir()
    path.write_text('{"reward":{"score":1,"criteria":[]}}')
    _private(path)
    original = Path.iterdir

    def disappearing(self):
        """Model a purge between the directory check and scan."""
        if self == tmp_path / "steps":
            raise FileNotFoundError("steps were removed")
        return original(self)

    monkeypatch.setattr(Path, "iterdir", disappearing)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=tmp_path, job_dir=tmp_path, agent_name="agent"
    )
    assert "verifier/reward-details.json" in [
        entry.name for entry in list_artifacts(resolved)
    ]
    assert read_artifact(resolved, "verifier/reward-details.json") is not None


@pytest.mark.parametrize("step", [None, "research"])
@pytest.mark.parametrize(
    "payload", ["not json", " " * (8 * 1024 * 1024 + 1)], ids=["malformed", "oversized"]
)
def test_selected_invalid_report_never_falls_back(tmp_path, step, payload):
    """The first present format owns a directory even when it cannot be read."""
    from ge_api.services.retained_grading import normalize_retained_grading

    directory = f"steps/{step}/verifier" if step else "verifier"
    root = tmp_path / directory
    root.mkdir(parents=True)
    names = [f"{directory}/reward-details.json", f"{directory}/assertion_results.json"]
    for name, content in zip(
        names, [payload, '[{"type":"stale","passed":true}]'], strict=True
    ):
        path = tmp_path / name
        path.write_text(content)
        _private(path)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=tmp_path, job_dir=tmp_path, agent_name="agent"
    )
    result = normalize_retained_grading(resolved, names, {})
    assert result.status == "incomplete"
    assert result.sources == names[:1]
    assert result.details is None


def test_retained_check_text_matches_ingested_text(tmp_path):
    """Structured descriptions and long text have the same representation as indexes."""
    from ge_api.services.retained_grading import normalize_retained_grading
    from ge_core.harbor.reward_details import parse_reward_details
    from ge_core.harbor.verifier_details import VERIFIER_DETAIL_FORMATS

    payload = [{"type": "check", "passed": True, "params": {"expected": "é" * 9000}}]
    path = tmp_path / "verifier/assertion_results.json"
    path.parent.mkdir()
    path.write_text(json.dumps(payload))
    _private(path)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=tmp_path, job_dir=tmp_path, agent_name="agent"
    )
    converter = next(
        row for row in VERIFIER_DETAIL_FORMATS if row.filename == path.name
    )
    expected = parse_reward_details(converter.convert(payload, None))[0]
    result = normalize_retained_grading(
        resolved, ["verifier/assertion_results.json"], {}
    )
    assert result.status == "available"
    assert (
        result.details[expected.dimension]["criteria"][0]["description"]
        == expected.description
    )


@pytest.mark.parametrize("as_components", [False, True])
def test_retained_criterion_text_bounds_preserve_errors(tmp_path, as_components):
    """Text normalization retains errored evidence without applying score admission."""
    from ge_api.services.retained_grading import normalize_retained_grading
    from ge_core.harbor.reward_details import bounded_reward_text

    fields = {
        name: {"text": "é" * 9000}
        for name in ("name", "raw", "reasoning", "description", "error")
    }
    criterion = {"id": "check", "value": None, "weight": 1, **fields}
    detail = {"score": 0, "criteria": [criterion]}
    path = tmp_path / "verifier/reward-details.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "reward": [detail] if as_components else detail,
                "foreign": {"custom": [1, 2]},
            }
        )
    )
    _private(path)
    resolved = ResolvedTrialArtifacts(
        trial_id=uuid4(), trial_dir=tmp_path, job_dir=tmp_path, agent_name="agent"
    )
    result = normalize_retained_grading(resolved, ["verifier/reward-details.json"], {})
    assert result.status == "available"
    normalized = (
        result.details["reward"][0] if as_components else result.details["reward"]
    )
    assert normalized["criteria"][0] == {
        "id": "check",
        "value": None,
        "weight": 1,
        **{name: bounded_reward_text(value) for name, value in fields.items()},
    }
    assert result.details["foreign"] == {"custom": [1, 2]}


def test_a_tail_cut_inside_an_encoded_saved_key_shows_none_of_the_key() -> None:
    """A preview whose first byte falls inside a JSON-encoded copy of a saved key, at
    any depth and any byte, drops what is left of that copy."""
    from ge_api.services.trial_artifacts import _scrubbed_tail
    from ge_cli_core.scrubber import Scrubber

    key = 'Qx7v"R2\\mT9p\u00e9Lw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM'
    run = Scrubber([key])
    for ensure_ascii in (False, True):
        form = key
        for _depth in range(3):
            form = json.dumps(form, ensure_ascii=ensure_ascii)[1:-1]
            payload = f"{form}\nlast line\n".encode()
            for cut in range(1, len(form.encode())):
                assert _scrubbed_tail(payload[cut:], True, run) == "\nlast line\n"


def test_a_tail_cut_inside_a_character_of_a_saved_key_shows_none_of_the_key() -> None:
    """TM-03: a preview window cut between the bytes of a key's character still
    drops the end of that key."""
    from ge_api.services.trial_artifacts import _scrubbed_tail
    from ge_cli_core.scrubber import Scrubber

    key = "\u00e9Qx7vR2mT9pLw4ZbN8cYh3KdF6sJg1HaEu5Vo0XiM"
    payload = f"{key}\nlast line\n".encode()[1:]

    assert _scrubbed_tail(payload, True, Scrubber([key])) == "\nlast line\n"


def test_read_live_control_returns_none_on_corrupt_blob_and_propagates_outage() -> None:
    """A corrupt stored live-control blob returns None; a store outage still raises."""
    import io
    from pathlib import PurePosixPath
    from typing import Any, cast

    from ge_api.services.trial_artifacts import (
        LIVE_DIR,
        LaneOutputUnavailable,
        StoredTree,
        read_live_control,
    )
    from ge_core.layer_manifest import LayerEntry
    from ge_core.ports.storage import ObjectStorage
    from ge_core.storage_stream import CorruptObject

    class _FaultyStream(io.RawIOBase):
        """Raw reader that yields bytes or raises a scripted storage exception."""

        def __init__(self, payload: bytes | Exception) -> None:
            """Store *payload* or the exception to raise on read."""
            self._payload = payload
            self._offset = 0

        def readable(self) -> bool:
            """Indicate readability for `BufferedReader`."""
            return True

        def readinto(self, target: Any) -> int:
            """Fill *target* or raise the scripted fault."""
            if isinstance(self._payload, Exception):
                raise self._payload
            end = min(len(self._payload), self._offset + len(target))
            n = end - self._offset
            target[:n] = self._payload[self._offset : end]
            self._offset = end
            return n

    class _MemoryStore:
        """Minimal `ObjectStorage` double for `read_live_control`."""

        def __init__(self, blobs: dict[str, bytes | Exception]) -> None:
            """Seed digest -> payload or exception mapping."""
            self._blobs = blobs

        def open_reader(
            self,
            digest: str,
            *,
            expected_size: int | None = None,
            chunk_bytes: int | None = None,
        ) -> io.RawIOBase:
            """Open a raw stream for *digest*."""
            del expected_size, chunk_bytes
            return _FaultyStream(self._blobs[digest])

    trial = PurePosixPath("job-1/trial-1")
    meta_path = f"{trial}/{LIVE_DIR}/meta.json"
    digest = "sha256:" + "a" * 64
    entry = LayerEntry(path=meta_path, digest=digest, size=12)

    def _resolved(outcome: bytes | Exception) -> ResolvedTrialArtifacts:
        """Build a stored `ResolvedTrialArtifacts` serving *outcome* for meta.json."""
        store = cast(ObjectStorage, _MemoryStore({digest: outcome}))
        tree = StoredTree(storage=store, entries={meta_path: entry})
        return ResolvedTrialArtifacts(
            trial_id=uuid4(),
            trial_dir=trial,
            job_dir=trial.parent,
            agent_name="agent",
            tree=tree,
        )

    assert read_live_control(_resolved(b'{"ok": true}'), "meta.json") == b'{"ok": true}'
    assert read_live_control(_resolved(CorruptObject("bad sha")), "meta.json") is None
    with pytest.raises(LaneOutputUnavailable):
        read_live_control(_resolved(RuntimeError("gcs down")), "meta.json")


def test_stored_reward_details_returns_none_on_unsafe_or_oversized_steps() -> None:
    """Stored reward-detail reads return None on unsafe or >1,000 steps like disk."""
    from pathlib import PurePosixPath
    from typing import Any, cast

    from ge_api.services.trial_artifacts import StoredTree
    from ge_core.layer_manifest import LayerEntry, digest_bytes
    from ge_core.ports.storage import ObjectStorage

    class _BytesStream(io.RawIOBase):
        """Minimal raw reader serving fixed bytes for `_StoredFile.read_exact`."""

        def __init__(self, payload: bytes) -> None:
            """Store *payload* at offset 0."""
            self._payload = payload
            self._offset = 0

        def readable(self) -> bool:
            """Indicate readability for `BufferedReader`."""
            return True

        def readinto(self, target: Any) -> int:
            """Copy remaining bytes into *target*."""
            end = min(len(self._payload), self._offset + len(target))
            n = end - self._offset
            target[:n] = self._payload[self._offset : end]
            self._offset = end
            return n

    class _MemoryStore:
        """Minimal `ObjectStorage` double for stored reward-detail reads."""

        def __init__(self, blobs: dict[str, bytes]) -> None:
            """Seed digest -> payload mapping."""
            self._blobs = blobs

        def open_reader(
            self,
            digest: str,
            *,
            expected_size: int | None = None,
            chunk_bytes: int | None = None,
        ) -> io.RawIOBase:
            """Open a raw byte stream for *digest*."""
            del expected_size, chunk_bytes
            return _BytesStream(self._blobs[digest])

    trial = PurePosixPath("job-1/trial-1")
    root_doc = b'{"accuracy": {"score": 1.0}}'
    step_doc = b'{"quality": {"score": 0.5}}'
    root_digest = digest_bytes(root_doc)
    step_digest = digest_bytes(step_doc)
    file_digest = digest_bytes(b"stray")

    def _resolved(entries: dict[str, LayerEntry]) -> ResolvedTrialArtifacts:
        """Build a stored `ResolvedTrialArtifacts` with *entries*."""
        store = cast(
            ObjectStorage,
            _MemoryStore(
                {root_digest: root_doc, step_digest: step_doc, file_digest: b"stray"}
            ),
        )
        return ResolvedTrialArtifacts(
            trial_id=uuid4(),
            trial_dir=trial,
            job_dir=trial.parent,
            agent_name="agent",
            tree=StoredTree(storage=store, entries=entries),
        )

    root_entry = LayerEntry(
        path=f"{trial}/verifier/reward-details.json",
        digest=root_digest,
        size=len(root_doc),
    )
    valid_step = LayerEntry(
        path=f"{trial}/steps/s1/verifier/reward-details.json",
        digest=step_digest,
        size=len(step_doc),
    )
    assert read_retained_reward_details(
        _resolved({root_entry.path: root_entry, valid_step.path: valid_step})
    ) == {"accuracy": {"score": 1.0}, "s1/quality": {"score": 0.5}}

    # Plain file directly under `steps/` must return None, matching the disk path,
    # even when the manifest also carries a nested reward-details entry under it.
    stray = LayerEntry(
        path=f"{trial}/steps/s1",
        digest=file_digest,
        size=5,
    )
    assert (
        read_retained_reward_details(
            _resolved(
                {
                    root_entry.path: root_entry,
                    valid_step.path: valid_step,
                    stray.path: stray,
                }
            )
        )
        is None
    )

    # More than 1,000 step directories must return None, matching the disk path.
    oversized: dict[str, LayerEntry] = {root_entry.path: root_entry}
    for idx in range(1_001):
        path = f"{trial}/steps/s{idx:04d}/verifier/reward-details.json"
        oversized[path] = LayerEntry(path=path, digest=step_digest, size=len(step_doc))
    assert read_retained_reward_details(_resolved(oversized)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/files",
        "/files?phase=agent",
        "/files/content?path=harbor.log",
        "/files/build-logs",
    ],
)
async def test_run_folder_routes_check_ownership_once(monkeypatch, path: str) -> None:
    """Run-folder routes reuse the authorized trial instead of querying it twice."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx
    from fastapi import FastAPI

    from ge_api.deps import (
        get_artifact_storage,
        get_current_user,
        get_lane_output_storage,
        get_original_artifact_storage,
        get_services,
        get_session,
    )
    from ge_api.routers import trials as trials_router_mod
    from ge_core.ports.identity import Principal, Role

    trial_id = uuid4()
    trial = SimpleNamespace(trial_id=trial_id, job_id=uuid4(), submitted_by=RUNNER)
    owned = AsyncMock(return_value=trial)
    resolve = AsyncMock(return_value=None)
    monkeypatch.setattr(trials_router_mod, "owned_run_folder_trial", owned)
    monkeypatch.setattr(trials_router_mod, "resolve_trial_artifacts", resolve)

    app = FastAPI()
    app.include_router(trials_router_mod.router)
    app.dependency_overrides[get_current_user] = lambda: Principal(
        user_id=RUNNER, role=Role.CONTRIBUTOR
    )
    app.dependency_overrides[get_session] = lambda: SimpleNamespace(close=AsyncMock())
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(
        secrets=SimpleNamespace()
    )
    app.dependency_overrides[get_artifact_storage] = lambda: SimpleNamespace()
    app.dependency_overrides[get_original_artifact_storage] = lambda: SimpleNamespace()
    app.dependency_overrides[get_lane_output_storage] = lambda: None

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/trials/{trial_id}{path}")

    assert owned.await_count == 1
    assert resolve.await_count >= 1
    assert all(call.kwargs.get("trial") is trial for call in resolve.await_args_list)
