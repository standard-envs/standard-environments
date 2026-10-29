import tomllib
from pathlib import Path

import pytest
import yaml

from ge_core.harbor.image_sources import (
    ImageSourceError,
    compose_builds,
    dockerfile_bases,
    dockerfile_dependencies,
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


def test_dependency_work_budget_refuses_before_unbounded_stage_list(monkeypatch):
    """Check that dependency work budget refuses before unbounded stage list."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_WORK", 3, raising=False)
    with pytest.raises(ValueError, match="image.*budget"):
        sources.dockerfile_dependencies("FROM a\nFROM b\nFROM c\nFROM d\n", {})


def test_dependency_reference_byte_budget_checks_substitution(monkeypatch):
    """Check that dependency reference byte budget checks substitution."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 8)
    with pytest.raises(sources.ImageReferenceBudgetError, match="byte budget"):
        sources.dockerfile_dependencies("ARG BASE\nFROM $BASE\n", {"BASE": "x" * 9})


def test_dependency_candidate_bytes_are_charged_before_appending(monkeypatch):
    """Check that dependency candidate bytes are charged before appending."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", 5)
    with pytest.raises(sources.ImageReferenceBudgetError, match="candidate byte"):
        sources.dockerfile_dependencies("FROM abc\nFROM def\n", {})


def test_dependency_candidate_bytes_include_reachable_copy(monkeypatch):
    """Count a reachable base and COPY source against the shared byte limit."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", 5)
    with pytest.raises(sources.ImageReferenceBudgetError, match="candidate byte"):
        sources.dockerfile_dependencies("FROM abc\nCOPY --from=def /x /x\n", {})


def test_dependency_candidate_bytes_include_selected_expansion(monkeypatch):
    """Count the selected expanded base before materializing it."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", 10)
    with pytest.raises(sources.ImageReferenceBudgetError, match="candidate byte"):
        sources.dockerfile_dependencies("ARG BASE=alpine\nFROM $BASE\n", {})


def test_candidate_byte_budget_accepts_exact_cap_and_refuses_next_byte(monkeypatch):
    """Count UTF-8 bytes across candidates, including the inclusive cap."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", 5)
    budget = sources.ImageWorkBudget()
    budget.candidate("é")  # Two UTF-8 bytes.
    budget.candidate("abc")  # Three UTF-8 bytes; total is exactly five.
    with pytest.raises(sources.ImageReferenceBudgetError, match="candidate byte"):
        budget.candidate("x")


@pytest.mark.parametrize(("base", "exact_cap"), [("abc", 6), ("é", 4)])
def test_dependency_candidate_byte_budget_accepts_exact_cap(
    monkeypatch, base, exact_cap
):
    """Accept the scanned and expanded base at the cap; refuse one byte less."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", exact_cap)
    assert sources.dockerfile_dependencies(f"FROM {base}\n", {}) == (base,)
    monkeypatch.setattr(sources, "MAX_IMAGE_CANDIDATE_BYTES", exact_cap - 1)
    with pytest.raises(sources.ImageReferenceBudgetError, match="candidate byte"):
        sources.dockerfile_dependencies(f"FROM {base}\n", {})


def test_unused_arg_defaults_do_not_expand_and_accumulate():
    """Small unused references do not retain hundreds of copies of a large arg."""
    import gc
    import tracemalloc

    from ge_core.harbor.image_sources import dockerfile_dependencies

    seed = "a" * 4000
    text = (
        f"ARG SEED={seed}\n"
        + "".join(f"ARG X{n}=$SEED\n" for n in range(200))
        + "FROM alpine:3\n"
    )
    gc.collect()
    tracemalloc.start()
    try:
        assert dockerfile_dependencies(text, {}) == ("alpine:3",)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 500_000


def test_large_selected_arg_default_cannot_fall_back(monkeypatch):
    """An oversized expanded base must raise the typed budget refusal."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 8)
    with pytest.raises(sources.ImageReferenceBudgetError, match="byte budget"):
        sources.dockerfile_dependencies(
            "ARG SEED=123456789\nARG BASE=$SEED\nFROM $BASE\n",
            {},
            unset_args=frozenset({"BASE"}),
        )


def test_large_unused_arg_default_is_allowed(monkeypatch):
    """Large defaults that never select an image do not consume ref budgets."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 12)
    assert sources.dockerfile_dependencies(
        "ARG SEED=12345678901234567890\nARG UNUSED=$SEED\nFROM alpine:3\n", {}
    ) == ("alpine:3",)


def test_long_arg_chain_resolves_without_python_recursion():
    """Resolve earlier declared defaults with an iterative walk."""
    from ge_core.harbor.image_sources import dockerfile_dependencies

    text = "ARG X0=alpine:3\n" + "".join(
        f"ARG X{n}=$X{n - 1}\n" for n in range(1, 1200)
    )
    assert dockerfile_dependencies(text + "FROM $X1199\n", {}) == ("alpine:3",)


def test_unselected_oversized_arg_default_is_not_expanded(monkeypatch):
    """A large base in an unreachable stage is not resolved."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 12)
    text = (
        "ARG SEED=12345678901234567890\nARG BASE=$SEED\n"
        "FROM $BASE AS unused\nFROM alpine:3 AS final\n"
    )
    assert sources.dockerfile_dependencies(text, {}) == ("alpine:3",)


def test_arg_default_does_not_reference_a_later_declaration():
    """A default cannot borrow a Dockerfile argument declared afterward."""
    import ge_core.harbor.image_sources as sources

    text = "ARG BASE=$LATER\nARG LATER=alpine:3\nFROM $BASE\n"
    with pytest.raises(sources.UnresolvedComposeBuildArgument, match="no value"):
        sources.dockerfile_dependencies(text, {}, unset_args=frozenset({"BASE"}))


def test_source_budget_counts_bases_and_external_images(tmp_path, monkeypatch):
    """Check that source budget counts bases and external images."""
    import ge_core.harbor.image_sources as sources

    source_task(tmp_path)
    (tmp_path / "environment/docker-compose.yaml").write_text(
        "services:\n  extra:\n    image: external:1\n"
    )
    monkeypatch.setattr(sources, "MAX_IMAGE_REFS", 1)
    with pytest.raises(sources.ImageReferenceBudgetError, match="count budget"):
        sources.inspect_image_sources(tmp_path)


def test_dependency_token_budget_precedes_large_word_or_mount_lists(monkeypatch):
    """Check that dependency token budget precedes large word or mount lists."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_WORK", 12)
    for body in (
        "RUN " + "x " * 20,
        "RUN --mount=" + "," * 20 + " true",
        "RUN [" + ",".join(['"x"'] * 20) + "]",
    ):
        with pytest.raises(sources.ImageReferenceBudgetError, match="work budget"):
            sources.dockerfile_dependencies("FROM alpine\n" + body, {})


def test_standalone_dockerfile_iterator_bounds_json_tokens(monkeypatch):
    """Bound compact JSON even without an enclosing task budget."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_WORK", 12)
    body = "RUN [" + ",".join(['"x"'] * 20) + "]"
    with pytest.raises(sources.ImageReferenceBudgetError, match="work budget"):
        list(sources.dockerfile_instructions("FROM alpine\n" + body))


def test_shared_from_scanner_preserves_heredoc_fallback_and_budget(monkeypatch):
    """Use the same bounded scanner for valid and malformed Dockerfiles."""
    import ge_core.harbor.image_sources as sources

    assert [
        m.group(1)
        for m in sources.dockerfile_from_instructions(
            "FROM base:1\nRUN <<EOF\nFROM ignored:1\nEOF\n"
        )
    ] == ["base:1"]
    assert sources.dockerfile_bases("FROM first:1\nRUN <<EOF\n") == ("first:1",)
    monkeypatch.setattr(sources, "MAX_IMAGE_WORK", 2)
    with pytest.raises(sources.ImageReferenceBudgetError, match="work budget"):
        sources.dockerfile_bases("FROM a\nFROM b\nFROM c\n")


def test_public_candidate_charge_shares_budget_and_standalone_byte_limit(monkeypatch):
    """Charge within a task context and reject oversized standalone candidates."""
    import ge_core.harbor.image_sources as sources

    monkeypatch.setattr(sources, "MAX_IMAGE_WORK", 2)
    with sources.image_work_budget():
        sources.charge_image_candidate("a")
        sources.charge_image_candidate("b")
        with pytest.raises(sources.ImageReferenceBudgetError, match="work budget"):
            sources.charge_image_candidate("c")
    monkeypatch.setattr(sources, "MAX_IMAGE_REF_BYTES", 3)
    with pytest.raises(sources.ImageReferenceBudgetError, match="byte budget"):
        sources.charge_image_candidate("long")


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
