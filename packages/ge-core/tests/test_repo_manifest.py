"""`se.toml` v1 (stage 1 of repo sources): what a connected repository declares."""

import pytest

from ge_cli_core.repo_manifest import (
    DEFAULT_MANIFEST_PATH,
    ManifestInvalid,
    SandboxOnlyManifest,
    WorkflowManifest,
    canonical_manifest_path,
    manifest_candidates,
    manifest_path,
    nameable_manifest_path,
    parse_manifest,
)

VALID = b"""
schema = 1

[generate]
command = ["python", "scripts/build_tasks.py"]
output = "build/tasks"

[pipeline]
digest_command = ["python", "scripts/pipeline_digest.py"]

[[images]]
name = "review"
dockerfile = "docker/review.Dockerfile"

[[arms]]
name = "plain"

[[arms]]
name = "vector"
weight = "heavy"

[later]
unknown = "ignored"
"""


def test_a_v1_manifest_reads_with_defaults_and_ignores_unknown_keys() -> None:
    """Unknown keys are ignored so a newer manifest still reads here."""
    manifest = parse_manifest(VALID)

    assert manifest.generate is not None
    assert manifest.generate.command == ["python", "scripts/build_tasks.py"]
    assert manifest.images[0].context == "."
    assert [(arm.name, arm.weight) for arm in manifest.arms] == [
        ("plain", "light"),
        ("vector", "heavy"),
    ]


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"schema = [", "not TOML"),
        (b"schema = 2\n", "schema"),
        (
            VALID.replace(b'output = "build/tasks"', b'output = "../escape"'),
            "generate.output",
        ),
        (
            VALID.replace(b'output = "build/tasks"', b'output = "a..b"'),
            "generate.output",
        ),
        (
            VALID.replace(b'output = "build/tasks"', b'output = "a\\u0000b"'),
            "generate.output",
        ),
        (
            VALID.replace(b'"docker/review.Dockerfile"', b'"/etc/x"'),
            "images.0.dockerfile",
        ),
        (VALID.replace(b'weight = "heavy"', b'weight = "huge"'), "arms.1.weight"),
        (b"schema = 1\n", "generate"),
        (VALID + b'\n[gate]\nevidence = "task.toml"\n', "gate.evidence"),
        (VALID + b'\n[gate]\nevidence = "instruction.md"\n', "gate.evidence"),
        (b"#" * (64 * 1024 + 1), "over 65536 bytes"),
    ],
)
def test_an_invalid_manifest_says_what_is_wrong(raw: bytes, reason: str) -> None:
    """The settings page shows this reason beside the repository."""
    with pytest.raises(ManifestInvalid, match=reason):
        parse_manifest(raw)


def test_a_scan_table_names_the_paths_an_owner_checked() -> None:
    """Absent, it allows nothing; the globs are the ones `se push --allow` takes."""
    assert parse_manifest(VALID).scan.allow == []
    path = "environment/world/snapshot/catalog.sqlite"
    raw = VALID + f'\n[scan]\nallow = ["{path}"]\n'.encode()
    assert parse_manifest(raw).scan.allow == [path]


def test_a_scan_allow_list_keeps_the_limits_a_push_is_held_to() -> None:
    """The server refuses a push past these, so a manifest is refused the same way."""
    globs = ", ".join(['"a"'] * 65)
    with pytest.raises(ManifestInvalid, match="allow globs"):
        parse_manifest(VALID + f"\n[scan]\nallow = [{globs}]\n".encode())


def test_a_prompts_table_names_skill_folders_and_other_prompt_files() -> None:
    """`[prompts]` lists folders of skills and other prompt paths or globs; absent, both
    are empty and the workspace shows each task's instruction alone."""
    declared = parse_manifest(
        VALID
        + b'\n[prompts]\nskills = ["src/plugin/skills/"]\n'
        + b'files = ["scripts/templates/*.md.tmpl"]\n'
    )
    assert declared.prompts.skills == ["src/plugin/skills"]
    assert declared.prompts.files == ["scripts/templates/*.md.tmpl"]
    assert parse_manifest(VALID).prompts.skills == []
    assert parse_manifest(VALID).prompts.files == []


@pytest.mark.parametrize(
    ("table", "reason"),
    [
        ('skills = ["../x"]', "prompts.skills.0"),
        ('files = ["/etc/x"]', "prompts.files.0"),
        ('files = ["a..b"]', "prompts.files.0"),
        ('skills = [""]', "prompts.skills.0"),
    ],
)
def test_a_prompts_path_cannot_leave_the_repository(table: str, reason: str) -> None:
    """Paths are held to the same relative-path rule as `[generate].output`."""
    with pytest.raises(ManifestInvalid, match=reason):
        parse_manifest(VALID + b"\n[prompts]\n" + table.encode())


@pytest.mark.parametrize("key", ["skills", "files", "mirrors"])
def test_a_prompts_list_is_capped_so_matching_stays_bounded(key: str) -> None:
    """Each `[prompts]` list holds at most `MAX_PROMPT_PATHS` entries, the picks cap, so
    a listing's match work over the tree stays bounded."""
    from ge_cli_core.repo_manifest import MAX_PROMPT_PATHS

    paths = ", ".join(f'"p/{n}"' for n in range(MAX_PROMPT_PATHS + 1))
    with pytest.raises(ManifestInvalid, match=f"prompts.{key}"):
        parse_manifest(VALID + f"\n[prompts]\n{key} = [{paths}]\n".encode())


def test_prompts_mirrors_name_folders_baked_with_the_skills() -> None:
    """`mirrors` lists folder globs each baked with every skill; absent, it is empty."""
    declared = parse_manifest(
        VALID
        + b'\n[prompts]\nskills = ["src/plugin/skills"]\n'
        + b'mirrors = ["evals/team-tasks/*/environment/skills/"]\n'
    )
    assert declared.prompts.mirrors == ["evals/team-tasks/*/environment/skills"]
    assert parse_manifest(VALID).prompts.mirrors == []


def test_manifest_rejects_unknown_recognized_review_version() -> None:
    """A future review version cannot silently become an absent capability."""
    with pytest.raises(ManifestInvalid, match="review.version"):
        parse_manifest(VALID + b"\n[review]\nversion = 2\n")


@pytest.mark.parametrize(
    ("path", "candidates"),
    [
        ("se.toml", ("se.toml", "ge.toml")),
        ("ge.toml", ("se.toml", "ge.toml")),
        ("a/b/ge.toml", ("a/b/se.toml", "a/b/ge.toml")),
        ("ge.article.toml", ("se.article.toml", "ge.article.toml")),
        ("evals.toml", ("evals.toml",)),
        ("config/gex.toml", ("config/gex.toml",)),
        ("judge.toml", ("judge.toml",)),
    ],
)
def test_a_manifest_is_read_under_its_newest_name_first(path, candidates):
    """`se` names come first; a path not named like a manifest is read as given."""
    assert manifest_candidates(path) == candidates
    assert canonical_manifest_path(path) == candidates[0]


def test_a_requested_manifest_path_is_stored_under_the_newest_name():
    """A request naming `ge.toml` reaches the same set as one naming `se.toml`."""
    assert DEFAULT_MANIFEST_PATH == "se.toml"
    assert manifest_path("packages/x/ge.toml") == "packages/x/se.toml"
    with pytest.raises(ValueError, match="relative path"):
        manifest_path("../ge.toml")


@pytest.mark.parametrize("path", [r"C:\x", "C:x", r"\x", r"\\host\share\x", "a:b"])
def test_windows_anchors_are_neither_requestable_nor_discoverable(path: str) -> None:
    """An eval set must be nameable on every platform."""
    with pytest.raises(ValueError, match="relative path"):
        manifest_path(path)
    assert not nameable_manifest_path(path)


@pytest.mark.parametrize("path", ["a/b", ".", r"dir\file"])
def test_relative_manifest_paths_keep_their_spelling(path: str) -> None:
    """A backslash between path components is not a root."""
    assert manifest_path(path) == path
    assert nameable_manifest_path(path)


def test_committed_team_root_is_relative_and_has_one_source():
    """Choose committed or generated content without accepting an escaping path."""
    raw = b'[tasks]\nroot="evals"\nkind="team"'
    assert parse_manifest(b"schema=1\n" + raw).tasks_root == "evals"
    with pytest.raises(ManifestInvalid, match="tasks.root"):
        parse_manifest(b"schema=1\n" + raw.replace(b"evals", b"../outside"))
    with pytest.raises(ManifestInvalid, match="generate"):
        parse_manifest(VALID + raw)


def test_committed_collection_normalizes_windows_separators():
    """Repository and CLI discovery share the same nested collection path."""
    raw = b"""schema=1
[tasks]
kind="team"
root='cases\\teams'
"""
    assert parse_manifest(raw).tasks_root == "cases/teams"
    for root in (b"", b"C:", b".."):
        with pytest.raises(ManifestInvalid, match="tasks.root"):
            parse_manifest(raw.replace(b"cases", root))


def test_sandbox_only_skips_eval_validation() -> None:
    """A standalone sandbox must not become a broken eval set."""
    with pytest.raises(
        SandboxOnlyManifest, match="sandbox manifest only, not an eval set"
    ):
        parse_manifest(b'[sandbox]\nname="build"\nsize="micro"')


def test_sandbox_does_not_hide_eval_sources_or_team_metadata() -> None:
    """Keep both kinds of eval and give the schema 2 team reader priority."""
    sandbox = b'\n[sandbox]\nname="build"\nsize="micro"'
    tasks = b'schema=1\n[tasks]\nroot="cases"\nkind="team"'
    assert parse_manifest(tasks + sandbox).tasks_root == "cases"
    assert parse_manifest(VALID + sandbox).tasks_root == "build/tasks"
    with pytest.raises(WorkflowManifest, match="team plugin"):
        parse_manifest(b"schema=2\n[team]" + sandbox)
    for raw in (b"schema=1\n[generate]" + sandbox, b"sandbox=1", b"[team]"):
        with pytest.raises(ManifestInvalid) as error:
            parse_manifest(raw)
        assert not isinstance(error.value, WorkflowManifest)
