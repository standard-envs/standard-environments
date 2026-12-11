"""Check infra/terraform-roots.toml against infra/'s .tf directories, list a Deploy
job's roots or the roots with tests, and refuse a plan that loses a secret version."""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
import tomllib
from collections.abc import Iterable, Iterator
from itertools import chain
from pathlib import Path
from typing import Any

# Run as a script the sibling is importable; as `scripts.terraform_roots` it is not.
try:
    from deploy_decide import GATEWAY_TREES as GATEWAY
except ModuleNotFoundError:
    from scripts.deploy_decide import GATEWAY_TREES as GATEWAY

REPO_ROOT = Path(__file__).resolve().parents[1]
REGISTRY = "infra/terraform-roots.toml"
#: The deploy.yml jobs that apply the roots the registry gives them.
JOBS = ("terraform", "gateway")
SECRET_VERSION = "google_secret_manager_secret_version"
#: The one policy that leaves a replaced version mountable: DISABLE strands it too.
KEPT = "ABANDON"
#: Terraform's functions that read a file or folder by path: templatefile and file*.
READ_CALL = re.compile(r"\b(file\w*|templatefile)\s*\(\s*")
#: The one path argument the selection resolves: a literal path from `${path.module}`.
LITERAL = re.compile(r'"\$\{path\.module\}/([^"$%\\]+)"')
#: The `,` or `)` that ends that argument, matched in `_code`'s output, where a comment
#: between the path and it is already blank.
ARGUMENT_END = re.compile(r"\s*[,)]")
#: A heredoc's opening `<<MARKER` or `<<-MARKER`, its template body starting next line.
HEREDOC = re.compile(r"<<-?([A-Za-z_][\w-]*)\n")
#: A JSON string, with the `:` after it when it is a key, or a bracket or brace that
#: opens or closes a value.
JSON_TOKEN = re.compile(r'("(?:[^"\\]|\\.)*")(\s*:)?|[\[\]{}]')
#: Where Terraform's JSON syntax takes a value literally. Each row lists keys from the
#: file's top; "*" matches any name, and a list between two keys is skipped.
LITERAL_JSON = (
    ("variable", "*", "default"),
    ("variable", "*", "description"),
    ("output", "*", "description"),
)
#: A fileset's last argument, a string with no interpolation, as `_code` shows it. Its
#: text and any comment beside it are blank there, so PATTERN reads the source's text.
NEXT_STRING = re.compile(r'\s*,\s*"( *)"\s*\)')
#: A fileset's literal pattern. A `[class]` or `{a,b}` set is left out, as Python's
#: glob reads it differently, so the link check walks the whole folder.
PATTERN = re.compile(r'(?!/)[^"$%\\\[\]{}]+')
#: Where `terraform test` finds a root's test files: the root itself and its tests/.
TEST_FILES = (
    "*.tftest.hcl",
    "*.tftest.json",
    "tests/*.tftest.hcl",
    "tests/*.tftest.json",
)


def _tf_dirs(repo: Path) -> set[str]:
    """Every directory under infra/ with .tf files, roots and modules alike."""
    return {
        tf.parent.relative_to(repo).as_posix()
        for tf in (repo / "infra").rglob("*.tf")
        if tf.is_file()
    }


def _registry(repo: Path) -> dict[str, Any]:
    """The registry's `[[roots]]` and `[[modules]]` tables, read from *repo*."""
    return tomllib.loads((repo / REGISTRY).read_text())


def _code(text: str, template: bool = False) -> str:
    """*text* with comments and literal text blanked (offsets and newlines kept), so a
    call shows only where Terraform evaluates it; a *template* opens in literal text."""
    out = list(text)
    # Each open '"', '<<MARKER', '${' or '{', innermost last; a bare '<<' is a
    # template's own text, which no marker closes.
    stack: list[str] = ["<<"] if template else []
    i = 0
    while i < len(text):
        top = stack[-1] if stack else ""
        end = i + 1
        if len(top) > 2 and top.startswith("<<") and text[i - 1] == "\n":
            # Review (#3197), shown invalid: "a CRLF closing marker never matches" and
            # "only `<<-` may indent it". `read_text()` turns `\r\n` into `\n` first,
            # and Terraform 1.17 closes a plain `<<EOT` at an indented `EOT` too; the
            # refused-read test's `crlf` and `indented` cases hold both.
            marker = re.compile(rf"[ \t]*{re.escape(top[2:])}[ \t]*$", re.M)
            if close := marker.match(text, i):
                stack.pop()
                i = close.end()
                continue
        if top == '"' or top.startswith("<<"):
            if text.startswith(("${", "%{"), i):
                stack.append("${")
                end = i + 2
            elif top == '"' and text[i] == '"':
                stack.pop()
            else:
                escaped = top == '"' and text[i] == "\\"
                end = i + (3 if text.startswith(("$${", "%%{"), i) else 1 + escaped)
                out[i:end] = [c if c == "\n" else " " for c in text[i:end]]
        elif text.startswith(("#", "//", "/*"), i):
            block = text.startswith("/*", i)
            end = text.find("*/", i + 2) if block else text.find("\n", i)
            end = len(text) if end < 0 else end + 2 * block
            out[i:end] = [c if c == "\n" else " " for c in text[i:end]]
        elif text[i] == '"':
            stack.append('"')
        elif heredoc := HEREDOC.match(text, i):
            # Review (#3197), shown invalid: the stack need not keep `<<-` apart from
            # `<<`, since both close at the same marker (see the closing-marker note).
            stack.append("<<" + heredoc[1])
            end = heredoc.end()
        elif text[i] == "{" and stack:
            stack.append("{")
        elif text[i] == "}" and stack:
            stack.pop()
        i = end
    return "".join(out)


def _read_calls(
    folder: Path, repo: Path, tests: bool = False
) -> Iterator[tuple[str, str | None, str | None]]:
    """Each read Terraform evaluates in *folder*'s .tf, .tf.json and (with *tests*) test
    files: its `file:line`, the repo path read or None, and a fileset's pattern."""
    base = folder.relative_to(repo).as_posix()
    kinds = ("*.tf", "*.tf.json", *(TEST_FILES if tests else ()))
    for tf in sorted(
        path for kind in kinds for path in folder.glob(kind) if path.is_file()
    ):
        text = tf.read_text()
        for start, source, template in _evaluated(tf, text):
            code = _code(source, template)
            for call in READ_CALL.finditer(code):
                # Review (pre-push), shown invalid: "a JSON read's line counts raw text
                # at a decoded offset". JSON forbids a raw newline in a string and
                # decoding never lengthens one, so the offset stays on the token's line.
                line = text.count("\n", 0, start + call.start()) + 1
                # Review (#3197), shown invalid: "a comment between `(` and the
                # path hides it". READ_CALL matches `_code`'s output, where that
                # comment is blank, so `call.end()` is the path's opening quote in
                # *source* too.
                literal = LITERAL.match(source, call.end())
                if literal and not ARGUMENT_END.match(code, literal.end()):
                    literal = None
                # Review (#3227), shown invalid: "normalizing drops a link Terraform
                # follows before `..`". Terraform cleans the joined path before it
                # reads, so for `${path.module}/link/../x` 1.17 reads `<module>/x`,
                # not `x` in the link target's parent folder.
                read = posixpath.normpath(f"{base}/{literal[1]}") if literal else None
                glob = NEXT_STRING.match(code, literal.end()) if literal else None
                argument = source[glob.start(1) : glob.end(1)] if glob else ""
                fileset = call[1] == "fileset" and PATTERN.fullmatch(argument)
                pattern = argument if fileset else None
                yield f"{tf.relative_to(repo).as_posix()}:{line}", read, pattern
                if call[1] == "templatefile" and read and (repo / read).is_file():
                    yield from _template_reads(repo, read)


def _literal(keys: list[str | None]) -> bool:
    """Whether LITERAL_JSON names the JSON value under *keys*, None marking a list."""
    named = [key for key in keys if key is not None]
    return any(
        len(named) >= len(row)
        and all(part in ("*", key) for part, key in zip(row, named, strict=False))
        for row in LITERAL_JSON
    )


def _evaluated(path: Path, text: str) -> Iterator[tuple[int, str, bool]]:
    """*path*'s evaluated text as (offset, source, is a template): a native file whole,
    or each JSON string, key or value, decoded, unless it is in a LITERAL_JSON value."""
    if path.suffix != ".json":
        yield 0, text, False
        return
    # Each open object's current key ("" before its first) or None for an open list.
    keys: list[str | None] = []
    for token in JSON_TOKEN.finditer(text):
        string, is_key = token[1], token[2]
        if string is None:
            if token[0] in "[{":
                keys.append("" if token[0] == "{" else None)
            elif keys:
                keys.pop()
            continue
        # A string JSON cannot decode is skipped: Terraform refuses the file anyway.
        try:
            source = json.loads(string)
        except ValueError:
            continue
        # Keys are scanned too. A review asked to skip them, but Terraform evaluates an
        # expression object's keys as templates: a local keyed `${file("x")}` makes
        # `terraform plan` read x (the refused-read test's `json-key` case).
        within = keys
        if is_key and keys and keys[-1] is not None:
            keys[-1] = source
            within = keys[:-1]
        if not _literal(within):
            yield token.start(), source, True


def _through_link(repo: Path, read: str, pattern: str | None = None) -> bool:
    """Whether *read*, a folder on its path or a path below it is a symlink; a one-part
    fileset *pattern* reads only the folder's own files, so only its matches count."""
    folder = repo / read
    on_path = (folder, *(repo / part for part in Path(read).parents[:-1]))
    below: Iterable[Path]
    if not folder.is_dir():
        below = ()
    elif pattern is None or "/" in pattern or "**" in pattern:
        below = folder.rglob("*")
    else:
        # Review (#3227), shown invalid: "a matched link to a folder is refused, though
        # fileset skips it". Its target folder can later become a file. fileset then
        # reads that file while the pre-push selection sees no change, so every match
        # counts.
        below = folder.glob(pattern)
    return any(path.is_symlink() for path in chain(on_path, below))


def _template_reads(repo: Path, template: str) -> Iterator[tuple[str, None, None]]:
    """Each read in a templatefile *template*'s interpolations, as its `file:line`; no
    `${path.module}` anchors a path there, so the selection cannot follow one."""
    text = (repo / template).read_text()
    for call in READ_CALL.finditer(_code(text, template=True)):
        line = text.count("\n", 0, call.start()) + 1
        yield f"{template}:{line}", None, None


def _one_root(job: str, count: int) -> str:
    """Why *job*, which applies exactly one root, cannot take *count* of them."""
    return f"{REGISTRY} gives job {job} {count} roots; it applies exactly one"


def problems(repo: Path = REPO_ROOT) -> list[str]:
    """Each way the registry and the .tf directories under infra/ disagree."""
    # Review 2026-12-01 asked for the old ABANDON scan of .tf files: STA-164 reads no
    # HCL for secret versions, and check-plan refuses a lost one from the plan Deploy
    # applies.
    registry = _registry(repo)
    roots, modules = registry.get("roots", []), registry.get("modules", [])
    dirs = _tf_dirs(repo)
    paths = [entry.get("path", "") for entry in roots + modules]
    found = [
        f"{path} has .tf files that {REGISTRY} names neither as a root nor a module"
        for path in sorted(dirs - set(paths))
    ]
    found += [
        f"{path} is in {REGISTRY} but has no .tf files"
        for path in paths
        if path not in dirs
    ]
    found += [
        f"{path} is in {REGISTRY} more than once"
        for path in sorted({path for path in paths if paths.count(path) > 1})
    ]
    for entry in roots:
        path = entry.get("path", "")
        job, exempt = entry.get("job"), str(entry.get("exempt", "")).strip()
        if job and exempt:
            found.append(f"{path} names both a job and exempt")
        elif not job and not exempt:
            found.append(f"{path} names neither a job nor exempt with its reason")
        elif job and job not in JOBS:
            found.append(
                f"{path} names job {job}, which takes no roots from {REGISTRY}"
            )
    gateway = [
        entry.get("path", "") for entry in roots if entry.get("job") == "gateway"
    ]
    if len(gateway) != 1:
        found.append(_one_root("gateway", len(gateway)))
    trigger = " or ".join(GATEWAY)
    found += [
        f"{path} names job gateway, which runs only on a change under {trigger}"
        for path in gateway
        if not f"{path}/".startswith(GATEWAY)
    ]
    for entry in roots:
        for where, read, pattern in _read_calls(
            repo / entry.get("path", ""), repo, True
        ):
            if read is None:
                found.append(
                    f'{where} reads a path other than "${{path.module}}/<literal>",'
                    " which the pre-push selection cannot follow"
                )
            elif _through_link(repo, read, pattern):
                found.append(
                    f"{where} reads {read} through a symlink, which the pre-push"
                    " selection does not follow"
                )
    for entry in modules:
        found += [
            f"{where} reads a file from a module, which the pre-push selection does not"
            " follow"
            for where, _, _ in _read_calls(repo / entry.get("path", ""), repo)
        ]
    return found


def deployed(repo: Path = REPO_ROOT, job: str = "terraform") -> list[str]:
    """The roots the registry gives Deploy's *job*, in registry order."""
    roots = _registry(repo).get("roots", [])
    return [entry["path"] for entry in roots if entry.get("job") == job]


def tested(repo: Path = REPO_ROOT) -> list[str]:
    """Each registry root, applied or exempt, with a test file beside its .tf files or
    in tests/, in order; `terraform test` passes a root holding none without a test."""
    # Review (Open Code Review), shown invalid: the registry is a reviewed file of the
    # same tree as the Makefile that runs this list, so a root outside infra/ runs only
    # that tree's own code, as one under infra/ would; contracts-terraform runs `check`
    # first, which refuses it as holding no .tf files.
    roots = _registry(repo).get("roots", [])
    return [
        entry["path"]
        for entry in roots
        if any(
            path.is_file()
            for kind in TEST_FILES
            for path in (repo / entry["path"]).glob(kind)
        )
    ]


def reads(repo: Path = REPO_ROOT) -> list[str]:
    """Each repo path a tested root's .tf, .tf.json and test files read, so a change to
    it runs Terraform's tests; a tree with no registry reads none."""
    if not (repo / REGISTRY).is_file():
        return []
    return sorted(
        {
            read
            for root in tested(repo)
            for _, read, _ in _read_calls(repo / root, repo, tests=True)
            if read is not None
        }
    )


def lost_versions(plan: dict[str, Any]) -> list[str]:
    """Each managed secret version the plan destroys on a state policy but ABANDON, or
    leaves on such a policy for a later replace; names addresses, never values."""
    found = []
    for resource in plan.get("resource_changes") or []:
        if resource.get("mode") != "managed" or resource.get("type") != SECRET_VERSION:
            continue
        change = resource["change"]
        actions = "/".join(change["actions"])
        address = resource["address"] + (
            f" (deposed {resource['deposed']})" if resource.get("deposed") else ""
        )
        # Terraform destroys with the policy its state holds, not the config's.
        held = (change.get("before") or {}).get("deletion_policy") or "unset"
        after = change.get("after")
        planned = (after or {}).get("deletion_policy") or "unset"
        if (change.get("after_unknown") or {}).get("deletion_policy"):
            planned = "unknown"
        if "delete" in change["actions"] and held != KEPT:
            found.append(
                f"{address} ({actions}) is destroyed on deletion_policy {held}; "
                f'apply deletion_policy = "{KEPT}" to its state first'
            )
        elif after is not None and planned != KEPT:
            found.append(
                f"{address} ({actions}) is planned on deletion_policy {planned}; "
                f'set deletion_policy = "{KEPT}"'
            )
    return found


def _check_plan() -> int:
    """Read `terraform show -json <saved plan>` on stdin and print an error annotation
    for each lost version, or one pass line."""
    plan = json.load(sys.stdin)
    version = str(plan.get("format_version", ""))
    if not version.startswith("1."):
        print(
            "::error title=Terraform plan not read::the saved plan's JSON format is "
            f"{version or 'missing'}; this check reads format 1.x only"
        )
        return 1
    lost = lost_versions(plan)
    for problem in lost:
        print(f"::error title=Secret version not kept::{problem}")
    if not lost:
        print(
            "the plan destroys no secret version and leaves none on a policy "
            f"but {KEPT}"
        )
    return 1 if lost else 0


def main(argv: list[str] | None = None) -> int:
    """`check` prints an error per problem, `deploy` lists a job's roots, `tested` lists
    the roots with tests, and `check-plan` judges a saved plan's JSON on stdin."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "deploy", "tested", "check-plan"])
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument("--job", choices=JOBS, default="terraform")
    parser.add_argument(
        "--one", action="store_true", help="exit red unless the job has one root"
    )
    args = parser.parse_args(argv)
    if args.command == "check-plan":
        return _check_plan()
    if args.command == "tested":
        roots = tested(args.repo)
        if not roots:
            print(
                f"::error title=No Terraform root tested::{REGISTRY} names no root"
                " with a .tftest.hcl or .tftest.json file",
                file=sys.stderr,
            )
            return 1
        print("\n".join(roots))
        return 0
    if args.command == "deploy":
        roots = deployed(args.repo, args.job)
        if args.one and len(roots) != 1:
            print(
                "::error title=Terraform root not deployed::"
                + _one_root(args.job, len(roots)),
                file=sys.stderr,
            )
            return 1
        print("\n".join(roots))
        return 0
    found = problems(args.repo)
    for problem in found:
        print(f"::error title=Terraform root not deployed::{problem}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
