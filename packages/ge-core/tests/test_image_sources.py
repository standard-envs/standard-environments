import tomllib
from pathlib import Path

import pytest
import yaml

from ge_core.harbor.image_sources import (
    ImageReferenceBudgetError,
    ImageSourceError,
    compose_builds,
    dockerfile_bases,
    dockerfile_dependencies,
    dockerfile_stage_platforms,
    image_work_budget,
    inspect_image_sources,
)
from ge_core.harbor.source_environment import task_build_role

#: A code-review team task: its validator step grades in a separate container.
TEAM_TASK = (
    Path(__file__).resolve().parents[3]
    / "packages/plugins/code-review/evals/team-tasks/ge-d04"
)
#: The generator bundle that pins the team tasks' base images.
TEAM_BUNDLE = TEAM_TASK.parents[2] / "generator/bundle.toml"


def source_task(root: Path, *, approved: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "task.toml").write_text(
        '[metadata.ge]\nimage_policy = "on_demand"\n'
        '[metadata.ge.build_network]\nmode="allowlist"\n'
        'allowed_hosts=["registry-1.docker.io","auth.docker.io",'
        '"production.cloudflare.docker.com","production.cloudfront.docker.com",'
        '"docker-images-prod.6aa30f8b08e16409b46e0173d6de2f56.r2.cloudflarestorage.com",'
        '"dl-cdn.alpinelinux.org"]\n'
        '[environment]\ndocker_image = "task-base:1"\n'
        '[verifier]\nenvironment_mode = "separate"\n'
    )
    if approved:
        with (root / "task.toml").open("a") as stream:
            stream.write(
                '\n[metadata.ge.source_images]\n"alpine:3.22" = "docker.io/library/'
                'alpine@sha256:14358309a308569c32bdc37e2e0e9694be33a9d99e68afb0f5ff33cc1f695dce"\n'
            )
    for role, base in (("environment", "alpine:3.22"), ("tests", "task-base:1")):
        (root / role).mkdir()
        (root / role / "Dockerfile").write_text(
            f"FROM {base}\nRUN apk add --no-cache bash\n"
            f"RUN echo {role} > /{role}-built\n"
        )
    return root


def test_policy_is_explicit(tmp_path):
    (tmp_path / "task.toml").write_text('[environment]\ndocker_image="shared:1"')
    assert inspect_image_sources(tmp_path) is None


def test_verifier_builds_its_local_base_first(tmp_path):
    sources = inspect_image_sources(source_task(tmp_path))
    assert [r.key for r in sources.ordered("tests")] == [
        "environment/main",
        "tests/main",
    ]
    assert [r.key for r in sources.ordered("environment")] == ["environment/main"]
    assert sources.external_images == ()


def test_on_demand_tagged_compose_resolves_aliases_and_build_dependencies(tmp_path):
    """Apply Compose reset and override tags before inventorying source images."""
    root = source_task(tmp_path)
    helper = root / "environment" / "helper"
    helper.mkdir()
    (helper / "Dockerfile").write_text("FROM helper-base:1\n")
    (root / "environment" / "docker-compose.yaml").write_text(
        "services:\n"
        "  main:\n"
        "    image: !override task-base:1\n"
        "    build: !override {context: .}\n"
        "  external:\n"
        "    image: !override external:1\n"
        "    build: !reset null\n"
        "  helper:\n"
        "    image: !reset null\n"
        "    build: !override {context: helper}\n"
    )

    sources = inspect_image_sources(root)

    assert set(sources.aliases) == {"task-base:1"}
    assert sources.image_services == {"environment/external": "external:1"}
    assert sources.external_images == ("external:1",)
    recipes = {recipe.key: recipe for recipe in sources.recipes}
    assert recipes["environment/main"].dependencies == ("alpine:3.22",)
    assert recipes["environment/helper"].dependencies == ("helper-base:1",)
    assert recipes["environment/helper"].alias is None


def test_cycle_rejected(tmp_path):
    source_task(tmp_path)
    with (tmp_path / "task.toml").open("a") as f:
        f.write('[verifier.environment]\ndocker_image="grader:1"\n')
    (tmp_path / "environment/Dockerfile").write_text("FROM grader:1")
    with pytest.raises(ImageSourceError, match="cycle"):
        inspect_image_sources(tmp_path)


def test_escaping_context_symlink_rejected(tmp_path):
    source_task(tmp_path)
    (tmp_path / "environment/escape").symlink_to(tmp_path.parent)
    with pytest.raises(ImageSourceError, match="escapes"):
        inspect_image_sources(tmp_path)


def test_multistage_and_arg_dependencies():
    assert dockerfile_dependencies(
        "ARG BASE=alpine:3.22\nFROM $BASE AS a\nFROM scratch\nCOPY --from=a /a /a\n", {}
    ) == ("alpine:3.22",)
    with pytest.raises(ImageSourceError, match="unresolved"):
        dockerfile_dependencies("FROM ${UNKNOWN}", {})


def test_a_heredoc_python_import_is_not_a_stage():
    """Source-build parsing keeps heredoc bodies inside their RUN instruction."""
    text = (
        "FROM alpine:3.22\nRUN python - <<'PY'\n"
        "from megatron.core import parallel_state\nPY\n"
    )
    assert dockerfile_dependencies(text, {}) == ("alpine:3.22",)


def test_compose_contexts_and_shared_images(tmp_path):
    source_task(tmp_path)
    (tmp_path / "environment/side").mkdir()
    (tmp_path / "environment/side/Dockerfile").write_text("FROM task-base:1")
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  side:\n    build: ./side\n    image: task-side:1\n"
        "  db:\n    image: shared-db:1\n"
    )
    sources = inspect_image_sources(tmp_path)
    assert sources.external_images == ("shared-db:1",)
    assert [r.key for r in sources.ordered("environment")] == [
        "environment/main",
        "environment/side",
    ]


@pytest.mark.parametrize("build", ["{context: /tmp}", "{context: ., secrets: [token]}"])
def test_unsupported_build_never_silently_changes_behavior(tmp_path, build):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    build: {build}\n"
    )
    with pytest.raises(ImageSourceError):
        inspect_image_sources(tmp_path)


def test_copy_dependency_can_follow_other_options():
    assert dockerfile_dependencies(
        "FROM scratch\nCOPY --chown=1000:1000 --from=task-base:1 /src /dst", {}
    ) == ("task-base:1",)


def test_run_mount_bind_dependency_tracked():
    assert dockerfile_dependencies(
        "FROM scratch\nRUN --mount=type=bind,from=task-base:1,target=/src make -C /src",
        {},
    ) == ("task-base:1",)


def test_run_mount_bind_can_reference_earlier_stage_by_index():
    dockerfile = (
        "FROM base:1 AS base\n"
        "FROM scratch\n"
        "RUN --mount=type=bind,from=0,target=/src make -C /src\n"
    )
    assert dockerfile_dependencies(dockerfile, {}) == ("base:1",)


def test_run_multiple_mounts_all_tracked():
    dockerfile = (
        "FROM scratch\n"
        "RUN --mount=type=bind,from=task-base:1,target=/src "
        "--mount=type=cache,from=cache-base:1,target=/cache "
        "make -C /src\n"
    )
    assert dockerfile_dependencies(dockerfile, {}) == ("task-base:1", "cache-base:1")


def test_run_mount_ignores_types_without_from():
    assert (
        dockerfile_dependencies(
            "FROM scratch\nRUN --mount=type=tmpfs,target=/tmp echo hi\n", {}
        )
        == ()
    )


def test_run_mount_does_not_shlex_the_shell_command():
    # A trailing shell command with an unescaped apostrophe would raise from
    # shlex.split if the whole RUN line were tokenized; only the leading
    # --mount flag may be parsed.
    dockerfile = (
        "FROM scratch\n"
        "RUN --mount=type=bind,from=task-base:1,target=/src "
        "echo it's fine && echo done\n"
    )
    assert dockerfile_dependencies(dockerfile, {}) == ("task-base:1",)


def test_heredoc_body_is_not_scanned_for_instructions():
    dockerfile = (
        "FROM task-base:1\n"
        "RUN <<EOF\n"
        "cat <<INNER > /tmp/gen.Dockerfile\n"
        "FROM something-else:1\n"
        "INNER\n"
        "EOF\n"
    )
    assert dockerfile_dependencies(dockerfile, {}) == ("task-base:1",)


def test_multiple_heredocs_on_one_run_are_both_skipped():
    dockerfile = "FROM task-base:1\nRUN <<A <<B\nFROM one:1\nA\nFROM two:1\nB\n"
    assert dockerfile_dependencies(dockerfile, {}) == ("task-base:1",)


def test_target_closure_ignores_unused_stages():
    dockerfile = (
        "FROM unused:1 AS debug\nFROM base:1 AS base\n"
        "FROM base AS selected\nCOPY --from=0 /src /dst\n"
        "FROM broken:1 AS later\n"
    )
    assert dockerfile_dependencies(dockerfile, {}, target="base") == ("base:1",)
    assert dockerfile_dependencies(dockerfile, {}, target="selected") == (
        "base:1",
        "unused:1",
    )
    assert dockerfile_dependencies(dockerfile, {}) == ("broken:1",)


@pytest.mark.parametrize("instruction", ["COPY", "ADD"])
def test_bare_copy_or_add_is_rejected(instruction):
    with pytest.raises(ImageSourceError, match="requires operands"):
        dockerfile_dependencies(f"FROM scratch\n{instruction}", {})


def test_arg_spacing_and_multiple_declarations():
    assert dockerfile_dependencies("ARG  BASE=alpine:3.22 \nFROM $BASE", {}) == (
        "alpine:3.22",
    )
    with pytest.raises(ImageSourceError, match="ARG"):
        dockerfile_dependencies("ARG BASE=alpine OTHER=busybox\nFROM $BASE", {})


@pytest.mark.parametrize("alias", ["8080", "ge-forbidden:1", "${IMAGE}"])
def test_external_compose_aliases_are_validated(tmp_path, alias):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  db:\n    image: {alias}\n"
    )
    with pytest.raises(ImageSourceError, match="alias"):
        inspect_image_sources(tmp_path)


@pytest.mark.parametrize("image_yaml", ['""', '" "', "null", "false", "0", "{}", "[]"])
def test_falsey_image_declaration_is_rejected_not_silently_coerced(
    tmp_path, image_yaml
):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  db:\n    image: {image_yaml}\n"
    )
    with pytest.raises(ImageSourceError, match="empty"):
        inspect_image_sources(tmp_path)


def test_structured_build_arg_value_is_rejected(tmp_path):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build: {context: ., args: {CONFIG: {mode: prod}}}\n"
    )
    with pytest.raises(ImageSourceError, match="scalar"):
        inspect_image_sources(tmp_path)


def test_selected_compose_target_omits_unused_local_cycle(tmp_path):
    source_task(tmp_path)
    with (tmp_path / "task.toml").open("a") as stream:
        stream.write('[verifier.environment]\ndocker_image="grader:1"\n')
    (tmp_path / "environment/Dockerfile").write_text(
        "FROM alpine:3.22 AS selected\nFROM grader:1 AS debug\n"
    )
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build: {context: ., target: selected}\n"
    )
    sources = inspect_image_sources(tmp_path)
    assert [r.key for r in sources.ordered("tests")] == [
        "environment/main",
        "tests/main",
    ]
    assert sources.base_images == ("alpine:3.22",)


@pytest.mark.parametrize(
    "platform", ["123", "{}", "[]", "true", "''", "' '", "'${ARCH}'"]
)
def test_platform_must_be_resolved_string(tmp_path, platform):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    platform: {platform}\n"
    )
    with pytest.raises(ImageSourceError, match="platform"):
        inspect_image_sources(tmp_path)


@pytest.mark.parametrize("service", ["main", "db"])
def test_profiles_are_refused_before_any_build(tmp_path, service):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  {service}:\n    image: service:1\n    profiles: [debug]\n"
    )
    with pytest.raises(ImageSourceError, match="profiles"):
        inspect_image_sources(tmp_path)


@pytest.mark.parametrize(
    "build", ["{context: ..}", "{context: ., dockerfile: ../tests/Dockerfile}"]
)
def test_agent_recipe_cannot_read_verifier_paths(tmp_path, build):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    build: {build}\n"
    )
    with pytest.raises(ImageSourceError, match="escapes"):
        inspect_image_sources(tmp_path)


@pytest.mark.parametrize("name", ["verifier-files", "docker-compose.yaml"])
def test_agent_symlinks_cannot_reach_verifier_directory(tmp_path, name):
    source_task(tmp_path)
    (tmp_path / "environment" / name).symlink_to(tmp_path / "tests")
    with pytest.raises(ImageSourceError, match="escapes"):
        inspect_image_sources(tmp_path)


def test_agent_role_directory_cannot_alias_verifier(tmp_path):
    source_task(tmp_path)
    (tmp_path / "environment/Dockerfile").unlink()
    (tmp_path / "environment").rmdir()
    (tmp_path / "environment").symlink_to(tmp_path / "tests")
    with pytest.raises(ImageSourceError, match="role directory"):
        inspect_image_sources(tmp_path)


def test_agent_cannot_consume_verifier_recipe_without_a_cycle(tmp_path):
    source_task(tmp_path)
    with (tmp_path / "task.toml").open("a") as stream:
        stream.write('[verifier.environment]\ndocker_image="grader:1"\n')
    (tmp_path / "tests/Dockerfile").write_text("FROM alpine:3.22")
    (tmp_path / "environment/Dockerfile").write_text("FROM grader:1")
    with pytest.raises(ImageSourceError, match="cannot depend on verifier"):
        inspect_image_sources(tmp_path)


def test_context_can_share_files_within_its_role(tmp_path):
    source_task(tmp_path)
    (tmp_path / "environment/sub").mkdir()
    (tmp_path / "environment/sub/Dockerfile").write_text("FROM alpine:3.22")
    (tmp_path / "environment/sub/shared").symlink_to(
        tmp_path / "environment/Dockerfile"
    )
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    platform: linux/amd64\n    build: ./sub\n"
    )
    sources = inspect_image_sources(tmp_path)
    assert sources.ordered("environment")[0].platform == "linux/amd64"
    assert [recipe.role for recipe in sources.ordered("tests")] == [
        "environment",
        "tests",
    ]


@pytest.mark.parametrize(
    "instruction",
    [
        "# this comment mentions <<EOF",
        'RUN echo "<<EOF"',
        "RUN echo '<<EOF'",
        r"RUN echo \<\<EOF",
        'RUN ["echo", "<<EOF"]',
        'ENV TEXT="<<EOF"',
    ],
)
def test_literal_heredoc_mentions_preserve_following_stage(instruction):
    text = f"FROM unused:1\n{instruction}\nFROM actual-base:1\n"
    assert dockerfile_dependencies(text, {}) == ("actual-base:1",)


@pytest.mark.parametrize("directive", ["RUN", "COPY", "ADD", "ONBUILD RUN"])
@pytest.mark.parametrize(
    "opener,closer",
    [("<<'END-DOC'", "END-DOC"), ('<<"END DOC"', "END DOC"), ("<<-END", "\tEND")],
)
def test_heredoc_instruction_boundaries(directive, opener, closer):
    text = f"FROM actual-base:1\n{directive} {opener} /tmp/out\nFROM fake:1\n{closer}\n"
    assert dockerfile_dependencies(text, {}) == ("actual-base:1",)


def test_heredoc_content_does_not_join_with_terminator():
    text = "FROM actual-base:1\nRUN <<EOF\nbackslash \\\nEOF\nRUN echo ok\n"
    assert dockerfile_dependencies(text, {}) == ("actual-base:1",)


@pytest.mark.parametrize("closer", [" EOF", "EOF ", "\tEOF"])
def test_heredoc_terminator_requires_exact_line(closer):
    with pytest.raises(ImageSourceError, match="unterminated.*heredoc"):
        dockerfile_dependencies(f"FROM actual-base:1\nRUN <<EOF\n{closer}\n", {})


def test_continued_instruction_with_comment_and_crlf():
    text = (
        "FROM \\\r\n# continue base\r\nactual-base:1\r\n"
        "RUN <<EOF\r\nFROM fake:1\r\nEOF\r\n"
    )
    assert dockerfile_dependencies(text, {}) == ("actual-base:1",)


def test_source_alias_consumers_are_not_registry_requirements(tmp_path):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  sibling:\n    image: task-base:1\n"
        "  external:\n    image: shared:1\n"
    )
    (tmp_path / "tests/Dockerfile").unlink()
    (tmp_path / "tests/docker-compose.yaml").write_text(
        "services:\n  main:\n    image: task-base:1\n"
    )
    sources = inspect_image_sources(tmp_path)
    assert sources.external_images == ("shared:1",)
    assert sources.image_services["environment/sibling"] == "task-base:1"
    assert [r.key for r in sources.ordered("tests")] == ["environment/main"]


def test_agent_image_only_consumer_cannot_use_verifier_recipe(tmp_path):
    source_task(tmp_path)
    with (tmp_path / "task.toml").open("a") as stream:
        stream.write('[verifier.environment]\ndocker_image="verifier:1"\n')
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  side:\n    image: verifier:1\n"
    )
    with pytest.raises(ImageSourceError, match="agent images cannot depend"):
        inspect_image_sources(tmp_path)


@pytest.mark.parametrize(
    "args",
    [
        "{CONFIG: [x]}",
        "{CONFIG: null}",
        "{CONFIG: 2026-09-09}",
        "{1: value}",
        '{"": value}',
        '{"A=B": value}',
        "[]",
        "[CONFIG=value]",
        "false",
    ],
)
def test_invalid_arg_types_are_not_stringified(tmp_path, args):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    build: {{context: ., args: {args}}}\n"
    )
    with pytest.raises(ImageSourceError, match="scalar values"):
        inspect_image_sources(tmp_path)


def test_explicit_scalar_build_args_preserve_compose_values(tmp_path):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build:\n      context: .\n"
        '      args: {TEXT: "", COUNT: 0, RATIO: 1.5, '
        "ENABLED: true, other-name: string}\n"
    )
    sources = inspect_image_sources(tmp_path)
    assert sources.recipes[0].args == {
        "TEXT": "",
        "COUNT": "0",
        "RATIO": "1.5",
        "ENABLED": "true",
        "other-name": "string",
    }


@pytest.mark.parametrize("onbuild", ["ONBUILD", "ONBUILD   ", "onbuild\t"])
def test_missing_onbuild_instruction_is_invalid_source(tmp_path, onbuild):
    source_task(tmp_path)
    (tmp_path / "environment/Dockerfile").write_text(f"FROM scratch\n{onbuild}\n")
    with pytest.raises(ImageSourceError, match="ONBUILD requires an instruction"):
        inspect_image_sources(tmp_path)


@pytest.mark.parametrize(
    "directives",
    [
        "# escape = `\n",
        "#ESCAPE=`\n",
        "# SYNTAX=docker/dockerfile:1\n# escape = `\n",
        "# check=skip=JSONArgsRecommended\n# escape = `\n",
        "# syntax = docker/dockerfile:1\n"
        "# ChEcK = skip=JSONArgsRecommended\n# EsCaPe = `\n",
    ],
)
def test_directive_spellings_preserve_buildkit_instruction_boundaries(directives):
    text = directives + "FROM actual-base:1\nRUN echo ok `\nFROM fake:1\n"
    assert dockerfile_dependencies(text, {}) == ("actual-base:1",)


@pytest.mark.parametrize(
    "prefix", ["\n", "# ordinary comment\n", "# unknown=value\n", "FROM ignored:1\n"]
)
def test_parser_directives_stop_at_first_non_directive(prefix):
    text = (
        prefix + "# escape = `\nFROM actual-base:1\nRUN echo ok `\nFROM final-base:1\n"
    )
    assert dockerfile_dependencies(text, {}) == ("final-base:1",)


def test_duplicate_directive_is_invalid_source():
    with pytest.raises(ImageSourceError, match="duplicate Dockerfile escape directive"):
        dockerfile_dependencies("# escape=`\n# escape=\\\nFROM scratch\n", {})


@pytest.mark.parametrize(
    "prefix",
    [
        '[ -n "$x" ] && cat',
        "[x] cat",
        '--mount=type=cache,target=/tmp [ -n "$x" ] && cat',
    ],
)
def test_shell_brackets_do_not_hide_heredoc(prefix):
    text = f"FROM actual-base:1\nRUN {prefix} <<EOF\nFROM fake:1\nEOF\n"
    assert dockerfile_dependencies(text, {}) == ("actual-base:1",)


@pytest.mark.parametrize(
    "instruction",
    ['RUN ["echo", "<<EOF"]', 'COPY ["<<EOF", "/file"]', 'ADD ["<<EOF", "/file"]'],
)
def test_actual_json_array_preserves_literal_heredoc_word(instruction):
    text = f"FROM actual-base:1\n{instruction}\nFROM final-base:1\n"
    assert dockerfile_dependencies(text, {}) == ("final-base:1",)


def test_non_string_json_array_is_invalid_source():
    with pytest.raises(ImageSourceError, match="only strings"):
        dockerfile_dependencies("FROM scratch\nRUN [1, null]\n", {})


@pytest.mark.parametrize("role", ["environment", "tests"])
def test_conflicting_source_alias_consumer_platform_is_refused(tmp_path, role):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    platform: linux/amd64\n"
    )
    with (tmp_path / role / "docker-compose.yaml").open("a") as stream:
        if role == "tests":
            stream.write("services:\n")
        stream.write("  consumer:\n    image: task-base:1\n    platform: linux/arm64\n")
    with pytest.raises(ImageSourceError, match="platform.*conflicts with source alias"):
        inspect_image_sources(tmp_path)


@pytest.mark.parametrize(
    "producer,consumer",
    [
        ("linux/amd64", "linux/amd64"),
        ("linux/arm64", "linux/arm64/v8"),
        ("linux/amd64", "linux/x86_64"),
    ],
)
def test_compatible_source_alias_platforms_are_preserved(tmp_path, producer, consumer):
    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    platform: {producer}\n"
        f"  side:\n    image: task-base:1\n    platform: {consumer}\n"
        "  db:\n    image: shared-db:1\n    platform: linux/arm64\n"
    )
    sources = inspect_image_sources(tmp_path)
    assert sources.image_service_platforms == {
        "environment/side": consumer,
        "environment/db": "linux/arm64",
    }
    assert sources.external_images == ("shared-db:1",)


@pytest.mark.parametrize("role", ["environment", "tests"])
def test_explicit_alias_consumer_requires_explicit_producer_platform(tmp_path, role):
    source_task(tmp_path)
    (tmp_path / role / "docker-compose.yaml").write_text(
        "services:\n  consumer:\n    image: task-base:1\n    platform: linux/arm64\n"
    )
    with pytest.raises(ImageSourceError, match="conflicts.*implicit platform"):
        inspect_image_sources(tmp_path)


@pytest.mark.parametrize("role", ["environment", "tests"])
def test_alias_consumer_and_producer_can_both_use_host_default(tmp_path, role):
    source_task(tmp_path)
    (tmp_path / role / "docker-compose.yaml").write_text(
        "services:\n  consumer:\n    image: task-base:1\n"
    )
    sources = inspect_image_sources(tmp_path)
    assert sources.image_services[f"{role}/consumer"] == "task-base:1"
    assert sources.image_service_platforms == {}
    assert sources.external_images == ()
    assert sources.ordered(role)[0].key == "environment/main"


@pytest.mark.parametrize("value", ["\0", "before\0after", "after\0"])
def test_build_arg_nul_is_rejected_as_invalid_source(tmp_path, value):
    import yaml

    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        yaml.safe_dump(
            {
                "services": {
                    "main": {"build": {"context": ".", "args": {"CONFIG": value}}}
                }
            }
        )
    )
    with pytest.raises(ImageSourceError, match="scalar values"):
        inspect_image_sources(tmp_path)


@pytest.mark.parametrize("prefix", ["", "docker.io/library/"])
def test_source_inspection_rejects_the_platform_sidecar_alias(tmp_path, prefix):
    from ge_core.gcp_batch.egress import sidecar_local_name

    source_task(tmp_path)
    manifest = tmp_path / "task.toml"
    manifest.write_text(
        manifest.read_text().replace("task-base:1", prefix + sidecar_local_name())
    )
    with pytest.raises(ImageSourceError, match="reserved platform image"):
        inspect_image_sources(tmp_path)


def test_image_only_platform_is_preserved_for_isolated_import(tmp_path):
    root = source_task(tmp_path)
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build: .\n  helper:\n"
        "    image: alpine:3.22\n    platform: linux/amd64\n"
    )
    sources = inspect_image_sources(root)
    assert sources.image_service_platforms == {"environment/helper": "linux/amd64"}


@pytest.mark.parametrize("value", ["true", "false"])
def test_native_compose_no_cache_is_retained(tmp_path, value):
    root = source_task(tmp_path)
    (root / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    build:\n      context: .\n      no_cache: {value}\n"
    )
    sources = inspect_image_sources(root)
    assert sources.recipes[0].no_cache is (value == "true")


@pytest.mark.parametrize("value", ['"true"', "1", "null"])
def test_compose_no_cache_requires_boolean(tmp_path, value):
    root = source_task(tmp_path)
    (root / "environment/docker-compose.yaml").write_text(
        f"services:\n  main:\n    build:\n      context: .\n      no_cache: {value}\n"
    )
    with pytest.raises(ImageSourceError, match="no_cache must be a boolean"):
        inspect_image_sources(root)


@pytest.mark.parametrize("prefix", ["", "\n", "# ordinary comment\n"])
def test_frontend_only_at_dockerfile_directive_position(tmp_path, prefix):
    root = source_task(tmp_path)
    (root / "environment/Dockerfile").write_text(
        prefix + "# syntax=docker/dockerfile:1.6\nFROM alpine:3.22\n"
    )
    sources = inspect_image_sources(root)
    frontend = "docker/dockerfile:1.6" if not prefix else None
    assert sources.recipes[0].frontend == frontend
    assert sources.recipes[0].dependencies == ("alpine:3.22",)
    assert ("docker/dockerfile:1.6" in sources.base_images) is (frontend is not None)


@pytest.mark.parametrize(
    "context,dockerfile",
    [
        ("${CONTEXT_DIR}", "side/Dockerfile"),
        ("${CONTEXT_DIR}/side", "Dockerfile"),
        ("${CONTEXT_DIR:-.}", "side/Dockerfile"),
        ("${CONTEXT_DIR:-.}/side", "Dockerfile"),
    ],
)
def test_native_compose_context_dir_uses_resolved_role_directory(
    tmp_path, monkeypatch, context, dockerfile
):
    """Resolve supported context placeholders from the role directory."""
    monkeypatch.chdir(tmp_path)
    root = source_task(Path("task"))
    (root / "environment/side").mkdir()
    (root / "environment/side/Dockerfile").write_text("FROM task-base:1\n")
    (root / "environment/docker-compose.yaml").write_text(
        f"services:\n  side:\n    build:\n      context: {context}\n"
        f"      dockerfile: {dockerfile}\n    image: task-side:1\n"
    )
    sources = inspect_image_sources(root)
    recipe = next(r for r in sources.recipes if r.key == "environment/side")
    expected_context = (
        root / "environment" if "/" not in context else root / "environment/side"
    )
    assert recipe.context == expected_context.resolve()
    assert recipe.dockerfile == (root / "environment/side/Dockerfile").resolve()


@pytest.mark.parametrize(
    "context", ["${CONTEXT_DIR}/../../outside", "${CONTEXT_DIR}/escape"]
)
def test_native_compose_context_dir_retains_containment(tmp_path, context):
    root = source_task(tmp_path / "task")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Dockerfile").write_text("FROM alpine:3.22\n")
    (root / "environment/escape").symlink_to(outside, target_is_directory=True)
    (root / "environment/docker-compose.yaml").write_text(
        yaml.safe_dump({"services": {"side": {"build": {"context": context}}}})
    )
    with pytest.raises(ImageSourceError, match="escapes task bundle"):
        inspect_image_sources(root)


def test_native_context_dir_does_not_interpolate_host_environment(
    tmp_path, monkeypatch
):
    root = source_task(tmp_path / "task")
    monkeypatch.setenv("ARBITRARY_CONTEXT", str((root / "environment").resolve()))
    (root / "environment/docker-compose.yaml").write_text(
        yaml.safe_dump({"services": {"side": {"build": "${ARBITRARY_CONTEXT}"}}})
    )
    with pytest.raises(ImageSourceError, match="missing Dockerfile or build context"):
        inspect_image_sources(root)


def test_native_context_dir_does_not_change_prebuilt_policy(tmp_path):
    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "task.toml").write_text('[environment]\ndocker_image = "shared:1"\n')
    (root / "environment/docker-compose.yaml").write_text(
        yaml.safe_dump({"services": {"side": {"build": "${CONTEXT_DIR}/../outside"}}})
    )
    assert inspect_image_sources(root) is None


def test_declared_build_files_names_each_role_dockerfile_inside_its_role() -> None:
    from ge_core.harbor.image_sources import declared_build_files

    compose = {
        "environment": (
            "services:\n"
            "  main: {build: {context: build, dockerfile: agent.Dockerfile}}\n"
            "  side: {build: '${CONTEXT_DIR}/side'}\n"
            "  escape: {build: {context: ../../outside}}\n"
        ),
        "tests": "services: [\n",
    }
    assert declared_build_files(compose) == {
        "environment/Dockerfile",
        "environment/build/agent.Dockerfile",
        "environment/side/Dockerfile",
        "tests/Dockerfile",
    }


@pytest.mark.parametrize("context", ["/environment/side", "../../outside"])
async def test_an_escaping_build_context_escapes_a_stored_task_as_it_does_on_disk(
    tmp_path, context
):
    """Review (layer 2): a manifest path re-rooted an absolute context inside the
    tree, so a stored task admitted what the same task on disk refuses."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.task_tree import load_manifest_tree

    root = source_task(tmp_path / "task")
    (root / "environment/side").mkdir()
    (root / "environment/side/Dockerfile").write_text("FROM task-base:1\n")
    (root / "environment/docker-compose.yaml").write_text(
        yaml.safe_dump({"services": {"side": {"build": {"context": context}}}})
    )
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(root)
    tree = await load_manifest_tree(storage, stored.digest, ["**"])

    with pytest.raises(ImageSourceError, match="escapes task bundle"):
        inspect_image_sources(root)
    with pytest.raises(ImageSourceError, match="escapes task bundle"):
        inspect_image_sources(tree.root)


def test_a_step_verifier_builds_from_its_own_folder():
    """Harbor builds the validator step's grader from `steps/validator/tests`, so that
    folder is a build role whose base images are approved and staged."""
    sources = inspect_image_sources(TEAM_TASK)
    assert [r.key for r in sources.ordered("steps/validator/tests")] == [
        "steps/validator/tests/main"
    ]
    images = tomllib.loads(TEAM_BUNDLE.read_text())["images"]
    assert set(sources.base_images) >= {images["node"], images["python"]}


def test_a_step_folder_resolves_to_its_task_and_role(tmp_path):
    """A step's verifier folder belongs to the task two levels up, as its own role."""
    assert task_build_role(tmp_path / "environment") == (tmp_path, "environment")
    assert task_build_role(tmp_path / "steps" / "validator" / "tests") == (
        tmp_path,
        "steps/validator/tests",
    )


def test_compose_builds_names_each_build_service_with_its_args_and_target() -> None:
    """Each compose `build:` service with its Dockerfile, args and target."""
    builds = compose_builds(
        {
            "environment": (
                "services:\n"
                "  collector:\n    build: {context: '${CONTEXT_DIR}/collector'}\n"
                "  side:\n    build: {context: side, dockerfile: x.Dockerfile,"
                " target: final, args: {BASE: b:1, N: 2}}\n"
                "  db:\n    image: shared-db:1\n"
                "  escape:\n    build: {context: ../../outside}\n"
            )
        }
    )
    assert [(b.service, b.dockerfile, b.args, b.target) for b in builds] == [
        ("collector", "environment/collector/Dockerfile", {}, None),
        ("side", "environment/side/x.Dockerfile", {"BASE": "b:1", "N": "2"}, "final"),
    ]


def test_a_stage_records_its_index_alias_source_and_stated_platform() -> None:
    """Each FROM keeps its stage index, alias, source and only a platform it states."""
    text = "FROM --platform=linux/arm64 alpine:3 AS base\nFROM base AS app\n"
    assert dockerfile_stage_platforms(text) == [
        (0, "base", "alpine:3", "linux/arm64"),
        (1, "app", "base", None),
    ]


@pytest.mark.parametrize(
    "invalid",
    [
        "linux",
        "linux/amd64/v8/extra",
        "linux//amd64",
        "/amd64",
        "linux/amd64/",
        "linux/arm64!",
        "linux/AMD64",
        'linux/"arm64"/v8',
    ],
)
def test_stage_platform_requires_two_or_three_literal_parts(invalid: str) -> None:
    """Malformed flags leave the stage intact and the following variant independent."""
    text = f"FROM --platform={invalid} app AS build\nFROM --platform=linux/arm/v7 build"
    assert dockerfile_stage_platforms(text) == [
        (0, "build", "app", None),
        (1, None, "build", "linux/arm/v7"),
    ]


def test_stage_empty_default_expands_in_both_from_fields() -> None:
    """An explicit empty suffix disappears while a bare ARG stays unresolved."""
    text = (
        "ARG SUFFIX=\nARG UNKNOWN\n"
        "FROM --platform=linux/amd64${SUFFIX} alpine${SUFFIX}:3\n"
        "FROM --platform=linux/amd64${UNKNOWN} alpine${UNKNOWN}:3\n"
    )
    assert dockerfile_stage_platforms(text) == [
        (0, None, "alpine:3", "linux/amd64"),
        (1, None, "alpine${UNKNOWN}:3", None),
    ]


def test_stage_arguments_use_the_last_global_default() -> None:
    """Nested defaults see the binding in scope when declared."""
    text = (
        "ARG BASE=alpine:3\nARG P=linux/amd64\nARG EARLY=$P\n"
        "ARG P=linux/arm64\nARG NESTED=${P}\nARG P\n"
        "FROM --platform=$P ${BASE} AS chosen\n"
        "FROM --platform=${NESTED} chosen\n"
        "FROM --platform=$EARLY other\n"
        "FROM --platform=$BUILDPLATFORM native\n"
        "FROM --platform=$TARGETOS/$TARGETARCH target\n"
        "FROM --platform=${MISSING} $UNKNOWN\n"
    )
    assert dockerfile_stage_platforms(text) == [
        (0, "chosen", "alpine:3", "linux/arm64"),
        (1, None, "chosen", "linux/arm64"),
        (2, None, "other", "linux/amd64"),
        (3, None, "native", None),
        (4, None, "target", None),
        (5, None, "$UNKNOWN", None),
    ]


def test_stage_caller_args_require_global_declarations() -> None:
    """An override cannot leak into earlier defaults or out of a stage."""
    text = (
        "ARG EARLY=$P\nARG P=linux/amd64\nARG P=linux/arm64\n"
        "ARG BASE\nARG SUFFIX=-debug\n"
        "FROM --platform=$EARLY $BASE\n"
        "FROM --platform=$P tool${SUFFIX}\n"
        "ARG LOCAL\nFROM --platform=$LOCAL $OTHER\n"
    )
    args = {
        "P": "linux/arm/v7",
        "BASE": "$OTHER",
        "SUFFIX": "",
        "LOCAL": "linux/amd64",
        "OTHER": "busybox",
    }
    assert dockerfile_stage_platforms(text, args=args) == [
        (0, None, "$OTHER", None),
        (1, None, "tool", "linux/arm/v7"),
        (2, None, "$OTHER", None),
    ]


def test_stage_automatic_args_come_from_each_supplied_platform() -> None:
    """Both platforms and their parts are available before any global ARG."""
    text = (
        "ARG NATIVE=$BUILDPLATFORM\n"
        "FROM --platform=$NATIVE host$BUILDVARIANT\n"
        "FROM --platform=${BUILDOS}/$BUILDARCH tools\n"
        "FROM --platform=$TARGETPLATFORM base\n"
        "FROM --platform=$TARGETOS/$TARGETARCH/$TARGETVARIANT app\n"
    )
    assert dockerfile_stage_platforms(
        text, build_platform="linux/amd64", target_platform="linux/arm/v7"
    ) == [
        (0, None, "host", "linux/amd64"),
        (1, None, "tools", "linux/amd64"),
        (2, None, "base", "linux/arm/v7"),
        (3, None, "app", "linux/arm/v7"),
    ]


def test_stage_platform_overrides_apply_per_name() -> None:
    """An exact caller key beats a declaration and leaves sibling names alone."""
    text = (
        "ARG BUILDPLATFORM=linux/arm64\nARG TARGETARCH=amd64\n"
        "FROM --platform=$BUILDPLATFORM $BUILDARCH\n"
        "FROM --platform=$TARGETPLATFORM $TARGETARCH\n"
        "FROM --platform=$TARGETOS/$TARGETARCH app\n"
    )
    assert dockerfile_stage_platforms(
        text,
        build_platform="linux/amd64",
        target_platform="linux/arm/v7",
        args={"TARGETPLATFORM": "windows/amd64", "TARGETARCH": "arm64"},
    ) == [
        (0, None, "amd64", "linux/arm64"),
        (1, None, "arm64", "windows/amd64"),
        (2, None, "app", "linux/arm64"),
    ]


def test_dependencies_resolve_the_same_global_bindings_as_stages() -> None:
    """Redeclarations can extend an earlier value without changing prior uses."""
    text = "ARG B=alpine\nARG OLD=$B\nARG B=${B}:3\nFROM $B\nCOPY --from=tools /x /x"
    assert dockerfile_dependencies(text, {}) == ("alpine:3", "tools")
    assert dockerfile_dependencies(text, {"B": "busybox"}) == ("busybox", "tools")
    assert dockerfile_dependencies("FROM img-$TARGETARCH", {"TARGETARCH": "arm"}) == (
        "img-arm",
    )
    with pytest.raises(ImageSourceError, match="unresolved"):
        dockerfile_dependencies("FROM $BASE", {"BASE": "undeclared"})


@pytest.mark.parametrize("stage", ["FROM $P", "FROM --platform=$P a"])
def test_stage_expansion_charges_projected_bytes(stage: str, monkeypatch) -> None:
    """A short source or platform token can expand past the byte budget."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 8)
    with pytest.raises(ImageReferenceBudgetError, match="byte budget"):
        dockerfile_stage_platforms("ARG P=linux/amd64\n" + stage)


def test_stage_platforms_follow_logical_instructions() -> None:
    """A continued FROM counts once and a heredoc body contributes no stages."""
    text = (
        "from --platform=linux/x86_64 \\\n  image as Build\n"
        "RUN cat <<EOF\nFROM --platform=linux/amd64 fake\nEOF\n"
        "FROM --platform=os-1/arch_2/v1.0 Build\n"
    )
    assert dockerfile_stage_platforms(text) == [
        (0, "Build", "image", "linux/x86_64"),
        (1, None, "Build", "os-1/arch_2/v1.0"),
    ]


def test_a_quoted_platform_is_kept_unresolved() -> None:
    """Quotes around a platform are not a platform, so the stage records none."""
    text = 'FROM --platform="linux/arm64" alpine:3 AS base\n'
    assert dockerfile_stage_platforms(text) == [(0, "base", "alpine:3", None)]


@pytest.mark.parametrize(
    "stage", ["FROM app AS builder", "FROM alpine", "FROM --platform=linux/arm app"]
)
def test_stage_fields_use_the_candidate_budget(stage: str, monkeypatch) -> None:
    """An oversized alias, source or platform exceeds the shared reference budget."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 3)
    with (
        pytest.raises(ImageReferenceBudgetError, match="byte budget"),
        image_work_budget(),
    ):
        dockerfile_stage_platforms(stage)


def test_dockerfile_bases_names_the_image_when_a_platform_is_stated() -> None:
    """A platform flag does not change the image the existing scan reports."""
    assert dockerfile_bases("FROM --platform=linux/arm64 a:1 AS s\nFROM s\n") == (
        "a:1",
    )


def test_dockerfile_bases_falls_back_to_the_from_scan() -> None:
    """Aliases and `--from` images resolve; an unresolved ARG falls back to FROMs."""
    assert dockerfile_bases("FROM a:1 AS s\nCOPY --from=u:2 /x /x\nFROM s\n") == (
        "a:1",
        "u:2",
    )
    # An unresolved ARG makes the stage walk refuse; the line scan still names the rest.
    assert dockerfile_bases("ARG B\nFROM ${B}\nFROM keep:1\n") == ("keep:1",)
    assert dockerfile_bases("FROM alpine:3.22\nRUN cat <<'EOF\n") == ("alpine:3.22",)


def test_the_lenient_and_strict_collectors_name_the_same_bases(tmp_path):
    """The `on_demand` recipes and the legacy index read one fact, not two copies."""
    source_task(tmp_path)
    (tmp_path / "environment/side").mkdir()
    (tmp_path / "environment/side/Dockerfile").write_text(
        "ARG BASE\nFROM ${BASE} AS build\nFROM alpine:3.22\n"
        "COPY --from=build /x /x\nCOPY --from=tools:3 /t /t\n"
    )
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  side:\n    build: {context: side, args: {BASE: lib:9}}\n"
    )
    strict = inspect_image_sources(tmp_path)
    expected = {
        dep
        for recipe in strict.recipes
        for dep in recipe.dependencies
        if dep not in strict.aliases
    }
    compose = {
        "environment": (tmp_path / "environment/docker-compose.yaml").read_text()
    }
    lenient = set()
    for build in compose_builds(compose):
        lenient |= set(
            dockerfile_bases(
                (tmp_path / build.dockerfile).read_text(), build.args, build.target
            )
        )
    lenient |= set(dockerfile_bases((tmp_path / "environment/Dockerfile").read_text()))
    assert lenient == expected
    assert {"lib:9", "tools:3", "alpine:3.22"} <= lenient


def with_build_clock(root: Path, seconds: float) -> Path:
    """The source task with an environment build clock of *seconds*."""
    toml = root / "task.toml"
    old = '[environment]\ndocker_image = "task-base:1"\n'
    assert old in toml.read_text(), "source_task's [environment] text moved"
    clock = f"{old}build_timeout_sec = {seconds}\n"
    toml.write_text(toml.read_text().replace(old, clock))
    return root


def test_a_verifier_rebuilding_the_task_image_gets_the_task_build_clock(tmp_path):
    """skillsbench latex-formula-extraction's 1,200 s image timed out rebuilding
    under the verifier's 600 s; a verifier FROM it now adds the task's clock."""
    from ge_core.harbor.source_environment import source_build_clock

    root = with_build_clock(source_task(tmp_path), 1200.0)
    sources = inspect_image_sources(root)
    assert source_build_clock(root, "tests", sources, 600.0) == 1800.0
    assert source_build_clock(root, "environment", sources, 1200.0) == 1200.0


def test_a_verifier_on_its_own_base_keeps_its_own_clock(tmp_path):
    """A verifier that does not build FROM the task image rebuilds nothing of it."""
    from ge_core.harbor.source_environment import source_build_clock

    root = with_build_clock(source_task(tmp_path), 1200.0)
    (root / "tests/Dockerfile").write_text("FROM alpine:3.22\nRUN echo tests\n")
    sources = inspect_image_sources(root)
    assert "environment/main" not in [r.key for r in sources.ordered("tests")]
    assert source_build_clock(root, "tests", sources, 600.0) == 600.0


@pytest.mark.parametrize(
    "verifier_section",
    ['[verifier]\nenvironment_mode = "shared"\n', ""],
    ids=["explicit-shared", "default-shared"],
)
def test_shared_verifier_ignores_tests_dockerfile_and_compose(
    tmp_path, verifier_section
):
    """Shared verifiers run in the agent container, so tests/ is not a build role."""
    root = source_task(tmp_path)
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            '[verifier]\nenvironment_mode = "separate"\n', verifier_section
        )
    )
    (root / "tests/Dockerfile").write_text("FROM unapproved-verifier:1\n")
    (root / "tests/docker-compose.yaml").write_text(
        "services:\n  side:\n    image: unapproved-side:1\n"
    )
    sources = inspect_image_sources(root)
    assert sources is not None
    assert [r.key for r in sources.recipes] == ["environment/main"]
    assert sources.ordered("tests") == ()
    assert sources.base_images == ("alpine:3.22",)
    assert sources.external_images == ()


def test_multistage_step_verifier_role_skips_unused_tests_and_keeps_fallback(
    tmp_path,
):
    """Multi-step tasks only treat tests/ as a role when a separate step falls back."""
    root = source_task(tmp_path)
    base_toml = (
        (root / "task.toml")
        .read_text()
        .replace('docker_image = "task-base:1"\n', "")
        .replace(
            '[verifier]\nenvironment_mode = "separate"\n',
            '[verifier]\nenvironment_mode = "shared"\n',
        )
    )
    (root / "tests/Dockerfile").write_text("FROM fallback-verifier:1\n")
    (root / "steps/check/tests").mkdir(parents=True)
    (root / "steps/check/tests/Dockerfile").write_text("FROM step-verifier:1\n")

    # Separate step has its own tests/Dockerfile, so root tests/ is unused.
    (root / "task.toml").write_text(
        base_toml
        + '[[steps]]\nname = "check"\n[steps.verifier]\nenvironment_mode = "separate"\n'
    )
    sources = inspect_image_sources(root)
    assert sources is not None
    assert [r.key for r in sources.recipes] == [
        "environment/main",
        "steps/check/tests/main",
    ]
    assert sources.ordered("tests") == ()
    assert sources.base_images == ("alpine:3.22", "step-verifier:1")

    # Adding a separate step without its own folder falls back to root tests/.
    (root / "task.toml").write_text(
        base_toml
        + '[[steps]]\nname = "check"\n'
        + '[steps.verifier]\nenvironment_mode = "separate"\n'
        + '[[steps]]\nname = "fallback"\n'
        + '[steps.verifier]\nenvironment_mode = "separate"\n'
    )
    sources = inspect_image_sources(root)
    assert sources is not None
    assert [r.key for r in sources.recipes] == [
        "environment/main",
        "tests/main",
        "steps/check/tests/main",
    ]
    assert [r.key for r in sources.ordered("tests")] == ["tests/main"]
    assert sources.base_images == (
        "alpine:3.22",
        "fallback-verifier:1",
        "step-verifier:1",
    )


def test_multistep_all_shared_steps_ignore_tests_dockerfile(tmp_path):
    """A multi-step task with no separate verifier steps ignores tests/Dockerfile."""
    root = source_task(tmp_path)
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            '[verifier]\nenvironment_mode = "separate"\n',
            '[verifier]\nenvironment_mode = "shared"\n[[steps]]\nname = "only"\n',
        )
    )
    (root / "tests/Dockerfile").write_text("FROM unapproved-verifier:1\n")
    sources = inspect_image_sources(root)
    assert sources is not None
    assert [r.key for r in sources.recipes] == ["environment/main"]
    assert sources.ordered("tests") == ()
    assert sources.base_images == ("alpine:3.22",)


def test_multistep_step_docker_image_without_folder_ignores_tests_dockerfile(tmp_path):
    """A step with its own docker_image does not fall back to tests/."""
    root = source_task(tmp_path)
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text()
        .replace('docker_image = "task-base:1"\n', "")
        .replace(
            '[verifier]\nenvironment_mode = "separate"\n',
            '[verifier]\nenvironment_mode = "shared"\n'
            '[[steps]]\nname = "prebuilt"\n'
            '[steps.verifier]\nenvironment_mode = "separate"\n'
            '[steps.verifier.environment]\ndocker_image = "step-grader:1"\n',
        )
    )
    (root / "tests/Dockerfile").write_text("FROM unapproved-verifier:1\n")
    sources = inspect_image_sources(root)
    assert sources is not None
    assert [r.key for r in sources.recipes] == ["environment/main"]
    assert sources.ordered("tests") == ()
    assert sources.base_images == ("alpine:3.22",)
