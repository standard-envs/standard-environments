"""Creator egress, immutable source identity and public asset boundaries."""

import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_upstream_audit import IMAGE_CONFIGS, INDEX_DIGEST, RAW_INDEX, _lookup_commands
from test_upstream_lifecycle import _result, _task
from test_upstream_source_boundary import source_bundle
from test_upstream_third_wave import accepted_receipt

from ge_core.plugins.skill2env import contracts
from ge_core.plugins.skill2env._upstream import (
    axes,
    batch,
    buildaudit,
    bundle,
    cli,
    generator,
    output,
    pipeline,
    validation,
)


@pytest.mark.parametrize("root_link", [False, True])
def test_source_directory_links_refused(tmp_path, root_link):
    """Internal directory aliases cannot escape the source inventory identity."""
    source = source_bundle(tmp_path)
    if root_link:
        path = tmp_path / "alias"
        path.symlink_to(source.root, target_is_directory=True)
    else:
        (source.root / "current").symlink_to(".", target_is_directory=True)
        path = source.root
    with pytest.raises(bundle.BundleError, match="directory links"):
        bundle.load_skill_bundle(path)


@pytest.mark.parametrize("change", ["mode", "link"])
def test_bundle_identity_includes_execution_and_link_target(tmp_path, change):
    """Identical bytes with different executability or link semantics are distinct."""
    source = source_bundle(tmp_path)
    (source.root / "other.txt").write_text("admitted content")
    (source.root / "linked.txt").symlink_to("reference.txt")
    source = bundle.load_skill_bundle(source.root)
    if change == "mode":
        (source.root / "reference.txt").chmod(0o755)
    else:
        (source.root / "linked.txt").unlink()
        (source.root / "linked.txt").symlink_to("other.txt")
    assert bundle.load_skill_bundle(source.root).digest != source.digest
    with pytest.raises(generator.GeneratorError, match="changed"):
        generator._stage_bundle(source, tmp_path / "staged")


def test_staging_uses_only_admitted_files_and_canonical_modes(tmp_path):
    """New live directories are absent and special mode bits are discarded."""
    source = source_bundle(tmp_path)
    (source.root / "reference.txt").chmod(0o4755)
    source = bundle.load_skill_bundle(source.root)
    late = source.root / "late"
    late.mkdir()
    (late / "unadmitted").write_text("late bytes")
    target = tmp_path / "staged"
    generator._stage_bundle(source, target)
    assert not (target / "late").exists()
    assert (target / "reference.txt").stat().st_mode & 0o7777 == 0o755
    assert {p.relative_to(target).as_posix() for p in target.rglob("*")} == {
        r.path for r in source.files
    }


@pytest.mark.parametrize("change", ["mode", "parent_link"])
def test_staging_refuses_metadata_replacement(tmp_path, change):
    """Live parent links and executable changes cannot alter admitted staging."""
    source = source_bundle(tmp_path)
    nested = source.root / "nested"
    nested.mkdir()
    (nested / "file").write_text("nested content")
    source = bundle.load_skill_bundle(source.root)
    if change == "mode":
        (nested / "file").chmod(0o755)
    else:
        outside = tmp_path / "outside"
        nested.rename(outside)
        nested.symlink_to(outside, target_is_directory=True)
    with pytest.raises(generator.GeneratorError, match="changed|link"):
        generator._stage_bundle(source, tmp_path / "staged")


def test_task_digest_normalizes_permissions_but_binds_executability(tmp_path):
    """Read/write permission changes are neutral; execution changes are not."""
    task = tmp_path / "task"
    task.mkdir()
    script = task / "script"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o644)
    original = buildaudit.task_digest(task)
    script.chmod(0o600)
    assert buildaudit.task_digest(task) == original
    script.chmod(0o755)
    assert buildaudit.task_digest(task) != original


@pytest.mark.parametrize("change", ["task_mode", "source_mode", "old_schema"])
def test_resume_refuses_changed_execution_and_old_receipts(tmp_path, change):
    """Receipt identity includes executable source/task modes and current schema."""
    spec, _, task, _ = accepted_receipt(tmp_path)
    assert batch._load_finished_state(spec) is not None
    if change == "task_mode":
        (task / "solution/solve.sh").chmod(0o755)
    elif change == "source_mode":
        (spec.source / "SKILL.md").chmod(0o755)
    else:
        marker = spec.output / batch.DONE_MARKER
        data = json.loads(marker.read_text())
        data["schema_version"] = "1.2"
        marker.write_text(json.dumps(data))
    assert batch._load_finished_state(spec) is None


def test_cache_keeps_case_sensitive_tags(monkeypatch):
    """Two valid tag cases resolve independently and each remains positively cached."""
    auditor = buildaudit.BuildAuditor()
    refs = ["repo/image:Release", "repo/image:release"]
    queries = []

    def resolve(reference):
        """Return different immutable images for genuinely distinct registry tags."""
        queries.append(reference)
        return "sha256:" + ("a" if reference.endswith("Release") else "b") * 64

    monkeypatch.setattr(auditor, "_resolve_base", resolve)
    first = auditor._resolve_bases(refs)
    assert first[refs[0]] != first[refs[1]]
    assert auditor._resolve_bases(refs) == first
    assert queries == refs


@pytest.mark.parametrize("alias", ["symlink", "hardlink", "parent"])
def test_corpus_manifest_cannot_write_through_alias(tmp_path, alias):
    """Host manifest replacement preserves outside inode and directory canaries."""
    root = tmp_path / "out"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("PRIVATE CANARY")
    target = root / "_corpus_manifest.json"
    if alias == "symlink":
        target.symlink_to(outside)
    elif alias == "hardlink":
        os.link(outside, target)
    else:
        linked = tmp_path / "linked"
        linked.symlink_to(root, target_is_directory=True)
        root = linked
    if alias == "parent":
        with pytest.raises(OSError):
            output.write_corpus_manifest(root, [])
    else:
        output.write_corpus_manifest(root, [])
        assert not target.is_symlink()
        assert json.loads(target.read_text())["attempts"] == []
    assert outside.read_text() == "PRIVATE CANARY"
    assert not list(root.glob(".corpus-*.tmp"))


@pytest.mark.parametrize("extra", [False, True])
def test_public_registry_resolution_is_credential_free(tmp_path, monkeypatch, extra):
    """Buildx survives isolation without inherited credentials or daemon contexts."""
    operator = tmp_path / "docker-config"
    operator.mkdir()
    plugins = tmp_path / "extra-plugins" if extra else operator / "cli-plugins"
    plugins.mkdir()
    plugin = plugins / "docker-buildx"
    plugin.write_text("fake executable")
    plugin.chmod(0o755)
    config = {
        "auths": {"ghcr.io": {"auth": "FAKE_PRIVATE"}},
        "credsStore": "desktop",
        "credHelpers": {"ghcr.io": "secret"},
        "HttpHeaders": {"secret": "FAKE"},
    }
    if extra:
        config["cliPluginsExtraDirs"] = [str(plugins)]
    raw = json.dumps(config)
    (operator / "config.json").write_text(raw)
    for name in (
        "DOCKER_CONFIG",
        "DOCKER_AUTH_CONFIG",
        "DOCKER_CONTEXT",
        "DOCKER_HOST",
    ):
        monkeypatch.setenv(
            name, str(operator) if name == "DOCKER_CONFIG" else "FAKE_PRIVATE"
        )
    roots = []
    calls = []

    def inspect(args, *, timeout, env=None):
        """Inspect the exact command environment instead of contacting a registry."""
        assert env is not None
        calls.append(args)
        root = Path(env["DOCKER_CONFIG"])
        roots.append(root)
        assert root != operator
        assert json.loads((root / "config.json").read_text()) == {}
        assert (root / "cli-plugins/docker-buildx").resolve() == plugin.resolve()
        assert all(
            name not in env
            for name in ("DOCKER_AUTH_CONFIG", "DOCKER_CONTEXT", "DOCKER_HOST")
        )
        payload = RAW_INDEX if "--raw" in args else IMAGE_CONFIGS
        return subprocess.CompletedProcess(args, 0, payload, "")

    monkeypatch.setattr(buildaudit, "_docker", inspect)
    assert (
        buildaudit.BuildAuditor(registry_attempts=1)._resolve_base("python:3.13-slim")
        == INDEX_DIGEST
    )
    assert calls == _lookup_commands("python:3.13-slim")
    assert len(roots) == 2 and roots[0] == roots[1]
    assert (operator / "config.json").read_text() == raw
    assert all(not root.exists() for root in roots)


@pytest.mark.parametrize("mib", [0, contracts.MAX_CANDIDATE_BYTES // 1024**2 + 1])
def test_cli_and_batch_refuse_impossible_task_size(tmp_path, mib):
    """The shared candidate cap is enforced before intake or creator setup."""
    args = cli.build_parser().parse_args(
        [
            "generate",
            "--input-root",
            str(tmp_path),
            "--out",
            str(tmp_path / "out"),
            "--max-task-size-mib",
            str(mib),
        ]
    )
    with pytest.raises(SystemExit, match="max-task-size"):
        cli._validate_generation_args(args)
    with pytest.raises(ValueError, match="max_task_size"):
        batch.BatchConfig(
            tmp_path,
            tmp_path / "out",
            tmp_path / "state",
            "model",
            "low",
            "version",
            "image",
            max_task_size_mib=mib,
        )


@pytest.mark.parametrize(
    "collision", [None, "tests/private.txt", "solution/reference.txt"]
)
def test_fixed_public_subtree_allows_project_assets_only(tmp_path, collision):
    """Public duplication cannot cancel a matching private test or solution entry."""
    source = source_bundle(tmp_path)
    result = _result(axes.sample_axes(source, 0))
    task = _task(tmp_path / "task", source, result)
    public = task / "tests/public/repo/test_project.py"
    public.parent.mkdir(parents=True)
    public.write_text("def test_project():\n    assert 3 == 3\n")
    asset = task / "environment/repo/tests/test_project.py"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(public.read_bytes())
    if collision:
        (task / collision).write_bytes(public.read_bytes())
    checked = validation.TaskPostChecker().check(
        task, expected_name="task", bundle=source, creator_result=result
    )
    assert checked.ok == (collision is None), checked.errors
    if collision:
        assert any("private grading file bytes" in e for e in checked.errors)


def test_published_copy_must_match_audited_mode(tmp_path, monkeypatch):
    """A copy whose executable bits changed is removed before success recording."""
    source = source_bundle(tmp_path)
    result = _result(axes.sample_axes(source, 0))
    workspace = tmp_path / "workspace"
    task = _task(workspace / "task", source, result)
    runner = SimpleNamespace(
        create=lambda *a, **k: generator.CreationRun(workspace, task, result, "", "")
    )
    config = pipeline.PipelineConfig(
        source.root,
        tmp_path / "out",
        tmp_path / "state",
        "model",
        "low",
        "version",
        "image",
    )
    auditor = SimpleNamespace(
        audit=lambda task, **k: buildaudit.BuildAuditReport(
            status="accepted", task_digest=buildaudit.task_digest(task)
        )
    )
    real_publish = pipeline.publish_task

    def publish(**kwargs):
        """Model an executable permission change during the copy lifecycle."""
        published = real_publish(**kwargs)
        (published / "solution/solve.sh").chmod(0o755)
        return published

    monkeypatch.setattr(pipeline, "publish_task", publish)
    with pytest.raises(generator.GeneratorError, match="published"):
        pipeline.SkillPipeline(config, runner, auditor=auditor)._run_variant(
            variant=0, bundle=source, task_name="task_sample"
        )
    assert not (config.output_dir / "task_sample").exists()
    assert not workspace.exists()


def _runner(tmp_path, **kwargs):
    """Create a fake-login creator without Docker or inference."""
    auth = tmp_path / "auth.json"
    auth.write_text('{"canary":"NOT_A_CREDENTIAL"}')
    return generator.ContainerizedCodexRunner(
        auth_json=auth, image="immutable", **kwargs
    )


def _network_commands(monkeypatch):
    """Drive the actual GE network lifecycle with fake daemon responses."""
    commands = []

    def command(args, **kwargs):
        """Return controlled lifecycle IDs and namespace addresses."""
        commands.append(args)
        value = ""
        if args[1:3] == ["image", "inspect"]:
            value = "sha256:" + "a" * 64
        elif args[1] == "inspect":
            owner = args[-1]
            value = json.dumps(
                {owner.rsplit("-", 1)[0] + "-network": {"IPAddress": "172.18.0.3"}}
            )
        elif args[1] in {"ps", "network"} and ("ls" in args or args[1] == "ps"):
            value = "owned"
        return subprocess.CompletedProcess(args, 0, value, "")

    monkeypatch.setattr(generator, "_host_command", command)
    return commands


def test_standalone_creator_owns_enforced_network_and_cleanup(tmp_path, monkeypatch):
    """The default creator joins GE's public-host proxy namespace rather than bridge."""
    commands = _network_commands(monkeypatch)
    runner = _runner(tmp_path)
    try:
        flags = runner._creator_network_args()
        network = runner._creator_network
        assert flags[flags.index("--network") + 1] == f"container:{network.owner}"
        assert runner._creator_network_args() == flags
        policy = json.loads((network.policy_root / "build-proxy.json").read_text())
        hosts = list(contracts.DEFAULT_GENERATION_HOSTS)
        # #2399 (2026-11-20): github.com's download companions follow it.
        at = hosts.index("github.com") + 1
        hosts[at:at] = ["codeload.github.com", "release-assets.githubusercontent.com"]
        assert policy["bypasses"][0]["matchers"] == hosts
        rules = (network.policy_root / "build-proxy.nft").read_text()
        assert "169.254.0.0/16" in rules and "192.168.0.0/16" in rules
        assert "policy drop" in (network.policy_root / "build-client.nft").read_text()
        assert any(x.startswith("HTTPS_PROXY=http://") for x in flags)
        assert len([c for c in commands if c[1:3] == ["network", "create"]]) == 1
    finally:
        runner.close()
    assert len([c for c in commands if c[1:3] == ["rm", "--force"]]) == 2
    assert any(c[1:3] == ["network", "rm"] for c in commands)
    assert not network.root.exists()


def test_supplied_enforced_network_is_reused_without_sidecars(tmp_path, monkeypatch):
    """Higher GE callers keep their existing namespace and proxy environment."""
    commands = _network_commands(monkeypatch)
    flags = (
        "--network",
        "container:ge-enforced",
        "--env",
        "HTTPS_PROXY=http://proxy:3128",
    )
    runner = _runner(tmp_path, container_args=flags)
    assert runner._creator_network_args() == list(flags)
    assert runner._creator_network is None and commands == []
    runner.close()


@pytest.mark.parametrize("network", ["bridge", "host", "none"])
def test_raw_creator_network_override_is_refused(tmp_path, network):
    """Caller options cannot reintroduce unrestricted creator connectivity."""
    runner = _runner(tmp_path, container_args=("--network", network))
    with pytest.raises(generator.GeneratorError, match="enforced"):
        runner._creator_network_args()
    runner.close()


def test_network_partial_setup_is_cleaned(tmp_path, monkeypatch):
    """A failed policy setup cleans the owned namespace and private state."""
    commands = _network_commands(monkeypatch)
    original = generator._host_command

    def fail(args, **kwargs):
        """Stop after internal network allocation to exercise cleanup ownership."""
        if args[1:3] == ["exec", "--detach"]:
            return subprocess.CompletedProcess(args, 1, "", "fake setup failure")
        return original(args, **kwargs)

    monkeypatch.setattr(generator, "_host_command", fail)
    runner = _runner(tmp_path)
    with pytest.raises(generator.GeneratorError):
        runner._creator_network_args()
    assert runner._creator_network is None
    assert any(c[1:3] == ["network", "rm"] for c in commands)
    runner.close()


def test_creator_process_uses_enforced_flags(tmp_path, monkeypatch):
    """Actual creator argv carries the owned network and credential deny policy."""
    _network_commands(monkeypatch)
    runner = _runner(tmp_path)
    commands = []

    class Process:
        """Expose a completed native process without execution."""

        def __init__(self, command, **kwargs):
            """Capture native argv and provide the expected stream interface."""
            commands.append(command)
            (tmp_path / "result").write_text("done")
            self.stdin, self.stdout, self.stderr = (
                io.StringIO(),
                io.StringIO(),
                io.StringIO(),
            )

        def wait(self, **kwargs):
            """Return successful native CLI completion."""
            return 0

    monkeypatch.setattr(generator.subprocess, "Popen", Process)
    try:
        runner._execute_codex(
            workspace=tmp_path,
            prompt="test",
            transcript_path=tmp_path / "transcript",
            output_path=tmp_path / "result",
            timeout=1,
            state_dir=tmp_path,
            variant_index=0,
        )
        command = commands[0]
        assert command[command.index("--network") + 1].startswith("container:")
        assert any('"/skill2env-codex-home"="deny"' in x for x in command)
    finally:
        runner.close()


@pytest.mark.parametrize("role", ["environment", "tests"])
@pytest.mark.parametrize(
    "name", ["docker-compose.yaml", "docker-compose.yml", "compose.yaml", "compose.yml"]
)
def test_task_compose_refused_before_registry_or_trials(
    tmp_path, monkeypatch, role, name
):
    """Task-level recipe overrides never reach Harbor's host Docker daemon."""
    source = source_bundle(tmp_path)
    task = _task(tmp_path / "task", source, _result(axes.sample_axes(source, 0)))
    (task / role / name).write_text("services:\n  main:\n    privileged: true\n")
    calls = []
    auditor = buildaudit.BuildAuditor(
        trial_runner=SimpleNamespace(run=lambda *a, **k: calls.append("trial"))
    )
    monkeypatch.setattr(
        auditor, "_resolve_bases", lambda *a: calls.append("registry") or {}
    )
    report = auditor.audit(task, audit_dir=tmp_path / "audit")
    assert report.status == "rejected" and report.reason_code == "base_image_policy"
    assert any("Compose" in e for e in report.errors) and calls == []


def test_project_compose_fixture_does_not_override_role_recipe(tmp_path, monkeypatch):
    """Nested project Compose assets remain ordinary files in an audited context."""
    source = source_bundle(tmp_path)
    task = _task(tmp_path / "task", source, _result(axes.sample_axes(source, 0)))
    nested = task / "environment/project"
    nested.mkdir()
    (nested / "docker-compose.yaml").write_text("services: {}\n")
    auditor = buildaudit.BuildAuditor(
        trial_runner=SimpleNamespace(
            run=lambda *a, agent, **k: {"reward": 1 if agent == "oracle" else 0}
        )
    )
    monkeypatch.setattr(
        auditor, "_resolve_bases", lambda bases: {base: INDEX_DIGEST for base in bases}
    )
    assert auditor.audit(task, audit_dir=tmp_path / "audit").status == "accepted"


@pytest.mark.parametrize("escape", ["\\", "`"])
def test_declared_escape_spans_match_shared_parser_and_pin(tmp_path, escape):
    """Continuation comments and role FROM pinning follow Docker's escape directive."""
    from ge_core.harbor.image_sources import _dockerfile_instructions

    recipe = (
        f"# escape={escape}\nFROM python:3.13-slim {escape}\n"
        "# between lines\n AS build\nRUN <<EOF\n"
        "FROM private/fake\nEOF\nFROM build\n"
    )
    assert buildaudit._dockerfile_instructions(recipe) == list(
        _dockerfile_instructions(recipe)
    )
    assert buildaudit.external_base_images(recipe) == ["python:3.13-slim"]
    path = tmp_path / "Dockerfile"
    path.write_text(recipe)
    buildaudit.pin_dockerfile_digests(path, {"python:3.13-slim": INDEX_DIGEST})
    rewritten_from = buildaudit._dockerfile_instructions(path.read_text())[0]
    assert buildaudit._FROM.fullmatch(rewritten_from).groups() == (
        f"python:3.13-slim@{INDEX_DIGEST}",
        "build",
    )
    assert "FROM private/fake" in path.read_text()
    assert buildaudit.external_base_images(path.read_text()) == [
        f"python:3.13-slim@{INDEX_DIGEST}"
    ]


@pytest.mark.parametrize("fault", ["duplicate", "bad_escape", "unfinished"])
def test_escape_errors_refused(tmp_path, fault):
    """Unsupported directives and incomplete continuations cannot become image refs."""
    recipes = {
        "duplicate": "# escape=`\n# escape=`\nFROM python:3.13-slim\n",
        "bad_escape": "# escape=x\nFROM python:3.13-slim\n",
        "unfinished": "# escape=`\nFROM python:3.13-slim `\n",
    }
    with pytest.raises(buildaudit.BuildAuditError):
        buildaudit.external_base_images(recipes[fault])


@pytest.mark.parametrize("intermediate", [False, True])
def test_nested_output_link_refused_before_tracker(tmp_path, intermediate):
    """A corpus link cannot redirect nested skill publication or private tracking."""
    source = tmp_path / "skills/group/name"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("Review code")
    out = tmp_path / "out"
    out.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    if intermediate:
        (out / "group").symlink_to(outside, target_is_directory=True)
    else:
        (out / "group").mkdir()
        (out / "group/name").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="linked"):
        batch.discover_skills(tmp_path / "skills", out, tmp_path / "state")
    assert not (tmp_path / "state").exists() and list(outside.iterdir()) == []


def test_tracker_rechecks_output_descendants(tmp_path):
    """A link installed after discovery is refused before tracker persistence."""
    source = tmp_path / "skills/group"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("Review code")
    out = tmp_path / "out"
    out.mkdir()
    state = tmp_path / "state"
    specs = batch.discover_skills(tmp_path / "skills", out, state)
    (out / "group").symlink_to(tmp_path, target_is_directory=True)
    config = batch.BatchConfig(
        tmp_path / "skills", out, state, "model", "low", "version", "image"
    )
    with pytest.raises(ValueError, match="linked"):
        batch.create_batch_tracker(config, specs)
    assert not state.exists()


def test_long_source_names_are_stable_bounded_and_distinct(tmp_path):
    """Flattened skill components fit filesystem bounds without losing identity."""
    long = "part/" * 80 + "sample"
    first = output.safe_name(long)
    assert len(first.encode()) <= 100
    assert first == output.safe_name(long)
    assert first != output.safe_name(long + "other")
    assert output.safe_name("short_name") == "short-name"
    assert len(output.format_task_name(long).encode()) < 255
    assert len(generator._safe_name("é" * 200).encode()) <= 100
    assert generator._safe_name("Short_Name") == "Short_Name"


@pytest.mark.parametrize("phase", ["planner", "creator"])
@pytest.mark.parametrize("fault", ["fifo", "oversized", "symlink", "hardlink"])
def test_generated_control_files_refused_without_following(
    tmp_path, monkeypatch, phase, fault
):
    """Both control reads refuse special, aliased and oversized files."""
    source = source_bundle(tmp_path)
    runner = _runner(tmp_path)
    workspaces = []
    opened = []
    actual_open = os.open
    actual_read = Path.read_text

    def following_read(path, *args, **kwargs):
        """Make original following FIFO reads fail immediately instead of hanging."""
        if fault == "fifo" and path.name in ("workflows.json", "creator-result.json"):
            raise AssertionError("following control read would block on FIFO")
        return actual_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", following_read)

    def open_descriptor(path, flags, *args, **kwargs):
        """Check nonblocking refusal even when a FIFO would hang a following read."""
        if Path(path).name in ("workflows.json", "creator-result.json"):
            opened.append(flags)
            if not flags & os.O_NONBLOCK:
                raise AssertionError("control read would block")
        return actual_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(generator.os, "open", open_descriptor)

    def produce(**kwargs):
        """Leave the controlled output type without executing the creator."""
        workspace = kwargs["workspace"]
        workspaces.append(workspace)
        path = workspace / (
            "workflows.json" if phase == "planner" else "creator-result.json"
        )
        outside = tmp_path / "control-reference"
        outside.write_text("{}")
        if fault == "fifo":
            os.mkfifo(path)
        elif fault == "oversized":
            payload = (
                {"workflows": []}
                if phase == "planner"
                else _result(axes.sample_axes(source, 0)).to_dict()
            )
            path.write_text(json.dumps(payload) + " " * (64 * 1024 + 1))
        elif fault == "symlink":
            path.symlink_to(outside)
        else:
            os.link(outside, path)
        return ""

    monkeypatch.setattr(runner, "_run_codex", produce)
    with pytest.raises(generator.GeneratorError, match="control|regular|64|link"):
        if phase == "planner":
            runner._analyze_once(source, state_dir=tmp_path, max_workflows=1)
        else:
            runner._create_once(
                source,
                task_name="task_sample",
                variant_index=0,
                state_dir=tmp_path,
                axes=axes.sample_axes(source, 0),
            )
    assert opened and all(
        flags & os.O_NOFOLLOW and flags & os.O_NONBLOCK for flags in opened
    )
    assert all(not workspace.exists() for workspace in workspaces)
    runner.close()


@pytest.mark.parametrize("field", ["name", "description", "license"])
def test_yaml_alias_expansion_refused_before_normalization(tmp_path, field):
    """Compact alias graphs cannot amplify when host metadata is normalized."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text(
        f"---\na: &a [one, two]\nb: &b [*a, *a]\n{field}: [*b, *b]\n---\nReview code\n"
    )
    with pytest.raises(bundle.BundleError, match="aliases"):
        bundle.load_skill_bundle(source)


@pytest.mark.parametrize("fault", ["depth", "nodes", "name", "description"])
def test_metadata_structure_is_bounded_and_scalar(tmp_path, fault):
    """Host metadata conversion rejects deep graphs, excess nodes and nontext labels."""
    source = tmp_path / "source"
    source.mkdir()
    value = (
        "license: " + "[" * 17 + "1" + "]" * 17
        if fault == "depth"
        else "license: [" + ",".join("1" for _ in range(2200)) + "]"
        if fault == "nodes"
        else f"{fault}: [bad, label]"
    )
    (source / "SKILL.md").write_text("---\n" + value + "\n---\nReview code\n")
    with pytest.raises(bundle.BundleError, match="metadata|text"):
        bundle.load_skill_bundle(source)


def test_structured_license_without_alias_stays_supported(tmp_path):
    """Normal small structured license metadata keeps its established JSON form."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: sample\ndescription: Review code\nlicense:\n"
        "  spdx: MIT\n  files: [LICENSE]\n---\nReview code\n"
    )
    loaded = bundle.load_skill_bundle(source)
    assert loaded.name == "sample" and loaded.description == "Review code"
    assert json.loads(loaded.license) == {"spdx": "MIT", "files": ["LICENSE"]}


@pytest.mark.parametrize(
    "instruction",
    [
        "RUN --network=host true",
        "RUN --network=default true",
        "RUN --network=$NET true",
        "RUN\t--network=host true",
        "RUN --security=insecure true",
        "ONBUILD RUN --network=host true",
    ],
)
def test_candidate_run_cannot_override_offline_build(instruction):
    """Explicit network/security entitlements cannot weaken the host build policy."""
    with pytest.raises(buildaudit.BuildAuditError, match="network|entitlements"):
        buildaudit.external_base_images("FROM python:3.13-slim\n" + instruction + "\n")


@pytest.mark.parametrize(
    "instruction",
    [
        "RUN --network=none true",
        "RUN --security=sandbox true",
        "RUN curl https://example.com/input -o /input",
    ],
)
def test_run_default_has_no_lexical_download_blacklist(instruction):
    """The actual offline boundary governs ordinary shell text and explicit none."""
    assert buildaudit.external_base_images(
        "FROM python:3.13-slim\n" + instruction + "\n"
    ) == ["python:3.13-slim"]


def test_both_tag_cases_are_inventoried_and_pinned(tmp_path):
    """Within one recipe exact registry refs remain distinct from stage alias keys."""
    recipe = (
        "FROM repo/image:Release AS first\n"
        "FROM repo/image:release AS second\n"
        "COPY --from=first /input /input\n"
    )
    refs = ["repo/image:Release", "repo/image:release"]
    assert buildaudit.external_base_images(recipe) == refs
    path = tmp_path / "Dockerfile"
    path.write_text(recipe)
    pins = dict(zip(refs, ["sha256:" + "a" * 64, "sha256:" + "b" * 64], strict=True))
    buildaudit.pin_dockerfile_digests(path, pins)
    assert all(f"{ref}@{pin}" in path.read_text() for ref, pin in pins.items())


def test_host_config_declares_offline_task_builds(tmp_path):
    """Generated GE metadata keeps both source roles on the offline build contract."""
    source = source_bundle(tmp_path)
    task = _task(tmp_path / "task", source, _result(axes.sample_axes(source, 0)))
    from ge_core.plugins.skill2env._upstream.task_config import (
        validate_harbor_task_toml,
    )

    config = validate_harbor_task_toml((task / "task.toml").read_text())
    assert config.metadata["ge"]["build_network"] == {
        "mode": "none",
        "allowed_hosts": [],
    }


def test_standalone_harbor_offline_overlay_survives_grader_config(
    tmp_path, monkeypatch
):
    """Trusted overlay kwargs survive Harbor's separate-grader field clearing."""
    seen = []

    async def create(config):
        """Capture Job's actual execution config without starting containers."""
        seen.append(config)
        overlay = config.environment.kwargs["extra_docker_compose"][0]
        assert json.loads(overlay.read_text()) == {
            "services": {"main": {"build": {"network": "none"}}}
        }
        grader_config = config.environment.model_copy(
            update={"extra_docker_compose": []}
        )
        assert grader_config.kwargs["extra_docker_compose"] == [overlay]
        trial = SimpleNamespace(
            trial_name="trial",
            exception_info=None,
            verifier_result=SimpleNamespace(rewards={"answer": 1}),
        )

        async def run():
            """Return one successful verifier result while the overlay is present."""
            assert overlay.is_file()
            return SimpleNamespace(trial_results=[trial])

        return SimpleNamespace(run=run, job_dir=tmp_path / "jobs")

    monkeypatch.setattr(buildaudit.Job, "create", create)
    task = tmp_path / "task"
    task.mkdir()
    assert buildaudit.HarborTrialRunner().run(
        task, agent="oracle", jobs_dir=tmp_path / "jobs"
    ) == {"answer": 1}
    assert len(seen) == 1
    assert not seen[0].environment.kwargs["extra_docker_compose"][0].exists()


@pytest.mark.parametrize("change", ["mode", "link"])
def test_staging_rechecks_source_after_copy(tmp_path, monkeypatch, change):
    """Changes during staging are detected even if the final copied bytes match."""
    source = source_bundle(tmp_path)
    (source.root / "other.txt").write_text("admitted content")
    (source.root / "linked.txt").symlink_to("reference.txt")
    source = bundle.load_skill_bundle(source.root)
    original = generator.shutil.copyfileobj

    def copy(handle, staged, *args, **kwargs):
        """Mutate one admitted property while leaving copied content unchanged."""
        result = original(handle, staged, *args, **kwargs)
        if Path(staged.name).name == "reference.txt":
            if change == "mode":
                (source.root / "reference.txt").chmod(0o755)
            else:
                (source.root / "linked.txt").unlink()
                (source.root / "linked.txt").symlink_to("other.txt")
        return result

    monkeypatch.setattr(generator.shutil, "copyfileobj", copy)
    with pytest.raises(generator.GeneratorError, match="changed"):
        generator._stage_bundle(source, tmp_path / "staged")


def test_version_probe_has_no_network_or_native_login(tmp_path, monkeypatch):
    """Trusted image version checks do not receive creator egress or credentials."""
    runner = _runner(tmp_path, container_args=("--network", "container:ge-enforced"))
    commands = []

    def command(args, **kwargs):
        """Return a known image ID and version without a daemon."""
        commands.append(args)
        value = "sha256:" + "a" * 64 if "--format" in args else "codex 0.146.0"
        return subprocess.CompletedProcess(args, 0, value, "")

    monkeypatch.setattr(generator, "_host_command", command)
    monkeypatch.setattr(generator.shutil, "which", lambda *a: "/mock/docker")
    monkeypatch.setattr(runner, "_check_command_sandbox", lambda: None)
    try:
        runner.prepare()
        probe = next(c for c in commands if "--version" in c)
        assert probe[probe.index("--network") + 1] == "none"
        assert str(runner.auth_json) not in " ".join(probe)
    finally:
        runner.close()


@pytest.mark.parametrize(
    "network", [(), ("--network", "container:owner"), ("--network=container:owner",)]
)
def test_offline_sandbox_probe_retains_job_cleanup_and_resource_args(
    tmp_path, monkeypatch, network
):
    """Probe network is offline while job labels and resource bounds remain in force."""
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    label = "ge.skill2env.job-id=probe-control"
    runner = generator.ContainerizedCodexRunner(
        auth_json=auth, container_args=(*network, "--label", label, "--memory", "4096m")
    )
    commands = []

    def command(argv, **kwargs):
        """Capture the bounded fake-login probe without starting a Docker process."""
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 3, "", "")

    monkeypatch.setattr(generator, "_host_command", command)
    with pytest.raises(generator.GeneratorError, match="command sandbox"):
        runner._check_command_sandbox()
    argv = commands[0]
    assert argv[argv.index("--label") + 1] == label
    assert argv[argv.index("--memory") + 1] == "4096m"
    assert argv.count("--network") == 1 and argv[argv.index("--network") + 1] == "none"
    assert not any("container:owner" in arg for arg in argv)
