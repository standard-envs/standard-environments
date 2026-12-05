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
