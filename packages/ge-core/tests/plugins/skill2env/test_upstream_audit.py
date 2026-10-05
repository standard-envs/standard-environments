"""Host audits reject incomplete grades and preserve platform-selectable image pins."""

import hashlib
import json
import subprocess
from types import SimpleNamespace

import pytest
from harbor.models.task.config import TaskConfig as HarborTaskConfig
from harbor.models.trial.config import AgentConfig, TaskConfig, TrialConfig
from harbor.models.trial.result import AgentInfo, TrialResult
from harbor.models.verifier.result import VerifierResult

from ge_core.plugins.skill2env._upstream import buildaudit, validation

ERRORS = json.dumps(
    {
        "correctness": {
            "status": "errored",
            "kind": "programmatic",
            "error": "verifier command failed",
            "attempts": 1,
        }
    }
)
RAW_INDEX = (
    json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": "sha256:" + digit * 64,
                    "size": 1024,
                    "platform": {"os": "linux", "architecture": architecture},
                }
                for digit, architecture in [("a", "amd64"), ("b", "arm64")]
            ],
        },
        indent=2,
    )
    + "\n"
)
INDEX_DIGEST = "sha256:" + hashlib.sha256(RAW_INDEX.encode()).hexdigest()
IMAGE_CONFIGS = json.dumps(
    {
        f"linux/{architecture}": {
            "architecture": architecture,
            "os": "linux",
            "config": {},
        }
        for architecture in ("amd64", "arm64")
    }
)


def _lookup_commands(base):
    """Require one raw manifest lookup and one inspection of its exact pinned config."""
    reference = base if "@" in base else f"{base}@{INDEX_DIGEST}"
    return [
        ["buildx", "imagetools", "inspect", "--raw", base],
        ["buildx", "imagetools", "inspect", "--format", "{{json .Image}}", reference],
    ]


def _fake_harbor(monkeypatch, sidecars, rewards):
    """Write Harbor trial artifacts beneath the job's resolved directory."""

    class Job:
        """Expose Harbor's asynchronous job interface without executing containers."""

        @classmethod
        async def create(cls, config):
            """Use a resolved job name that differs from the requested agent name."""
            job = cls()
            job.config = config
            job.job_dir = config.jobs_dir / "resolved-job-name"
            return job

        async def run(self):
            """Return a real trial model with numeric rewards and sidecar evidence."""
            task = self.config.datasets[0].path / self.config.datasets[0].task_names[0]
            trial_name = "candidate__actual-trial"
            trial_dir = self.job_dir / trial_name
            reward_path = trial_dir / "verifier" / "reward.json"
            reward_path.parent.mkdir(parents=True)
            reward_path.write_text(json.dumps(rewards))
            for relative, payload in sidecars.items():
                path = trial_dir / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(payload)
            trial = TrialResult(
                task_name=task.name,
                trial_name=trial_name,
                trial_uri=trial_dir.as_uri(),
                task_id=TaskConfig(path=task).get_task_id(),
                task_checksum="checksum",
                config=TrialConfig(
                    task=TaskConfig(path=task),
                    trial_name=trial_name,
                    trials_dir=self.job_dir,
                    agent=AgentConfig(name=self.config.agents[0].name),
                ),
                agent_info=AgentInfo(name=self.config.agents[0].name, version="test"),
                verifier_result=VerifierResult(rewards=rewards),
                exception_info=None,
            )
            return SimpleNamespace(trial_results=[trial])

    monkeypatch.setattr(buildaudit, "Job", Job)


@pytest.mark.parametrize(
    "agent,rewards", [("oracle", {"reward": 1}), ("nop", {"reward": 0})]
)
@pytest.mark.parametrize(
    "relative,payload,dimension",
    [
        ("verifier/reward-errors.json", ERRORS, "correctness"),
        ("steps/first/verifier/reward-errors.json", ERRORS, "first/correctness"),
        ("steps/last/verifier/reward-errors.json", ERRORS, "last/correctness"),
        ("verifier/reward-errors.json", "not JSON", "__verifier__"),
        ("steps/first/verifier/reward-errors.json", "[]", "first/__verifier__"),
        ("verifier/reward-errors.json", '{"correctness": {}}', "__verifier__"),
    ],
)
def test_harbor_runner_rejects_reward_error_evidence(
    tmp_path, monkeypatch, agent, rewards, relative, payload, dimension
):
    """Surviving numeric dimensions cannot hide root, step, or malformed errors."""
    _fake_harbor(monkeypatch, {relative: payload}, rewards)
    with pytest.raises(buildaudit.BuildAuditError, match=dimension):
        buildaudit.HarborTrialRunner().run(
            tmp_path / "candidate", agent=agent, jobs_dir=tmp_path / "jobs"
        )


@pytest.mark.parametrize("sidecars", [{}, {"verifier/reward-errors.json": "{}"}])
def test_harbor_runner_returns_complete_numeric_grade(tmp_path, monkeypatch, sidecars):
    """Absent and empty sidecars preserve a successful Harbor grade."""
    rewards = {"correctness": 1, "format": 1}
    _fake_harbor(monkeypatch, sidecars, rewards)
    assert (
        buildaudit.HarborTrialRunner().run(
            tmp_path / "candidate", agent="oracle", jobs_dir=tmp_path / "jobs"
        )
        == rewards
    )


@pytest.mark.parametrize("evaluate", [validation.reward_mean, validation.reward_passes])
@pytest.mark.parametrize("invalid", [-0.25, 1.25, pytest.param(10**400, id="huge-int")])
def test_reward_checks_reject_out_of_range_nested_dimensions(evaluate, invalid):
    """Every nested numeric leaf must be in the normalized reward interval."""
    with pytest.raises(ValueError, match=r"\[0, ?1\]"):
        evaluate({"outer": [{"valid": 1}, {"invalid": invalid}]})


def _audit_nop(tmp_path, monkeypatch, reward, threshold):
    """Audit a minimal Harbor task with controlled Oracle and NOP rewards."""
    task = tmp_path / "candidate"
    (task / "environment").mkdir(parents=True)
    (task / "environment" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    (task / "tests").mkdir()
    (task / "tests/Dockerfile").write_text("FROM python:3.12-slim\n")
    (task / "task.toml").write_text(
        HarborTaskConfig(
            metadata={
                "ge": {
                    "image_policy": "on_demand",
                    "build_network": {"mode": "none", "allowed_hosts": []},
                }
            }
        ).model_dump_toml()
    )

    class Runner:
        """Provide deterministic grades without a Harbor container launch."""

        def run(self, task_dir, *, agent, jobs_dir):
            """The Oracle passes while the NOP exposes the tested dimensions."""
            return {"reward": 1} if agent == "oracle" else reward

    auditor = buildaudit.BuildAuditor(
        trial_runner=Runner(), nop_reward_threshold=threshold
    )
    monkeypatch.setattr(
        auditor, "_resolve_bases", lambda bases: {base: INDEX_DIGEST for base in bases}
    )
    return auditor.audit(task, audit_dir=tmp_path / "audit")


@pytest.mark.parametrize(
    "reward,threshold",
    [
        ({"credit": 0.25, "penalty": -0.25}, 0),
        ({"credit": 1.25, "penalty": -1.25}, 0),
        ({"credit": 0, "penalty": -0.25}, 0),
        ({"credit": 5e-324, "empty": 0}, 0),
        ({"credit": 0.2, "empty": 0}, 0.1),
    ],
)
def test_nop_audit_rejects_invalid_or_above_threshold_dimensions(
    tmp_path, monkeypatch, reward, threshold
):
    """Invalid rewards and any dimension above the NOP ceiling reject the task."""
    report = _audit_nop(tmp_path, monkeypatch, reward, threshold)
    assert report.status == "rejected"
    assert report.reason_code == "nop_failed"
    assert report.errors


@pytest.mark.parametrize(
    "reward,threshold",
    [({"correctness": 0, "format": 0}, 0), ({"credit": 0.1, "empty": 0}, 0.1)],
)
def test_nop_audit_accepts_dimensions_at_or_below_explicit_ceiling(
    tmp_path, monkeypatch, reward, threshold
):
    """An explicit threshold permits its configured partial credit per dimension."""
    report = _audit_nop(tmp_path, monkeypatch, reward, threshold)
    assert report.ok
    assert report.nop_reward == reward


def test_multiarch_tag_pins_raw_index_without_losing_from_platform(
    tmp_path, monkeypatch
):
    """Pinning the index preserves Docker's selection for every explicit platform."""
    calls = []

    def inspect(args, **kwargs):
        """Expose exact raw OCI bytes and both platform image configurations."""
        calls.append(args)
        payload = RAW_INDEX if "--raw" in args else IMAGE_CONFIGS
        return subprocess.CompletedProcess(args, 0, payload, "")

    monkeypatch.setattr(buildaudit, "_docker", inspect)
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "FROM --platform=linux/arm64 python:3.12-slim AS arm\n"
        "FROM --platform=linux/amd64 python:3.12-slim AS amd\n"
    )
    auditor = buildaudit.BuildAuditor(registry_attempts=1)
    digests = auditor._resolve_bases(
        buildaudit.external_base_images(dockerfile.read_text())
    )
    buildaudit.pin_dockerfile_digests(dockerfile, digests)
    assert dockerfile.read_text() == (
        f"FROM --platform=linux/arm64 python:3.12-slim@{INDEX_DIGEST} AS arm\n"
        f"FROM --platform=linux/amd64 python:3.12-slim@{INDEX_DIGEST} AS amd\n"
    )
    assert calls == _lookup_commands("python:3.12-slim")
    assert auditor._resolve_bases(["python:3.12-slim"]) == digests
    assert calls == _lookup_commands("python:3.12-slim")


@pytest.mark.parametrize("pinned", [False, True])
def test_registry_transport_failure_retries_before_using_raw_digest(
    monkeypatch, pinned
):
    """Transport retries retain both tag resolution and immutable-pin verification."""
    calls = []
    sleeps = []
    base = "python:3.12-slim" + ("@" + INDEX_DIGEST if pinned else "")

    def inspect(args, **kwargs):
        """Fail twice at the transport boundary before returning exact OCI bytes."""
        calls.append(args)
        if len(calls) < 3:
            raise buildaudit.RegistryResolutionError("registry unavailable")
        payload = RAW_INDEX if "--raw" in args else IMAGE_CONFIGS
        return subprocess.CompletedProcess(args, 0, payload, "")

    monkeypatch.setattr(buildaudit, "_docker", inspect)
    monkeypatch.setattr(buildaudit.time, "sleep", sleeps.append)
    assert (
        buildaudit.BuildAuditor(registry_attempts=3, retry_backoff_sec=1)._resolve_base(
            base
        )
        == INDEX_DIGEST
    )
    raw, config = _lookup_commands(base)
    assert calls == [raw, raw, raw, config]
    assert sleeps == [1, 2]


@pytest.mark.parametrize("payload", ["not JSON", "[]", '{"schemaVersion":1}'])
def test_tag_resolution_refuses_non_schema_two_raw_bytes(monkeypatch, payload):
    """Only parseable schema-two manifest bytes can become an image pin."""
    calls = []

    def inspect(args, **kwargs):
        """Record malformed manifest reads and missing config evidence."""
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, payload, "")

    monkeypatch.setattr(buildaudit, "_docker", inspect)
    with pytest.raises(buildaudit.RegistryResolutionError):
        buildaudit.BuildAuditor(registry_attempts=1)._resolve_base("python:3.12-slim")
    assert calls == [_lookup_commands("python:3.12-slim")[0]]
