"""Docker operand policy and task-relative credentials preserve supported inputs."""

import subprocess

import pytest
from test_upstream_audit import IMAGE_CONFIGS, INDEX_DIGEST, RAW_INDEX, _lookup_commands
from test_upstream_lifecycle import _bundle, _result, _task

from ge_core.plugins.skill2env._upstream import buildaudit, validation
from ge_core.plugins.skill2env._upstream.axes import sample_axes


def _candidate(tmp_path, dockerfile, *, grader_dockerfile="FROM python:3.12-slim\n"):
    """Write the actual task writer's output with a controlled Dockerfile."""
    bundle = _bundle(tmp_path / "source")
    result = _result(sample_axes(bundle, 0))
    task = _task(tmp_path / "task", bundle, result)
    (task / "environment/Dockerfile").write_text(dockerfile)
    (task / "tests/Dockerfile").write_text(grader_dockerfile)
    return task, bundle, result


def _audit(
    tmp_path,
    monkeypatch,
    dockerfile,
    *,
    registry_status=0,
    grader_dockerfile="FROM python:3.12-slim\n",
):
    """Run the real auditor with fake registry bytes and observable trial calls."""
    task, _, _ = _candidate(tmp_path, dockerfile, grader_dockerfile=grader_dockerfile)
    registry_calls, trial_calls = [], []

    def inspect(args, **kwargs):
        """Return manifest bytes and pinned image configs without network."""
        registry_calls.append(args)
        payload = RAW_INDEX if "--raw" in args else IMAGE_CONFIGS
        return subprocess.CompletedProcess(args, registry_status, payload, "offline")

    class Runner:
        """Expose trial admission without executing task containers."""

        def run(self, task_dir, *, agent, jobs_dir):
            """Record the admitted agent and return its expected acceptance reward."""
            trial_calls.append(agent)
            return {"reward": 1 if agent == "oracle" else 0}

    monkeypatch.setattr(buildaudit, "_docker", inspect)
    report = buildaudit.BuildAuditor(trial_runner=Runner(), registry_attempts=1).audit(
        task, audit_dir=tmp_path / "audit"
    )
    return report, registry_calls, trial_calls


@pytest.mark.parametrize(
    "instruction",
    [
        "ADD local.tar /app/$TARGET",
        'ADD ["local.tar", "/app/${TARGET}"]',
        'ADD --chown=$OWNER --chmod=$MODE "local asset.tar" /app/$TARGET',
        'ADD --chown=$OWNER ["owner\'s.tar", "local.tar", "/app/$TARGET"]',
        "ADD --exclude=https://example.invalid/pattern local.tar /app/$TARGET",
        "ADD local.tar second.tar /app/$TARGET",
        "ADD <<'CONTENT' /app/$TARGET\nhttps://example.invalid/$NOT_A_SOURCE\nCONTENT",
        'ADD ["<<literal.tar", "/app/$TARGET"]',
    ],
)
def test_local_add_sources_ignore_destination_flags_and_heredoc_body(
    tmp_path, monkeypatch, instruction
):
    """Only ADD source operands decide remote or variable source refusal."""
    report, registry, trials = _audit(
        tmp_path, monkeypatch, "FROM python:3.12-slim\n" + instruction + "\n"
    )
    assert report.ok, report.errors
    assert report.base_image_digests == {"python:3.12-slim": INDEX_DIGEST}
    assert registry == _lookup_commands("python:3.12-slim")
    assert trials == ["oracle", "nop"]


@pytest.mark.parametrize(
    "instruction",
    [
        "ADD $SOURCE /app/static",
        'ADD ["${SOURCE}", "/app/static"]',
        "ADD --chown=$OWNER local.tar $SECOND /app/static",
        'ADD --chown=$OWNER ["local.tar", "https://example.invalid/data", "/app"]',
        "ADD https://example.invalid/data /app/static",
        "ADD git://example.invalid/repo /app/static",
        "ADD git@example.invalid:repo /app/static",
        "ADD local.tar\n",
        'ADD ["local.tar", 5, "/app"]',
    ],
)
def test_remote_variable_or_malformed_add_refuses_before_registry_and_trials(
    tmp_path, monkeypatch, instruction
):
    """Unsupported sources fail policy before registry or Harbor execution."""
    report, registry, trials = _audit(
        tmp_path, monkeypatch, "FROM python:3.12-slim\n" + instruction + "\n"
    )
    assert report.status == "rejected"
    assert report.reason_code == "base_image_policy"
    assert registry == []
    assert trials == []


@pytest.mark.parametrize(
    "instruction",
    [
        "COPY --from=private.invalid/hidden:latest /secret /app",
        'COPY --chown=1000 --from=alpine:3.20 ["/secret", "/app"]',
        "RUN --mount=type=bind,from=alpine:3.20,target=/mnt true",
        'RUN --mount="type=bind,from=private.invalid/hidden:latest,target=/mnt" true',
        'RUN --mount="type=bind,from=private.invalid/hidden:latest,'
        'target=/space dir" true',
        "RUN --mount=type=bind,from=python:3.12-slim,target=/one "
        "--mount=type=bind,from=alpine:3.20,target=/two true",
        "COPY --from=$IMAGE /secret /app",
        "COPY --from=8 /secret /app",
    ],
)
def test_untracked_image_dependencies_refuse_before_registry_and_trials(
    tmp_path, monkeypatch, instruction
):
    """COPY and RUN cannot pull image bytes outside the audited FROM inventory."""
    report, registry, trials = _audit(
        tmp_path, monkeypatch, "FROM python:3.12-slim\n" + instruction + "\n"
    )
    assert report.status == "rejected"
    assert report.reason_code == "base_image_policy"
    assert registry == []
    assert trials == []


@pytest.mark.parametrize(
    "dockerfile",
    [
        "FROM python:3.12-slim AS build\nFROM build AS final\n"
        "COPY --from=build /app /result\n",
        "FROM python:3.12-slim AS build\nFROM scratch\n"
        'COPY --from=0 ["/app", "/result"]\n',
        "FROM python:3.12-slim AS build\nFROM scratch\n"
        "RUN --mount=type=bind,from=BUILD,target=/mnt true\n",
        "FROM python:3.12-slim AS build\nFROM scratch\n"
        'RUN --mount="type=bind,from=BUILD,target=/space dir" echo \'unbalanced\n',
        "FROM python:3.12-slim\nCOPY --from=python:3.12-slim /app /result\n",
        "FROM python:3.12-slim\nRUN <<'EOF'\n"
        "COPY --from=private.invalid/body /fake /fake\nEOF\n",
    ],
)
def test_audited_images_and_real_stage_aliases_indices_remain_supported(
    tmp_path, monkeypatch, dockerfile
):
    """Reachable stages and heredoc text preserve one audited base lookup."""
    report, registry, trials = _audit(tmp_path, monkeypatch, dockerfile)
    assert report.ok, report.errors
    assert report.base_image_digests == {"python:3.12-slim": INDEX_DIGEST}
    assert registry == _lookup_commands("python:3.12-slim")
    assert trials == ["oracle", "nop"]


def test_dependency_check_uses_existing_default_final_stage_closure(
    tmp_path, monkeypatch
):
    """An unreachable stage lies outside the default target's dependency set."""
    report, registry, trials = _audit(
        tmp_path,
        monkeypatch,
        "FROM python:3.12-slim AS unused\n"
        "COPY --from=private.invalid/unused /unused /unused\n"
        "FROM alpine:3.20\nRUN true\n",
    )
    assert report.ok, report.errors
    assert report.base_image_digests == {
        "python:3.12-slim": INDEX_DIGEST,
        "alpine:3.20": INDEX_DIGEST,
    }
    assert registry == (
        _lookup_commands("python:3.12-slim") + _lookup_commands("alpine:3.20")
    )
    assert trials == ["oracle", "nop"]


@pytest.mark.parametrize(
    "pin", ["sha256:" + "f" * 64, "sha512:" + "f" * 128, "sha256:bad"]
)
def test_bad_candidate_pin_is_policy_failure_not_registry_outage(
    tmp_path, monkeypatch, pin
):
    """Returned mismatched bytes and unsupported pin formats reject the candidate."""
    report, registry, trials = _audit(
        tmp_path, monkeypatch, f"FROM python:3.12-slim@{pin}\n"
    )
    assert report.status == "rejected"
    assert report.reason_code == "base_image_policy"
    assert trials == []
    assert registry == (
        [_lookup_commands(f"python:3.12-slim@{pin}")[0]]
        if pin.startswith("sha256:") and len(pin) == 71
        else []
    )


def test_real_registry_failure_remains_infrastructure_failure(tmp_path, monkeypatch):
    """A valid pin with transport failure retains the outage classification."""
    report, registry, trials = _audit(
        tmp_path,
        monkeypatch,
        f"FROM python:3.12-slim@{INDEX_DIGEST}\n",
        registry_status=1,
    )
    assert report.status == "infra_failed"
    assert report.reason_code == "registry_unavailable"
    assert registry == [_lookup_commands(f"python:3.12-slim@{INDEX_DIGEST}")[0]]
    assert trials == []


def test_exact_pinned_manifest_still_reaches_both_trials(tmp_path, monkeypatch):
    """Matching immutable manifest bytes remain accepted and recorded unchanged."""
    reference = f"python:3.12-slim@{INDEX_DIGEST}"
    report, registry, trials = _audit(
        tmp_path,
        monkeypatch,
        f"FROM {reference}\n",
        grader_dockerfile=f"FROM {reference}\n",
    )
    assert report.ok, report.errors
    assert report.base_image_digests == {reference: INDEX_DIGEST}
    assert registry == _lookup_commands(reference)
    assert trials == ["oracle", "nop"]


def test_codex_workspace_parent_does_not_make_task_assets_credentials(tmp_path):
    """The workspace's Codex directory is outside the public task boundary."""
    task, bundle, result = _candidate(
        tmp_path / ".codex/jobs", "FROM python:3.12-slim\n"
    )
    checked = validation.TaskPostChecker().check(
        task, expected_name="sample", bundle=bundle, creator_result=result
    )
    assert checked.ok, checked.errors
    assert checked.checks["privacy"]


@pytest.mark.parametrize(
    "relative",
    [
        "environment/.codex/login.json",
        "environment/.CoDeX/login.json",
        "environment/AUTH.JSON",
    ],
)
def test_task_relative_codex_credentials_are_refused_case_insensitively(
    tmp_path, relative
):
    """Internal login directories and auth files remain forbidden in either case."""
    task, bundle, result = _candidate(tmp_path, "FROM python:3.12-slim\n")
    private = task / relative
    private.parent.mkdir(parents=True, exist_ok=True)
    private.write_text('{"fake":"NOT_A_CREDENTIAL"}')
    checked = validation.TaskPostChecker().check(
        task, expected_name="sample", bundle=bundle, creator_result=result
    )
    assert not checked.ok
    assert any("Codex credentials" in error for error in checked.errors)


@pytest.mark.parametrize(
    "private,public",
    [
        ("tests/test.sh", "environment/tests/test.sh"),
        ("tests/rubric.md", "environment/repo/policy.txt"),
        ("solution/solve.sh", "environment/assets/renamed.txt"),
        ("tests/fixtures/expected.bin", "environment/repo/data.bin"),
    ],
)
def test_environment_refuses_private_grading_bytes_even_after_renaming(
    tmp_path, private, public
):
    """Private verifier and solution bytes cannot become solver context assets."""
    task, bundle, result = _candidate(tmp_path, "FROM python:3.12-slim\nCOPY . /app\n")
    source = task / private
    source.parent.mkdir(parents=True, exist_ok=True)
    if not source.exists():
        source.write_bytes(b"\xff\x00expected private output\x80" * 10000)
    target = task / public
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(source.read_bytes())
    checked = validation.TaskPostChecker().check(
        task, expected_name="sample", bundle=bundle, creator_result=result
    )
    assert not checked.ok
    assert any("private grading file bytes" in error for error in checked.errors)
    assert not checked.checks["privacy"]


@pytest.mark.parametrize("control", ["project_tests", "empty_file", "changed_bytes"])
def test_copy_guard_preserves_unrelated_project_tests_and_exact_match_limit(
    tmp_path, control
):
    """Empty and different bytes do not attest a private grading copy."""
    task, bundle, result = _candidate(
        tmp_path, "FROM python:3.12-slim\nCOPY repo/tests /app/tests\n"
    )
    public = task / "environment/repo/tests/test.sh"
    public.parent.mkdir(parents=True)
    if control == "empty_file":
        (task / "tests/empty.txt").write_bytes(b"")
        public.write_bytes(b"")
    elif control == "changed_bytes":
        public.write_bytes((task / "tests/test.sh").read_bytes() + b"# changed\n")
    else:
        public.write_text("#!/bin/sh\nprintf 'project unit test'\n")
    checked = validation.TaskPostChecker().check(
        task, expected_name="sample", bundle=bundle, creator_result=result
    )
    assert checked.ok, checked.errors
    assert checked.checks["privacy"]


def test_same_role_build_recipe_is_not_private_grading_material(tmp_path):
    """Only the exact grader/solver build-recipe pair may share identical bytes."""
    task, bundle, result = _candidate(tmp_path, "FROM python:3.12-slim\n")
    (task / "tests/Dockerfile").write_bytes(
        (task / "environment/Dockerfile").read_bytes()
    )
    checked = validation.TaskPostChecker().check(
        task, expected_name="sample", bundle=bundle, creator_result=result
    )
    assert checked.ok, checked.errors


@pytest.mark.parametrize(
    "private,public",
    [
        ("tests/Dockerfile", "environment/renamed-recipe.txt"),
        ("tests/nested/Dockerfile", "environment/assets/Dockerfile"),
    ],
)
def test_arbitrary_dockerfile_names_do_not_bypass_private_copy_check(
    tmp_path, private, public
):
    """Recipe exemption is bound to both exact paths, not a general filename rule."""
    task, bundle, result = _candidate(tmp_path, "FROM python:3.12-slim\n")
    source = task / private
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("FROM python:3.12-slim\nRUN echo private-grader-setup\n")
    target = task / public
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(source.read_bytes())
    checked = validation.TaskPostChecker().check(
        task, expected_name="sample", bundle=bundle, creator_result=result
    )
    assert not checked.ok
    assert any("private grading file bytes" in error for error in checked.errors)


def test_grading_fingerprints_stream_binary_assets_with_bounded_updates(
    tmp_path, monkeypatch
):
    """The real checker hashes large binary grading assets in at most 64 KiB pieces."""
    task, bundle, result = _candidate(tmp_path, "FROM python:3.12-slim\n")
    payload = b"\xff\x00private binary\x80" * 20000
    (task / "tests/private.bin").write_bytes(payload)
    (task / "environment/renamed.bin").write_bytes(payload)
    updates = []
    original = validation.hashlib.sha256

    class Digest:
        """Observe bounded updates while delegating the actual cryptographic hash."""

        def __init__(self):
            """Create an unmodified SHA-256 digest for the streamed asset."""
            self.inner = original()

        def update(self, chunk):
            """Reject whole-file buffering and record the actual hashed chunk length."""
            assert 0 < len(chunk) <= 64 * 1024
            updates.append(len(chunk))
            self.inner.update(chunk)

        def digest(self):
            """Return the actual hash bytes for the checker's identity comparison."""
            return self.inner.digest()

    monkeypatch.setattr(validation.hashlib, "sha256", Digest)
    checked = validation.TaskPostChecker().check(
        task, expected_name="sample", bundle=bundle, creator_result=result
    )
    assert not checked.ok
    assert any("private grading file bytes" in error for error in checked.errors)
    assert updates.count(64 * 1024) >= 4


@pytest.mark.parametrize("relative", ["tests/private.bin", "environment/asset.bin"])
def test_unreadable_grading_copy_scan_refuses_instead_of_claiming_clean(
    tmp_path, monkeypatch, relative
):
    """Either unreadable side of the comparison prevents a clean privacy result."""
    task, bundle, result = _candidate(tmp_path, "FROM python:3.12-slim\n")
    target = task / relative
    target.write_bytes(b"private comparison fixture")
    original = type(target).open

    def open_file(path, mode="r", *args, **kwargs):
        """Inject only a binary fingerprint read failure, keeping other checks real."""
        if path == target and mode == "rb":
            raise OSError("private fingerprint read failed")
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(type(target), "open", open_file)
    checked = validation.TaskPostChecker().check(
        task, expected_name="sample", bundle=bundle, creator_result=result
    )
    assert not checked.ok
    assert any(
        "cannot scan private grading copies" in error for error in checked.errors
    )


@pytest.mark.parametrize(
    "grader",
    [
        "FROM scratch\n",
        "FROM private.invalid/secret:latest\n",
        "FROM python:3.12-slim\nCOPY --from=private.invalid/secret /secret /grader\n",
        "FROM python:3.12-slim\nADD https://example.invalid/verifier /grader\n",
        "FROM python:3.12-slim@sha512:bad\n",
    ],
)
def test_separate_grader_recipe_uses_the_same_public_source_policy(
    tmp_path, monkeypatch, grader
):
    """Grader image sources cannot evade the solver's registry and operand policy."""
    report, registry, trials = _audit(
        tmp_path, monkeypatch, "FROM python:3.12-slim\n", grader_dockerfile=grader
    )
    assert report.status == "rejected"
    assert report.reason_code == "base_image_policy"
    assert trials == []
    assert registry == (
        _lookup_commands("python:3.12-slim") if "sha512:bad" in grader else []
    )


@pytest.mark.parametrize("same_base", [True, False])
def test_both_role_recipes_are_pinned_before_trials_with_shared_lookup_deduplication(
    tmp_path, monkeypatch, same_base
):
    """Both Dockerfiles receive pins while a shared image uses one registry query."""
    grader_base = "python:3.12-slim" if same_base else "alpine:3.20"
    report, registry, trials = _audit(
        tmp_path,
        monkeypatch,
        "FROM python:3.12-slim\n",
        grader_dockerfile=f"FROM {grader_base}\n",
    )
    assert report.ok, report.errors
    task = tmp_path / "task"
    assert (task / "environment/Dockerfile").read_text() == (
        f"FROM python:3.12-slim@{INDEX_DIGEST}\n"
    )
    assert (task / "tests/Dockerfile").read_text() == (
        f"FROM {grader_base}@{INDEX_DIGEST}\n"
    )
    assert report.task_digest == buildaudit.task_digest(task)
    assert report.base_image_digests == {
        "python:3.12-slim": INDEX_DIGEST,
        grader_base: INDEX_DIGEST,
    }
    assert registry == (
        _lookup_commands("python:3.12-slim")
        if same_base
        else _lookup_commands("python:3.12-slim") + _lookup_commands("alpine:3.20")
    )
    assert trials == ["oracle", "nop"]
