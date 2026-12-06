"""Review receipts for rebased branches."""

import contextlib
import hashlib
import importlib.util
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def rebased_review(tmp_path, monkeypatch):
    """Mock Git history while retaining real patch comparison in the checker."""
    path = Path(__file__).parents[2] / "scripts" / "review_receipt.py"
    spec = importlib.util.spec_from_file_location("review_receipt_rebase", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._git_review_diffs = module._review_diffs
    module._git_commits = module._commits
    # Each range is its head commit alone, so the per-commit fallback compares for real.
    monkeypatch.setattr(module, "_commits", lambda _base, head: [head])
    review = tmp_path / "review"
    review.mkdir()
    (review / "review.json").write_text("{}")
    monkeypatch.setattr(module, "reviewed_head", lambda *_: ("reviewed", ""))
    monkeypatch.setattr(module, "_markdown_only", lambda *_: False)
    monkeypatch.setattr(module, "_contains", lambda *_: False)
    monkeypatch.setattr(module, "_merge_base", lambda *_: "old-base", raising=False)
    monkeypatch.setattr(
        module,
        "_generated_trees",
        lambda: {"generated/": "tests/test_generate.py"},
        raising=False,
    )
    selected = {"tests/test_generate.py"}
    monkeypatch.setattr(module, "_selected_tests", lambda *_: selected, raising=False)

    def patch(path, added):
        """A Git patch for one changed line."""
        return (
            f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1 +1 @@\n-before\n+{added}\n"
        ).encode()

    old = {
        "service.py": ("M", "100644", "100644", patch("service.py", "after")),
        "generated/task.txt": (
            "M",
            "100644",
            "100644",
            patch("generated/task.txt", "old"),
        ),
    }
    new = {
        "service.py": ("M", "100644", "100644", patch("service.py", "after")),
        "generated/task.txt": (
            "M",
            "100644",
            "100644",
            patch("generated/task.txt", "new"),
        ),
    }
    monkeypatch.setattr(
        module,
        "_review_diffs",
        lambda _base, head: old if head == "reviewed" else new,
        raising=False,
    )
    return module, review, selected, new, patch


def test_rebased_review_covers_unchanged_handwritten_changes(rebased_review):
    """Regenerated output may differ when its generator test is selected."""
    module, review, _, _, _ = rebased_review
    assert module.refusal(review, "pushed", "new-base") is None


def test_rebased_review_refuses_changed_handwritten_line(rebased_review):
    """A change to a reviewed handwritten line requires another review."""
    module, review, _, new, patch = rebased_review
    new["service.py"] = ("M", "100644", "100644", patch("service.py", "changed"))
    assert module.refusal(review, "pushed", "new-base") is not None


def test_rebased_review_refuses_unselected_generator_test(rebased_review):
    """Generated differences are exempt only if their owner is selected."""
    module, review, selected, _, _ = rebased_review
    assert module.refusal(review, "pushed", "new-base") is None
    selected.clear()
    assert module.refusal(review, "pushed", "new-base") is not None


def test_rebased_review_ignores_hunk_offsets(rebased_review):
    """Moving a reviewed edit in its file does not change the edit."""
    module, review, _, new, patch = rebased_review
    shifted = patch("service.py", "after").replace(b"@@ -1 +1 @@", b"@@ -27 +31 @@")
    new["service.py"] = ("M", "100644", "100644", shifted)
    assert module.refusal(review, "pushed", "new-base") is None


@pytest.mark.parametrize("moved", [False, True], ids=["offset-only", "other-function"])
def test_rebased_review_preserves_edit_context(rebased_review, monkeypatch, moved):
    """Offsets may move, but the same insertion in another function needs review."""
    module, review, _, _, _ = rebased_review
    monkeypatch.setattr(module, "_review_diffs", module._git_review_diffs)
    real_run = subprocess.run

    def git(command, **kwargs):
        """Return Git's zero- or three-context patch for the mocked history."""
        if "--raw" in command:
            return subprocess.CompletedProcess(
                command, 0, stdout=b":100644 100644 abc def M\0service.py\0"
            )
        if "--binary" in command:
            head = command[-3]
            function = "refund" if moved and head == "pushed" else "invoice"
            offset = 20 if head == "pushed" else 10
            header = (
                b"diff --git a/service.py b/service.py\n"
                b"--- a/service.py\n+++ b/service.py\n"
            )
            if "-U0" in command:
                patch = f"@@ -{offset},0 +{offset + 1} @@\n+    audit()\n"
            else:
                patch = (
                    f"@@ -{offset},2 +{offset},3 @@\n"
                    f" def {function}():\n+    audit()\n     return 'ok'\n"
                )
            return subprocess.CompletedProcess(
                command, 0, stdout=header + patch.encode()
            )
        if "patch-id" in command:
            lines = kwargs["input"].splitlines(keepends=True)
            body = b"".join(line for line in lines if not line.startswith(b"@@ "))
            return subprocess.CompletedProcess(
                command, 0, stdout=hashlib.sha256(body).hexdigest().encode() + b"\n"
            )
        return real_run(command, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", git)
    assert (module.refusal(review, "pushed", "new-base") is None) is not moved


@pytest.mark.parametrize("change", ["whitespace", "mode", "deleted", "binary"])
def test_rebased_review_refuses_other_handwritten_changes(rebased_review, change):
    """Whitespace, file modes, deletion and binary edits remain reviewable."""
    module, review, _, new, patch = rebased_review
    if change == "whitespace":
        new["service.py"] = ("M", "100644", "100644", patch("service.py", "after "))
    elif change == "mode":
        new["service.py"] = ("M", "100644", "100755", patch("service.py", "after"))
    elif change == "deleted":
        del new["service.py"]
    else:
        new["service.py"] = ("M", "100644", "100644", b"GIT binary patch\nnew\n")
    assert module.refusal(review, "pushed", "new-base") is not None


def test_selection_uses_the_pushed_heads_own_manifest(tmp_path, monkeypatch):
    """A different ref's selected tests cannot justify this head's exemption."""
    from scripts import run_touched_tests as selector

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        selector, "_pushed_tree", lambda _: contextlib.nullcontext(tmp_path)
    )
    monkeypatch.setattr(
        selector, "project_environment", lambda _: contextlib.nullcontext()
    )
    selected_for = []

    def pick(paths, *, changes, base):
        """Return the test selected by this group's changes."""
        selected_for.append((paths, changes, base))
        return (
            ["tests/test_generate.py"] if "generated/task" in paths else [],
            False,
            [],
        )

    monkeypatch.setattr(selector, "touched_surfaces", pick)
    groups = [
        selector.PushedGroup(
            "other", ["generated/task"], "old", (("M", "generated/task"),)
        ),
        selector.PushedGroup("pushed", ["service.py"], "base", (("M", "service.py"),)),
    ]
    assert selector.selected_tests_for_head(groups, "pushed") == []
    assert selected_for == [(["service.py"], (), "base")]


def test_selected_directory_includes_only_existing_test_files(tmp_path, monkeypatch):
    """A selected directory cannot claim an absent generator test."""
    from scripts import run_touched_tests as selector

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        selector, "_pushed_tree", lambda _: contextlib.nullcontext(tmp_path)
    )
    monkeypatch.setattr(
        selector, "project_environment", lambda _: contextlib.nullcontext()
    )
    monkeypatch.setattr(
        selector, "touched_surfaces", lambda *_, **__: (["tests"], False, [])
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_other.py").write_text("def test_other(): pass\n")
    group = selector.PushedGroup(
        "pushed", ["service.py"], "base", (("M", "service.py"),)
    )

    assert selector.selected_tests_for_head([group], "pushed") == [
        "tests/test_other.py"
    ]


@pytest.fixture
def stacked_review(rebased_review, monkeypatch):
    """Mock reviewed and pushed commit series whose whole diffs no longer match."""
    module, review, _, _, patch = rebased_review
    commits = {"reviewed": ["r1", "r2"], "pushed": ["p1", "p2"]}
    diffs = {
        "r1": {"service.py": ("M", "100644", "100644", patch("service.py", "after"))},
        "r2": {"check.py": ("M", "100644", "100644", patch("check.py", "checked"))},
        "fix": {"fix.py": ("M", "100644", "100644", patch("fix.py", "fixed"))},
        "new": {"new.py": ("M", "100644", "100644", patch("new.py", "added"))},
    }
    diffs["p1"], diffs["p2"] = diffs["r1"], diffs["r2"]
    remote: dict[str, set[str]] = {
        "refs/remotes/origin/parent": set(),
        "refs/remotes/origin/other": set(),
    }

    def review_diffs(base, head):
        """A range's diff merges its commits' diffs; a commit's own diff is against its
        parent; any other base adds an edit naming that base, so a wrong range fails."""
        if head not in commits:
            wider = {"range.py": ("M", "100644", "100644", patch("range.py", base))}
            return diffs[head] if base == f"{head}^" else {**diffs[head], **wider}
        return {
            path: edit for name in commits[head] for path, edit in diffs[name].items()
        }

    monkeypatch.setattr(module, "_review_diffs", review_diffs)
    monkeypatch.setattr(
        module, "_commits", lambda _b, head: commits[head], raising=False
    )
    monkeypatch.setattr(
        module, "_contains", lambda ref, sha: sha in remote.get(ref, ())
    )
    return module, review, commits, diffs, remote


@pytest.fixture
def squash_review(stacked_review, monkeypatch):
    """Mock a reviewed parent and child, with the parent squashed onto main."""
    module, review, commits, diffs, remote = stacked_review
    diffs["parent1"] = {
        "parent1.py": (
            "A",
            "000000",
            "100644",
            b"diff --git a/parent1.py b/parent1.py\n--- /dev/null\n"
            b"+++ b/parent1.py\n@@ -0,0 +1 @@\n+parent1\n",
        )
    }
    diffs["parent2"] = {
        "parent2.py": (
            "A",
            "000000",
            "100644",
            b"diff --git a/parent2.py b/parent2.py\n--- /dev/null\n"
            b"+++ b/parent2.py\n@@ -0,0 +1 @@\n+parent2\n",
        )
    }
    commits["reviewed"] = ["parent1", "parent2", "r1", "r2"]
    commits["pushed"] = ["p1", "p2"]
    landed = {**diffs["parent1"], **diffs["parent2"]}
    main_history = ["squash old-base"]
    prior_diff = module._review_diffs

    def review_diffs(base, head):
        """Answer the squashed parent and each reviewed prefix by its endpoints."""
        if base == "old-base" and head in ("parent1", "parent2"):
            return (
                diffs["parent1"]
                if head == "parent1"
                else {**diffs["parent1"], **diffs["parent2"]}
            )
        if base == "squash^" and head == "squash":
            return landed
        return prior_diff(base, head)

    real_run = subprocess.run
    prior_contains = module._contains

    def contains(ref, commit):
        """The old reviewed base is an ancestor of the pushed main base."""
        return (ref, commit) == ("new-base", "old-base") or prior_contains(ref, commit)

    def git(command, **kwargs):
        """The only landed first-parent commit is the mocked parent squash."""
        if command[:3] == ["git", "rev-list", "--first-parent"]:
            return subprocess.CompletedProcess(
                command, 0, stdout="\n".join(main_history)
            )
        return real_run(command, **kwargs)

    monkeypatch.setattr(module, "_review_diffs", review_diffs)
    monkeypatch.setattr(module, "_contains", contains)
    monkeypatch.setattr(module.subprocess, "run", git)
    return module, review, commits, diffs, remote, landed, main_history


def test_squashed_parent_receipt_covers_rebased_child_without_parent_ref(squash_review):
    """A landed parent squash can stand in for the reviewed parent commits."""
    module, review, _, _, _, _, _ = squash_review
    assert module.refusal(review, "pushed", "new-base") is None


def test_squashed_parent_receipt_refuses_different_landed_patch(squash_review):
    """A different change on main is not the reviewed parent squash."""
    module, review, _, _, _, landed, _ = squash_review
    status, old_mode, new_mode, patch = landed["parent2.py"]
    landed["parent2.py"] = (
        status,
        old_mode,
        new_mode,
        patch.replace(b"+parent2", b"+different"),
    )
    assert module.refusal(review, "pushed", "new-base") is not None


@pytest.mark.parametrize("history", ["absent", "merge"])
def test_squashed_parent_requires_a_single_first_parent_commit(squash_review, history):
    """A missing squash or a merge commit does not represent the parent prefix."""
    module, review, _, _, _, _, main_history = squash_review
    main_history[:] = [] if history == "absent" else ["squash old-base other"]
    assert module.refusal(review, "pushed", "new-base") is not None


def test_squashed_parent_requires_the_reviewed_base_in_main(squash_review, monkeypatch):
    """An unrelated main history cannot supply a matching parent squash."""
    module, review, _, _, _, _, _ = squash_review
    monkeypatch.setattr(module, "_contains", lambda *_: False)
    assert module.refusal(review, "pushed", "new-base") is not None


@pytest.mark.parametrize("change", ["missing", "changed", "reordered", "early"])
def test_squashed_parent_still_requires_reviewed_child_edits(squash_review, change):
    """The child edits must survive in order without an unrelated early commit."""
    module, review, commits, diffs, _, _, _ = squash_review
    if change == "missing":
        commits["pushed"] = ["p1"]
    elif change == "changed":
        diffs["p2"] = {"changed.py": ("A", "000000", "100644", b"different")}
    elif change == "reordered":
        commits["pushed"] = ["p2", "p1"]
    else:
        commits["pushed"] = ["new", "p1", "p2"]
    assert module.refusal(review, "pushed", "new-base") is not None


def test_squashed_parent_accepts_a_later_review_fix(squash_review):
    """A fix after the last reviewed child edit remains covered."""
    module, review, commits, _, _, _, _ = squash_review
    commits["pushed"] = ["p1", "p2", "fix"]
    assert module.refusal(review, "pushed", "new-base") is None


def test_squashed_parent_ignores_markdown_changes(squash_review):
    """The existing Markdown exemption applies to the squash comparison."""
    module, review, _, _, _, landed, _ = squash_review
    landed["notes.md"] = ("A", "000000", "100644", b"documentation")
    assert module.refusal(review, "pushed", "new-base") is None


def test_squashed_parent_accepts_existing_stacked_base_commit(squash_review):
    """The existing stacked-base exception also applies before a child edit."""
    module, review, commits, _, remote, _, _ = squash_review
    commits["pushed"] = ["fix", "p1", "p2"]
    remote["refs/remotes/origin/parent"].add("fix")
    assert (
        module.refusal(
            review, "pushed", "new-base", stacked="refs/remotes/origin/parent"
        )
        is None
    )


def test_rebased_review_accepts_commits_after_the_reviewed_ones(stacked_review):
    """A review-fix commit after the rebased reviewed commits needs no new review."""
    module, review, commits, _, _ = stacked_review
    commits["pushed"] = ["p1", "p2", "fix"]
    assert module.refusal(review, "pushed", "new-base") is None


def test_rebased_review_accepts_parent_commits_on_the_stacked_base(stacked_review):
    """A rebased parent's own commits may sit between reviewed ones."""
    module, review, commits, _, remote = stacked_review
    commits["pushed"] = ["p1", "fix", "p2", "new"]
    remote["refs/remotes/origin/parent"].add("fix")
    assert (
        module.refusal(
            review, "pushed", "new-base", stacked="refs/remotes/origin/parent"
        )
        is None
    )


@pytest.mark.parametrize("where", ["unpushed", "other-branch", "no-stacked-base"])
def test_rebased_review_refuses_new_code_before_a_reviewed_commit(
    stacked_review, where
):
    """Only the stacked base's remote branch may hold an unmatched earlier commit."""
    module, review, commits, _, remote = stacked_review
    commits["pushed"] = ["p1", "fix", "p2"]
    if where == "other-branch":
        remote["refs/remotes/origin/other"].add("fix")
    if where == "no-stacked-base":
        remote["refs/remotes/origin/parent"].add("fix")
    stacked = None if where == "no-stacked-base" else "refs/remotes/origin/parent"
    assert module.refusal(review, "pushed", "new-base", stacked=stacked) is not None


@pytest.mark.parametrize("change", ["missing", "changed", "reordered"])
def test_rebased_review_refuses_a_missing_or_changed_reviewed_commit(
    stacked_review, change
):
    """Every reviewed commit must reappear with the same edits, in the same order."""
    module, review, commits, diffs, _ = stacked_review
    if change == "missing":
        commits["pushed"] = ["p1", "fix"]
    elif change == "reordered":
        # `fix` changes the whole diff, so only the commit-by-commit match can refuse.
        commits["pushed"] = ["p2", "p1", "fix"]
    else:
        diffs["p2"] = {"check.py": ("M", "100644", "100644", b"other\n")}
        commits["pushed"] = ["p1", "p2", "fix"]
    assert module.refusal(review, "pushed", "new-base") is not None


@pytest.mark.parametrize("scope", ["whole-diff", "commit-series"])
def test_rebased_review_ignores_markdown(stacked_review, scope):
    """Markdown needs no review, so a Markdown difference keeps the receipt valid."""
    module, review, commits, diffs, _ = stacked_review
    note = ("M", "100644", "100644", b"diff --git a/notes.md b/notes.md\n+merged\n")
    if scope == "whole-diff":
        diffs["p2"] = {**diffs["r2"], "notes.md": note}
    else:
        diffs["docs"] = {"notes.md": note}
        commits["pushed"] = ["p1", "docs", "p2", "fix"]
    assert module.refusal(review, "pushed", "new-base") is None


@pytest.mark.parametrize("merge", [False, True], ids=["linear", "merge"])
def test_rebased_review_refuses_a_merge_in_the_push(stacked_review, monkeypatch, merge):
    """A merge commit has no single diff to compare, so its push needs review."""
    module, review, commits, _, _ = stacked_review
    commits["pushed"] = ["p1", "p2", "fix"]
    monkeypatch.setattr(module, "_commits", module._git_commits)
    pushed = "p1 b\nm p1 x\np2 m\nfix p2\n" if merge else "p1 b\np2 p1\nfix p2\n"
    rows = {"reviewed": "r1 b\nr2 r1\n", "pushed": pushed}

    def git(command, **kwargs):
        """Answer rev-list --parents for the mocked ranges."""
        head = command[-1].split("..")[1]
        return subprocess.CompletedProcess(command, 0, stdout=rows[head])

    monkeypatch.setattr(module.subprocess, "run", git)
    assert (module.refusal(review, "pushed", "new-base") is None) is not merge


@pytest.mark.parametrize(
    ("config", "accepted"),
    [
        ({"branch.child.gh-merge-base": "parent"}, True),
        (
            {
                "branch.child.remote": "origin",
                "branch.child.merge": "refs/heads/parent",
            },
            True,
        ),
        (
            {"branch.child.remote": "origin", "branch.child.merge": "refs/heads/child"},
            False,
        ),
        (
            {"branch.child.remote": "fork", "branch.child.merge": "refs/heads/parent"},
            False,
        ),
        ({}, False),
    ],
    ids=["gh-merge-base", "upstream", "own-upstream", "other-remote", "none"],
)
def test_hook_finds_the_stacked_base_from_gh_merge_base_then_upstream(
    stacked_review, monkeypatch, config, accepted
):
    """The stacked base comes from gh-merge-base, else from an upstream on another
    branch."""
    module, review, commits, _, remote = stacked_review
    commits["pushed"] = ["p1", "fix", "p2"]
    remote["refs/remotes/origin/parent"].add("fix")

    def git(command, **kwargs):
        """Answer git config --get from the mocked branch settings."""
        return subprocess.CompletedProcess(
            command, 0, stdout=config.get(command[-1], "")
        )

    monkeypatch.setattr(module.subprocess, "run", git)
    monkeypatch.setenv("GE_REVIEW_LOCAL_REF", "refs/heads/child")
    monkeypatch.setenv("GE_REVIEW_REMOTE", "origin")
    status = module.main(["review_receipt.py", str(review), "pushed", "new-base"])
    assert status == (0 if accepted else 1)


@pytest.mark.parametrize(
    ("head", "accepted"),
    [("refs/heads/child", True), ("", False)],
    ids=["on-branch", "detached"],
)
def test_hook_resolves_a_pushed_head_to_its_branch(
    stacked_review, monkeypatch, head, accepted
):
    """`git push origin HEAD` hands the hook HEAD, which names the current branch."""
    module, review, commits, _, remote = stacked_review
    commits["pushed"] = ["p1", "fix", "p2"]
    remote["refs/remotes/origin/parent"].add("fix")
    answers = {"HEAD": head, "branch.child.gh-merge-base": "parent"}

    def git(command, **kwargs):
        """Answer git symbolic-ref and git config from the mocked settings."""
        return subprocess.CompletedProcess(
            command, 0, stdout=answers.get(command[-1], "")
        )

    monkeypatch.setattr(module.subprocess, "run", git)
    monkeypatch.setenv("GE_REVIEW_LOCAL_REF", "HEAD")
    monkeypatch.setenv("GE_REVIEW_REMOTE", "origin")
    status = module.main(["review_receipt.py", str(review), "pushed", "new-base"])
    assert status == (0 if accepted else 1)


def test_refusal_reads_the_pushed_commits_once_for_every_receipt(
    stacked_review, monkeypatch
):
    """Receipts that fall back to commits share one read of each pushed commit."""
    module, review, commits, _, _ = stacked_review
    (review / "second.json").write_text("{}")
    commits["pushed"] = ["p1", "fix", "p2"]
    reads = []
    review_diffs = module._review_diffs

    def counted(base, head):
        """Record each diff read before answering it."""
        reads.append(head)
        return review_diffs(base, head)

    monkeypatch.setattr(module, "_review_diffs", counted)
    assert module.refusal(review, "pushed", "new-base") is not None
    assert sorted(head for head in reads if head in commits["pushed"]) == [
        "fix",
        "p1",
        "p2",
    ]


@pytest.mark.parametrize("fix_first", [False, True], ids=["fix-after", "fix-before"])
def test_older_hook_without_the_pushed_ref_accepts_only_a_later_fix(
    stacked_review, monkeypatch, fix_first
):
    """With no stacked base, only commits after the last reviewed one go unreviewed."""
    module, review, commits, _, remote = stacked_review
    commits["pushed"] = ["p1", "fix", "p2"] if fix_first else ["p1", "p2", "fix"]
    remote["refs/remotes/origin/parent"].add("fix")
    monkeypatch.delenv("GE_REVIEW_LOCAL_REF", raising=False)
    monkeypatch.delenv("GE_REVIEW_REMOTE", raising=False)
    status = module.main(["review_receipt.py", str(review), "pushed", "new-base"])
    assert status == (1 if fix_first else 0)
