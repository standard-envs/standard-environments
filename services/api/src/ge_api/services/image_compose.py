"""Build a task's agent image from its MCP selection (ticket 018, D16, SPEC 8.4c).

The authoring flow lets a contributor pick MCP servers from a selector or point
at a GitHub repo (R4, R28). This module is what turns that selection into a
runnable container: it resolves the selection into an addressable `BuildSpec`
(`image_spec.py`), renders a Dockerfile from it, builds it, certifies the result
against the five-verb contract (012), and records it as `image_origin =
'composed'` (017).

---

**Why the image is built out of band rather than by Harbor.** This is the
measured constraint the whole shape follows from. Harbor's
`should_upload_environment_dir()` returns `False` the moment
`environment/Dockerfile` exists (`harbor/environments/definition.py:39`), so
letting Harbor build a composed image per task would silently disable the world
upload that `stage` exists to consume -- tasks would run against an empty world
and grade against nothing, with no error anywhere. A composed image is therefore
pre-built here and named by `docker_image`, which is also the only shape in which
a cache is possible at all. Harbor 0.21.0 has no image-composition support to
reuse; verified against the installed source.

**Layer order, and what it actually buys.** Base, then one apt layer for the
union of declared system packages, then one layer per MCP in name order, then a
~1 KB manifest layer. Adding a fourth MCP that declares no new system package
rebuilds exactly one layer -- docker's cache reuses the whole prefix, because the
prefix is a pure function of the sorted selection. Adding one that *does* declare
a new package invalidates the apt layer and everything after it. That trade is
deliberate: per-MCP apt layers would preserve cache reuse in that case and cost
a `apt-get update` per selected server, and the union keeps the Dockerfile small
and the byte count honest.

**The five verbs come from the base and composition never touches them.** This is
what keeps the contract from being re-implemented per selection, and it is only
possible because `ge-minimal` dispatches by drop-in directory: `ge-mcp <name>`
exec's `/opt/ge/mcp/<name>/run`, and `ge-roots` unions `/etc/ge-roots` with every
installed server's `roots` file, so `ge-stage` and `ge-collect` are
selection-independent *by construction*. Apex's equivalent cannot be composed --
`apex-mcp` is one bash `case` in a base layer carrying every server's
environment, and `apex-stage`/`apex-collect` hardcode `/filesystem` and
`/.apps_data`, so adding a server with a new state root there produces a task
that grades against a snapshot missing that server's data, silently.

**Certification is not advisory.** Every composed image is run through 012's
`certify_image()` before it can be recorded as usable. An image that fails is a
*build* failure, not a task failure: the spec lands on `failed`, the image row is
still written with `contract_ok = false` so the evidence survives, and the CLI
exits non-zero.

**Local daemon only, and the consequence is stated rather than smoothed over.**
The ticket excludes registry push, so `registry_host` stays NULL and 017's
portability signal correctly reports "not yet portable" -- a composed image runs
on the machine that built it and nowhere else. SPEC 8.7 names an image registry
with warm caches as required plumbing for the GKE substrate, so this is a
deferral with a due date, not a design.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import signal
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ImageBuildSpec, ImageBuildSpecMcp
from ge_api.services.image_contract import (
    CONTRACT_VERSION,
    ContractCheckError,
    ContractManifest,
    ContractReport,
    DockerRunner,
    certify_image,
    discover_manifest,
    record_contract_check,
)
from ge_api.services.image_spec import (
    SPEC_SCHEMA,
    BuildSpec,
    McpSource,
    ResolvedMcp,
    SpecError,
    git_subdir,
    load_spec_document,
    resolve_spec,
)
from ge_api.services.images import resolve_image
from ge_core.models.catalog import ImageBuildStatus, ImageOrigin, McpSourceKind

logger = logging.getLogger(__name__)

#: A composed image is a base plus a handful of small layers, so this is
#: generous rather than tight -- but bounded, because a hung `docker build`
#: behind a dead registry should fail a submission rather than hold it forever.
DEFAULT_BUILD_TIMEOUT_SECONDS = 1800.0

#: Enough of a failed build's output to act on. The whole log can be tens of
#: thousands of lines of layer chatter; what fails is at the end.
_LOG_TAIL_LINES = 40

#: A POSIX shell name. An env key is sourced as shell syntax, so nothing else is one.
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ComposeError(RuntimeError):
    """The composition could not be performed.

    Distinct from an image that failed certification, exactly as
    `ContractCheckError` is: one is a fact about this machine or this spec, the
    other is a fact about the image that got built. Recording the first as the
    second would mark a selection bad because docker was not running.
    """


class ComposeCancelled(ComposeError):
    """The durable owner cancelled an in-flight image composition."""


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------


def _sh_single_quote(value: str) -> str:
    """POSIX single-quote *value* for a sourced `env` file."""
    return "'" + value.replace("'", "'\\''") + "'"


def render_run_script(mcp: ResolvedMcp) -> str:
    """`/opt/ge/mcp/<name>/run` -- what `ge-mcp <name>` exec's.

    Generated rather than shipped by the component, which is the small decision
    that lets one descriptor format serve both a vendored catalog component and
    a cloned GitHub repository (R4, R28). A repo written for `uvx` or `npx` has
    no reason to carry a file laid out for our dispatcher; it has every reason
    to carry a `component.toml` saying how to start.
    """
    return (
        "#!/bin/sh\n"
        "# Generated by `ge-ingest image compose`. Do not edit in the image.\n"
        f"# Component: {mcp.name} {mcp.version}\n"
        "set -eu\n"
        f"exec {mcp.run}\n"
    )


def render_env_file(mcp: ResolvedMcp) -> str:
    """`/opt/ge/mcp/<name>/env` -- sourced by `ge-mcp` before exec.

    This file exists because Harbor's `[[environment.mcp_servers]]` entries
    carry only `command` and `args` -- no `cwd`, no `env`
    (`harbor.models.task.config.MCPServerConfig`) -- so something inside the
    image has to supply the environment, by name.
    """
    lines = [
        "# Generated by `ge-ingest image compose`. Sourced by ge-mcp before exec.",
    ]
    for key, value in mcp.env:
        if not _ENV_KEY_RE.fullmatch(key):
            raise ComposeError(
                f"{mcp.name}: env key {key!r} is not a shell identifier; the "
                "env file is sourced, so anything else is an injection."
            )
        lines.append(f"{key}={_sh_single_quote(value)}")
        lines.append(f"export {key}")
    return "\n".join(lines) + "\n"


def render_roots_file(mcp: ResolvedMcp) -> str:
    """`/opt/ge/mcp/<name>/roots` -- unioned by `ge-roots`.

    The one file that makes `stage` and `collect` independent of the selection.
    """
    lines = [f"# State roots owned by {mcp.name} {mcp.version}."]
    lines.extend(mcp.roots)
    return "\n".join(lines) + "\n"


def render_manifest(spec: BuildSpec, base: ContractManifest) -> dict:
    """The composed image's `/etc/ge-contract.json`.

    The verb paths are the base's, unchanged -- composition adds `mcp <name>`
    handlers and nothing else. What changes is the advertisement: the merged
    server list is what lets 012's checker probe each server rather than only
    the dispatcher, and what lets the workbench generate
    `[[environment.mcp_servers]]` stanzas without knowing which image it got.
    """
    roots = list(
        dict.fromkeys(
            (*base.state_roots, *(root for mcp in spec.mcps for root in mcp.roots))
        )
    )
    servers = sorted({*base.mcp_servers, *spec.mcp_names})
    manifest = {
        "contract_version": base.contract_version or CONTRACT_VERSION,
        "image": spec.tag,
        "verbs": dict(base.verbs),
        "mcp_servers": servers,
        "state_roots": roots,
        # Provenance, in the image itself: given only a running container, the
        # selection that produced it is one `cat` away. Without this a composed
        # image on a machine whose index has been rebuilt is anonymous.
        "composed_from": {
            "schema": SPEC_SCHEMA,
            "spec_digest": spec.digest,
            "base_reference": spec.base_reference,
            "base_digest": spec.base_digest,
        },
    }
    for key in ("stage_dir_env", "stage_expect_env", "collect_path_env"):
        value = getattr(base, key, "")
        if value:
            manifest[key] = value
    return manifest


def render_dockerfile(spec: BuildSpec) -> str:
    """The generated build. Layer order is the whole point of this function."""
    lines = [
        "# Generated by `ge-ingest image compose` -- do not edit.",
        f"# Build spec {spec.digest}",
        f"# Selection: {', '.join(spec.mcp_names) or '(none)'}",
        "#",
        "# Layer order is load-bearing: base, then system packages, then one",
        "# layer per MCP in name order, then the manifest. Adding a server that",
        "# declares no new package rebuilds exactly one layer.",
        "",
        # The tag rather than `base@digest`: a locally built base has no
        # registry to resolve a digest reference against, so `FROM x@sha256:...`
        # is not portable to the machine that built the base. The pin is real
        # anyway -- the resolved base digest is inside the spec digest, and
        # `compose` re-resolves and refuses to build when the tag has moved.
        f"FROM {spec.base_reference}",
        "",
    ]

    if spec.system_packages:
        packages = " ".join(spec.system_packages)
        lines += [
            "# Declared system packages, unioned across the selection and sorted",
            "# so the layer is a function of the set rather than of the order.",
            "RUN apt-get update \\",
            f"    && apt-get install --no-install-recommends -y {packages} \\",
            "    && rm -rf /var/lib/apt/lists/*",
            "",
        ]

    for mcp in spec.mcps:
        lines += [
            f"# --- {mcp.name} {mcp.version} "
            f"({mcp.source.kind.value}) {'-' * max(0, 40 - len(mcp.name))}",
            f"COPY mcp/{mcp.name}/ /opt/ge/mcp/{mcp.name}/",
        ]
        run_line = f"RUN chmod 0755 /opt/ge/mcp/{mcp.name}/run"
        for install in mcp.install:
            run_line += f" \\\n    && {install}"
        lines.append(run_line)
        lines.append("")

    lines += [
        "# The advertisement, last and tiny: which servers this image carries and",
        "# which state roots they own. 012's checker reads it; the workbench",
        "# generates task.toml from it.",
        "COPY ge-contract.json /etc/ge-contract.json",
        "",
        f'LABEL org.opencontainers.image.title="{spec.tag}" \\',
        '      org.opencontainers.image.description="Composed environment image '
        'built from an MCP selection (ticket 018)." \\',
        f'      dev.generalenvironments.build-spec-digest="{spec.digest}" \\',
        f'      dev.generalenvironments.base-digest="{spec.base_digest}"',
    ]
    return "\n".join(lines) + "\n"


def stage_build_context(spec: BuildSpec, context: Path, base: ContractManifest) -> None:
    """Write the build context: Dockerfile, manifest, and one dir per MCP."""
    context = Path(context)
    (context / "mcp").mkdir(parents=True, exist_ok=True)
    for mcp in spec.mcps:
        if mcp.local_dir is None:  # pragma: no cover - resolution guarantees one
            raise ComposeError(f"{mcp.name} has no local checkout to copy")
        target = context / "mcp" / mcp.name
        shutil.copytree(
            mcp.local_dir,
            target,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
        )
        # Written after the copy, so a component that happens to ship files by
        # these names cannot shadow the dispatcher's contract.
        (target / "run").write_text(render_run_script(mcp), encoding="utf-8")
        (target / "env").write_text(render_env_file(mcp), encoding="utf-8")
        (target / "roots").write_text(render_roots_file(mcp), encoding="utf-8")

    (context / "ge-contract.json").write_text(
        json.dumps(render_manifest(spec, base), indent=2) + "\n", encoding="utf-8"
    )
    (context / "Dockerfile").write_text(render_dockerfile(spec), encoding="utf-8")


# ---------------------------------------------------------------------------
# docker
# ---------------------------------------------------------------------------


async def _run(
    argv: Sequence[str],
    *,
    timeout: float,
    progress: Callable[[bytes], None] | None = None,
    wait_cancelled: Callable[[], Awaitable[None]] | None = None,
) -> tuple[int, str, str]:
    """Race child completion, a cancellation wait, and the operation deadline."""
    if shutil.which(argv[0]) is None:
        raise ComposeError(f"{argv[0]} is not on PATH, so no image can be composed")
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise ComposeError(f"could not run {argv[0]}: {exc}") from exc

    progress_errors: list[Exception] = []

    async def read(stream: asyncio.StreamReader) -> bytes:
        """Drain output even when a progress callback fails."""
        chunks: list[bytes] = []
        while chunk := await stream.read(64 * 1024):
            chunks.append(chunk)
            if progress is not None and not progress_errors:
                try:
                    progress(chunk)
                except Exception as exc:  # drain before surfacing callback failure
                    progress_errors.append(exc)
        return b"".join(chunks)

    async def stop() -> None:
        """Terminate the process group, then kill it if it misses the deadline."""
        if process.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(asyncio.shield(exit_task), timeout=1)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await exit_task

    assert process.stdout is not None and process.stderr is not None
    stdout_task = asyncio.create_task(read(process.stdout))
    stderr_task = asyncio.create_task(read(process.stderr))
    exit_task = asyncio.create_task(process.wait())
    cancel_task = (
        asyncio.ensure_future(wait_cancelled()) if wait_cancelled is not None else None
    )
    timed_out = False
    was_cancelled = False
    failure: BaseException | None = None
    try:
        done, _ = await asyncio.wait(
            {exit_task, *([cancel_task] if cancel_task is not None else [])},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            timed_out = True
            await stop()
        elif cancel_task is not None and cancel_task in done:
            cancel_task.result()
            was_cancelled = True
            await stop()
        else:
            await exit_task
    except BaseException as exc:
        failure = exc
        await asyncio.shield(stop())
    finally:
        if cancel_task is not None and not cancel_task.done():
            cancel_task.cancel()
            with suppress(asyncio.CancelledError):
                await cancel_task
    drains = asyncio.gather(stdout_task, stderr_task)
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(drains), timeout=1)
    except TimeoutError:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        stdout, stderr = await drains
    if failure is not None:
        raise failure
    if timed_out:
        raise ComposeError(f"{argv[0]} did not finish within {timeout:.0f}s") from None
    if was_cancelled:
        raise ComposeCancelled(f"{argv[0]} was cancelled")
    if progress_errors:
        raise progress_errors[0]
    return (
        process.returncode if process.returncode is not None else await exit_task,
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
    )


async def image_exists(
    reference: str,
    *,
    timeout: float = 60.0,
    runner: DockerRunner | None = None,
) -> bool:
    """Whether the local daemon already holds *reference*.

    **This is the cache.** Not the database: `compose` has to work without a
    live Postgres -- the acceptance runs it against a spec file and nothing else
    -- and a cache whose authority is a row would report a hit for an image
    somebody has since pruned. The daemon is asked about the thing the daemon
    owns.
    """
    if shutil.which("docker") is None:
        raise ComposeError("docker is not on PATH, so no image can be composed")
    argv = ["docker", "image", "inspect", reference]
    code, _, _ = (
        await _run(argv, timeout=timeout)
        if runner is None
        else await runner(argv, timeout)
    )
    return code == 0


async def fetch_git_component(
    source: McpSource, into: Path, *, timeout: float = 600.0
) -> Path:
    """Clone a contributor's MCP repository at its pinned commit (R28).

    A blobless partial clone of one commit rather than a shallow clone of a
    branch: `--depth 1` needs a ref name and R28's protocol is a *commit*, so
    the fetch is by SHA and the checkout is detached. Expect trial and error to
    get a given repo building -- that is R28's own expectation, and the reason
    the failure message carries git's stderr rather than a summary of it.
    """
    if source.commit is None or source.repo is None:  # pragma: no cover - parsed
        raise ComposeError("a git-sourced MCP needs both `repo` and `commit`")
    if source.repo.startswith("-"):
        raise ComposeError(
            f"git repo {source.repo!r} starts with '-', which git reads as an "
            "option rather than a URL"
        )
    try:
        subdir = git_subdir(source.subdir or "", f"git repo {source.repo!r}")
    except SpecError as exc:
        raise ComposeError(str(exc)) from None
    target = Path(into)
    target.mkdir(parents=True, exist_ok=True)
    steps = [
        ["git", "init", "--quiet", str(target)],
        ["git", "-C", str(target), "remote", "add", "origin", source.repo],
        [
            "git",
            "-C",
            str(target),
            "fetch",
            "--quiet",
            "--depth",
            "1",
            "--filter=blob:none",
            "origin",
            source.commit,
        ],
        ["git", "-C", str(target), "checkout", "--quiet", "FETCH_HEAD"],
    ]
    for argv in steps:
        code, _, stderr = await _run(argv, timeout=timeout)
        if code != 0:
            raise ComposeError(
                f"could not fetch {source.repo} at {source.commit}: "
                f"{' '.join(argv)} exited {code}: {stderr.strip() or '(no output)'}"
            )
    checkout = target / subdir if subdir else target
    if not checkout.is_dir():
        raise ComposeError(
            f"{source.repo} at {source.commit} has no directory {source.subdir!r}"
        )
    resolved = checkout.resolve()
    if not resolved.is_relative_to(target.resolve()):
        raise ComposeError(
            f"{source.repo} at {source.commit} has a subdir {source.subdir!r} "
            "that resolves outside the checkout"
        )
    return resolved


# ---------------------------------------------------------------------------
# the composition
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ComposeResult:
    """What one `compose` run concluded, and enough of why to act on it."""

    spec: BuildSpec
    #: True when this run did not invoke `docker build`.
    cache_hit: bool = False
    report: ContractReport | None = None
    status: ImageBuildStatus = ImageBuildStatus.PENDING
    error: str | None = None
    build_log_tail: str = ""
    elapsed_seconds: float = 0.0
    composed_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def tag(self) -> str:
        return self.spec.tag

    @property
    def image_digest(self) -> str | None:
        resolved = self.report.resolved if self.report else None
        return resolved.resolved_digest if resolved else None

    @property
    def size_bytes(self) -> int | None:
        resolved = self.report.resolved if self.report else None
        return resolved.size_bytes if resolved else None

    @property
    def usable(self) -> bool:
        return self.status is ImageBuildStatus.BUILT

    def render(self) -> str:
        lines = [
            f"build spec digest  {self.spec.digest}",
            f"image              {self.tag}",
            f"base               {self.spec.base_reference}  {self.spec.base_digest}",
            f"mcp servers        {', '.join(self.spec.mcp_names) or '(none)'}",
            f"system packages    {', '.join(self.spec.system_packages) or '(none)'}",
            "cache              "
            + ("HIT (no docker build)" if self.cache_hit else "miss (built)"),
        ]
        digest = self.image_digest or "(unresolved)"
        size = f"  {self.size_bytes / 1e9:.2f} GB" if self.size_bytes else ""
        lines.append(f"image digest       {digest}{size}")
        if self.report is not None:
            lines.append("")
            lines.append(self.report.render())
        lines.append("")
        lines.append(f"status             {self.status.value}")
        if self.error:
            lines.append(f"error              {self.error}")
        if self.build_log_tail:
            lines.append("")
            lines.append("build log (tail):")
            lines.extend(f"  {line}" for line in self.build_log_tail.splitlines())
        return "\n".join(lines)


async def resolve_build_spec(
    spec_path: Path,
    *,
    catalog_root: Path,
    fetch_root: Path | None = None,
) -> BuildSpec:
    """Read a spec file and resolve it, touching no image.

    Separated from `compose_image` because "does this selection make sense" is a
    question worth answering on its own -- the workbench asks it while the
    contributor is still typing, and the acceptance requires that a spec naming
    an unknown MCP fails before any build starts.
    """
    document = load_spec_document(spec_path)
    base_reference = document.get("base")
    if not isinstance(base_reference, str) or not base_reference.strip():
        raise SpecError(f"{spec_path}: `base` is required and must be a string")
    resolved_base = await resolve_image(base_reference.strip())
    if resolved_base.resolved_digest is None:
        raise ComposeError(
            f"the base image {base_reference} could not be resolved "
            f"({resolved_base.resolution_error or 'not present locally'}). A "
            "spec digest that did not cover the base bytes would be a cache "
            "key that lies, so there is nothing to build until it resolves."
        )

    loop = asyncio.get_running_loop()
    fetched: dict[str, Path] = {}

    def git_resolver(source: McpSource) -> Path:
        # Called synchronously from `resolve_spec`, which is deliberately free
        # of async and subprocess concerns. The clone is the one thing that
        # cannot be, so it is bounced back onto the running loop here.
        key = f"{source.repo}@{source.commit}/{source.subdir or ''}"
        if key not in fetched:
            root = Path(fetch_root or tempfile.mkdtemp(prefix="ge-mcp-fetch-"))
            into = root / f"{abs(hash(key)):x}"
            fetched[key] = asyncio.run_coroutine_threadsafe(
                fetch_git_component(source, into), loop
            ).result()
        return fetched[key]

    return await asyncio.to_thread(
        resolve_spec,
        document,
        catalog_root=Path(catalog_root),
        base_digest=resolved_base.resolved_digest,
        git_resolver=git_resolver,
        where=str(spec_path),
    )


async def compose_image(
    spec_path: Path,
    *,
    catalog_root: Path,
    rebuild: bool = False,
    build_timeout: float = DEFAULT_BUILD_TIMEOUT_SECONDS,
    certify: bool = True,
    mcp_timeout: float | None = None,
) -> ComposeResult:
    """Resolve, build if needed, and certify one composed image.

    The order matters and is the acceptance criterion: resolution first and with
    no side effects, so an unknown MCP fails before anything is built; then the
    cache check, so a repeated selection never reaches `docker build`; then the
    build; then certification, which is what decides whether the result is
    usable at all.
    """
    started = time.monotonic()
    spec = await resolve_build_spec(spec_path, catalog_root=catalog_root)
    return await _compose_resolved_spec(
        spec,
        started=started,
        rebuild=rebuild,
        build_timeout=build_timeout,
        certify=certify,
        mcp_timeout=mcp_timeout,
    )


async def compose_build_spec(
    spec: BuildSpec,
    *,
    rebuild: bool = False,
    build_timeout: float = DEFAULT_BUILD_TIMEOUT_SECONDS,
    certify: bool = True,
    mcp_timeout: float | None = None,
    progress: Callable[[bytes], None] | None = None,
    wait_cancelled: Callable[[], Awaitable[None]] | None = None,
) -> ComposeResult:
    """Compose the persisted spec; `wait_cancelled` returns only on cancellation.
    Recheck its mutable base tag before building content-addressed bytes."""
    started = time.monotonic()

    async def run_docker(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
        """Apply the same cancellation wait to every Docker phase."""
        return await _run(argv, timeout=timeout, wait_cancelled=wait_cancelled)

    resolved_base = await resolve_image(spec.base_reference, runner=run_docker)
    if resolved_base.resolved_digest != spec.base_digest:
        actual = (
            resolved_base.resolved_digest
            or resolved_base.resolution_error
            or "not present locally"
        )
        raise ComposeError(
            f"the base image {spec.base_reference} no longer resolves to "
            f"the persisted digest {spec.base_digest} ({actual})"
        )
    return await _compose_resolved_spec(
        spec,
        started=started,
        rebuild=rebuild,
        build_timeout=build_timeout,
        certify=certify,
        mcp_timeout=mcp_timeout,
        progress=progress,
        wait_cancelled=wait_cancelled,
        runner=run_docker,
    )


async def _compose_resolved_spec(
    spec: BuildSpec,
    *,
    started: float,
    rebuild: bool,
    build_timeout: float,
    certify: bool,
    mcp_timeout: float | None,
    progress: Callable[[bytes], None] | None = None,
    wait_cancelled: Callable[[], Awaitable[None]] | None = None,
    runner: DockerRunner | None = None,
) -> ComposeResult:
    """Run ticket 018's cache/build/certification pipeline for one pinned spec."""
    result = ComposeResult(spec=spec)

    if not rebuild and await image_exists(spec.tag, runner=runner):
        result.cache_hit = True
        logger.info("cache hit for %s (%s)", spec.tag, spec.digest)
    else:
        base_manifest, _ = await discover_manifest(spec.base_reference, runner=runner)
        if base_manifest.source != "manifest":
            raise ComposeError(
                f"{spec.base_reference} declares no /etc/ge-contract.json, so "
                "it cannot be composed onto. Composition adds `mcp <name>` "
                "handlers to a base that already implements the five verbs and "
                "dispatches them by drop-in directory; an image whose contract "
                "had to be inferred from a verb prefix has neither."
            )
        with tempfile.TemporaryDirectory(prefix="ge-compose-") as tmp:
            context = Path(tmp)
            stage_build_context(spec, context, base_manifest)
            code, stdout, stderr = await _run(
                [
                    "docker",
                    "build",
                    "--tag",
                    spec.tag,
                    "--file",
                    str(context / "Dockerfile"),
                    str(context),
                ],
                timeout=build_timeout,
                progress=progress,
                wait_cancelled=wait_cancelled,
            )
        log = (stdout + stderr).strip().splitlines()
        result.build_log_tail = "\n".join(log[-_LOG_TAIL_LINES:])
        if code != 0:
            result.status = ImageBuildStatus.FAILED
            result.error = f"docker build exited {code}"
            result.elapsed_seconds = time.monotonic() - started
            return result

    if not certify:
        result.status = ImageBuildStatus.PENDING
        result.elapsed_seconds = time.monotonic() - started
        return result

    async def default_runner(
        argv: Sequence[str], timeout: float
    ) -> tuple[int, str, str]:
        """Run certification commands with the composition cancellation wait."""
        return await _run(argv, timeout=timeout, wait_cancelled=wait_cancelled)

    certification_runner = runner or default_runner

    try:
        report = (
            await certify_image(spec.tag, runner=certification_runner)
            if mcp_timeout is None
            else await certify_image(
                spec.tag,
                mcp_timeout=mcp_timeout,
                runner=certification_runner,
            )
        )
    except ContractCheckError as exc:
        result.status = ImageBuildStatus.FAILED
        result.error = str(exc)
        result.elapsed_seconds = time.monotonic() - started
        return result

    result.report = report
    if report.contract_ok:
        result.status = ImageBuildStatus.BUILT
    else:
        # A composed image that fails certification is a build failure, not a
        # task failure. The image is deliberately *not* deleted: the per-verb
        # detail is the whole finding, and a reviewer handed a status with no
        # image to inspect cannot act on it.
        result.status = ImageBuildStatus.FAILED
        failed = [v.verb for v in report.verbs if not v.is_ok]
        result.error = report.error or (
            "failed the five-verb contract: " + ", ".join(failed)
        )
    result.elapsed_seconds = time.monotonic() - started
    return result


# ---------------------------------------------------------------------------
# recording
# ---------------------------------------------------------------------------


async def record_composition(
    session: AsyncSession,
    result: ComposeResult,
    *,
    author_id: str | None = None,
) -> UUID:
    """Persist the spec, its selection, and the image it produced.

    **`status` is derived here and never passed in**, the same discipline
    `record_contract_check` applies to `contract_ok`: the acceptance asks that a
    composed image failing certification is not recorded as usable, and the way
    to guarantee that is to leave no argument through which a caller could claim
    otherwise.

    The image row is written through `record_contract_check(origin=COMPOSED)` so
    a composed image is recorded by exactly the same path as any other certified
    image, carrying its per-verb detail. That is also what makes the failure
    case coherent: the row exists with `contract_ok = false`, and it is the
    *spec* that stays unusable.
    """
    spec = result.spec
    row = await session.scalar(
        sa.select(ImageBuildSpec).where(ImageBuildSpec.spec_digest == spec.digest)
    )
    created = row is None
    if row is None:
        row = ImageBuildSpec(
            spec_digest=spec.digest,
            schema_version=SPEC_SCHEMA,
            base_reference=spec.base_reference,
            base_digest=spec.base_digest,
            tag=spec.tag,
            system_packages=list(spec.system_packages),
            author_id=author_id,
        )
        session.add(row)
        await session.flush()
        for position, mcp in enumerate(spec.mcps):
            session.add(
                ImageBuildSpecMcp(
                    spec_id=row.spec_id,
                    name=mcp.name,
                    position=position,
                    version=mcp.version,
                    source_kind=mcp.source.kind,
                    source_path=mcp.source.path,
                    content_digest=mcp.source.content_digest,
                    source_repo=mcp.source.repo,
                    source_commit=mcp.source.commit,
                    source_subdir=mcp.source.subdir,
                )
            )
    elif author_id is not None and row.author_id is None:
        row.author_id = author_id

    if result.report is not None:
        image_id = await record_contract_check(
            session, result.report, origin=ImageOrigin.COMPOSED
        )
        row.built_image_id = image_id
        row.built_at = result.composed_at

    # Ordered so the invariant is unmissable: a spec is `built` only when an
    # image row exists behind it *and* that image passed certification. A bare
    # spec records demand; it must not erase a terminal cache result.
    if result.report is not None and result.report.contract_ok:
        row.status = ImageBuildStatus.BUILT
        row.build_error = None
    elif result.report is not None or result.error is not None:
        row.status = ImageBuildStatus.FAILED
        row.build_error = result.error
    elif created:
        row.status = ImageBuildStatus.PENDING
        row.build_error = None
    await session.flush()
    return row.spec_id


def format_selection(spec: BuildSpec) -> str:
    """One line per selected server, for a CLI or a review page."""
    lines = []
    for mcp in spec.mcps:
        if mcp.source.kind is McpSourceKind.CATALOG:
            pin = f"{mcp.source.path} {mcp.source.content_digest}"
        else:
            subdir = f"/{mcp.source.subdir}" if mcp.source.subdir else ""
            pin = f"{mcp.source.repo}{subdir}@{mcp.source.commit}"
        lines.append(f"  {mcp.name:<16} {mcp.version:<10} {pin}")
    return "\n".join(lines)


def shell_reproduction(spec: BuildSpec) -> str:
    """The command that reproduces this image, for a review note."""
    return f"docker image inspect {shlex.quote(spec.tag)}"
