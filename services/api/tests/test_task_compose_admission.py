"""A task whose Compose the runtime would refuse is refused at import and publish."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from harbor_dataset_test_support import admin_principal, write_base_fixture

from ge_api.services.bundles import (
    BundleError,
    TaskComposeRefused,
    harbor_content_digest,
    parse_bundle,
    prepare_bundle,
    prepare_stored_bundle,
)
from ge_api.services.harbor_dataset_curate import (
    MANIFEST_NAME,
    write_manifest,
    write_object,
)
from ge_api.services.harbor_dataset_import import (
    HarborDatasetImporter,
    ImportLimits,
    LocalManifestReader,
    ManifestLocation,
    RejectingDatasetPublisher,
)
from ge_api.testing import WholeBundleGuard
from ge_core.bundle import admission_view
from ge_core.harbor import compose_networks
from ge_core.harbor.image_sources import inspect_image_sources
from ge_core.layer_manifest import (
    decode_layer_manifest,
    encode_layer_manifest,
    tree_entries,
    tree_resources,
)
from ge_core.ports.identity import Principal, Role

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)

# frontier-cs-algorithm's go-judge verifier as published (CAS sha256:e652b1a4...).
PRIVILEGED_VERIFIER = """services:
  judge:
    image: "frontier-cs-algorithm-judge:0.1.0"
    privileged: true
    cgroup: host
    ulimits:
      stack: {soft: -1, hard: -1}
"""

# dealbench-100-suite's networks as published (CAS sha256:479edc1e...).
DEALBENCH_NETWORKS = """services:
  main:
    networks: [agent-egress, dealbench]
  world:
    image: dealbench-100-suite-dealbench-075-world:0.1.0
    networks: [dealbench]
networks:
  agent-egress: {}
  dealbench:
    internal: true
"""


# terminal-bench-4 nextjs-performance (fe69a3ad) as published, trimmed.
TB4_EXPOSED_SIBLING = """services:
  main:
    network_mode: "service:warehouse-api"
  warehouse-api:
    image: warehouse-api:test
    expose: ["4100", "4101"]
"""


class UntouchableStorage:
    """Object storage that fails the test if anything reaches it."""

    def __getattr__(self, name: str):
        """Every storage call is a publish the refusal should have prevented."""
        raise AssertionError(f"storage.{name} reached before admission refused")


def _task(root: Path, compose: str, phase: str = "environment") -> Path:
    """A minimal task bundle whose *phase* ships *compose*."""
    (root / phase).mkdir(parents=True)
    (root / "task.toml").write_text('[task]\nname = "fixture/compose"\n')
    (root / "instruction.md").write_text("Do the thing.\n")
    (root / phase / "docker-compose.yaml").write_text(compose)
    return root


def _fixture_with_compose(root: Path, compose: str, phase: str) -> str:
    """The base canonical fixture with one Compose file added, every digest redone."""
    write_base_fixture(root)
    document = json.loads((root / MANIFEST_NAME).read_bytes())
    task = document["tasks"][0]
    task_dir = root / task["bundle_path"]
    data = compose.encode()
    (task_dir / phase / "docker-compose.yaml").write_bytes(data)
    entries = tree_entries(task_dir)
    layer = encode_layer_manifest(entries)
    task["bundle_digest"] = harbor_content_digest(task_dir)
    task["bundle_manifest_digest"] = write_object(root, layer)
    task["resources"] = tree_resources(entries)
    document["objects"] += [
        {
            "content_type": None,
            "digest": write_object(root, data),
            "kind": "blob",
            "size_bytes": len(data),
        },
        {
            "content_type": "application/vnd.ge.layer-manifest+json",
            "digest": task["bundle_manifest_digest"],
            "kind": "layered_manifest",
            "size_bytes": len(layer),
        },
    ]
    document["objects"].sort(key=lambda item: item["digest"])
    return write_manifest(root, document)


async def _dry_run(root: Path, digest: str, snapshots: Path):
    """The importer's preflight, which every publish runs first."""
    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=LocalManifestReader(),
        publisher=RejectingDatasetPublisher(),
        limits=ImportLimits(),
        snapshot_parent=snapshots,
    )
    return await importer.import_harbor_dataset(
        ManifestLocation(root=root), digest, dry_run=True
    )


@pytest.mark.parametrize("phase", ["environment", "tests"])
def test_parse_refuses_a_compose_the_runtime_would_refuse(tmp_path, phase):
    """parse_bundle raises the runtime's own reason, prefixed with the file."""
    _task(tmp_path, PRIVILEGED_VERIFIER, phase)
    with pytest.raises(TaskComposeRefused) as refused:
        parse_bundle(tmp_path)
    assert str(refused.value) == (
        f"{phase}/docker-compose.yaml: task Compose key 'privileged' "
        "on service 'judge' is not permitted"
    )


def test_parse_admits_bridge_safe_networks(tmp_path):
    """A bridge-safe file parses as before."""
    _task(tmp_path, DEALBENCH_NETWORKS)
    assert parse_bundle(tmp_path).qualified_name == "fixture/compose"


@pytest.mark.parametrize("phase", ["environment", "steps/one/tests"])
def test_additional_build_contexts_are_refused_by_shared_validation(tmp_path, phase):
    """Task Compose cannot introduce additional image build contexts."""
    _task(
        tmp_path,
        "services:\n  main:\n    build:\n      context: .\n"
        "      additional_contexts: {extra: 'docker-image://other:1'}\n",
        phase,
    )
    (tmp_path / "task.toml").write_text(
        '[task]\nname="fixture/compose"\n[verifier]\nenvironment_mode="separate"\n'
        '[[steps]]\nname="one"\n'
    )
    with pytest.raises(
        TaskComposeRefused, match="build on service 'main' may set only"
    ):
        parse_bundle(tmp_path)


async def test_alias_expansion_is_bounded_before_stored_recipe_discovery(
    tmp_path, bundle_storage, monkeypatch
):
    """A stored Compose cannot expand aliases while recipe paths are discovered."""
    shared = "".join(f"    x-k{i}: 1\n" for i in range(1500))
    services = "".join(f"  s{i}: *shared\n" for i in range(1500))
    _task(tmp_path, f"x-shared: &shared\n{shared}services:\n{services}")
    stored = await bundle_storage.put_dir_layered(tmp_path)
    recipe_reads = []
    monkeypatch.setattr(
        "ge_core.bundle.declared_build_files",
        lambda *a, **kw: recipe_reads.append(True),
    )
    with pytest.raises(TaskComposeRefused, match="expands past 20000 nodes"):
        await prepare_stored_bundle(bundle_storage, stored.digest, unpacked_bytes=1)
    assert not recipe_reads


async def test_publish_refuses_before_storing_anything(tmp_path):
    """prepare_bundle refuses before a byte reaches storage."""
    _task(tmp_path, PRIVILEGED_VERIFIER, "tests")
    with pytest.raises(TaskComposeRefused, match="privileged"):
        await prepare_bundle(UntouchableStorage(), tmp_path)  # type: ignore[arg-type]


async def test_import_refuses_the_dataset_naming_the_task_and_reason(tmp_path):
    """The importer's preflight names the code, task, file and reason."""
    root = tmp_path / "dataset"
    digest = _fixture_with_compose(root, PRIVILEGED_VERIFIER, "environment")
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()

    report = await _dry_run(root, digest, snapshots)

    assert report.status == "refused"
    assert [(d.code, d.record_kind) for d in report.diagnostics] == [
        ("task_compose_refused", "task")
    ]
    assert report.diagnostics[0].detail == (
        "dataset import refused: task_compose_refused: fixture/minimal-no-app: "
        "environment/docker-compose.yaml: task Compose key 'privileged' on service "
        "'judge' is not permitted"
    )


async def test_import_admits_a_dataset_on_bridge_safe_networks(tmp_path):
    """The same fixture on bridge-safe networks passes the preflight."""
    root = tmp_path / "dataset"
    digest = _fixture_with_compose(root, DEALBENCH_NETWORKS, "environment")
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()

    report = await _dry_run(root, digest, snapshots)

    assert report.status == "dry_run_valid", report.diagnostics


def test_parse_refuses_an_exposed_service_the_egress_sidecar_joins(tmp_path):
    """Review (Codex, PR 659): tb4 nextjs-performance under allowlist never starts."""
    _task(tmp_path, TB4_EXPOSED_SIBLING)
    (tmp_path / "task.toml").write_text(
        '[task]\nname = "fixture/compose"\n[environment]\n'
        "network_mode = 'allowlist'\nallowed_hosts = ['a.example']\n"
    )
    with pytest.raises(TaskComposeRefused, match="cannot keep expose"):
        parse_bundle(tmp_path)
    (tmp_path / "task.toml").write_text('[task]\nname = "fixture/compose"\n')
    assert parse_bundle(tmp_path).qualified_name == "fixture/compose"


def test_parse_leaves_the_egress_rule_off_a_yml_harbor_never_loads(tmp_path):
    """Review (Codex, PR 659): admission and runtime agree on which files meet it."""
    _task(tmp_path, "services:\n  main: {}\n")
    (tmp_path / "environment" / "docker-compose.yml").write_text(TB4_EXPOSED_SIBLING)
    (tmp_path / "task.toml").write_text(
        '[task]\nname = "fixture/compose"\n[environment]\n'
        "network_mode = 'allowlist'\nallowed_hosts = ['a.example']\n"
    )
    assert parse_bundle(tmp_path).qualified_name == "fixture/compose"


STEP_TASK_TOML = (
    '[task]\nname = "fixture/compose"\n'
    "[verifier]\nenvironment_mode = 'separate'\n"
    "[verifier.environment]\nnetwork_mode = 'no-network'\n"
    "[[steps]]\nname = 'one'\n"
)


@pytest.mark.parametrize("phase", ["environment", "tests", "steps/one/tests"])
@pytest.mark.parametrize("authority", ["cap_add: [NET_ADMIN]", "privileged: true"])
async def test_parse_and_stored_admission_refuse_egress_firewall_authority(
    tmp_path, bundle_storage, phase, authority
):
    """Imported task and step files cannot grant authority over the egress firewall."""
    _task(tmp_path, f"services:\n  main:\n    {authority}\n", phase)
    (tmp_path / "task.toml").write_text(
        STEP_TASK_TOML + "[environment]\nnetwork_mode='no-network'\n"
    )
    with pytest.raises(TaskComposeRefused, match="NET_ADMIN|privileged"):
        parse_bundle(tmp_path)
    stored = await bundle_storage.put_dir_layered(tmp_path)
    with pytest.raises(TaskComposeRefused, match="NET_ADMIN|privileged"):
        await prepare_stored_bundle(bundle_storage, stored.digest, unpacked_bytes=1)


async def test_a_steps_own_verifier_compose_is_checked_from_a_stored_bundle(
    tmp_path, bundle_storage
):
    """Review (Codex, PR 659): Harbor starts `steps/<name>/tests/docker-compose.yaml`
    for that step's verifier, and admission never opened it."""
    _task(tmp_path, DEALBENCH_NETWORKS)
    (tmp_path / "task.toml").write_text(
        STEP_TASK_TOML.replace("'no-network'", "'public'")
    )
    step = tmp_path / "steps" / "one" / "tests"
    step.mkdir(parents=True)
    (step / "docker-compose.yaml").write_text(PRIVILEGED_VERIFIER)
    stored = await bundle_storage.put_dir_layered(tmp_path)
    prepared = await prepare_stored_bundle(
        bundle_storage, stored.digest, unpacked_bytes=1
    )
    assert prepared.metadata.qualified_name == "fixture/compose"

    # The step's own no-network policy brings the sidecar, which refuses `expose`.
    (tmp_path / "task.toml").write_text(STEP_TASK_TOML)
    (step / "docker-compose.yaml").write_text(
        "services:\n  judge:\n    image: j:1\n    expose: ['8081']\n"
    )
    with pytest.raises(TaskComposeRefused, match="steps/one/tests.*cannot keep expose"):
        parse_bundle(tmp_path)

    (step / "docker-compose.yaml").write_text(DEALBENCH_NETWORKS)
    stored = await bundle_storage.put_dir_layered(tmp_path)
    prepared = await prepare_stored_bundle(
        bundle_storage, stored.digest, unpacked_bytes=1
    )
    assert prepared.metadata.qualified_name == "fixture/compose"


async def test_admission_reads_a_declared_steps_dockerfile(tmp_path, bundle_storage):
    """Review (Codex, PR 840): Harbor builds a separate step verifier from
    `steps/<name>/tests`, so admission reads that Dockerfile to stage its image."""
    _task(tmp_path, DEALBENCH_NETWORKS)
    (tmp_path / "task.toml").write_text(STEP_TASK_TOML)
    step = tmp_path / "steps" / "one" / "tests"
    step.mkdir(parents=True)
    (step / "Dockerfile").write_text("FROM step-grader:1\n")
    stored = await bundle_storage.put_dir_layered(tmp_path)
    async with admission_view(bundle_storage, stored.digest) as root:
        dockerfile = root / "steps" / "one" / "tests" / "Dockerfile"
        assert dockerfile.read_text() == "FROM step-grader:1\n"


async def test_admission_reads_a_compose_named_dockerfile_without_an_image_policy(
    tmp_path, bundle_storage
):
    """The apex-swe collector's Dockerfile is named only by its compose `build:`; the
    runtime index needs it for every task, not only `on_demand` ones."""
    _task(
        tmp_path,
        "services:\n  collector:\n    build:\n"
        "      context: ${CONTEXT_DIR}/collector\n      dockerfile: Dockerfile\n",
    )
    (tmp_path / "environment" / "collector").mkdir()
    (tmp_path / "environment" / "collector" / "Dockerfile").write_text(
        "FROM apex-swe-collector:0.1.0\n"
    )
    stored = await bundle_storage.put_dir_layered(tmp_path)
    async with admission_view(bundle_storage, stored.digest) as root:
        dockerfile = root / "environment" / "collector" / "Dockerfile"
        assert dockerfile.read_text() == "FROM apex-swe-collector:0.1.0\n"


async def test_a_team_tasks_validator_grader_is_a_source_recipe_at_admission(
    bundle_storage,
):
    """The code-review team task's validator grader builds from its step folder, and
    the stored bundle's admission view still holds it as a source recipe."""
    team_task = (
        Path(__file__).resolve().parents[3]
        / "packages/plugins/code-review/evals/team-tasks/ge-d04"
    )
    stored = await bundle_storage.put_dir_layered(team_task)
    async with admission_view(bundle_storage, stored.digest) as root:
        sources = inspect_image_sources(root)
    assert sources is not None
    assert "steps/validator/tests/main" in {recipe.key for recipe in sources.recipes}


async def test_only_declared_steps_have_their_compose_read(tmp_path, bundle_storage):
    """Review (Codex, PR 659): a wildcard read every `steps/*/tests` Compose file an
    upload carried; now only the task's declared steps are read, at most 256."""
    _task(tmp_path, DEALBENCH_NETWORKS)
    (tmp_path / "task.toml").write_text(STEP_TASK_TOML)
    for name in ("one", "stray-1", "stray-2", "stray-3"):
        step = tmp_path / "steps" / name / "tests"
        step.mkdir(parents=True)
        (step / "docker-compose.yaml").write_text(f"# {name}\n{DEALBENCH_NETWORKS}")
    stored = await bundle_storage.put_dir_layered(tmp_path)
    entries = decode_layer_manifest(await bundle_storage.get_bytes(stored.digest))
    step_files = {
        entry.path.split("/")[1]: entry.digest
        for entry in entries
        if entry.path.startswith("steps/") and entry.path.endswith("compose.yaml")
    }
    guard = WholeBundleGuard(bundle_storage)

    await prepare_stored_bundle(guard, stored.digest, unpacked_bytes=1)

    read = {name for name, digest in step_files.items() if digest in guard.reads}
    assert read == {"one"}


async def test_a_stored_upload_parses_its_compose_off_the_event_loop(
    tmp_path, bundle_storage, monkeypatch
):
    """Review (PR 1700): 256 steps of 64 KiB Compose took 16-21 s to check, so the
    stored upload's view expansion and its check parse Compose in worker threads."""
    _task(tmp_path, DEALBENCH_NETWORKS)
    stored = await bundle_storage.put_dir_layered(tmp_path)
    parsed_on: list[int] = []
    parse = compose_networks.parse_bounded_compose

    def recording(text, *, name):
        """Record the parsing thread, then parse as usual."""
        parsed_on.append(threading.get_ident())
        return parse(text, name=name)

    monkeypatch.setattr(compose_networks, "parse_bounded_compose", recording)

    await prepare_stored_bundle(bundle_storage, stored.digest, unpacked_bytes=1)

    assert len(parsed_on) >= 2 and threading.get_ident() not in parsed_on


def test_a_task_past_256_steps_has_its_last_step_compose_checked(tmp_path):
    """A 257-step task parses, and its last step's Compose is held to policy."""
    _task(tmp_path, DEALBENCH_NETWORKS)
    steps = "".join(f"[[steps]]\nname = 's{i}'\n" for i in range(257))
    (tmp_path / "task.toml").write_text('[task]\nname = "fixture/compose"\n' + steps)
    step = tmp_path / "steps" / "s256" / "tests"
    step.mkdir(parents=True)
    (step / "docker-compose.yaml").write_text(DEALBENCH_NETWORKS)
    assert parse_bundle(tmp_path).qualified_name == "fixture/compose"
    (step / "docker-compose.yaml").write_text(PRIVILEGED_VERIFIER)
    with pytest.raises(TaskComposeRefused, match="steps/s256/tests/docker-compose"):
        parse_bundle(tmp_path)


def test_a_task_past_32_steps_has_its_last_step_compose_checked(tmp_path):
    """Every declared step's Compose is read, so the 33rd step's is held to policy."""
    _task(tmp_path, DEALBENCH_NETWORKS)
    steps = "".join(f"[[steps]]\nname = 's{i}'\n" for i in range(33))
    (tmp_path / "task.toml").write_text('[task]\nname = "fixture/compose"\n' + steps)
    step = tmp_path / "steps" / "s32" / "tests"
    step.mkdir(parents=True)
    (step / "docker-compose.yaml").write_text(DEALBENCH_NETWORKS)
    assert parse_bundle(tmp_path).qualified_name == "fixture/compose"
    (step / "docker-compose.yaml").write_text(PRIVILEGED_VERIFIER)
    with pytest.raises(TaskComposeRefused, match="steps/s32/tests/docker-compose"):
        parse_bundle(tmp_path)


def test_a_step_named_with_a_space_has_its_compose_checked(tmp_path):
    """Review (Codex, PR 659): a grammar narrower than `is_step_name` skipped it."""
    _task(tmp_path, DEALBENCH_NETWORKS)
    (tmp_path / "task.toml").write_text(
        '[task]\nname = "fixture/compose"\n[[steps]]\nname = "phase one"\n'
    )
    step = tmp_path / "steps" / "phase one" / "tests"
    step.mkdir(parents=True)
    (step / "docker-compose.yaml").write_text(PRIVILEGED_VERIFIER)
    with pytest.raises(
        TaskComposeRefused, match="steps/phase one/tests/docker-compose"
    ):
        parse_bundle(tmp_path)


@pytest.mark.parametrize("steps", ["steps = 1\n", "steps = [1]\n", "steps = [{}]\n"])
def test_a_malformed_step_list_reads_no_step_compose_and_does_not_crash(
    tmp_path, steps
):
    """Review (Codex, PR 659): `steps = 1` raised TypeError inside the view."""
    from ge_core.bundle import step_compose_files

    toml = steps + '[task]\nname = "fixture/compose"\n'
    assert step_compose_files(toml.encode()) is None
    _task(tmp_path, DEALBENCH_NETWORKS)
    (tmp_path / "task.toml").write_text(toml)
    assert parse_bundle(tmp_path).schema_valid is False
    step = tmp_path / "steps" / "one" / "tests"
    step.mkdir(parents=True)
    (step / "docker-compose.yaml").write_text(DEALBENCH_NETWORKS)
    with pytest.raises(TaskComposeRefused, match="may not ship a step Compose file"):
        parse_bundle(tmp_path)


async def test_an_oversized_step_compose_is_refused_before_it_is_read(
    tmp_path, bundle_storage
):
    """Review (Codex security, PR 659): 64 step Compose files at 2 MiB each took
    77 s to parse; each is now capped at 64 KiB, checked against its recorded size."""
    from ge_core.storage_stream import TooLarge

    _task(tmp_path, DEALBENCH_NETWORKS)
    (tmp_path / "task.toml").write_text(STEP_TASK_TOML)
    step = tmp_path / "steps" / "one" / "tests"
    step.mkdir(parents=True)
    padded = "# pad\n" * 11_000 + DEALBENCH_NETWORKS
    (step / "docker-compose.yaml").write_text(padded)

    with pytest.raises(TaskComposeRefused, match="steps/one/tests.*over 65536 bytes"):
        parse_bundle(tmp_path)

    stored = await bundle_storage.put_dir_layered(tmp_path)
    entries = decode_layer_manifest(await bundle_storage.get_bytes(stored.digest))
    [big] = [e.digest for e in entries if e.path.startswith("steps/one/tests/d")]
    guard = WholeBundleGuard(bundle_storage)
    with pytest.raises(TooLarge, match="over the 65536-byte cap"):
        await prepare_stored_bundle(guard, stored.digest, unpacked_bytes=1)
    assert big not in guard.reads


async def test_import_admits_a_dataset_with_dedicated_privileged_verifier(tmp_path):
    """The published judge configuration is accepted by canonical import."""
    root = tmp_path / "dataset"
    digest = _fixture_with_compose(root, PRIVILEGED_VERIFIER, "tests")
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    report = await _dry_run(root, digest, snapshots)
    assert report.status == "dry_run_valid", report.diagnostics


async def test_team_plugin_content_versions_stored_tasks(tmp_path, bundle_storage):
    """A plugin edit alone changes the downloadable Harbor version."""
    root = _task(tmp_path, DEALBENCH_NETWORKS)
    task = root / "task.toml"
    task.write_text(
        task.read_text() + '[[metadata.team.plugins]]\nsource="team/plugins/sample"\n'
    )
    plugin = root / "team/plugins/sample/se.toml"
    plugin.parent.mkdir(parents=True)
    results = []
    for data in ("first", "second"):
        plugin.write_text(data)
        stored = await bundle_storage.put_dir_layered(root)
        results.append(
            await prepare_stored_bundle(
                bundle_storage, stored.digest, unpacked_bytes=stored.size_bytes
            )
        )
    first, second = results
    assert first.digest != second.digest
    repeated = await prepare_stored_bundle(
        bundle_storage, second.stored.digest, unpacked_bytes=second.stored.size_bytes
    )
    assert repeated == second
    async with admission_view(bundle_storage, second.stored.digest) as opened:
        assert harbor_content_digest(opened) == second.digest


@pytest.mark.parametrize("layered", [False, True])
async def test_direct_team_version_matches_stored_import(
    tmp_path, bundle_storage, layered
):
    """Direct ingestion versions stored bytes and preserves the checkout."""
    root = _team_tree(tmp_path)
    task = root / "task.toml"
    authored = task.read_bytes()
    plugin = root / "team/plugins/sample/a"
    first = await prepare_bundle(bundle_storage, root, layered=layered)
    plugin.write_bytes(b"second")
    second = await prepare_bundle(bundle_storage, root, layered=layered)
    assert first.digest != second.digest
    assert task.read_bytes() == authored
    destination = tmp_path / "download"
    if layered:
        await bundle_storage.materialise_dir(second.archive_digest, destination)
    else:
        await bundle_storage.extract_dir(second.archive_digest, destination)
    assert harbor_content_digest(destination) == second.digest
    uploaded = await bundle_storage.put_dir_layered(root)
    prepared = await prepare_stored_bundle(
        bundle_storage, uploaded.digest, unpacked_bytes=uploaded.size_bytes
    )
    assert second.digest == prepared.digest


def _team_tree(tmp_path):
    """A team declaration with one plugin file outside Harbor's hash roots."""
    root = _task(tmp_path / "source", DEALBENCH_NETWORKS)
    task = root / "task.toml"
    task.write_text(
        task.read_text() + '[[metadata.team.plugins]]\nsource="team/plugins/sample"\n'
    )
    plugin = root / "team/plugins/sample/a"
    plugin.parent.mkdir(parents=True)
    plugin.write_bytes(b"first")
    return root


async def test_team_archive_skips_links_like_the_tar_writer(tmp_path, bundle_storage):
    """An excluded link cannot change the plugin digest or enter the archive."""
    root = _team_tree(tmp_path)
    clean = await prepare_bundle(bundle_storage, root, layered=False)
    (root / "team/plugins/sample/alias").symlink_to("a")
    (root / "elsewhere").symlink_to("missing")
    linked = await prepare_bundle(bundle_storage, root, layered=False)
    assert linked.archive_digest == clean.archive_digest
    assert linked.digest == clean.digest
    with pytest.raises(BundleError, match="symlink"):
        await prepare_bundle(bundle_storage, root, layered=True)


async def test_layered_team_receipt_counts_new_declaration_once(
    tmp_path, bundle_storage
):
    """Only the replacement declaration is new when the authored tree is in CAS."""
    root = _team_tree(tmp_path)
    uploaded = await bundle_storage.put_dir_layered(root)
    direct = await prepare_bundle(bundle_storage, root)
    dest = tmp_path / "download"
    await bundle_storage.materialise_dir(direct.archive_digest, dest)
    assert direct.stored.size_bytes == (dest / "task.toml").stat().st_size
    repeat = await prepare_bundle(bundle_storage, root)
    assert repeat.stored.size_bytes == 0
    logical = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    imported = await prepare_stored_bundle(
        bundle_storage, uploaded.digest, unpacked_bytes=logical
    )
    assert imported.stored.size_bytes == sum(
        p.stat().st_size for p in dest.rglob("*") if p.is_file()
    )


async def test_team_receipts_race_for_one_declaration(
    tmp_path, bundle_storage, monkeypatch
):
    """Two prepares sharing the authored tree pay for one declaration between them."""
    import asyncio

    root = _team_tree(tmp_path)
    await bundle_storage.put_dir_layered(root)
    publish = bundle_storage.put_bytes
    ready = asyncio.Barrier(2)

    async def together(data, **kwargs):
        """Align the two preparations just before publishing the replacement."""
        if b"\n# se-team-plugins-sha256=" in data:
            await ready.wait()
        return await publish(data, **kwargs)

    monkeypatch.setattr(bundle_storage, "put_bytes", together)
    async with asyncio.timeout(0.9):
        first, second = await asyncio.gather(
            prepare_bundle(bundle_storage, root), prepare_bundle(bundle_storage, root)
        )
    assert first.archive_digest == second.archive_digest
    dest = tmp_path / "download"
    await bundle_storage.materialise_dir(first.archive_digest, dest)
    assert sorted([first.stored.size_bytes, second.stored.size_bytes]) == [
        0,
        (dest / "task.toml").stat().st_size,
    ]


async def test_archive_fingerprint_survives_mode_normalization(
    tmp_path, bundle_storage
):
    """An executable in a source tree becomes a regular file in a legacy archive."""
    root = _team_tree(tmp_path)
    (root / "team/plugins/sample/a").chmod(0o755)
    original = await prepare_bundle(bundle_storage, root, layered=False)
    dest = tmp_path / "download"
    await bundle_storage.extract_dir(original.archive_digest, dest)
    assert not (dest / "team/plugins/sample/a").stat().st_mode & 0o111
    again = await prepare_bundle(bundle_storage, dest)
    assert original.digest == again.digest
    layered = await prepare_bundle(bundle_storage, root)
    assert original.digest == layered.digest


async def test_archive_fingerprint_hashes_only_plugin_files(
    tmp_path, bundle_storage, monkeypatch
):
    """Exclude world data and linked plugin directories from the extra hashing pass."""
    from ge_core import layer_manifest

    root = _team_tree(tmp_path)
    (root / "world").write_bytes(b"large world")
    seen = []
    original = layer_manifest.sha256_file

    def record(path):
        """Record every file read by the archive fingerprint pass."""
        seen.append(path.relative_to(root).as_posix())
        return original(path)

    monkeypatch.setattr(layer_manifest, "sha256_file", record)
    await prepare_bundle(bundle_storage, root, layered=False)
    assert seen == ["team/plugins/sample/a"]


@pytest.mark.parametrize("layered", [True, False])
async def test_last_plugin_removal_clears_stored_stamp(
    tmp_path, bundle_storage, layered
):
    """A downloaded task that loses its plugin returns to its unstamped identity."""
    import shutil

    root = _team_tree(tmp_path)
    clean = (root / "task.toml").read_bytes()
    original = await prepare_bundle(bundle_storage, root)
    dest = tmp_path / "download"
    await bundle_storage.materialise_dir(original.archive_digest, dest)
    assert (dest / "task.toml").read_bytes() != clean
    shutil.rmtree(dest / "team")
    without = await prepare_bundle(bundle_storage, dest, layered=layered)
    (dest / "task.toml").write_bytes(clean)
    assert without.digest == harbor_content_digest(dest)


def test_appended_toml_cannot_keep_an_old_stamp(tmp_path):
    """Reimporting after appending a comment is independent of editing order."""
    from ge_api.services.bundles import version_plugins

    root = _team_tree(tmp_path)
    raw = (root / "task.toml").read_bytes()
    entries = tree_entries(root)
    exported = version_plugins(raw, entries)
    edit = b"# author note\n"
    assert version_plugins(exported + edit, entries) == version_plugins(
        raw + edit, entries
    )
    assert version_plugins(exported + edit, []) == raw + edit


async def test_launcher_only_edits_change_version(tmp_path, bundle_storage):
    """Keep the package around a task even if Harbor ignores its launcher."""
    root = _task(tmp_path, DEALBENCH_NETWORKS)
    launcher = root / "team/launcher/start.sh"
    launcher.parent.mkdir(parents=True)
    versions = []
    for body in ("start", "updated"):
        launcher.write_text(body)
        stored = await bundle_storage.put_dir_layered(root)
        version = await prepare_stored_bundle(
            bundle_storage, stored.digest, unpacked_bytes=stored.size_bytes
        )
        versions.append(version.digest)
    assert versions[0] != versions[1]


def test_already_stamped_package_matches_github_import(tmp_path):
    """A CLI package and its original Git tree share one Harbor version."""
    from ge_api.services.bundles import version_plugins
    from ge_core.layer_manifest import tree_entries

    root = _team_tree(tmp_path)
    launcher = root / "team/launcher/start.sh"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("start")
    original = (root / "task.toml").read_bytes()
    entries = tree_entries(root)
    stamped = version_plugins(original, entries)
    assert b"# se-team-package-sha256=" in stamped
    assert b"# se-team-plugins-sha256=" in stamped
    assert version_plugins(stamped, entries) == stamped
    launcher.write_text("changed")
    updated = version_plugins(stamped, tree_entries(root))
    assert updated != stamped
    assert updated.count(b"# se-team-package-sha256=") == 1
