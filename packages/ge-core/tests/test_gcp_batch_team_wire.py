"""Hosted team phase data and recovery, without a provider or a running trial."""

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pydantic import ValidationError

from ge_cli_core.team import Experiment
from ge_core.adapters.gcp_batch_runner import GcpBatchRefused
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import (
    SECRET_ENV_NAME,
    BatchPhase,
    PhaseManifest,
    SecretPayload,
    manifest_object,
)
from ge_core.gcp_batch.runner import (
    PhaseSetupError,
    _build_spec,
    _load_secret_from_env,
    run_phase,
)
from ge_core.gcp_batch.testing import DIGEST, PROJECT, REGION, Harness
from ge_core.harbor.team_contract import team_execution_contracts
from ge_core.ports.runner import JobSpec, RuntimeState, TeamExecutionDescriptor

JOB = UUID(int=7)


def _descriptor() -> TeamExecutionDescriptor:
    """Freeze two seats, including one whose model may start later."""
    (contract,) = team_execution_contracts(
        {
            "members": [
                {"name": "lead", "cli": "codex"},
                {"name": "worker", "cli": "codex", "start": "on_message"},
            ]
        },
        Experiment(),
        contract_id=UUID(int=4),
        task_digest=DIGEST,
        package_fingerprint="b" * 64,
    )
    return contract.descriptor()


@pytest.mark.parametrize("stored", [True, False], ids=["row", "external-ref"])
async def test_recovery_preserves_team_descriptor(tmp_path: Path, stored: bool) -> None:
    """A recovered preparation claim must keep the contract and its reader version."""
    h = Harness(tmp_path)
    descriptor = _descriptor().model_dump(mode="json")
    data = GcpBatchHandle(
        job_id=JOB,
        project=PROJECT,
        region=REGION,
        bucket="proj-batch",
        agent=PhaseRecord(runner_preparation_held_at=h.now),
        graded_in_place=True,
    ).model_dump(mode="json")
    raw = json.dumps(data | {"schema_version": 10, "team_execution": descriptor})
    if stored:
        h.handles.rows[JOB] = raw
    state = await h.runner.runtime_state(JOB, external_ref=None if stored else raw)
    assert state is RuntimeState.ACTIVE
    if stored:
        handle = await h.runner.read_handle(JOB)
        assert handle and handle.external_ref
        raw = handle.external_ref
    claimed = json.loads(h.runner.claim_preparation_slot(raw, h.now))
    assert claimed["schema_version"] == 10
    assert claimed["team_execution"] == descriptor
    assert claimed["agent"]["runner_preparation_slot_acquired_at"] is not None


@pytest.mark.parametrize(
    "kind,expected",
    [
        (
            "ordinary",
            "a49a114fcfc08bc4d59d46d526675ca4a75895939a0b2ce432eea2182881b200",
        ),
        ("steps", "e96419d0d17c2c2991274c43add52665413e4c8aac377cd853073ef2ff36b971"),
        (
            "team-agent",
            "abd56571f461e522df6053a769a0755a917c7eb8b37bb61cd9d3fdeb89daa2b4",
        ),
    ],
)
async def test_legacy_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, expected: str
) -> None:
    """Pin a50539bab's bytes for the spec, both handle forms, secret and manifests."""
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files",
        AsyncMock(
            return_value={"task.toml": b"[environment]\ncpus = 2\nmemory_mb = 4096\n"}
        ),
    )
    h = Harness(tmp_path)
    h.bundle_root = Path("/bundles")
    spec = h.spec(JOB)
    if kind == "steps":
        spec.environment_kwargs["graded_in_place"] = True
    if kind == "team-agent":
        spec.harbor_job_config["agents"] = [
            {"name": "team-agent", "kwargs": {"harness": "codex"}}
        ]
    result = await h.runner.submit(spec)
    chunks = [
        spec.model_dump_json().encode(),
        (result.external_ref or "").encode(),
        h.handles.rows[JOB].encode(),
        *h.secrets.payloads.values(),
    ]
    for phase in BatchPhase if kind == "ordinary" else [BatchPhase.AGENT]:
        chunks.append(await h.named.read(manifest_object(JOB, phase)))
    assert hashlib.sha256(b"\n".join(chunks)).hexdigest() == expected


def _config() -> dict[str, Any]:
    """A single task already rewritten to its CAS reference."""
    return {
        "tasks": [{"path": f"cas:{DIGEST}"}],
        "agents": [{"name": "team-harness"}],
        "n_attempts": 1,
    }


def _manifest_data() -> dict[str, Any]:
    """A versioned public phase bound to one task and attempt."""
    return {
        "schema_version": 2,
        "job_id": str(JOB),
        "phase": "agent",
        "harbor_job_config": _config(),
        "task_archive_digests": [DIGEST],
        "task_cas": {"bucket": "proj-cas", "project": PROJECT},
        "tree_cas": {"bucket": "proj-cas", "project": PROJECT},
        "team_execution": _descriptor().model_dump(mode="json"),
        "n_concurrent_trials": 1,
    }


def _secret_data() -> dict[str, Any]:
    """A dedicated judge and two separately addressed model grants."""
    return {
        "judge_credential": {"env": {"KEY": "marker-judge"}},
        "team_roles": {
            "schema_version": 1,
            "job_id": str(JOB),
            "contract_digest": _descriptor().contract_digest,
            "seats": {
                "lead": {"credential": {"env": {"KEY": "marker-lead"}}},
                "worker": {
                    "gateway_runtime": {
                        "key": "marker-worker",
                        "base_url": "https://example.org",
                    }
                },
            },
        },
    }


@pytest.mark.parametrize(
    "codec,fixture",
    [(PhaseManifest, _manifest_data), (SecretPayload, _secret_data)],
)
def test_team_wire_reader(codec: Any, fixture: Any) -> None:
    """Reject readers that discard a team descriptor or a seat binding."""
    data = fixture()
    try:
        decoded = codec.model_validate_json(json.dumps(data))
    except ValidationError:
        pytest.fail("reader rejected the supported team wire format")
    wire = json.loads(decoded.model_dump_json())
    if codec is PhaseManifest:
        assert wire["team_execution"] == data["team_execution"]
    else:
        assert (
            wire["team_roles"]["seats"]["worker"]["gateway_runtime"]["key"]
            == "marker-worker"
        )
        assert wire["judge_credential"]["env"]["KEY"] == "marker-judge"
    assert "marker-" not in repr(decoded)


def _spec() -> JobSpec:
    """Construct the trusted port input independently of the wire codecs."""
    return JobSpec.model_validate(
        dict(
            job_id=JOB,
            harbor_job_config=_config(),
            team_execution=_descriptor(),
            **_secret_data(),
        )
    )


def test_absent_seat_binding_preserves_private_bytes() -> None:
    """Pin the agent secret from 99211bf99, including its credential-only grant."""
    raw = SecretPayload.for_phase(_spec(), BatchPhase.AGENT).model_dump_json()
    assert hashlib.sha256(raw.encode()).hexdigest() == (
        "e55117369edbe0c190ca8a2c5ce5bf76c90bb3e261ea481e3cfd06eef3ccfa0c"
    )


def _bound_secret() -> dict[str, Any]:
    """Give the lead a native key with an exact client model."""
    data = _secret_data()
    data["team_roles"]["seats"]["lead"] = {
        "credential": {
            "env": {"OPENAI_API_KEY": "marker-lead"},
            "source": "byo_api_key",
        },
        "binding": {
            "protocol": "responses",
            "channel_kind": "direct",
            "allowed_model": "gpt-6-luna",
            "served_model": "gpt-6-luna",
            "upstream_base": "https://api.openai.com",
            "auth_mode": "bearer",
            "model_pricing": None,
        },
    }
    return data


def test_seat_binding_survives_only_the_private_agent_round_trip() -> None:
    """Preserve transport on the VM while withholding it from the grader and job."""
    data = _bound_secret()
    try:
        secret = _load_secret_from_env({SECRET_ENV_NAME: json.dumps(data)})
    except PhaseSetupError:
        pytest.fail("the agent reader rejected the bound grant")
    spec = _build_spec(
        PhaseManifest.model_validate(_manifest_data()), _config(), secret
    )
    assert spec.team_roles is not None
    seat = spec.team_roles.seats["lead"]
    assert "gpt-6-luna" not in repr(seat) + spec.model_dump_json()
    agent = SecretPayload.for_phase(spec, BatchPhase.AGENT)
    wire = json.loads(agent.model_dump_json())
    assert (
        wire["team_roles"]["seats"]["lead"]["binding"]
        == data["team_roles"]["seats"]["lead"]["binding"]
    )
    grader = SecretPayload.for_phase(spec, BatchPhase.GRADER)
    assert "team_roles" not in grader.model_dump()
    assert "marker-lead" not in grader.model_dump_json()
    assert "marker-judge" in grader.model_dump_json()


@pytest.mark.parametrize(
    "change",
    [
        {"upstream_base": "http://api.openai.com"},
        {"upstream_base": "https://marker-secret@api.openai.com"},
        {"upstream_base": "https://api.openai.com?key=marker-secret"},
        {"upstream_base": "https://api.openai.com/v1"},
        {"upstream_base": "https://api.openai.com/"},
        {"served_model": "other"},
        {"protocol": "unknown"},
        {"auth_mode": "provider"},
        {"channel_kind": "byok"},
        {"model_pricing": {"input": True, "output": 1}},
        {"model_pricing": {"input": -1, "output": 1}},
        {"model_pricing": {"output": 1}},
        {"secret_material": "marker-secret"},
    ],
)
def test_invalid_seat_binding_is_private(change: dict[str, Any]) -> None:
    """Never echo a broken grant or its credentials in setup errors."""
    data = _bound_secret()
    data["team_roles"]["seats"]["lead"]["binding"].update(change)
    with pytest.raises(PhaseSetupError) as failure:
        _load_secret_from_env({SECRET_ENV_NAME: json.dumps(data)})
    assert "marker-" not in str(failure.value)
    assert "lead" not in str(failure.value)


def test_team_projection_and_vm_reconstruction(tmp_path: Path) -> None:
    """Recover both private grants without publishing either seat's authority."""
    spec = _spec()
    runner = Harness(tmp_path).runner
    manifest = runner._phase_manifest(spec, BatchPhase.AGENT, _config(), [DIGEST], {})
    public = manifest.model_dump_json()
    assert json.loads(public)["schema_version"] == 2
    assert "marker-" not in public
    assert "team_roles" not in public
    assert "marker-lead" not in spec.model_dump_json()
    payload = SecretPayload.for_phase(spec, BatchPhase.AGENT)
    decoded = _load_secret_from_env({SECRET_ENV_NAME: payload.model_dump_json()})
    recovered = _build_spec(
        PhaseManifest.model_validate_json(public), _config(), decoded
    )
    assert recovered.team_execution == _descriptor()
    assert recovered.extra_env == {}
    assert recovered.credential is None and recovered.gateway_runtime is None
    assert recovered.judge_credential and recovered.judge_credential.env == {
        "KEY": "marker-judge"
    }
    roles = recovered.team_roles
    assert roles is not None
    lead, worker = roles.seats["lead"], roles.seats["worker"]
    assert lead.credential and lead.credential.env == {"KEY": "marker-lead"}
    assert worker.gateway_runtime and worker.gateway_runtime.key == "marker-worker"
    for obj in (spec, recovered, roles, lead, worker, decoded):
        assert "marker-" not in repr(obj) + str(obj)
    assert (
        SecretPayload.for_phase(recovered, BatchPhase.AGENT).model_dump_json()
        == payload.model_dump_json()
    )


def test_grader_receives_only_judge(tmp_path: Path) -> None:
    """Neither a regrade manifest nor the secret delivered to its VM carries seats."""
    spec = _spec()
    spec.litellm_key = "marker-shared"
    runner = Harness(tmp_path).runner
    config = runner._grader_config(spec.harbor_job_config)
    manifest = runner._phase_manifest(spec, BatchPhase.GRADER, config, [DIGEST], {})
    payload = SecretPayload.for_phase(spec, BatchPhase.GRADER)
    assert "team_execution" not in manifest.model_dump()
    assert "agents" not in manifest.harbor_job_config
    assert "team_roles" not in payload.model_dump()
    assert payload.model_dump_json().count("marker-") == 1
    grader = _build_spec(manifest, config, payload)
    assert grader.team_execution is None and grader.team_roles is None
    assert grader.judge_credential and grader.judge_credential.env == {
        "KEY": "marker-judge"
    }
    with pytest.raises(PhaseSetupError, match="credentials"):
        _build_spec(manifest, config, SecretPayload.model_validate(_secret_data()))


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": 1},
        {"schema_version": 3},
        {"schema_version": 2.0},
        {"phase": "grader"},
        {"team_execution": None},
        {"task_archive_digests": ["sha256:" + "f" * 64]},
        {"source_job_id": str(UUID(int=9))},
        {"n_concurrent_trials": 2},
    ],
)
def test_reject_incompatible_team_manifest(change: dict[str, Any]) -> None:
    """A team phase cannot degrade to a legacy or grader phase."""
    with pytest.raises(ValidationError):
        PhaseManifest.model_validate_json(json.dumps(_manifest_data() | change))


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"contract_digest": "marker-corrupt"},
        {"seats": {"lead": {}}},
        {"seats": {"lead": {"credential": {}}}},
        {"seats": {"lead": {"gateway_runtime": {"key": "marker-orphan"}}}},
        {"seats": {"": {"credential": {"env": {"KEY": "marker-empty-name"}}}}},
        {
            "seats": {
                "lead": {
                    "credential": {"env": {"KEY": "marker-conflict"}},
                    "gateway_runtime": {
                        "key": "marker-duplicate",
                        "base_url": "https://example.org",
                    },
                }
            }
        },
    ],
)
def test_bad_grants_fail_without_logging_input(
    change: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Fail before Harbor can see partial credentials or log validation input."""
    data = _secret_data()
    data["team_roles"].update(change)
    for raw in (json.dumps(data), '{"team_roles":"marker-truncated"'):
        env = {SECRET_ENV_NAME: raw}
        with pytest.raises(PhaseSetupError) as caught:
            _load_secret_from_env(env)
        assert not env
        assert "marker-" not in repr(caught.value) + caplog.text


@pytest.mark.parametrize(
    "broken", ["missing", "orphan", "job", "digest", "extra", "shared"]
)
def test_crossed_phase_inputs_fail_in_both_directions(broken: str) -> None:
    """A private payload from another attempt must never override the public target."""
    data = _secret_data()
    roles = data["team_roles"]
    manifest_data = _manifest_data()
    if broken == "missing":
        del data["team_roles"]
    elif broken == "orphan":
        del manifest_data["team_execution"]
        manifest_data["schema_version"] = 1
    elif broken == "job":
        roles["job_id"] = str(UUID(int=8))
    elif broken == "digest":
        roles["contract_digest"] = "sha256:" + "e" * 64
    elif broken == "extra":
        roles["seats"]["third"] = roles["seats"]["lead"]
    elif broken == "shared":
        data["litellm_key"] = "marker-shared"
    manifest = PhaseManifest.model_validate(manifest_data)
    secret = SecretPayload.model_validate(data)
    with pytest.raises(PhaseSetupError, match="credentials"):
        _build_spec(manifest, _config(), secret)
    spec = JobSpec.model_validate(
        dict(
            job_id=JOB,
            harbor_job_config=_config(),
            team_execution=manifest.team_execution,
            **data,
        )
    )
    with pytest.raises(ValueError, match="credentials"):
        SecretPayload.for_phase(spec, BatchPhase.AGENT)


def _handle() -> GcpBatchHandle:
    """A Deciding handle with no Batch job yet."""
    return GcpBatchHandle(
        schema_version=10,
        job_id=JOB,
        team_execution=_descriptor(),
        project=PROJECT,
        region=REGION,
        bucket="proj-batch",
        agent=PhaseRecord(),
        graded_in_place=True,
    )


async def test_fresh_and_recovered_team_cannot_launch(tmp_path: Path) -> None:
    """Even a valid recovered descriptor cannot enter ordinary VM placement."""
    h = Harness(tmp_path)
    spec = _spec()
    spec.environment_kwargs = h.spec().environment_kwargs
    with pytest.raises(GcpBatchRefused, match="not enabled"):
        await h.runner.submit(spec)
    assert not h.handles.rows and not h.secrets.ensure_calls
    await h.runner._write_handle(_handle())
    adopted = await h.runner.submit(spec)
    assert adopted.external_ref
    assert "marker-" not in adopted.external_ref + h.handles.rows[JOB]
    with pytest.raises(GcpBatchRefused, match="not enabled"):
        await h.runner.status(adopted)
    assert not h.batch.requests
    await h.named.write(
        manifest_object(JOB, BatchPhase.AGENT), json.dumps(_manifest_data()).encode()
    )
    with pytest.raises(PhaseSetupError, match="not enabled"):
        await run_phase(
            job_id=JOB,
            phase=BatchPhase.AGENT,
            named=h.named,
            task_cas_for=lambda _: pytest.fail("accessed task storage"),
            work=tmp_path,
            secret=SecretPayload.model_validate(_secret_data()),
        )


@pytest.mark.parametrize(
    "broken",
    [
        "json",
        "future",
        "missing",
        "old",
        "grader",
        "in-place",
        "contract",
        "seat-count",
    ],
)
async def test_invalid_team_handle_stays_unmodified(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, broken: str
) -> None:
    """An unreadable row must not become an absent handle or leak parser inputs."""
    h = Harness(tmp_path)
    data = _handle().model_dump(mode="json")
    if broken == "future":
        data["schema_version"] = 11
    elif broken == "missing":
        del data["team_execution"]
    elif broken == "old":
        data["schema_version"] = 9
    elif broken == "grader":
        data["phase"] = "grader"
    elif broken == "in-place":
        data["graded_in_place"] = False
    elif broken == "contract":
        data["team_execution"]["schema_version"] = "marker-unknown"
    elif broken == "seat-count":
        del data["team_execution"]["seat_count"]
    raw = json.dumps(data) if broken != "json" else '{"marker-invalid"'
    h.handles.rows[JOB] = raw
    with pytest.raises(GcpBatchRefused) as caught:
        await h.runner.read_handle(JOB)
    assert await h.runner.runtime_state(JOB) is RuntimeState.UNKNOWN
    assert h.handles.rows == {JOB: raw}
    h.handles.rows.clear()
    assert await h.runner.runtime_state(JOB, external_ref=raw) is RuntimeState.UNKNOWN
    assert "marker-" not in caplog.text + repr(caught.value)


@pytest.mark.parametrize(
    "model", [JobSpec, GcpBatchHandle, PhaseManifest, SecretPayload]
)
def test_corrupt_wire_input_does_not_echo_values(model: Any) -> None:
    """Even a direct validation error must withhold untrusted input values."""
    if model is GcpBatchHandle:
        data = _handle().model_dump(mode="json")
    elif model is PhaseManifest:
        data = _manifest_data()
    else:
        data = _secret_data()
        if model is JobSpec:
            data.update(job_id=str(JOB), harbor_job_config=_config())
    if "team_execution" in data:
        data["team_execution"]["contract_digest"] = "marker-failed"
    else:
        data["team_roles"]["contract_digest"] = "marker-failed"
    with pytest.raises(ValidationError) as caught:
        model.model_validate_json(json.dumps(data))
    assert "marker-" not in repr(caught.value) + str(caught.value)


def test_unexpected_role_metadata_cannot_leak_in_vm_errors() -> None:
    """Do not copy unknown role or seat identifiers into the VM log."""
    raw = json.dumps(_secret_data() | {"marker-private": "marker-value"})
    with pytest.raises(PhaseSetupError) as caught:
        _load_secret_from_env({SECRET_ENV_NAME: raw})
    assert "marker-" not in str(caught.value)


@pytest.mark.parametrize("gateway", [True, False])
def test_hosted_job_dump_excludes_the_judge_as_well_as_seats(gateway: bool) -> None:
    """The private phase codec still carries the judge that public job dumps omit."""
    from ge_core.ports.gateway_route import GatewayRuntime

    spec = _spec()
    if gateway:
        spec.judge_credential = None
        spec.judge_gateway_runtime = GatewayRuntime(
            key="marker-judge", base_url="https://gw.example"
        )
    assert (
        "marker-judge"
        in SecretPayload.for_phase(spec, BatchPhase.AGENT).model_dump_json()
    )
    assert "marker-" not in spec.model_dump_json()
    assert "marker-" not in str(spec.model_dump())


def test_local_channels_keep_seats_out_of_verifier_and_child(tmp_path: Path) -> None:
    """Local channel construction only exposes the independent judge to the verifier."""
    from ge_core.adapters.local_runner import LocalHarborRunner

    spec = _spec()
    runner = LocalHarborRunner(tmp_path, harbor_bin="true", environment="docker")
    agent, verifier = runner._credential_channels(spec, tmp_path)
    assert verifier.env["KEY"] == "marker-judge"
    assert "marker-" not in str(agent.env)
    assert "marker-lead" not in str(verifier.env)
    assert "marker-worker" not in str(verifier.env)
    assert spec.extra_env == {}
    assert not list(tmp_path.rglob("*"))


@pytest.mark.parametrize("mixed", [False, True])
def test_seat_provenance_survives_private_phase_roundtrip(
    tmp_path: Path, mixed: bool
) -> None:
    """A sign-in retains its tier with a keyed judge or a second, keyed seat."""
    from ge_core.models.market import CredentialSource

    spec = _spec()
    assert spec.team_roles and spec.judge_credential
    spec.judge_credential.source = CredentialSource.BYO_API_KEY
    lead = spec.team_roles.seats["lead"].credential
    assert lead
    lead.source = CredentialSource.BYO_OAUTH
    if not mixed:
        spec.team_roles.seats["worker"] = spec.team_roles.seats["lead"].model_copy(
            deep=True
        )
    manifest = Harness(tmp_path).runner._phase_manifest(
        spec, BatchPhase.AGENT, _config(), [DIGEST], {}
    )
    payload = SecretPayload.for_phase(spec, BatchPhase.AGENT)
    restored = _build_spec(
        manifest,
        _config(),
        SecretPayload.model_validate_json(payload.model_dump_json()),
    )
    assert restored.credential_source is CredentialSource.BYO_OAUTH


def test_script_only_provenance_uses_the_judge_when_present() -> None:
    """Scripts alone establish no payment tier."""
    from ge_core.models.market import CredentialSource

    spec = _spec()
    assert spec.team_roles and spec.judge_credential
    spec.team_roles.seats.clear()
    spec.judge_credential.source = CredentialSource.BYO_OAUTH
    assert spec.credential_source is CredentialSource.BYO_OAUTH
    spec.judge_credential = None
    assert spec.credential_source is CredentialSource.UNKNOWN


@pytest.mark.parametrize(
    "outcome", ["success", "missing", "failed", "spot", "cancel", "early", "regrade"]
)
async def test_installed_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """A single VM owns grading, including settlement after a duplicate notification."""
    from ge_core.gcp_batch.client import GoogleBatchClient
    from ge_core.gcp_batch.testing import batch_settings
    from ge_core.ports.runner import RunStatus

    settings = batch_settings(
        team_operator=dict(
            contract_id=str(UUID(int=4)),
            image="registry.example/operator@sha256:" + "d" * 64,
            agent="example:Agent",
            environment="example:Environment",
            verifier="example:Verifier",
        )
    )
    h = Harness(tmp_path, settings)
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files",
        AsyncMock(
            return_value={"task.toml": b"[environment]\ncpus=2\nmemory_mb=4096\n"}
        ),
    )
    spec = _spec()
    spec.environment = "gcpbatch"
    spec.environment_kwargs = h.spec(provisioning_model="SPOT").environment_kwargs
    spec.harbor_job_config["tasks"] = h.spec().harbor_job_config["tasks"]
    spec.harbor_job_config["credential_run_seconds"] = 123
    phase = BatchPhase.AGENT
    if outcome == "regrade":
        phase = BatchPhase.GRADER
        spec.team_roles = spec.team_execution = None
        spec.team_regrade = True
        spec.harbor_job_config.pop("agents")
        spec.harbor_job_config["source_jobs"] = [
            {
                "action": "regrade",
                "type": "cas",
                "path": f"cas:{DIGEST}:{UUID(int=9)}",
                "trial": "selected",
            }
        ]
    else:
        [contract] = team_execution_contracts(
            {
                "members": [
                    {"name": "lead", "cli": "codex"},
                    {"name": "worker", "cli": "codex", "start": "on_message"},
                ]
            },
            Experiment(),
            contract_id=UUID(int=4),
            task_digest=DIGEST,
            package_fingerprint="b" * 64,
        )
        spec = spec.model_copy(update={"team_contract": contract.canonical_bytes()})
    handle = await h.runner.submit(spec)
    if outcome == "early":
        await h.runner.cancel(handle)
        assert not h.batch.requests and len(h.secrets.deleted) == 1
        return
    running = await h.runner.status(handle)
    [request] = h.batch.requests
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    task = client._build(request).task_groups[0].task_spec
    assert task.max_retry_count == 0 and not task.lifecycle_policies
    raw = await h.named.read(manifest_object(JOB, phase))
    public = raw.decode() + h.handles.rows[JOB]
    assert "marker-" not in public and "example:Verifier" not in public
    manifest = PhaseManifest.model_validate_json(raw)
    assert manifest.n_concurrent_trials == 1
    assert "credential_run_seconds" not in manifest.harbor_job_config
    [private] = h.secrets.payloads.values()
    assert b"marker-judge" in private and b"example:Verifier" in private
    assert (b"marker-lead" in private) == (phase is BatchPhase.AGENT)
    assert ("team_execution" in manifest.model_dump()) == (phase is BatchPhase.AGENT)
    [name] = h.batch.jobs
    if outcome == "cancel":
        await h.runner.cancel(running)
        h.batch.set_state(name, "CANCELLED")
        expected = RunStatus.CANCELLED
    elif outcome in {"failed", "spot"}:
        h.batch.set_state(name, "FAILED")
        check = AsyncMock(return_value=outcome == "spot")
        monkeypatch.setattr(h.batch, "spot_preempted", check, raising=False)
        expected = RunStatus.FAILED
    else:
        if outcome != "missing":
            await h.ship_done(JOB, phase)
        h.batch.set_state(name, "SUCCEEDED")
        expected = RunStatus.FAILED if outcome == "missing" else RunStatus.SUCCEEDED
    for _ in range(2):
        result = await h.runner.status(running)
        assert result.status is expected
        if outcome == "spot":
            assert (
                result.failure_reason == "spot_preempted" and result.failure_retryable
            )
        elif outcome == "failed":
            assert result.failure_retryable is False
    if outcome in {"failed", "spot"}:
        check.assert_awaited_once()
    assert len(h.secrets.deleted) == 1 and len(h.batch.requests) == 1


@pytest.mark.parametrize("regrade", [True, False])
async def test_installed_vm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, regrade: bool
) -> None:
    """Resolve trusted entry points and create the phase’s own role files."""
    from ge_core.gcp_batch.manifest import (
        SOURCE_PATH_PLACEHOLDER,
        InstalledTeamOperator,
        OperatorApproval,
    )
    from ge_core.gcp_batch.operator_exec import operator_container
    from ge_core.gcp_batch.runner import HostedTeamImage, resolve_job_config

    runner = "registry.example/runner@sha256:" + "a" * 64
    installed = InstalledTeamOperator(
        contract_id=UUID(int=4),
        image="registry.example/operator@sha256:" + "b" * 64,
        agent="example:Agent",
        environment="example:Environment",
        verifier="example:Verifier",
    )
    data = _manifest_data()
    secret = SecretPayload.model_validate(_secret_data())
    raw = None
    if regrade:
        data.update(
            schema_version=3,
            team_execution=None,
            team_regrade=dict(contract_id=str(UUID(int=4)), task_digest=DIGEST),
            phase="grader",
            source_job_id=str(UUID(int=9)),
            source_output_digest=DIGEST,
            source_trial_name="chosen",
            harbor_job_config={
                "tasks": _config()["tasks"],
                "source_jobs": [
                    {
                        "type": "local",
                        "action": "regrade",
                        "path": SOURCE_PATH_PLACEHOLDER,
                    }
                ],
            },
        )
        secret.team_roles = None
    else:
        [contract] = team_execution_contracts(
            {
                "members": [
                    {"name": "lead", "cli": "codex"},
                    {"name": "worker", "cli": "codex", "start": "on_message"},
                ]
            },
            Experiment(),
            contract_id=UUID(int=4),
            task_digest=DIGEST,
            package_fingerprint="b" * 64,
        )
        raw = contract.canonical_bytes()
    manifest = PhaseManifest.model_validate(data)
    approval = OperatorApproval(
        installed=installed,
        runner_image=runner,
        manifest_digest=manifest.digest(),
        contract=raw,
    )
    secret.approval = approval
    named = AsyncMock()
    named.read.return_value = manifest.model_dump_json().encode()
    options: dict[str, Any] = dict(
        job_id=JOB,
        phase=manifest.phase,
        named=named,
        task_cas_for=lambda _: (_ for _ in ()).throw(LookupError("approved")),
        work=tmp_path,
        secret=secret,
        runner_image=runner,
    )
    with pytest.raises(LookupError, match="approved"):
        await run_phase(**options)
    manifest.extra_env["EXTRA"] = "unauthorized"
    named.read.return_value = manifest.model_dump_json().encode()
    with pytest.raises(PhaseSetupError):
        await run_phase(**options)
    manifest.extra_env.clear()
    config = resolve_job_config(
        manifest, bundle_root=tmp_path / "bundles", source_root=tmp_path / "source"
    )
    spec = _build_spec(manifest, config, secret)
    docker = AsyncMock(side_effect=["a" * 64, ""])
    monkeypatch.setattr("ge_core.gcp_batch.operator_exec._docker", docker)
    async with operator_container(
        tmp_path, approval.bind(manifest), spec, HostedTeamImage("local", {})
    ) as launch:
        rendered = launch.config(spec)
        assert rendered["environment"]["import_path"] == "example:Environment"
        assert rendered["verifier"]["import_path"] == "example:Verifier"
        inputs = tmp_path / f".operator-{JOB}" / "inputs"
        assert "marker-judge" in (inputs / "judge.json").read_text()
        assert "marker-lead" not in (inputs / "judge.json").read_text()
        if regrade:
            assert not (inputs / "seats.json").exists()
            assert "agents" not in rendered
            assert rendered["source_jobs"] == config["source_jobs"]
            assert (
                f"type=bind,src={tmp_path}/source,dst={tmp_path}/source,readonly"
                in docker.await_args_list[0].args
            )
        else:
            assert "marker-lead" in (inputs / "seats.json").read_text()
            assert rendered["agents"] == [
                {"name": "team-harness", "import_path": "example:Agent"}
            ]
            assert (
                json.loads((inputs / "request.json").read_text())["contract"]["seats"][
                    "worker"
                ]["start"]
                == "on_message"
            )


@pytest.mark.parametrize("code", [1, 50001])
async def test_operator_spot_exit_code(code: int) -> None:
    """Trust a structured event on the provider's actual task group."""
    from unittest.mock import Mock

    from google.cloud import batch_v1

    from ge_core.gcp_batch.client import GoogleBatchClient, _view

    group = "projects/project/locations/region/jobs/failed/taskGroups/group01"
    view = _view(
        batch_v1.Job(task_groups=[{"name": group}], status={"state": "FAILED"})
    )
    assert view.task_group == group
    task = batch_v1.Task(
        status={
            "status_events": [
                {"description": "50001"},
                {"task_execution": {"exit_code": code}},
            ]
        }
    )
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    mock = Mock()
    client._client = mock
    mock.get_task.return_value = task
    assert await client.spot_preempted(view.task_group) == (code == 50001)
    mock.get_task.assert_called_once_with(name=group + "/tasks/0")
