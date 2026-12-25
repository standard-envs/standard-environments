"""In-app plugins: the shipped run-analysis manifest, a second plugin by folder alone,
and the manifests the loader refuses."""

from __future__ import annotations

import re
import shutil
import tomllib
from pathlib import Path

import pytest

from ge_core import runner_contract
from ge_core.run_plugins import (
    DEFAULT_ROLE,
    SHARED_FOLDER,
    PluginManifestError,
    load_plugins,
    parse_skill_manifest,
    plugin,
    plugins_root,
    published_skill_files,
    role_route_id,
)

REPO_PLUGINS = Path(__file__).resolve().parents[3] / "packages" / "plugins"


def _write_plugin(
    root: Path, name: str, extra: str = "", targets: str = '["jobs"]'
) -> Path:
    """A minimal plugin folder with a skill entry and one included folder."""
    folder = root / name
    (folder / "src" / "skills" / "go").mkdir(parents=True)
    (folder / "src" / "skills" / "go" / "SKILL.md").write_text("---\nname: go\n---\n")
    (folder / "src" / "scripts").mkdir()
    (folder / "src" / "config").mkdir()
    (folder / "src" / "config" / "rules.toml").write_text(
        'archive_suffixes = [".zip"]\n'
    )
    (folder / "src" / "go.md").write_text(
        "Run {target} on {inputs} into {out} with {model}.\n"
    )
    (folder / "plugin.toml").write_text(
        f'name = "{name}"\ntitle = "T"\nversion = "1.0.0"\ndescription = "d"\n'
        f"targets = {targets}\nagent_timeout_sec = 60\n"
        f"{extra}"
        '[skill]\nname = "go"\nentry = "src/skills/go/SKILL.md"\n'
        'include = ["src/scripts"]\n'
        '[inputs]\nfolder = "in"\nomit_suffixes_from = "src/config/rules.toml"\n'
        '[report]\nfolder = "out"\nfiles = ["SUMMARY.md"]\n'
        "dirs = []\n"
        '[instruction]\ntemplate = "src/go.md"\n'
        '[instruction.target]\njobs = "-j {id}"\n'
    )
    return folder


def _write_chat_plugin(root: Path, name: str, extra: str = "") -> Path:
    """A conversational plugin: a skill and a manifest, with no run contract."""
    folder = root / name
    (folder / "src" / "skills" / "go").mkdir(parents=True)
    skill = folder / "src" / "skills" / "go" / "SKILL.md"
    skill.write_text("---\nname: go\n---\n")
    (folder / "plugin.toml").write_text(
        f'name = "{name}"\ntitle = "Chat"\nversion = "1.0.0"\ndescription = "d"\n'
        "conversational = true\nagent_timeout_sec = 60\n"
        f"{extra}"
        '[skill]\nname = "go"\nentry = "src/skills/go/SKILL.md"\n'
    )
    return folder


def test_the_shipped_run_analysis_manifest_loads() -> None:
    """The repo's own plugin, read through the loader the launch uses."""
    found = plugin("run-analysis", REPO_PLUGINS)

    # The loader reports the version the manifest declares, whatever release it is.
    declared = tomllib.loads(
        (REPO_PLUGINS / "run-analysis" / "plugin.toml").read_text(encoding="utf-8")
    )
    assert found.version == declared["version"]
    assert found.targets == ("round", "run_group", "jobs", "comparison")
    assert found.skill.name == "analyze-runs"
    assert found.skill_entry.name == "SKILL.md" and found.skill_entry.is_file()
    assert [path.name for path in found.skill_folders] == [
        "scripts",
        "config",
        "failure-analysis",
    ]
    assert "SUMMARY.md" in found.report.files
    assert ".tar.gz" in found.omit_suffixes


def test_findings_name_only_files_the_report_records(tmp_path: Path) -> None:
    """A findings file the report never records could not be read back."""
    _write_plugin(tmp_path, "second", extra='[findings]\nattempts = "results.csv"\n')
    with pytest.raises(PluginManifestError, match="unrecorded files"):
        load_plugins(tmp_path)


def test_a_second_plugin_is_a_folder_and_a_manifest(tmp_path: Path) -> None:
    """R2: the loader lists every manifest under the root, with no code naming them."""
    _write_plugin(tmp_path, "alpha")
    _write_plugin(tmp_path, "beta")

    assert [found.name for found in load_plugins(tmp_path)] == ["alpha", "beta"]
    assert plugin("beta", tmp_path).omit_suffixes == (".zip",)


def test_a_conversational_plugin_needs_no_run_contract(tmp_path: Path) -> None:
    """A chat plugin is a skill and a manifest, and shows evidence by default."""
    _write_chat_plugin(tmp_path, "chat")

    found = plugin("chat", tmp_path)

    assert found.targets == ()
    assert found.manifest.conversation.evidence is True


def test_a_conversational_plugin_can_turn_evidence_off(tmp_path: Path) -> None:
    """The manifest row is the only thing that hides a chat's evidence controls."""
    _write_chat_plugin(tmp_path, "chat", extra="[conversation]\nevidence = false\n")

    assert plugin("chat", tmp_path).manifest.conversation.evidence is False


@pytest.mark.parametrize(
    "missing",
    [
        r"^targets = .*\n",
        r"^\[inputs\]\n(?:.*\n)*?(?=\[)",
        r"^\[report\]\n(?:.*\n)*?(?=\[)",
        r"^\[instruction\]\n(?:.*\n)*\Z",
    ],
    ids=["targets", "inputs", "report", "instruction"],
)
def test_a_one_shot_plugin_still_needs_its_run_contract(
    tmp_path: Path, missing: str
) -> None:
    """Only a conversational manifest may leave out what a run reads and writes."""
    manifest = _write_plugin(tmp_path, "epsilon") / "plugin.toml"
    text = manifest.read_text()
    manifest.write_text(re.sub(missing, "", text, flags=re.MULTILINE))
    assert manifest.read_text() != text

    with pytest.raises(PluginManifestError, match="epsilon"):
        load_plugins(tmp_path)


def test_a_manifest_declares_its_roles_in_order(tmp_path: Path) -> None:
    """`[[roles]]` rows are the plugin's picks, in manifest order, each with the
    harnesses it allows; none listed allows any harness that runs plugins."""
    _write_plugin(
        tmp_path,
        "roled",
        extra=(
            '[[roles]]\nname = "graph"\nharnesses = ["codex"]\n'
            '[[roles]]\nname = "executor"\n'
        ),
    )

    found = plugin("roled", tmp_path)

    assert found.role_names == ("graph", "executor")
    assert [role.harnesses for role in found.manifest.roles] == [("codex",), ()]


def test_a_plugin_without_roles_has_the_one_implicit_role(tmp_path: Path) -> None:
    """No `[[roles]]` is today's single pick, under the default role's name."""
    _write_plugin(tmp_path, "solo")

    assert plugin("solo", tmp_path).role_names == (DEFAULT_ROLE,)
    assert plugin("solo", tmp_path).manifest.roles == ()


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('[[roles]]\nname = "a"\n[[roles]]\nname = "a"\n', "role names must be unique"),
        ('[[roles]]\nname = "a"\nharnesses = ["nope"]\n', "unknown harnesses"),
        ('[[roles]]\nname = "A b"\n', "should match pattern"),
        ('[[roles]]\nname = "a"\nharness = ["codex"]\n', "Extra inputs"),
        (
            '[[roles]]\nname = "a"\n[[roles]]\nname = "b"\nserves = "nope"\n',
            "serves no other role",
        ),
        (
            '[[roles]]\nname = "a"\n[[roles]]\nname = "b"\nserves = "b"\n',
            "serves no other role",
        ),
        (
            '[[roles]]\nname = "a"\nserves = "b"\n[[roles]]\nname = "b"\n',
            "it never starts",
        ),
        (
            '[[roles]]\nname = "a"\n[[roles]]\nname = "b"\nserves = "a"\n'
            '[[roles]]\nname = "c"\nserves = "b"\n',
            "serves a role that never starts",
        ),
    ],
    ids=[
        "duplicate",
        "unknown-harness",
        "bad-name",
        "typo",
        "serves-unknown",
        "serves-itself",
        "first-serves",
        "serves-a-serving-role",
    ],  # fmt: skip
)
def test_a_role_the_loader_cannot_use_is_refused_at_load(
    tmp_path: Path, extra: str, message: str
) -> None:
    """A repeated name, a harness no row runs plugins with, an unusable name and a typo
    in a role row each fail at load, naming the plugin."""
    _write_plugin(tmp_path, "roled", extra=extra)

    with pytest.raises(PluginManifestError, match=f"(?s)roled.*{message}"):
        load_plugins(tmp_path)


def test_a_conversational_plugin_has_one_pick_not_roles(tmp_path: Path) -> None:
    """Task QA's session freezes one pick, so a chat manifest declaring roles fails."""
    _write_chat_plugin(tmp_path, "chat", extra='[[roles]]\nname = "a"\n')

    with pytest.raises(PluginManifestError, match="not roles"):
        load_plugins(tmp_path)


def test_a_roles_route_is_named_by_its_own_id(tmp_path: Path) -> None:
    """The default role keeps the run's own id, so a one-role run's key names do not
    change; every other role has a stable id of its own the gateway can tell apart."""
    from uuid import uuid4

    run = uuid4()

    assert role_route_id(run, DEFAULT_ROLE) == run
    assert role_route_id(run, "graph") == role_route_id(run, "graph")
    assert len({run, role_route_id(run, "graph"), role_route_id(run, "executor")}) == 3
    assert role_route_id(run, "graph") != role_route_id(uuid4(), "graph")


def test_a_missing_skill_entry_is_refused_by_plugin_name(tmp_path: Path) -> None:
    """A manifest pointing at a SKILL.md that is not there fails at load, naming it."""
    folder = _write_plugin(tmp_path, "gamma")
    (folder / "src" / "skills" / "go" / "SKILL.md").unlink()

    with pytest.raises(PluginManifestError, match="gamma"):
        load_plugins(tmp_path)


def test_an_unknown_manifest_key_is_refused(tmp_path: Path) -> None:
    """A typo in a manifest fails at load instead of being ignored."""
    _write_plugin(tmp_path, "delta", extra='agnet = "codex"\n')

    with pytest.raises(PluginManifestError, match="delta"):
        load_plugins(tmp_path)


def test_an_unknown_plugin_name_is_refused(tmp_path: Path) -> None:
    """Asking for a plugin the root does not hold names it."""
    _write_plugin(tmp_path, "alpha")

    with pytest.raises(PluginManifestError, match="omega"):
        plugin("omega", tmp_path)


def test_the_plugins_root_is_the_checkout_folder_unless_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default root is the checkout's (or image's) `packages/plugins`;
    `GE_PLUGINS_ROOT` names another."""
    monkeypatch.delenv("GE_PLUGINS_ROOT", raising=False)
    assert plugins_root() == REPO_PLUGINS
    monkeypatch.setenv("GE_PLUGINS_ROOT", str(tmp_path))
    assert plugins_root() == tmp_path


def test_plugin_code_stays_out_of_the_runner_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner build hashes `ge_core.config` and its imports, so plugin settings
    living there would force a runner image rebuild for an analysis-only change."""
    root = runner_contract.repo_root()
    assert root is not None
    from functools import cache

    monkeypatch.setattr(
        runner_contract, "_recipe_module", cache(runner_contract._recipe_module)
    )
    assert "plugins_root" not in runner_contract._recipe_sources(root)


async def test_publishing_a_skill_twice_gives_one_digest_and_stores_nothing_new(
    tmp_path: Path,
) -> None:
    """KTD2: the folder is content-addressed, so a repeat launch uploads nothing."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.run_plugins import publish_skill

    store = LocalFileStorage(tmp_path / "cas")
    found = plugin("run-analysis", REPO_PLUGINS)

    first = await publish_skill(found, store)
    objects = sorted(path.name for path in (tmp_path / "cas").rglob("*"))
    second = await publish_skill(found, store)

    assert first == second
    assert first.startswith("cas:sha256:") and first.endswith("/analyze-runs")
    assert sorted(path.name for path in (tmp_path / "cas").rglob("*")) == objects


async def test_the_runner_rebuilds_the_packed_skill_folder(tmp_path: Path) -> None:
    """The reference resolves through the runner's materialiser to SKILL.md beside
    scripts/ and config/ and a VERSION, with no compiled files."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import materialise_bundle, skill_reference_parts
    from ge_core.run_plugins import publish_skill

    store = LocalFileStorage(tmp_path / "cas")
    # Copy only the shipped sources and manifest, not the unrelated eval datasets.
    copied = tmp_path / "plugins"
    source = REPO_PLUGINS / "run-analysis"
    destination = copied / "run-analysis"
    shutil.copytree(source / "src", destination / "src")
    shutil.copyfile(source / "plugin.toml", destination / "plugin.toml")
    shutil.copytree(REPO_PLUGINS / SHARED_FOLDER, copied / SHARED_FOLDER)
    found = plugin("run-analysis", copied)
    (found.folder / "src" / "scripts" / "__pycache__").mkdir(exist_ok=True)
    reference = await publish_skill(found, store)

    parts = skill_reference_parts(reference)
    assert parts is not None
    root = await materialise_bundle(store, parts[0], tmp_path / "bundles")
    folder = root / parts[1]
    files = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}

    assert {
        "SKILL.md",
        "VERSION",
        "scripts/ra_plan.py",
        "config/fetch-rules.toml",
        "failure-analysis/METHOD.md",
    } <= files
    assert not any("__pycache__" in name or name.endswith(".pyc") for name in files)
    assert (folder / "VERSION").read_text() == f"{found.version}\n"


def test_the_instruction_names_the_target_model_and_folders() -> None:
    """The launch fills the template: each id in the kind's form, and the paths."""
    found = plugin("run-analysis", REPO_PLUGINS)

    text = found.instruction(
        "jobs", ["a1", "b2"], model="claude-sonnet-5-5", skill_dir="/h/s", out="/h/out"
    )

    assert (
        "python3 /h/s/scripts/ra_fetch.py --job a1 --job b2 --recorded /h/s/inputs "
        "--out /h/out" in text
    )
    assert "--model claude-sonnet-5-5" in text
    assert "{" not in text


def test_an_accepted_target_without_an_instruction_form_is_refused(
    tmp_path: Path,
) -> None:
    """Every target the manifest accepts must say how it is named to the plugin."""
    _write_plugin(tmp_path, "eps", targets='["jobs", "round"]')

    with pytest.raises(PluginManifestError, match="eps"):
        load_plugins(tmp_path)


async def test_inputs_travel_inside_the_skill_folder_by_digest(tmp_path: Path) -> None:
    """Staged inputs are entries under <skill>/inputs/ naming digests already stored, so
    the runner installs them with the skill and nothing is uploaded twice."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.bundle import materialise_bundle, skill_reference_parts
    from ge_core.layer_manifest import LayerEntry
    from ge_core.run_plugins import publish_skill

    store = LocalFileStorage(tmp_path / "cas")
    found = plugin("run-analysis", REPO_PLUGINS)
    stored = await store.put_bytes(b'{"/jobs/a": {}}')
    trace = await store.put_bytes(b"trajectory")
    inputs = [
        LayerEntry("files", directory=True),
        LayerEntry("files/t1", directory=True),
        LayerEntry("empty", directory=True),
        LayerEntry("responses.json", stored.digest, 15),
        LayerEntry("files/t1/agent/trajectory.json", trace.digest, 10, mode=0o755),
    ]

    reference = await publish_skill(found, store, inputs)
    parts = skill_reference_parts(reference)
    assert parts is not None
    root = await materialise_bundle(store, parts[0], tmp_path / "bundles")
    folder = root / parts[1] / "inputs"

    assert (folder / "empty").is_dir()
    assert (folder / "files/t1/agent/trajectory.json").stat().st_mode & 0o777 == 0o755
    assert (folder / "responses.json").read_bytes() == b'{"/jobs/a": {}}'
    assert (folder / "files" / "t1" / "agent" / "trajectory.json").read_text() == (
        "trajectory"
    )


def test_a_report_entry_key_is_refused(tmp_path: Path) -> None:
    """Filing always opens SUMMARY.md, so a manifest cannot name another entry file
    and see it ignored."""
    folder = _write_plugin(tmp_path, "epsilon")
    manifest = folder / "plugin.toml"
    manifest.write_text(
        manifest.read_text().replace(
            'folder = "out"\n', 'folder = "out"\nentry = "README.md"\n'
        )
    )

    with pytest.raises(PluginManifestError, match="epsilon"):
        load_plugins(tmp_path)


def test_the_shipped_instruction_keeps_every_write_in_the_report_folder() -> None:
    """The agent writes only its report folder; no Harbor marker file is asked for."""
    text = plugin("run-analysis", REPO_PLUGINS).instruction(
        "jobs", ["a1"], model="claude-sonnet-5-5", skill_dir="/h/s", out="/h/out"
    )

    assert "Write nothing outside `/h/out`." in text
    assert "output.txt" not in text


def test_the_report_is_the_listed_files_and_dirs_without_drafts() -> None:
    """One rule picks the report's files, for the container that stores them."""
    found = plugin("run-analysis", REPO_PLUGINS)

    assert found.records("SUMMARY.md")
    assert found.records("sections/task-a.md")
    assert not found.records("sections/draft-task-a.md")
    assert not found.records("raw/trial.json")
    assert not found.records("sections")


@pytest.mark.parametrize("prepare", ["python3", [""], ["python3", " "]])
def test_malformed_preparation_is_refused(prepare: object) -> None:
    """The optional preparation command must be a nonempty argv tuple."""
    from pydantic import ValidationError

    from ge_core.run_plugins import ReportSpec

    with pytest.raises(ValidationError):
        ReportSpec.model_validate(
            {"folder": "out", "files": [], "check": ["true"], "prepare_check": prepare}
        )


def test_preparation_requires_check_and_defaults_absent() -> None:
    """Other plugins keep their existing behavior without the opt-in hook."""
    from pydantic import ValidationError

    from ge_core.run_plugins import ReportSpec

    assert ReportSpec(folder="out", files=()).prepare_check == ()
    with pytest.raises(ValidationError):
        ReportSpec(folder="out", files=(), prepare_check=("true",))


def test_refinement_plugin_is_discovered_and_declares_no_execution_targets():
    """The derived plugin uses the shared runner and a dedicated frozen input target."""
    found = plugin("skill-refinement", REPO_PLUGINS)
    assert found.targets == ("refinement",)
    assert found.report.files == ("SUMMARY.md", "candidate.json")
    assert found.report.check


@pytest.mark.parametrize("path", ["../SKILL.md", "scripts/check.py", "missing.md"])
def test_editable_declarations_cannot_name_code_or_unshipped_files(tmp_path, path):
    """An invalid edit declaration fails before it can appear in the target picker."""
    folder = _write_plugin(tmp_path, "editable")
    manifest = folder / "plugin.toml"
    manifest.write_text(
        manifest.read_text().replace("[skill]\n", f'[skill]\neditable = ["{path}"]\n')
    )
    with pytest.raises(PluginManifestError):
        load_plugins(tmp_path)


def _with_shared(root: Path, skill_lines: str, component: str = "method") -> Path:
    """A plugin whose `[skill]` adds *skill_lines*, beside a shared component folder
    holding `METHOD.md`."""
    shared = root / "shared" / component
    shared.mkdir(parents=True)
    (shared / "METHOD.md").write_text("# Method\n")
    folder = _write_plugin(root, "sharer")
    manifest = folder / "plugin.toml"
    manifest.write_text(
        manifest.read_text().replace("[skill]\n", f"[skill]\n{skill_lines}")
    )
    return folder


def test_a_shared_component_bakes_beside_the_skill_entry(tmp_path: Path) -> None:
    """A component under the plugins root's `shared/` is baked at its own name."""
    from ge_core.run_plugins import copy_skill

    _with_shared(tmp_path, 'shared = ["method"]\n')
    found = plugin("sharer", tmp_path)
    copy_skill(found, tmp_path / "laid")

    assert (tmp_path / "laid" / "method" / "METHOD.md").read_text() == "# Method\n"
    assert "method/METHOD.md" in published_skill_files(found)
    assert [path.name for path in found.skill_folders] == ["scripts", "method"]


def test_the_shared_folder_is_never_loaded_as_a_plugin(tmp_path: Path) -> None:
    """`shared/` has no manifest, so the plugins root still lists only plugins."""
    _with_shared(tmp_path, 'shared = ["method"]\n')
    assert [found.name for found in load_plugins(tmp_path)] == ["sharer"]


@pytest.mark.parametrize(
    "lines",
    [
        'shared = ["missing"]\n',
        'shared = ["../method"]\n',
        'shared = ["scripts"]\n',
    ],
    ids=["unknown component", "a path, not a name", "a name an include bakes"],
)
def test_a_shared_component_must_be_a_distinct_existing_name(
    tmp_path: Path, lines: str
) -> None:
    """Only a name under `shared/` is accepted, and it may not collide at bake."""
    (tmp_path / "shared" / "scripts").mkdir(parents=True)
    _with_shared(tmp_path, lines)
    with pytest.raises(PluginManifestError):
        load_plugins(tmp_path)


def test_a_shared_file_may_be_declared_editable(tmp_path: Path) -> None:
    """Task QA may propose an edit to a shared component's prose."""
    _with_shared(tmp_path, 'shared = ["method"]\neditable = ["method/METHOD.md"]\n')
    assert plugin("sharer", tmp_path).skill.editable == ("method/METHOD.md",)


@pytest.mark.parametrize(
    ("entry", "include"),
    [
        ("src/skills/go/SKILL.md", "../../internal-docs"),
        ("src/skills/go/SKILL.md", "src/../../docs"),
        ("../other/SKILL.md", "src/scripts"),
    ],
)
def test_a_repository_manifest_cannot_bake_files_outside_its_plugin(
    entry: str, include: str
) -> None:
    """Prompts normalizes manifest paths against the tree, so an entry or include
    that climbs out would list another folder's files; only `shared` reaches beside."""
    text = (
        f'version = "1.0.0"\n[skill]\nname = "go"\nentry = "{entry}"\n'
        f'include = ["{include}"]\n'
    )
    assert parse_skill_manifest(text) is None


def test_a_link_in_a_shared_component_is_refused(tmp_path: Path) -> None:
    """A link could bake a file outside the component, as it could from an include."""
    _with_shared(tmp_path, 'shared = ["method"]\n')
    (tmp_path / "shared" / "method" / "out.md").symlink_to(tmp_path / "secret.md")
    with pytest.raises(PluginManifestError, match="link"):
        published_skill_files(plugin("sharer", tmp_path))


def test_a_linked_shared_root_is_refused(tmp_path: Path) -> None:
    """A `shared/` that links outside the plugins root would bake that folder's files,
    so its components are checked against the real plugins root, not the link target."""
    root = tmp_path / "plugins"
    _with_shared(root, 'shared = ["method"]\n')
    (root / "shared").rename(tmp_path / "outside")
    (root / "shared").symlink_to(tmp_path / "outside")
    with pytest.raises(PluginManifestError, match="outside the plugin folder"):
        plugin("sharer", root)


def test_the_shipped_rules_leave_lz4_with_the_archives() -> None:
    """Both run-reading plugins share the archive rule."""
    root = plugins_root()
    assert root is not None
    for name in ("run-analysis", "skill-refinement"):
        assert ".lz4" in plugin(name, root).omit_suffixes


def test_every_plugin_skill_has_one_layout(tmp_path: Path) -> None:
    """`copy_skill` lays out what `skill_layout` names, for every real plugin."""
    from ge_core.run_plugins import copy_skill, load_plugins, skill_layout

    for found in load_plugins(REPO_PLUGINS):
        if found.manifest.external:
            continue  # an external plugin ships no skill
        laid = tmp_path / found.name
        copy_skill(found, laid)
        on_disk = {
            p.relative_to(laid).as_posix() for p in laid.rglob("*") if p.is_file()
        }
        layout = skill_layout(
            found.skill,
            lambda include, found=found: [
                p.relative_to(found.folder / include).as_posix()
                for p in (found.folder / include).rglob("*")
                if p.is_file()
            ],
        )
        assert on_disk == set(layout), found.name


def test_a_plugin_whose_report_does_not_record_the_entry_file_is_refused(tmp_path):
    """A run's report page opens on SUMMARY.md, so a plugin that files a report without
    one is refused when it loads instead of on its first run in production."""
    from ge_core.run_plugins import PluginManifestError, plugin

    folder = _write_plugin(tmp_path, "no-entry")
    manifest = folder / "plugin.toml"
    manifest.write_text(manifest.read_text().replace('["SUMMARY.md"]', '["report.md"]'))

    with pytest.raises(PluginManifestError, match="SUMMARY.md"):
        plugin("no-entry", tmp_path)


def test_a_plugin_that_omits_the_entry_file_from_its_report_is_refused(tmp_path):
    """An `omit_prefixes` matching SUMMARY.md drops the entry from the stored report."""
    from ge_core.run_plugins import PluginManifestError, plugin

    folder = _write_plugin(tmp_path, "hidden-entry")
    manifest = folder / "plugin.toml"
    manifest.write_text(
        manifest.read_text().replace(
            "dirs = []\n", 'dirs = []\nomit_prefixes = ["SUMM"]\n'
        )
    )

    with pytest.raises(PluginManifestError, match="SUMMARY.md"):
        plugin("hidden-entry", tmp_path)


def test_resources_on_the_cloud_run_lane_are_refused_at_load(tmp_path: Path) -> None:
    """Only a Batch VM is sized from `[resources]`; on Cloud Run the table would be
    silently ignored, so the loader names it (PR 1773 review)."""
    _write_plugin(tmp_path, "sized", extra="[resources]\ncpus = 8\n")

    with pytest.raises(PluginManifestError, match='(?s)sized.*lane = "gcpbatch"'):
        load_plugins(tmp_path)


_EXTERNAL_ROLE = '[[roles]]\nname = "reviewer"\nharnesses = ["codex", "claude-code"]\n'


def _write_external_plugin(
    root: Path, name: str, extra: str = "", roles: str = _EXTERNAL_ROLE
) -> Path:
    """An external plugin: a manifest with its card text and one role, and no skill."""
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "plugin.toml").write_text(
        f'name = "{name}"\ntitle = "T"\nversion = "1.0.0"\ndescription = "d"\n'
        f"external = true\n{extra}{roles}"
    )
    return folder


def test_an_external_plugin_needs_only_its_card_and_one_role(tmp_path: Path) -> None:
    """The app only holds its pick, so it loads with no skill, targets or time limit."""
    _write_external_plugin(tmp_path, "outside")

    found = plugin("outside", tmp_path)

    assert found.manifest.external and found.role_names == ("reviewer",)
    assert found.manifest.skill is None and found.skill_file is None
    assert published_skill_files(found) == ()
    with pytest.raises(PluginManifestError, match="no skill"):
        _ = found.skill_entry


@pytest.mark.parametrize(
    ("extra", "named"),
    [
        ('targets = ["jobs"]\n', "targets"),
        ("agent_timeout_sec = 60\n", "agent_timeout_sec"),
        ("conversational = true\n", "conversational"),
        # A lane has a default, so only one the manifest names counts as declared.
        ('lane = "gcpbatch"\n', "lane"),
        ('[step]\nbefore = "src:before"\n', "step"),
        ('[skill]\nname = "go"\nentry = "SKILL.md"\n', "skill"),
    ],
)
def test_an_external_plugin_names_nothing_a_run_reads(
    tmp_path: Path, extra: str, named: str
) -> None:
    """Its run happens outside the app, so what only an in-app run reads is refused."""
    roles = _EXTERNAL_ROLE if extra.startswith("[") else ""
    tail = "" if extra.startswith("[") else _EXTERNAL_ROLE
    _write_external_plugin(tmp_path, "outside", extra=roles + extra, roles=tail)

    with pytest.raises(PluginManifestError, match=f"it has no {named}"):
        load_plugins(tmp_path)


@pytest.mark.parametrize("roles", ["", _EXTERNAL_ROLE + '[[roles]]\nname = "second"\n'])
def test_an_external_plugin_has_exactly_one_role(tmp_path: Path, roles: str) -> None:
    """The runner asks for one pick, so the manifest declares one role."""
    _write_external_plugin(tmp_path, "outside", roles=roles)

    with pytest.raises(PluginManifestError, match="one role"):
        load_plugins(tmp_path)


def test_a_plugin_each_person_picks_for_has_a_role_for_each_agent(
    tmp_path: Path,
) -> None:
    """Its runner takes the pick of whoever it runs for, so it may ask for several."""
    more = '[[roles]]\nname = "judge"\n[[roles]]\nname = "review"\n'
    _write_external_plugin(
        tmp_path, "evals", extra="own_picks = true\n", roles=_EXTERNAL_ROLE + more
    )

    found = plugin("evals", tmp_path)

    assert found.role_names == ("reviewer", "judge", "review")


def test_a_plugin_the_app_runs_still_needs_a_skill_and_a_time_limit(
    tmp_path: Path,
) -> None:
    """Making both optional for an external plugin leaves them required for the rest."""
    folder = _write_plugin(tmp_path, "inside")
    manifest = folder / "plugin.toml"
    text = manifest.read_text()

    manifest.write_text(text.replace("agent_timeout_sec = 60\n", ""))
    with pytest.raises(PluginManifestError, match="agent_timeout_sec"):
        load_plugins(tmp_path)
    manifest.write_text(
        text.split("[skill]")[0] + "[inputs]" + text.split("[inputs]")[1]
    )
    with pytest.raises(PluginManifestError, match=r"needs \[skill\]"):
        load_plugins(tmp_path)


@pytest.mark.parametrize(
    ("name", "runner_only"),
    [("code-review", ()), ("open-code-review", ("opencode", "pi"))],
)
def test_the_shipped_review_cards_are_external(
    name: str, runner_only: tuple[str, ...]
) -> None:
    """Both pull-request reviews run on GitHub Actions; the app ships their card."""
    found = plugin(name, REPO_PLUGINS)

    assert found.manifest.external
    (role,) = found.manifest.roles
    shared = ("codex", "claude-code", "antigravity-cli")
    assert role.harnesses == (*shared, *runner_only)


def test_role_traces_accepts_relative_globs_and_refuses_unsafe_or_serving(
    tmp_path: Path,
) -> None:
    """Roles may declare extra HOME trace globs; unsafe paths or `serves` fail."""
    _write_plugin(
        tmp_path,
        "good",
        extra=(
            '[[roles]]\nname = "first"\n'
            'traces = [".work/push.log", "repo/.review/*.json"]\n'
        ),
    )
    assert plugin("good", tmp_path).manifest.roles[0].traces == (
        ".work/push.log",
        "repo/.review/*.json",
    )

    for bad in ("/etc/passwd", "../outside.log", "."):
        folder = tmp_path / f"bad-{abs(hash(bad))}"
        folder.mkdir()
        _write_plugin(
            folder,
            "bad",
            extra=f'[[roles]]\nname = "first"\ntraces = [{bad!r}]\n',
        )
        with pytest.raises(PluginManifestError, match="trace"):
            load_plugins(folder)

    serving = tmp_path / "serving"
    serving.mkdir()
    _write_plugin(
        serving,
        "serving",
        extra=(
            '[[roles]]\nname = "first"\n'
            '[[roles]]\nname = "helper"\nserves = "first"\ntraces = ["a.log"]\n'
        ),
    )
    with pytest.raises(PluginManifestError, match="serves a role"):
        load_plugins(serving)
