"""Exact-version candidate acceptance and hostile handoff boundaries."""

import json
from uuid import uuid4

import pytest

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.plugins.skill2env import engine
from ge_core.plugins.skill2env._upstream.buildaudit import BuildAuditReport
from ge_core.plugins.skill2env._upstream.bundle import load_skill_bundle
from ge_core.plugins.skill2env._upstream.models import CreatorResult
from ge_core.plugins.skill2env._upstream.task_config import (
    write_authoritative_task_toml,
)
from ge_core.plugins.skill2env.contracts import GenerationInput, SkillSource


@pytest.fixture(autouse=True)
def world_identity_adapter(monkeypatch):
    """Keep adapter-unit tests independent of live image builds."""

    async def observed_user(task, commit, audit, **kwargs):
        """Return the root defaults of these controlled Dockerfile fixtures."""
        from harbor.models.task.config import TaskConfig

        return str(
            TaskConfig.model_validate_toml((task / "task.toml").read_text()).agent.user
            or "0"
        )

    monkeypatch.setattr(engine, "verify_project_world", observed_user)


def handoff(tmp_path, *, path="task", variants=None):
    """Construct the production inventory and an upstream-authored task config."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text("---\nname: sample\n---\nA harmless workflow")
    bundle = load_skill_bundle(source)
    request = GenerationInput(
        job_id=uuid4(),
        owner_id="owner",
        source=SkillSource(
            source_kind="upload",
            skill_path="sample",
            name="sample",
            manifest_digest="sha256:" + "a" * 64,
            bundle_digest=bundle.digest,
            file_count=1,
            size_bytes=100,
        ),
    )
    candidates = tmp_path / "candidates"
    root = candidates / "task"
    root.mkdir(parents=True)
    for directory, name, text in [
        ("environment", "Dockerfile", "FROM alpine:3.20\n"),
        ("tests", "Dockerfile", "FROM alpine:3.20\n"),
        ("tests", "test.sh", "#!/bin/sh\nexit 0\n"),
        ("tests", "rubric.md", "The expected sample artifact exists."),
        ("solution", "solve.sh", "#!/bin/sh\nexit 0\n"),
    ]:
        (root / directory).mkdir(exist_ok=True)
        (root / directory / name).write_text(text)
    (root / "instruction.md").write_text("Complete the sample workflow.")
    write_authoritative_task_toml(
        root,
        task_name="sample",
        bundle=bundle,
        creator_result=CreatorResult(
            "created", None, None, "sample", [], [], "no-network", []
        ),
    )
    (candidates / "inventory.json").write_text(
        json.dumps(
            {
                "job_id": str(request.job_id),
                "owner_id": request.owner_id,
                "source_bundle_digest": bundle.digest,
                "attempts": variants
                or [{"variant": 0, "status": "candidate", "path": path}],
            }
        )
    )
    return request, candidates, root


class Auditor:
    """Exercise acceptance independently of live Docker availability."""

    def __init__(self, *, nop=0, oracle=1, status="accepted"):
        """Choose observed Harbor outcomes for this controlled adapter test."""
        self.nop, self.oracle, self.status = nop, oracle, status

    def audit(self, task_dir, *, audit_dir):
        """Return the same structured report the upstream Harbor auditor writes."""
        return BuildAuditReport(
            status=self.status,
            oracle_reward={"reward": self.oracle},
            nop_reward={"reward": self.nop},
        )


async def test_private_creation_retains_both_recipes_without_trials(
    tmp_path, monkeypatch
):
    """Saving an authored task records structural checks without invented rewards."""
    request, candidates, root = handoff(tmp_path)
    monkeypatch.setattr(
        engine.BuildAuditor,
        "_resolve_bases",
        lambda self, refs: dict.fromkeys(refs, "sha256:" + "b" * 64),
    )

    class NoTrials:
        """Refuse any execution during private task creation."""

        def audit(self, *args, **kwargs):
            """Fail if the creation path starts an Oracle or NOP trial."""
            pytest.fail("private creation must not launch trials")

    storage = LocalFileStorage(tmp_path / "store")
    result = await engine.validate_candidates(
        request, tmp_path, candidates, storage, auditor=NoTrials(), run_trials=False
    )
    candidate = result.candidates[0]
    assert candidate.status == "retained"
    evidence = json.loads(await storage.get_bytes(candidate.evidence_digest))
    assert evidence["creation_checks_passed"] is True
    assert evidence["runtime_validated"] is False
    assert evidence["task_digest"] == engine.task_digest(root)
    assert evidence["archive_digest"] == candidate.archive_digest
    assert "harbor" not in evidence and "oracle_reward" not in evidence
    for role in ("environment", "tests"):
        assert "@sha256:" in (root / role / "Dockerfile").read_text()


async def test_explicit_revalidation_cannot_skip_trials(tmp_path):
    """A requested validation must not manufacture a passing receipt from structure."""
    request, candidates, root = handoff(tmp_path)
    request = request.model_copy(
        update={
            "revalidate_task_id": uuid4(),
            "revalidate_task_digest": engine.task_digest(root),
            "revalidate_archive_digest": engine.archive_digest(root),
        }
    )
    with pytest.raises(ValueError, match="requires Harbor trials"):
        await engine.validate_candidates(
            request,
            tmp_path,
            candidates,
            LocalFileStorage(tmp_path / "store"),
            run_trials=False,
        )


@pytest.mark.parametrize("run_trials", [False, True])
async def test_shared_project_input_is_saved_before_grading_review(
    tmp_path, monkeypatch, run_trials
):
    """Private creation retains shared inputs while grading review stays strict."""
    request, candidates, root = handoff(tmp_path)
    for role in ("environment", "tests"):
        (root / role / "project.tar").write_bytes(b"shared starting repository")
    monkeypatch.setattr(
        engine.BuildAuditor,
        "_resolve_bases",
        lambda self, refs: dict.fromkeys(refs, "sha256:" + "b" * 64),
    )
    result = await engine.validate_candidates(
        request,
        tmp_path,
        candidates,
        LocalFileStorage(tmp_path / "store"),
        auditor=Auditor(),
        run_trials=run_trials,
    )
    candidate = result.candidates[0]
    assert candidate.status == ("failed" if run_trials else "retained")
    assert (candidate.evidence_digest is not None) == (not run_trials)


@pytest.mark.parametrize("count", [16, 17])
@pytest.mark.parametrize("phase", ["preparation", "audit"])
def test_image_inventory_limit_precedes_registry_and_trials(
    tmp_path, monkeypatch, count, phase
):
    """Both production entry points cap actual Dockerfile dependencies before lookup."""
    from ge_core.plugins.skill2env._upstream.buildaudit import (
        BuildAuditError,
        BuildAuditor,
    )

    request, _, root = handoff(tmp_path)
    for role in ("environment", "tests"):
        (root / role / "Dockerfile").write_text(
            "".join(
                f"FROM docker.io/library/alpine:variant-{index} AS stage{index}\n"
                for index in range(count)
            )
            + "".join(
                f"COPY --from=stage{index} /etc/alpine-release /stage-{index}\n"
                for index in range(count - 1)
            )
        )
    lookups, trials = [], []

    class TrialRunner:
        """Observe production audit admission without launching Harbor containers."""

        def run(self, task_dir, *, agent, jobs_dir):
            """Record accepted trial calls and return controlled built-in rewards."""
            trials.append(agent)
            return {"reward": int(agent == "oracle")}

    auditor = BuildAuditor(trial_runner=TrialRunner())

    def resolve(reference):
        """Record registry work after real task inspection and policy admission."""
        lookups.append(reference)
        return "sha256:" + "b" * 64

    monkeypatch.setattr(auditor, "_resolve_base", resolve)
    if phase == "preparation":
        if count == 17:
            with pytest.raises(BuildAuditError, match="dependency limit"):
                engine.prepare_task_for_validation(root, request, 0, auditor, ())
        else:
            engine.prepare_task_for_validation(root, request, 0, auditor, ())
        assert trials == []
    else:
        report = auditor.audit(root, audit_dir=tmp_path / "audit")
        assert report.ok == (count == 16)
        assert trials == (["oracle", "nop"] if count == 16 else [])
    assert len(lookups) == (16 if count == 16 else 0)


async def test_validator_requires_secured_auditor(tmp_path):
    """The upstream unrestricted local Docker runner cannot be an implicit fallback."""
    request, candidates, _ = handoff(tmp_path)
    with pytest.raises(ValueError, match="secured"):
        await engine.validate_candidates(
            request, tmp_path, candidates, LocalFileStorage(tmp_path / "store")
        )


@pytest.mark.parametrize(
    "operation,index,revalidate",
    [
        ("scan", 0, False),
        ("scan", 1, False),
        ("scan", 2, False),
        ("hash", 0, False),
        ("hash", 1, False),
        ("hash", 1, True),
        ("hash", 2, True),
        ("postcheck", 0, False),
        ("bundle", 0, False),
    ],
)
async def test_validation_keeps_event_loop_responsive(
    tmp_path, monkeypatch, operation, index, revalidate
):
    """A heartbeat must execute while each expensive validation operation is pending."""
    import asyncio
    from threading import Event

    request, candidates, root = handoff(tmp_path)
    storage = LocalFileStorage(tmp_path / "store")
    if revalidate:
        resolver = engine.BuildAuditor()
        monkeypatch.setattr(
            resolver,
            "_resolve_bases",
            lambda refs: dict.fromkeys(refs, "sha256:" + "b" * 64),
        )
        engine.prepare_task_for_validation(root, request, 0, resolver, ())
        archive = await storage.put_dir_layered(root)
        request = request.model_copy(
            update={
                "revalidate_task_id": uuid4(),
                "revalidate_task_digest": engine.task_digest(root),
                "revalidate_archive_digest": archive.digest,
            }
        )
    else:
        monkeypatch.setattr(engine, "prepare_task_for_validation", lambda *args: None)
    target, name = {
        "scan": (engine, "validate_regular_tree"),
        "hash": (engine, "task_digest"),
        "postcheck": (engine.TaskPostChecker, "check"),
        "bundle": (engine, "load_skill_bundle"),
    }[operation]
    original = getattr(target, name)
    loop = asyncio.get_running_loop()
    calls = []
    heartbeat = Event()

    def observed(*args, **kwargs):
        """Require a real loop heartbeat before the selected operation resumes."""
        selected = len(calls) == index
        calls.append(True)
        if selected:
            loop.call_soon_threadsafe(heartbeat.set)
            assert heartbeat.wait(2), "validation blocked the event loop heartbeat"
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, observed)
    result = await engine.validate_candidates(
        request, tmp_path, candidates, storage, auditor=Auditor()
    )
    assert result.candidates[0].status == "retained"
    assert heartbeat.is_set() and len(calls) > index


@pytest.mark.parametrize("path", ["../source", "/etc", "task/../../source"])
async def test_candidate_path_escape_refused(tmp_path, path):
    """An untrusted generation inventory cannot read outside its task handoff."""
    request, candidates, _ = handoff(tmp_path, path=path)
    with pytest.raises(ValueError):
        await engine.validate_candidates(
            request,
            tmp_path,
            candidates,
            LocalFileStorage(tmp_path / "store"),
            auditor=Auditor(),
        )


async def test_candidate_identity_binding_refused(tmp_path):
    """A receipt from another owner's conversion cannot import a task."""
    request, candidates, _ = handoff(tmp_path)
    inventory = json.loads((candidates / "inventory.json").read_text())
    inventory["owner_id"] = "foreign"
    (candidates / "inventory.json").write_text(json.dumps(inventory))
    with pytest.raises(ValueError, match="bound"):
        await engine.validate_candidates(
            request,
            tmp_path,
            candidates,
            LocalFileStorage(tmp_path / "store"),
            auditor=Auditor(),
        )


@pytest.mark.parametrize(
    "paths",
    [
        ("task", "task"),
        ("task", "task/nested"),
        ("task/nested", "task"),
        ("task", "second"),
    ],
)
async def test_candidate_paths_are_disjoint_before_audit(tmp_path, monkeypatch, paths):
    """Refuse overlapping inventory paths before auditing or retaining any sibling."""
    import shutil

    request, candidates, root = handoff(
        tmp_path,
        variants=[
            {"variant": variant, "status": "candidate", "path": path}
            for variant, path in enumerate(paths)
        ],
    )
    shutil.copytree(root, candidates / "second")
    calls = []

    class ObservedAuditor(Auditor):
        """Record every candidate admitted to the audit boundary."""

        def audit(self, task_dir, *, audit_dir):
            """Expose audit order while returning normal controlled rewards."""
            calls.append(task_dir)
            return super().audit(task_dir, audit_dir=audit_dir)

    monkeypatch.setattr(engine, "prepare_task_for_validation", lambda *args: None)
    call = engine.validate_candidates(
        request,
        tmp_path,
        candidates,
        LocalFileStorage(tmp_path / "store"),
        auditor=ObservedAuditor(),
    )
    if paths == ("task", "second"):
        result = await call
        assert [item.status for item in result.candidates] == ["retained", "retained"]
        assert calls == [root, candidates / "second"]
    else:
        with pytest.raises(ValueError, match="overlap"):
            await call
        assert calls == []


@pytest.mark.parametrize(
    "oracle,nop,status", [(0, 0, "accepted"), (1, 1, "accepted"), (1, 0, "rejected")]
)
async def test_failed_quality_has_no_portfolio_receipt(
    tmp_path, monkeypatch, oracle, nop, status
):
    """Oracle pass, NOP zero, and upstream acceptance are jointly required."""
    request, candidates, _ = handoff(tmp_path)
    monkeypatch.setattr(engine, "prepare_task_for_validation", lambda *args: None)
    result = await engine.validate_candidates(
        request,
        tmp_path,
        candidates,
        LocalFileStorage(tmp_path / "store"),
        auditor=Auditor(oracle=oracle, nop=nop, status=status),
    )
    assert result.candidates[0].status == "failed"
    assert result.candidates[0].archive_digest is None
    assert result.candidates[0].evidence_digest is None


async def test_partial_success_retains_exact_receipt(tmp_path, monkeypatch):
    """A rejected sibling cannot discard a validated task or change its digest."""
    request, candidates, root = handoff(
        tmp_path,
        variants=[
            {"variant": 0, "status": "candidate", "path": "task"},
            {"variant": 1, "status": "failed", "path": None},
        ],
    )
    monkeypatch.setattr(engine, "prepare_task_for_validation", lambda *args: None)
    storage = LocalFileStorage(tmp_path / "store")
    result = await engine.validate_candidates(
        request, tmp_path, candidates, storage, auditor=Auditor()
    )
    retained, failed = result.candidates
    assert retained.status == "retained"
    assert retained.task_digest == engine.task_digest(root)
    evidence = json.loads(await storage.get_bytes(retained.evidence_digest))
    assert evidence["archive_digest"] == retained.archive_digest
    assert evidence["task_digest"] == retained.task_digest
    assert evidence["job_id"] == str(request.job_id)
    assert evidence["quality_check_passed"] is False
    assert failed.status == "failed"


async def test_duplicate_variants_refused(tmp_path):
    """A handoff cannot import the same generation variant more than once."""
    request, candidates, _ = handoff(
        tmp_path,
        variants=[
            {"variant": 0, "status": "skipped"},
            {"variant": 0, "status": "skipped"},
        ],
    )
    with pytest.raises(ValueError, match="variants"):
        await engine.validate_candidates(
            request,
            tmp_path,
            candidates,
            LocalFileStorage(tmp_path / "store"),
            auditor=Auditor(),
        )


@pytest.mark.parametrize(
    "status,reason,expected",
    [
        ("failed", "postcheck_failed", "postcheck_failed"),
        ("failed", "creation_failed", "creation_failed"),
        ("failed", "private diagnostics", "creation_failed"),
        ("skipped", "postcheck_failed", "creator_skipped"),
    ],
)
async def test_generation_failure_reason_survives_validation(
    tmp_path, status, reason, expected
):
    """Preserve the bounded host postcheck code while refusing arbitrary diagnostics."""
    request, candidates, _ = handoff(
        tmp_path,
        variants=[
            {"variant": 0, "status": status, "reason_code": reason, "path": None}
        ],
    )
    result = await engine.validate_candidates(
        request,
        tmp_path,
        candidates,
        LocalFileStorage(tmp_path / "store"),
        auditor=Auditor(),
    )
    candidate = result.candidates[0]
    assert candidate.reason_code == expected
    assert candidate.status == ("skipped" if status == "skipped" else "failed")
    assert candidate.archive_digest is None and candidate.evidence_digest is None


async def test_candidate_cannot_hide_verifier_bytes_from_task_digest(
    tmp_path, monkeypatch
):
    """An untrusted root ignore file cannot remove verifier files from task identity."""
    request, candidates, root = handoff(tmp_path)
    (root / ".gitignore").write_text("tests/\n")
    monkeypatch.setattr(engine, "prepare_task_for_validation", lambda *args: None)
    result = await engine.validate_candidates(
        request,
        tmp_path,
        candidates,
        LocalFileStorage(tmp_path / "store"),
        auditor=Auditor(),
    )
    assert result.candidates[0].status == "failed"
    assert result.candidates[0].evidence_digest is None


async def test_storage_failure_retains_successful_sibling(tmp_path, monkeypatch):
    """A later storage failure preserves a validated sibling and its exact receipt."""
    import shutil

    request, candidates, root = handoff(
        tmp_path,
        variants=[
            {"variant": 0, "status": "candidate", "path": "task"},
            {"variant": 1, "status": "candidate", "path": "second"},
        ],
    )
    shutil.copytree(root, candidates / "second")
    monkeypatch.setattr(engine, "prepare_task_for_validation", lambda *args: None)

    class StorageUnavailable(Exception):
        """Represent an adapter failure outside the built-in exception hierarchy."""

    class Storage(LocalFileStorage):
        """Fail only the second variant's artifact write."""

        writes = 0

        async def put_dir_layered(self, root):
            """Store one exact task before simulating the next adapter outage."""
            self.writes += 1
            if self.writes == 2:
                raise StorageUnavailable("private adapter detail")
            return await super().put_dir_layered(root)

    result = await engine.validate_candidates(
        request, tmp_path, candidates, Storage(tmp_path / "store"), auditor=Auditor()
    )
    retained, failed = result.candidates
    assert retained.status == "retained"
    assert retained.task_digest == engine.task_digest(root)
    assert retained.evidence_digest is not None
    assert failed.status == "infra_failed"
    assert failed.reason_code == "storage_unavailable"
    assert "private adapter detail" not in result.model_dump_json()


@pytest.mark.parametrize("prefixed", [False, True])
@pytest.mark.parametrize("progress_fails", [False, True])
@pytest.mark.parametrize("cap", [None, 1])
def test_generation_decomposes_and_stages_without_quality_authority(
    tmp_path, monkeypatch, progress_fails, prefixed, cap
):
    """Decomposition retains candidate successes through creator failure."""
    from types import SimpleNamespace

    from ge_core.plugins.skill2env._upstream.generator import CreationRun

    request, _, template = handoff(tmp_path)
    request = request.model_copy(
        update={
            "options": request.options.model_copy(update={"max_tasks_per_skill": cap})
        }
    )
    if prefixed:
        request = request.model_copy(
            update={
                "source": request.source.model_copy(
                    update={"bundle_digest": "sha256:" + request.source.bundle_digest}
                )
            }
        )
    import shutil

    workspace = tmp_path / "private-state/workspaces/created"
    workspace.mkdir(parents=True)
    creator_task = workspace / "task"
    shutil.copytree(template, creator_task)
    cancelled = []
    closed = []

    class Runner:
        """Expose planned workflows and one failing creator without invoking a model."""

        def __init__(self, **kwargs):
            """Verify model defaults and isolation flags are forwarded."""
            assert kwargs["model"] == "gpt-5.6-sol"
            assert kwargs["reasoning_effort"] == "xhigh"
            assert kwargs["container_args"] == ("--cap-drop", "ALL")

        def prepare(self):
            """The fake runtime needs no image setup."""

        def analyze(self, bundle, **kwargs):
            """Plan two distinct upstream workflows."""
            assert kwargs["max_workflows"] == (cap or 8)
            return [SimpleNamespace(), SimpleNamespace()][: kwargs["max_workflows"]]

        def create(self, bundle, **kwargs):
            """Produce one valid task and an explicit failed sibling."""
            if kwargs["variant_index"] == 1:
                raise RuntimeError("private diagnostic must not reach portfolio")
            return CreationRun(
                workspace=workspace,
                task_dir=creator_task,
                result=CreatorResult(
                    "created",
                    None,
                    None,
                    "sample",
                    [],
                    [],
                    "no-network",
                    [],
                    realized_axes={
                        "archetype": kwargs["axes"].primary,
                        "primary_verifier_pattern": kwargs[
                            "axes"
                        ].primary_verifier_pattern,
                    },
                ),
                transcript="private transcript",
                prompt="private prompt",
            )

        def cancel_all(self):
            """Record cleanup after every creator completes."""
            cancelled.append(True)

        def close(self):
            """Record disposal of generator-owned temporary state."""
            closed.append(True)

    monkeypatch.setattr(engine, "ContainerizedCodexRunner", Runner)
    (tmp_path / "candidates" / "inventory.json").unlink(missing_ok=True)

    def progress(attempt):
        """Simulate an unavailable observer independently of creator results."""
        if progress_fails:
            raise RuntimeError("progress store unavailable")

    output = engine.generate_candidates(
        request,
        tmp_path / "auth.json",
        tmp_path,
        progress,
        generator_image="pinned-image",
        container_args=("--cap-drop", "ALL"),
    )
    inventory = json.loads((output / "inventory.json").read_text())
    assert [row["status"] for row in inventory["attempts"]] == (
        ["candidate"] if cap == 1 else ["candidate", "failed"]
    )
    assert "private diagnostic" not in (output / "inventory.json").read_text()
    assert cancelled == [True]
    assert closed == [True]
    assert not list(output.rglob("*transcript*"))
    assert "retained" not in (output / "inventory.json").read_text()


@pytest.mark.parametrize("failing_variant", [0, 1])
@pytest.mark.parametrize("stage", ["prepare", "analyze", "create"])
def test_generation_failure_cancels_before_join_and_closes_state(
    tmp_path, monkeypatch, stage, failing_variant
):
    """Unexpected failures cancel active creators before waiting and dispose state."""
    from threading import Barrier, Event

    from ge_core.plugins.skill2env._upstream.generator import CreationRun

    request, _, _ = handoff(tmp_path)
    cancelled, joined = Event(), Event()
    creators = Barrier(2)
    closed = []

    class Runner:
        """Model two creators with one failure and one waiting for cancellation."""

        def __init__(self, **kwargs):
            """Accept the production runner's constructor arguments."""

        def prepare(self):
            """Fail after allocating state when preparation is under test."""
            if stage == "prepare":
                raise LookupError(stage)

        def analyze(self, *args, **kwargs):
            """Plan two creators or fail during analysis."""
            if stage == "analyze":
                raise LookupError(stage)
            return [None, None]

        def create(self, *args, **kwargs):
            """Wait for a live sibling before failing or observing cancellation."""
            creators.wait(timeout=2)
            if kwargs["variant_index"] == failing_variant:
                raise LookupError(stage)
            if cancelled.wait(timeout=0.5):
                joined.set()
            return CreationRun(
                workspace=tmp_path / "private-state/workspaces/skipped",
                task_dir=None,
                result=CreatorResult(
                    "skipped", None, None, "", [], [], "no-network", []
                ),
                transcript="",
                prompt="",
            )

        def cancel_all(self):
            """Signal active creators to stop."""
            cancelled.set()

        def close(self):
            """Record private state disposal."""
            closed.append(True)

    monkeypatch.setattr(engine, "ContainerizedCodexRunner", Runner)
    with pytest.raises(LookupError, match=stage):
        engine.generate_candidates(
            request,
            tmp_path / "auth.json",
            tmp_path,
            generator_image="pinned-image",
            max_parallel_workers=2,
        )
    assert cancelled.is_set()
    assert closed == [True]
    if stage == "create":
        assert joined.is_set()


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "task_digest",
        "archive_digest",
        "executable_mode",
        "audit_executable_mode",
        "network",
        "verifier_network",
        "dockerfile",
        "build_network_widened",
        "build_network_allowed",
        "base_approval_mismatch",
        "copy_approval_mismatch",
        "unpinned_alias",
        "equal_digest_mirror",
    ],
)
async def test_exact_revalidation_preserves_archive_and_network_policy(
    tmp_path, monkeypatch, fault
):
    """Trusted revalidation preserves exact archived bytes and restrictive policy."""
    from ge_core.harbor.image_sources import inspect_image_sources
    from ge_core.harbor.source_approval import approved_source_images
    from ge_core.plugins.skill2env._upstream.buildaudit import BuildAuditor
    from ge_core.plugins.skill2env._upstream.task_config import (
        validate_harbor_task_toml,
    )

    request, candidates, root = handoff(tmp_path)
    resolver = BuildAuditor()
    monkeypatch.setattr(
        resolver,
        "_resolve_bases",
        lambda refs: {ref: "sha256:" + "b" * 64 for ref in refs},
    )
    engine.prepare_task_for_validation(root, request, 0, resolver, ())
    config = validate_harbor_task_toml((root / "task.toml").read_text())
    assert all(
        role.network_mode == "no-network" and not role.allowed_hosts
        for role in (config.agent, config.verifier, config.environment)
    )
    assert config.metadata["ge"]["build_network"] == {"mode": "none"}
    sources = inspect_image_sources(root)
    assert sources is not None
    assert approved_source_images(root, sources)
    assert "@sha256:" in (root / "environment" / "Dockerfile").read_text()
    if fault in {"network", "verifier_network"}:
        from harbor.models.task.config import NetworkMode

        role = config.agent if fault == "network" else config.verifier.environment
        assert role is not None
        role.network_mode = NetworkMode.ALLOWLIST
        role.allowed_hosts = ["example.com"]
        (root / "task.toml").write_text(config.model_dump_toml())
    elif fault == "dockerfile":
        (root / "environment/Dockerfile").unlink()
    elif fault in {"build_network_widened", "build_network_allowed"}:
        hosts = ["pypi.org"]
        if fault == "build_network_widened":
            hosts.append("example.com")
        config.metadata["ge"]["build_network"] = {
            "mode": "allowlist",
            "allowed_hosts": hosts,
        }
        (root / "task.toml").write_text(config.model_dump_toml())
    elif fault in {
        "base_approval_mismatch",
        "copy_approval_mismatch",
        "unpinned_alias",
        "equal_digest_mirror",
    }:
        approvals = config.metadata["ge"]["source_images"]
        reference = next(iter(approvals))
        if fault == "copy_approval_mismatch":
            external = "ghcr.io/example/asset@sha256:" + "c" * 64
            with (root / "environment/Dockerfile").open("a") as dockerfile:
                dockerfile.write(f"COPY --from={external} /asset /asset\n")
            approvals[external] = "ghcr.io/example/asset@sha256:" + "d" * 64
        elif fault == "unpinned_alias":
            (root / "environment/Dockerfile").write_text("FROM alpine:3.20\n")
            approvals["alpine:3.20"] = approvals.pop(reference)
        else:
            approvals[reference] = (
                "ghcr.io/example/mirror@sha256:"
                + ("c" if fault == "base_approval_mismatch" else "b") * 64
            )
        (root / "task.toml").write_text(config.model_dump_toml())
    storage = LocalFileStorage(tmp_path / "store")
    archive = await storage.put_dir_layered(root)
    writes = []
    original_store = storage.put_dir_layered

    async def observed_store(task):
        """Record whether revalidation reaches archive persistence."""
        writes.append(task)
        return await original_store(task)

    digest = engine.task_digest(root)
    if fault == "executable_mode":
        (root / "solution/solve.sh").chmod(0o755)
        assert engine.task_digest(root) == digest
        assert (await storage.put_dir_layered(root)).digest != archive.digest
    monkeypatch.setattr(storage, "put_dir_layered", observed_store)
    pinned = request.model_copy(
        update={
            "job_id": uuid4(),
            "revalidate_task_id": uuid4(),
            "revalidate_task_digest": "sha256:" + "c" * 64
            if fault == "task_digest"
            else digest,
            "revalidate_archive_digest": "sha256:" + "d" * 64
            if fault == "archive_digest"
            else archive.digest,
        }
    )
    inventory = json.loads((candidates / "inventory.json").read_text())
    inventory["job_id"] = str(pinned.job_id)
    (candidates / "inventory.json").write_text(json.dumps(inventory))
    calls = []

    class ObservedAuditor(Auditor):
        """Record whether invalid revalidation reaches a Harbor trial."""

        def audit(self, task_dir, *, audit_dir):
            """Record the trial boundary before supplying its controlled rewards."""
            calls.append(task_dir)
            if fault == "audit_executable_mode":
                (task_dir / "solution/solve.sh").chmod(0o755)
            return super().audit(task_dir, audit_dir=audit_dir)

    result = await engine.validate_candidates(
        pinned,
        tmp_path,
        candidates,
        storage,
        auditor=ObservedAuditor(),
        build_allowed_hosts=("pypi.org", "files.pythonhosted.org"),
    )
    retained = result.candidates[0]
    if fault in {None, "build_network_allowed", "equal_digest_mirror"}:
        assert retained.status == "retained"
        assert retained.task_digest == digest
        assert retained.archive_digest == archive.digest
    else:
        assert (
            retained.status == "failed" and retained.reason_code == "validation_failed"
        )
        assert retained.archive_digest is None and retained.evidence_digest is None
    assert bool(calls) == (
        fault
        in {
            None,
            "build_network_allowed",
            "equal_digest_mirror",
            "audit_executable_mode",
        }
    )
    assert bool(writes) == (
        fault in {None, "build_network_allowed", "equal_digest_mirror"}
    )


@pytest.mark.parametrize("mirror_available", [False, True])
@pytest.mark.parametrize("attempts", [1, 2])
async def test_revalidation_audits_the_retained_mirror(
    tmp_path, monkeypatch, mirror_available, attempts
):
    """Real audit preparation must exercise the mirror selected by the pinned task."""
    import shutil

    from ge_core.harbor.image_sources import inspect_image_sources
    from ge_core.harbor.source_approval import approved_source_images
    from ge_core.plugins.skill2env._upstream.buildaudit import (
        BuildAuditError,
        BuildAuditor,
    )
    from ge_core.plugins.skill2env._upstream.task_config import (
        validate_harbor_task_toml,
    )

    request, candidates, root = handoff(tmp_path)
    calls = []
    mirror = "ghcr.io/example/mirror@sha256:" + "b" * 64

    class TrialRunner:
        """Observe source approvals at the real auditor's trial boundary."""

        def run(self, task_dir, *, agent, jobs_dir):
            """Fail an unavailable selected mirror instead of grading another image."""
            sources = inspect_image_sources(task_dir)
            assert sources is not None
            approvals = approved_source_images(task_dir, sources)
            calls.append((agent, approvals))
            if not mirror_available and mirror in approvals.values():
                raise BuildAuditError("selected mirror unavailable")
            return {"reward": int(agent == "oracle")}

    auditor = BuildAuditor(trial_runner=TrialRunner())
    monkeypatch.setattr(
        auditor,
        "_resolve_bases",
        lambda refs: {ref: "sha256:" + "b" * 64 for ref in refs},
    )
    engine.prepare_task_for_validation(root, request, 0, auditor, ())
    config = validate_harbor_task_toml((root / "task.toml").read_text())
    approvals = config.metadata["ge"]["source_images"]
    approvals.update(dict.fromkeys(approvals, mirror))
    (root / "task.toml").write_text(config.model_dump_toml())
    original = (root / "task.toml").read_bytes()
    storage = LocalFileStorage(tmp_path / "store")
    archive = await storage.put_dir_layered(root)
    if attempts == 2:
        shutil.copytree(root, candidates / "second")
        inventory = json.loads((candidates / "inventory.json").read_text())
        inventory["attempts"].append(
            {"variant": 1, "status": "candidate", "path": "second"}
        )
        (candidates / "inventory.json").write_text(json.dumps(inventory))
    pinned = request.model_copy(
        update={
            "revalidate_task_id": uuid4(),
            "revalidate_task_digest": engine.task_digest(root),
            "revalidate_archive_digest": archive.digest,
        }
    )
    call = engine.validate_candidates(
        pinned, tmp_path, candidates, storage, auditor=auditor
    )
    if attempts == 2:
        with pytest.raises(ValueError, match="inventory"):
            await call
        assert calls == []
        return
    result = await call
    candidate = result.candidates[0]
    assert calls == [
        (agent, approvals)
        for agent in (["oracle", "nop"] if mirror_available else ["oracle"])
    ]
    if mirror_available:
        assert candidate.status == "retained"
        assert candidate.archive_digest == archive.digest
        assert (root / "task.toml").read_bytes() == original
    else:
        assert candidate.status == "failed"
        assert candidate.archive_digest is None and candidate.evidence_digest is None


def test_revalidation_requires_all_exact_references(tmp_path):
    """Partial revalidation authority cannot bypass normal generation admission."""
    from pydantic import ValidationError

    request, _, _ = handoff(tmp_path)
    with pytest.raises(ValidationError, match="requires a task ID"):
        GenerationInput.model_validate(
            {**request.model_dump(), "revalidate_task_id": uuid4()}
        )


@pytest.mark.parametrize(
    "outcome",
    [
        "created",
        "skipped",
        "postcheck",
        "error",
        "authored_bounds",
        "authored_fits",
        "fallback",
        "unassigned_archetype",
        "unassigned_verifier",
    ],
)
def test_generation_removes_terminal_creator_workspace(tmp_path, monkeypatch, outcome):
    """Discard private creator files after staging or any terminal result."""
    import shutil
    from dataclasses import replace
    from types import SimpleNamespace

    from ge_core.plugins.skill2env import contracts
    from ge_core.plugins.skill2env._upstream.generator import (
        CreationRun,
        GeneratorError,
    )

    request, _, template = handoff(tmp_path)
    axes = replace(
        engine.sample_axes(load_skill_bundle(tmp_path / "source"), 0),
        archetype="repair_debug",
        fallbacks=("build_to_spec",),
        primary_verifier_pattern="exact_state",
        verifier_pattern_fallbacks=("regression_suite",),
    )
    realized = {
        "archetype": axes.primary,
        "primary_verifier_pattern": axes.primary_verifier_pattern,
    }
    if outcome == "fallback":
        realized = {
            "archetype": "build_to_spec",
            "primary_verifier_pattern": "regression_suite",
        }
    elif outcome == "unassigned_archetype":
        realized["archetype"] = "harden_secure"
    elif outcome == "unassigned_verifier":
        realized["primary_verifier_pattern"] = "adversarial_corpus"
    workspace = tmp_path / "private-state/workspaces/creator"
    workspace.mkdir(parents=True)
    task = workspace / "task"
    shutil.copytree(template, task)
    shutil.rmtree(template.parent)
    if outcome in {"authored_bounds", "authored_fits"}:
        (task / "task.toml").unlink()
        monkeypatch.setattr(
            contracts,
            "MAX_CANDIDATE_FILES",
            len(list(task.rglob("*"))) + (outcome == "authored_fits"),
        )
    (workspace / "creator-transcript.jsonl").write_text("private diagnostics")

    class Runner:
        """Produce one terminal creator result with production-shaped private state."""

        def __init__(self, **kwargs):
            """Accept isolated runner options."""

        def prepare(self):
            """The controlled creator needs no external runtime."""

        def analyze(self, *args, **kwargs):
            """Plan one task variant."""
            return [None]

        def create(self, *args, **kwargs):
            """Expose the returned workspace or terminal error's attached workspace."""
            if outcome == "error":
                error = GeneratorError("creator_failed", "private error")
                error.workspace = workspace
                raise error
            return CreationRun(
                workspace=workspace,
                task_dir=task,
                result=CreatorResult(
                    "skipped" if outcome == "skipped" else "created",
                    None,
                    None,
                    "sample",
                    [],
                    [],
                    "no-network",
                    [],
                    realized_axes=realized,
                ),
                transcript="private transcript",
                prompt="private prompt",
            )

        def cancel_all(self):
            """No real creator process exists in this regression."""

        def close(self):
            """Leave workspace disposal to the conversion engine."""

    monkeypatch.setattr(engine, "ContainerizedCodexRunner", Runner)
    monkeypatch.setattr(engine, "sample_axes", lambda *args: axes)
    if outcome == "postcheck":
        monkeypatch.setattr(
            engine.TaskPostChecker,
            "check",
            lambda *args, **kwargs: SimpleNamespace(ok=False),
        )
    output = engine.generate_candidates(
        request, tmp_path / "auth.json", tmp_path, generator_image="pinned-image"
    )
    inventory = json.loads((output / "inventory.json").read_text())
    assert (
        inventory["attempts"][0]["status"]
        == {
            "created": "candidate",
            "skipped": "skipped",
            "postcheck": "failed",
            "error": "failed",
            "authored_bounds": "failed",
            "authored_fits": "candidate",
            "fallback": "candidate",
            "unassigned_archetype": "failed",
            "unassigned_verifier": "failed",
        }[outcome]
    )
    assert not workspace.exists()
    if outcome in {"created", "authored_fits", "fallback"}:
        assert (output / inventory["attempts"][0]["path"] / "task.toml").is_file()
        from ge_core.plugins.skill2env._upstream.task_config import (
            validate_harbor_task_toml,
        )

        config = validate_harbor_task_toml(
            (output / inventory["attempts"][0]["path"] / "task.toml").read_text()
        )
        assert {key: config.metadata[key] for key in realized} == realized
        assert "fallbacks" not in config.metadata and "primary" not in config.metadata
    elif outcome == "authored_bounds":
        assert inventory["attempts"][0]["path"] is None
        assert list(output.iterdir()) == [output / "inventory.json"]


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "individual_bytes",
        "valid_count",
        "individual_count",
        "parent_bytes",
        "parent_count",
        "inventory",
        "link",
        "fifo",
    ],
)
async def test_multi_variant_handoff_keeps_individual_and_parent_bounds(
    tmp_path, monkeypatch, fault
):
    """Audit bounded variants and refuse malformed or oversized handoffs."""
    import os
    import shutil
    from types import SimpleNamespace

    from ge_core.plugins.skill2env import contracts

    request, candidates, root = handoff(
        tmp_path,
        variants=[
            {"variant": 0, "status": "candidate", "path": "task"},
            {"variant": 1, "status": "candidate", "path": "second"},
        ],
    )
    second = candidates / "second"
    shutil.copytree(root, second)
    for task in (root, second):
        with (task / "payload").open("wb") as payload:
            payload.truncate(
                80 * 1024**2
                if fault in {None, "individual_bytes", "parent_bytes"}
                else 1
            )
    if fault == "individual_bytes":
        with (root / "payload").open("r+b") as payload:
            payload.truncate(contracts.MAX_CANDIDATE_BYTES + 1)
    elif fault == "parent_bytes":
        with (candidates / "excess").open("wb") as payload:
            payload.truncate(contracts.MAX_CANDIDATE_BYTES * contracts.MAX_VARIANTS)
    elif fault in {"valid_count", "individual_count", "parent_count"}:
        monkeypatch.setattr(contracts, "MAX_CANDIDATE_FILES", 12)
        monkeypatch.setattr(engine, "MAX_CANDIDATE_FILES", 12, raising=False)
        if fault == "individual_count":
            for index in range(3):
                (root / f"extra-{index}").touch()
        elif fault == "parent_count":
            for index in range(
                12 * contracts.MAX_VARIANTS + contracts.MAX_VARIANTS + 1
            ):
                (candidates / f"extra-{index}").touch()
    elif fault == "inventory":
        inventory = candidates / "inventory.json"
        inventory.write_bytes(inventory.read_bytes() + b" " * 64 * 1024)
    elif fault == "link":
        (candidates / "link").symlink_to(root, target_is_directory=True)
    elif fault == "fifo":
        os.mkfifo(candidates / "pipe")
    calls, writes = [], []

    class ObservedAuditor(Auditor):
        """Expose which candidates cross the audit boundary."""

        def audit(self, task_dir, *, audit_dir):
            """Record the checked path before returning controlled rewards."""
            calls.append(task_dir)
            return super().audit(task_dir, audit_dir=audit_dir)

    class Storage:
        """Observe persistence without reading sparse size-boundary fixtures."""

        async def put_dir_layered(self, task):
            """Record archives only after validation has admitted the candidate."""
            writes.append(task)
            return SimpleNamespace(digest="sha256:" + "d" * 64)

        async def put_bytes(self, data):
            """Return a controlled receipt for an already validated archive."""
            return SimpleNamespace(digest="sha256:" + "e" * 64)

    monkeypatch.setattr(engine, "prepare_task_for_validation", lambda *args: None)
    monkeypatch.setattr(engine, "task_digest", lambda task: "sha256:" + "c" * 64)
    if fault in {"parent_bytes", "parent_count", "inventory", "link", "fifo"}:
        with pytest.raises(ValueError):
            await engine.validate_candidates(
                request, tmp_path, candidates, Storage(), auditor=ObservedAuditor()
            )
        assert calls == writes == []
    else:
        result = await engine.validate_candidates(
            request, tmp_path, candidates, Storage(), auditor=ObservedAuditor()
        )
        individual_failure = fault in {"individual_bytes", "individual_count"}
        expected = [second] if individual_failure else [root, second]
        assert calls == writes == expected
        assert [item.status for item in result.candidates] == (
            ["failed", "retained"] if individual_failure else ["retained", "retained"]
        )
        if individual_failure:
            assert result.candidates[0].evidence_digest is None


@pytest.mark.parametrize("attempts", [[0, 1], [1], [0]])
async def test_validation_honors_requested_variant_cap(tmp_path, attempts):
    """A one-task request admits only variant zero before any Harbor work."""
    request, candidates, _ = handoff(
        tmp_path,
        variants=[{"variant": variant, "status": "skipped"} for variant in attempts],
    )
    request = request.model_copy(
        update={
            "options": request.options.model_copy(update={"max_tasks_per_skill": 1})
        }
    )
    call = engine.validate_candidates(
        request,
        tmp_path,
        candidates,
        LocalFileStorage(tmp_path / "store"),
        auditor=Auditor(),
    )
    if attempts == [0]:
        result = await call
        assert result.candidates[0].status == "skipped"
    else:
        with pytest.raises(ValueError, match="inventory|variants"):
            await call


@pytest.mark.parametrize("growth", [0, 4096])
async def test_finalized_candidate_bounds_precede_storage(
    tmp_path, monkeypatch, growth
):
    """Audit metadata cannot carry a candidate beyond its admitted byte budget."""
    from ge_core.plugins.skill2env import contracts

    request, candidates, root = handoff(tmp_path)
    size = sum(path.stat().st_size for path in root.rglob("*") if path.is_file())
    monkeypatch.setattr(contracts, "MAX_CANDIDATE_BYTES", size + 32)
    monkeypatch.setattr(engine, "prepare_task_for_validation", lambda *args: None)

    class GrowingAuditor(Auditor):
        """Model the audit's task metadata write using real file bytes."""

        def audit(self, task_dir, *, audit_dir):
            """Add bounded or oversized metadata before returning passing rewards."""
            with (task_dir / "task.toml").open("a") as config:
                config.write("\n#" + "x" * growth + "\n")
            return super().audit(task_dir, audit_dir=audit_dir)

    result = await engine.validate_candidates(
        request,
        tmp_path,
        candidates,
        LocalFileStorage(tmp_path / "store"),
        auditor=GrowingAuditor(),
    )
    candidate = result.candidates[0]
    assert candidate.status == ("failed" if growth else "retained")
    assert (candidate.archive_digest is None) == bool(growth)
    assert (candidate.evidence_digest is None) == bool(growth)


async def test_validation_accepts_prefixed_source_fingerprint(tmp_path, monkeypatch):
    """Both accepted wire forms identify the same immutable source bundle."""
    request, candidates, _ = handoff(tmp_path)
    request = request.model_copy(
        update={
            "source": request.source.model_copy(
                update={"bundle_digest": "sha256:" + request.source.bundle_digest}
            )
        }
    )
    inventory = json.loads((candidates / "inventory.json").read_text())
    inventory["source_bundle_digest"] = request.source.bundle_digest
    (candidates / "inventory.json").write_text(json.dumps(inventory))
    monkeypatch.setattr(engine, "prepare_task_for_validation", lambda *args: None)
    result = await engine.validate_candidates(
        request,
        tmp_path,
        candidates,
        LocalFileStorage(tmp_path / "store"),
        auditor=Auditor(),
    )
    assert result.candidates[0].status == "retained"


def test_preparation_disables_separate_verifier_network(tmp_path, monkeypatch):
    """An authored public grader becomes offline before image resolution or trials."""
    from harbor.models.task.config import NetworkMode

    from ge_core.plugins.skill2env._upstream.task_config import (
        validate_harbor_task_toml,
    )

    request, _, root = handoff(tmp_path)
    config = validate_harbor_task_toml((root / "task.toml").read_text())
    assert config.verifier.environment is not None
    config.verifier.environment.network_mode = NetworkMode.PUBLIC
    engine._write_config(root, config)
    resolver = engine.BuildAuditor()
    monkeypatch.setattr(
        resolver,
        "_resolve_bases",
        lambda refs: {ref: "sha256:" + "b" * 64 for ref in refs},
    )
    engine.prepare_task_for_validation(root, request, 0, resolver, ())
    config = validate_harbor_task_toml((root / "task.toml").read_text())
    assert config.verifier.environment.network_mode == NetworkMode.NO_NETWORK
    assert config.verifier.environment.allowed_hosts == []


async def test_variants_share_image_resolution_cache(tmp_path, monkeypatch):
    """Sibling candidates resolve the same tag once despite registry changes."""
    import shutil

    request, candidates, root = handoff(
        tmp_path,
        variants=[
            {"variant": variant, "status": "candidate", "path": f"task{variant}"}
            for variant in range(2)
        ],
    )
    for variant in range(2):
        shutil.copytree(root, candidates / f"task{variant}")
    calls = []

    def resolve(self, reference):
        """Model a mutable registry tag returning different immutable digests."""
        calls.append(reference)
        return "sha256:" + ("b" if len(calls) == 1 else "c") * 64

    monkeypatch.setattr(engine.BuildAuditor, "_resolve_base", resolve)
    result = await engine.validate_candidates(
        request,
        tmp_path,
        candidates,
        LocalFileStorage(tmp_path / "store"),
        auditor=Auditor(),
    )
    assert all(candidate.status == "retained" for candidate in result.candidates)
    assert calls == ["alpine:3.20"]
    for variant in range(2):
        config = (candidates / f"task{variant}" / "task.toml").read_text()
        assert "sha256:" + "b" * 64 in config
        assert "sha256:" + "c" * 64 not in config


@pytest.mark.parametrize("declared", [None, "1000:2000", "missing-user"])
async def test_no_project_creation_keeps_verified_execution_user(
    tmp_path, monkeypatch, declared
):
    """Native ownership follows the built world, and invalid overrides are not saved."""
    from harbor.models.task.config import TaskConfig

    request, candidates, root = handoff(tmp_path)
    write_authoritative_task_toml(
        root,
        task_name="sample",
        bundle=load_skill_bundle(tmp_path / "source"),
        creator_result=CreatorResult(
            "created",
            None,
            None,
            "sample",
            [],
            [],
            "no-network",
            [],
            agent_user=declared,
        ),
    )
    monkeypatch.setattr(
        engine.BuildAuditor,
        "_resolve_bases",
        lambda self, refs: dict.fromkeys(refs, "sha256:" + "b" * 64),
    )
    observed = []

    async def world(task, commit, audit, **kwargs):
        """Return the ordinary builder's effective user without project Git checks."""
        assert commit is None and kwargs.get("comparison_commit") is None
        observed.append(
            TaskConfig.model_validate_toml((task / "task.toml").read_text()).agent.user
        )
        if declared == "missing-user":
            raise ValueError("image has no requested user")
        return declared or "1000:2000"

    monkeypatch.setattr(engine, "verify_project_world", world)
    result = await engine.validate_candidates(
        request,
        tmp_path,
        candidates,
        LocalFileStorage(tmp_path / "store"),
        auditor=Auditor(),
        run_trials=False,
    )
    candidate = result.candidates[0]
    if declared == "missing-user":
        assert candidate.status != "retained" and candidate.evidence_digest is None
    else:
        assert candidate.status == "retained"
        assert (
            TaskConfig.model_validate_toml((root / "task.toml").read_text()).agent.user
            == "1000:2000"
        )
    assert observed == [declared]


@pytest.mark.parametrize("phase", ["planner", "creator"])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("readable_auth", [False, True])
def test_generation_failure_logs_only_safe_classification(
    tmp_path, monkeypatch, caplog, phase, native, readable_auth
):
    """Retain bounded host diagnostics without leaking login values or task content."""
    from ge_core.plugins.skill2env._upstream.generator import GeneratorError

    request, _, _ = handoff(tmp_path)
    secret = "opaque-login-material-1234567890-AbCdEf"
    auth = tmp_path / "auth.json"
    if readable_auth:
        auth.write_text(json.dumps({"tokens": {"access_token": secret}}))
    message = "x" * 10000 + " private-cause " + secret
    failure = (
        GeneratorError(
            "codex_failed",
            message,
            native_output="HTTP 400: unsupported model " + message,
        )
        if native
        else RuntimeError(message)
    )

    class Runner:
        """Fail the requested phase using the same engine exception boundary."""

        def __init__(self, **kwargs):
            """Accept ordinary creator configuration."""

        def prepare(self):
            """Skip Docker in this engine regression."""

        def analyze(self, bundle, **kwargs):
            """Exercise planner fallback when selected."""
            if phase == "planner":
                raise failure
            return []

        def create(self, bundle, **kwargs):
            """Fail the candidate after any planner fallback."""
            raise failure

        def cancel_all(self):
            """No subprocess was started."""

        def close(self):
            """No runtime state was allocated."""

    monkeypatch.setattr(engine, "ContainerizedCodexRunner", Runner)
    output = engine.generate_candidates(
        request, auth, tmp_path, generator_image="pinned-image"
    )
    messages = [r.getMessage() for r in caplog.records if "Skill2Env" in r.getMessage()]
    assert any(f"{phase} failed" in message for message in messages)
    assert all(len(message) <= 4200 for message in messages)
    assert secret not in caplog.text
    assert "private-cause" not in caplog.text
    assert "x" * 100 not in caplog.text
    assert ("codex_failed" if native else "RuntimeError") in caplog.text
    if native:
        assert "http_status=400 classification=unsupported_model" in caplog.text
    else:
        assert "http_status=" not in caplog.text
    inventory = (output / "inventory.json").read_text()
    assert "creation_failed" in inventory
    assert "private-cause" not in inventory
    assert secret not in inventory
