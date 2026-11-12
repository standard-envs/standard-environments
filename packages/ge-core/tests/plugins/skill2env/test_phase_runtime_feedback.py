"""Phase runtime bounds handoffs and validates host-owned network authority."""

import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_core.gcp_batch import runner as batch_runner
from ge_core.harbor.image_sources import ImageSourceError
from ge_core.plugins.skill2env import contracts, engine, runtime
from ge_core.plugins.skill2env.contracts import (
    GenerationInput,
    GenerationResult,
    SkillSource,
)
from ge_core.plugins.skill2env.gcp_runner import SECRET_ENV


@pytest.fixture
def phase_probe(tmp_path, monkeypatch):
    """Run real phase control flow with observable cloud, Docker and creator fakes."""
    request = GenerationInput(
        job_id=uuid4(),
        owner_id="owner",
        source=SkillSource(
            source_kind="upload",
            skill_path="sample",
            name="sample",
            manifest_digest="sha256:" + "a" * 64,
            bundle_digest="b" * 64,
            file_count=1,
            size_bytes=1,
        ),
    )
    probe = SimpleNamespace(
        request=request, events=[], prefixes=[], policies=[], archive=b"", written={}
    )
    policy = {
        "egress_sidecar_image": "registry.example.com/sidecar@sha256:" + "c" * 64,
        "allowed_hosts": [],
        "build_allowed_hosts": [],
        "cpus": 8,
        "memory_mb": 16384,
        "max_parallel_workers": 4,
        "codex_image": "codex",
    }
    probe.policy = policy
    original_write_text = Path.write_text

    def write_text(path, *args, **kwargs):
        """Observe usable credential writes before the phase finally removes them."""
        if path.name == "auth.json":
            probe.events.append("credential_write")
        return original_write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)
    for key in (
        "GE_SKILL2ENV_BUCKET",
        "GE_SKILL2ENV_PROJECT",
        "GE_SKILL2ENV_CAS_BUCKET",
        "GE_SKILL2ENV_CAS_PROJECT",
    ):
        monkeypatch.setenv(key, "fixture")

    class Named:
        """Expose bounded candidate reads separately from frozen control reads."""

        def __init__(self, *args, **kwargs):
            """Accept cloud channel construction without contacting GCS."""

        async def read(self, name):
            """Read the production request or detect an unbounded candidate read."""
            if name.endswith("candidates.tar.gz"):
                probe.events.append("unbounded_read")
                return probe.archive
            return request.model_dump_json().encode()

        async def read_prefix(self, name, max_bytes):
            """Return at most the requested candidate prefix."""
            assert name.endswith("candidates.tar.gz")
            probe.prefixes.append(max_bytes)
            return probe.archive[:max_bytes]

        async def write(self, name, data):
            """Capture receipt and artifact writes without external publication."""
            probe.written[name] = data

        async def close(self):
            """Close the fake named-object channel."""

    class Network:
        """Capture validated network policy before any creator runs."""

        owner = "fixture-netns"

        def __init__(self, name, root, policy):
            """Retain the policy supplied at the real network boundary."""
            probe.policies.append(policy)

        async def start(self, command):
            """Record network activation without running containers."""
            probe.events.append("network_start")

        async def close(self, command):
            """Close the fake creator network."""

        def proxy_environment(self):
            """Keep fake creator proxy state free of ambient credentials."""
            return {}

        def container_environment(self):
            """The creator's variables: none, as above."""
            return {}

    async def close_storage():
        """Close the fake content-addressed channel."""

    async def materialise(*args):
        """Supply a frozen local source tree without cloud credentials."""
        source = tmp_path / "source"
        source.mkdir(exist_ok=True)
        return source

    async def docker(*args, **kwargs):
        """Capture trusted host Docker calls without starting containers."""
        probe.events.append(args)
        return ""

    def create(request, auth, work, *args, **kwargs):
        """Observe usable private creator credentials only after policy validation."""
        assert auth.read_text() == "{}"
        probe.events.append("creator")
        root = work / "candidates"
        root.mkdir()
        (root / "inventory.json").write_text("{}")
        return root

    async def validate(request, work, candidates, storage, **kwargs):
        """Return a bound validation receipt without Harbor infrastructure."""
        assert kwargs["run_trials"] == (request.revalidate_task_id is not None)
        probe.events.append("validator")
        return GenerationResult(
            job_id=request.job_id,
            owner_id=request.owner_id,
            source_bundle_digest=request.source.bundle_digest,
            candidates=[],
        )

    def login(host):
        """Capture registry authentication without reading VM metadata."""
        probe.events.append(("login", host, threading.get_ident()))

    async def run(phase):
        """Freeze the requested trusted policy immediately before phase execution."""
        monkeypatch.setenv("GE_SKILL2ENV_POLICY", json.dumps(policy))
        if phase == "generation":
            monkeypatch.setenv(SECRET_ENV, "{}")
        else:
            monkeypatch.delenv(SECRET_ENV, raising=False)
        await runtime.run_phase(request.job_id, phase)

    probe.run = run
    monkeypatch.setattr(
        runtime,
        "Path",
        lambda value: tmp_path / "work" if value == "/work/skill2env" else Path(value),
    )
    monkeypatch.setattr(runtime, "GcsNamedObjectStore", Named)
    monkeypatch.setattr(
        runtime,
        "GcsStorage",
        lambda *args, **kwargs: SimpleNamespace(close=close_storage),
    )
    monkeypatch.setattr(runtime, "BuildNetwork", Network)
    monkeypatch.setattr(runtime, "materialise_bundle", materialise)
    monkeypatch.setattr(runtime, "docker_command", docker)
    monkeypatch.setattr(engine, "generate_candidates", create)
    monkeypatch.setattr(engine, "validate_candidates", validate)
    monkeypatch.setattr(batch_runner, "_docker_login_artifact_registry", login)
    return probe


@pytest.mark.asyncio
async def test_validation_bounds_candidate_read_before_extraction(
    phase_probe, monkeypatch
):
    """Oversized objects stop at cap plus one and never enter the extractor."""
    monkeypatch.setattr(runtime, "MAX_CANDIDATE_ARCHIVE_BYTES", 64, raising=False)
    phase_probe.archive = b"x" * 1000
    extraction = []

    def extract(*args):
        """Detect any attempt to extract an already oversized handoff."""
        extraction.append(args)

    monkeypatch.setattr(runtime, "extract_candidates", extract)
    with pytest.raises(ValueError, match="archive is too large"):
        await phase_probe.run("validation")
    assert phase_probe.prefixes == [65]
    assert "unbounded_read" not in phase_probe.events
    assert not extraction
    assert "validator" not in phase_probe.events
    assert not phase_probe.written


def test_incompressible_candidate_roundtrip_accounts_for_archive_overhead(
    tmp_path, monkeypatch
):
    """Payloads at the expanded limit remain valid after tar and gzip framing."""
    monkeypatch.setattr(contracts, "MAX_CANDIDATE_BYTES", 4096)
    monkeypatch.setattr(contracts, "MAX_CANDIDATE_FILES", 3)
    monkeypatch.setattr(runtime, "MAX_HANDOFF_BYTES", 4096)
    monkeypatch.setattr(runtime, "MAX_HANDOFF_FILES", 3)
    monkeypatch.setattr(runtime, "MAX_CANDIDATE_ARCHIVE_BYTES", 32768, raising=False)
    source = tmp_path / "source"
    source.mkdir()
    payload = b"".join(
        hashlib.sha256(str(index).encode()).digest() for index in range(128)
    )
    (source / "first").write_bytes(payload[:2048])
    (source / ("long-name-" + "x" * 150)).write_bytes(payload[2048:])
    data = runtime.archive_candidates(source)
    assert 4096 < len(data) < runtime.MAX_CANDIDATE_ARCHIVE_BYTES
    destination = tmp_path / "destination"
    runtime.extract_candidates(data, destination)
    assert {path.name: path.read_bytes() for path in destination.iterdir()} == {
        path.name: path.read_bytes() for path in source.iterdir()
    }


def test_archive_writer_enforces_same_compressed_limit(tmp_path, monkeypatch):
    """Generation cannot emit an archive the validation compressed cap refuses."""
    monkeypatch.setattr(runtime, "MAX_CANDIDATE_ARCHIVE_BYTES", 64, raising=False)
    (tmp_path / "candidate").write_bytes(b"bounded payload")
    with pytest.raises(ValueError, match="archive is too large"):
        runtime.archive_candidates(tmp_path)


def test_expanded_payload_cap_remains_independent(tmp_path, monkeypatch):
    """Larger compressed allowance does not enlarge accepted extracted file bytes."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "payload").write_bytes(b"x" * 2048)
    data = runtime.archive_candidates(source)
    monkeypatch.setattr(runtime, "MAX_HANDOFF_BYTES", 1024)
    assert len(data) < runtime.MAX_CANDIDATE_ARCHIVE_BYTES
    with pytest.raises(ValueError, match="extraction limits"):
        runtime.extract_candidates(data, tmp_path / "destination")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["generation", "validation"])
async def test_private_registry_login_precedes_host_pull(phase_probe, phase, tmp_path):
    """Trusted registry authentication runs off the event loop before Docker pull."""
    phase_probe.policy["registry_host"] = "us-central1-docker.pkg.dev"
    if phase == "validation":
        root = tmp_path / "handoff"
        root.mkdir()
        (root / "inventory.json").write_text(
            json.dumps(
                {
                    "job_id": str(phase_probe.request.job_id),
                    "owner_id": phase_probe.request.owner_id,
                    "source_bundle_digest": phase_probe.request.source.bundle_digest,
                    "attempts": [],
                }
            )
        )
        phase_probe.archive = runtime.archive_candidates(root)
    await phase_probe.run(phase)
    login = [
        event
        for event in phase_probe.events
        if isinstance(event, tuple) and event[0] == "login"
    ]
    assert len(login) == 1
    assert login[0][1] == "us-central1-docker.pkg.dev"
    assert login[0][2] != threading.get_ident()
    pull_index = next(
        index
        for index, event in enumerate(phase_probe.events)
        if isinstance(event, tuple) and event[0] == "pull"
    )
    assert phase_probe.events.index(login[0]) < pull_index


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hosts",
    [
        ["*.example.com"],
        ["API.example.com"],
        ["8.8.8.8"],
        [f"h{index}.example.com" for index in range(129)],
    ],
)
async def test_generation_refuses_noncanonical_hosts_before_network_or_credentials(
    phase_probe, hosts
):
    """Wildcard, uppercase, IP and excessive allowlists fail before creator setup."""
    phase_probe.policy["allowed_hosts"] = hosts
    with pytest.raises(ImageSourceError):
        await phase_probe.run("generation")
    assert "network_start" not in phase_probe.events
    assert "creator" not in phase_probe.events
    assert not phase_probe.policies
    assert not phase_probe.written
    assert "credential_write" not in phase_probe.events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hosts,mode", [([], "none"), (["api.example.com"], "allowlist")]
)
async def test_generation_uses_canonical_policy(phase_probe, hosts, mode):
    """Empty hosts stay offline and exact DNS hosts retain allowlisted egress."""
    phase_probe.policy["allowed_hosts"] = hosts
    await phase_probe.run("generation")
    assert len(phase_probe.policies) == 1
    assert phase_probe.policies[0].mode == mode
    assert phase_probe.policies[0].allowed_hosts == tuple(hosts)
    assert not any(
        isinstance(event, tuple) and event[0] == "login" for event in phase_probe.events
    )
