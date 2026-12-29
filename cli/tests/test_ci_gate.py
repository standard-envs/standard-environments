"""CI selection and failure propagation, evaluated from the actual workflow."""

import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from scripts import ci_test_plan, run_touched_tests, surface_map, terraform_roots
from scripts.ci_test_paths import collected_weights, shard_paths
from scripts.ci_test_plan import FULL_MATRIX, plan

ROOT = Path(__file__).resolve().parents[2]


def workflow():
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())


def test_python_shards_cover_every_configured_suite_exactly_once():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    roots = config["tool"]["pytest"]["ini_options"]["testpaths"]
    job = workflow()["jobs"]["python-tests"]
    matrix = plan([], full=True)["matrix"]["include"]
    assert job["strategy"]["matrix"] == "${{ fromJSON(needs.plan.outputs.matrix) }}"
    command = next(
        step["run"] for step in job["steps"] if step.get("name") == "Python tests"
    )
    assert "pytest -c pyproject.toml " in command

    def runnable(roots: list[str]) -> set[str]:
        """Every runnable test file under *roots*."""
        return {
            str(path)
            for root in roots
            for pattern in ("test_*.py", "*_test.py")
            for path in Path(root).rglob(pattern)
        }

    gate_roots = [str(root.relative_to(ROOT)) for root in surface_map.test_roots(ROOT)]
    expected = runnable(gate_roots)
    assert runnable(roots) <= expected
    plugins = [
        str(path.relative_to(ROOT)) for path in ROOT.glob("packages/plugins/*/tests")
    ]
    assert runnable(plugins) <= expected
    selected = []
    for shard in matrix:
        selected.extend(
            shard_paths(
                shard["paths"].split(),
                shard.get("shard", 0),
                shard.get("shard_count", 1),
            )
        )
    assert set(selected) == expected
    assert len(selected) == len(set(selected))


def test_shards_are_balanced_by_test_count_not_by_file_position(tmp_path):
    weights = {"test_a.py": 9, "test_b.py": 1, "test_c.py": 1, "test_d.py": 1}
    for name, count in weights.items():
        body = "".join(f"def test_{i}(): pass\n" for i in range(count))
        (tmp_path / name).write_text(body)

    shards = [shard_paths([str(tmp_path)], index, 2) for index in range(2)]

    loads = [sum(weights[Path(f).name] for f in shard) for shard in shards]
    assert sorted(loads) == [3, 9]
    assert sorted(f for shard in shards for f in shard) == sorted(
        str(tmp_path / name) for name in weights
    )
    assert shards == [shard_paths([str(tmp_path)], index, 2) for index in range(2)]


def test_shard_weights_come_from_pytest_collection_when_given(tmp_path):
    # Static fallback counts nested (class) tests; a collection listing wins over it.
    (tmp_path / "test_class.py").write_text(
        "class TestOne:\n    def test_a(self): pass\n    def test_b(self): pass\n"
    )
    (tmp_path / "test_params.py").write_text("def test_p(): pass\n")
    (tmp_path / "test_plain.py").write_text("def test_x(): pass\ndef test_y(): pass\n")

    static = [shard_paths([str(tmp_path)], index, 2) for index in range(2)]
    assert sorted(len(s) for s in static) == [1, 2]
    assert str(tmp_path / "test_class.py") not in static[1]  # two nested tests

    listing = "".join(f"{tmp_path}/test_params.py::test_p[{i}]\n" for i in range(9))
    listing += f"{tmp_path}/test_plain.py::test_x\n"
    listing += f"{tmp_path}/test_class.py::TestOne::test_a\n"
    listing += "9 deselected in 0.1s\n"
    weights = collected_weights(listing)
    assert weights == {
        f"{tmp_path}/test_params.py": 9,
        f"{tmp_path}/test_plain.py": 1,
        f"{tmp_path}/test_class.py": 1,
    }
    weighted = [
        shard_paths([str(tmp_path)], index, 2, weights=weights) for index in range(2)
    ]
    assert weighted[0] == [str(tmp_path / "test_params.py")]
    assert len(weighted[1]) == 2


def test_the_workflow_takes_the_shard_count_from_the_plan():
    job = workflow()["jobs"]["python-tests"]
    command = next(
        step["run"] for step in job["steps"] if step.get("name") == "Python tests"
    )
    assert "--count '${{ matrix.shard_count }}'" in command
    assert "--collect-only -q" in command
    assert "--collected test-results/collected.txt" in command
    assert command.count('-m "$MARKS"') == 2
    api = [row for row in plan([], full=True)["matrix"]["include"] if "shard" in row]
    assert [row["shard"] for row in api] == list(range(len(api)))
    assert {row["shard_count"] for row in api} == {len(api)}
    assert len(api) == 3


def test_python_type_gate_covers_every_workspace_source_root():
    """mypy reads every uv workspace member's `src`, and none of the TypeScript ones."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    configured = set(config["tool"]["mypy"]["mypy_path"])
    members = config["tool"]["uv"]["workspace"]
    workspace = {
        str(source.relative_to(ROOT))
        for pattern in members["members"]
        for member in ROOT.glob(pattern)
        if (member / "pyproject.toml").is_file()
        and str(member.relative_to(ROOT)) not in members["exclude"]
        for source in [member / "src"]
        if source.is_dir()
    }
    assert "cli/src" in workspace and "services/zero/src" not in workspace
    assert configured == workspace

    recipe = (ROOT / "Makefile").read_text().partition("type-py:\n")[2]
    recipe = recipe.partition("\n\n")[0]
    assert configured <= set(recipe.split())


def test_dispatch_vitest_links_zeros_packages_after_installing_webs():
    """The web suite imports Zero's sources, whose packages link to web's once those
    are installed and before Vitest runs."""
    steps = [step.get("run", "") for step in workflow()["jobs"]["web-tests"]["steps"]]
    install = steps.index("cd web && pnpm install --frozen-lockfile")
    link = steps.index("make services/zero/node_modules")
    vitest = next(index for index, run in enumerate(steps) if "vitest run" in run)
    assert install < link < vitest


def test_dispatch_tools_provisions_parser_runtime_before_cli_tests():
    """The tools matrix has the pinned Node and Bun for the parser's own setup, and
    keeps pnpm for the roots that still use it."""
    jobs = workflow()["jobs"]
    tools = next(
        row
        for row in plan([], full=True)["matrix"]["include"]
        if row["surface"] == "tools"
    )
    assert "cli" in tools["paths"].split()
    python_steps = jobs["python-tests"]["steps"]
    web_steps = jobs["web-tests"]["steps"]
    for action in ("pnpm/action-setup@", "actions/setup-node@"):
        reference = next(
            step for step in web_steps if step.get("uses", "").startswith(action)
        )
        actual = next(
            step for step in python_steps if step.get("uses", "").startswith(action)
        )
        assert actual["uses"] == reference["uses"]
        assert actual["if"] == "matrix.surface == 'tools'"
        assert python_steps.index(actual) < next(
            index
            for index, step in enumerate(python_steps)
            if step.get("name") == "Python tests"
        )
        if action.startswith("pnpm/"):
            assert actual["with"] == reference["with"]
        else:
            # The parser has no pnpm lock left to key a pnpm cache on.
            assert actual["with"] == {"node-version-file": ".nvmrc"}
    bun = next(s for s in python_steps if s.get("name") == "Install the pinned Bun")
    assert bun["if"] == "matrix.surface == 'tools'"
    assert bun["run"].split("\n")[:2] == [
        "python3 images/web/fetch_bun.py .bun-version images/web/bun-releases.json "
        '"$RUNNER_TEMP/bun"',
        'echo "$RUNNER_TEMP/bun/bin" >> "$GITHUB_PATH"',
    ]
    assert python_steps.index(bun) < next(
        index
        for index, step in enumerate(python_steps)
        if step.get("name") == "Python tests"
    )


@pytest.mark.parametrize(
    ("python_selected", "web_selected", "python_result", "web_result", "passed"),
    [
        ("true", "true", "success", "success", True),
        ("true", "false", "success", "skipped", True),
        ("false", "true", "skipped", "success", True),
        ("false", "false", "skipped", "skipped", True),
        ("true", "true", "skipped", "success", False),
        ("true", "true", "success", "skipped", False),
        ("true", "true", "failure", "success", False),
        ("true", "true", "success", "cancelled", False),
        ("false", "false", "success", "skipped", False),
        ("false", "false", "skipped", "failure", False),
        ("", "false", "skipped", "skipped", False),
    ],
)
def test_aggregate_accepts_only_expected_outcomes(
    python_selected, web_selected, python_result, web_result, passed
):
    gate = workflow()["jobs"]["full-tests"]
    assert gate["if"] == "always() && github.event_name == 'workflow_dispatch'"
    assert set(gate["needs"]) == {"plan", "lint", "python-tests", "web-tests"}
    result = run_aggregate(
        PYTHON_SELECTED=python_selected,
        WEB_SELECTED=web_selected,
        PYTHON_RESULT=python_result,
        WEB_RESULT=web_result,
    )
    assert (result.returncode == 0) == passed


def test_tests_run_only_on_dispatch_and_main_pushes_mark_the_merge() -> None:
    """Tests are paused; a main push still concludes CI with success, which Build chains
    on, and migrate-database.yml follows a published release instead (ADR-0028)."""
    config = workflow()
    triggers = config.get("on", config.get(True))
    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"]}
    jobs = config["jobs"]
    assert jobs["plan"]["if"] == "github.event_name == 'workflow_dispatch'"
    assert jobs["python-tests"]["needs"] == "plan"
    assert jobs["merged"]["if"] == "github.event_name == 'push'"
    assert "needs" not in jobs["merged"]
    build = yaml.safe_load((ROOT / ".github/workflows/build-images.yml").read_text())
    assert build.get("on", build.get(True))["workflow_run"]["workflows"] == ["CI"]
    migrate = yaml.safe_load(
        (ROOT / ".github/workflows/migrate-database.yml").read_text()
    )
    assert migrate.get("on", migrate.get(True))["workflow_run"]["workflows"] == [
        "Release"
    ]


def test_contracts_run_the_okf_checks_the_paused_lint_job_ran() -> None:
    """With Actions tests paused, `make contracts` in the pre-push gate is where
    OKF validation and the impact policy still run."""
    recipe = "\n".join(_contracts_recipe())

    assert (
        "ge-okf validate okf/ --profile ge-graph --strict --external-root .notes"
        in recipe
    )
    assert (
        "ge-okf impact okf/ --policy okf/coverage-policy.json --base origin/main"
        in recipe
    )


def run_aggregate(**overrides):
    step = workflow()["jobs"]["full-tests"]["steps"][0]
    values = (
        dict(
            PLAN_RESULT="success",
            LINT_RESULT="success",
            PYTHON_SELECTED="false",
            WEB_SELECTED="false",
            PYTHON_RESULT="skipped",
            WEB_RESULT="skipped",
        )
        | overrides
    )
    assert set(step["env"]) == set(values)
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        env={**os.environ, **values},
        check=False,
        timeout=5,
    )


@pytest.mark.parametrize("dependency", ["PLAN_RESULT", "LINT_RESULT"])
def test_aggregate_rejects_failed_prerequisite(dependency):
    assert run_aggregate(**{dependency: "failure"}).returncode != 0


@pytest.mark.parametrize(
    ("paths", "surfaces", "web"),
    # This file names these paths as data, so its `tools` shard reads them; `core`'s
    # storage guard reads API and worker sources; the map adds the tests aimed at them.
    [
        (
            ["services/api/src/ge_api/main.py"],
            {"api-1", "api-2", "api-3", "core", "plugins", "tools"},
            False,
        ),
        (
            ["services/gateway-runtime/src/ge_gateway_runtime/main.py"],
            {"api-1", "api-2", "api-3", "gateway-runtime", "tools"},
            False,
        ),
        (
            ["services/worker/src/ge_worker/service.py"],
            {"api-1", "api-2", "api-3", "core", "tools", "worker"},
            False,
        ),
        (["packages/ge-core/tests/test_deleted.py"], {"core"}, False),
        (
            ["packages/ge-cloud-run-identity/src/ge_cloud_run_identity/token.py"],
            {"api-1", "api-2", "api-3", "tools"},
            False,
        ),
        (["web/src/components/example.tsx"], {"tools"}, True),
        (
            ["services/api/src/ge_api/main.py", "web/src/example.test.ts"],
            {"api-1", "api-2", "api-3", "core", "plugins", "tools"},
            True,
        ),
        # A doc's code blocks are read by the temp-folder guard in cli/tests.
        (["README.md"], {"tools"}, False),
        ([".gitignore"], set(), False),
    ],
)
def test_pr_selects_only_owned_surfaces(paths, surfaces, web, monkeypatch):
    """The plan maps selected roots to their owning surfaces, once per row."""
    roots = [
        str(
            next(row["paths"] for row in FULL_MATRIX if row["surface"] == surface)
        ).split()[0]
        for surface in surfaces
    ]
    monkeypatch.setattr(
        ci_test_plan, "touched_surfaces", lambda _paths: (roots, web, [])
    )
    selected = plan(paths)
    assert {row["surface"] for row in selected["matrix"]["include"]} == surfaces
    assert selected["web"] == web
    assert selected["python"] == bool(surfaces)
    assert ("lint-web" in selected["lint_targets"]) == web


@pytest.mark.parametrize(
    ("okf_reader", "tools_paths"),
    [(False, "cli"), (True, "packages/ge-okf cli")],
)
def test_cli_source_selects_exactly_the_surfaces_of_chosen_readers(
    monkeypatch, okf_reader, tools_paths
):
    """A ge-okf test contributes its surface only when the map chooses it."""
    path = "cli/src/ge_cli/main.py"
    readers = {
        "cli/tests/test_ci_gate.py": "linked",
        "services/api/tests/test_cli.py": "linked",
    }
    if okf_reader:
        readers["packages/ge-okf/tests/test_cli.py"] = "linked"
    picked = run_touched_tests.surface_map.Picked(
        run_touched_tests.surface_map.NO_MAP, [], {path: readers}, 0, 0.0
    )
    monkeypatch.setattr(run_touched_tests.surface_map, "pick", lambda *_args: picked)
    monkeypatch.setattr(run_touched_tests, "_shared_guard_readers", lambda _path: [])
    monkeypatch.setattr(run_touched_tests, "_tree_owners", lambda _path: [])
    monkeypatch.setattr(run_touched_tests, "_suites_naming", lambda _path: [])
    monkeypatch.setattr(run_touched_tests, "launchers_starting", lambda _path: [])
    monkeypatch.setattr(run_touched_tests, "_module_present", lambda *_args: True)
    monkeypatch.setattr(run_touched_tests, "_pytest_plugin_importers", lambda _tree: {})

    selected = plan([path])
    assert selected == {
        "matrix": {
            "include": [
                {
                    "surface": "api-1",
                    "paths": "services/api",
                    "shard": 0,
                    "shard_count": 3,
                },
                {
                    "surface": "api-2",
                    "paths": "services/api",
                    "shard": 1,
                    "shard_count": 3,
                },
                {
                    "surface": "api-3",
                    "paths": "services/api",
                    "shard": 2,
                    "shard_count": 3,
                },
                {"surface": "tools", "paths": tools_paths},
            ]
        },
        "python": True,
        "web": False,
        "lint_targets": "contracts lint-py type-py",
        "mode": "touched PR surfaces",
        "unmapped": [],
    }


def test_shared_python_configuration_selects_its_readers_but_not_web():
    """As the pre-push gate does, a shared input runs the suites of the tests naming it,
    not every suite and not web."""
    selected = plan(["pyproject.toml"])
    readers = run_touched_tests._suites_naming("pyproject.toml")
    assert "cli/tests/test_ci_gate.py" in readers
    assert selected["matrix"] == plan(readers)["matrix"]
    assert selected["mode"] == "touched PR surfaces"
    assert not selected["web"]


def test_a_plugin_test_selects_its_own_plugin_suite_without_going_full():
    """A plugin test runs its plugin's suite and the guards whose `SCANS` read it (test
    basenames, plugin skill layout) instead of failing over to every suite."""
    selected = plan(["packages/plugins/alert-triage/tests/test_app_slack.py"])
    assert selected["mode"] == "touched PR surfaces"
    assert selected["unmapped"] == []
    assert selected["python"] is True
    api = [
        {"surface": f"api-{shard + 1}", "paths": "services/api", "shard": shard}
        for shard in range(3)
    ]
    assert selected["matrix"]["include"] == [
        *({**row, "shard_count": 3} for row in api),
        {"surface": "tools", "paths": "cli"},
        {"surface": "plugins", "paths": "packages/plugins/alert-triage/tests"},
    ]


def test_a_plugin_manifest_selects_its_plugin_suite_in_the_plan(
    monkeypatch: pytest.MonkeyPatch,
):
    """The plan maps a plugin's own roots to the plugins surface, not every suite."""
    monkeypatch.setattr(
        ci_test_plan,
        "touched_surfaces",
        lambda _paths: (["cli", "packages/plugins/alert-triage/tests"], False, []),
    )
    selected = plan(["packages/plugins/alert-triage/plugin.toml"])
    assert selected["mode"] == "touched PR surfaces"
    assert selected["unmapped"] == []
    # Exact: the CLI test that names the manifest runs beside it, and nothing else.
    assert selected["matrix"]["include"] == [
        {"surface": "tools", "paths": "cli"},
        {"surface": "plugins", "paths": "packages/plugins/alert-triage/tests"},
    ]


def test_an_unnamed_plugin_asset_stays_on_touched_surfaces(
    monkeypatch: pytest.MonkeyPatch,
):
    """A plugin's own tests are the only root its asset maps to."""
    monkeypatch.setattr(
        ci_test_plan,
        "touched_surfaces",
        lambda _paths: (["packages/plugins/alert-triage/tests"], False, []),
    )
    asset = "/".join(("packages", "plugins", "alert-triage", "schemas", "new.json"))
    selected = plan([asset])
    assert selected["mode"] == "touched PR surfaces"
    assert selected["unmapped"] == []
    assert selected["python"] is True
    assert selected["matrix"]["include"] == [
        {"surface": "plugins", "paths": "packages/plugins/alert-triage/tests"}
    ]


def test_an_eval_task_fixture_does_not_fail_the_plan_over(
    monkeypatch: pytest.MonkeyPatch,
):
    """A generated task's fixture maps to its generator and plugin roots."""
    monkeypatch.setattr(
        ci_test_plan,
        "touched_surfaces",
        lambda _paths: (["cli", "packages/plugins/run-analysis/tests"], False, []),
    )
    fixture = "/".join(
        (
            "packages",
            "plugins",
            "run-analysis",
            "evals",
            "tasks",
            "ra-00000000",
            "steps",
            "master",
            "tests",
            "rubric",
            "x.md",
        )
    )
    selected = plan([fixture])
    assert selected["mode"] == "touched PR surfaces"
    assert selected["unmapped"] == []
    assert selected["python"] is True
    # Exact: the generator's suite and the temp guard read the task, nothing else runs.
    assert selected["matrix"]["include"] == [
        {"surface": "tools", "paths": "cli"},
        {"surface": "plugins", "paths": "packages/plugins/run-analysis/tests"},
    ]


def test_an_unowned_fixture_in_an_unregistered_folder_runs_every_suite(
    monkeypatch: pytest.MonkeyPatch,
):
    """Its folder has no CI partition, so the plan is full rather than silent."""
    path = "/".join(("services", "api", "src", "tests", "fixture.json"))
    monkeypatch.setattr(
        ci_test_plan,
        "touched_surfaces",
        lambda _paths: ([], False, [path]),
    )
    selected = plan([path])
    assert selected["mode"] == "full"
    assert selected["matrix"] == plan([], full=True)["matrix"]


def test_unknown_source_fails_over_to_full_coverage():
    selected = plan(["unmapped/launch.sh"])
    assert selected["matrix"] == plan([], full=True)["matrix"]
    assert selected["web"]
    assert selected["unmapped"] == ["unmapped/launch.sh"]


def test_ci_planner_uses_all_pr_commits_and_both_rename_sides(tmp_path, monkeypatch):
    import json

    from scripts.ci_test_plan import main

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "CI test")
    git("config", "user.email", "ci-test@example.invalid")
    old = tmp_path / "services/api/tests/test_move.py"
    old.parent.mkdir(parents=True)
    old.write_text("def test_example(): pass\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    new = tmp_path / "services/worker/tests/test_move.py"
    new.parent.mkdir(parents=True)
    git("mv", str(old), str(new))
    git("commit", "-qm", "move between surfaces")
    (tmp_path / ".gitattributes").write_text("# later metadata-only commit\n")
    git("add", ".")
    git("commit", "-qm", "later commit")
    head = git("rev-parse", "HEAD")
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps({"pull_request": {"base": {"sha": base}, "head": {"sha": head}}})
    )
    output = tmp_path / "output"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    main()
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    rows = json.loads(values["matrix"])["include"]
    assert {row["surface"] for row in rows} == {"api-1", "api-2", "api-3", "worker"}
    assert values["web"] == "false"

    for event_name in ("push", "workflow_dispatch"):
        monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)
        main()
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert json.loads(values["matrix"]) == plan([], full=True)["matrix"]
        assert values["web"] == "true"

    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    event.write_text(
        json.dumps({"pull_request": {"base": {"sha": "a" * 40}, "head": {"sha": head}}})
    )
    output.unlink()
    with pytest.raises(subprocess.CalledProcessError):
        main()
    assert not output.exists()


def test_contracts_run_the_temp_folder_guard_on_every_push() -> None:
    """`contracts` is the one target every push runs, a push of OKF notes alone
    included, so the guard that reads those notes' commands runs there."""
    recipe = re.sub(r"\\\n[ \t]*", "", "\n".join(_contracts_recipe()))
    guard = "cli/tests/test_temp_folder_guard.py"
    line = next(line for line in recipe.splitlines() if guard in line)
    # A tree whose own Makefile names the guard must have it: a deleted file fails.
    assert line.strip().startswith("! grep -q test_temp_folder_guard.py Makefile || ")
    assert all(
        f"test ! -f {quote}{guard}{quote}" not in line for quote in ("", "'", '"')
    )
    # Run by hand, `contracts` has no gate temp folder: pytest's capture files need one.
    scratch = '"$$HOME/.cache/ge-gate-tmp/contracts"'
    assert f"mkdir -p {scratch} && TMPDIR={scratch} uv run python " in line
    assert f'scripts/lanes/bounded_suite.py" gate --suite-lock {guard}' in line


def test_contracts_run_the_terraform_tests_the_paused_lint_job_ran() -> None:
    """The recipe runs readonly init and test in each tested root, matching
    ci.yml's LiteLLM GCP Terraform step."""
    recipe = "\n".join(_contracts_recipe())
    registry = tomllib.loads((ROOT / "infra/terraform-roots.toml").read_text())
    ci_lint = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"][
        "lint"
    ]
    tf_step = next(
        step["run"]
        for step in ci_lint["steps"]
        if step.get("name") == "Test LiteLLM GCP Terraform"
    )

    assert 'scripts/terraform_roots.py" tested --repo .' in recipe
    assert (
        '$(TF_RUN) -chdir="$$root" init -backend=false -input=false -lockfile=readonly'
        in recipe
    )
    assert '$(TF_RUN) -chdir="$$root" test -no-color' in recipe
    assert (
        "terraform -chdir=infra/litellm/gcp init "
        "-backend=false -input=false -lockfile=readonly" in tf_step
    )
    assert "infra/litellm/gcp" in [root["path"] for root in registry["roots"]]
    assert (ROOT / "infra/litellm/gcp/tests").is_dir()


def test_tested_terraform_roots_lock_at_least_four_h1_hashes() -> None:
    """Every provider in every tested root's lockfile holds at least four h1
    hashes (a count check only; h1 entries carry no platform labels)."""
    roots = terraform_roots.tested(ROOT)
    assert roots
    for root in roots:
        text = (ROOT / root / ".terraform.lock.hcl").read_text()
        providers = list(
            re.finditer(
                r'(?ms)^\s*provider\s+"([^"]+)"\s*\{(.*?)^\s*\}',
                text,
            )
        )
        assert providers, f"{root} has no provider block in .terraform.lock.hcl"
        for match in providers:
            body = match.group(2)
            hashes_block = re.search(r"(?ms)\bhashes\s*=\s*\[(.*?)\]", body)
            assert hashes_block, f"{root} provider {match.group(1)} has no hashes"
            h1 = set(re.findall(r'^\s*"(h1:[^"]+)"\s*,', hashes_block.group(1), re.M))
            assert len(h1) >= 4, (
                f"{root} provider {match.group(1)} has {len(h1)} h1 hashes, "
                "expected >= 4"
            )


def test_contracts_terraform_is_the_mise_pin_unless_ci_overrides_it() -> None:
    """The gate runs mise.lock's Terraform, never PATH's; CI's runner has no mise, so
    its lint job installs the same pin and overrides the variable."""
    makefile = (ROOT / "Makefile").read_text()
    lint = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"][
        "lint"
    ]

    assert (
        'TERRAFORM ?= MISE_TRUSTED_CONFIG_PATHS="$(CURDIR)" mise exec -- terraform'
        in makefile
    )
    assert lint["env"]["TERRAFORM"] == "terraform"


def test_contracts_terraform_survives_a_checkout_path_with_a_space(
    tmp_path: Path,
) -> None:
    """Make pastes $(CURDIR) into the shell, so the trusted path must stay one word."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "mise"
    fake.write_text('#!/bin/sh\necho "trust=$MISE_TRUSTED_CONFIG_PATHS args=$*"\n')
    fake.chmod(0o755)
    checkout = tmp_path / "my checkout"
    checkout.mkdir()
    probe = tmp_path / "probe.mk"
    probe.write_text(f"include {ROOT / 'Makefile'}\nprobe:\n\t$(TERRAFORM) version\n")

    result = subprocess.run(
        ["make", "-s", "-f", str(probe), "-C", str(checkout), "probe"],
        capture_output=True,
        text=True,
        env=os.environ | {"PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"trust={checkout} args=exec -- terraform version"


def _contracts_recipe() -> list[str]:
    """Collect the complete contract recipes from the aggregate's prerequisites."""
    text = (ROOT / "Makefile").read_text()
    targets = text.partition("contracts: ")[2].splitlines()[0].split()
    return [
        line.strip()
        for target in targets
        for line in text.partition(target + ":\n")[2].partition("\n\n")[0].splitlines()
    ]


def test_contracts_run_the_okf_freshness_comparison_the_paused_lint_job_ran() -> None:
    assert (
        "uv run ge-okf freshness okf/ --no-strict --external-root .notes "
        "--base origin/main" in _contracts_recipe()
    )


# Review (pre-push), shown invalid: each case runs in 0.12-0.37 s (pytest --durations,
# twice), as `uv run --no-project` starts from cache and the fake terraform only echoes.
@pytest.mark.parametrize(
    "extra",
    [None, {}, {"pyproject.toml": "[project\n"}],
    ids=["no-registry", "old-script", "unreadable-project"],
)
def test_shared_contracts_run_terraform_in_an_older_pushed_tree(
    tmp_path: Path, extra: dict[str, str] | None
) -> None:
    """The shared hook runs this recipe in older pushed trees: one with no registry is
    skipped, and the rest pass their own script's check and this Makefile's listing."""
    calls = tmp_path / "calls"
    fake = tmp_path / "terraform"
    fake.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\n')
    fake.chmod(0o755)
    tree = tmp_path / "tree"
    registered = extra is not None
    files = {
        # Job x and no gateway root fail this Makefile's check, so a pass shows the
        # tree's own older script, which has `check` but no `tested`, judged it.
        "infra/terraform-roots.toml": '[[roots]]\npath = "infra/app"\njob = "x"\n',
        "infra/app/main.tf": "",
        "infra/app/tests/app.tftest.hcl": "",
        "scripts/terraform_roots.py": "import sys\n"
        "if sys.argv[1] != 'check':\n    sys.exit('no tested command')\n",
    } | (extra or {})
    tree.mkdir()
    for path, text in files.items() if registered else ():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(text)

    result = subprocess.run(
        ["make", "-s", "-f", str(ROOT / "Makefile"), "-C", str(tree)]
        + ["contracts-terraform", f"TERRAFORM={fake}"],
        capture_output=True,
        text=True,
        env=os.environ | {"PLUGIN_UNIX_SOCKET_DIR": str(tmp_path / "sockets")},
    )

    assert result.returncode == 0, result.stderr
    ran = calls.read_text().splitlines() if calls.exists() else []
    tested = ["init -backend=false -input=false -lockfile=readonly", "test -no-color"]
    assert ran == [f"-chdir=infra/app {step}" for step in tested if registered]


TERRAFORM_STEPS = [
    ["init", "-backend=false", "-input=false", "-lockfile=readonly"],
    ["test", "-no-color"],
]


def _run_contracts_terraform(
    tmp_path: Path,
    roots: list[str],
    fails: str = "",
    tests: bool = True,
    main_tf: str = "",
) -> tuple[int, list[list[str]]]:
    """Run contracts-terraform with this repo's scripts on a gateway root and *roots*,
    each with *main_tf* as its main.tf and a test file if *tests*; list fake calls."""
    calls = tmp_path / "calls"
    fake = tmp_path / "terraform"
    fake.write_text(
        f'#!/bin/sh\nprintf \'%s\\037\' "$@" >> "{calls}"\necho >> "{calls}"\n'
        f"test -z '{fails}' || case \"$*\" in *'{fails}'*) exit 1;; esac\n"
    )
    fake.chmod(0o755)
    tree = tmp_path / "tree"
    (tree / "infra/litellm/gcp").mkdir(parents=True)
    (tree / "infra/litellm/gcp/main.tf").write_text("")
    (tree / "infra/terraform-roots.toml").write_text(
        '[[roots]]\npath = "infra/litellm/gcp"\njob = "gateway"\n\n'
        + "".join(
            f'[[roots]]\npath = "{root}"\njob = "terraform"\n\n' for root in roots
        )
    )
    for root in roots:
        (tree / root / "tests").mkdir(parents=True, exist_ok=True)
        (tree / root / "main.tf").write_text(main_tf)
        if tests:
            (tree / root / "tests/main.tftest.hcl").write_text("")
    (tree / "scripts").mkdir()
    for script in ("terraform_roots.py", "deploy_decide.py"):
        shutil.copy(ROOT / "scripts" / script, tree / "scripts")

    result = subprocess.run(
        ["make", "-s", "-f", str(ROOT / "Makefile"), "-C", str(tree)]
        + ["contracts-terraform", f"TERRAFORM={fake}"],
        capture_output=True,
        text=True,
        env=os.environ | {"PLUGIN_UNIX_SOCKET_DIR": str(tmp_path / "sockets")},
    )
    lines = calls.read_text().splitlines() if calls.exists() else []
    return result.returncode, [line.split("\x1f")[:-1] for line in lines]


def test_contracts_terraform_keeps_a_root_path_with_a_space_whole(
    tmp_path: Path,
) -> None:
    """`tested` prints one root per line, so a registered path with a space reaches
    Terraform as one -chdir argument instead of two."""
    assert _run_contracts_terraform(tmp_path, ["infra/control plane"]) == (
        0,
        [["-chdir=infra/control plane", *step] for step in TERRAFORM_STEPS],
    )


@pytest.mark.parametrize("step", TERRAFORM_STEPS, ids=["init", "test"])
def test_a_failed_terraform_step_fails_the_contract_before_a_later_root(
    tmp_path: Path, step: list[str]
) -> None:
    """A failed init or test in the first root exits red and starts no later root, so a
    root that passes after it cannot turn the contract green."""
    code, ran = _run_contracts_terraform(
        tmp_path, ["infra/a", "infra/b"], fails=f"infra/a {' '.join(step)}"
    )

    assert code != 0
    assert ran[-1] == ["-chdir=infra/a", *step]
    assert not any("-chdir=infra/b" in call for call in ran)


def test_a_registry_with_no_tested_root_fails_the_contract_without_terraform(
    tmp_path: Path,
) -> None:
    """A registry whose roots' tests/ folders hold no test file fails the target, so the
    contract cannot pass by running Terraform on no root at all."""
    assert _run_contracts_terraform(tmp_path, ["infra/app"], tests=False) == (2, [])


@pytest.mark.parametrize(
    ("read", "passes"),
    [('file("${path.module}/a.txt")', True), ("file(var.x)", False)],
    ids=["literal", "variable"],
)
def test_contracts_terraform_refuses_a_read_the_selection_cannot_follow(
    tmp_path: Path, read: str, passes: bool
) -> None:
    """The tree's own `check` runs before any Terraform, so a read the pre-push
    selection cannot follow fails the push instead of Deploy after the merge."""
    main_tf = f"locals {{\n  x = {read}\n}}\n"
    tested = [["-chdir=infra/app", *step] for step in TERRAFORM_STEPS]
    assert _run_contracts_terraform(tmp_path, ["infra/app"], main_tf=main_tf) == (
        (0, tested) if passes else (2, [])
    )
