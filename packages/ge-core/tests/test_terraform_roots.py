"""infra/terraform-roots.toml, scripts/terraform_roots.py and terraform_apply_root.sh:
every Terraform root is applied or exempt, and no plan loses a secret version."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from retry_stub_support import link_instant_sleep
from test_release_helpers_script import _api, _github, _last

ROOT = Path(__file__).resolve().parents[3]
APPLY = ROOT / "scripts" / "terraform_apply_root.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"
REGISTRY = "infra/terraform-roots.toml"
UNNAMED = "{} has .tf files that " + REGISTRY + " names neither as a root nor a module"


def _roots():
    """Load scripts/terraform_roots.py by path, with scripts/ importable for its
    deploy_decide import."""
    spec = importlib.util.spec_from_file_location(
        "terraform_roots", ROOT / "scripts" / "terraform_roots.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
        spec.loader.exec_module(module)
    return module


def _write(base: Path, files: dict[str, str]) -> Path:
    """Write each relative path's text under *base* and return *base*."""
    for path, text in files.items():
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return base


MODULE = '\n[[modules]]\npath = "infra/modules/db"\n'
GATEWAY_ROOT = '\n[[roots]]\npath = "infra/litellm/gcp"\njob = "gateway"\n'
REGISTRY_BASE = (
    """
[[roots]]
path = "infra/app"
job = "terraform"

[[roots]]
path = "infra/app/bootstrap"
exempt = "one-time state bucket on local state"
"""
    + GATEWAY_ROOT
    + MODULE
)


def _repo(tmp_path: Path, registry: str = REGISTRY_BASE, **extra: str) -> Path:
    """A repo with one module, one root for each job and one exempt root."""
    files = {
        "infra/terraform-roots.toml": registry,
        "infra/app/main.tf": 'module "db" {\n  source = "../modules/db"\n}\n',
        "infra/app/bootstrap/main.tf": 'resource "x" "y" {}\n',
        "infra/litellm/gcp/main.tf": 'resource "x" "g" {}\n',
        "infra/modules/db/main.tf": 'resource "x" "z" {}\n',
    }
    files.update(extra)
    return _write(tmp_path, files)


def test_this_repository_registers_every_root_it_has() -> None:
    """This repository's registry names every .tf directory and passes every check."""
    assert _roots().problems(ROOT) == []


def test_deploy_applies_the_live_roots_in_registry_order() -> None:
    """Deploy's terraform job gets the app's two roots, then the sandboxes', then
    refinement, so a failure of the refinement service's root stops no other."""
    assert _roots().deployed(ROOT) == [
        "infra/control-plane/dev",
        "infra/gcpbatch",
        "infra/sandboxes",
        "infra/refinement",
    ]


def test_deploy_lists_the_roots_each_job_takes() -> None:
    """The gateway job takes its root from the registry, as the terraform job does."""
    roots = _roots()

    assert roots.deployed(ROOT, "gateway") == ["infra/litellm/gcp"]
    assert roots.deployed(ROOT, "terraform") == roots.deployed(ROOT)


def test_each_identity_deploy_passes_is_a_required_variable() -> None:
    """Every TF_VAR_* a deploy job sets names a variable of its roots with no default,
    so a missing secret fails the plan instead of deleting what the value granted."""
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    for job in ("terraform", "gateway"):
        names = [
            k.removeprefix("TF_VAR_")
            for part in (jobs[job], *jobs[job]["steps"])
            for k in part.get("env", {})
            if k.startswith("TF_VAR_")
        ]
        assert names, job
        tf = "".join(
            p.read_text()
            for r in _roots().deployed(ROOT, job)
            for p in (ROOT / r).glob("*.tf")
        )
        for name in names:
            block = re.search(rf'^variable "{name}" {{\n(.*?)^}}', tf, re.S | re.M)
            assert block, f"{job} passes TF_VAR_{name}, which no root of it declares"
            assert not re.search(r"^\s*default\s*=", block.group(1), re.M), name


def test_only_the_apply_step_gets_the_refinement_repository() -> None:
    """The private repository's name and id reach the step that plans and applies, and
    no other step, checkout and third-party actions included."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    holders = [
        (k, part.get("name"))
        for part in (
            workflow,
            *workflow["jobs"].values(),
            *(s for j in workflow["jobs"].values() for s in j.get("steps", ())),
        )
        for k, v in part.get("env", {}).items()
        if "TF_VAR_REFINEMENT" in str(v)
    ]
    assert holders == [
        ("TF_VAR_refinement_repository", "Plan, apply and re-plan each root"),
        ("TF_VAR_refinement_repository_id", "Plan, apply and re-plan each root"),
    ]


def test_the_gate_tests_each_root_with_a_tests_folder(tmp_path: Path) -> None:
    """Each root with a test file in tests/ is tested, applied or exempt; a module is
    not, nor is a root whose tests/ holds only a fixture."""
    repo = _repo(
        tmp_path,
        **{
            "infra/app/tests/app.tftest.hcl": "",
            "infra/app/bootstrap/tests/state.tftest.hcl": "",
            "infra/modules/db/tests/db.tftest.hcl": "",
            "infra/litellm/gcp/tests/fixture.json": "",
        },
    )

    assert _roots().tested(repo) == ["infra/app", "infra/app/bootstrap"]


def test_a_root_with_a_test_file_beside_its_tf_files_is_tested(tmp_path: Path) -> None:
    """`terraform test` also runs a test file in the root itself, so a root holding one
    is tested without a tests/ folder, and its parent root is not."""
    repo = _repo(tmp_path, **{"infra/app/bootstrap/state.tftest.json": "{}"})

    assert _roots().tested(repo) == ["infra/app/bootstrap"]


@pytest.mark.parametrize(
    "kind",
    ["x.tftest.hcl", "x.tftest.json", "tests/x.tftest.hcl", "tests/x.tftest.json"],
)
def test_each_kind_of_test_file_makes_a_root_tested_and_a_folder_so_named_does_not(
    tmp_path: Path, kind: str
) -> None:
    """A test file of each kind `terraform test` reads makes a root tested. A folder of
    that name holds no test, and `terraform test` passes a root holding only one."""
    repo = _repo(tmp_path, **{f"infra/app/{kind}": ""})
    (repo / "infra/app/bootstrap" / kind).mkdir(parents=True)

    assert _roots().tested(repo) == ["infra/app"]


def test_a_folder_named_like_a_terraform_file_is_not_one(tmp_path: Path) -> None:
    """Terraform reads only files, so a folder named `x.tf` or `x.tf.json` neither makes
    its parent a Terraform folder nor is read as a Terraform file."""
    repo = _repo(
        tmp_path,
        **{
            "infra/app/tests/app.tftest.hcl": "",
            "infra/app/conf.tf.json/a.txt": "",
            "infra/docs/notes.tf/b.txt": "",
        },
    )

    assert (_roots().problems(repo), _roots().reads(repo)) == ([], [])


@pytest.mark.parametrize(
    ("files", "code", "out"),
    [({"infra/app/tests/app.tftest.hcl": ""}, 0, "infra/app\n"), ({}, 1, "")],
    ids=["a-root", "none"],
)
def test_the_tested_command_lists_roots_and_refuses_none(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    files: dict[str, str],
    code: int,
    out: str,
) -> None:
    """`tested` prints a root per line for the Makefile loop, and none at all exits red
    on stderr, so the contract cannot pass by testing nothing."""
    repo = _repo(tmp_path, **files)

    done = _roots().main(["tested", "--repo", str(repo)])

    printed = capsys.readouterr()
    assert (done, printed.out, "::error" in printed.err) == (code, out, code == 1)


# Review (#3197), shown invalid: "split the read tests out before 1,000 lines".
# CLAUDE.md sets no file length, Code rule 12 keeps no cap without an incident, and the
# owner ruled this finding a nit (test_plugin_role_runs.py's note); these tests share
# `_roots` and `_repo` with the rest of the file.
def _reading(path: str) -> str:
    """A .tf file whose one local reads *path* relative to `${path.module}`."""
    return 'locals {\n  x = file("${path.module}/' + path + '")\n}\n'


def test_reads_resolves_the_files_each_tested_root_reads(tmp_path: Path) -> None:
    """A tested root's `${path.module}` reads in .tf, .tf.json and test files resolve,
    split, commented or interpolated; untested roots, modules, tests/*.tf go unread."""
    asserted = (
        'run "r" {\n  assert {\n'
        '    condition     = file("${path.module}/tests/fixture.json") != ""\n'
        '    error_message = "empty"\n  }\n}\n'
    )
    split = (
        'locals {\n  y = templatefile(\n    "${path.module}/tpl/cfg.yaml", {}\n  )\n}\n'
    )
    quoted = 'locals {\n  z = "${file("${path.module}/../in/string.sh")}"\n}\n'
    heredoc = (
        'locals {\n  h = <<EOT\n${templatefile("${path.module}/h.tpl", {})}\nEOT\n}\n'
    )
    commented = (
        'locals {\n  c = file(\n    "${path.module}/c.txt" # why\n  )\n'
        '  d = file("${path.module}/d.txt" /* why */)\n'
        '  e = file(/* why */ "${path.module}/e.txt")\n}\n'
    )
    json_read = '{"locals": {"x": "${file(\\"${path.module}/x.sh\\")}"}}\n'
    repo = _repo(
        tmp_path,
        **{
            "infra/app/tests/app.tftest.hcl": asserted,
            "infra/app/root.tftest.hcl": _reading("root.json"),
            "infra/app/reads.tf": _reading("../scripts/start.sh"),
            "infra/app/split.tf": split,
            "infra/app/quoted.tf": quoted,
            "infra/app/heredoc.tf": heredoc,
            "infra/app/commented.tf": commented,
            "infra/app/main.tf.json": json_read,
            "infra/app/tests/helper.tf": _reading("fixture.json"),
            "infra/litellm/gcp/reads.tf": _reading("../config.yaml"),
            "infra/modules/db/reads.tf": _reading("schema.sql"),
        },
    )

    assert _roots().reads(repo) == [
        "infra/app/c.txt",
        "infra/app/d.txt",
        "infra/app/e.txt",
        "infra/app/h.tpl",
        "infra/app/root.json",
        "infra/app/tests/fixture.json",
        "infra/app/tpl/cfg.yaml",
        "infra/app/x.sh",
        "infra/in/string.sh",
        "infra/scripts/start.sh",
    ]


def test_a_json_string_terraform_cannot_decode_is_skipped(tmp_path: Path) -> None:
    """A JSON string with an invalid escape is skipped, as Terraform refuses the file
    anyway; a later string's read is listed, and refused on its own raw line."""
    text = (
        r'{"locals": {"a": "\q",' + "\n"
        r'  "b": "\n\n${file(var.p)} ${file(\"${path.module}/b.txt\")}"}}'
    )
    repo = _repo(
        tmp_path,
        **{"infra/app/tests/app.tftest.hcl": "", "infra/app/main.tf.json": text},
    )

    assert _roots().reads(repo) == ["infra/app/b.txt"]
    assert UNFOLLOWED.format("infra/app/main.tf.json:2") in _roots().problems(repo)


@pytest.mark.parametrize(
    "text",
    [
        'variable "key" {\n  description = "Path to the key file (JSON)"\n}\n',
        "# copy the file (see docs)\nlocals {}\n",
        "// file(var.x) is unused\nlocals {}\n",
        "/* fileset(var.x) */\nlocals {}\n",
        "locals {\n  s = <<-EOT\n    cp file (backup)\n  EOT\n}\n",
        'locals {\n  e = "$${file(var.x)}"\n}\n',
    ],
    ids=[
        "string",
        "hash-comment",
        "slash-comment",
        "block-comment",
        "heredoc",
        "escape",
    ],
)
def test_prose_that_names_a_file_function_is_not_a_read(
    tmp_path: Path, text: str
) -> None:
    """Text Terraform never evaluates, in a string, comment or heredoc, is not a call,
    so `check` passes a root that only mentions one."""
    assert _roots().problems(_repo(tmp_path, **{"infra/app/notes.tf": text})) == []


@pytest.mark.parametrize(
    "body",
    [
        {"variable": {"p": {"default": '${file("a.txt")}'}}},
        {"variable": {"p": {"default": {'${file("a.txt")}': ['${file("b.txt")}']}}}},
        {"variable": [{"p": {"description": '${file("a.txt")}'}}]},
        {"output": {"o": {"value": 1, "description": '${file("a.txt")}'}}},
    ],
    ids=["default", "nested-default", "description-in-a-list", "output-description"],
)
def test_a_value_terraform_json_takes_literally_is_not_a_read(
    tmp_path: Path, body: dict[str, Any]
) -> None:
    """Terraform's JSON syntax takes a variable's default and description and an
    output's description literally, so a call written in one is not a read."""
    files = {"infra/app/notes.tf.json": json.dumps(body)}

    assert _roots().problems(_repo(tmp_path, **files)) == []


def test_a_tree_without_the_registry_reads_nothing(tmp_path: Path) -> None:
    """An older pushed tree has no registry, so the selection finds no reads in it."""
    assert _roots().reads(tmp_path) == []


UNFOLLOWED = (
    '{} reads a path other than "${{path.module}}/<literal>", which the pre-push'
    " selection cannot follow"
)


@pytest.mark.parametrize(
    ("path", "text", "problem"),
    [
        (
            "infra/app/reads.tf",
            "locals {\n  x = file(var.script)\n}\n",
            UNFOLLOWED.format("infra/app/reads.tf:2"),
        ),
        (
            "infra/app/reads.tf",
            _reading("${var.name}.sh"),
            UNFOLLOWED.format("infra/app/reads.tf:2"),
        ),
        (
            "infra/modules/db/reads.tf",
            _reading("schema.sql"),
            "infra/modules/db/reads.tf:2 reads a file from a module, which the"
            " pre-push selection does not follow",
        ),
        (
            "infra/app/main.tf.json",
            '{"locals": {"x": "${join(\\"\\", [file(var.script)])}"}}\n',
            UNFOLLOWED.format("infra/app/main.tf.json:1"),
        ),
        (
            "infra/app/reads.tf",
            "locals {\r\n  a = <<EOT\r\nsee file(notes)\r\nEOT\r\n"
            "  x = file(var.x)\r\n}\r\n",
            UNFOLLOWED.format("infra/app/reads.tf:5"),
        ),
        (
            "infra/app/tests/reads.tftest.hcl",
            "variables {\n  x = file(var.x)\n}\n",
            UNFOLLOWED.format("infra/app/tests/reads.tftest.hcl:2"),
        ),
        (
            "infra/app/reads.tf",
            "locals {\n  a = <<EOT\nx\n  EOT\n  y = file(var.x)\n}\n",
            UNFOLLOWED.format("infra/app/reads.tf:5"),
        ),
        (
            "infra/app/tests/reads.tftest.json",
            '{\n  "variables": {"x": "${file(var.x)}"}\n}\n',
            UNFOLLOWED.format("infra/app/tests/reads.tftest.json:2"),
        ),
        (
            "infra/app/reads.tftest.json",
            '{"variables": {"x": "${file(var.x)}"}}\n',
            UNFOLLOWED.format("infra/app/reads.tftest.json:1"),
        ),
        (
            "infra/app/reads.tf",
            'locals {\n  x = file("${path.module}/data/" + var.name)\n}\n',
            UNFOLLOWED.format("infra/app/reads.tf:2"),
        ),
        (
            "infra/app/main.tf.json",
            '{"locals": {"m": {"${file(var.p)}": 1}}}\n',
            UNFOLLOWED.format("infra/app/main.tf.json:1"),
        ),
        (
            "infra/app/main.tf.json",
            '{"variable": {"p": {"validation": {"error_message": "${file(var.p)}"}}}}',
            UNFOLLOWED.format("infra/app/main.tf.json:1"),
        ),
        (
            "infra/app/main.tf.json",
            '{"output": {"o": {"value": "${file(var.p)}", "description": "x"}}}\n',
            UNFOLLOWED.format("infra/app/main.tf.json:1"),
        ),
        (
            "infra/app/main.tf.json",
            '{"locals": {"description": "${file(var.p)}"}}\n',
            UNFOLLOWED.format("infra/app/main.tf.json:1"),
        ),
    ],
    ids=[
        "variable",
        "interpolated",
        "module",
        "json",
        "crlf",
        "test-file",
        "indented",
        "test-json",
        "root-test-json",
        "suffix",
        "json-key",
        "json-validation",
        "json-output-value",
        "json-local-named-description",
    ],
)
def test_a_read_the_selection_cannot_follow_is_refused(
    tmp_path: Path, path: str, text: str, problem: str
) -> None:
    """`check` names the file and line of a read the pre-push selection would miss, in
    any root, tested or not, and any read at all in a module."""
    assert _roots().problems(_repo(tmp_path, **{path: text})) == [problem]


@pytest.mark.parametrize(
    ("call", "link", "target", "read"),
    [
        ('file("${path.module}/run.sh")', "infra/app/run.sh", "shared/a.sh", "run.sh"),
        (
            'fileset("${path.module}/conf", "*")',
            "infra/app/conf/a.sh",
            "shared/a.sh",
            "conf",
        ),
        ('file("${path.module}/data/a.sh")', "infra/app/data", "shared", "data/a.sh"),
    ],
    ids=["file", "below-a-folder", "folder-on-the-way"],
)
def test_a_read_through_a_symlink_is_refused(
    tmp_path: Path, call: str, link: str, target: str, read: str
) -> None:
    """`check` refuses a read whose path is, holds or passes through a symlink: the
    selection matches changed paths at or below the read, never the link's target."""
    repo = _repo(tmp_path, **{"infra/app/reads.tf": f"locals {{\n  x = {call}\n}}\n"})
    _write(repo, {"shared/a.sh": ""})
    (repo / link).parent.mkdir(parents=True, exist_ok=True)
    os.symlink(repo / target, repo / link)

    assert _roots().problems(repo) == [
        f"infra/app/reads.tf:2 reads infra/app/{read} through a symlink, which the"
        " pre-push selection does not follow"
    ]


# Review (#3227), shown invalid: "split the read tests into their own module". This is
# the one test module for scripts/terraform_roots.py, as each script has one, and
# larger ones stand (test_prepush_scope.py, 2,814 lines); a split is not this fix.
@pytest.mark.parametrize(
    ("pattern", "link", "target", "refused"),
    [
        ("*.json", "notes.txt", "shared/a.sh", False),
        ("*.json", "b.json", "shared/a.json", True),
        ("**/*.json", "sub", "shared", True),
        ("{a,b}.txt", "notes.md", "shared/a.sh", True),
        ("**/*.json", "sub", "other", True),
        ("*.json", "assets.json", "shared", True),
    ],
    ids=[
        "unselected",
        "selected",
        "selected-below-a-linked-folder",
        "brace-set",
        "linked-folder-without-a-match",
        "selected-link-to-a-folder",
    ],
)
def test_a_fileset_refuses_only_links_its_pattern_selects(
    tmp_path: Path, pattern: str, link: str, target: str, refused: bool
) -> None:
    """A one-segment fileset pattern limits the link check to what it selects; one that
    can reach a subfolder, or a `{a,b}` set, checks the whole folder."""
    call = f'fileset("${{path.module}}/conf", "{pattern}")'
    repo = _repo(tmp_path, **{"infra/app/reads.tf": f"locals {{\n  x = {call}\n}}\n"})
    files = ("infra/app/conf/a.json", "shared/a.sh", "shared/a.json", "other/a.sh")
    _write(repo, dict.fromkeys(files, ""))
    os.symlink(repo / target, repo / "infra/app/conf" / link)

    refusal = (
        "infra/app/reads.tf:2 reads infra/app/conf through a symlink, which the"
        " pre-push selection does not follow"
    )
    assert _roots().problems(repo) == ([refusal] if refused else [])


@pytest.mark.parametrize(
    "call",
    [
        'fileset("${path.module}/conf", /* note */ "*.json")',
        'fileset("${path.module}/conf", "*.json" /* note */)',
        'fileset("${path.module}/conf", # note\n    "*.json")',
    ],
    ids=["before-the-pattern", "after-the-pattern", "line-comment"],
)
@pytest.mark.parametrize(("link", "refused"), [("notes.txt", False), ("b.json", True)])
def test_a_comment_beside_a_fileset_pattern_keeps_the_pattern(
    tmp_path: Path, call: str, link: str, refused: bool
) -> None:
    """Terraform reads a fileset's pattern past a comment, so the link check still
    counts only the links that pattern selects."""
    repo = _repo(tmp_path, **{"infra/app/reads.tf": f"locals {{\n  x = {call}\n}}\n"})
    _write(repo, {"infra/app/conf/a.json": "", "shared/a.json": ""})
    os.symlink(repo / "shared/a.json", repo / "infra/app/conf" / link)

    refusal = (
        "infra/app/reads.tf:2 reads infra/app/conf through a symlink, which the"
        " pre-push selection does not follow"
    )
    assert _roots().problems(repo) == ([refusal] if refused else [])


@pytest.mark.parametrize(
    ("link", "target", "yields", "pattern"),
    [
        ("infra/app/conf/a.sh", "shared/a.sh", 1, None),
        ("infra/app/conf", "shared", 0, None),
        ("infra/app/conf/sub", "shared", 1, "**/*.json"),
    ],
    ids=["link-inside", "linked-read", "recursive-pattern"],
)
def test_the_link_check_stops_at_the_first_link(
    tmp_path: Path, link: str, target: str, yields: int, pattern: str | None
) -> None:
    """The check stops at the first link it meets: a linked read never starts the walk
    of its target, and a link inside a folder ends it, whatever the fileset pattern."""
    _write(tmp_path, {"shared/a.sh": ""})
    (tmp_path / link).parent.mkdir(parents=True, exist_ok=True)
    os.symlink(tmp_path / target, tmp_path / link)

    def walk(self: Path, pattern: str) -> Iterator[Path]:
        """Yield the link *yields* times, then fail: walking further is the bug."""
        for _ in range(yields):
            yield tmp_path / link
        raise AssertionError(f"walked {self} past the first link")

    with patch.object(Path, "rglob", walk):
        assert _roots()._through_link(tmp_path, "infra/app/conf", pattern)


@pytest.mark.parametrize("pattern", [None, "*.json", "**/*.json"])
def test_the_link_check_runs_on_the_oldest_python_the_project_allows(
    tmp_path: Path, pattern: str | None
) -> None:
    """requires-python is 3.12, whose Path.glob and rglob take no `recurse_symlinks`, so
    each pattern kind is checked through 3.12's signatures (mypy targets 3.13)."""
    _write(tmp_path, {"infra/app/conf/a.json": ""})
    glob = Path.glob

    def glob_312(
        self: Path, pattern: str, *, case_sensitive: bool | None = None
    ) -> Iterator[Path]:
        """Path.glob as Python 3.12 declares it."""
        return glob(self, pattern, case_sensitive=case_sensitive)

    def rglob_312(
        self: Path, pattern: str, *, case_sensitive: bool | None = None
    ) -> Iterator[Path]:
        """Path.rglob as Python 3.12 declares it; 3.13's own rglob calls self.glob
        with `recurse_symlinks`, so this one goes to the real glob directly."""
        return glob(self, f"**/{pattern}", case_sensitive=case_sensitive)

    with patch.object(Path, "glob", glob_312), patch.object(Path, "rglob", rglob_312):
        assert not _roots()._through_link(tmp_path, "infra/app/conf", pattern)


def test_a_read_inside_a_template_is_refused(tmp_path: Path) -> None:
    """A templatefile template can call file() itself, where no `${path.module}` anchors
    the path, so `check` names each read in its interpolations and none in its text."""
    calls = 'locals {\n  t = templatefile("${path.module}/t.tftpl", {})\n}\n'
    template = '#!/bin/sh\necho "file (none)" $${file(x)}\nkey=${file("k.pem")}\n'
    files = {"infra/app/reads.tf": calls, "infra/app/t.tftpl": template}

    problems = _roots().problems(_repo(tmp_path, **files))

    assert problems == [UNFOLLOWED.format("infra/app/t.tftpl:3")]


def test_registered_roots_and_modules_pass(tmp_path: Path) -> None:
    """A registry naming each root and module under infra/ passes."""
    assert _roots().problems(_repo(tmp_path)) == []


def test_an_unregistered_root_is_refused(tmp_path: Path) -> None:
    """A directory of .tf files the registry does not name is refused."""
    repo = _repo(tmp_path, **{"infra/new/main.tf": 'resource "x" "n" {}\n'})

    assert _roots().problems(repo) == [UNNAMED.format("infra/new")]


def test_a_commented_module_source_hides_no_root(tmp_path: Path) -> None:
    """A `source` line in a comment made infra/hidden a module, so it went unregistered;
    only the registry says what a module is now, and no .tf file is read."""
    repo = _repo(
        tmp_path,
        **{
            "infra/app/notes.tf": '/*\n  source = "../hidden"\n*/\n',
            "infra/hidden/main.tf": 'resource "x" "h" {}\n',
        },
    )

    assert _roots().problems(repo) == [UNNAMED.format("infra/hidden")]


def test_an_unregistered_module_is_refused(tmp_path: Path) -> None:
    """A module the registry does not name is refused, as a root is."""
    repo = _repo(tmp_path, REGISTRY_BASE.removesuffix(MODULE))

    assert _roots().problems(repo) == [UNNAMED.format("infra/modules/db")]


@pytest.mark.parametrize(
    "entry",
    [
        '[[roots]]\npath = "infra/gone"\njob = "terraform"',
        '[[modules]]\npath = "infra/gone"',
    ],
    ids=["root", "module"],
)
def test_an_entry_naming_no_directory_is_refused(tmp_path: Path, entry: str) -> None:
    """A root or module entry whose path holds no .tf files is refused."""
    repo = _repo(tmp_path, f"{REGISTRY_BASE}\n{entry}\n")

    assert _roots().problems(repo) == [
        f"infra/gone is in {REGISTRY} but has no .tf files"
    ]


@pytest.mark.parametrize(
    ("entry", "path"),
    [
        ('[[roots]]\npath = "infra/app"\njob = "terraform"', "infra/app"),
        ('[[roots]]\npath = "infra/modules/db"\njob = "terraform"', "infra/modules/db"),
    ],
    ids=["root-twice", "module-and-root"],
)
def test_a_path_named_twice_is_refused(tmp_path: Path, entry: str, path: str) -> None:
    """Review finding 2026-12-01: a path named twice, as two roots or a root and a
    module, passed `check`, so Deploy applied it twice or applied a module as a root."""
    repo = _repo(tmp_path, f"{REGISTRY_BASE}\n{entry}\n")

    assert _roots().problems(repo) == [f"{path} is in {REGISTRY} more than once"]


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ('job = "terraform"\nexempt = "both"', "names both a job and exempt"),
        ("", "names neither a job nor exempt with its reason"),
        ('exempt = "  "', "names neither a job nor exempt with its reason"),
        ('job = "nightly"', f"names job nightly, which takes no roots from {REGISTRY}"),
        ('job = "build"', f"names job build, which takes no roots from {REGISTRY}"),
        ('job = "terraform"', None),
    ],
)
def test_each_entry_is_applied_by_a_deploy_job_or_exempt_with_a_reason(
    tmp_path: Path, entry: str, problem: str | None
) -> None:
    """Each root names a job that takes its roots from the registry (terraform or
    gateway), or only an exemption reason."""
    registry = (
        f'[[roots]]\npath = "infra/app"\n{entry}\n\n'
        '[[roots]]\npath = "infra/app/bootstrap"\nexempt = "one-time"\n'
        f"{GATEWAY_ROOT}{MODULE}"
    )

    assert _roots().problems(_repo(tmp_path, registry)) == (
        [f"infra/app {problem}"] if problem else []
    )


ONE_ROOT = REGISTRY + " gives job gateway {} roots; it applies exactly one"
NOT_ONE = "::error title=Terraform root not deployed::" + ONE_ROOT + "\n"


@pytest.mark.parametrize(
    ("count", "code", "out", "err"),
    [
        (0, 1, "", NOT_ONE.format(0)),
        (1, 0, "infra/gw0\n", ""),
        (2, 1, "", NOT_ONE.format(2)),
    ],
)
def test_one_refuses_a_job_without_exactly_one_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    count: int,
    code: int,
    out: str,
    err: str,
) -> None:
    """The gateway job plans one root, so `--one` exits red on none or two. The error
    goes to stderr, since the job reads the root from stdout."""
    gateways = "".join(
        f'\n[[roots]]\npath = "infra/gw{i}"\njob = "gateway"\n' for i in range(count)
    )
    repo = _write(tmp_path, {REGISTRY: REGISTRY_BASE.replace(GATEWAY_ROOT, gateways)})

    done = _roots().main(["deploy", "--job", "gateway", "--one", "--repo", str(repo)])

    printed = capsys.readouterr()
    assert (done, printed.out, printed.err) == (code, out, err)


LITELLM_EXEMPT = '\n[[roots]]\npath = "infra/litellm/gcp"\nexempt = "moved"\n'


@pytest.mark.parametrize(
    ("gateways", "extra", "problem"),
    [
        (LITELLM_EXEMPT, None, ONE_ROOT.format(0)),
        (
            GATEWAY_ROOT + '\n[[roots]]\npath = "infra/litellm/aws"\njob = "gateway"\n',
            "infra/litellm/aws",
            ONE_ROOT.format(2),
        ),
        (
            LITELLM_EXEMPT + '\n[[roots]]\npath = "infra/gateway"\njob = "gateway"\n',
            "infra/gateway",
            "infra/gateway names job gateway, which runs only on a change under "
            "infra/litellm/",
        ),
    ],
    ids=["none", "two", "outside-its-tree"],
)
def test_check_refuses_gateway_roots_the_gateway_job_cannot_apply(
    tmp_path: Path, gateways: str, extra: str | None, problem: str
) -> None:
    """Review 2026-12-01: the gateway job applies one root, and only when infra/litellm/
    changes, so `check` on every merge refuses none, two, or one outside that tree."""
    files = {f"{extra}/main.tf": 'resource "x" "w" {}\n'} if extra else {}
    repo = _repo(tmp_path, REGISTRY_BASE.replace(GATEWAY_ROOT, gateways), **files)

    found = _roots().problems(repo)

    assert found == [problem]


# -- check-plan, on `terraform show -json` of a saved plan -----------------------

#: A secret's value, in clear in a saved plan's JSON; no output may carry it.
CLEAR = "sk-or-v1-value-in-clear"
PASSED = "the plan destroys no secret version and leaves none on a policy but ABANDON\n"
NOT_KEPT = "::error title=Secret version not kept::google_secret_manager_secret_version"


def _values(policy: str | None) -> dict[str, Any]:
    """A secret version's before or after values as a saved plan holds them."""
    values = {"secret": "projects/p/secrets/s", "secret_data": CLEAR, "enabled": True}
    return values if policy is None else {**values, "deletion_policy": policy}


def _version(
    actions: list[str], before: dict | None, after: dict | None, **extra: str
) -> dict[str, Any]:
    """A secret version's entry in `resource_changes`, as Terraform 1.16.4 writes it."""
    return {
        "address": "google_secret_manager_secret_version.config",
        "mode": "managed",
        "type": "google_secret_manager_secret_version",
        "name": "config",
        "change": {
            "actions": actions,
            "before": before,
            "after": after,
            "after_unknown": {},
            "before_sensitive": {"secret_data": True} if before else False,
            "after_sensitive": {"secret_data": True} if after else False,
        },
        **extra,
    }


def _plan(*changes: dict[str, Any]) -> dict[str, Any]:
    """A saved plan's JSON as Terraform 1.16.4 writes it (jsonplan 1.2), which leaves
    `resource_changes` out when there are none."""
    plan: dict[str, Any] = {"format_version": "1.2", "terraform_version": "1.16.4"}
    return {**plan, "resource_changes": list(changes)} if changes else plan


#: The saved plan of a root with nothing to change.
NO_CHANGES = _plan()


def _check_plan(
    plan: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str]:
    """Run `check-plan` on *plan* and return its exit code and all it printed."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(plan)))
    code = _roots().main(["check-plan"])
    printed = capsys.readouterr()
    return code, printed.out + printed.err


@pytest.mark.parametrize("held", ["DELETE", "DISABLE", None])
@pytest.mark.parametrize(
    ("actions", "extra"),
    [
        (["delete", "create"], {}),
        (["create", "delete"], {}),
        (["delete"], {}),
        (["delete"], {"deposed": "00000001"}),
    ],
    ids=["replace", "create-before-destroy", "destroy", "deposed"],
)
def test_a_plan_that_destroys_a_secret_version_is_refused(
    held: str | None,
    actions: list[str],
    extra: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Terraform destroys with the policy in its state, so deleting a version whose
    state is not ABANDON (the 2026-11-30 apply) is refused by address, never value."""
    after = None if actions == ["delete"] else _values("ABANDON")
    plan = _plan(_version(actions, _values(held), after, **extra))

    code, out = _check_plan(plan, monkeypatch, capsys)

    assert code == 1 and out.startswith(NOT_KEPT)
    assert CLEAR not in out


@pytest.mark.parametrize("planned", ["DELETE", "DISABLE", None])
@pytest.mark.parametrize("actions", [["create"], ["update"], ["no-op"]])
def test_a_version_planned_on_another_policy_is_refused(
    planned: str | None,
    actions: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Review finding 2026-11-30 (a state-only change back to DELETE): a version planned
    on a policy but ABANDON is refused before a later replace can destroy it."""
    befores = {"create": None, "update": _values("ABANDON"), "no-op": _values(planned)}
    plan = _plan(_version(actions, befores[actions[0]], _values(planned)))

    code, out = _check_plan(plan, monkeypatch, capsys)

    assert code == 1 and out.startswith(NOT_KEPT)
    assert 'deletion_policy = "ABANDON"' in out and CLEAR not in out


def test_a_policy_known_only_after_apply_is_refused_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Review finding 2026-12-01: Terraform leaves a value unknown until apply out of
    `after` and marks it in `after_unknown`, so the refusal says unknown, not unset."""
    version = _version(["create"], None, _values(None))
    version["change"]["after_unknown"] = {"deletion_policy": True}

    code, out = _check_plan(_plan(version), monkeypatch, capsys)

    assert code == 1 and out.startswith(NOT_KEPT)
    assert "planned on deletion_policy unknown;" in out and CLEAR not in out


@pytest.mark.parametrize(
    "plan",
    [
        _plan(
            _version(["delete", "create"], _values("ABANDON"), _values("ABANDON")),
            _version(["create"], None, _values("ABANDON")),
            _version(["no-op"], _values("ABANDON"), _values("ABANDON")),
            _version(["update"], _values("DELETE"), _values("ABANDON")),
            _version(["forget"], _values("DELETE"), None),
            {
                **_version(["read"], None, _values(None)),
                "address": "data.google_secret_manager_secret_version.config",
                "mode": "data",
            },
            {
                "address": "google_storage_bucket.b",
                "mode": "managed",
                "type": "google_storage_bucket",
                "change": {"actions": ["delete"], "before": {}, "after": None},
            },
        ),
        _plan(),
    ],
    ids=["keeps-every-version", "no-resources"],
)
def test_a_plan_that_only_abandons_replaced_versions_passes(
    plan: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Replacing, creating, keeping or moving a version onto ABANDON passes, as do
    forgetting one, reading the data source and any other resource's change."""
    assert _check_plan(plan, monkeypatch, capsys) == (0, PASSED)


@pytest.mark.parametrize(
    "plan", [{"format_version": "2.0"}, {}], ids=["format-2", "no-format"]
)
def test_a_plan_in_an_unknown_format_is_refused(
    plan: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only the 1.x JSON plan format is read; any other is refused, never passed."""
    code, out = _check_plan(plan, monkeypatch, capsys)

    assert code == 1 and out.startswith("::error title=Terraform plan not read::")


def test_the_release_waits_for_the_terraform_apply() -> None:
    """The release reads the main VM's metadata (ge-zero-instance) that the terraform
    job writes, so it starts only once that job ends, whatever its result."""
    apply = yaml.safe_load(WORKFLOW.read_text())["jobs"]["apply"]

    assert "terraform" in apply["needs"]
    assert apply["if"].startswith("always()")


def test_check_exits_red_with_an_annotation(tmp_path: Path) -> None:
    """`check` exits 1 and prints an error annotation per problem."""
    repo = _repo(tmp_path, **{"infra/new/main.tf": 'resource "x" "n" {}\n'})
    done = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "terraform_roots.py"),
            "check",
            "--repo",
            str(repo),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 1
    assert done.stdout.startswith(
        "::error title=Terraform root not deployed::infra/new"
    )


# -- terraform_apply_root.sh, against a fake terraform -------------------------


def _fake_terraform(
    tmp_path: Path,
    plans: list[int],
    apply_code: int,
    show: dict[str, Any] | None,
    blips: dict[str, int] | None = None,
) -> Path:
    """A `terraform` that logs each call, plans per *plans*, shows *show* (a failure
    when None), and fails the first *blips*[sub] calls of a subcommand as a blip."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    link_instant_sleep(bin_dir)
    for sub, left in (blips or {}).items():
        (tmp_path / f"blip-{sub}").write_text(f"{left}\n")
    plan_codes = tmp_path / "plans"
    plan_codes.write_text("".join(f"{code}\n" for code in plans))
    (tmp_path / "show.json").write_text(json.dumps(show))
    shown = f'cat "{tmp_path}/show.json"' if show is not None else "exit 1"
    script = bin_dir / "terraform"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$*" >> "{tmp_path}/calls"\n'
        "for sub in init plan apply; do\n"
        f'  f="{tmp_path}/blip-$sub"\n'
        '  if [[ "$*" == *" $sub "* && -s "$f" ]] && read -r left < "$f"'
        ' && [ "$left" -gt 0 ]; then\n'
        '    echo $((left - 1)) > "$f"\n'
        '    echo "dial tcp [2001:4860:4860::8888]:443: connect:'
        ' network is unreachable" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "done\n"
        'case "$*" in\n'
        f'  *" show -json "*) {shown} ;;\n'
        '  *" plan "*)\n'
        f'    code="$(head -n 1 "{plan_codes}")"; sed -i.bak 1d "{plan_codes}"\n'
        '    exit "$code" ;;\n'
        f'  *" apply "*) exit {apply_code} ;;\n'
        "esac\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def _fake_gcloud(bin_dir: Path, tmp_path: Path, code: int = 0) -> None:
    """A `gcloud` that logs each token it mints as `gcloud mint` and exits *code*."""
    script = bin_dir / "gcloud"
    script.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "gcloud mint" >> "{tmp_path}/calls"\n'
        f"[ {code} -eq 0 ] && echo token-$RANDOM\n"
        f"exit {code}\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)


def _apply(
    tmp_path: Path,
    plans: list[int],
    apply_code: int = 0,
    gcloud: int = 0,
    *flags: str,
    show: dict[str, Any] | None = NO_CHANGES,
    blips: dict[str, int] | None = None,
):
    """Run the apply script on a root in *tmp_path* with a fake terraform and gcloud,
    passing *flags* before the root."""
    _write(tmp_path, {"infra/app/x.auto.tfvars": 'project_id = "proj-1"\n'})
    bin_dir = _fake_terraform(tmp_path, plans, apply_code, show, blips)
    _fake_gcloud(bin_dir, tmp_path, gcloud)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path / "rt"),
    }
    done = subprocess.run(
        ["bash", str(APPLY), *flags, "infra/app"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    calls = (tmp_path / "calls").read_text().splitlines()
    return done, [call.split()[1] for call in calls]


@pytest.mark.parametrize(
    ("plans", "template", "check", "rc"),
    [
        ([0], "se-gateway-one", False, 0),
        ([2, 0], "se-gateway-two", False, 0),
        ([0], "", False, 0),
        ([0], "se-gateway-one", True, 0),
        ([2, 2], "se-gateway-one", False, 1),
        ([0], None, False, 1),
    ],
)
def test_applied_gateway_template_reaches_success_status(
    tmp_path: Path, plans: list[int], template: str | None, check: bool, rc: int
) -> None:
    """Carry the applied template identity on success, omitting disabled gateways."""
    _write(tmp_path, {"infra/sandboxes/x.auto.tfvars": 'project_id = "proj-1"\n'})
    binaries = _fake_terraform(tmp_path, plans, 0, NO_CHANGES)
    _fake_gcloud(binaries, tmp_path)
    outputs = (
        {
            "gateway_instance_template": {
                "value": template,
                "type": "string",
                "sensitive": False,
            }
        }
        if template
        else {}
    )
    with (binaries / "terraform").open("a") as script:
        script.write(
            'if [[ "$*" == "-chdir=infra/sandboxes output -json" ]]; then\n'
            '[[ $TF_DATA_DIR == "$RUNNER_TEMP/terraform/infra-sandboxes" ]] || exit 1\n'
            f"  [[ {int(template is not None)} == 1 ]] || exit 1\n"
            f"  echo '{json.dumps(outputs)}'\nfi\n"
        )
    target = tmp_path / "env"
    target.touch()
    env = {
        **os.environ,
        "PATH": f"{binaries}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_ENV": str(target),
        "GITHUB_REPOSITORY": "o/r",
        "DEPLOYMENT_ID": "1",
        "GITHUB_SERVER_URL": "https://example.org",
        "GITHUB_RUN_ID": "1",
    }
    flags = ["--check"] if check else []
    done = subprocess.run(
        ["bash", str(APPLY), *flags, "infra/sandboxes"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
    )
    assert done.returncode == rc, done.stderr
    if check or rc:
        assert target.read_text() == ""
        if check or plans[-1] == 2:
            assert "output -json" not in (tmp_path / "calls").read_text()
        return
    assert template is not None
    digest = hashlib.sha256(template.encode()).hexdigest()
    assert target.read_text() == (
        f"GATEWAY_TEMPLATE_HASH={digest}\n" if template else ""
    )
    for line in target.read_text().splitlines():
        key, value = line.split("=", 1)
        env[key] = value
    run = _steps()["Record the outcome"]["run"]
    for outcome in ("success", "failure"):
        subprocess.run(
            ["bash", "-c", 'gh() { printf "%s\\n" "$@" >args; }\n' + run],
            cwd=tmp_path,
            env=dict(env, OUTCOME=outcome),
            check=True,
            capture_output=True,
        )
        args = (tmp_path / "args").read_text().splitlines()
        assert f"state={outcome}" in args
        assert [a for a in args if a.startswith("description=")] == (
            [f"description=gateway-template={digest}"]
            if template and outcome == "success"
            else []
        )


def test_an_empty_plan_is_checked_and_applies_nothing(tmp_path: Path) -> None:
    """With no changes planned, the saved plan is still checked, so every merge's Deploy
    reads each root's plan, and the root is neither applied nor re-planned."""
    done, calls = _apply(tmp_path, [0])

    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == ["mint", "init", "plan", "show"]
    assert PASSED in done.stdout


def test_a_non_empty_plan_is_applied_and_checked_by_a_fresh_plan(
    tmp_path: Path,
) -> None:
    """A plan with changes is checked and applied, then planned again from the state
    bucket."""
    done, calls = _apply(tmp_path, [2, 0])

    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == ["mint", "init", "plan", "show", "mint", "apply", "mint", "plan"]
    lines = (tmp_path / "calls").read_text().splitlines()
    assert "-backend-config=bucket=proj-1-tfstate" in lines[1]
    # The check and the apply read the plan the first plan saved, never a fresh one.
    saved = next(arg for arg in lines[2].split() if arg.startswith("-out="))
    assert lines[3].split()[-1] == lines[5].split()[-1] == saved.removeprefix("-out=")
    assert "-out=" not in lines[7]


@pytest.mark.parametrize(
    "show",
    [
        _plan(_version(["delete", "create"], _values("DELETE"), _values("ABANDON"))),
        None,
    ],
    ids=["destroys-a-version", "unreadable"],
)
def test_a_plan_the_check_refuses_stops_before_the_apply(
    tmp_path: Path, show: dict[str, Any] | None
) -> None:
    """A saved plan that would destroy a secret version, or that `show` cannot read,
    stops the root red before its apply, and no secret value reaches the log."""
    done, calls = _apply(tmp_path, [2], show=show)

    assert done.returncode == 1
    assert calls == ["mint", "init", "plan", "show"]
    assert "::error title=Terraform not applied::infra/app" in done.stdout
    assert CLEAR not in done.stdout + done.stderr


def test_each_token_is_masked_in_the_log(tmp_path: Path) -> None:
    """Review finding 2026-11-30: one token for every root could expire mid-apply."""
    done, _ = _apply(tmp_path, [2, 0])

    masks = [line for line in done.stdout.splitlines() if "::add-mask::" in line]
    assert len(masks) == 3 and all(m.startswith("::add-mask::token-") for m in masks)


def test_no_token_stops_the_root_before_terraform_runs(tmp_path: Path) -> None:
    """Without a gcloud token the root stops red before Terraform runs."""
    done, calls = _apply(tmp_path, [0], gcloud=1)

    assert done.returncode == 1
    assert calls == ["mint"]
    assert "no gcloud access token" in done.stdout


def test_changes_left_after_the_apply_turn_the_step_red(tmp_path: Path) -> None:
    """Changes a fresh plan still shows after the apply turn the step red."""
    done, calls = _apply(tmp_path, [2, 2])

    assert done.returncode == 1
    assert calls == ["mint", "init", "plan", "show", "mint", "apply", "mint", "plan"]
    assert "::error title=Terraform drift::infra/app" in done.stdout


def test_a_failed_plan_after_the_apply_turns_the_step_red(tmp_path: Path) -> None:
    """Review finding 2026-11-30: an apply the fresh plan cannot check stays red."""
    done, calls = _apply(tmp_path, [2, 1])

    assert done.returncode == 1
    assert calls == ["mint", "init", "plan", "show", "mint", "apply", "mint", "plan"]
    assert "::error title=Terraform drift::infra/app" in done.stdout
    assert "the root is unverified" in done.stdout


@pytest.mark.parametrize(("plan", "code"), [(0, 0), (2, 1), (1, 1)])
def test_a_check_only_plans_and_turns_red_on_what_remains(
    tmp_path: Path, plan: int, code: int
) -> None:
    """`--check`, which the gateway job runs after its targeted apply, applies nothing
    and fails as Terraform drift when a fresh plan shows changes or fails."""
    done, calls = _apply(tmp_path, [plan], 0, 0, "--check")

    assert done.returncode == code, done.stdout + done.stderr
    assert calls == ["mint", "init", "mint", "plan"]
    assert "-out=" not in (tmp_path / "calls").read_text().splitlines()[-1]
    assert ("::error title=Terraform drift::infra/app" in done.stdout) == bool(code)


def test_a_failed_apply_turns_the_step_red(tmp_path: Path) -> None:
    """A failed apply turns the step red without a fresh plan."""
    done, calls = _apply(tmp_path, [2], apply_code=1)

    assert done.returncode == 1
    assert calls == ["mint", "init", "plan", "show", "mint", "apply"]
    assert "::error title=Terraform not applied::infra/app" in done.stdout


def test_a_failed_plan_turns_the_step_red(tmp_path: Path) -> None:
    """A failed first plan turns the step red without an apply."""
    done, calls = _apply(tmp_path, [1])

    assert done.returncode == 1
    assert calls == ["mint", "init", "plan"]
    assert "::error title=Terraform not applied::infra/app" in done.stdout


@pytest.mark.parametrize(
    ("blips", "expected"),
    [
        ({"init": 2}, ["mint", "init", "init", "init", "plan", "show"]),
        ({"plan": 2}, ["mint", "init", "plan", "plan", "plan", "show"]),
    ],
)
def test_a_network_blip_in_init_or_the_first_plan_is_retried(
    tmp_path: Path, blips: dict[str, int], expected: list[str]
) -> None:
    """Deploy 46799254696 attempt 1 died on `network is unreachable` in a read-only
    stage; two blips there now clear and the root is planned as usual."""
    done, calls = _apply(tmp_path, [0], blips=blips)

    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == expected
    assert done.stderr.count("::warning title=Network retry::terraform") == 2


def test_a_network_blip_in_the_fresh_plan_is_retried(tmp_path: Path) -> None:
    """The re-plan that proves a root converged reads only, so a blip there retries."""
    done, calls = _apply(tmp_path, [0], 0, 0, "--check", blips={"plan": 1})

    assert done.returncode == 0, done.stdout + done.stderr
    assert calls == ["mint", "init", "mint", "plan", "plan"]


def test_a_blip_that_never_clears_fails_the_root_after_the_last_retry(
    tmp_path: Path,
) -> None:
    """Four tries of init (the first and three retries), then the step turns red."""
    done, calls = _apply(tmp_path, [0], blips={"init": 99})

    assert done.returncode == 1
    assert calls == ["mint", "init", "init", "init", "init"]
    assert "::error title=Terraform not applied::infra/app: init failed" in done.stdout


def test_a_network_blip_during_the_apply_is_not_retried(tmp_path: Path) -> None:
    """A drop mid-apply can leave a held state lock or a partial apply, so a blind
    second apply would hide it; the step fails as it did before."""
    done, calls = _apply(tmp_path, [2], blips={"apply": 1})

    assert done.returncode == 1
    assert calls == ["mint", "init", "plan", "show", "mint", "apply"]
    assert "::error title=Terraform not applied::infra/app: apply failed" in done.stdout
    assert "Network retry" not in done.stderr


# -- deploy.yml's terraform job ------------------------------------------------


def _job() -> dict:
    """deploy.yml's terraform job."""
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["terraform"]


def test_the_job_applies_merges_only_one_at_a_time_and_pauses_with_deploy() -> None:
    """The job runs one apply at a time, after build (a failed one applies nothing, a
    skipped one still applies, ADR-0028), pauses with Deploy, and skips a tick that has
    nothing to ship, since merely starting would open an environment Deployment."""
    job = _job()

    assert job["needs"] == ["pending", "build"]
    assert job["if"] == (
        "!cancelled() && needs.pending.result == 'success'"
        " && needs.pending.outputs.noop != 'true'"
        " && (needs.build.result == 'success' || needs.build.result == 'skipped')"
        " && github.event_name == 'workflow_run' && vars.DEPLOY_PAUSED != 'true'"
    )
    assert job["concurrency"] == {
        "group": "terraform-apply",
        "cancel-in-progress": False,
    }
    assert job["environment"] == "production"


def test_the_job_refuses_unregistered_roots_before_it_applies_any() -> None:
    """The registry check runs before any root is planned."""
    runs = [step.get("run", "") for step in _job()["steps"]]
    check = next(i for i, run in enumerate(runs) if "terraform_roots.py check" in run)
    apply = next(i for i, run in enumerate(runs) if "terraform_apply_root.sh" in run)

    assert check < apply
    assert "terraform_roots.py deploy" in runs[apply]


def test_the_loop_applies_each_root_deploy_prints_in_registry_order(
    tmp_path: Path,
) -> None:
    """Review 2026-12-01: run the step itself, so the loop applies exactly the
    terraform job's registry roots, in order, and skips gateway and exempt roots."""
    registry = (
        '[[roots]]\npath = "infra/b"\njob = "terraform"\n'
        '[[roots]]\npath = "infra/gw"\njob = "gateway"\n'
        '[[roots]]\npath = "infra/a"\njob = "terraform"\n'
        '[[roots]]\npath = "infra/boot"\nexempt = "one-time"\n'
    )
    repo = _write(tmp_path / "repo", {"infra/terraform-roots.toml": registry})
    (repo / "scripts").mkdir()
    for script in ("terraform_roots.py", "deploy_decide.py"):
        shutil.copy(ROOT / "scripts" / script, repo / "scripts")
    calls = tmp_path / "calls"
    stubs = {
        repo / "scripts" / "terraform_apply_root.sh": f'echo "$1" >> {calls}\n',
        tmp_path / "bin" / "uv": (
            'while [ "$1" != python ]; do shift; done\nshift\n'
            f'exec {sys.executable} "$@"\n'
        ),
    }
    for path, body in stubs.items():
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/usr/bin/env bash\n" + body)
        path.chmod(0o755)
    (tmp_path / "runner").mkdir()
    env = {
        **os.environ,
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path / "runner"),
    }
    run = _steps()["Plan, apply and re-plan each root"]["run"]

    done = subprocess.run(
        ["bash", "-c", run], cwd=repo, env=env, capture_output=True, text=True
    )

    assert done.returncode == 0, done.stderr
    assert calls.read_text().splitlines() == ["infra/b", "infra/a"]


def _steps() -> dict[str, dict]:
    """The terraform job's steps by name."""
    return {step.get("name", ""): step for step in _job()["steps"]}


SUPERSEDED_GUARD = "env.SUPERSEDED != 'true'"
SANDBOX_CONFIG_STEP = "Read the applied sandbox bake configuration"
SANDBOX_CONFIG_GUARD = (
    f"{SUPERSEDED_GUARD} && needs.pending.outputs.sandbox_base_release != '' "
    "&& needs.pending.outputs.sandbox_base != 'true'"
)


def test_an_older_merge_is_skipped_only_when_a_newer_apply_attempt_carries_it() -> None:
    """Review finding 2026-11-30: applying only main's tip left nothing applied
    when the tip's own Deploy never reached this job (a failed Migrate, say).
    STA-582: a tick that re-names the last successful apply skips it too, so an
    unchanged tip opens no Deployment; a failed attempt still runs."""
    job, steps = _job(), _steps()
    step = steps["Skip a merge a newer Terraform apply already carries"]
    order = step["run"]

    assert job["steps"][0]["with"]["fetch-depth"] == 0
    assert step["env"]["TICK"] == "${{ github.event.workflow_run.event == 'schedule' }}"
    assert 'last="$(infra/main-vm/last-release.sh terraform-sha)"' in order
    assert 'args=(--commit "$COMMIT" --last "$last")' in order
    # A checkout from before terraform-failed keeps the old command (STA-582).
    assert 'help="$(infra/main-vm/last-release.sh 2>&1 || true)"' in order
    assert 'if [[ "${TICK}" == true && "$help" == *terraform-failed* ]]; then' in order
    assert 'failed="$(infra/main-vm/last-release.sh terraform-failed)"' in order
    assert 'args+=(--failed "$failed" --tick)' in order
    assert "scripts/deploy_decide.py superseded" in order
    gated = [step for step in job["steps"] if "if" in step]
    assert "commits/main" not in WORKFLOW.read_text().split("  terraform:")[1]
    assert {step["if"] for step in gated} == {
        SUPERSEDED_GUARD,
        SANDBOX_CONFIG_GUARD,
        "always() && env.DEPLOYMENT_ID != ''",
        "always()",
    }


def test_a_merge_from_before_the_registry_is_skipped_before_any_script_runs(
    tmp_path: Path,
) -> None:
    """Greptile P1 (PR 3044): Deploy runs main's workflow, so a delayed Deploy for a
    merge older than the registry checked out none of the scripts this job calls."""
    steps = _job()["steps"]
    skip = steps[1]
    gitenv = tmp_path / "github_env"

    assert skip["name"] == "Skip a merge from before Deploy applied Terraform roots"
    for tree, registry, expected in (
        ("old", False, "SUPERSEDED=true\n"),
        ("new", True, ""),
    ):
        checkout = tmp_path / tree
        checkout.mkdir()
        if registry:
            _write(checkout, {"infra/terraform-roots.toml": ""})
        gitenv.write_text("")
        subprocess.run(
            ["bash", "-euo", "pipefail", "-c", skip["run"]],
            cwd=checkout,
            env={**os.environ, "GITHUB_ENV": str(gitenv)},
            check=True,
        )
        assert gitenv.read_text() == expected
    scripted = [
        s
        for s in steps[2:]
        if any(p in s.get("run", "") for p in ("scripts/", "infra/"))
    ]
    assert {step["name"]: step.get("if") for step in scripted} == {
        "Refuse a Terraform root the registry does not name": SUPERSEDED_GUARD,
        "Skip a merge a newer Terraform apply already carries": SUPERSEDED_GUARD,
        "Plan, apply and re-plan each root": SUPERSEDED_GUARD,
        "Sync the Zero VM startup script when its metadata changed": SUPERSEDED_GUARD,
        SANDBOX_CONFIG_STEP: SANDBOX_CONFIG_GUARD,
    }


def test_each_apply_is_recorded_as_a_terraform_release_deployment() -> None:
    """Each apply opens a terraform-release Deployment and records its outcome."""
    job, steps = _job(), _steps()
    opened = steps["Open the Deployment"]["run"]
    record = steps["Record the outcome"]

    assert job["permissions"] == {"contents": "read", "deployments": "write"}
    assert 'task: "terraform-release"' in opened
    assert 'echo "DEPLOYMENT_ID=$id" >> "$GITHUB_ENV"' in opened
    assert record["if"] == "always() && env.DEPLOYMENT_ID != ''"
    assert 'state="$OUTCOME"' in record["run"]


def test_each_root_gets_its_own_tokens_and_no_stdin() -> None:
    """Review finding 2026-11-30: a root could read the loop's root list as stdin."""
    run = _steps()["Plan, apply and re-plan each root"]["run"]

    assert 'scripts/terraform_apply_root.sh "$root" < /dev/null' in run
    assert "gcloud" not in run


# -- last-release.sh terraform-sha, against the fake gh ------------------------


def _attempts(tmp_path: Path, runs: list[tuple[int, str, str]]) -> None:
    """Terraform apply attempts ahead of the recorded releases, newest first."""
    repo = "repos/davidbzyk/general-environments"
    listed = tmp_path / "api" / f"{repo.replace('/', '_')}_deployments.json"
    attempts = [
        {"id": i, "sha": sha, "environment": "production", "task": task}
        for i, sha, task in runs
    ]
    _api(tmp_path, f"{repo}/deployments", attempts + json.loads(listed.read_text()))


def test_the_newest_terraform_attempt_counts_even_when_it_failed(
    tmp_path: Path,
) -> None:
    """A failed apply may have changed part of its commit; an older merge must not
    undo it."""
    github = _github(tmp_path)
    _attempts(
        tmp_path,
        [(42, "e" * 40, "gateway-release"), (41, "c" * 40, "terraform-release")],
    )
    _api(
        tmp_path,
        "repos/davidbzyk/general-environments/deployments/41/statuses",
        [{"state": "failure"}],
    )

    done = _last(github, "terraform-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "c" * 40


def test_with_no_terraform_attempt_on_record_the_answer_is_empty(
    tmp_path: Path,
) -> None:
    """Empty means nothing on record, so the first merge applies; a VM release is
    not an attempt."""
    done = _last(_github(tmp_path), "terraform-sha")

    assert done.returncode == 0, done.stderr
    assert done.stdout == ""
