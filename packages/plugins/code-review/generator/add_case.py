"""Add a reviewed pull request as a code-review eval case, in every repository that holds one.

    python3 add_case.py mine    --pr N [--repo OWNER/NAME] [--slug S] --private ROOT
    python3 add_case.py write   --pr N [--repo OWNER/NAME] [--slug S] --private ROOT [--ge ROOT]
    python3 add_case.py publish --pr N [--repo OWNER/NAME] [--slug S] --private ROOT --public ROOT

`mine` runs code_review_private's miner (`targets.pr_cases`) through `golden` and prints the
accepted findings for the owner to confirm. `write` registers the case there (cases.toml, the
private mapping, the intent, a rubric-bundle row) and, for a source with `ge = true` in
sources.toml, writes generator/cases/<slug>/ here. `publish` copies the private repository's
regenerated tasks into the public one, and refuses any case from a private repository.
The skill .claude/skills/code-review-eval-builder runs these with the regenerations between.
Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
CASES = HERE / "cases"
SOURCES = HERE / "sources.toml"
GE_REPO = "davidbzyk/general-environments"
BUNDLE = Path("src/harbor/voiceover-review/rubric-bundle.toml")
REGISTRY = Path("src/targets/cases.toml")
MAPPING = Path("private/key/cases.private.toml")
PR_CASES = Path("private/pr-cases")
INTENTS = Path("private/intents")
EVAL_FOLDERS = ("evals/tasks", "evals/team-tasks")
# Written beside the miner's outputs: which repository the pr-<n> folder was mined from.
MARKER = "add-case.json"
# A slug names folders and TOML rows, so it is a plain name: no dots, separators or quotes.
SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")

Run = Callable[[list[str], Path], None]


class CaseError(Exception):
    """The pull request cannot become a case, or a step was refused."""


def run_command(argv: list[str], cwd: Path) -> None:
    """Run one command, raising CaseError with its output when it fails."""
    done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    if done.returncode != 0:
        raise CaseError(f"{' '.join(argv[:6])} failed: {(done.stderr or done.stdout).strip()}")


def is_private_repo(repo: str) -> bool:
    """Whether GitHub reports the repository as private (asked with gh, signed in)."""
    argv = ["gh", "repo", "view", repo, "--json", "isPrivate"]
    done = subprocess.run(argv, capture_output=True, text=True)
    if done.returncode != 0:
        raise CaseError(f"gh repo view {repo} failed: {done.stderr.strip()}")
    return bool(json.loads(done.stdout)["isPrivate"])


def pr_is_merged(repo: str, pr: int) -> bool:
    """Whether GitHub reports the pull request merged (asked with gh, signed in)."""
    argv = ["gh", "pr", "view", str(pr), "--repo", repo, "--json", "state"]
    done = subprocess.run(argv, capture_output=True, text=True)
    if done.returncode != 0:
        raise CaseError(f"gh pr view {pr} --repo {repo} failed: {done.stderr.strip()}")
    return json.loads(done.stdout)["state"] == "MERGED"


def _mined_from(folder: Path) -> str | None:
    """The repository a pr-<n> folder was mined from; GE for folders mined before the marker."""
    if (folder / MARKER).is_file():
        return json.loads((folder / MARKER).read_text(encoding="utf-8"))["repo"]
    return GE_REPO if (folder / "pr.json").is_file() else None


def source_row(repo: str, sources: Path = SOURCES) -> dict:
    """The sources.toml row of repo; a repository without one is refused."""
    rows = tomllib.loads(sources.read_text(encoding="utf-8"))
    if repo not in rows:
        raise CaseError(f"{repo} has no row in {sources.name}: add its key, source and main")
    if rows[repo].get("ge") and repo != GE_REPO:
        raise CaseError(f"{repo} has ge = true: only general-environments can be snapshot here")
    return rows[repo]


def check_slug(slug: str) -> str:
    """Return slug when it is a plain lower-case name; anything else is refused."""
    if not SLUG.fullmatch(slug or ""):
        raise CaseError(f"slug {slug!r} must be lower-case letters, digits and dashes")
    return slug


def default_slug(pr: int, row: dict) -> str:
    """`<key>-x<pr>`, as ge-x540 and the other mined cases are named."""
    return f"{row['key']}-x{pr}"


def miner(private: Path) -> list[str]:
    """The command that runs code_review_private's miner from its checkout (its code is in src/)."""
    return ["env", f"PYTHONPATH={private / 'src'}", "uv", "run", "--project", str(private),
            "python", "-m", "targets.pr_cases"]  # fmt: skip


def _clone(private: Path, key: str) -> Path:
    """The source repository's clone, from the private mapping (written on its first case)."""
    mapping = tomllib.loads((private / MAPPING).read_text(encoding="utf-8"))
    clone = mapping.get("repos", {}).get(key, {}).get("clone")
    if not clone:
        raise CaseError(f'no clone for {key!r} in {MAPPING}: add [repos.{key}] clone = "..."')
    path = Path(os.path.expanduser(clone))
    if not path.exists():
        raise CaseError(f"the {key!r} clone in {MAPPING} does not exist: {path}")
    return path


def mine(
    pr: int,
    repo: str,
    slug: str,
    private: Path,
    run: Run = run_command,
    is_merged: Callable[[str, int], bool] = pr_is_merged,
    sources: Path = SOURCES,
) -> dict:
    """Fetch, draft, list the first review and keep the accepted findings; returns golden.json.

    Every stage runs each time, so a new reply on the PR or a fix to pr_rules.toml is picked up.
    """
    row = source_row(repo, sources)
    folder = private / PR_CASES / f"pr-{pr}"
    mined_from = _mined_from(folder)
    if mined_from not in (None, repo):
        raise CaseError(f"pr-{pr} was mined from {mined_from}: another source's PR {pr}")
    if (folder / "case.json").is_file():
        mined = json.loads((folder / "case.json").read_text(encoding="utf-8")).get("slug")
        if mined != slug:
            raise CaseError(f"pull request {pr} is already case {mined}: pass --slug {mined}")
    if not is_merged(repo, pr):
        raise CaseError(f"pull request {pr} of {repo} is not merged: a case is a merged change")
    # Recorded before any stage runs, so a refused or interrupted run is retried as this source.
    folder.mkdir(parents=True, exist_ok=True)
    (folder / MARKER).write_text(json.dumps({"repo": repo, "slug": slug}) + "\n", "utf-8")
    clone = _clone(private, row["key"])
    main_ref = f"refs/remotes/add-case/{row['main']}"
    run(["git", "-C", str(clone), "fetch", "-q", f"https://github.com/{repo}.git",
         f"+refs/heads/{row['main']}:{main_ref}",
         f"+refs/pull/{pr}/head:refs/remotes/add-case/pull/{pr}"], private)  # fmt: skip
    cmd = miner(private)
    draft = ["draft", "--slug", slug, "--dir", str(folder), "--git-dir", str(clone)]
    stages = (
        ["fetch", "--repo", repo, "--pr", str(pr), "--out", str(folder)],
        [*draft, "--main", main_ref],
        ["first-review", "--dir", str(folder)],
        ["golden", "--dir", str(folder)],
    )
    for args in stages:
        run([*cmd, *args], private)
    case = json.loads((folder / "case.json").read_text(encoding="utf-8"))
    if case.get("slug") != slug:
        raise CaseError(f"pr-{pr} was drafted as {case.get('slug')!r}, not {slug!r}")
    golden = json.loads((folder / "golden.json").read_text(encoding="utf-8"))
    if not golden.get("comments"):
        raise CaseError(f"pull request {pr} has no accepted review finding to grade against")
    return golden


def registered_case(private: Path, slug: str) -> tuple[str | None, int | None] | None:
    """The slug's registered source key and mapped pull request; None when it is not registered."""
    registry = tomllib.loads((private / REGISTRY).read_text(encoding="utf-8"))
    row = next((c for c in registry.get("cases", []) if c.get("slug") == slug), None)
    if row is None:
        return None
    mapping = tomllib.loads((private / MAPPING).read_text(encoding="utf-8"))
    return row.get("repo"), mapping.get("cases", {}).get(slug, {}).get("pull_request")


def _bundle_row(private: Path, slug: str) -> dict | None:
    """The slug's rubric-bundle row, or None when it has none."""
    rows = tomllib.loads((private / BUNDLE).read_text(encoding="utf-8")).get("cases", [])
    return next((c for c in rows if c.get("slug") == slug), None)


def _append_bundle_row(private: Path, slug: str, source: str, pr: int) -> None:
    """Add the case's rubric-bundle row, keeping the file valid TOML."""
    path = private / BUNDLE
    text = path.read_text(encoding="utf-8")
    row = f'\n[[cases]]\nslug = "{slug}"\nsource = "{source}"\ngolden = "pr-comments"\npr = {pr}\n'
    tomllib.loads(text + row)
    path.write_text(text.rstrip("\n") + "\n" + row, encoding="utf-8")


def write_ge_case(slug: str, pr: int, case: dict, golden: dict, intent: str,
                  cases: Path = CASES) -> Path:  # fmt: skip
    """Write generator/cases/<slug>/ as committed cases are: case.toml, golden.json, intent.md."""
    folder = cases / slug
    if folder.exists():
        raise CaseError(f"{folder} already exists")
    files = {  # every file's text is built first, so a bad input leaves no folder behind
        "case.toml": f'pr = {pr}\nset = "dev"\nbase = "{case["base"]}"\nhead = "{case["head"]}"\n',
        "golden.json": json.dumps(golden, indent=2) + "\n",
        "intent.md": intent.rstrip("\n") + "\n",
    }
    folder.mkdir(parents=True)
    try:
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8")
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder


def write(
    pr: int,
    repo: str,
    slug: str,
    private: Path,
    ge: Path | None,
    run: Run = run_command,
    sources: Path = SOURCES,
) -> list[str]:
    """Register a mined case in code_review_private and, for a GE source, write it here."""
    row = source_row(repo, sources)
    folder = private / PR_CASES / f"pr-{pr}"
    if (mined_from := _mined_from(folder)) != repo:
        raise CaseError(f"pr-{pr} was mined from {mined_from}, not {repo}: run mine for it")
    case = json.loads((folder / "case.json").read_text(encoding="utf-8"))
    golden = json.loads((folder / "golden.json").read_text(encoding="utf-8"))
    if case.get("slug") != slug or not golden.get("comments"):
        raise CaseError(f"pr-{pr} is not a mined case named {slug}: run mine first")
    # Every destination is checked before anything is written, so a refusal leaves both repos alone.
    cases = None
    if row.get("ge"):
        if ge is None:
            raise CaseError(f"{repo} cases are also written to general-environments: pass --ge")
        cases = ge / "packages/plugins/code-review/generator/cases"
        if (cases / slug).exists():
            raise CaseError(f"{cases / slug} already exists")
    registered = registered_case(private, slug)
    if registered is not None and registered != (row["key"], pr):
        where = f"{registered[0]} pull request {registered[1]}"
        raise CaseError(f"slug {slug} is already registered to {where}")
    bundled = _bundle_row(private, slug)
    if bundled is not None and (bundled.get("source"), bundled.get("pr")) != (row["source"], pr):
        where = f"{bundled.get('source')} pull request {bundled.get('pr')}"
        raise CaseError(f"slug {slug} already has a rubric-bundle row for {where}")
    done: list[str] = []
    if registered is None:
        run([*miner(private), "register", "--dir", str(folder), "--repo", row["key"]], private)
        done.append(f"registered {slug} in {REGISTRY} and {MAPPING}")
    if bundled is None:
        _append_bundle_row(private, slug, row["source"], pr)
        done.append(f"added {slug} to {BUNDLE}")
    if cases is not None:
        intent = (private / INTENTS / f"{slug}.md").read_text(encoding="utf-8")
        done.append(f"wrote {write_ge_case(slug, pr, case, golden, intent, cases)}")
    return done


def publish(
    repo: str,
    pr: int,
    slug: str,
    private: Path,
    public: Path,
    is_private: Callable[[str], bool] = is_private_repo,
    sources: Path = SOURCES,
) -> list[str]:
    """Copy the private repository's regenerated tasks for slug into the public repository.

    The slug's registry row and mapping decide its source and PR; --repo and --pr must match them.
    """
    if repo == GE_REPO or is_private(repo):
        raise CaseError(f"{repo} is private: its cases are never published")
    if public.resolve() == private.resolve():
        raise CaseError(f"--public {public} is the private checkout")
    registered = registered_case(private, slug)
    if registered is None:
        raise CaseError(f"{slug} is not registered in {REGISTRY}")
    key = source_row(repo, sources)["key"]
    if registered[0] != key:
        raise CaseError(f"{slug} was mined from {registered[0] or 'voiceover'}, not {repo}")
    if registered[1] != pr:
        raise CaseError(f"{slug} is pull request {registered[1]}, not {pr}")
    registry = tomllib.loads((private / REGISTRY).read_text(encoding="utf-8"))
    if registry.get("repos", {}).get(key, {}).get("private", True):
        raise CaseError(f"{key} is marked private in {REGISTRY}: its cases are never published")
    missing = [str(private / e / slug) for e in EVAL_FOLDERS if not (private / e / slug).is_dir()]
    if missing:
        raise CaseError(f"{', '.join(missing)} missing: regenerate the private evals first")
    copied = []
    for evals in EVAL_FOLDERS:
        source = private / evals / slug
        target = public / evals / slug
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(source, target)
        copied.append(str(target))
    return copied


def main(argv: list[str] | None = None) -> int:
    """Run one step; the exit code is 2 when it is refused."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("step", choices=("mine", "write", "publish"))
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--repo", default=GE_REPO)
    p.add_argument("--slug")
    p.add_argument("--private", type=Path, required=True)
    p.add_argument("--ge", type=Path)
    p.add_argument("--public", type=Path)
    args = p.parse_args(argv)
    try:
        slug = check_slug(args.slug or default_slug(args.pr, source_row(args.repo)))
        if args.step == "mine":
            golden = mine(args.pr, args.repo, slug, args.private)
            print(f"{slug}: {len(golden['comments'])} accepted findings on pull request {args.pr}")
            for c in golden["comments"]:
                print(f"  {c['id']}  {c.get('severity', '?'):<8}  {c.get('title', '')}")
        elif args.step == "write":
            print("\n".join(write(args.pr, args.repo, slug, args.private, args.ge)))
        else:
            if args.public is None:
                raise CaseError("publish needs --public")
            print("\n".join(publish(args.repo, args.pr, slug, args.private, args.public)))
    except (CaseError, OSError, KeyError, ValueError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
