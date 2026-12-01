"""Build and push the hosted VM's images from a clean checkout, pinned by digest.

One row per image in `IMAGES`. `control-plane` stages the API, worker and
orchestrator wheels plus their locked requirements (harbor from its pinned
fork, as the batch runner does); `web` stages the Next app from `git archive`;
`plugin-run` stages the pinned Node installer and builds on the same version's
control-plane image;
`zero` stages the Zero replica service (the Zero VM pulls it).
Prints the pushed `<repository>@sha256:...` reference for `compose.yaml`.

    uv run python scripts/build_hosted_image.py control-plane
    uv run python scripts/build_hosted_image.py web --print
    uv run python scripts/build_hosted_image.py web --image-version sha-abc1234 --json
"""

# Review note: this docstring is the CLI's `--help` text; `content_version` and
# okf/runbooks/main-vm.md describe the content tags and their reuse.
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import httpx
from build_batch_runner_image import (
    DirtyCheckout,
    _refuse_if_dirty,
    digest_from_metadata,
    harbor_fork_pin,
    stage_harbor_wheels,
)

from ge_core.baked_clis import baked_rows, render_rows
from ge_core.run_plugins import MANIFEST_NAME
from ge_core.runner_code import build_wheels, workspace_members, write_manifest
from ge_core.runner_contract import runner_contract_digest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
_APT_PROGRAM = Path("scripts/hosted_image_apt.sh")
_RUNNER_METADATA = Path("runner-code/runner-contract.json")
#: The services the control-plane image runs; their workspace members come along.
CONTROL_PLANE_PACKAGES = ("ge-api", "ge-worker", "ge-orchestrator")
_EXPORT = ("export", "--frozen", "--no-dev", "--no-header")


def _archive(context: Path, *paths: str) -> None:
    """Extract `paths` at HEAD into `context`, so untracked files never ship."""
    blob = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", "HEAD", *paths],
        check=True,
        capture_output=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
        archive.extractall(context, filter="data")


def control_plane_export(*extra: str) -> str:
    """Export the control-plane's frozen requirements with their artifact hashes."""
    packages = [arg for name in CONTROL_PLANE_PACKAGES for arg in ("--package", name)]
    return subprocess.run(
        ["uv", *_EXPORT, *packages, *extra],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _stage_control_plane(context: Path) -> None:
    stage = context / "stage"
    stage.mkdir()
    stage_harbor_wheels(harbor_fork_pin(), stage)
    for member in workspace_members(control_plane_export("--no-hashes")):
        subprocess.run(
            ["uv", "build", "--quiet", "--wheel", "--out-dir", str(stage)],
            cwd=REPO_ROOT / member,
            check=True,
        )
    (stage / "requirements.txt").write_text(
        control_plane_export(
            "--no-emit-workspace",
            "--no-emit-package",
            "harbor",
            "--no-emit-package",
            "harbor-rewardkit",
        )
    )
    _stage_app(context)
    _stage_runner_code(context)
    _stage_clis(context)


async def _resolve_baked_clis(transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Each listing CLI's newest release as installer rows, read from npm and GitHub
    as the hourly release sync reads them (`ge_core.baked_clis`)."""
    async with httpx.AsyncClient(
        timeout=30.0, follow_redirects=True, transport=transport
    ) as http:
        return render_rows(await baked_rows(http))


def _baked_clis_toml() -> str:
    """The baked rows for this build, resolved now."""
    return asyncio.run(_resolve_baked_clis())


def _stage_clis(context: Path) -> None:
    """The stdlib installer, its rows and the baked rows; the CLI layer is reused until
    `baked_clis.toml` changes, so a CLI release reaches the next image build."""
    _archive(
        context / "clis",
        "packages/ge-core/src/ge_core/pinned_clis.py",
        "packages/ge-core/src/ge_core/pinned_clis.toml",
    )
    (context / "clis" / "baked_clis.toml").write_text(_baked_clis_toml())


def _is_external(manifest: PurePosixPath) -> bool:
    """Whether the manifest at HEAD is an external plugin's: the app only shows its
    card, so the image needs none of its `src/` (and it may have none)."""
    text = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"HEAD:{manifest}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return bool(tomllib.loads(text).get("external"))


def _plugin_paths() -> list[str]:
    """Each plugin's manifest at HEAD, with `src/` for one the app runs, all the loader
    reads; its tests and evals, and folders with no manifest, stay out of the image."""
    listed = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "--name-only", "HEAD"]
        + ["packages/plugins"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    manifests = [
        PurePosixPath(path)
        for path in listed
        if PurePosixPath(path).name == MANIFEST_NAME
        and len(PurePosixPath(path).parts) == 4
    ]
    return [
        str(path)
        for item in manifests
        for path in ((item,) if _is_external(item) else (item, item.parent / "src"))
    ]


def _stage_app(context: Path) -> None:
    """WORKDIR: the committed smoke ledger, `packages/plugins` (plugins the worker
    publishes and runs) and the migrations naming the schema head it expects."""
    app = context / "app"
    app.mkdir()
    _archive(
        app,
        "scripts/temporal-dev.sh",
        "services/api/scripts",
        "services/api/migrations",
        "okf/research/gateway-smokes.json",
        *_plugin_paths(),
    )


def _stage_runner_code(context: Path) -> None:
    """The wheels batch VMs install, built from this commit: an image has
    no checkout for the worker to build them from."""
    contract = runner_contract_digest()
    if contract is None:
        raise ValueError("runner contract is unavailable")
    out = context / "runner-code"
    out.mkdir()
    write_manifest(build_wheels(REPO_ROOT, out), out)
    source = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (out / "runner-contract.json").write_text(
        json.dumps(
            {
                "contract": contract,
                "source_commit": source,
            }
        )
        + "\n"
    )


def _stage_web(context: Path) -> None:
    """The Next app, shared display sources and JSON, and pinned Node installer."""
    _archive(context, *_WEB_INPUTS)


_WEB_INPUTS = (
    "web",
    "services/zero/src",
    "packages/ge-core/src/ge_core/sensitive-key-policy.json",
    "packages/plugins/run-analysis/tests/fixtures",
    ".nvmrc",
    "images/web/fetch_node.py",
    "images/web/node-releases.json",
    "images/web/reuse-port.cjs",
)

#: Zero's manifest, lockfile, sources and Node pin; runtime/comment-stripped tag only.
_ZERO_INPUTS = (
    "services/zero/package.json",
    "services/zero/package-lock.json",
    "services/zero/src",
    ".nvmrc",
    "images/web/fetch_node.py",
    "images/web/node-releases.json",
)
_ZERO_PACKAGE_RUNTIME_FIELDS = (
    "dependencies",
    "optionalDependencies",
    "peerDependencies",
    "peerDependenciesMeta",
    "bundleDependencies",
    "bundledDependencies",
    "overrides",
    "workspaces",
    "cpu",
    "os",
    "libc",
    "type",
    "imports",
)
_ZERO_LIFECYCLE_SCRIPTS = (
    "preinstall",
    "install",
    "postinstall",
    "prepublish",
    "preprepare",
    "prepare",
    "postprepare",
)
_ZERO_SOURCE_EXTENSIONS = (".ts", ".mts", ".cts", ".js", ".mjs", ".cjs")
_REGEX_PREFIX_KEYWORDS = frozenset(
    {
        "return",
        "throw",
        "case",
        "delete",
        "void",
        "typeof",
        "await",
        "yield",
        "in",
        "instanceof",
        "else",
        "do",
        "export",
        "default",
    }
)
_MULTI_CHAR_OPS = (
    ">>>=",
    "===",
    "!==",
    ">>>",
    "<<=",
    ">>=",
    "**=",
    "&&=",
    "||=",
    "??=",
    "...",
    "=>",
    "++",
    "--",
    "?.",
    "==",
    "!=",
    "<=",
    ">=",
    "&&",
    "||",
    "??",
    "**",
    "<<",
    ">>",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "&=",
    "|=",
    "^=",
)
_REGEX_PUNCT_CHARS = frozenset("({[,;:?=~+-%&|^<>*/")


class _AmbiguousLex(Exception):
    """Raised when stripping cannot safely distinguish code, regex, or literals."""


def zero_package_runtime_manifest(raw: bytes) -> bytes:
    """Serialize Zero's runtime package fields and lifecycle scripts canonically."""
    try:
        manifest = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(manifest, dict):
        return raw
    # Preserve `imports` key order: Node resolves conditional targets in written order.
    parts: list[str] = []
    for field in _ZERO_PACKAGE_RUNTIME_FIELDS:
        if field in manifest:
            encoded = json.dumps(
                manifest[field],
                sort_keys=field != "imports",
                separators=(",", ":"),
            )
            parts.append(f"{json.dumps(field)}:{encoded}")
    scripts = manifest.get("scripts")
    if isinstance(scripts, dict):
        lifecycle = {
            name: scripts[name] for name in _ZERO_LIFECYCLE_SCRIPTS if name in scripts
        }
        if lifecycle:
            encoded = json.dumps(lifecycle, sort_keys=True, separators=(",", ":"))
            parts.append(f'"scripts":{encoded}')
    return ("{" + ",".join(parts) + "}").encode()


def _can_precede_regex(prev: tuple[str, str] | None) -> bool:
    """Return True for regex start, False for division, else raise for raw fallback."""
    if prev is None:
        return True
    kind, text = prev
    if kind in ("regex_punct", "bang"):
        return True
    if kind == "ident" and text in _REGEX_PREFIX_KEYWORDS:
        return True
    if kind in ("div_target", "ident"):
        return False
    raise _AmbiguousLex()


def _scan_quoted(text: str, start: int, quote: str) -> int:
    """Return index past a quoted string, or raise if unterminated."""
    i, n = start + 1, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                raise _AmbiguousLex()
            if text[i + 1] == "\r" and i + 2 < n and text[i + 2] == "\n":
                i += 3
            else:
                i += 2
            continue
        if ch in ("\n", "\r"):
            raise _AmbiguousLex()
        if ch == quote:
            return i + 1
        i += 1
    raise _AmbiguousLex()


def _scan_regex(text: str, start: int) -> int:
    """Return index past `/pattern/flags`, respecting escapes and `[...]` classes."""
    i, n = start + 1, len(text)
    in_class = False
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n or text[i + 1] in ("\n", "\r", "\u2028", "\u2029"):
                raise _AmbiguousLex()
            i += 2
            continue
        if ch in ("\n", "\r", "\u2028", "\u2029"):
            raise _AmbiguousLex()
        if ch == "[" and not in_class:
            in_class = True
        elif ch == "]" and in_class:
            in_class = False
        elif ch == "/" and not in_class:
            i += 1
            while i < n and text[i].isalpha():
                i += 1
            return i
        i += 1
    raise _AmbiguousLex()


def _scan_template_segment(text: str, start: int) -> tuple[int, bool]:
    """Scan a template literal chunk until `${` (returns True) or closing backtick."""
    i, n = start, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                raise _AmbiguousLex()
            i += 2
            continue
        if ch == "`":
            return i + 1, False
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            return i + 2, True
        i += 1
    raise _AmbiguousLex()


def strip_js_comments(raw: bytes) -> tuple[bytes, bool]:
    """Strip JS/TS comments; return `(raw, True)` on any lexer ambiguity."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw, True

    out: list[str] = []
    pending_space = False
    line_has_code = False
    prev: tuple[str, str] | None = None
    expr_braces: list[int] = []
    i, n = 0, len(text)

    def flush_token(token: str, next_prev: tuple[str, str]) -> None:
        """Emit one code token, restoring a collapsed space if needed."""
        nonlocal pending_space, line_has_code, prev
        if pending_space and line_has_code:
            out.append(" ")
        pending_space = False
        line_has_code = True
        out.append(token)
        prev = next_prev

    def emit_newline() -> None:
        """Emit at most one newline per non-empty line, trimming trailing spaces."""
        nonlocal pending_space, line_has_code
        pending_space = False
        if line_has_code:
            out.append("\n")
            line_has_code = False

    def resume_template(token_start: int, text_start: int, *, flush_space: bool) -> int:
        """Copy template text after an opening backtick or closing `${...}` brace."""
        nonlocal line_has_code, pending_space, prev
        if flush_space and pending_space and line_has_code:
            out.append(" ")
        pending_space = False
        line_has_code = True
        end, opened_expr = _scan_template_segment(text, text_start)
        out.append(text[token_start:end])
        if opened_expr:
            expr_braces.append(1)
            prev = None
        else:
            prev = ("div_target", "`")
        return end

    try:
        while i < n:
            ch = text[i]
            if i == 0 and text.startswith("#!"):
                end = text.find("\n")
                end = n if end == -1 else end + 1
                out.append(text[:end])
                line_has_code = False
                i = end
                continue
            if ch in (" ", "\t"):
                pending_space = True
                i += 1
                continue
            if ch == "\r":
                if i + 1 < n and text[i + 1] == "\n":
                    i += 1
                    continue
                raise _AmbiguousLex()
            if ch in ("\u2028", "\u2029"):
                raise _AmbiguousLex()
            if ch == "\n":
                emit_newline()
                i += 1
                continue
            if ch == "/":
                nxt = text[i + 1] if i + 1 < n else ""
                if nxt == "/":
                    terminators = [
                        pos
                        for sep in ("\n", "\r", "\u2028", "\u2029")
                        if (pos := text.find(sep, i + 2)) != -1
                    ]
                    if not terminators:
                        i = n
                        continue
                    end = min(terminators)
                    if text[end] in ("\u2028", "\u2029") or (
                        text[end] == "\r" and not text.startswith("\r\n", end)
                    ):
                        raise _AmbiguousLex()
                    i = end
                    continue
                if nxt == "*":
                    end = text.find("*/", i + 2)
                    if end == -1:
                        raise _AmbiguousLex()
                    comment = text[i + 2 : end]
                    if any(sep in comment for sep in ("\n", "\r", "\u2028", "\u2029")):
                        emit_newline()
                    else:
                        pending_space = True
                    i = end + 2
                    continue
                if _can_precede_regex(prev):
                    end = _scan_regex(text, i)
                    flush_token(text[i:end], ("div_target", text[i:end]))
                    i = end
                    continue
                # Division (or `/=` compound assignment) after a known non-regex operand
                if nxt == "=":
                    flush_token("/=", ("regex_punct", "/="))
                    i += 2
                else:
                    flush_token("/", ("regex_punct", "/"))
                    i += 1
                continue
            if ch in ("'", '"'):
                end = _scan_quoted(text, i, ch)
                flush_token(text[i:end], ("div_target", ch))
                i = end
                continue
            if ch == "`":
                i = resume_template(i, i + 1, flush_space=True)
                continue
            if (
                ch == "#"
                and i + 1 < n
                and (text[i + 1].isalpha() or text[i + 1] in "$_")
            ):
                j = i + 2
                while j < n and (text[j].isalnum() or text[j] in "$_"):
                    j += 1
                flush_token(text[i:j], ("div_target", text[i:j]))
                i = j
                continue
            if ch.isdigit() or (ch == "." and i + 1 < n and text[i + 1].isdigit()):
                j = i + 1
                while j < n:
                    c = text[j]
                    if c.isalnum() or c in "_." or (c in "+-" and text[j - 1] in "eE"):
                        j += 1
                    else:
                        break
                flush_token(text[i:j], ("div_target", text[i:j]))
                i = j
                continue
            if ch.isalpha() or ch in "$_" or ord(ch) > 127:
                j = i + 1
                while j < n and (
                    text[j].isalnum() or text[j] in "$_" or ord(text[j]) > 127
                ):
                    j += 1
                ident = text[i:j]
                is_member = prev is not None and prev[1] in (".", "?.")
                if is_member:
                    next_kind = "div_target"
                elif ident == "of":
                    next_kind = "ambiguous"
                else:
                    next_kind = "ident"
                flush_token(ident, (next_kind, ident))
                i = j
                continue
            if ch == "{":
                if expr_braces:
                    expr_braces[-1] += 1
                flush_token("{", ("regex_punct", "{"))
                i += 1
                continue
            if ch == "}":
                if expr_braces:
                    expr_braces[-1] -= 1
                    if expr_braces[-1] == 0:
                        expr_braces.pop()
                        i = resume_template(i, i + 1, flush_space=False)
                        continue
                flush_token("}", ("ambiguous", "}"))
                i += 1
                continue
            if ch == "]":
                flush_token("]", ("div_target", "]"))
                i += 1
                continue
            if ch == ")":
                flush_token(")", ("ambiguous", ")"))
                i += 1
                continue
            op = next((m for m in _MULTI_CHAR_OPS if text.startswith(m, i)), ch)
            if op in ("++", "--", ".", "?."):
                next_prev = ("ambiguous", op)
            elif op == "!":
                is_unary = (
                    prev is None
                    or prev[0] in ("regex_punct", "bang")
                    or (prev[0] == "ident" and prev[1] in _REGEX_PREFIX_KEYWORDS)
                )
                next_prev = ("bang", "!") if is_unary else ("ambiguous", "!")
            elif op[-1] in _REGEX_PUNCT_CHARS or op == "...":
                next_prev = ("regex_punct", op)
            else:
                next_prev = ("ambiguous", op)
            flush_token(op, next_prev)
            i += len(op)
    except _AmbiguousLex:
        return raw, True

    if expr_braces:
        return raw, True
    return "".join(out).encode("utf-8"), False


def _git_blobs(blobs: list[str]) -> dict[str, bytes]:
    """Read `blobs` from git's object store in one batch call."""
    if not blobs:
        return {}
    batch_in = "\n".join(blobs).encode() + b"\n"
    raw = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "cat-file", "--batch"],
        input=batch_in,
        check=True,
        capture_output=True,
    ).stdout
    contents: dict[str, bytes] = {}
    pos = 0
    for expected in blobs:
        nl = raw.index(b"\n", pos)
        header = raw[pos:nl].decode().split()
        if len(header) != 3 or header[2] == "missing":
            raise ValueError(f"missing git blob {expected}")
        size = int(header[2])
        start = nl + 1
        contents[expected] = raw[start : start + size]
        pos = start + size + 1
    return contents


def normalize_zero_input(path: str, raw: bytes) -> bytes | None:
    """Return runtime bytes for Zero manifest/src files, or None to hash raw."""
    if path == "services/zero/package.json":
        return zero_package_runtime_manifest(raw)
    if path.startswith("services/zero/src/") and path.endswith(_ZERO_SOURCE_EXTENSIONS):
        return strip_js_comments(raw)[0]
    return None


def _stage_zero(context: Path) -> None:
    """Stage Zero's manifest, lockfile, sources and the pinned Node installer where
    its Dockerfile copies them."""
    _archive(context, *_ZERO_INPUTS)


def _plugin_pnpm_manifest() -> bytes:
    """Return the plugin stage's pnpm locator from the committed web manifest."""
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", "HEAD:web/package.json"],
        check=True,
        capture_output=True,
    )
    manifest = json.loads(result.stdout)
    locator = manifest.get("packageManager") if isinstance(manifest, dict) else None
    if not isinstance(locator, str):
        raise ValueError("web/package.json has no packageManager locator")
    return json.dumps({"packageManager": locator}).encode()


def _stage_plugin_run(context: Path) -> None:
    """Stage the shared Node and pnpm pins and the gate's Postgres starter."""
    _archive(context, *_PLUGIN_INPUTS)
    (context / "pnpm-package.json").write_bytes(_plugin_pnpm_manifest())


_PLUGIN_INPUTS = (
    ".nvmrc",
    "images/web/fetch_node.py",
    "images/web/node-releases.json",
    "images/plugin-run/start-test-postgres.sh",
)


@dataclass(frozen=True)
class HostedImage:
    """One image: its repository, Dockerfile, staging step and, when it builds on
    another row's image of the same version, that row's repository."""

    repository: str
    dockerfile: Path
    stage: Callable[[Path], None]
    base: str | None = None
    build_args: tuple[str, ...] = ()
    #: Direct Git archive inputs. Control-plane fingerprints its generated context.
    inputs: tuple[str, ...] = ()
    apt_packages: tuple[str, ...] = ()
    package_manager_manifest: Callable[[], bytes] | None = None
    normalized_inputs: tuple[str, ...] = ()
    normalize_input: Callable[[str, bytes], bytes | None] | None = None


IMAGES: dict[str, HostedImage] = {
    "control-plane": HostedImage(
        "control-plane",
        REPO_ROOT / "images" / "control-plane" / "Dockerfile",
        _stage_control_plane,
        apt_packages=("ca-certificates", "curl"),
    ),
    "web": HostedImage(
        "web",
        REPO_ROOT / "images" / "web" / "Dockerfile",
        _stage_web,
        build_args=("NEXT_PUBLIC_GE_ZERO_URL",),
        inputs=_WEB_INPUTS,
        apt_packages=("ca-certificates",),
    ),
    "zero": HostedImage(
        "zero",
        REPO_ROOT / "services" / "zero" / "Dockerfile",
        _stage_zero,
        inputs=_ZERO_INPUTS,
        normalized_inputs=("services/zero/package.json", "services/zero/src/"),
        normalize_input=normalize_zero_input,
    ),
    "plugin-run": HostedImage(
        "plugin-run",
        REPO_ROOT / "images" / "plugin-run" / "Dockerfile",
        _stage_plugin_run,
        base="control-plane",
        inputs=_PLUGIN_INPUTS,
        apt_packages=("git", "make", "postgresql", "postgresql-contrib"),
        package_manager_manifest=_plugin_pnpm_manifest,
    ),
}


def base_tag(image: HostedImage, tag: str) -> str | None:
    """The base row's tag in *tag*'s registry and version, or None without a base."""
    if image.base is None:
        return None
    repository, version = tag.rsplit(":", 1)
    return f"{repository.rsplit('/', 1)[0]}/{image.base}:{version}"


def final_stage(dockerfile: Path) -> tuple[str, list[str]]:
    """The last stage's base image and the packages its `RUN apk fetch` steps install,
    read from the Dockerfile itself so the tag covers any package a step adds."""
    stage = ("\n" + dockerfile.read_text()).rsplit("\nFROM ", 1)[1].splitlines()
    base = next(word for word in stage[0].split() if not word.startswith("--"))
    fetched = [
        word
        for line in stage
        if line.startswith("RUN apk fetch ")
        for word in line.partition(">")[0].split()[3:]
        if not word.startswith("-")
    ]
    return base, fetched


def alpine_package_digest(image: str, package: str) -> str:
    """SHA-256 of the *package* file Alpine's index serves *image* now, fetched with
    the image's own apk, which installs nothing and reads the build's repositories."""
    # Review note (PR 2081): *image* comes from this checkout's Dockerfile and REPO_ROOT
    # is the script's own checkout, so previewing an untrusted checkout already runs its
    # Python on the host, and building it runs each `RUN` step as root.
    found = subprocess.run(
        ["docker", "run", "--rm", "--platform", "linux/amd64", "--user", "root"]
        + ["--entrypoint", "apk", image, "--no-cache", "fetch", "--stdout", package],
        capture_output=True,
    )
    if found.returncode != 0 or not found.stdout:
        said = found.stderr.decode(errors="replace").strip()
        raise SystemExit(f"fetching {package} from {image}'s index failed: {said}")
    return hashlib.sha256(found.stdout).hexdigest()


def digest_arg(package: str) -> str:
    """The build arg carrying the SHA-256 of the *package* file the tag hashed, which
    the Dockerfile's `apk fetch` step for it checks before installing the file."""
    return "GE_APK_SHA256_" + re.sub(r"\W", "_", package).upper()


def offered_files(image: HostedImage) -> dict[str, str]:
    """The SHA-256 of each file *image*'s last-stage `apk fetch` steps install, as
    Alpine's index serves it to that stage's base now."""
    base, packages = final_stage(image.dockerfile)
    return {package: alpine_package_digest(base, package) for package in packages}


def _listed_inputs(image: HostedImage) -> bytes:
    """Return canonical tree entries for `image.inputs`, normalizing selected paths."""
    if not image.inputs:
        return b""
    if not image.normalize_input or not image.normalized_inputs:
        return subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-tree", "-r", "HEAD", "--", *image.inputs],
            check=True,
            capture_output=True,
        ).stdout
    raw_tree = subprocess.run(
        [
            "git",
            "-C",
            str(REPO_ROOT),
            "ls-tree",
            "-r",
            "-z",
            "HEAD",
            "--",
            *image.inputs,
        ],
        check=True,
        capture_output=True,
    ).stdout
    entries: list[tuple[str, str, str, str]] = []
    for record in raw_tree.split(b"\0"):
        if not record:
            continue
        meta, raw_path = record.split(b"\t", 1)
        mode, obj_type, blob = meta.decode().split()
        entries.append((mode, obj_type, blob, raw_path.decode()))
    target_blobs = sorted(
        {
            blob
            for _mode, obj_type, blob, path in entries
            if obj_type == "blob" and path.startswith(image.normalized_inputs)
        }
    )
    contents = _git_blobs(target_blobs)
    lines: list[str] = []
    for mode, obj_type, blob, path in entries:
        digest = blob
        if obj_type == "blob" and path.startswith(image.normalized_inputs):
            normalized = image.normalize_input(path, contents[blob])
            if normalized is not None:
                digest = "norm-" + hashlib.sha256(normalized).hexdigest()
        lines.append(f"{mode} {obj_type} {digest}\t{path}\n")
    return "".join(lines).encode()


def content_version(
    image: HostedImage,
    offered: Mapping[str, str],
    *,
    extra: Mapping[str, str] | None = None,
) -> str:
    """Hash the archived and checked-out files, resolved packages, and build inputs."""
    # `_archive` stages the inputs from HEAD, while buildx reads the Dockerfile and its
    # ignore file from the checkout, so an uncommitted edit to either names a new image.
    listed = _listed_inputs(image)
    dockerfile = image.dockerfile
    ignore = dockerfile.with_name(f"{dockerfile.name}.dockerignore")
    read = [path for path in (dockerfile, ignore) if path.exists()]
    blobs = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "hash-object", "--", *map(str, read)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    checked_out = "".join(
        f"{blob}\t{path.relative_to(REPO_ROOT).as_posix()}\n"
        for blob, path in zip(blobs, read, strict=True)
    )
    fetched = "".join(f"{p} {sha}\n" for p, sha in offered.items())
    digest = hashlib.sha256(listed + (checked_out + fetched).encode())
    if image.package_manager_manifest:
        digest.update(image.package_manager_manifest())
    if extra:
        digest.update(json.dumps(dict(extra), sort_keys=True).encode())
    return "content-" + digest.hexdigest()


def apt_fingerprint(image: HostedImage, base: str | None, program: bytes) -> str:
    """Resolve the package plan against the same pinned amd64 base as the build."""
    if base is None:
        base, _ = final_stage(image.dockerfile)
        if base == "${BASE}":
            match = re.search(r"^ARG BASE=(\S+)$", image.dockerfile.read_text(), re.M)
            base = match[1] if match else ""
    if not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", base):
        raise ValueError("Debian base digest is unavailable")
    command = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--platform",
        "linux/amd64",
        "--user",
        "0",
        "--entrypoint",
        "/bin/sh",
        base,
        "-s",
        "--",
        "fingerprint",
        *image.apt_packages,
    ]
    result = subprocess.run(command, input=program, capture_output=True, check=True)
    digest = result.stdout.decode().strip()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Debian package fingerprint is unavailable")
    return digest


def control_plane_context(context: Path, source: str) -> tuple[str, str]:
    """Hash the staged files and the runner contract, excluding its source SHA."""
    metadata = json.loads((context / _RUNNER_METADATA).read_text())
    if not isinstance(metadata, dict):
        raise ValueError("invalid staged runner provenance")
    contract = metadata.get("contract")
    if (
        not isinstance(contract, str)
        or not contract
        or metadata.get("source_commit") != source
    ):
        raise ValueError("staged runner provenance is unavailable")
    digest = hashlib.sha256()
    for path in sorted(context.rglob("*")):
        relative = path.relative_to(context)
        value = ""
        if relative == _RUNNER_METADATA:
            value = json.dumps(
                {key: val for key, val in metadata.items() if key != "source_commit"},
                sort_keys=True,
            )
        elif path.is_symlink():
            value = os.readlink(path)
        elif path.is_file():
            with path.open("rb") as contents:
                value = hashlib.file_digest(contents, "sha256").hexdigest()
        digest.update(
            json.dumps((relative.as_posix(), path.lstat().st_mode, value)).encode()
        )
    return digest.hexdigest(), contract


def trusted_runner_source(source: str, head: str) -> bool:
    """Require that the recorded runner source is the release or its ancestor."""
    try:
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", source, head],
            cwd=REPO_ROOT,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def recorded_build(
    path: Path, repository: str, tag: str, head: str, runner_contract: str | None
) -> tuple[str, str] | None:
    """Find the digest and original source for these inputs in the verified record."""
    try:
        rows = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    matches = [row for row in rows if isinstance(row, dict) and row.get("tag") == tag]
    if len(matches) != 1:
        return None
    row = matches[0]
    ref, source = row.get("ref"), row.get("build_source")
    prefix = f"{repository}@sha256:"
    if (
        not isinstance(ref, str)
        or not ref.startswith(prefix)
        or not re.fullmatch(r"[0-9a-f]{64}", ref.removeprefix(prefix))
        or not isinstance(source, str)
        or not re.fullmatch(r"[0-9a-f]{40}", source)
    ):
        return None
    if runner_contract and (
        row.get("runner_contract") != runner_contract
        or not trusted_runner_source(source, head)
    ):
        return None
    return ref, source


def prepare_debian_content(
    image: HostedImage,
    context: Path,
    source_commit: str,
    environment: Mapping[str, str],
    base_ref: str | None,
    apt_program: bytes,
) -> tuple[str | None, str | None, str | None, bool]:
    """Resolve the content version, package plan, runner contract and staged context."""
    try:
        apt_digest = apt_fingerprint(image, base_ref, apt_program)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(
            f"{image.repository}: unresolved inputs; building ({exc})", file=sys.stderr
        )
        return None, None, None, False

    extra = {
        **environment,
        "apt": apt_digest,
        "apt_packages": " ".join(image.apt_packages),
        "apt_program": hashlib.sha256(apt_program).hexdigest(),
    }
    if base_ref:
        extra["base"] = base_ref
    staged = not image.inputs
    if staged:
        image.stage(context)
    runner_contract = None
    try:
        if staged:
            extra["context"], runner_contract = control_plane_context(
                context, source_commit
            )
        version = content_version(image, {}, extra=extra)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(
            f"{image.repository}: missing fingerprint; building ({exc})",
            file=sys.stderr,
        )
        version = None
    return version, apt_digest, runner_contract, staged


def build_command(
    image: HostedImage,
    tag: str,
    source_commit: str,
    context: Path,
    *,
    push: bool,
    build_environment: Mapping[str, str] | None = None,
    release: str | None = None,
    offered: Mapping[str, str] | None = None,
    apt_digest: str | None = None,
    base_ref: str | None = None,
) -> list[str]:
    """The buildx command for *image* at *tag*, and at *release* when given, pushing
    or loading it; each *offered* SHA-256 goes to the `apk fetch` step it names."""
    # Layers after the version ARG rerun when the content tag changes.
    if image.apt_packages or image.inputs:
        version = f"GE_CONTENT_VERSION={tag.rsplit(':', 1)[1]}"
    else:
        version = f"GE_SOURCE_COMMIT={source_commit}"
    if image.inputs and not image.apt_packages:
        # Each `apk fetch` step refuses a build without its file's SHA-256, so a command
        # lacking one is refused here rather than inside buildx.
        missing = set(final_stage(image.dockerfile)[1]) - set(offered or {})
        if missing:
            raise ValueError(f"no SHA-256 for {', '.join(sorted(missing))}")
    command = [
        "docker",
        "buildx",
        "build",
        "--platform",
        "linux/amd64",
        "--tag",
        tag,
        *(["--tag", release] if release else []),
        "--file",
        str(image.dockerfile),
        "--build-arg",
        version,
    ]
    base = base_ref or base_tag(image, tag)
    if base is not None:
        command += ["--build-arg", f"BASE={base}"]
    for package, sha in (offered or {}).items():
        command += ["--build-arg", f"{digest_arg(package)}={sha}"]
    if image.apt_packages:
        command += ["--build-arg", "GE_APT_PACKAGES=" + " ".join(image.apt_packages)]
        if apt_digest:
            command += ["--build-arg", f"GE_APT_PLAN_SHA256={apt_digest}"]
    environment = os.environ if build_environment is None else build_environment
    for name in image.build_args:
        if value := environment.get(name):
            command += ["--build-arg", f"{name}={value}"]
    if push:
        command += ["--metadata-file", str(context / "metadata.json"), "--push"]
    else:
        command.append("--load")
    return [*command, str(context)]


def pushed_reference(tag: str) -> str | None:
    """The digest reference a pushed tag already names, or None when it is absent;
    any other registry failure stops the build rather than overwrite the tag."""
    inspected = subprocess.run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            tag,
            "--format",
            "{{json .Manifest}}",
        ],
        capture_output=True,
        text=True,
    )
    if inspected.returncode != 0:
        if "not found" in inspected.stderr:
            return None
        raise SystemExit(f"inspecting {tag} failed: {inspected.stderr.strip()}")
    return f"{tag.rsplit(':', 1)[0]}@{json.loads(inspected.stdout)['digest']}"


def add_tag(ref: str, tag: str) -> None:
    """Add *tag* to the pushed digest *ref*, leaving the digest unchanged. A refusal
    exits, since the prune's release hold finds a release's image only by this tag."""
    added = subprocess.run(
        ["gcloud", "artifacts", "docker", "tags", "add", ref, tag, "--quiet"],
        capture_output=True,
        text=True,
    )
    if added.returncode != 0:
        raise SystemExit(f"tagging {ref} as {tag} failed: {added.stderr.strip()}")


def local_image_id(tag: str) -> str | None:
    """The local image ID *tag* names, or None when the local store has no such tag."""
    found = subprocess.run(
        ["docker", "image", "inspect", tag, "--format", "{{.Id}}"],
        capture_output=True,
        text=True,
    )
    return (found.stdout.strip() or None) if found.returncode == 0 else None


def drop_older_local_copies(tag: str, displaced: str | None = None) -> None:
    """Untag the repository's other local copies once *tag* is pushed (the registry
    keeps every tag); a copy in use stays and a failed removal never fails a build."""
    repository = tag.rsplit(":", 1)[0]
    listed = subprocess.run(
        [
            "docker",
            "image",
            "ls",
            repository,
            "--format",
            "{{.Repository}}:{{.Tag}} {{.ID}}",
        ],
        capture_output=True,
        text=True,
    )
    if listed.returncode != 0:
        return
    # An untagged copy (pulled by digest) lists as `repo:<none>` and goes by its ID.
    rows = [
        parts for parts in map(str.split, listed.stdout.splitlines()) if len(parts) == 2
    ]
    older = [
        image_id if ref.endswith(":<none>") else ref
        for ref, image_id in rows
        if ref != tag
    ]
    # A same-tag rebuild leaves the image it displaced untagged, outside the listing.
    # Beast builds on buildx's `default` docker driver, whose --push also moves the
    # local tag (each pushed release left a local copy), so the tag names the new image.
    if displaced is not None and displaced != local_image_id(tag):
        older.append(displaced)
    if older:
        subprocess.run(
            ["docker", "image", "rm", *older], capture_output=True, text=True
        )


def main(argv: list[str] | None = None) -> int:
    """Build an image or retag a digest authorized for reuse."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", choices=sorted(IMAGES))
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument(
        "--image-version",
        default=None,
        help="The tag's version, or a second tag on an image named by its content.",
    )
    parser.add_argument("--print", dest="print_only", action="store_true")
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument(
        "--json", action="store_true", help="End with the pushed reference as JSON."
    )
    parser.add_argument(
        "--reuse",
        action="store_true",
        help="Name the tag's pushed digest if it exists.",
    )
    parser.add_argument(
        "--build-record", type=Path, help="verified previous Build record"
    )
    parser.add_argument(
        "--base-ref", help="control-plane digest produced by this Build"
    )
    args = parser.parse_args(argv)

    image = IMAGES[args.image]
    if args.base_ref is not None and not image.base:
        parser.error("--base-ref requires an image with a release base")
    source_commit = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    repository = f"{args.registry}/{image.repository}"
    commit_tag = f"{repository}:{args.image_version or source_commit[:12]}"
    uses_commit_tag = bool(args.image_version or image.apt_packages)
    # Refusing first keeps a dirty build from reading the registry or package indexes.
    if not args.print_only:
        try:
            _refuse_if_dirty(allow_dirty=args.allow_dirty)
        except DirtyCheckout as exc:
            raise SystemExit(str(exc)) from exc
    if (
        args.build_record is None
        and uses_commit_tag
        and args.reuse
        and not args.print_only
        and (held := pushed_reference(commit_tag))
    ):
        print(f"reused {held}")
        _print_record(args, commit_tag, held, source_commit)
        return 0
    tag = commit_tag
    offered: dict[str, str] = {}
    if image.inputs and not image.apt_packages:
        offered = offered_files(image)
        tag = f"{repository}:{content_version(image, offered)}"
    if args.print_only:
        print(json.dumps({"tag": tag, "dockerfile": str(image.dockerfile)}, indent=2))
        return 0

    with tempfile.TemporaryDirectory(prefix=f"{image.repository}-ctx-") as tmp:
        context = Path(tmp)
        push = not args.no_push
        apt_digest = None
        base_ref = args.base_ref
        runner_contract = None
        staged = False
        apt_program = (
            (REPO_ROOT / _APT_PROGRAM).read_bytes() if image.apt_packages else b""
        )
        environment = {name: os.environ.get(name, "") for name in image.build_args}
        if image.apt_packages and push:
            if base_release := base_tag(image, commit_tag):
                if base_ref is not None:
                    expected_base = f"{base_release.rsplit(':', 1)[0]}@sha256:"
                    if not base_ref.startswith(expected_base) or not re.fullmatch(
                        r"[0-9a-f]{64}", base_ref.removeprefix(expected_base)
                    ):
                        raise SystemExit("invalid control-plane build digest")
                elif args.build_record is None:
                    base_ref = pushed_reference(base_release)
                if base_ref is None:
                    raise SystemExit("control-plane release digest is unavailable")
            version, apt_digest, runner_contract, staged = prepare_debian_content(
                image, context, source_commit, environment, base_ref, apt_program
            )
            if version:
                tag = f"{repository}:{version}"

        release = commit_tag if tag != commit_tag and uses_commit_tag else None
        record = None
        if args.reuse and args.build_record is not None and tag != commit_tag:
            record = recorded_build(
                args.build_record, repository, tag, source_commit, runner_contract
            )
        # Build checks an independent record. Zero's standalone reuse predates it.
        legacy = (
            args.build_record is None
            and not image.apt_packages
            and (tag != commit_tag or not uses_commit_tag)
        )
        if args.reuse and (record is not None or legacy):
            try:
                pushed = pushed_reference(tag)
            except (
                KeyError,
                OSError,
                ValueError,
                subprocess.SubprocessError,
                SystemExit,
            ) as exc:
                if legacy:
                    raise
                print(
                    f"{image.repository}: content lookup failed; building ({exc})",
                    file=sys.stderr,
                )
                pushed = None
                tag, release = commit_tag, None
            if pushed is not None and (legacy or (record and pushed == record[0])):
                if release:
                    add_tag(pushed, release)
                print(f"reused {pushed}")
                _print_record(
                    args,
                    tag,
                    pushed,
                    source_commit,
                    build_source=record[1] if record else source_commit,
                    runner_contract=runner_contract,
                )
                return 0

        if not staged:
            image.stage(context)
        if image.apt_packages:
            apt_target = context / _APT_PROGRAM
            apt_target.parent.mkdir(parents=True, exist_ok=True)
            apt_target.write_bytes(apt_program)

        def build(tag: str, offered: Mapping[str, str]) -> int:
            """Print and run the buildx command for *tag*; buildx's exit status."""
            command = build_command(
                image,
                tag,
                source_commit,
                context,
                push=push,
                release=release,
                offered=offered,
                apt_digest=apt_digest,
                base_ref=base_ref,
                build_environment=environment,
            )
            print(shlex.join(command), flush=True)
            return subprocess.call(command)

        displaced = local_image_id(tag) if push else None
        status = build(tag, offered)
        # The Dockerfile refuses a file Alpine replaced after the tag was named, so one
        # more build installs the new file under its own tag; any other failure stands.
        # Review note (PR 2111): this is one rebuild for one observed change, not a cap
        # on a retry loop (Code rule 12); a loop would re-read Alpine's index until it
        # settled, which is the polling Code rule 10 forbids.
        if status != 0 and offered and (again := offered_files(image)) != offered:
            tag = f"{repository}:{content_version(image, again)}"
            print(
                f"Alpine served new files during the build; building {tag}", flush=True
            )
            displaced = local_image_id(tag) if push else None
            status = build(tag, again)
        if status != 0:
            return status
        if not push:
            print(f"loaded {tag}")
            return 0
        pushed = digest_from_metadata(context / "metadata.json", tag)
        if pushed is None:
            raise SystemExit(f"pushed {tag} but buildx reported no digest")
        print(f"pushed {pushed}")
        drop_older_local_copies(tag, displaced)
        _print_record(args, tag, pushed, source_commit, runner_contract=runner_contract)
    return 0


def _print_record(
    args: argparse.Namespace,
    tag: str,
    ref: str,
    commit: str,
    *,
    build_source: str | None = None,
    runner_contract: str | None = None,
) -> None:
    """Print the release result and retain provenance in Build mode."""
    if args.json:
        # The Deploy workflow reads this line into the release payload (KTD9).
        row = {"image": args.image, "tag": tag, "ref": ref, "commit": commit}
        if args.build_record is not None:
            row["build_source"] = build_source or commit
            if runner_contract is not None:
                row["runner_contract"] = runner_contract
        print(json.dumps(row))


if __name__ == "__main__":
    sys.exit(main())
