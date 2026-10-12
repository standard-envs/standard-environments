"""add_case.py: a reviewed pull request becomes a case in each repository that should hold it.

Fixtures are the shapes production holds: the miner's outputs as code_review_private writes them
under private/pr-cases/pr-<n>/ (pr.json, case.json, golden.json with non-ASCII kept), its
registry, mapping and rubric-bundle rows, and the committed case ge-d02 (pull request 720).
The miner itself is replaced by a recorder that writes those outputs.
"""

import importlib.util
import json
import sys
import tomllib
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
GE_D02 = PACKAGE / "generator" / "cases" / "ge-d02"
GE_REPO = "davidbzyk/general-environments"


def _load(name: str, path: Path):
    """Import a script by path, as the skill runs it."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ADD = _load("code_review_add_case", PACKAGE / "generator" / "add_case.py")


def _mine(*args, merged: bool = True, **kwargs):
    """ADD.mine for a pull request GitHub reports merged (or open, with merged=False)."""
    return ADD.mine(*args, is_merged=lambda *_: merged, **kwargs)


def _private_root(tmp_path: Path) -> Path:
    """A code_review_private checkout holding the files add_case reads and writes."""
    root = tmp_path / "private-repo"
    clone = tmp_path / "ge.git"
    clone.mkdir(parents=True)
    (root / "private/key").mkdir(parents=True)
    (root / "private/key/cases.private.toml").write_text(
        f'\n[repos.ge]\nclone = "{clone}"\n', encoding="utf-8"
    )
    (root / "src/targets").mkdir(parents=True)
    (root / "src/targets/cases.toml").write_text(
        '[repos.ge]\nprivate = true\nproject = "general-environments"\n\n'
        '[[cases]]\nslug = "ge-d01"\nset = "dev"\ncontrol = false\nrepo = "ge"\n',
        encoding="utf-8",
    )
    (root / "src/harbor/voiceover-review").mkdir(parents=True)
    (root / "src/harbor/voiceover-review/rubric-bundle.toml").write_text(
        'version = "0.1.0"\n\n[[cases]]\nslug = "ge-x766"\nsource = "general-environments"\n'
        'golden = "pr-comments"\npr = 766\n',
        encoding="utf-8",
    )
    return root


class FakeMiner:
    """Records every command and writes what each miner stage writes, for pull request 720."""

    def __init__(self, root: Path, golden: dict, title: str) -> None:
        """root is the private checkout; golden and title are what the stages produce."""
        self.root, self.golden, self.title = root, golden, title
        self.calls: list[list[str]] = []
        self.fail_on: str | None = None

    def __call__(self, argv: list[str], cwd: Path) -> None:
        """Run one command: git fetches are recorded, miner stages write their output."""
        self.calls.append(argv)
        if argv[0] == "git":
            return
        stage = argv[argv.index("targets.pr_cases") + 1]
        if stage == self.fail_on:
            raise ADD.CaseError(f"{stage} failed")
        folder = Path(argv[argv.index("--dir") + 1] if "--dir" in argv else argv[-1])
        case = tomllib.loads((GE_D02 / "case.toml").read_text(encoding="utf-8"))
        if stage == "fetch":
            folder.mkdir(parents=True, exist_ok=True)
            pr = {"number": 720, "title": self.title, "base": "main", "head": "x", "commits": []}
            (folder / "pr.json").write_text(json.dumps(pr), encoding="utf-8")
        elif stage == "draft":
            slug = argv[argv.index("--slug") + 1]
            doc = {"slug": slug, "pull_request": 720, "base": case["base"],
                   "head": case["head"], "fixed": "3" * 40, "changed_lines": 268,
                   "files": []}  # fmt: skip
            (folder / "case.json").write_text(json.dumps(doc), encoding="utf-8")
        elif stage == "first-review":
            (folder / "first-review.json").write_text("[]", encoding="utf-8")
        elif stage == "golden":
            text = json.dumps(self.golden, indent=2, ensure_ascii=False) + "\n"
            (folder / "golden.json").write_text(text, encoding="utf-8")
        elif stage == "register":
            slug = json.loads((folder / "case.json").read_text())["slug"]
            with (self.root / "src/targets/cases.toml").open("a", encoding="utf-8") as f:
                key = argv[argv.index("--repo") + 1]
                f.write(
                    f'\n[[cases]]\nslug = "{slug}"\nset = "dev"\ncontrol = false\nrepo = "{key}"\n'
                )
            with (self.root / ADD.MAPPING).open("a", encoding="utf-8") as f:
                f.write(f"\n[cases.{slug}]\npull_request = 720\n")
            (self.root / "private/intents").mkdir(parents=True, exist_ok=True)
            intent = (GE_D02 / "intent.md").read_text(encoding="utf-8")
            (self.root / f"private/intents/{slug}.md").write_text(intent, encoding="utf-8")


def _miner(tmp_path: Path, comments: list | None = None) -> tuple[Path, FakeMiner]:
    """A private checkout and a miner whose golden is ge-d02's, or comments when given."""
    root = _private_root(tmp_path)
    golden = json.loads((GE_D02 / "golden.json").read_text(encoding="utf-8"))
    if comments is not None:
        golden["comments"] = comments
    return root, FakeMiner(root, golden, golden["pr_title"])


def test_a_mined_case_is_written_here_byte_for_byte_as_the_committed_ones(tmp_path):
    """Pull request 720 mined and written again reproduces generator/cases/ge-d02 exactly."""
    root, run = _miner(tmp_path)
    golden = _mine(720, GE_REPO, "ge-d02", root, run=run)
    assert golden["comments"]
    ge = tmp_path / "ge"
    done = ADD.write(720, GE_REPO, "ge-d02", root, ge, run=run)
    written = ge / "packages/plugins/code-review/generator/cases/ge-d02"
    for name in ("case.toml", "golden.json", "intent.md"):
        assert (written / name).read_bytes() == (GE_D02 / name).read_bytes(), name
    assert any("registered ge-d02" in line for line in done)
    bundle = tomllib.loads((root / ADD.BUNDLE).read_text(encoding="utf-8"))
    assert {"slug": "ge-d02", "source": "general-environments", "golden": "pr-comments",
            "pr": 720} in bundle["cases"]  # fmt: skip


def test_mine_rereads_the_pull_request_so_a_rules_fix_or_a_new_reply_counts(tmp_path):
    """Every run fetches main and the PR head and reruns all four stages: nothing stale is kept."""
    root, run = _miner(tmp_path)
    _mine(720, GE_REPO, "ge-x720", root, run=run)
    fetch = run.calls[0]
    assert fetch[:3] == ["git", "-C", str(tmp_path / "ge.git")]
    assert "+refs/pull/720/head:refs/remotes/add-case/pull/720" in fetch
    stages = [c[c.index("targets.pr_cases") + 1] for c in run.calls if c[0] != "git"]
    assert stages == ["fetch", "draft", "first-review", "golden"]
    run.golden = {**run.golden, "comments": run.golden["comments"][:1]}
    run.calls.clear()
    again = _mine(720, GE_REPO, "ge-x720", root, run=run)
    assert len(again["comments"]) == 1
    stages = [c[c.index("targets.pr_cases") + 1] for c in run.calls if c[0] != "git"]
    assert stages == ["fetch", "draft", "first-review", "golden"]


def test_the_miner_runs_from_the_private_checkouts_src(tmp_path):
    """Its package lives in src/, so a plain module run from the checkout cannot find it."""
    root = _private_root(tmp_path)
    command = ADD.miner(root)
    assert command[:2] == ["env", f"PYTHONPATH={root / 'src'}"]
    assert command[-2:] == ["-m", "targets.pr_cases"]


def test_a_pull_request_that_is_already_a_case_keeps_its_slug(tmp_path):
    """Mining PR 720 as ge-x720 would rewrite case ge-d02's folder; it is refused untouched."""
    root, run = _miner(tmp_path)
    _mine(720, GE_REPO, "ge-d02", root, run=run)
    before = (root / ADD.PR_CASES / "pr-720" / "case.json").read_bytes()
    run.calls.clear()
    with pytest.raises(ADD.CaseError, match="already case ge-d02"):
        _mine(720, GE_REPO, "ge-x720", root, run=run)
    assert run.calls == []
    assert (root / ADD.PR_CASES / "pr-720" / "case.json").read_bytes() == before


def test_a_pull_request_with_no_accepted_finding_is_refused(tmp_path):
    """A case needs at least one golden issue for the judge to grade against."""
    root, run = _miner(tmp_path, comments=[])
    with pytest.raises(ADD.CaseError, match="no accepted review finding"):
        _mine(720, GE_REPO, "ge-x720", root, run=run)


def test_writing_twice_adds_one_bundle_row_and_refuses_the_existing_case(tmp_path):
    """Registration and the bundle row happen once; an existing GE case folder is not replaced."""
    root, run = _miner(tmp_path)
    _mine(720, GE_REPO, "ge-x720", root, run=run)
    ge = tmp_path / "ge"
    ADD.write(720, GE_REPO, "ge-x720", root, ge, run=run)
    with pytest.raises(ADD.CaseError, match="already exists"):
        ADD.write(720, GE_REPO, "ge-x720", root, ge, run=run)
    bundle = tomllib.loads((root / ADD.BUNDLE).read_text(encoding="utf-8"))
    assert [c["slug"] for c in bundle["cases"]].count("ge-x720") == 1
    registers = [c for c in run.calls if "register" in c]
    assert len(registers) == 1


def test_a_general_environments_case_is_never_published(tmp_path):
    """Its golden comments and code stay private, whatever GitHub is asked."""
    root = _private_root(tmp_path)
    with pytest.raises(ADD.CaseError, match="never published"):
        ADD.publish(GE_REPO, 720, "ge-x720", root, tmp_path / "public", is_private=lambda _: False)
    with pytest.raises(ADD.CaseError, match="never published"):
        ADD.publish("owner/other", 1, "ot-x1", root, tmp_path / "public", is_private=lambda _: True)


def _public_source(tmp_path: Path, root: Path, private: bool = False) -> Path:
    """A sources.toml row for owner/voiceover and its registry row, private or not."""
    sources = tmp_path / "sources.toml"
    sources.write_text('["owner/voiceover"]\nkey = "vo"\nsource = "voiceover"\nmain = "main"\n')
    with (root / ADD.MAPPING).open("a", encoding="utf-8") as f:
        f.write(f'\n[repos.vo]\nclone = "{tmp_path / "ge.git"}"\n')
        f.write("\n[cases.vo-x9]\npull_request = 9\n")
    with (root / ADD.REGISTRY).open("a", encoding="utf-8") as f:
        f.write(f'\n[repos.vo]\nprivate = {str(private).lower()}\nproject = "voiceover"\n')
        f.write('\n[[cases]]\nslug = "vo-x9"\nset = "dev"\ncontrol = false\nrepo = "vo"\n')
    return sources


def test_a_public_repositorys_case_is_copied_as_its_team_task_only(tmp_path):
    """The team task the private repository regenerated reaches the public one; nothing else."""
    root = _private_root(tmp_path)
    sources = _public_source(tmp_path, root)
    (root / ADD.TEAM_TASKS / "vo-x9").mkdir(parents=True)
    (root / ADD.TEAM_TASKS / "vo-x9" / "task.toml").write_text("x\n", encoding="utf-8")
    (root / "evals/tasks/vo-x9").mkdir(parents=True)  # a stale single-agent folder is not copied
    public = tmp_path / "public"
    copied = ADD.publish("owner/voiceover", 9, "vo-x9", root, public, lambda _: False, sources)
    assert [Path(p).relative_to(public).as_posix() for p in copied] == ["evals/team-tasks/vo-x9"]
    assert (public / "evals/team-tasks/vo-x9/task.toml").read_text() == "x\n"
    assert not (public / "evals/tasks").exists()


def test_publish_trusts_the_slugs_registered_source_not_the_repo_argument(tmp_path):
    """A GE slug passed with a public --repo, an unregistered slug, or a private source: refused."""
    root = _private_root(tmp_path)
    sources = _public_source(tmp_path, root)
    with (root / ADD.REGISTRY).open("a", encoding="utf-8") as f:
        f.write('\n[[cases]]\nslug = "ge-x720"\nset = "dev"\ncontrol = false\nrepo = "ge"\n')
    public = tmp_path / "public"
    with pytest.raises(ADD.CaseError, match="was mined from ge"):
        ADD.publish("owner/voiceover", 720, "ge-x720", root, public, lambda _: False, sources)
    with pytest.raises(ADD.CaseError, match="not registered"):
        ADD.publish("owner/voiceover", 404, "vo-x404", root, public, lambda _: False, sources)
    private_root = _private_root(tmp_path / "second")
    private_sources = _public_source(tmp_path / "second", private_root, private=True)
    with pytest.raises(ADD.CaseError, match="never published"):
        ADD.publish("owner/voiceover", 9, "vo-x9", private_root, public, lambda _: False,
                    private_sources)  # fmt: skip
    assert not public.exists()


def test_publish_refuses_a_slug_that_belongs_to_another_pull_request(tmp_path):
    """A right --pr with a mistyped --slug must not publish the other case."""
    root = _private_root(tmp_path)
    sources = _public_source(tmp_path, root)
    for evals in (ADD.TEAM_TASKS,):
        (root / evals / "vo-x9").mkdir(parents=True)
    public = tmp_path / "public"
    with pytest.raises(ADD.CaseError, match="pull request 9, not 10"):
        ADD.publish("owner/voiceover", 10, "vo-x9", root, public, lambda _: False, sources)
    assert not public.exists()


def test_write_refuses_a_slug_whose_bundle_row_is_another_pull_request(tmp_path):
    """A bundle row left for another PR under this slug is refused before anything is registered."""
    root, run = _miner(tmp_path)
    _mine(720, GE_REPO, "ge-x720", root, run=run)
    with (root / ADD.BUNDLE).open("a", encoding="utf-8") as f:
        f.write('\n[[cases]]\nslug = "ge-x720"\nsource = "general-environments"\n')
        f.write('golden = "pr-comments"\npr = 999\n')
    registry, bundle = (root / ADD.REGISTRY).read_bytes(), (root / ADD.BUNDLE).read_bytes()
    with pytest.raises(
        ADD.CaseError, match="rubric-bundle row for general-environments pull request 999"
    ):
        ADD.write(720, GE_REPO, "ge-x720", root, tmp_path / "ge", run=run)
    assert (root / ADD.REGISTRY).read_bytes() == registry
    assert (root / ADD.BUNDLE).read_bytes() == bundle
    assert not (tmp_path / "ge").exists()


def test_publish_refuses_the_private_checkout_as_the_public_one(tmp_path):
    """--public naming the private checkout would delete each task before copying it."""
    root = _private_root(tmp_path)
    sources = _public_source(tmp_path, root)
    for evals in (ADD.TEAM_TASKS,):
        (root / evals / "vo-x9").mkdir(parents=True)
        (root / evals / "vo-x9" / "task.toml").write_text("x\n")
    with pytest.raises(ADD.CaseError, match="is the private checkout"):
        ADD.publish("owner/voiceover", 9, "vo-x9", root, root / ".", lambda _: False, sources)
    for evals in (ADD.TEAM_TASKS,):
        assert (root / evals / "vo-x9" / "task.toml").read_text() == "x\n"


def test_a_failing_gh_is_a_refusal_not_a_traceback(monkeypatch, tmp_path):
    """A typo in --repo or a signed-out gh refuses publish with exit 2, as every other refusal."""
    import subprocess

    def fake_run(argv, **kwargs):
        """gh repo view failing as it does for a repository it cannot see."""
        done = subprocess.CompletedProcess(argv, 1, stdout="", stderr="Could not resolve")
        if kwargs.get("check"):
            raise subprocess.CalledProcessError(1, argv, stderr=done.stderr)
        return done

    monkeypatch.setattr(ADD.subprocess, "run", fake_run)
    with pytest.raises(ADD.CaseError, match="Could not resolve"):
        ADD.is_private_repo("owner/typo")
    root = _private_root(tmp_path)
    args = ["publish", "--pr", "1", "--repo", "owner/typo", "--slug", "ty-x1"]
    assert ADD.main([*args, "--private", str(root), "--public", str(tmp_path / "pub")]) == 2


@pytest.mark.parametrize(
    ("state", "merged"), [("MERGED", True), ("OPEN", False), ("CLOSED", False)]
)
def test_the_merged_lookup_reads_github_state(monkeypatch, state, merged):
    """pr_is_merged asks gh for the PR's state and is true only for MERGED."""
    import subprocess

    seen = []

    def fake_run(argv, **kwargs):
        """gh pr view --json state, answering as GitHub does."""
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"state": state}), stderr="")

    monkeypatch.setattr(ADD.subprocess, "run", fake_run)
    assert ADD.pr_is_merged("owner/repo", 7) is merged
    assert seen == [["gh", "pr", "view", "7", "--repo", "owner/repo", "--json", "state"]]


def test_an_open_pull_request_is_refused(tmp_path):
    """A case is a merged change: an open PR's findings and code may still move."""
    root, run = _miner(tmp_path)
    with pytest.raises(ADD.CaseError, match="not merged"):
        _mine(720, GE_REPO, "ge-x720", root, run=run, merged=False)
    assert run.calls == []


def test_write_is_bound_to_the_repository_the_case_was_mined_from(tmp_path):
    """A --repo on write that differs from mine's is refused, so the registry names the source."""
    root, run = _miner(tmp_path)
    _mine(720, GE_REPO, "ge-x720", root, run=run)
    sources = _public_source(tmp_path, root)
    with pytest.raises(ADD.CaseError, match="was mined from davidbzyk/general-environments"):
        ADD.write(720, "owner/voiceover", "ge-x720", root, None, run=run, sources=sources)


def test_mine_refuses_a_pr_folder_recorded_for_another_source(tmp_path):
    """pr-<n> folders are per number, so another source's PR 720 must not overwrite this one."""
    root, run = _miner(tmp_path)
    _mine(720, GE_REPO, "ge-x720", root, run=run)
    sources = _public_source(tmp_path, root)
    run.calls.clear()
    with pytest.raises(ADD.CaseError, match="was mined from davidbzyk/general-environments"):
        _mine(720, "owner/voiceover", "ge-x720", root, run=run, sources=sources)
    assert run.calls == []


def test_write_refuses_a_slug_registered_to_another_pull_request(tmp_path):
    """An existing registry row for the slug must be this PR, or nothing is written."""
    root, run = _miner(tmp_path)
    _mine(720, GE_REPO, "ge-x720", root, run=run)
    with (root / ADD.REGISTRY).open("a", encoding="utf-8") as f:
        f.write('\n[[cases]]\nslug = "ge-x720"\nset = "dev"\ncontrol = false\nrepo = "ge"\n')
    with (root / ADD.MAPPING).open("a", encoding="utf-8") as f:
        f.write("\n[cases.ge-x720]\npull_request = 999\n")
    bundle = (root / ADD.BUNDLE).read_bytes()
    with pytest.raises(ADD.CaseError, match="pull request 999"):
        ADD.write(720, GE_REPO, "ge-x720", root, tmp_path / "ge", run=run)
    assert (root / ADD.BUNDLE).read_bytes() == bundle


def test_a_public_source_is_registered_without_a_general_environments_case(tmp_path):
    """A source without ge = true needs no --ge and writes no case folder here."""
    root, run = _miner(tmp_path)
    sources = _public_source(tmp_path, root)
    (root / ADD.REGISTRY).write_text(
        (root / ADD.REGISTRY).read_text().replace('slug = "vo-x9"', 'slug = "vo-old"')
    )
    _mine(720, "owner/voiceover", "vo-x720", root, run=run, sources=sources)
    done = ADD.write(720, "owner/voiceover", "vo-x720", root, None, run=run, sources=sources)
    assert any("registered vo-x720" in line for line in done)
    bundle = tomllib.loads((root / ADD.BUNDLE).read_text(encoding="utf-8"))
    assert {"slug": "vo-x720", "source": "voiceover", "golden": "pr-comments",
            "pr": 720} in bundle["cases"]  # fmt: skip
    assert not (tmp_path / "ge").exists()


def test_a_refused_publish_leaves_the_public_tree_untouched(tmp_path):
    """A team task the private repository has not regenerated is refused before the copy."""
    root = _private_root(tmp_path)
    sources = _public_source(tmp_path, root)
    public = tmp_path / "public"
    (public / ADD.TEAM_TASKS / "vo-x9").mkdir(parents=True)
    (public / ADD.TEAM_TASKS / "vo-x9/task.toml").write_text("old\n")
    with pytest.raises(ADD.CaseError, match="regenerate the private evals first"):
        ADD.publish("owner/voiceover", 9, "vo-x9", root, public, lambda _: False, sources)
    assert (public / ADD.TEAM_TASKS / "vo-x9/task.toml").read_text() == "old\n"


def test_a_non_ge_pr_whose_first_mine_failed_can_be_mined_again(tmp_path):
    """The source is recorded before the stages run, so a half-written folder is still its own."""
    root, run = _miner(tmp_path)
    sources = _public_source(tmp_path, root)
    run.fail_on = "draft"
    with pytest.raises(ADD.CaseError, match="draft failed"):
        _mine(720, "owner/voiceover", "vo-x720", root, run=run, sources=sources)
    run.fail_on = None
    golden = _mine(720, "owner/voiceover", "vo-x720", root, run=run, sources=sources)
    assert golden["comments"]


def test_a_ge_case_refused_for_its_destination_writes_nothing_anywhere(tmp_path):
    """No --ge, or a case folder already there: refused before the private registry is touched."""
    root, run = _miner(tmp_path)
    _mine(720, GE_REPO, "ge-x720", root, run=run)
    registry, bundle = (root / ADD.REGISTRY).read_bytes(), (root / ADD.BUNDLE).read_bytes()
    with pytest.raises(ADD.CaseError, match="pass --ge"):
        ADD.write(720, GE_REPO, "ge-x720", root, None, run=run)
    ge = tmp_path / "ge"
    (ge / "packages/plugins/code-review/generator/cases/ge-x720").mkdir(parents=True)
    with pytest.raises(ADD.CaseError, match="already exists"):
        ADD.write(720, GE_REPO, "ge-x720", root, ge, run=run)
    assert (root / ADD.REGISTRY).read_bytes() == registry
    assert (root / ADD.BUNDLE).read_bytes() == bundle


def test_writing_a_public_source_case_again_changes_nothing(tmp_path):
    """The second write finds its own registry, mapping and bundle rows and adds none."""
    root, run = _miner(tmp_path)
    sources = _public_source(tmp_path, root)
    _mine(720, "owner/voiceover", "vo-x720", root, run=run, sources=sources)
    ADD.write(720, "owner/voiceover", "vo-x720", root, None, run=run, sources=sources)
    files = [root / ADD.REGISTRY, root / ADD.MAPPING, root / ADD.BUNDLE]
    before = [f.read_bytes() for f in files]
    assert ADD.write(720, "owner/voiceover", "vo-x720", root, None, run=run, sources=sources) == []
    assert [f.read_bytes() for f in files] == before
    registry = tomllib.loads((root / ADD.REGISTRY).read_text(encoding="utf-8"))
    assert [c["slug"] for c in registry["cases"]].count("vo-x720") == 1


def test_republishing_replaces_the_public_tasks_with_no_stale_file_left(tmp_path):
    """A file the regeneration dropped must not survive in the public copy."""
    root = _private_root(tmp_path)
    sources = _public_source(tmp_path, root)
    public = tmp_path / "public"
    for evals in (ADD.TEAM_TASKS,):
        (root / evals / "vo-x9").mkdir(parents=True)
        (root / evals / "vo-x9" / "task.toml").write_text("new\n")
        (public / evals / "vo-x9").mkdir(parents=True)
        (public / evals / "vo-x9" / "task.toml").write_text("old\n")
        (public / evals / "vo-x9" / "obsolete.md").write_text("gone\n")
    ADD.publish("owner/voiceover", 9, "vo-x9", root, public, lambda _: False, sources)
    for evals in (ADD.TEAM_TASKS,):
        names = sorted(p.name for p in (public / evals / "vo-x9").iterdir())
        assert names == ["task.toml"]
        assert (public / evals / "vo-x9" / "task.toml").read_text() == "new\n"


def test_a_ge_case_that_fails_to_write_leaves_no_folder_and_can_be_retried(tmp_path):
    """A case.json without its head commit refuses before any file exists; a fixed retry works."""
    cases = tmp_path / "cases"
    golden = json.loads((GE_D02 / "golden.json").read_text(encoding="utf-8"))
    case = {"base": "a" * 40}
    with pytest.raises((ADD.CaseError, KeyError)):
        ADD.write_ge_case("ge-x1", 1, case, golden, "Intent.\n", cases)
    assert not (cases / "ge-x1").exists()
    ADD.write_ge_case("ge-x1", 1, {**case, "head": "b" * 40}, golden, "Intent.\n", cases)
    assert sorted(p.name for p in (cases / "ge-x1").iterdir()) == [
        "case.toml",
        "golden.json",
        "intent.md",
    ]


def test_only_general_environments_may_be_a_ge_source(tmp_path):
    """generate.py snapshots this repository's history, so another repo's ge = true is refused."""
    sources = tmp_path / "sources.toml"
    sources.write_text('["owner/other"]\nkey = "ot"\nsource = "other"\nmain = "main"\nge = true\n')
    with pytest.raises(ADD.CaseError, match="only general-environments"):
        ADD.source_row("owner/other", sources)
    assert ADD.source_row(GE_REPO)["ge"] is True


def test_a_write_that_fails_after_the_first_file_removes_the_folder(monkeypatch, tmp_path):
    """A disk error on golden.json, after case.toml exists, leaves no folder; a retry works."""
    cases = tmp_path / "cases"
    golden = json.loads((GE_D02 / "golden.json").read_text(encoding="utf-8"))
    case = {"base": "a" * 40, "head": "b" * 40}
    real = Path.write_text

    def failing(self, *args, **kwargs):
        """Fail the golden.json write as a full disk would."""
        if self.name == "golden.json":
            raise OSError("No space left on device")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", failing)
    with pytest.raises(OSError, match="No space"):
        ADD.write_ge_case("ge-x1", 1, case, golden, "Intent.\n", cases)
    assert not (cases / "ge-x1").exists()
    monkeypatch.setattr(Path, "write_text", real)
    assert ADD.write_ge_case("ge-x1", 1, case, golden, "Intent.\n", cases).is_dir()


@pytest.mark.parametrize("slug", [".", "..", "a/b", 'ge-x1"', "GE-x1", ""])
def test_a_slug_that_is_not_a_plain_name_is_refused(slug):
    """A slug becomes folder names and TOML rows, so only [a-z0-9-] gets through."""
    with pytest.raises(ADD.CaseError, match="slug"):
        ADD.check_slug(slug)


def test_a_repository_without_a_sources_row_is_refused(tmp_path):
    """A new source is a row in sources.toml, never a guess."""
    root, run = _miner(tmp_path)
    with pytest.raises(ADD.CaseError, match="no row in sources.toml"):
        _mine(1, "owner/unknown", "un-x1", root, run=run)
