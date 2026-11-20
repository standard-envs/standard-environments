"""Shared fixtures: two reviewers' findings on the same lines, as ge-x599 trial 2f15c9fa (V9)
wrote them, over a repository whose head holds the quoted lines."""

import json
from pathlib import Path

import pytest
from code_review_fixtures import RUNNER, SAME_LINES, git


@pytest.fixture
def same_lines(tmp_path) -> tuple[Path, Path, str, str]:
    """(output folder holding the two reviewer files, repository, base, head)."""
    out, repo = tmp_path / "review", tmp_path / "repo"
    out.mkdir()
    repo.mkdir()
    quote = None
    for doc in (SAME_LINES / f"findings.{r}.json" for r in ("correctness", "language")):
        (out / doc.name).write_text(doc.read_text())
        quote = json.loads(doc.read_text())["findings"][0]["quote"]
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    source = repo / RUNNER
    source.parent.mkdir(parents=True)
    filler = "".join(f"# line {n}\n" for n in range(1, 301))
    source.write_text(f"{filler}{quote}\n        return references[0]\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "head")
    return out, repo, base, git(repo, "rev-parse", "HEAD")
