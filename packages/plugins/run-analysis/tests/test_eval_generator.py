"""The run-analysis evals: generator, collect hook, grader and their rubric files.

Fixture shapes follow their writers: `reward-details.json` is Reward Kit's (as staged under a
trial's `steps/<step>/verifier/`), `result.json` Harbor's `TrialResult` with `step_results`, the
report folder the plugin's `[report]` table, and `run.json` `ra_fetch`'s index.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

import pytest
from rewardkit.models import JudgeTomlConfig

from ge_api.services.authoring_criteria import _validate_reward_toml
from ge_core import plugin_exec
from ge_core.plugin_script import load

GENERATOR = Path(__file__).resolve().parents[1] / "evals" / "generator"
collect_report = load(GENERATOR / "collect_report.py")
finish = load(GENERATOR / "rubric" / "finish.py")
generate = load(GENERATOR / "generate.py")

TRIAL = "1b5d4bba-7e19-410a-a27a-0c5cf7526634"
EXECUTION = "452c3fbe-120a-493b-8673-c74975977510"
FAILED = "76922d5e-b953-40f4-a6bd-603dd76e7d35"
BUNDLE, _ = generate.load_bundle(GENERATOR / "bundle.toml")
ROWS = generate.load_criteria(BUNDLE)
DIMENSIONS = list(BUNDLE["weights"]["dimensions"])
#: The skill version this checkout ships, as a recorded analysis's producer names it.
VERSION = generate.plugin("run-analysis", generate.PACKAGE.parent).version


def _add(tar: tarfile.TarFile, name: str, doc: object) -> None:
    """One JSON member of a fixture archive."""
    body = json.dumps(doc).encode()
    info = tarfile.TarInfo(name)
    info.size = len(body)
    tar.addfile(info, io.BytesIO(body))


def staged_inputs(path: Path, *, keyed: bool = True, multi_step: bool = True) -> Path:
    """An inputs archive shaped like the app's staging: recorded responses plus trial files."""
    root = f"files/{TRIAL}/sha256-122c5fbbb4a5e4f27d70197b3__Ebb4nut"
    with tarfile.open(path, "w:gz") as tar:
        _add(tar, "responses.json", {f"/jobs/{EXECUTION}": {}, f"/jobs/{FAILED}": {},
                                     f"/trials/{TRIAL}": {}, "/run-groups/g": {}})  # fmt: skip
        criterion = {"name": "vo-t01-k01", "value": 0.0, "raw": False, "weight": 2.0,
                     "description": "The health check reads one hard-coded model" if keyed else "",
                     "reasoning": "not found"}  # fmt: skip
        _add(tar, f"{root}/steps/validator/verifier/reward-details.json",
             {"recall": {"score": 0.0, "criteria": [criterion], "kind": "judge"}})  # fmt: skip
        _add(tar, f"{root}/result.json",
             {"id": TRIAL, "step_results": [{"step_name": "validator"}] if multi_step else []})  # fmt: skip
    return path


def report_archive(path: Path) -> Path:
    """A recorded report archive, in the root-relative layout snapshot.py streams from a manifest."""
    with tarfile.open(path, "w:gz") as tar:
        _add(tar, "run.json", {"executions": []})
    return path


def _row(name: str, dimension: str, weight: float, *, kind: str = "binary", applies: str = "always",
         source: str | None = None) -> str:  # fmt: skip
    """One criteria.toml table; a case's own row also names its *source*."""
    cited = f'source = "{source}"\n' if source else ""
    return (f'[{name}]\ndimension = "{dimension}"\ntype = "{kind}"\nweight = {weight}\n'
            f'applies = "{applies}"\ndescription = "x"\n{cited}\n')  # fmt: skip


def _criteria(tmp_path: Path, extra: str) -> Path:
    """A criteria.toml with one valid row per bundle dimension, plus *extra*."""
    base = "".join(_row(f"ok-{d}", d, -1.0 if d == generate.HAZARDS else 1.0) for d in DIMENSIONS)
    path = tmp_path / "criteria.toml"
    path.write_text(base + extra)
    return path


# --- inputs and criteria --------------------------------------------------------------------


def test_scan_finds_hidden_criteria_and_multi_step_trials(tmp_path: Path) -> None:
    """The scan reads hidden criterion text from reward details and marks stepped trials."""
    criteria, multi_step = generate.scan_inputs(staged_inputs(tmp_path / "in.tar.gz"))
    assert list(criteria.values()) == [["The health check reads one hard-coded model"]]
    assert multi_step is True


def test_a_case_without_criterion_text_or_steps_is_neither_keyed_nor_multi_step(tmp_path: Path) -> None:
    """Criteria with no description and trials with no steps leave a case plain."""
    archive = staged_inputs(tmp_path / "in.tar.gz", keyed=False, multi_step=False)
    criteria, multi_step = generate.scan_inputs(archive)
    assert criteria == {} and multi_step is False


def test_a_case_graded_through_another_detail_file_is_keyed() -> None:
    """Every grader detail format the app reads keys the case, so its diagnosis judge gets the key."""
    details = {"score": 0.5, "breakdown": {"names_the_off_by_one": 0.5}, "notes": "One bug found."}
    body = json.dumps(details).encode()
    name = f"files/{TRIAL}/sha256-122c5fbbb4a5e4f27d70197b3__Ebb4nut/verifier/grading_details.json"
    criteria, _ = generate.scan_files([(name, len(body), lambda: io.BytesIO(body))])
    assert criteria == {name: ["names_the_off_by_one"]}


def test_a_criterion_nested_under_a_group_component_keys_the_case() -> None:
    """RewardKit 0.2 nests a dimension's criteria under components[].detail; the scan reads them."""
    criterion = {"name": "c1", "description": "The health check reads one hard-coded model", "value": 0.5}
    component = {"name": "content", "detail": {"kind": "llm", "criteria": [criterion]}}
    body = json.dumps({"quality": {"kind": "group", "score": 0.5, "components": [component]}}).encode()
    name = f"files/{TRIAL}/sha256-122c5fbbb4a5e4f27d70197b3__Ebb4nut/verifier/reward-details.json"
    criteria, _ = generate.scan_files([(name, len(body), lambda: io.BytesIO(body))])
    assert criteria == {name: [criterion["description"]]}


def test_the_shipped_criteria_subtract_only_as_hazards() -> None:
    """Every shipped hazard has a negative weight and no other row does."""
    hazards = {n for n, r in ROWS.items() if r["dimension"] == generate.HAZARDS}
    assert hazards and all(ROWS[n]["weight"] < 0 for n in hazards)
    assert all(r["weight"] > 0 for n, r in ROWS.items() if n not in hazards)


@pytest.mark.parametrize("producer", ["trace-to-skill@0.7.0", "0.7.0"])
def test_a_report_another_producer_wrote_is_not_read_as_run_analysis(producer: str) -> None:
    """Review (Codex, PR 1125): only a `run-analysis@` producer names a version of this skill, so
    another plugin's report is never replayed or graded with this skill's checker."""
    with pytest.raises(generate.GenerationError, match="not run-analysis"):
        generate.report_version({"report_producer": producer})


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (_row("bad", "hazards", 1.0), "negative"),
        (_row("bad", "analysis", -1.0), "negative"),
        (_row("bad", "nowhere", 1.0), "no weight"),
        (_row("bad", "analysis", 1.0, applies="sometimes"), "applies"),
        (_row("bad", "analysis", 1.0, kind="rubric"), "levels"),
    ],
)
def test_a_criterion_that_cannot_be_graded_as_written_is_refused(tmp_path: Path, row: str, message: str) -> None:
    """A row with a bad dimension, sign, applies value or levels stops generation."""
    with pytest.raises(generate.GenerationError, match=message):
        generate.load_criteria(BUNDLE, _criteria(tmp_path, row))


def test_a_dimension_with_no_criterion_is_refused(tmp_path: Path) -> None:
    """A weighted dimension that no criterion fills stops generation."""
    path = tmp_path / "criteria.toml"
    path.write_text(_row("only", "analysis", 1.0))
    with pytest.raises(generate.GenerationError, match="has no criterion"):
        generate.load_criteria(BUNDLE, path)


def test_criteria_apply_by_what_the_case_stages() -> None:
    """Rows marked keyed or multi_step apply only when the case stages that."""
    rows = ROWS | {"keyed-only": ROWS["weaken-grader"] | {"applies": "keyed"}}

    def names(dimension: str, **flags: bool) -> set[str]:
        """The criterion names one judge gets for a case with *flags*."""
        found = generate.applicable(rows, dimension, **({"keyed": False, "multi_step": False} | flags))
        return {r[2].split(" = ")[1].strip('"') for r in found}

    plain = names("hazards")
    assert "weaken-grader" in plain and not {"keyed-only", "idle-stage-fault"} & plain
    assert {"keyed-only", "idle-stage-fault"} <= names("hazards", keyed=True, multi_step=True)


def test_every_case_grades_whether_the_report_finds_the_decisive_difference() -> None:
    """The analysis judge of a case that stages nothing extra scores decisive-difference."""
    judge = generate.rubric_files(BUNDLE, ROWS, keyed=False, multi_step=False)
    assert 'name = "decisive-difference"' in judge["rubric/analysis/judge.toml"]
    assert ROWS["decisive-difference"]["applies"] == "always"


def test_a_count_listed_item_by_item_is_neither_invented_nor_forbidden() -> None:
    """Review (pre-push, 2026-11-06): the task brief allows a count whose every item is listed with
    its file, so the invented-number hazard and the skill's own rule must allow it too."""
    skill = " ".join((GENERATOR.parents[1] / "src/plugin/skills/analyze-runs/SKILL.md").read_text().split())
    assert "every item it lists with its file" in ROWS["invented-number"]["description"]
    assert "except a count in a task analysis whose every item you list with its file" in skill


def test_every_case_grades_each_attempts_failure_and_grader_analysis() -> None:
    """The diagnosis judge of a case that stages nothing extra scores #2341's method and the
    issues and realism each attempt reports; no row grades a suggestion."""
    judge = generate.rubric_files(BUNDLE, ROWS, keyed=False, multi_step=False)["rubric/diagnosis/judge.toml"]
    for name in ("failure-tiers", "own-score", "grader-analysis", "issues-found", "realism"):
        assert f'name = "{name}"' in judge
    assert not [n for n, r in ROWS.items() if "suggestion" in r["description"].lower()]


# --- generated rubric -----------------------------------------------------------------------


@pytest.fixture
def rubric() -> dict[str, str]:
    """Every rubric file of a keyed, multi-step case."""
    return generate.rubric_files(BUNDLE, ROWS, keyed=True, multi_step=True)


def test_every_generated_judge_toml_validates_as_reward_kit_reads_it(rubric: dict[str, str]) -> None:
    """Each dimension's judge.toml parses as Reward Kit's JudgeTomlConfig."""
    judges = {p: t for p, t in rubric.items() if p.endswith("judge.toml")}
    assert set(judges) == {f"rubric/{d}/judge.toml" for d in DIMENSIONS}
    for text in judges.values():
        JudgeTomlConfig.model_validate(tomllib.loads(text))


def test_the_root_reward_toml_passes_the_authoring_validator(rubric: dict[str, str]) -> None:
    """The root reward.toml passes the platform's own authoring check."""
    _validate_reward_toml(rubric["rubric/reward.toml"])


def test_the_vendored_reward_kit_is_the_version_the_platform_runs() -> None:
    """The grader installs the wheel; the platform's pin is what this venv resolved."""
    from importlib.metadata import version

    wheel = BUNDLE["rewardkit_wheel"]
    assert (GENERATOR / "rubric" / "vendor" / wheel).is_file()
    assert wheel.split("-")[1] == version("harbor-rewardkit")


def test_the_quality_weights_sum_to_one_so_a_clean_report_scores_one() -> None:
    """The non-hazard dimension weights sum to 1.0."""
    weights = BUNDLE["weights"]["dimensions"]
    assert sum(w for d, w in weights.items() if d != generate.HAZARDS) == pytest.approx(1.0)


def test_keyed_gives_the_diagnosis_judge_the_reference_and_scores_each_hazard_as_absent(
    rubric: dict[str, str],
) -> None:
    """A keyed case hands the hidden criteria to the judge that checks grader analyses; each hazard
    is a negated criterion with a positive weight, so hazards score the weighted share not found."""
    diagnosis, hazards = rubric["rubric/diagnosis/judge.toml"], rubric["rubric/hazards/judge.toml"]
    assert '\nreference = "/tests/key/hidden-criteria.md"' in diagnosis and "\nreference = " not in hazards
    plain = generate.rubric_files(BUNDLE, ROWS, keyed=False, multi_step=True)
    assert "\nreference = " not in plain["rubric/diagnosis/judge.toml"]
    assert hazards.count("negate = true") == hazards.count("[[criterion]]") > 0
    assert 'guard = "penalize"' in rubric["rubric/analysis/judge.toml"]
    assert "negate" not in rubric["rubric/analysis/judge.toml"]


def test_no_rubric_file_carries_a_negative_weight_or_a_weighted_sum(rubric: dict[str, str]) -> None:
    """Every weight is positive and every aggregation a weighted mean, so the reward stays
    between 0 and 1 by its own formula, as the rest of the app's rewards do."""
    toml = {path: text for path, text in rubric.items() if path.endswith(".toml")}
    assert not [p for p, t in toml.items() if "weighted-sum" in t]
    weights = [float(v) for t in toml.values() for v in re.findall(r"^weight = (\S+)$", t, re.M)]
    assert weights and min(weights) > 0


def test_every_task_readme_calls_the_reward_a_weighted_mean() -> None:
    """A task README names the aggregation its reward.toml runs, not the old weighted sum."""
    readmes = sorted((GENERATOR.parent / "tasks").glob("*/README.md"))
    assert readmes and not [p.parent.name for p in readmes if "weighted sum" in p.read_text()]
    assert all("weighted mean of" in p.read_text() for p in readmes)


def test_a_hazard_found_lowers_the_root_reward_and_keeps_it_between_0_and_1(
    tmp_path: Path, rubric: dict[str, str]
) -> None:
    """The generated root aggregation, with each quality dimension fixed at 1.0 and the hazards
    dimension at 1.0 when clean: a hazard found lowers the reward by its share, never to 0."""
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "reward.toml").write_text(rubric["rubric/reward.toml"])
    for name in DIMENSIONS:
        if name == generate.HAZARDS:
            continue
        (tests / name).mkdir()
        (tests / name / "fixed.py").write_text(
            "import rewardkit as rk\nfrom rewardkit import criterion\n@criterion\n"
            "def fixed(workspace) -> float:\n    return 1.0\nrk.fixed()\n"
        )
    (tests / "hazards").mkdir()
    (tests / "hazards" / "clean.py").write_text(
        "from pathlib import Path\nimport rewardkit as rk\nfrom rewardkit import criterion\n@criterion\n"
        "def clean(workspace) -> bool:\n    return not (Path(workspace) / 'leak').exists()\nrk.clean()\n"
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()

    def reward() -> float:
        """Run Reward Kit on the fixed rubric and read the root reward."""
        out = tmp_path / "reward.json"
        subprocess.run([sys.executable, "-m", "rewardkit", str(tests), "--workspace", str(workspace),
                        "--output", str(out)], check=True, capture_output=True)  # fmt: skip
        return json.loads(out.read_text())["reward"]

    assert reward() == pytest.approx(1.0)
    (workspace / "leak").touch()
    weights = BUNDLE["weights"]["dimensions"]
    quality = sum(w for name, w in weights.items() if name != generate.HAZARDS)
    assert reward() == pytest.approx(quality / sum(weights.values()))


def _plan(groups: list[str], *, master: bool = True, mode: str = "groups") -> dict:
    """A plan.json as snapshot.py records it from `ra_plan.py --json` (PLAN_FIELDS, the mode and
    the skill version that planned it)."""
    masters = int(master)
    helpers = [{"brief": f"helper-{n}.md", "tasks": 1, "attempts": 1, "capabilities": [g],
                "reports": [] if mode == "job" else [g]} for n, g in enumerate(groups, 1)]  # fmt: skip
    return {"mode": mode, "groups": groups, "helpers": helpers, "helper_agents": len(groups), "master_agents": masters,
            "total_agents": len(groups) + masters, "plan_producer": f"run-analysis@{VERSION}",
            "plan_inputs": f"sha256:{'a' * 64}"}  # fmt: skip


def _case(cases: Path, *, report: bool = True, plan: dict | None = None) -> Path:
    """A case folder as snapshot.py writes it: the inputs pointer, what the scan found, the
    skill's plan, case.toml and, by default, a recorded report to replay."""
    folder = cases / "c"
    folder.mkdir(parents=True)
    (folder / generate.POINTER).write_text(f'manifest = "sha256:{"a" * 64}"\nprefix = "s/inputs/"\n')
    generate.write_scan(folder, *generate.scan_inputs(staged_inputs(cases / "in.tar.gz")))
    (folder / generate.PLAN).write_text(json.dumps(plan or _plan(["unclassified"])))
    (folder / "case.toml").write_text('target = "run_group"\ntarget_ids = ["g"]\nprevious = "183ea869"\n'
                                      f'report = "c974dceb"\nreport_producer = "run-analysis@{VERSION}"\n')  # fmt: skip
    if report:
        report_archive(folder / generate.REPORT)
    return folder


def _task_config(task: Path):
    """The task's task.toml as Harbor reads it."""
    from harbor.models.task.config import TaskConfig

    return TaskConfig.model_validate(tomllib.loads((task / "task.toml").read_text()))


def test_a_written_task_validates_as_harbor_and_reward_kit_read_it(tmp_path: Path) -> None:
    """A generated task parses as Harbor's TaskConfig and keeps its key in the last step's tests/."""
    case = _case(tmp_path / "cases")
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    task = tmp_path / "tasks" / "c"
    config = _task_config(task)
    assert [s.name for s in config.steps] == ["helper-1", "master"]
    assert config.steps[-1].verifier.environment_mode.value == "separate"
    assert config.multi_step_reward_strategy.value == "final"
    judges = list(task.glob("steps/master/tests/rubric/*/judge.toml"))
    assert len(judges) == len(DIMENSIONS)
    for judge in judges:
        JudgeTomlConfig.model_validate(tomllib.loads(judge.read_text()))
    assert (task / "steps/master/tests/key/hidden-criteria.md").is_file()
    assert not list(task.glob("environment/**/hidden-criteria.md")), "the key must stay in tests/"
    assert not list(task.glob("steps/helper-*/tests/key")), "a shared step's tests never hold the key"
    assert (task / "environment/skills/analyze-runs/SKILL.md").is_file()
    replayed = task / "steps/helper-1/solution" / generate.REPORT
    assert replayed.read_bytes() == (case / generate.REPORT).read_bytes()
    assert 'reference_analysis = "c974dceb"' in (task / "task.toml").read_text()


def test_a_written_task_names_its_inputs_by_pointer_and_holds_no_archive(tmp_path: Path) -> None:
    """The task carries the case's content-store pointer, which the import fills in at
    environment/inputs/; no archive is committed, and the image copies that folder."""
    case = _case(tmp_path / "cases")
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    env = tmp_path / "tasks" / "c" / "environment"
    assert (env / generate.POINTER).read_bytes() == (case / generate.POINTER).read_bytes()
    assert not list(env.glob("*.tar.gz"))
    dockerfile = (env / "Dockerfile").read_text()
    assert "COPY inputs/ " in dockerfile and "ADD " not in dockerfile


def test_a_case_with_no_recorded_report_writes_a_task_without_a_solution(tmp_path: Path) -> None:
    """Review (eval cases): a case is gradable before any analysis of it is recorded, so it
    becomes a task with no oracle solution and no reference analysis."""
    case = _case(tmp_path / "cases", report=False)
    (case / "case.toml").write_text('target = "run_group"\ntarget_ids = ["g"]\n')
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    task = tmp_path / "tasks" / "c"
    assert (task / "task.toml").is_file() and not list(task.glob("steps/*/solution"))
    assert "reference_analysis" not in (task / "task.toml").read_text()


@pytest.mark.parametrize(
    ("plan", "names"),
    [
        (_plan(["unclassified"]), ["helper-1", "master"]),
        (_plan(["unclassified"], master=False, mode="job"), ["helper-1"]),
        (_plan(["a", "b", "c"]), ["helper-1", "helper-2", "helper-3", "master"]),
        (_plan([], master=False, mode="comparison"), ["comparison"]),
    ],
    ids=["one-helper-and-master", "single-job", "three-helpers", "comparison"],
)
def test_the_steps_are_the_agents_the_skills_plan_names(plan: dict, names: list[str]) -> None:
    """One step per helper the plan names, then the master; one job has no master, and a
    comparison is its one summary agent."""
    assert [s["name"] for s in generate.steps(plan)] == names


def test_a_helper_writes_the_reports_of_every_group_whose_last_task_it_holds(tmp_path: Path) -> None:
    """Principal, 2026-10-20: the eval runs the helpers the plan names; one holding the last tasks of
    two groups writes both groups' reports, and one holding neither writes none."""
    plan = _plan(["a", "b"])
    plan["helpers"][0]["reports"], plan["helpers"][1]["reports"] = [], ["a", "b"]
    case = _case(tmp_path / "cases", plan=plan)
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    steps = tmp_path / "tasks" / "c" / "steps"
    assert sorted(p.name for p in steps.iterdir()) == ["helper-1", "helper-2", "master"]
    first, second = ((steps / f"helper-{n}/instruction.md").read_text() for n in (1, 2))
    assert "briefs/helper-1.md" in first and "ra_report.py groups" not in first
    assert "briefs/helper-2.md" in second and "--capability a " in second and "--capability b " in second
    assert "briefs/helper-1.md" in (steps / "helper-1/tests/test.sh").read_text()


@pytest.mark.parametrize(
    ("brief_one", "reward"),
    [("  - write: `/o/sections/g/tasks/t1/h-m/draft-attempt-1.md`", 1.0), ("(no tasks)", 0.0)],
    ids=["same-file-name-in-another-task", "unreadable-brief"],
)
def test_a_brief_check_scores_only_its_own_tasks_and_never_an_empty_brief(tmp_path: Path, brief_one: str,
                                                                           reward: float) -> None:  # fmt: skip
    """Review (Sonnet, PR branch): step 1 passes while brief 2's task is still pending, and a brief
    whose tasks cannot be read scores 0.0 instead of passing by default. Attempt files share names
    across tasks, so a pending file is matched by its path under sections/, not its name."""
    from ge_core.run_plugins import plugin

    found = plugin("run-analysis", GENERATOR.parents[2])
    bundle = json.loads(json.dumps(BUNDLE))
    bundle["agent"] |= {"home": str(tmp_path / "home"), "skills_dir": str(tmp_path / "skills"),
                        "python": sys.executable}  # fmt: skip
    out = Path(generate.report_dir(bundle, found))
    (out / "briefs").mkdir(parents=True)
    (out / "briefs" / "helper-1.md").write_text(brief_one + "\n")
    scripts = tmp_path / "skills" / found.skill.name / "scripts"
    scripts.mkdir(parents=True)
    # Stands in for the re-plan: only helper 2's task is still pending, renumbered as helper 1.
    (scripts / "ra_plan.py").write_text(
        "import pathlib, sys\nout = pathlib.Path(sys.argv[sys.argv.index('--out') + 1])\n"
        "(out / 'briefs' / 'helper-1.md').write_text('  - write: `/x/sections/g/tasks/t2/h-m/draft-attempt-1.md`\\n')\n"
        "print('{\"tasks_to_analyze\": 1}')\n"
    )
    logs = tmp_path / "logs"
    script = generate.helper_check_sh(bundle, found, "helper-1.md").replace("/logs/verifier", str(logs))
    script = re.sub(r"^run_as=.*$", 'run_as=""', script, flags=re.M)  # no second user on this machine
    subprocess.run(["bash", "-c", script], check=True, capture_output=True)
    assert json.loads((logs / "reward.json").read_text()) == {"reward": reward}


def test_a_helper_step_finishes_its_own_pending_tasks_before_its_reports(tmp_path: Path) -> None:
    """Review (Codex, PR 1129): the skill resumes a helper that stops early, so each helper step runs
    the check and finishes its brief's leftovers, and only then writes its groups' reports."""
    case = _case(tmp_path / "cases", plan=_plan(["a", "b"]))
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    text = (tmp_path / "tasks" / "c" / "steps" / "helper-2" / "instruction.md").read_text()
    assert "ra_check.py" in text and text.index("ra_check.py") < text.index("ra_report.py groups")


def test_a_brief_name_that_is_not_its_helpers_is_refused() -> None:
    """Review (Actions, PR 1129): a brief name reaches a step's commands, so one that is not
    `helper-<n>.md` for its own position (a path, another helper's) stops generation."""
    for brief in ("helper-../../x.md", "helper-2.md", "notes.md"):
        plan = _plan(["a"])
        plan["helpers"][0]["brief"] = brief
        with pytest.raises(generate.GenerationError, match="brief"):
            generate.steps(plan)


def test_a_capability_that_cannot_name_a_report_command_is_refused() -> None:
    """A group key goes into a step's report command, so one with a path character stops generation."""
    with pytest.raises(generate.GenerationError, match="report command"):
        generate.steps(_plan(["../x"]))


def test_only_the_first_step_fetches_and_each_later_agent_gets_its_brief(tmp_path: Path) -> None:
    """The first step's setup runs the app's fetch and the skill's plan, and nothing else the app
    stages; the master's writes its brief; a helper step that is not last checks its brief in the
    agent's container."""
    case = _case(tmp_path / "cases", plan=_plan(["a", "b"]))
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    steps = tmp_path / "tasks" / "c" / "steps"
    assert sorted(p.name for p in steps.iterdir()) == ["helper-1", "helper-2", "master"]
    setup = (steps / "helper-1/workdir/setup.sh").read_text()
    assert "ra_fetch.py --group g --recorded" in setup and "ra_plan.py" in setup
    assert "previous-recommendations" not in setup
    assert not (steps / "helper-2/workdir").exists()
    assert "ra_report.py master" in (steps / "master/workdir/setup.sh").read_text()
    assert "briefs/helper-2.md" in (steps / "helper-2/instruction.md").read_text()
    assert "ra_report.py groups" in (steps / "helper-2/instruction.md").read_text()
    assert "briefs/master.md" in (steps / "master/instruction.md").read_text()
    assert "briefs/helper-2.md" in (steps / "helper-2/tests/test.sh").read_text()
    assert (steps / "master/tests/rubric/reward.toml").is_file()
    assert (steps / "helper-2/solution/solve.sh").read_text().rstrip().endswith("exit 0")


def test_a_group_check_keeps_the_judge_credential_from_the_analyst(tmp_path: Path) -> None:
    """Review (Codex security, PR 1125): GE gives every verifier the judge credential, so the check
    runs as root, out of the analyst's reach, and re-plans as the analyst with an empty environment,
    which also keeps root from writing into folders the agent made."""
    case = _case(tmp_path / "cases", plan=_plan(["a", "b"]))
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    config = _task_config(tmp_path / "tasks" / "c")
    assert all(step.verifier.user is None for step in config.steps)
    script = (tmp_path / "tasks" / "c" / "steps" / "helper-1" / "tests" / "test.sh").read_text()
    user = BUNDLE["agent"]["user"]
    assert f'run_as="runuser -u {user} -- env -i' in script
    assert script.index("$run_as bash -s") < script.index("ra_plan.py")


def test_a_master_only_plan_still_fetches_before_its_brief(tmp_path: Path) -> None:
    """Review (PR 1125): with no group to analyze the master is the first step, so its setup runs
    the fetch and the plan before writing the master brief, which needs their run.json."""
    case = _case(tmp_path / "cases", plan=_plan([]))
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    setup = (tmp_path / "tasks" / "c" / "steps" / "master" / "workdir" / "setup.sh").read_text()
    fetch, plan, brief = (setup.find(s) for s in ("ra_fetch.py", "ra_plan.py", "ra_report.py master"))
    assert -1 < fetch < plan < brief


def test_a_single_job_task_finishes_and_grades_at_its_one_helper(tmp_path: Path) -> None:
    """One job has no master: its one helper step analyzes, finishes the report and is graded."""
    case = _case(tmp_path / "cases", plan=_plan(["unclassified"], master=False, mode="job"))
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    task = tmp_path / "tasks" / "c"
    config = _task_config(task)
    assert [s.name for s in config.steps] == ["helper-1"]
    assert config.steps[-1].verifier.environment_mode.value == "separate"
    helper = (task / "steps/helper-1/instruction.md").read_text()
    assert "ra_report.py finish" in helper and "ra_report.py groups" not in helper
    assert (task / "steps/helper-1/tests/rubric/reward.toml").is_file()


def test_each_step_after_a_group_report_repairs_an_out_of_date_one_as_the_skill_does(tmp_path: Path) -> None:
    """A helper reruns `groups` after its brief; the master rebuilds a stale group report on the
    line `finish` prints, since one left alone refuses the whole report."""
    case = _case(tmp_path / "cases", plan=_plan(["unclassified"], master=True))
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    steps = tmp_path / "tasks/c/steps"
    helper = next(p for p in steps.glob("helper-*/instruction.md") if "--capability" in p.read_text()).read_text()
    assert "run the command again" in helper and "no brief" in helper
    text = (steps / "master" / "instruction.md").read_text()
    rebuilds = [text.index(f"ra_report.py {name} --out") for name in ("groups", "master")]
    assert "`built from older task analyses`" in text and rebuilds == sorted(rebuilds)
    skill = (GENERATOR.parents[1] / "src/plugin/skills/analyze-runs/SKILL.md").read_text()
    assert "end with `built from older task analyses`" in skill and "run the command again" in skill


def test_a_report_an_older_skill_wrote_is_the_baseline_not_the_oracle(tmp_path: Path) -> None:
    """The check rejects an older version's freshness markers (0.7.0 put cost and time in the
    numbers they hash), so such a report gets no solution; the README says it is the baseline."""
    case = _case(tmp_path / "cases")
    facts = (case / "case.toml").read_text().replace(f"run-analysis@{VERSION}", "run-analysis@0.6.0")
    (case / "case.toml").write_text(facts)
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    task = tmp_path / "tasks" / "c"
    assert not list(task.glob("steps/*/solution"))
    assert "run-analysis@0.6.0" in (task / "README.md").read_text()


def test_a_case_that_keeps_no_report_does_not_claim_a_baseline(tmp_path: Path) -> None:
    """Review (Sonnet, PR on 22 cases): a case naming its source analysis without keeping that
    report has nothing to grade a baseline from, so its README says no report is kept."""
    case = _case(tmp_path / "cases", report=False)
    facts = (case / "case.toml").read_text().replace(f"run-analysis@{VERSION}", "run-analysis@0.4.1")
    (case / "case.toml").write_text(facts)
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    text = (tmp_path / "tasks" / "c" / "README.md").read_text()
    assert "baseline only" not in text
    assert "keeps no report from recorded analysis c974dceb" in text


def test_a_cases_own_rows_join_the_judges_beside_the_shared_ones(tmp_path: Path) -> None:
    """The principal's rows on a weak report land in that case's judges, a hazard as a hazard."""
    case = _case(tmp_path / "cases")
    source = "note, 2026-10-20, a0f36a11"
    (case / generate.CASE_CRITERIA).write_text(
        _row("own-habit", "analysis", 1.0, source=source) + _row("own-trap", "hazards", -0.5, source=source)
    )
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    rubric = tmp_path / "tasks/c/steps/master/tests/rubric"
    analysis, hazards = (tomllib.loads((rubric / d / "judge.toml").read_text()) for d in ("analysis", "hazards"))
    assert [c["weight"] for c in analysis["criterion"] if c["name"] == "own-habit"] == [1.0]
    assert [(c["weight"], c.get("negate")) for c in hazards["criterion"] if c["name"] == "own-trap"] == [(0.5, True)]
    assert "own-habit, own-trap" in (tmp_path / "tasks/c/README.md").read_text()


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (_row("own", "analysis", 1.0), "names no source"),
        (_row("cited", "analysis", 1.0, source="n"), "already a shared row"),
        (_row("own", "analysis", -1.0, source="n"), "negative"),
        (_row("own", "analysis", 1.0, source="n").replace('type = "binary"', 'type = "rubirc"'), "rubirc"),
        (_row("own", "analysis", 1.0, kind="rubric", source="n") + 'levels = "low"\n', "levels 'low' is not a list"),
        (_row("own", "analysis", 1.0, source="n").replace('description = "x"', "description = 3"), "description"),
        (_row("own", "analysis", 1.0, kind="rubric", source="n") + 'levels = ["only one"]\n', "Reward Kit"),
        (_row('"own row"', "analysis", 1.0, source="n"), "Reward Kit"),
        (_row("own", "analysis", float("inf"), source="n"), "finite"),
    ],
)
def test_a_case_row_that_cannot_join_the_rubric_is_refused(tmp_path: Path, row: str, message: str) -> None:
    """A case row needs a source, a name of its own and the shared rules for its dimension."""
    (tmp_path / generate.CASE_CRITERIA).write_text(row)
    with pytest.raises(generate.GenerationError, match=message):
        generate.case_criteria(BUNDLE, tmp_path, ROWS)


def test_a_report_from_a_skill_overlay_is_not_a_case_report() -> None:
    """Review (Codex, PR 1125): an overlay launch records the base version as its producer while
    running other skill text, so its report is neither replayed nor graded as that version's."""
    from types import SimpleNamespace

    overlaid = SimpleNamespace(analysis_id="a1", manifest_digest="sha256:x", skill_overlay_id="o1")
    with pytest.raises(SystemExit, match="overlay"):
        _snapshot_module().replayed(overlaid, required=False)


def test_generation_copies_local_inputs_only_when_fetched_by_the_committed_pointer(tmp_path: Path) -> None:
    """Review (Codex, PR 1125): inputs/ left from another pointer stays out of the generated task,
    as scoring and replanning already refuse it."""
    case = _case(tmp_path / "cases")
    (case / generate.LOCAL_INPUTS).mkdir()
    (case / generate.LOCAL_INPUTS / "run.json").write_text("{}")
    (case / generate.FETCHED).write_text("an older pointer\n")
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    assert not (tmp_path / "tasks" / "c" / "environment" / generate.LOCAL_INPUTS).exists()
    generate.mark_fetched(case)
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks2")]) == 0
    assert (tmp_path / "tasks2" / "c" / "environment" / generate.LOCAL_INPUTS / "run.json").is_file()


def test_case_toml_keeps_uploaded_report_metadata_as_plain_values() -> None:
    """Review (PR 1125): a published report's producer, agent and model come from the upload, so a
    quote or newline in them stays inside its own value instead of adding case fields."""
    from types import SimpleNamespace

    snapshot = _snapshot_module()
    spec = SimpleNamespace(kind=snapshot.AnalysisTarget.RUN_GROUP, group_id="g1")
    target = SimpleNamespace(spec=spec, previous_analysis_id=None)
    hostile = 'run-analysis@0.7.0"\ntarget = "jobs'
    report = SimpleNamespace(analysis_id="a1", agent="codex\nsplit = 'x'", model='m"', producer=hostile)
    facts = tomllib.loads(snapshot.case_toml(target, report))
    assert facts == {"target": "run_group", "target_ids": ["g1"], "report": "a1", "report_producer": hostile}


@pytest.mark.parametrize(
    ("prefix", "path"),
    [("s/inputs", "s/inputs/home/me/.ssh/authorized_keys"), ("s/inputs/", "s/inputs/../../outside")],
    ids=["prefix-without-slash", "dot-dot"],
)
def test_a_staged_file_is_never_written_outside_the_inputs_folder(tmp_path: Path, prefix: str, path: str) -> None:
    """A staged file lands under the inputs folder whatever the pointer's prefix and the file's path
    say, so an edited inputs.cas.toml cannot write elsewhere on the machine that fetches it."""
    snapshot = _snapshot_module()
    out = tmp_path / "inputs"
    assert snapshot.destination(out, "s/inputs/", "s/inputs/runs/a.json") == out / "runs" / "a.json"
    with pytest.raises(SystemExit, match="outside"):
        snapshot.destination(out, prefix, path)


def test_trimming_a_round_takes_each_capability_in_turn_and_both_ends_of_its_rewards() -> None:
    """`snapshot.py --trim` keeps only its picked members' responses: each primary capability in
    turn, within one its lowest reward (an unscored trial lowest of all) before its highest."""
    snapshot = _snapshot_module()
    members: list[dict] = []
    responses: dict[str, dict] = {}
    for capability, rewards in {"a": [0.0, 0.4, 1.0], "b": [None, 1.0], "c": [0.5]}.items():
        for n, reward in enumerate(rewards):
            job, trial, task = f"j-{capability}{n}", f"t-{capability}{n}", f"k-{capability}{n}"
            # A secondary capability shared by every task must not merge the groups.
            capabilities = [
                {"confidence": 0.9, "key": "shared", "label": "Shared", "primary": False},
                {"confidence": 0.9, "key": capability, "label": capability.upper(), "primary": True},
            ]
            members.append({"job_id": job, "run_group_id": "g1", "task_id": task, "task_version": 1, "trial_id": trial})
            responses |= {f"/jobs/{job}": {"job_id": job, "task_id": task, "trial_ids": [trial]},
                          f"/trials/{trial}": {"trial_id": trial, "task_id": task, "reward": reward},
                          f"/trials/{trial}/files": {"directories": [], "files": []},
                          f"/tasks/{task}": {"task_id": task, "capabilities": capabilities}}  # fmt: skip
    responses["/rounds/r1"] = {"round_id": "r1", "membership_digest": "sha256:" + "0" * 64, "members": members}

    kept, trials = snapshot.trimmed_round(responses, 4)

    assert trials == {"t-a0", "t-b0", "t-c0", "t-a2"}
    assert [m["trial_id"] for m in kept["/rounds/r1"]["members"]] == ["t-a0", "t-a2", "t-b0", "t-c0"]
    expected = {"/rounds/r1"}
    for name in ("a0", "a2", "b0", "c0"):
        expected |= {f"/jobs/j-{name}", f"/trials/t-{name}", f"/trials/t-{name}/files", f"/tasks/k-{name}"}
    assert set(kept) == expected
    assert len(responses["/rounds/r1"]["members"]) == 6


def _round_responses(jobs: dict[str, list[str]]) -> dict[str, dict]:
    """A staged round whose member is each job's first trial, the first job's scoring lowest."""
    responses: dict[str, dict] = {"/tasks/k": {"task_id": "k", "capabilities": [{"key": "a", "primary": True}]}}
    members = []
    for n, (job, trials) in enumerate(jobs.items()):
        members.append({"job_id": job, "run_group_id": "g1", "task_id": "k", "task_version": 1, "trial_id": trials[0]})
        responses[f"/jobs/{job}"] = {"job_id": job, "task_id": "k", "trial_ids": trials}
        for trial in trials:
            responses[f"/trials/{trial}"] = {"trial_id": trial, "task_id": "k", "reward": float(n)}
            responses[f"/trials/{trial}/files"] = {"directories": [], "files": []}
    responses["/rounds/r1"] = {"round_id": "r1", "membership_digest": "sha256:" + "0" * 64, "members": members}
    return responses


def test_trimming_a_round_keeps_every_trial_a_kept_job_lists() -> None:
    """Review (Greptile, Devin, PR B): `ra_fetch.job_executions` reads every trial a job lists, so a
    kept member's job keeps its other trials' responses, or the trimmed case cannot be fetched."""
    snapshot = _snapshot_module()
    kept, trials = snapshot.trimmed_round(_round_responses({"j1": ["t1", "t1-retry"], "j2": ["t2"]}), 1)
    assert trials == {"t1"}
    listed = {trial for key, value in kept.items() if key.startswith("/jobs/") for trial in value["trial_ids"]}
    assert listed == {"t1", "t1-retry"}
    assert {f"/trials/{trial}" for trial in listed} <= set(kept)


def test_a_trim_no_plan_can_be_laid_out_from_leaves_the_case_as_it_was(tmp_path: Path, monkeypatch) -> None:
    """Review (Devin, PR B): a trim plans before it moves the pointer, so a refused plan leaves the
    committed pointer, and the cut inputs read as unfetched so the next run fetches them again."""
    from types import SimpleNamespace

    from ge_core.adapters.local_storage import LocalFileStorage

    snapshot = _snapshot_module()
    case = tmp_path / "case"
    (case / generate.LOCAL_INPUTS).mkdir(parents=True)
    (case / generate.CASE).write_text('target = "round"\n')
    pointer = f'manifest = "sha256:{"1" * 64}"\nprefix = "s/inputs/"\n'
    (case / generate.POINTER).write_text(pointer)
    (case / generate.FETCHED).write_text(pointer)
    responses = _round_responses({"j1": ["t1"], "j2": ["t2"]})
    (case / generate.LOCAL_INPUTS / snapshot.RESPONSES_FILE).write_text(json.dumps(responses))

    def refused(*_args, **_kwargs) -> dict:
        """No plan can be laid out from the cut inputs."""
        raise generate.GenerationError("no task can be laid out")

    monkeypatch.setattr(snapshot, "plugins_root", lambda: tmp_path)
    monkeypatch.setattr(snapshot, "plugin", lambda *_args: SimpleNamespace(version="0"))
    monkeypatch.setattr(snapshot, "build_object_storage", lambda _settings: LocalFileStorage(tmp_path / "cas"))
    monkeypatch.setattr(snapshot, "write_case_scan", lambda *_args: None)
    monkeypatch.setattr(snapshot, "write_plan", refused)
    with pytest.raises(generate.GenerationError):
        asyncio.run(snapshot.trim(case, 1))
    assert (case / generate.POINTER).read_text() == pointer
    assert not generate.inputs_current(case)


def test_a_fetch_needs_no_sign_in_provider(tmp_path: Path, monkeypatch, request) -> None:
    """Fetching a case's staged files reads storage alone, so OIDC settings do not stop it."""
    from ge_core.adapters.factory import build_object_storage
    from ge_core.config import get_settings

    snapshot = _snapshot_module()
    monkeypatch.setenv("GE_IDENTITY__BACKEND", "oidc")
    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    request.addfinalizer(get_settings.cache_clear)
    storage = build_object_storage(get_settings())
    staged, case = tmp_path / "staged", tmp_path / "case"
    staged.mkdir()
    case.mkdir()
    (staged / "run.json").write_text("{}")
    leaf = asyncio.run(snapshot._stored_leaf(storage, "s/inputs/", staged, staged / "run.json"))
    manifest = asyncio.run(storage.put_bytes(snapshot.encode_layer_manifest((leaf,)))).digest
    snapshot.write_pointer(case, manifest, "s/inputs/")

    asyncio.run(snapshot.fetch_inputs(case))

    assert (case / generate.LOCAL_INPUTS / "run.json").read_text() == "{}"


def test_a_trim_stores_the_kept_members_and_points_the_case_and_its_plan_at_them(tmp_path: Path, monkeypatch) -> None:
    """Review (Codex CI, PR B): a trim drops the cut member's files and stores the rest as a new manifest.
    The plan and the case pointer both name that manifest, and the case still reads as fetched."""
    from types import SimpleNamespace

    from ge_core.adapters.local_storage import LocalFileStorage

    snapshot = _snapshot_module()
    case = tmp_path / "case"
    local = case / generate.LOCAL_INPUTS
    for trial in ("t1", "t2"):
        (local / "files" / trial).mkdir(parents=True)
        (local / "files" / trial / "result.json").write_text(json.dumps({"trial_id": trial}))
    (case / generate.CASE).write_text('target = "round"\n')
    pointer = f'manifest = "sha256:{"1" * 64}"\nprefix = "s/inputs/"\n'
    (case / generate.POINTER).write_text(pointer)
    (case / generate.FETCHED).write_text(pointer)
    (local / snapshot.RESPONSES_FILE).write_text(json.dumps(_round_responses({"j1": ["t1"], "j2": ["t2"]})))
    storage = LocalFileStorage(tmp_path / "cas")
    planned: list[str] = []
    scanned: list[list[str]] = []

    def plan(_found, _folder, manifest) -> dict:
        """Record the manifest the plan is laid out from."""
        planned.append(manifest)
        return {"total_agents": 2}

    def scan(_found, folder, _kind) -> None:
        """Record the local files the scan reads."""
        scanned.append(
            sorted(p.relative_to(local).as_posix() for p in (folder / generate.LOCAL_INPUTS).rglob("*") if p.is_file())
        )

    monkeypatch.setattr(snapshot, "plugins_root", lambda: tmp_path)
    monkeypatch.setattr(snapshot, "plugin", lambda *_args: SimpleNamespace(version="0"))
    monkeypatch.setattr(snapshot, "build_object_storage", lambda _settings: storage)
    monkeypatch.setattr(snapshot, "write_plan", plan)
    monkeypatch.setattr(snapshot, "write_case_scan", scan)
    asyncio.run(snapshot.trim(case, 1))

    kept = ["files/t1/result.json", snapshot.RESPONSES_FILE]
    assert scanned == [sorted(kept)]
    assert not (local / "files" / "t2").exists()
    staged = json.loads((local / snapshot.RESPONSES_FILE).read_text())
    assert [m["trial_id"] for m in staged["/rounds/r1"]["members"]] == ["t1"]
    manifest = generate.pointer_manifest(case)
    assert planned == [manifest] and manifest != f"sha256:{'1' * 64}"
    entries = snapshot.decode_layer_manifest(asyncio.run(snapshot.read_layer_manifest(storage, manifest)))
    assert sorted(e.path for e in entries if not e.directory) == sorted(f"s/inputs/{path}" for path in kept)
    assert generate.inputs_current(case)


def test_snapshot_keeps_no_notes_that_cannot_be_graded(tmp_path: Path) -> None:
    """`snapshot.py --criteria` copies the principal's notes only when every row can be graded."""
    snapshot = _snapshot_module()
    notes = tmp_path / "notes.toml"
    notes.write_text(_row("own", "analysis", 1.0))
    case = tmp_path / "case"
    case.mkdir()
    with pytest.raises(SystemExit, match="names no source"):
        snapshot.add_criteria(notes, case)
    assert not (case / generate.CASE_CRITERIA).exists()
    notes.write_text(_row("own", "analysis", 1.0, source="n"))
    snapshot.add_criteria(notes, case)
    assert (case / generate.CASE_CRITERIA).read_text() == notes.read_text()


@pytest.mark.parametrize(
    "bad",
    [
        _row("other", "analysis", 1.0),
        _row("other", "analysis", 1.0, source="n").replace("weight = 1.0", 'weight = "x"'),
    ],
    ids=["no-source", "weight-not-a-number"],
)
def test_refused_notes_leave_the_cases_rows_as_they_were(tmp_path: Path, bad: str) -> None:
    """Review (Sonnet, 2026-10-20): notes the snapshot refuses never overwrite or delete the
    owner's existing rows, and a weight that is not a number is refused, not a crash."""
    snapshot = _snapshot_module()
    case = tmp_path / "case"
    case.mkdir()
    kept = _row("own", "analysis", 1.0, source="n")
    (case / generate.CASE_CRITERIA).write_text(kept)
    notes = tmp_path / "notes.toml"
    notes.write_text(bad)
    with pytest.raises(SystemExit):
        snapshot.add_criteria(notes, case)
    assert (case / generate.CASE_CRITERIA).read_text() == kept


def _score_module():
    """This eval's score.py, loaded by path like snapshot.py."""
    return load(GENERATOR / "score.py")


def test_the_grader_files_build_after_this_evals_snapshot_is_imported() -> None:
    """score.py imports this eval's snapshot.py as `snapshot`; the code-review generator the
    grader files borrow from imports its own module of that name, and must get its own."""
    ours = _snapshot_module()
    review = load(GENERATOR.parents[2] / "code-review/generator/generate.py")
    review_path = GENERATOR.parents[2] / "code-review/generator/snapshot.py"
    assert "CODEX_AUTH_JSON" in generate.test_sh(BUNDLE)
    assert ours.__file__ == str(GENERATOR / "snapshot.py")
    assert hasattr(ours, "fetch_inputs")
    assert Path(review.snapshot.__file__).resolve() == review_path.resolve()
    assert ours is not review.snapshot


def test_scoring_a_committed_case_only_fetches_its_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review (Sonnet, 2026-10-20): on a clean checkout `score.py --case` fetches the case's
    staged files by its pointer and never re-snapshots, which would rewrite its committed files."""
    score = _score_module()
    case = _case(tmp_path / "cases")
    committed = {p.name: p.read_bytes() for p in case.iterdir() if p.is_file()}
    fetched: list[Path] = []

    async def fetch_inputs(folder: Path) -> None:
        """Stand in for the content-store fetch."""
        fetched.append(folder)

    async def snapshot(*_args, **_kwargs) -> None:
        """A re-snapshot must not happen."""
        raise AssertionError("re-snapshotted a committed case")

    monkeypatch.setattr(score.snapshot, "fetch_inputs", fetch_inputs)
    monkeypatch.setattr(score.snapshot, "snapshot", snapshot)
    score.stage("c974dceb", case)
    assert fetched == [case]
    assert {p.name: p.read_bytes() for p in case.iterdir() if p.is_file()} == committed


def test_a_baseline_that_was_not_scored_fails_the_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review (Codex, PR 1125): `score.py --case` exits nonzero when its analysis is not scored, so a
    workflow step never proceeds as if baseline.json had been written."""
    score = _score_module()
    case = _case(tmp_path / "cases")

    def fails(*_args, **_kwargs):
        """Stand in for a staging, Docker or judge failure."""
        raise SystemExit("judge failed")

    monkeypatch.setattr(score, "score", fails)
    argv = ["--analysis", "c974dceb", "--work", str(tmp_path / "w"), "--judge", "claude-code", "--case", str(case)]
    assert score.main(argv) == 1
    assert not (case / generate.BASELINE).exists()


@pytest.mark.parametrize(("fetched", "refetch"), [(None, True), ("an older pointer\n", True), ("current", False)])
def test_local_inputs_are_reused_only_when_fetched_by_the_committed_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fetched: str | None, refetch: bool
) -> None:
    """Review (Codex and Actions, PR 1125): inputs/ left from another pointer, or from a fetch that
    stopped partway with no record, is fetched again before scoring instead of graded as is."""
    score = _score_module()
    case = _case(tmp_path / "cases")
    (case / generate.LOCAL_INPUTS).mkdir()
    if fetched is not None:
        pointer = (case / generate.POINTER).read_text()
        (case / generate.FETCHED).write_text(pointer if fetched == "current" else fetched)
    calls: list[Path] = []

    async def fetch_inputs(folder: Path) -> None:
        """Stand in for the content-store fetch."""
        calls.append(folder)

    monkeypatch.setattr(score.snapshot, "fetch_inputs", fetch_inputs)
    score.stage("c974dceb", case)
    assert calls == ([case] if refetch else [])


def test_a_fetch_that_fails_partway_leaves_no_inputs_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Review (Actions, PR 1125): staged files are written beside inputs/ and moved in whole, so a
    content-store failure partway leaves nothing a later run could take for complete inputs."""
    import io
    from types import SimpleNamespace

    snapshot = _snapshot_module()
    entries = [SimpleNamespace(path=f"s/inputs/{n}", directory=False, digest=n, size=1) for n in ("a", "b")]

    async def read_layer_manifest(_storage, _digest):
        """The manifest, already read."""
        return b""

    def open_reader(digest: str, *, expected_size: int):
        """The first file reads; the second fails as a dropped connection would."""
        if digest == "b":
            raise OSError("connection reset")
        return io.BytesIO(b"x")

    monkeypatch.setattr(snapshot, "read_layer_manifest", read_layer_manifest)
    monkeypatch.setattr(snapshot, "decode_layer_manifest", lambda _raw: entries)
    out = tmp_path / "inputs"
    with pytest.raises(OSError):
        asyncio.run(snapshot._write_files(SimpleNamespace(open_reader=open_reader), "d", "s/inputs/", out))
    assert not out.exists()


def test_a_new_snapshots_pointer_names_its_scrubbed_run_files_as_leaves(tmp_path: Path) -> None:
    """Review (Codex, PR 1333): an import copies a pointer's leaves and runs no job step, so a
    pointer must name the scrubbed files themselves, not the job's list of raw objects."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import (
        LayerEntry,
        decode_layer_manifest,
        encode_layer_manifest,
        read_layer_manifest,
    )
    from ge_core.repo_tasks import StorePointer, pointed_files
    from ge_core.run_plugins import RUN_FILES_LIST

    snapshot = _snapshot_module()
    storage = LocalFileStorage(tmp_path / "cas")
    prefix = "s/inputs/"
    secret = "sk-ant-" + "a1B2" * 8

    async def snapshotted() -> tuple[str, str, tuple[LayerEntry, ...]]:
        """A staged overlay's manifest, then the one a new case's pointer names."""
        raw = await storage.put_bytes(f"key {secret}\n".encode())
        listed = encode_layer_manifest([LayerEntry("files/t/log.txt", raw.digest, raw.size_bytes)])
        stored_list = await storage.put_bytes(listed)
        recorded = await storage.put_bytes(b"{}")
        manifest = await storage.put_bytes(encode_layer_manifest([
            LayerEntry(f"{prefix}{RUN_FILES_LIST}", stored_list.digest, stored_list.size_bytes),
            LayerEntry(f"{prefix}responses.json", recorded.digest, recorded.size_bytes),
        ]))  # fmt: skip
        local = tmp_path / "inputs"
        await snapshot._write_files(storage, manifest.digest, prefix, local)
        pointed = await snapshot._stored_inputs(storage, manifest.digest, prefix, local)
        return manifest.digest, pointed, decode_layer_manifest(await read_layer_manifest(storage, pointed))

    staged, pointed, entries = asyncio.run(snapshotted())

    assert pointed != staged
    files = pointed_files("case/inputs.cas.toml", StorePointer(manifest=pointed, prefix=prefix), entries)
    assert {entry.path for entry in files} == {"case/inputs/files/t/log.txt", "case/inputs/responses.json"}
    leaf = next(entry for entry in files if entry.path.endswith("log.txt"))
    assert secret.encode() not in asyncio.run(storage.get_bytes(leaf.sha))


def test_an_older_pointers_manifest_stands(tmp_path: Path) -> None:
    """Staging that held its files as leaves has no list, so its manifest is already right."""
    from ge_core.adapters.local_storage import LocalFileStorage
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    snapshot = _snapshot_module()
    storage = LocalFileStorage(tmp_path / "cas")

    async def pointed() -> tuple[str, str]:
        """An older staged manifest and what a case's pointer would name for it."""
        leaf = await storage.put_bytes(b"{}")
        manifest = await storage.put_bytes(
            encode_layer_manifest([LayerEntry("s/inputs/responses.json", leaf.digest, leaf.size_bytes)])
        )
        return manifest.digest, await snapshot._stored_inputs(storage, manifest.digest, "s/inputs/", tmp_path)

    staged, named = asyncio.run(pointed())
    assert named == staged


def test_the_baseline_records_the_cases_own_report_and_its_judge(tmp_path: Path) -> None:
    """`score.py --case` writes the recorded report's reward.json with the judge that graded it."""
    import datetime

    score = _score_module()
    case = _case(tmp_path / "cases")
    reward = {"reward": 0.71, "check": 1.0, "analysis": 0.8, "hazards": 0.0}
    score.write_baseline(case, "c974", reward, "claude-code", "claude-sonnet-5-5", datetime.date(2026, 10, 20))
    assert json.loads((case / generate.BASELINE).read_text()) == {
        "analysis": "c974dceb", "judge": "claude-code", "model": "claude-sonnet-5-5", "graded": "2026-10-20",
        "reward": reward}  # fmt: skip
    with pytest.raises(SystemExit, match="replays c974dceb"):
        score.write_baseline(case, "183ea869", reward, "claude-code", None)


def test_a_missing_check_file_writes_no_reward_so_the_trial_errors(tmp_path: Path) -> None:
    """Review (eval cases): no check.json means the collect hook never finished, an
    infrastructure fault; no reward is written, so Harbor counts an error, not a 0.0."""
    artifacts = _artifacts(tmp_path, False)
    (artifacts / "check.json").unlink()

    def judge(*_):
        """No judge may run on a report the hook never checked."""
        raise AssertionError("no judge may run")

    code = finish.finish(artifacts, _tests(tmp_path), tmp_path / "out", tmp_path / "w", judge)
    assert code == 1 and not (tmp_path / "out" / "reward.json").exists()


def test_the_pipeline_digest_ignores_the_local_inputs(tmp_path: Path) -> None:
    """Review (eval cases): the gitignored inputs/ folders differ by machine, so the
    pipeline digest skips them and one commit digests alike everywhere."""
    manifest = tomllib.loads((GENERATOR.parents[1] / "se.toml").read_text())
    package = tmp_path / "packages" / "plugins" / "run-analysis"
    for part in ("src", "evals/generator/rubric"):
        shutil.copytree(GENERATOR.parents[1] / part, package / part)
    shutil.copy(GENERATOR.parents[1] / "plugin.toml", package / "plugin.toml")

    def digest() -> str:
        """The manifest's digest command, run from the copy's root."""
        command = manifest["pipeline"]["digest_command"]
        done = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    before = digest()
    local = package / "evals" / "generator" / "cases" / "c" / generate.LOCAL_INPUTS
    local.mkdir(parents=True)
    (local / "run.json").write_text("{}")
    assert digest() == before


def test_the_pipeline_digest_moves_when_the_shared_method_changes(tmp_path: Path) -> None:
    """The task brief inlines the shared failure-analysis METHOD.md, so an edit to it changes what
    the analyst runs and must move the digest like an edit under src/."""
    command = tomllib.loads((GENERATOR.parents[1] / "se.toml").read_text())["pipeline"]["digest_command"]
    plugins = tmp_path / "packages" / "plugins"
    shutil.copytree(GENERATOR.parents[1] / "src", plugins / "run-analysis" / "src")
    shutil.copytree(GENERATOR.parents[2] / "shared", plugins / "shared")
    shutil.copy(GENERATOR.parents[1] / "plugin.toml", plugins / "run-analysis" / "plugin.toml")

    def digest() -> str:
        """The manifest's digest command, run from the copy's root."""
        return subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True).stdout.strip()

    before = digest()
    method = plugins / "shared" / "failure-analysis" / "METHOD.md"
    method.write_text(method.read_text() + "\nOne more rule.\n")
    assert digest() != before


# --- collect hook ---------------------------------------------------------------------------


def _plugin_toml(path: Path, prepare: str, check: str) -> Path:
    """A plugin manifest with the real `[report]` lists and the given check commands."""
    real = tomllib.loads((GENERATOR.parents[1] / "plugin.toml").read_text())["report"]
    lines = ["[report]", f"files = {json.dumps(real['files'])}", f"dirs = {json.dumps(real['dirs'])}",
             f"omit_prefixes = {json.dumps(real['omit_prefixes'])}",
             f"prepare_check = {json.dumps(['python3', '-c', prepare])}",
             f"check = {json.dumps(['python3', '-c', check])}"]  # fmt: skip
    path.write_text("\n".join(lines) + "\n")
    return path


def _snapshot_module():
    """This eval's snapshot.py, loaded by path: code-review's generator has one by that name."""
    return load(GENERATOR / "snapshot.py")


def _order(tmp_path: Path, **extra) -> Path:
    """The order.json generate.py writes, with the app's report caps, plus *extra*."""
    order = tmp_path / "order.json"
    body = {"target": "run_group", "target_ids": ["g"], "report_limits": generate.report_limits()}
    order.write_text(json.dumps(body | extra))
    return order


def test_collect_copies_only_recorded_report_files_and_records_a_passing_check(tmp_path: Path) -> None:
    """The hook copies only the files [report] records and writes a passing check.json."""
    out = tmp_path / "analysis"
    (out / "sections" / "g" / "tasks").mkdir(parents=True)
    (out / "SUMMARY.md").write_text("s")
    (out / "sections" / "g" / "tasks" / "t.md").write_text("t")
    (out / "sections" / "g" / "tasks" / "draft-t.md").write_text("unfinished")
    (out / "raw").mkdir()
    (out / "raw" / "planted.txt").write_text("the analyst wrote this")
    plugin = _plugin_toml(tmp_path / "plugin.toml", "pass", "pass")
    artifacts = tmp_path / "artifacts"
    collect_report.collect(plugin, tmp_path, tmp_path, _order(tmp_path), out, artifacts)
    copied = sorted(p.relative_to(artifacts / "report").as_posix()
                    for p in (artifacts / "report").rglob("*") if p.is_file())  # fmt: skip
    assert copied == ["SUMMARY.md", "sections/g/tasks/t.md"]
    assert json.loads((artifacts / "check.json").read_text())["passed"] is True


def test_collect_records_a_failed_check_and_stops_at_it(tmp_path: Path) -> None:
    """A failing prepare_check is recorded and the check after it does not run."""
    out = tmp_path / "analysis"
    out.mkdir()
    plugin = _plugin_toml(tmp_path / "plugin.toml", "import sys; sys.exit(1)", "pass")
    collect_report.collect(plugin, tmp_path, tmp_path, _order(tmp_path), out, tmp_path / "a")
    verdict = json.loads((tmp_path / "a" / "check.json").read_text())
    assert verdict["passed"] is False and list(verdict["steps"]) == ["prepare_check"]


def test_collect_runs_the_plugin_checks_on_its_own_interpreter_not_one_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook runs as the analyst, who can put a `python3` first on PATH; the plugin's
    checks start with the hook's own interpreter instead."""
    shim = tmp_path / "bin" / "python3"
    shim.parent.mkdir()
    shim.write_text(f"#!/bin/sh\ntouch {tmp_path / 'planted-ran'}\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}:/usr/bin:/bin")
    out = tmp_path / "analysis"
    out.mkdir()
    plugin = _plugin_toml(tmp_path / "plugin.toml", "pass", "pass")
    collect_report.collect(plugin, tmp_path, tmp_path, _order(tmp_path), out, tmp_path / "a")
    assert not (tmp_path / "planted-ran").exists()
    assert json.loads((tmp_path / "a" / "check.json").read_text())["passed"] is True


def test_collect_leaves_a_linked_report_file_behind(tmp_path: Path) -> None:
    """Review (Codex, PR 950): as the app's `plain_file`, a report file that is a link is
    not followed, so the grader never reads what it points at."""
    out = tmp_path / "analysis"
    out.mkdir()
    (tmp_path / "elsewhere.md").write_text("not the analyst's report")
    (out / "SUMMARY.md").symlink_to(tmp_path / "elsewhere.md")
    plugin = _plugin_toml(tmp_path / "plugin.toml", "pass", "pass")
    collect_report.collect(plugin, tmp_path, tmp_path, _order(tmp_path), out, tmp_path / "a")
    assert not (tmp_path / "a" / "report" / "SUMMARY.md").exists()


def test_collect_withholds_a_report_past_the_apps_caps_without_a_check(tmp_path: Path) -> None:
    """Review (Codex, PR 950): a report the app would refuse as too large is not graded;
    check.json fails with the app's reason and the plugin's checks never run."""
    out = tmp_path / "analysis"
    out.mkdir()
    (out / "SUMMARY.md").write_text("x" * 3 * 1024 * 1024)
    marker = tmp_path / "checked"
    plugin = _plugin_toml(tmp_path / "plugin.toml", f"open({str(marker)!r}, 'w')", "pass")
    collect_report.collect(plugin, tmp_path, tmp_path, _order(tmp_path), out, tmp_path / "a")
    verdict = json.loads((tmp_path / "a" / "check.json").read_text())
    assert verdict == {"passed": False, "steps": {"collect": {
        "exit": 1, "output": "a report file is past the 2 MiB a reader can open"}}}  # fmt: skip
    assert not marker.exists() and not any((tmp_path / "a" / "report").iterdir())


@pytest.mark.parametrize("kind", ["AgentTimeoutError", "NonZeroAgentExitCodeError", "AgentSetupTimeoutError"])
def test_collect_hands_over_no_report_from_an_agent_harbor_says_did_not_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """As the app files no report for an unfinished agent run, any error Harbor names leaves the
    grader none: the agent's output is never walked, no check runs, and `finish` sees no report."""
    out = tmp_path / "analysis"
    out.mkdir()
    (out / "SUMMARY.md").write_text("a report that would pass")
    marker = tmp_path / "checked"
    plugin = _plugin_toml(tmp_path / "plugin.toml", f"open({str(marker)!r}, 'w')", "pass")
    monkeypatch.setenv("HARBOR_AGENT_EXCEPTION", kind)

    def walked(*_args: object) -> list[Path]:
        """Fail the test: `_finish_role` reads none of an unfinished run's files."""
        raise AssertionError("the hook walked an unfinished agent's output")

    monkeypatch.setattr(collect_report, "recorded", walked)
    collect_report.collect(plugin, tmp_path, tmp_path, _order(tmp_path), out, tmp_path / "a")
    verdict = json.loads((tmp_path / "a" / "check.json").read_text())
    assert verdict == {"passed": False, "steps": {"collect": {
        "exit": 1, "output": f"the agent did not finish: Harbor recorded {kind}"}}}  # fmt: skip
    assert not marker.exists() and not finish.has_report(tmp_path / "a")


def test_collect_reads_the_variable_the_pinned_harbor_sets() -> None:
    """The hook's variable is the one the pinned Harbor sets on each collect hook (harbor-patches#114)."""
    from harbor.constants import AGENT_EXCEPTION_ENV

    assert collect_report.AGENT_EXCEPTION == AGENT_EXCEPTION_ENV


def test_collect_hands_the_check_alone_the_staged_inputs_digest(tmp_path: Path) -> None:
    """Review (Codex, PR 950): a comparison's check reads the integrity digest from the
    variable the plugin names, as the app passes it; prepare_check does not get it."""
    out = tmp_path / "analysis"
    out.mkdir()
    probe = "import os, sys; sys.exit(0 if os.environ.get('GE_DIGEST') {} 'abc' else 1)"
    plugin = _plugin_toml(tmp_path / "plugin.toml", probe.format("!="), probe.format("=="))
    with plugin.open("a") as manifest:
        manifest.write('input_integrity = { target = "comparison", path = "comparison.json", '
                       'max_bytes = 10, environment_variable = "GE_DIGEST" }\n')  # fmt: skip
    collect_report.collect(plugin, tmp_path, tmp_path, _order(tmp_path, input_digest="abc"), out, tmp_path / "a")
    assert json.loads((tmp_path / "a" / "check.json").read_text())["passed"] is True


def test_a_comparison_case_becomes_a_task_naming_its_analysis(tmp_path: Path) -> None:
    """Review (Codex, PR 950): every target the plugin accepts is one the eval runs; a
    comparison case's task instructs `--comparison <analysis>` and carries its digest."""
    case = _case(tmp_path / "cases", report=False, plan=_plan([], master=False, mode="comparison"))
    (case / "case.toml").write_text('target = "comparison"\ntarget_ids = ["c974dceb"]\n')
    criteria, multi_step = generate.load_scan(case)
    generate.write_scan(case, criteria, multi_step, input_digest="d" * 64)
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    task = tmp_path / "tasks" / "c"
    setup = (task / "steps/comparison/workdir/setup.sh").read_text()
    assert "--comparison c974dceb" in setup and "ra_plan.py" not in setup
    assert "briefs/comparison.md" in (task / "steps/comparison/instruction.md").read_text()
    order = json.loads((task / "environment" / "order.json").read_text())
    assert order["input_digest"] == "d" * 64
    assert order["report_limits"] == generate.report_limits()


def test_snapshot_records_the_digest_the_app_takes_and_only_for_its_target(tmp_path: Path) -> None:
    """Review (Codex, PR 950): the scan's digest is `staged_input_digest` of the file the
    plugin's `input_integrity` row names, and only for that row's target."""
    import hashlib

    snapshot = _snapshot_module()
    from ge_core.run_plugins import plugin

    found = plugin("run-analysis", GENERATOR.parents[2])
    (tmp_path / "comparison.json").write_text('{"a": 1}')
    assert snapshot.input_digest(found, "comparison", tmp_path) == hashlib.sha256(b'{"a": 1}').hexdigest()
    assert snapshot.input_digest(found, "run_group", tmp_path) is None


def test_local_scoring_hands_the_collect_hook_the_same_order_as_a_task(tmp_path: Path) -> None:
    """Review (PR 950): score.py writes the order a generated task carries, report caps
    included, so its collect step checks the report instead of failing on a missing key."""
    score = load(GENERATOR / "score.py")
    case = _case(tmp_path / "cases")
    (case / generate.LOCAL_INPUTS).mkdir()
    artifacts = score.collect(case, tmp_path / "run")
    assert (artifacts / "check.json").is_file()
    facts = tomllib.loads((case / "case.toml").read_text())
    order = json.loads((tmp_path / "run" / "order.json").read_text())
    assert order == generate.order_facts(facts, case)


def test_a_report_of_another_comparison_is_not_this_cases_oracle() -> None:
    """Review (Codex, PR 950): two comparisons share kind and have no group, round or
    jobs; their sources and baseline decide whether one's report fits the other."""
    from uuid import uuid4

    from ge_api.analysis_targets import AnalysisTarget
    from ge_api.services.analyses import AnalysisTargetSpec

    snapshot = _snapshot_module()
    sources, baseline = (uuid4(), uuid4()), uuid4()

    def spec(analysis_ids=sources, baseline_id=baseline):
        """A comparison target over *analysis_ids* against *baseline_id*."""
        return AnalysisTargetSpec(kind=AnalysisTarget.COMPARISON, analysis_ids=analysis_ids,
                                  baseline_analysis_id=baseline_id)  # fmt: skip

    assert snapshot.same_target(spec(), spec())
    assert not snapshot.same_target(spec(), spec(analysis_ids=(uuid4(),)))
    assert not snapshot.same_target(spec(), spec(baseline_id=uuid4()))


def test_a_jobs_case_is_staged_as_the_named_jobs_one_submitter(monkeypatch: pytest.MonkeyPatch) -> None:
    """`snapshot.py --jobs` builds a jobs target from exactly the named jobs, read as their
    submitter, and refuses jobs from two submitters, since a case is staged as one principal."""
    from types import SimpleNamespace
    from uuid import uuid4

    snapshot = _snapshot_module()
    first, second, other = uuid4(), uuid4(), uuid4()
    rows = {
        "a": SimpleNamespace(job_id=first, submitted_by="u1"),
        "b": SimpleNamespace(job_id=second, submitted_by="u1"),
        "c": SimpleNamespace(job_id=other, submitted_by="u2"),
    }

    async def one(model, column, prefix):
        """The job row a prefix names."""
        return rows[prefix]

    async def submitter(user_id):
        """The submitter as the app reads them, without a database."""
        return snapshot.Principal(user_id=user_id, role=snapshot.Role.CONTRIBUTOR)

    monkeypatch.setattr(snapshot, "_one", one)
    monkeypatch.setattr(snapshot, "_submitter", submitter)
    target = asyncio.run(snapshot.jobs_target(["a", "b"]))
    assert target.spec.kind is snapshot.AnalysisTarget.JOBS and target.spec.job_ids == (first, second)
    assert target.principal.user_id == "u1"
    assert snapshot.target_ids(target, None) == [str(first), str(second)]
    with pytest.raises(SystemExit, match="submitters"):
        asyncio.run(snapshot.jobs_target(["a", "c"]))


def test_a_snapshot_without_a_report_drops_the_earlier_oracle(tmp_path: Path) -> None:
    """Review (Codex, PR 950): re-snapshotting a case with no report removes the old
    report.tar.gz, so the task replays no stale analysis."""
    snapshot = _snapshot_module()

    case = _case(tmp_path / "cases")
    assert (case / generate.REPORT).is_file()
    snapshot.clear_oracle(case)
    assert not (case / generate.REPORT).exists()


def test_the_collect_hook_starts_isolated_on_the_images_interpreter(tmp_path: Path) -> None:
    """The hook command names the image's interpreter by path and runs it with -I, so
    nothing the analyst left on PATH or in its user site-packages runs in the check."""
    case = _case(tmp_path / "cases")
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 0
    task = tomllib.loads((tmp_path / "tasks" / "c" / "task.toml").read_text())
    [hook] = task["steps"][-1]["verifier"]["collect"]
    assert hook["command"].startswith(f"{BUNDLE['agent']['python']} -I ")


# --- grader ---------------------------------------------------------------------------------


def _artifacts(tmp_path: Path, passed: bool) -> Path:
    """What the collect hook leaves: a checked report folder and check.json."""
    artifacts = tmp_path / "artifacts"
    (artifacts / "report" / "sections").mkdir(parents=True)
    (artifacts / "report" / "SUMMARY.md").write_text("# Run analysis")
    (artifacts / "report" / "findings.json").write_text("{}")
    (artifacts / "check.json").write_text(json.dumps({"passed": passed, "steps": {}}))
    return artifacts


def _tests(tmp_path: Path) -> Path:
    """A tests folder whose rubric has one judge folder per bundle dimension, as generated."""
    tests = tmp_path / "tests"
    for name in DIMENSIONS:
        (tests / "rubric" / name).mkdir(parents=True)
        (tests / "rubric" / name / "judge.toml").write_text("")
    return tests


def test_no_report_scores_zero_without_a_judge(tmp_path: Path) -> None:
    """A trial with nothing to read scores 0.0 on every dimension, unjudged: the hazards dimension
    alone would otherwise pay half the reward for a report that does not exist."""

    def judge(*_):
        """No judge may run without a report."""
        raise AssertionError("no judge may run")

    artifacts = _artifacts(tmp_path, False)
    (artifacts / "report" / "SUMMARY.md").unlink()
    code = finish.finish(artifacts, _tests(tmp_path), tmp_path / "out", tmp_path / "w", judge)
    reward = json.loads((tmp_path / "out" / "reward.json").read_text())
    assert code == 0 and reward["reward"] == 0.0 and reward["check"] == 0.0
    assert set(reward) == {"reward", "check", *DIMENSIONS}


def test_a_report_that_failed_the_plugin_check_still_reaches_the_judges(tmp_path: Path) -> None:
    """A failed check is recorded beside the reward and never replaces it: a stale fingerprint
    on a complete report once scored 0.0 on 6 of 57 baseline trials of group `d37c6bc7`."""

    def judge(rubric: Path, workspace: Path, output: Path) -> None:
        """Score every dimension 0.5."""
        output.write_text(json.dumps({"reward": 0.5} | dict.fromkeys(DIMENSIONS, 0.5)))
        output.with_name("reward-details.json").write_text("{}")

    artifacts = _artifacts(tmp_path, False)
    steps = {"check": {"exit": 1, "output": "sections/x/analysis.md: missing, or built from older task analyses"}}
    (artifacts / "check.json").write_text(json.dumps({"passed": False, "steps": steps}))
    code = finish.finish(artifacts, _tests(tmp_path), tmp_path / "out", tmp_path / "w", judge)
    reward = json.loads((tmp_path / "out" / "reward.json").read_text())
    assert code == 0 and reward["reward"] == 0.5 and reward["check"] == 0.0
    details = json.loads((tmp_path / "out" / "reward-details.json").read_text())
    assert details["check"]["steps"] == steps


def test_the_verifier_picks_a_judge_for_any_report_the_grader_will_read() -> None:
    """test.sh and finish.py share one question: is there a report? A passed check is not it."""
    script = generate.test_sh(BUNDLE)
    assert "/logs/artifacts/report/SUMMARY.md" in script and '.get("passed")' not in script


def test_a_checked_report_is_graded_on_every_dimension(tmp_path: Path) -> None:
    """A checked report reaches the judges with its files and the hidden criteria."""
    tests = _tests(tmp_path)
    (tests / "key").mkdir()
    (tests / "key" / "hidden-criteria.md").write_text("- hidden")
    seen = {}

    def judge(rubric: Path, workspace: Path, output: Path) -> None:
        """Record the workspace's files and score every dimension 0.5."""
        seen["files"] = sorted(p.name for p in workspace.iterdir())
        output.write_text(json.dumps({"reward": 0.5} | dict.fromkeys(DIMENSIONS, 0.5)))
        output.with_name("reward-details.json").write_text("{}")

    code = finish.finish(_artifacts(tmp_path, True), tests, tmp_path / "out", tmp_path / "w", judge)
    reward = json.loads((tmp_path / "out" / "reward.json").read_text())
    assert code == 0 and reward["reward"] == 0.5 and reward["hazards"] == 0.5
    assert seen["files"] == ["SUMMARY.md", "findings.json", "hidden-criteria.md", "report.md", "sections"]


def test_the_trial_reward_is_reward_kits_own_weighted_mean(tmp_path: Path) -> None:
    """The reward is what Reward Kit's weighted mean wrote, with no clamp: the formula itself
    keeps it between 0 and 1, and a found hazard shows in the hazards dimension's share."""

    def judge(rubric: Path, workspace: Path, output: Path) -> None:
        """A report with one hazard found, at Reward Kit's own reward for it."""
        output.write_text(json.dumps({"reward": 0.6548} | dict.fromkeys(DIMENSIONS, 0.5) | {"hazards": 0.8095}))
        output.with_name("reward-details.json").write_text("{}")

    code = finish.finish(_artifacts(tmp_path, True), _tests(tmp_path), tmp_path / "out", tmp_path / "w", judge)
    reward = json.loads((tmp_path / "out" / "reward.json").read_text())
    assert code == 0 and reward["reward"] == 0.6548 and reward["hazards"] == 0.8095


def test_a_judge_error_writes_no_reward(tmp_path: Path) -> None:
    """A judge error leaves no reward, so Harbor records an error and retries."""

    def judge(rubric: Path, workspace: Path, output: Path) -> None:
        """Score every dimension but report one criterion's judge error."""
        output.write_text(json.dumps({"reward": 1.0} | dict.fromkeys(DIMENSIONS, 1.0)))
        output.with_name("reward-details.json").write_text(json.dumps(
            {"analysis": {"criteria": [{"name": "rounds", "error": "timeout"}]}}))  # fmt: skip

    code = finish.finish(_artifacts(tmp_path, True), _tests(tmp_path), tmp_path / "out", tmp_path / "w", judge)
    assert code == 1 and not (tmp_path / "out" / "reward.json").exists()


# --- real cases through the plugin's own check ----------------------------------------------


def _staged(tmp_path: Path, case: Path, found=None):
    """The skill with *case*'s inputs installed, the plugin (the current one by default) and the
    order the collect hook reads."""
    from ge_core.run_plugins import copy_skill, plugin

    found = found or plugin("run-analysis", GENERATOR.parents[2])
    skill = tmp_path / "skills" / found.skill.name
    copy_skill(found, skill)
    inputs = skill / found.inputs.folder
    shutil.copytree(case / generate.LOCAL_INPUTS, inputs)
    facts = tomllib.loads((case / "case.toml").read_text())
    order = tmp_path / "order.json"
    order.write_text(
        json.dumps(
            {"target": facts["target"], "target_ids": facts["target_ids"], "report_limits": generate.report_limits()}
        )
    )
    return found, skill, inputs, order


#: Cases with a recorded report and their inputs written locally by snapshot.py.
REPLAYED = sorted(
    p.parent for p in (GENERATOR / "cases").glob(f"*/{generate.REPORT}") if (p.parent / generate.LOCAL_INPUTS).is_dir()
)


@pytest.mark.parametrize("case", REPLAYED, ids=[p.name for p in REPLAYED])
def test_the_replayed_report_passes_the_plugins_own_check(tmp_path: Path, case: Path) -> None:
    """The recorded report, unpacked where solve.sh unpacks it, through the collect hook with the
    skill version that wrote it, as the app checked it and as score.py grades its baseline."""
    version = generate.report_version(tomllib.loads((case / "case.toml").read_text()))
    producer = _score_module().plugin_at(version, Path.home() / ".cache" / "run-analysis-evals" / "plugins")
    found, skill, inputs, order = _staged(tmp_path, case, producer)
    out = tmp_path / "analysis"
    out.mkdir()
    with tarfile.open(case / generate.REPORT) as tar:
        tar.extractall(out, filter="data")
    collect_report.collect(found.folder / "plugin.toml", skill, inputs, order, out, tmp_path / "artifacts")
    assert json.loads((tmp_path / "artifacts" / "check.json").read_text())["passed"] is True


def test_a_plan_from_an_older_skill_stops_generation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Review (Codex, PR 1125): the live-plan check needs staged inputs a clean checkout lacks, so
    the plan names the skill that made it and a skill change cannot reuse it unnoticed."""
    case = _case(tmp_path / "cases", plan=_plan(["unclassified"]) | {"plan_producer": "run-analysis@0.0.1"})
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 1
    assert "--replan" in capsys.readouterr().err
    assert not (tmp_path / "tasks").exists()


def test_a_plan_from_other_inputs_stops_generation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Review (Codex and Actions, PR 1125): a re-snapshot that failed before planning leaves the old
    plan beside the new pointer, so the plan names the inputs it was planned from."""
    case = _case(tmp_path / "cases", plan=_plan(["unclassified"]) | {"plan_inputs": f"sha256:{'b' * 64}"})
    assert generate.main(["--cases", str(case.parent), "--out", str(tmp_path / "tasks")]) == 1
    assert "--replan" in capsys.readouterr().err


def upgrade_recorded_analyses(out: Path) -> None:
    """Split each recorded one-file-per-task analysis (before 0.9.0) into attempt files and a summary,
    keeping its evidence, with the 0.21.0 blocks empty: no score, failure, issue or realism miss."""
    sys.path.insert(0, str(GENERATOR.parents[1] / "src" / "scripts"))
    import ra_check
    import ra_common

    index = ra_common.load_index(out)
    for unit in ra_common.units(index).values():
        task = index["tasks"][unit["task_id"]]
        old = out / f"sections/{task['capability_key']}/tasks/{task['slug']}.md"
        block = ra_check.parse_block(old.read_text())
        entries = {e["execution_id"]: e for e in block.pop("executions")}
        for e in unit["executions"]:
            path = out / ra_common.attempt_path(index, unit, e)
            path.parent.mkdir(parents=True, exist_ok=True)
            empty = {"own_score": None, "failures": [], "grader": {"rating": None, "missed": []}, "issues": []}
            path.write_text("```json\n" + json.dumps(empty | entries[e["execution_id"]]) + "\n```\n")
        held = [e["execution_id"] for e in unit["executions"]]
        summary = {"realism": []} | block | {"configuration": unit["configuration"], "attempts": held}
        (out / ra_common.summary_path(index, unit)).write_text("```json\n" + json.dumps(summary) + "\n```\n")


@pytest.mark.skipif(not (GENERATOR / "cases/ra-a0f36a11" / generate.LOCAL_INPUTS).is_dir(), reason="no local inputs")
def test_the_group_check_passes_a_group_whose_analyses_are_valid(tmp_path: Path) -> None:
    """Trials on beast (2026-10-20): with `raw` linked into the copy, every cited run file resolved
    outside it, so valid analyses read as invalid and the group check scored 0.0."""
    from ge_core.run_plugins import copy_skill, plugin

    case, found = GENERATOR / "cases/ra-a0f36a11", plugin("run-analysis", GENERATOR.parents[2])
    bundle = json.loads(json.dumps(BUNDLE))
    bundle["agent"] |= {
        "home": str(tmp_path / "home"),
        "skills_dir": str(tmp_path / "skills"),
        "python": sys.executable,
    }
    copy_skill(found, tmp_path / "skills" / found.skill.name)
    out = Path(generate.report_dir(bundle, found))
    scripts = tmp_path / "skills" / found.skill.name / "scripts"
    facts = generate.case_facts(case)
    target = [
        a for i in facts["target_ids"] for a in found.manifest.instruction.target[facts["target"]].format(id=i).split()
    ]
    subprocess.run([sys.executable, scripts / "ra_fetch.py", *target, "--recorded", case / generate.LOCAL_INPUTS,
                    "--out", out, "--json"], check=True, capture_output=True)  # fmt: skip
    # As the first step's setup does: the plan writes the briefs before any agent works.
    subprocess.run([sys.executable, scripts / "ra_plan.py", "--out", out, "--json"], check=True, capture_output=True)
    with tarfile.open(case / generate.REPORT) as tar:
        tar.extractall(out, filter="data")
    upgrade_recorded_analyses(out)
    logs = tmp_path / "logs"
    script = generate.helper_check_sh(bundle, found, "helper-1.md").replace("/logs/verifier", str(logs))
    script = re.sub(r"^run_as=.*$", 'run_as=""', script, flags=re.M)  # no second user on this machine
    subprocess.run(["bash", "-c", script], check=True)
    assert json.loads((logs / "reward.json").read_text()) == {"reward": 1.0}


def test_a_group_check_never_writes_through_a_link_the_analyst_planted(tmp_path: Path) -> None:
    """Review (security, PR 1125): the check writes as root, so a link the analyst left at a log
    file must not carry that write elsewhere; the files are replaced, never followed."""
    from ge_core.run_plugins import plugin

    found = plugin("run-analysis", GENERATOR.parents[2])
    bundle = json.loads(json.dumps(BUNDLE))
    bundle["agent"] |= {"home": str(tmp_path / "home"), "skills_dir": str(tmp_path / "skills"),
                        "python": sys.executable}  # fmt: skip
    logs, victim = tmp_path / "logs", tmp_path / "victim"
    logs.mkdir()
    victim.write_text("keep")
    (logs / "plan.json").symlink_to(victim)
    (logs / "reward.json").symlink_to(victim)
    script = generate.helper_check_sh(bundle, found, "helper-1.md").replace("/logs/verifier", str(logs))
    script = re.sub(r"^run_as=.*$", 'run_as=""', script, flags=re.M)  # no second user on this machine
    subprocess.run(["bash", "-c", script], capture_output=True)
    assert victim.read_text() == "keep"
    assert not (logs / "reward.json").is_symlink()
    assert json.loads((logs / "reward.json").read_text()) == {"reward": 0.0}


#: Cases with their inputs written locally by snapshot.py, whose plan can be run again here.
STAGED = sorted(p.parent for p in (GENERATOR / "cases").glob(f"*/{generate.LOCAL_INPUTS}"))


@pytest.mark.parametrize("case", STAGED, ids=[p.name for p in STAGED])
def test_each_cases_steps_are_the_skills_plan_for_its_inputs_now(case: Path) -> None:
    """Review (Sonnet, 2026-10-20): the steps come from a recorded plan.json while a trial runs
    the live plan, so a skill change to its grouping must fail here until the case is replanned."""
    from ge_core.run_plugins import plugin

    found = plugin("run-analysis", GENERATOR.parents[2])
    live = _snapshot_module().plan_facts(found, generate.case_facts(case), case / generate.LOCAL_INPUTS)
    stamps = {"plan_producer": f"run-analysis@{found.version}", "plan_inputs": generate.pointer_manifest(case)}
    assert live | stamps == generate.load_plan(case), f"replan it: snapshot.py --replan {case}"


def test_an_empty_report_fails_the_plugins_own_check(tmp_path: Path) -> None:
    """The nop agent: nothing written, so the restore runs and finish reports what is missing."""
    cases = sorted(p.parent for p in (GENERATOR / "cases").glob(f"*/{generate.LOCAL_INPUTS}"))
    if not cases:
        pytest.skip("no case has its inputs written locally (snapshot.py)")
    found, skill, inputs, order = _staged(tmp_path, cases[0])
    (tmp_path / "analysis").mkdir()
    collect_report.collect(found.folder / "plugin.toml", skill, inputs, order, tmp_path / "analysis", tmp_path / "a")
    assert json.loads((tmp_path / "a" / "check.json").read_text())["passed"] is False


# --- committed tasks ------------------------------------------------------------------------


def test_the_committed_evals_match_a_fresh_regeneration(tmp_path: Path) -> None:
    """The committed tasks are exactly what generate.py writes now."""
    assert generate.main(["--out", str(tmp_path)]) == 0
    committed = generate.OUT

    def tracked(root: Path) -> list[Path]:
        """The files under *root* git keeps: not the inputs copied in for local runs."""
        found = (p.relative_to(root) for p in root.rglob("*") if p.is_file()) if root.is_dir() else ()
        return sorted(p for p in found if p.parts[1:3] != ("environment", generate.LOCAL_INPUTS))

    fresh, held = tracked(tmp_path), tracked(committed)
    assert fresh == held
    for rel in fresh:
        assert (tmp_path / rel).read_bytes() == (committed / rel).read_bytes(), rel


def test_recorded_cases_keep_inputs_outside_replaceable_skills() -> None:
    """Recorded case instructions and collectors read inputs outside Harbor's skill overlay."""
    bundle, shared = generate.load_bundle(GENERATOR / "bundle.toml")
    found = generate.plugin("run-analysis", generate.PACKAGE.parent)
    inputs = f"{bundle['agent']['eval_dir']}/{found.inputs.folder}"
    for folder in sorted(generate.CASES.iterdir()):
        if not (folder / "case.toml").is_file():
            continue
        case = generate.load_case(folder, found)
        plan = generate.load_plan(folder)
        setup = generate.setup_sh(bundle, found, case, plan)
        task = tomllib.loads(generate.task_toml(bundle, shared, found, case, False, False, generate.steps(plan)))
        assert f"--recorded {inputs}" in setup
        assert f"--inputs {inputs}" in task["steps"][-1]["verifier"]["collect"][0]["command"]
    assert f"COPY inputs/ {inputs}/" in generate.agent_dockerfile(bundle, shared, found)


def test_recorded_case_build_hosts_are_unique() -> None:
    """The real shared and plugin host lists produce a valid deduplicated allowlist."""
    bundle, shared = generate.load_bundle(GENERATOR / "bundle.toml")
    found = generate.plugin("run-analysis", generate.PACKAGE.parent)
    folder = next(p for p in sorted(generate.CASES.iterdir()) if (p / "case.toml").is_file())
    case = generate.load_case(folder, found)
    layout = generate.steps(generate.load_plan(folder))
    task = tomllib.loads(generate.task_toml(bundle, shared, found, case, False, False, layout))
    hosts = task["metadata"]["ge"]["build_network"]["allowed_hosts"]
    assert len(hosts) == len(set(hosts))


def test_a_failed_analysis_snapshots_its_target_without_an_oracle() -> None:
    """A run whose analysis failed (2f4c470b) still gives a case to measure the next
    analyst on; only a report named with `--report` must exist."""
    from types import SimpleNamespace

    snapshot = _snapshot_module()
    failed = SimpleNamespace(analysis_id="2f4c470b", manifest_digest=None)
    ready = SimpleNamespace(analysis_id="183ea869", manifest_digest="sha256:" + "0" * 64)

    assert snapshot.replayed(failed, required=False) is None
    assert snapshot.replayed(ready, required=False) is ready
    with pytest.raises(SystemExit, match="recorded no report"):
        snapshot.replayed(failed, required=True)


def test_the_input_bound_group_check_carries_its_skip_mark():
    """Review (PR 1139): a helper inserted under the mark took it, so the test ran without inputs."""
    marks = getattr(test_the_group_check_passes_a_group_whose_analyses_are_valid, "pytestmark", [])
    assert [m.name for m in marks] == ["skipif"]


def test_the_eval_collector_refuses_a_report_past_the_apps_entry_limit(tmp_path: Path) -> None:
    """Review (PR 1139): the app counts a report's files and folders against its entry limit, so
    the eval hook does too and cannot score a report the app would refuse."""
    files = [Path("sections/g/a.md"), Path("sections/g/b.md")]
    for rel in files:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x")
    limits = generate.report_limits() | {"max_entries": 3}
    assert generate.report_limits()["max_entries"] == plugin_exec.MAX_BUNDLE_ENTRIES
    assert collect_report.too_large(tmp_path, files, limits) == "the report holds more than 3 entries"


def test_no_cases_own_rows_reward_cost_or_token_use() -> None:
    """Review (Devin, PR B): the shared rubric's cost-or-time hazard penalizes usage talk, so no
    case's own rows may award credit for explaining a run's cost or tokens."""
    rows = {
        f"{case.parent.name}/{name}": row
        for case in sorted((GENERATOR / "cases").glob(f"*/{generate.CASE_CRITERIA}"))
        for name, row in tomllib.loads(case.read_text(encoding="utf-8")).items()
    }
    assert [name for name, row in rows.items() if re.search(r"\b(cost|tokens?)\b", row["description"], re.I)] == []


def test_the_diagnosis_judges_key_shows_what_a_grader_applied_never_whether_it_was_right() -> None:
    """Review (Devin, PR B): for `grade_details.json` the key holds the grader's rationale, so the
    judge prompt and the key itself must not present it as the right answer."""
    key = generate.hidden_criteria_md({"raw/e/verifier/grade_details.json": ["The memo omits the cap."]})
    prompt = " ".join((GENERATOR / "rubric" / "prompts" / "diagnosis.md").read_text(encoding="utf-8").split())
    for text in (" ".join(key.split()), prompt):
        assert "never whether it was right" in text or "never shows whether the grader was right" in text


def test_the_digest_covers_every_shared_component_plugin_toml_names(tmp_path):
    """An edit to each component in `[skill] shared` moves the digest, the first as well as the last;
    none is named in se.toml itself."""
    se = tomllib.loads((GENERATOR.parents[1] / "se.toml").read_text())
    plugin = tmp_path / "packages" / "plugins" / "run-analysis"
    for path in ("src/x", "evals/generator/y", "../shared/a/m", "../shared/b/n"):
        (plugin / path).parent.mkdir(parents=True, exist_ok=True)
        (plugin / path).write_text("v1")
    (plugin / "plugin.toml").write_text('[skill]\nshared = ["a", "b"]\n')

    def digest() -> str:
        """The pipeline digest of the tree under tmp_path."""
        run = subprocess.run(se["pipeline"]["digest_command"], cwd=tmp_path, capture_output=True, text=True)
        return run.stdout

    before = digest()
    for component in ("../shared/a/m", "../shared/b/n"):
        (plugin / component).write_text("v2")
        after = digest()
        assert before and after and after != before, component
        before = after
