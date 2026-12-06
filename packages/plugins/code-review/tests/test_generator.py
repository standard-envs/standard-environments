"""The code-review team evals: generator.py writes them, the committed ones stay current.

Fixtures are the shapes production holds: a case folder as generator/cases/<slug>/ (case.toml
with full commit ids, golden.json as the pull-request miner writes it, intent.md), a source
repository whose history holds the base and head commits, and the shipped skills in src/.
"""

import json
import os
import re
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

import pytest
from ge_core.harbor.reward_details import parse_reward_details
from ge_core.pinned_clis import Artifact, PinnedCli
from ge_core.plugin_script import load

PACKAGE = Path(__file__).resolve().parents[1]
GENERATOR = PACKAGE / "generator"
SECRET = "the cache key ignores the tenant id"
GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}  # fmt: skip


GEN = load(GENERATOR / "generate.py")
COLLECT = load(GENERATOR / "team" / "collect_findings.py")
FINISH = load(GENERATOR / "rubric" / "finish.py")
BUNDLE = tomllib.loads((GENERATOR / "bundle.toml").read_text())
AGGREGATE = GEN.SKILLS / "review-orchestrator" / "scripts" / "aggregate.py"


def _git(repo: Path, *args: str) -> str:
    """Run git with no user config and a fixed identity; returns stdout."""
    done = subprocess.run(["git", "-C", str(repo), *args], env=GIT_ENV, check=True,
                          capture_output=True, text=True)  # fmt: skip
    return done.stdout.strip()


@pytest.fixture
def source(tmp_path) -> tuple[Path, str, str]:
    """A repository with a base and a head commit; head adds a cache with a known flaw."""
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_text("def get(key):\n    return STORE[key]\n")
    (repo / "okf").mkdir()
    (repo / "okf" / "note.md").write_text("an excluded note\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "cache.py").write_text("".join(f"line_{n} = {n}\n" for n in range(1, 21)))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "head")
    return repo, base, _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def case_dir(tmp_path, source) -> Path:
    """One case folder in the shape of generator/cases/<slug>/."""
    _, base, head = source
    folder = tmp_path / "cases" / "ge-x001"
    folder.mkdir(parents=True)
    (folder / "case.toml").write_text(f'pr = 1\nset = "dev"\nbase = "{base}"\nhead = "{head}"\n')
    comments = [{"id": f"pr-1-g0{n}", "title": f"Issue {n}", "comment": f"{SECRET} ({n})",
                 "severity": sev, "severity_from": "the bot's mark", "category": None,
                 "file": "cache.py", "line_start": n, "line_end": n + 1, "bot": "b",
                 "owner_reply": "> agreed"} for n, sev in ((3, "High"), (7, "Medium"))]  # fmt: skip
    golden = {"schema_version": 1, "pr": 1, "pr_title": "t", "commit": head,
              "comments": comments, "not_accepted": []}  # fmt: skip
    (folder / "golden.json").write_text(json.dumps(golden))
    (folder / "intent.md").write_text("Add a cache in front of the store.\n")
    return folder


def _generate(tmp_path: Path, case_dir: Path, source: Path, out: Path, archives: Path | None):
    """Write the case's team task; returns it and its rubric rows."""
    case, golden, intent = GEN.load_case(case_dir)
    rows = GEN.rubric_rows(case, BUNDLE, golden)
    work = tmp_path / "work"
    task = GEN.write_team_task(case=case, bundle=BUNDLE, rows=rows, intent=intent, out=out,
                               work=work, archives=archives, source=source)  # fmt: skip
    return task, rows


@pytest.fixture
def made(tmp_path, case_dir, source):
    """A task built the way a new case is: from the source repository's history."""
    task, rows = _generate(tmp_path, case_dir, source[0], tmp_path / "out", None)
    return task, tmp_path / "work" / "ge-x001" / GEN.REPO_DIR, rows


def test_a_new_case_is_exported_from_history_without_excluded_paths(made):
    """A new case is base then head from history, less exclude.txt, plus the rules file."""
    _, repo, _ = made
    files = _git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert "cache.py" in files and "app.py" in files and "CODING_STANDARDS.md" in files
    assert not any(f.startswith("okf/") for f in files)
    assert _git(repo, "log", "--format=%s").splitlines() == ["head", "base"]


def test_the_compliance_reviewer_looks_for_the_rules_file_every_case_ships():
    """A case's rules file must carry a name the compliance skill searches for, or that
    reviewer audits against no rules at all."""
    skill = (PACKAGE / "src/plugin/skills/review-compliance/SKILL.md").read_text()
    searched = re.search(r"Find every (.+?) in the repository", skill).group(1)
    assert f"`{GEN.snapshot.RULES_NAME}`" in searched


def test_a_new_case_never_carries_this_plugins_answer_keys_or_evals(tmp_path, case_dir):
    """A case exported after this package landed must not hand the reviewers other cases'
    golden comments, judge files or baked evals."""
    repo, base, _ = (tmp_path / "source", *_commits(case_dir))
    leaks = ["packages/plugins/code-review/generator/cases/ge-x9/golden.json",
             "packages/plugins/code-review/evals/team-tasks/ge-x9/task.toml"]  # fmt: skip
    for rel in leaks:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("golden\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "later")
    head = _git(repo, "rev-parse", "HEAD")
    (case_dir / "case.toml").write_text(f'pr = 1\nset = "dev"\nbase = "{base}"\nhead = "{head}"\n')
    _generate(tmp_path, case_dir, repo, tmp_path / "out", None)
    files = _git(
        tmp_path / "work" / "ge-x001" / GEN.REPO_DIR, "ls-tree", "-r", "--name-only", "HEAD"
    )
    assert not [rel for rel in leaks if rel in files.splitlines()]


def _commits(case_dir: Path) -> tuple[str, str]:
    """The case's base and head commit ids."""
    row = tomllib.loads((case_dir / "case.toml").read_text())
    return row["base"], row["head"]


def test_a_published_case_rebuilds_from_its_archive_byte_for_byte(tmp_path, made, case_dir):
    """The committed archive is the frozen input: a regeneration never changes the code, even
    with the source repository gone."""
    task, _, _ = made
    before = (task / "environment" / "repo.tar.gz").read_bytes()
    again, _ = _generate(tmp_path, case_dir, tmp_path / "gone", tmp_path / "out2", task.parent)
    assert (again / "environment" / "repo.tar.gz").read_bytes() == before


def test_the_team_runs_as_seven_reviewer_steps_then_the_graded_validator(made):
    """Seven reviewer steps, then the validator graded in a separate verifier."""
    task, _, _ = made
    conf = tomllib.loads((task / "task.toml").read_text())
    assert [s["name"] for s in conf["steps"]] == [*GEN.REVIEWERS, "validator"]
    assert conf["multi_step_reward_strategy"] == "final"
    assert conf["steps"][-1]["verifier"]["environment_mode"] == "separate"
    assert not (task / "tests").exists()  # a shared verifier would upload it to the agent
    baked = task / "environment" / "skills" / "review-orchestrator" / "SKILL.md"
    assert baked.read_text() == (GEN.SKILLS / "review-orchestrator" / "SKILL.md").read_text()


def test_reviewer_steps_check_in_the_agent_container_and_only_the_grader_is_separate(made):
    """Reviewer checks run shared, no container per step; only the grader is separate."""
    task, _, _ = made
    data = tomllib.loads((task / "task.toml").read_text())
    assert data["verifier"]["environment_mode"] == "shared"
    *reviewers, validator = data["steps"]
    for step in reviewers:
        r = step["name"]
        assert "verifier" not in step
        assert not (task / "steps" / r / "tests" / "Dockerfile").exists()
        check = (task / "steps" / r / "tests" / "test.sh").read_text()
        assert f"/findings.{r}.json" in check and "/logs/artifacts/" not in check
    assert validator["verifier"]["environment_mode"] == "separate"


def test_a_trial_regrades_with_or_without_container_records(made):
    """Harbor replays recorded container state, or keeps the steps' recorded verdicts."""
    from ge_core.harbor.regrade_policy import harbor_regrade_refusal

    task, _, _ = made
    text = (task / "task.toml").read_text()
    names = [s["name"] for s in tomllib.loads(text)["steps"]]

    def payload(kept: bool) -> dict:
        """A result.json shaped as Harbor writes it (a local Oracle run of ge-d02, 2026-10-15)."""
        record = {"path": "steps/{}/state", "entries": 6, "deleted": 0, "bytes": 426, "error": None}
        return {"agent_result": None, "step_results": [
            {"step_name": n, "container_state": {**record, "path": record["path"].format(n)}
             if kept else None} for n in names]}  # fmt: skip

    assert harbor_regrade_refusal(text, payload(kept=True)) is None
    assert harbor_regrade_refusal(text, payload(kept=False)) is None


def test_no_golden_text_reaches_any_agent_step(made):
    """The golden comments appear only in the separate grader's files."""
    task, _, _ = made
    graded = task / "steps" / "validator" / "tests"
    agent_side = [p for p in task.rglob("*") if p.is_file() and p.suffix not in (".gz", ".whl")
                  and graded not in p.parents and "solution" not in p.parts]  # fmt: skip
    for path in agent_side:
        assert SECRET not in path.read_text(errors="replace"), path
    assert SECRET in (graded / "rubric" / "recall" / "judge.toml").read_text()


def test_the_oracle_survives_the_real_aggregator_and_the_grader_sees_every_issue(made, tmp_path):
    """The Oracle's findings reach the grader through first-pass and finalize."""
    task, repo, rows = made
    out, artifacts = tmp_path / "review", tmp_path / "artifacts"
    out.mkdir()
    for r in GEN.REVIEWERS:
        lane = task / "steps" / r / "solution" / f"findings.{r}.json"
        (out / lane.name).write_text(lane.read_text())
    line = next(ln for ln in (task / "steps/validator/workdir/setup.sh").read_text().splitlines()
                if "first-pass" in ln)  # fmt: skip
    argv = line.split()[2:]
    argv[argv.index("--out") + 1] = str(out)
    subprocess.run([sys.executable, "-I", str(AGGREGATE), *argv], cwd=repo, check=True)
    given = json.loads((out / "validator-input.json").read_text())["findings"]
    verdicts = [{"id": f["id"], "verdict": "upheld", "reason": "oracle"} for f in given]
    (out / "validation.json").write_text(json.dumps({"verdicts": verdicts}))
    assert COLLECT.collect(GEN.SKILLS, out, artifacts) == len(rows)
    assert any(SECRET in f["body"] for f in json.loads((artifacts / "findings.json").read_text()))


def test_the_oracle_states_each_issue_at_its_reviewed_severity(made):
    """An LLM judge grades severity, so the oracle keeps each golden issue's own: the most severe
    of the comments folded into it, on the reviewers' P0-P3 scale."""
    _, repo, _ = made
    comments = [{"id": f"pr-1-g0{n}", "title": f"Issue {n}", "comment": f"defect {n}",
                 "severity": sev, "file": "cache.py", "line_start": n + 2, "line_end": n + 2}
                for n, sev in ((1, "High"), (2, "Medium"), (3, "Low"))]  # fmt: skip
    comments.append({**comments[2], "id": "pr-1-g04", "same_as": "pr-1-g03", "severity": "Medium"})
    golden = {"comments": comments}
    rows = GEN.rubric_rows({}, BUNDLE, golden)

    lane = GEN.oracle_lane(rows, repo, "HEAD~1", "HEAD")

    assert [f["severity"] for f in lane["findings"]] == ["P1", "P2", "P2"]


def test_a_hidden_duplicate_does_not_raise_the_oracle_level(made):
    """A same_as comment on a file the snapshot strips is not graded, so its severity does not
    raise the oracle level of the issue it repeats."""
    _, repo, _ = made
    kept = {"id": "pr-1-g01", "title": "Issue", "comment": "defect", "severity": "Medium",
            "file": "cache.py", "line_start": 3, "line_end": 3}  # fmt: skip
    hidden = {**kept, "id": "pr-1-g02", "same_as": "pr-1-g01", "severity": "High",
              "file": "okf/note.md"}  # fmt: skip
    rows = GEN.rubric_rows({}, BUNDLE, {"comments": [kept, hidden]}, visible="cache.py".__eq__)

    lane = GEN.oracle_lane(rows, repo, "HEAD~1", "HEAD")

    assert [f["severity"] for f in lane["findings"]] == ["P2"]


def test_a_severity_level_off_the_reviewers_scale_is_refused():
    """The oracle states each issue on the reviewers' P0-P3 scale, so a bundle level outside it
    stops generation instead of writing a finding the aggregator would reject."""
    bundle = {**BUNDLE, "severity": {"High": {"weight": 2.0, "level": "p1"}}}
    comment = {"id": "pr-1-g01", "title": "Issue", "comment": "defect", "severity": "High",
               "file": "cache.py", "line_start": 3, "line_end": 3}  # fmt: skip

    with pytest.raises(GEN.GenerationError, match="not in"):
        GEN.rubric_rows({}, bundle, {"comments": [comment]})


def test_the_oracle_places_each_issue_at_its_own_lines(made, tmp_path):
    """Two golden issues on one line (ge-d11's pr-703-g02 and g05) are both placed there, and
    both reach the grader through the real aggregator."""
    _, repo, _ = made
    comments = [{"id": f"pr-1-g0{n}", "title": f"Issue {n}", "comment": f"defect {n}",
                 "severity": "High", "file": "cache.py", "line_start": 3, "line_end": 3}
                for n in (1, 2)]  # fmt: skip
    golden = {"comments": comments}
    rows = GEN.rubric_rows({}, BUNDLE, golden)

    lane = GEN.oracle_lane(rows, repo, "HEAD~1", "HEAD")

    assert [(f["line_start"], f["line_end"]) for f in lane["findings"]] == [(3, 3), (3, 3)]
    out, artifacts = tmp_path / "review", tmp_path / "artifacts"
    out.mkdir()
    for r in GEN.REVIEWERS:
        doc = lane if r == lane["reviewer"] else {"schema_version": 1, "reviewer": r,
                                                  "findings": []}  # fmt: skip
        (out / f"findings.{r}.json").write_text(json.dumps(doc))
    first_pass = ["first-pass", "--out", str(out), "--repo", str(repo), "--base", "HEAD~1",
                  "--head", "HEAD"]  # fmt: skip
    subprocess.run([sys.executable, "-I", str(AGGREGATE), *first_pass], check=True)
    given = json.loads((out / "validator-input.json").read_text())["findings"]
    verdicts = [{"id": f["id"], "verdict": "upheld", "reason": "oracle"} for f in given]
    (out / "validation.json").write_text(json.dumps({"verdicts": verdicts}))
    assert COLLECT.collect(GEN.SKILLS, out, artifacts) == 2


def test_a_team_harbor_says_did_not_finish_still_hands_over_its_findings(tmp_path, monkeypatch):
    """Production posts the review it rebuilds after a timeout (`run-review.sh`), so the hook
    ignores the agent error the pinned Harbor names and hands over what finalize wrote."""
    from harbor.constants import AGENT_EXCEPTION_ENV

    out, artifacts = tmp_path / "review", tmp_path / "artifacts"
    out.mkdir()
    finding = {"file": "cache.py", "line_start": 3, "line_end": 3, "severity": "P1",
               "title": "Issue", "description": "defect"}  # fmt: skip

    def finalize(argv, check):
        """The aggregator's finalize, which writes the final findings file."""
        (out / "findings.json").write_text(json.dumps({"findings": [finding]}))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(COLLECT.subprocess, "run", finalize)
    monkeypatch.setenv(AGENT_EXCEPTION_ENV, "AgentTimeoutError")
    assert COLLECT.collect(GEN.SKILLS, out, artifacts) == 1
    assert json.loads((artifacts / "findings.json").read_text())[0]["severity"] == "high"


def test_a_team_that_writes_nothing_scores_zero_with_no_judge_call(made, tmp_path):
    """No findings scores 0.0 without calling the judge."""
    task, _, _ = made
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "findings.json").write_text("[]")
    called = []
    code = FINISH.finish(artifacts, task / "steps/validator/tests", tmp_path / "v", tmp_path / "w",
                         judge=lambda *a: called.append(a))  # fmt: skip
    assert code == 0 and not called
    assert json.loads((tmp_path / "v" / "reward.json").read_text())["reward"] == 0.0
    details = json.loads((tmp_path / "v" / "reward-details.json").read_text())
    assert details["recall"]["criteria"] == [] and details["recall"]["note"]
    assert parse_reward_details(details) == []


def test_the_judges_details_reach_the_platform_unwrapped(made, tmp_path):
    """reward-details.json is Reward Kit's own document, so the platform lists each criterion."""
    task, _, _ = made
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "findings.json").write_text(json.dumps([{"body": "a bug"}]))
    criteria = [{"id": "k01", "name": "k01", "value": 1, "raw": "yes", "weight": 2.0,
                 "reasoning": "same issue"},
                {"id": "k02", "name": "k02", "value": 0, "raw": "no", "weight": 1.0,
                 "reasoning": "not found"}]  # fmt: skip

    def judge(_rubric: Path, _workspace: Path, output: Path) -> None:
        """Write what Reward Kit writes: the scores and the per-criterion details."""
        output.write_text(json.dumps({"recall": 0.5}))
        details = {"recall": {"status": "scored", "score": 0.5, "criteria": criteria,
                              "kind": "agent", "attempts": 1}}  # fmt: skip
        output.with_name("reward-details.json").write_text(json.dumps(details))

    code = FINISH.finish(artifacts, task / "steps/validator/tests", tmp_path / "v", tmp_path / "w",
                         judge=judge)  # fmt: skip
    assert code == 0
    details = json.loads((tmp_path / "v" / "reward-details.json").read_text())
    assert [c["name"] for c in details["recall"]["criteria"]] == ["k01", "k02"]
    # The platform's own reader ingests it: one row per criterion, nothing wrapped.
    rows = parse_reward_details(details)
    assert [(r.dimension, r.criterion_id, r.score) for r in rows] == [
        ("recall", "k01", 1.0),
        ("recall", "k02", 0.0),
    ]


def test_an_intent_that_gives_the_answer_away_is_refused(tmp_path, case_dir, source):
    """An intent naming the PR or the bug fails generation."""
    (case_dir / "intent.md").write_text("Fix the bug from PR #12.\n")
    # The shipped llm_judge table names the real cases, which this cases folder does not hold.
    bundle = tmp_path / "bundle.toml"
    shipped = (GENERATOR / "bundle.toml").read_text()
    bundle.write_text(re.sub(r"(?m)^cases = \[.*\]$", "cases = []", shipped))
    args = type("A", (), {"bundle": bundle, "cases": case_dir.parent,
                          "only": [], "out": tmp_path / "o", "work": tmp_path / "w",
                          "archives": None})()  # fmt: skip
    with pytest.raises(GEN.GenerationError, match="fails its lint"):
        GEN.generate(args)


def test_a_sealed_test_case_is_refused(case_dir):
    """A test-set case not listed as unsealed is refused."""
    case, _, _ = GEN.load_case(case_dir)
    with pytest.raises(GEN.GenerationError, match="sealed"):
        GEN.check_sealing({**case, "set": "test"}, BUNDLE)


def test_the_committed_evals_match_a_fresh_regeneration(tmp_path):
    """A prompt edit that skipped the regeneration fails here: the committed tasks must be what
    generator/generate.py writes from the package's skills and case folders today."""
    out = tmp_path / "team-tasks"
    assert GEN.main(["--out", str(out), "--work", str(tmp_path / "work")]) == 0
    committed = PACKAGE / "evals" / "team-tasks"

    def tree(root: Path) -> dict[str, bytes]:
        """Every file under root by relative path."""
        return {p.relative_to(root).as_posix(): p.read_bytes()
                for p in sorted(root.rglob("*")) if p.is_file()}  # fmt: skip

    fresh, kept = tree(out), tree(committed)
    stale = sorted(k for k in fresh.keys() | kept.keys() if fresh.get(k) != kept.get(k))
    assert not stale, f"run generator/generate.py; stale: {stale[:5]}"
    with tarfile.open(committed / "ge-x766" / "environment" / "repo.tar.gz") as tar:
        assert "repo/.git/index" not in tar.getnames()


def test_the_grader_pins_rewardkit_and_binds_the_age_date():
    """Harbor reads a bare --exclude-newer date as a package. The date stays on the flag, and
    the vendored wheel is installed as name[all]==version."""
    from harbor.lint.task import _commands, _lines, _packages, _unpinned

    text = GEN.grader_dockerfile(BUNDLE)
    flagged = [
        package
        for _, logical in _lines(text)
        for command, _sep in _commands(logical)
        for package in _packages(command)
        if _unpinned(package)
    ]
    assert flagged == []
    assert "harbor-rewardkit[all]==0.1.8" in text
    assert "--exclude-newer=2026-09-24" in text


@pytest.mark.parametrize(("machine", "build"), [("x86_64", "x64"), ("aarch64", "arm64")])
def test_the_grader_installs_the_pinned_agy_build_for_its_machine(
    tmp_path, monkeypatch, machine, build
):
    """The installer picks the build pinned for the image's machine, so an arm64 image never
    gets the x64 agy."""
    import hashlib
    import io
    import platform
    import urllib.request

    gen = load(GENERATOR / "generate.py")
    tars = {}
    for name in ("x64", "arm64"):
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as tar:
            body = f"agy {name}".encode()
            info = tarfile.TarInfo("antigravity")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        tars[f"https://example.test/{name}.tar.gz"] = payload.getvalue()
    row = PinnedCli(
        name="agy",
        version="1.2.14",
        artifacts={
            target: Artifact(
                url=f"https://example.test/{name}.tar.gz",
                digest="sha256:"
                + hashlib.sha256(tars[f"https://example.test/{name}.tar.gz"]).hexdigest(),
                member="antigravity",
            )
            for target, name in (("linux-x86_64", "x64"), ("linux-arm64", "arm64"))
        },
    )
    script = gen.install_agy_py(row)
    dest = tmp_path / "agy"
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout: io.BytesIO(tars[request.full_url])
    )

    exec(compile(script.replace("/usr/local/bin/agy", str(dest)), "install_agy", "exec"))

    assert dest.read_bytes() == f"agy {build}".encode()


def test_the_grader_refuses_an_agy_download_that_does_not_match_its_digest(tmp_path, monkeypatch):
    """A download whose bytes do not hash to the pinned digest stops the image build."""
    import io
    import platform
    import urllib.request

    gen = load(GENERATOR / "generate.py")
    row = PinnedCli(
        name="agy",
        version="1.2.14",
        artifacts={
            "linux-x86_64": Artifact(
                url="https://example.test/x64.tar.gz",
                digest="sha256:" + "0" * 64,
                member="antigravity",
            )
        },
    )
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"x"))

    with pytest.raises(SystemExit, match="digest"):
        exec(compile(gen.install_agy_py(row), "install_agy", "exec"))


@pytest.mark.parametrize(
    ("machine", "release"),
    [("x86_64", "linux_x64"), ("amd64", "linux_x64"), ("aarch64", "linux_arm64")],
)
def test_the_shipped_agy_pins_fetch_the_release_built_for_each_machine(
    monkeypatch, machine, release
):
    """The real platform pins, not a fixture: each machine fetches its own arch's release asset."""
    import platform
    import urllib.request

    agy = GEN.JUDGE_CLIS["agy"]
    fetched: list[str] = []

    def urlopen(request, timeout):
        """Record the asked URL and stop before any download."""
        fetched.append(request.full_url)
        raise ConnectionAbortedError

    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    script = load(GENERATOR / "generate.py").install_agy_py()
    with pytest.raises(ConnectionAbortedError):
        exec(compile(script, "install_agy", "exec"))

    version = agy.version
    assert fetched == [
        "https://github.com/google-antigravity/antigravity-cli/releases/download/"
        f"{version}/agy_cli_{release}.tar.gz"
    ]
    digests = [
        build.digest for target, build in agy.artifacts.items() if target.startswith("linux-")
    ]
    assert len(set(digests)) == len(digests)
    assert all(re.fullmatch(r"sha256:[0-9a-f]{64}", digest) for digest in digests)


def test_install_agy_py_sends_the_pinned_client_name(monkeypatch):
    """install_agy.py sends the same explicit client name as pinned_clis, never Python-urllib."""
    import platform
    import urllib.request

    from ge_core import pinned_clis

    sent: list[object] = []

    def urlopen(request, timeout):
        """Record the request and stop before any network call."""
        sent.append(request)
        raise ConnectionAbortedError

    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    script = load(GENERATOR / "generate.py").install_agy_py()
    with pytest.raises(ConnectionAbortedError):
        exec(compile(script, "install_agy", "exec"))

    (request,) = sent
    assert isinstance(request, urllib.request.Request)
    assert request.get_header("User-agent") == pinned_clis.USER_AGENT


def test_every_committed_grader_bakes_its_judge_clis_at_the_platform_pin():
    """Harbor holds a CLI judge to packages/ge-core/src/ge_core/pinned_clis.toml; a grader's network
    cannot fetch an upgrade, so an older baked CLI relies on the runner staging the pinned one."""
    from ge_core.pinned_clis import PINNED_CLIS

    want = {
        row.name: row.version for row in PINNED_CLIS if row.name in ("claude-code", "codex", "agy")
    }
    plugins = PACKAGE.parent
    graders = [path for path in sorted(plugins.glob("*/evals/**/tests/Dockerfile"))
               if "@anthropic-ai/claude-code@" in path.read_text()]  # fmt: skip
    assert {path.relative_to(plugins).parts[0] for path in graders} == {
        "alert-triage", "benchmark-builder", "code-review", "run-analysis"}  # fmt: skip
    for path in graders:
        found = re.search(r"@anthropic-ai/claude-code@(\S+) @openai/codex@(\S+)", path.read_text())
        assert found and found.groups() == (want["claude-code"], want["codex"]), path
        agy = (path.parent / "vendor" / "install_agy.py").read_text()
        assert agy.startswith(f'"""Install agy {want["agy"]},'), path


@pytest.fixture
def judged(made):
    """The case's -llm-judge copy, written beside its team task."""
    task, _, rows = made
    case, _, _ = GEN.load_case(task.parents[1] / "cases" / "ge-x001")
    return GEN.write_llm_judge_task(task, case=case, bundle=BUNDLE, rows=rows), rows


def test_an_llm_judge_task_keeps_the_team_and_grades_on_scales_summing_to_one(made, judged):
    """<slug>-llm-judge runs the same steps, graded on the bundle's 1-5 scales at their weights."""
    task, _, _ = made
    copy, rows = judged
    assert copy.name == "ge-x001-llm-judge"
    conf = tomllib.loads((copy / "task.toml").read_text())
    assert conf["task"]["name"].endswith("/ge-x001-llm-judge")
    assert [s["name"] for s in conf["steps"]] == [
        s["name"] for s in tomllib.loads((task / "task.toml").read_text())["steps"]
    ]
    tests = copy / "steps/validator/tests"
    assert [p.name for p in (tests / "rubric").iterdir()] == ["review"]
    judge = tomllib.loads((tests / "rubric/review/judge.toml").read_text())
    scales = {s["name"]: s["weight"] for s in BUNDLE["llm_judge"]["scale"]}
    assert {c["name"]: c["weight"] for c in judge["criterion"]} == scales
    assert all(c["type"] == "likert" and c["points"] == 5 for c in judge["criterion"])
    # The judge rates severity itself, so it is shown each row without the oracle's level.
    known = json.loads((tests / "workspace/known_issues.json").read_text())
    assert known == [{k: v for k, v in r.items() if k != "level"} for r in rows]
    # The answers sit only in the grader's folder, never where an agent step can read them.
    graded = copy / "steps" / "validator" / "tests"
    agent_side = [p for p in copy.rglob("*") if p.is_file() and p.suffix not in (".gz", ".whl")
                  and graded not in p.parents and "solution" not in p.parts]  # fmt: skip
    assert not [p for p in agent_side if SECRET in p.read_text(errors="replace")]


def test_an_empty_review_on_an_llm_judge_task_scores_zero_under_review_without_a_judge(
    judged, tmp_path
):
    """The score is named after the task's one rubric folder, review/, even when no judge runs."""
    copy, _ = judged
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "findings.json").write_text("[]")
    called = []
    code = FINISH.finish(artifacts, copy / "steps/validator/tests", tmp_path / "v", tmp_path / "w",
                         judge=lambda *a: called.append(a))  # fmt: skip
    reward = json.loads((tmp_path / "v" / "reward.json").read_text())
    assert code == 0 and not called
    assert reward["reward"] == 0.0 and reward["review"] == 0.0 and "recall" not in reward


def test_the_llm_judge_reads_the_known_issues_and_the_code_beside_the_findings(judged, tmp_path):
    """The judge's workspace holds the findings, known_issues.json and the unpacked repo/."""
    copy, _ = judged
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "findings.json").write_text(json.dumps([{"body": "a bug"}]))
    seen = {}

    def judge(_rubric: Path, workspace: Path, output: Path) -> None:
        """Record the workspace and score it as Reward Kit would."""
        seen["names"] = sorted(p.name for p in workspace.iterdir())
        output.write_text(json.dumps({"review": 0.6}))
        output.with_name("reward-details.json").write_text(json.dumps({"review": {"criteria": []}}))

    code = FINISH.finish(artifacts, copy / "steps/validator/tests", tmp_path / "v", tmp_path / "w",
                         judge=judge)  # fmt: skip
    assert code == 0
    assert {"findings.json", "known_issues.json", "repo"} <= set(seen["names"])
    assert json.loads((tmp_path / "v" / "reward.json").read_text())["review"] == 0.6


def test_the_llm_judge_table_needs_weights_summing_to_one_and_known_cases():
    """The shipped table passes; halved weights or a case with no folder are refused."""
    cases = {p.name for p in (GENERATOR / "cases").iterdir() if (p / "case.toml").is_file()}
    GEN.check_llm_judge(BUNDLE, cases)
    lj = BUNDLE["llm_judge"]
    halved = {**BUNDLE, "llm_judge": {**lj, "scale": [{**s, "weight": 0.5} for s in lj["scale"]]}}
    with pytest.raises(GEN.GenerationError, match="sum to"):
        GEN.check_llm_judge(halved, cases)
    with pytest.raises(GEN.GenerationError, match="nope"):
        GEN.check_llm_judge({**BUNDLE, "llm_judge": {**lj, "cases": ["nope"]}}, cases)


# --- golden rows: what is graded -----------------------------------------------------------


def _rows(slug: str, work: Path) -> dict[str, dict]:
    """A shipped case's rubric rows by short id (g01, g02...), from its published archive."""
    case, golden, _ = GEN.load_case(GENERATOR / "cases" / slug)
    rows = GEN.case_rows(case, BUNDLE, golden, work=work, archives=GEN.OUT)
    return {r["id"].rsplit("-", 1)[1]: r for r in rows}


def _comment(slug: str, short: str) -> dict:
    """One golden comment of a shipped case by short id."""
    golden = json.loads((GENERATOR / "cases" / slug / "golden.json").read_text())
    return next(c for c in golden["comments"] if c["id"].endswith(f"-{short}"))


def test_a_golden_comment_on_a_path_the_snapshot_strips_is_not_graded(tmp_path):
    """Analyze, 2026-10-15: ge-d02's g04 and g06 cite okf/runbooks/, which exclude.txt removes from
    the reviewed tree; no reviewer can find them, so they capped d02's recall at three of five."""
    assert sorted(_rows("ge-d02", tmp_path)) == ["g01", "g03", "g05"]
    assert "g07" not in _rows("ge-x766", tmp_path) and "g06" not in _rows("ge-x632", tmp_path)


def test_a_comment_marked_same_as_folds_into_the_issue_it_repeats(tmp_path):
    """Two bots on one defect are one criterion: the kept row has both texts, the higher weight."""
    rows = _rows("ge-x766", tmp_path)
    assert "g06" not in rows and "g08" not in rows
    assert _comment("ge-x766", "g06")["comment"] in rows["g02"]["detail"]
    assert rows["g02"]["weight"] == float(BUNDLE["severity"]["High"]["weight"])
    assert sorted(_rows("ge-d04", tmp_path)) == ["g01", "g02", "g03", "g04", "g05", "g06"]


def test_a_comment_that_bundles_two_defects_folds_into_each(tmp_path):
    """ge-d07 g01 bundles the defects g03 (Escape on hover) and g04 (second click) each state."""
    rows = _rows("ge-d07", tmp_path)
    assert "g01" not in rows
    # Codex P1: its text names both defects, so adding it to each would let one match the other.
    text = _comment("ge-d07", "g01")["comment"]
    assert text not in rows["g03"]["detail"] and text not in rows["g04"]["detail"]
    assert rows["g03"]["detail"] == _comment("ge-d07", "g03")["comment"]


def test_same_as_naming_no_graded_issue_is_refused(tmp_path):
    """A typo or a fold into a stripped comment would silently drop a defect, so it is refused."""
    case, golden, _ = GEN.load_case(GENERATOR / "cases" / "ge-d02")
    golden["comments"][0]["same_as"] = "pr-720-g04"  # g04 is on a stripped path
    refused = "same_as names pr-720-g04, which is not a graded issue"
    with pytest.raises(GEN.GenerationError, match=refused):
        GEN.case_rows(case, BUNDLE, golden, work=tmp_path, archives=GEN.OUT)


def test_every_shipped_golden_file_matches_its_schema():
    """Review (2026-10-15): golden.schema.json forbade `same_as`, which five cases now carry."""
    import jsonschema

    schema = json.loads((PACKAGE / "src/review_core/contracts/golden.schema.json").read_text())
    for golden in sorted((GENERATOR / "cases").glob("*/golden.json")):
        jsonschema.validate(json.loads(golden.read_text()), schema)


def test_what_is_graded_comes_from_the_frozen_archive_not_todays_excludes(tmp_path, monkeypatch):
    """Codex P2: a published case rebuilds from its archive, so an exclude.txt edit must not move
    its criteria; with an empty exclude list d02 still grades only the files its archive holds."""
    empty = tmp_path / "exclude.txt"
    empty.write_text("")
    monkeypatch.setattr(GEN.snapshot, "EXCLUDE", empty)

    assert sorted(_rows("ge-d02", tmp_path)) == ["g01", "g03", "g05"]


def test_a_more_severe_duplicate_raises_the_kept_criterions_weight():
    """Review: no shipped pair folds a higher severity into a lower one, so this builds one."""
    case, golden, _ = GEN.load_case(GENERATOR / "cases" / "ge-d07")
    first, second = golden["comments"][1], golden["comments"][2]
    first["severity"], second["severity"], second["same_as"] = "Medium", "High", first["id"]
    golden["comments"] = [first, second]

    (row,) = GEN.rubric_rows(case, BUNDLE, golden)

    high = float(BUNDLE["severity"]["High"]["weight"])
    assert row["id"] == first["id"] and row["weight"] == high


def test_generation_builds_each_case_repository_once(tmp_path, monkeypatch):
    """Review: grading and task writing used to build the same repository twice per case."""
    built = []
    real = GEN.build_repo

    def counted(*args, **kwargs):
        """Record the case, then build as before."""
        built.append(args[0]["slug"])
        return real(*args, **kwargs)

    monkeypatch.setattr(GEN, "build_repo", counted)

    out = tmp_path / "out"
    work = tmp_path / "work"
    argv = ["--out", str(out), "--work", str(work), "--archives", str(GEN.OUT), "--only", "ge-d02"]
    assert GEN.main(argv) == 0

    assert built == ["ge-d02"]
