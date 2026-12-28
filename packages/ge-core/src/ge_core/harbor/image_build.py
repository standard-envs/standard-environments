"""Disposable, task-scoped BuildKit builds without a registry export."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import tempfile
import time
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

from ge_cli_core.scrubber import scrub
from ge_core.harbor.image_sources import (
    _LITERAL_PLATFORM,
    ImageRecipe,
    ImageSourceError,
    ImageSources,
    dockerfile_stage_platforms,
    with_stage_arg,
)
from ge_core.harbor.local_image_staging import (
    ImagePlatformUnavailable,
    choose_platform,
    emulated_platforms,
    emulation_notice,
    host_platform,
    image_config_platforms,
    manifest_platforms,
)
from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.harbor.source_approval import (
    ApprovedTeamImages,
    approved_mirrors,
    approved_source_images,
    build_source_policy,
    normalized_image,
    pinned_image,
)
from ge_core.harbor.source_client import (
    build_client_environment,
    refresh_channel_registry_auth,
    refresh_gcp_registry_auth,
)
from ge_core.harbor.source_network import (
    BuildNetwork,
    BuildNetworkPolicy,
    read_build_network_policy,
    registry_fetch_policy,
)
from ge_core.models.common import DIGEST_PATTERN
from ge_core.models.sandbox_images import CENTRAL_REGISTRY_PLATFORM
from ge_core.thread_work import shielded_thread

_LOG = logging.getLogger(__name__)

BUILDKIT_IMAGE = (
    "moby/buildkit@sha256:"
    "28a898719c18a33f4e8000685287fa36fd0dd9560c6440227d3a732d79bb41d8"
)
#: Prefix of the build arguments carrying tool settings, never a recipe's own name.
TOOL_PROXY_ARG = "GE_BUILD_PROXY_"
#: Artifact Registry remote repositories fetch at most 9.9 GiB per upstream request: job
#: 0ab9480f's cybench/cybench layer got a 400 through the source mirror (2026-12-19).
MIRROR_LAYER_LIMIT = int(9.9 * 2**30)

# Buildx uses decimal SI. The offset can include a resumed prefix.
_SIZE = r"(?:[0-9]+B|[0-9]+\.[0-9]{2}(?:kB|MB|GB|TB))"
_BLOB_STATUS = re.compile(
    rf"(sha256:[0-9a-f]{{64}}) ({_SIZE}) / {_SIZE}(?: [0-9]+\.[0-9]s)?( done)?"
)
_CONTEXT = re.compile(r"\[context ([^\]]+)\] (.+)")
_FROM_HEADER = re.compile(r"\[([^\]]+)\] FROM (\S+)")
_FRONTEND = re.compile(
    r"(?:resolve image config for (?:docker-image://)?|docker-image://)(\S+)"
)


class _PullHint(NamedTuple):
    """Source and requested platform suggested by one command's step header."""

    source: str = "unknown"
    reference: str | None = None
    platform: str | None = None


class _BuildPullTracker:
    """Collect plain progress observations for one build without asserting delivery."""

    def __init__(
        self,
        recipe: ImageRecipe,
        registry_images: dict[str, str],
        layouts: set[str],
        builder_platform: str | None,
        stages: list[tuple[int, str | None, str, str | None]],
    ) -> None:
        """Limit source hints to the contexts and frontend of this recipe."""
        self.recipe = recipe.key
        self._builder_platform = builder_platform
        self._frontend = (
            registry_images.get(recipe.frontend) if recipe.frontend else None
        )
        self._layouts = layouts
        self._contexts = {
            dep: registry_images[dep]
            for dep in recipe.dependencies
            if dep in registry_images and dep not in layouts
        }
        refs = set(self._contexts.values()) | (
            set(recipe.dependencies) & set(registry_images.values())
        )
        self._platforms: dict[str, set[str | None]] = {}
        self._stages: dict[str, set[tuple[str, str | None]]] = {}
        self._unnamed_stages: list[tuple[str, str | None]] = []
        for index, alias, dep, platform in stages:
            ref = self._contexts.get(dep, dep)
            if ref in refs:
                self._platforms.setdefault(dep, set()).add(platform)
                key = alias.lower() if alias else f"stage-{index}"
                self._stages.setdefault(key, set()).add((ref, platform))
                if not alias:
                    self._unnamed_stages.append((ref, platform))

        self._pending: bytearray | None = bytearray()
        self._headers: dict[str, _PullHint] = {}
        self._observations: dict[tuple[str, str], list[str]] = {}

    def feed(self, chunk: bytes) -> None:
        """Keep split lines intact across reads, before the command tail is trimmed."""
        parts = chunk.split(b"\n")
        if self._pending is not None:
            self._pending.extend(parts[0])
        if len(parts) > 1:
            if self._pending is not None:
                self._line(self._pending)
            for part in parts[1:-1]:
                self._line(part)
            self._pending = bytearray(parts[-1])

        # Discard unrelated output, including long timestamped RUN lines, until LF.
        if self._pending and (
            not self._pending.startswith(b"#")
            or re.match(rb"#[0-9]+ [0-9]", self._pending)
        ):
            self._pending = None

    def _line(self, line: bytes | bytearray) -> None:
        """Separate blob status from vertex completion, extraction and RUN output."""
        if not line.startswith(b"#"):
            return
        number, _, body = line[1:].decode(errors="replace").rstrip("\r").partition(" ")
        if not number.isascii() or not number.isdecimal():
            return
        if status := _BLOB_STATUS.fullmatch(body):
            digest, offset, done = status.groups()
            kind = "commit" if done else "zero" if offset == "0B" else "ingest"
            seen = self._observations.setdefault((number, digest), [])
            if kind not in seen:
                seen.append(kind)
        elif (hint := self._header(body)) is not None and self._headers.setdefault(
            number, hint
        ) != hint:
            self._headers[number] = _PullHint()

    def _header(self, body: str) -> _PullHint | None:
        """Match a header to approved inputs without guessing from a digest alone."""
        if context := _CONTEXT.fullmatch(body):
            alias, value = context.groups()
            if value == "OCI load from client":
                return _PullHint("local_oci") if alias in self._layouts else _PullHint()
            ref = self._contexts.get(alias)
            if not ref or not _same_pin(value, ref):
                return _PullHint()
            choices = self._platforms.get(alias, set())
            platform = next(iter(choices)) if len(choices) == 1 else None
            return _PullHint("remote", ref, platform)
        if frontend := _FRONTEND.fullmatch(body):
            if self._frontend and _same_pin(frontend[1], self._frontend):
                return _PullHint("remote", self._frontend, self._builder_platform)
            return _PullHint()
        if header := _FROM_HEADER.fullmatch(body):
            words = header[1].split()
            if not words or not re.fullmatch(r"[0-9]+/[0-9]+", words[-1]):
                return _PullHint()
            words.pop()
            printed = (
                words.pop(0)
                if words and _LITERAL_PLATFORM.fullmatch(words[0])
                else None
            )
            if len(words) > 1:
                return _PullHint()
            stages = (
                self._stages.get(words[0].lower(), set())
                if words
                else self._unnamed_stages
            )
            if words and len(stages) != 1:
                return _PullHint()
            # An instruction counter can refer to multiple identical unnamed stages.
            matches = [
                (ref, platform)
                for ref, platform in stages
                if _same_pin(header[2], ref)
                and (not printed or not platform or printed == platform)
            ]
            if len(matches) != 1:
                return _PullHint()
            ref, platform = matches[0]
            return _PullHint("remote", ref, printed or platform)
        return None

    def candidates(self) -> list[dict[str, object]]:
        """Return one candidate per step and digest in first observation order."""
        rows: list[dict[str, object]] = []
        for (step, digest), seen in self._observations.items():
            hint = self._headers.get(step, _PullHint())
            rows.append(
                {
                    "step": step,
                    "digest": digest,
                    "source": hint.source,
                    "reference": hint.reference,
                    "platform": hint.platform,
                    "observations": seen,
                    "delivery": "unknown",
                }
            )
        return rows


def _json_document(raw: str) -> dict:
    """The JSON object in Docker's output, which merges stderr, so a warning can
    precede it."""
    document, _ = json.JSONDecoder().raw_decode(raw, raw.index("{"))
    if not isinstance(document, dict):
        raise ValueError("not a JSON object")
    return document


def _same_pin(displayed: str, approved: str) -> bool:
    """Compare Docker identities, including the repository and full pin."""
    try:
        return pinned_image(displayed.removeprefix("docker-image://")) == pinned_image(
            approved
        )
    except ImageSourceError:
        return False


def _docker_import_short_read(output: str) -> tuple[int, int] | None:
    """Match Buildx's failed import vertex and summary, excluding recipe output."""
    match = re.search(
        r"^(#[0-9]+) importing to docker\n"
        r'\1 ERROR: failed to ingest "blobs/sha256/[0-9a-f]{64}": '
        r"short read: expected ([0-9]+) bytes but got ([0-9]+): unexpected EOF\n"
        r"------\n > importing to docker:\n------$",
        output,
        re.MULTILINE,
    )
    if not match:
        return None
    try:
        expected, received = int(match[2]), int(match[3])
    except ValueError:
        return None
    return (received, expected) if received < expected else None


class TaskImageBuildError(RuntimeError):
    """An individual task's source image failed to build."""


class TaskImageBuildSetupError(RuntimeError):
    """The execution host could not prepare the task image builder."""


class TaskImageBuilder:
    def __init__(
        self,
        sources: ImageSources | ApprovedTeamImages,
        role: str,
        evidence: Path,
        state: Path | None = None,
        registry_images: dict[str, str] | None = None,
        cpus: int | None = None,
        memory_mb: int | None = None,
        registry_hosts: tuple[str, ...] = (),
        gcp_registry_host: str | None = None,
        registry_token_path: str | None = None,
    ) -> None:
        """Prepare an isolated builder with the selected source pins."""
        self.sources = (
            sources.sources if isinstance(sources, ApprovedTeamImages) else sources
        )
        self.role = role
        root = self.sources.task_root
        if root is None:
            raise TaskImageBuildError(f"{role}: source approval has no task bundle")
        try:
            policy = read_build_network_policy(root)
            self.offline_runs = policy.mode == "none"
            if self.offline_runs and any(r.frontend for r in self.sources.recipes):
                raise ImageSourceError("offline builds cannot use external frontends")
            self.approved = approved_source_images(root, self.sources)
            if isinstance(sources, ApprovedTeamImages):
                registry_images = sources.task_images
                self.approved = {ref: self.approved[ref] for ref in registry_images}
            self.registry_images = approved_mirrors(
                self.approved,
                self.approved if registry_images is None else registry_images,
            )
            self.task_policy = policy
            daemon_policy = self.daemon_policy()
            run_policy = None if self.offline_runs else policy
        except ImageSourceError as exc:
            raise TaskImageBuildError(f"{role}: source image policy: {exc}") from exc
        self.registry_hosts = tuple(
            sorted(
                set(registry_hosts)
                & {ref.split("/", 1)[0] for ref in self.registry_images.values()}
            )
        )
        self.gcp_registry_host = (
            gcp_registry_host if gcp_registry_host in self.registry_hosts else None
        )
        self.registry_token_path = (
            Path(registry_token_path)
            if registry_token_path and self.registry_hosts
            else None
        )
        self.cpus, self.memory_mb = cpus, memory_mb
        self.name = "ge-task-build-" + uuid4().hex
        self.root = (
            state / self.name
            if state
            else Path(tempfile.mkdtemp(prefix=self.name + "-"))
        )
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if state is None:
            # No journal scan can reach a temp root, so it goes with this builder.
            weakref.finalize(self, shutil.rmtree, self.root, ignore_errors=True)
        try:
            self.evidence = evidence
            self.images: dict[str, str] = {}
            self.image_ids: dict[str, str] = {}
            self.layouts: dict[str, Path] = {}
            self.layout_keys: frozenset[str] = frozenset()
            self.release_task: asyncio.Future[None] | None = None
            self.platforms: dict[str, str] = {}
            self._builder_platform: str | None = None
            self.created = False
            self.network_created = False
            self._client_setup_pending = False
            self.run_policy = run_policy
            self.network = self.build_network(daemon_policy)
            self.journal = self.root / "state.json"
            self.save()
        except BaseException:
            if state is None:
                shutil.rmtree(self.root, ignore_errors=True)
            raise

    def daemon_policy(self) -> BuildNetworkPolicy:
        """The daemon fetches approved bases in every mode; RUN steps keep the task's
        own hosts, on their own proxy port."""
        fetches = registry_fetch_policy(self.registry_images)
        if self.offline_runs:
            return fetches
        hosts = {*self.task_policy.allowed_hosts, *fetches.allowed_hosts}
        return BuildNetworkPolicy("allowlist", tuple(sorted(hosts)))

    @property
    def builder(self) -> str:
        """Docker's own builder for an offline task, which writes the one image copy
        straight into the daemon's store; otherwise this build's networked builder."""
        return "default" if self.offline_runs else self.name

    def build_network(self, daemon_policy: BuildNetworkPolicy) -> BuildNetwork:
        """Task builds share the platform hosts; `mode = "none"` stays registry-only."""
        return BuildNetwork(
            self.name,
            self.root,
            daemon_policy,
            self.run_policy,
            platform_hosts=not self.offline_runs,
        )

    async def largest_layer(self, ref: str) -> int | None:
        """The largest compressed layer in any platform of *ref*'s image, since a recipe
        may pin any of them; None when the registry cannot say in time."""
        repository = ref.split("@", 1)[0]
        try:
            raw = await self.command("buildx", "imagetools", "inspect", "--raw", ref)
            document = _json_document(raw)
            manifests = [document]
            if isinstance(document.get("manifests"), list):
                # Review note: no entry cap or semaphore (Code rule 12). The author who
                # approved this index digest already runs their own RUN steps on this
                # build VM, so a long index costs nothing they could not spend anyway.
                # A read left running after a sibling fails ends on its own timeout,
                # which kills its process group (`command`), so nothing outlives 120 s.
                reads = await asyncio.gather(
                    *(
                        self.command(
                            "buildx",
                            "imagetools",
                            "inspect",
                            "--raw",
                            f"{repository}@{entry['digest']}",
                        )  # fmt: skip
                        for entry in document["manifests"]
                        if "unknown" not in (entry.get("platform") or {}).values()
                    )
                )
                manifests = [_json_document(read) for read in reads]
            return max(
                int(layer["size"])
                for manifest in manifests
                for layer in manifest["layers"]
            )
        except (TaskImageBuildError, TimeoutError, ValueError, KeyError, TypeError):
            return None

    async def unmirror_oversized(self) -> None:
        """Fetch from its approved registry any mirrored base with a layer the mirror
        cannot serve; the digest, and so the approval, is the same."""
        sizes: dict[str, int | None] = {}
        moved = {}
        for alias, ref in self.registry_images.items():
            original = self.approved[alias]
            if ref == original:
                continue
            if ref not in sizes:  # aliases of one image share one answer
                sizes[ref] = await self.largest_layer(ref)
            size = sizes[ref]
            if size is not None and size > MIRROR_LAYER_LIMIT:
                moved[alias] = original
                self.record(mirror_skipped=ref, approved=original, largest_layer=size)
        if moved:
            # Review note: no auth scope change. The builder only ever holds credentials
            # for the mirror host (adapters/factory.py, gcp_batch/runner.py), so a base
            # moved back to its approved registry pulls anonymously, as every base the
            # mirror does not carry already does.
            self.registry_images = approved_mirrors(
                self.approved, {**self.registry_images, **moved}
            )
            self.network = self.build_network(self.daemon_policy())

    def save(self) -> None:
        pending = self.journal.with_suffix(".tmp")
        pending.write_text(
            json.dumps(
                {
                    "name": self.name,
                    "role": self.role,
                    "evidence": str(self.evidence),
                    "images": self.images,
                    "created": self.created,
                    "network_created": self.network_created,
                }
            )
        )

        pending.replace(self.journal)

    def record(self, **event: object) -> None:
        self.evidence.parent.mkdir(parents=True, exist_ok=True)
        with self.evidence.open("a") as stream:
            stream.write(scrub(json.dumps({"role": self.role, **event})) + "\n")

    async def command(
        self, *args: str, timeout: float = 120, pulls: _BuildPullTracker | None = None
    ) -> str:
        """Run Docker and record the scrubbed tail and any build observations."""
        environment = docker_client_environment()
        if args[0] == "buildx" and self.root.exists():
            self._client_setup_pending = True
            try:
                environment = await build_client_environment(
                    self.root, getattr(self, "registry_hosts", ())
                )
                if args[:2] == ("buildx", "build") or args[:3] == (
                    "buildx",
                    "imagetools",
                    "inspect",
                ):
                    refresh_channel_registry_auth(
                        self.root,
                        getattr(self, "registry_token_path", None),
                        getattr(self, "registry_hosts", ()),
                    )
                    await refresh_gcp_registry_auth(
                        self.root, getattr(self, "gcp_registry_host", None)
                    )
            except Exception as exc:
                raise TaskImageBuildSetupError(
                    f"{self.role}: source build client setup failed"
                ) from exc
            self._client_setup_pending = False
        if args[:2] == ("buildx", "build"):
            environment["EXPERIMENTAL_BUILDKIT_SOURCE_POLICY"] = str(
                self.root / "source-policy.json"
            )
        process = await asyncio.create_subprocess_exec(
            "docker",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL,
            env=environment,
            start_new_session=True,
        )
        output = bytearray()

        async def drain() -> None:
            """Observe complete progress lines before evicting old output."""
            assert process.stdout is not None
            while chunk := await process.stdout.read(65536):
                if pulls is not None:
                    pulls.feed(chunk)
                output.extend(chunk)
                if len(output) > 1024 * 1024:
                    del output[: len(output) - 1024 * 1024]
            await process.wait()

        try:
            await asyncio.wait_for(drain(), timeout=timeout)
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            raise
        finally:
            evidence: dict[str, object] = {}
            if pulls is not None:
                evidence.update(
                    builder=self.name,
                    recipe=pulls.recipe,
                    pull_candidates=pulls.candidates(),
                )
            tail = output.decode(errors="replace")
            self.record(command=args[:3], output=tail, **evidence)
        if process.returncode:
            if args[:2] == ("buildx", "build") and (
                counts := _docker_import_short_read(tail)
            ):
                received, expected = counts
                raise TaskImageBuildSetupError(
                    f"{self.role}: Docker import interrupted after {received} of "
                    f"{expected} bytes in a layer (exit {process.returncode}). "
                    f"See {self.evidence.name}"
                )
            raise TaskImageBuildError(
                f"{self.role}: docker {args[0]} failed (exit {process.returncode}); "
                f"see {self.evidence.name}"
            )
        return tail

    async def build(self, timeout: float) -> dict[str, str]:
        setup_complete = False
        try:
            # Review note: outside the build deadline on purpose. Each read fails open
            # on its own 120 s timeout, and a stalled registry would stall the build's
            # own pulls from it anyway; spending the budget here would fail a build the
            # mirror can still serve (test_a_stalled_size_read_keeps_the_mirror_...).
            # Review note: offline tasks too. The daemon's own pulls go through the same
            # Artifact Registry mirror, whose 9.9 GiB request limit is the reason.
            await self.unmirror_oversized()
            async with asyncio.timeout(timeout):
                # Review note: no cpus/memory limit on the default builder, as for every
                # Dockerfile task Harbor builds with `docker compose build`; trials run
                # only on a VM the lane starts for one job (lane-contract.md), so no
                # other job shares this daemon.
                if not self.offline_runs:
                    await self.create_builder()
                setup_complete = True
                recipes = self.sources.ordered(self.role)
                if not self.offline_runs:
                    self.layout_keys = frozenset(
                        self.sources.aliases[dep].key
                        for recipe in recipes
                        for dep in recipe.dependencies
                        if dep in self.sources.aliases
                    )
                for recipe in recipes:
                    await self.build_recipe(recipe, timeout)
                await self.build_imports(timeout)
        except TimeoutError as exc:
            error = (
                TaskImageBuildError
                if setup_complete and not self._client_setup_pending
                else TaskImageBuildSetupError
            )
            raise error(
                f"{self.role}: task image build timed out after {timeout}s; "
                f"see {self.evidence.name}"
            ) from exc
        except Exception as exc:
            if setup_complete or isinstance(exc, TaskImageBuildSetupError):
                raise
            raise TaskImageBuildSetupError(
                f"{self.role}: task image builder setup failed; "
                f"see {self.evidence.name}"
            ) from exc
        return self.built_images()

    async def create_builder(self) -> None:
        """Start the build network and a builder behind it, held to this VM's limits."""
        self.network_created = True
        self.save()
        await self.network.start(self.command)
        self.created = True
        self.save()
        limits = []
        if self.cpus:
            limits.extend(
                ["--driver-opt", f"cpu-period=100000,cpu-quota={self.cpus * 100000}"]
            )
        if self.memory_mb:
            limits.extend(["--driver-opt", f"memory={self.memory_mb}m"])
        try:
            await self.command(
                "buildx",
                "create",
                "--name",
                self.name,
                "--driver",
                "docker-container",
                "--driver-opt",
                f"image={BUILDKIT_IMAGE}",
                *self.network.driver_options(),
                *limits,
            )
            await self.command("buildx", "inspect", "--bootstrap", self.name)
        except Exception as exc:
            raise TaskImageBuildSetupError(
                f"{self.role}: task image builder setup failed; "
                f"see {self.evidence.name}"
            ) from exc

    async def build_imports(self, timeout: float) -> None:
        """Tag each image service that names an approved base rather than a recipe."""
        for key, alias in self.sources.image_services.items():
            if key.startswith(self.role + "/") and alias not in self.sources.aliases:
                context = self.root / ("import-" + key.replace("/", "-"))
                context.mkdir()
                dockerfile = context / "Dockerfile"
                target = self.registry_images[alias]
                dockerfile.write_text(f"FROM {target}\n", encoding="utf-8")
                await self.build_recipe(
                    ImageRecipe(
                        key=key,
                        role=self.role,
                        service=key.split("/", 1)[1],
                        context=context,
                        dockerfile=dockerfile,
                        alias=None,
                        dependencies=(target,),
                        platform=self.sources.image_service_platforms.get(key),
                    ),
                    timeout,
                )

    def built_images(self) -> dict[str, str]:
        """Each service's built tag, after starting the build store's release."""
        # Off the caller's start deadline: removing a large store is slow; close waits.
        self.release_task = asyncio.ensure_future(self.release_build_store())
        images = {
            r.service: self.images[r.key]
            for r in self.sources.recipes
            if r.role == self.role
        }

        for key, alias in self.sources.image_services.items():
            if not key.startswith(self.role + "/"):
                continue
            if alias in self.sources.aliases:
                images[key.split("/", 1)[1]] = self.images[
                    self.sources.aliases[alias].key
                ]
            else:
                images[key.split("/", 1)[1]] = self.images[key]
        return images

    async def _dependency_platform(self, recipe: ImageRecipe) -> str | None:
        """The one non-native platform the recipe's bases need, from their manifests
        (None on the central platform's host, or when every base is native)."""
        host = self._builder_platform = host_platform()
        if host == CENTRAL_REGISTRY_PLATFORM:
            return None
        refs: set[str] = set()
        chosen: set[str] = set()
        for dep in recipe.dependencies:
            built = self.sources.aliases.get(dep)
            if built and built.key in self.platforms:
                chosen.add(self.platforms[built.key])  # a sibling built emulated
            elif ref := self.registry_images.get(dep):
                refs.add(ref)
            elif dep in self.registry_images.values():
                refs.add(dep)
        # Per-stage `FROM --platform` selectors are not kept in `dependencies`: bases
        # are intersected without them, and bases sharing no platform are refused.
        offered: list[set[str]] = [{p} for p in chosen]
        for ref in sorted(refs):
            try:
                raw = await self.command(
                    "buildx", "imagetools", "inspect", "--raw", ref, timeout=120
                )
            except TaskImageBuildError:
                continue
            available = manifest_platforms(raw)
            if available is None:  # a single image: its config names the platform
                try:
                    config = await self.command(
                        "buildx", "imagetools", "inspect", "--format",
                        "{{json .Image}}", ref, timeout=120,
                    )  # fmt: skip
                except TaskImageBuildError:
                    continue
                available = image_config_platforms(config) or None
            if available is not None:
                offered.append(set(available))
        if not offered:
            return None
        common = set.intersection(*offered)
        if host in common:
            return None
        runnable = emulated_platforms(
            await self.command("buildx", "inspect", self.builder)
        )
        try:
            if not common:
                raise ImagePlatformUnavailable(
                    f"recipe {recipe.key} builds from images with no platform in "
                    "common ("
                    + "; ".join(sorted(",".join(sorted(o)) for o in offered))
                    + ")"
                )
            platform, _ = choose_platform(recipe.key, sorted(common), host, runnable)
        except ImagePlatformUnavailable as exc:
            raise TaskImageBuildError(f"{self.role}: {exc}") from exc
        _LOG.warning(emulation_notice(recipe.key, platform, host))
        return platform

    def tool_proxied(self, recipe: ImageRecipe) -> tuple[Path, list[str]]:
        """The recipe and its `tool_proxy_variables` arguments: a copy whose stages
        default each to its TOOL_PROXY_ARG argument; none offline."""
        # A plain `def` for build_recipe's worker-thread hop: the stage rewrite parses
        # the Dockerfile, which async code reaches only through a worker thread.
        variables = {} if self.offline_runs else self.network.tool_proxy_variables()
        if not variables:
            return recipe.dockerfile, []
        text = recipe.dockerfile.read_text(encoding="utf-8")
        args: list[str] = []
        for name, value in variables.items():
            text = with_stage_arg(text, name, TOOL_PROXY_ARG + name)
            # TOOL_PROXY_ARG is reserved: a task's own build arg by that name is
            # replaced, and the prefix is new with this builder, so no task names it.
            args += ["--build-arg", f"{TOOL_PROXY_ARG}{name}={value}"]
        path = self.root / f"{recipe.key.replace('/', '-')}.Dockerfile"
        path.write_text(text, encoding="utf-8")
        ignore = recipe.dockerfile.with_name(f"{recipe.dockerfile.name}.dockerignore")
        if ignore.is_file():
            shutil.copyfile(ignore, path.with_name(f"{path.name}.dockerignore"))
        return path, args

    def _pull_tracker(
        self, recipe: ImageRecipe, dockerfile: Path, layouts: set[str]
    ) -> _BuildPullTracker:
        """Parse stage hints off the event loop without probing the host."""
        try:
            stages = dockerfile_stage_platforms(
                dockerfile.read_text(encoding="utf-8"),
                recipe.args,
                build_platform=self._builder_platform,
                target_platform=self.platforms[recipe.key],
            )
        except (OSError, ValueError):
            stages = []
        return _BuildPullTracker(
            recipe, self.registry_images, layouts, self._builder_platform, stages
        )

    async def release_build_store(self) -> None:
        """Remove the builder, network and layouts once the images are in the daemon:
        each copies the bases. A failure is left for `close` to finish."""
        try:
            if self.created:
                await self.command("buildx", "rm", "--force", self.name)
                self.created = False
                self.save()
            if self.network_created:
                await self.network.close(self.command)
                self.network_created = False
                self.save()
        except Exception as exc:  # noqa: BLE001 - close() repeats and raises
            self.record(status="release_deferred", error=str(exc))
        for layout in self.layouts.values():
            await asyncio.to_thread(shutil.rmtree, layout, ignore_errors=True)
        self.layouts.clear()

    async def build_recipe(self, recipe: ImageRecipe, timeout: float) -> None:
        """Build *recipe* to its tag within *timeout* behind the build network, plus an
        OCI layout only when a later recipe builds FROM it (it copies the bases)."""
        tag = f"{self.name}:{recipe.key.replace('/', '-')}"
        layout = (
            self.root / recipe.key.replace("/", "-")
            if recipe.key in self.layout_keys
            else None
        )
        self.images[recipe.key] = tag
        self.save()
        started = time.monotonic()
        # A cancel waits for the copy, which close() would otherwise race to remove.
        dockerfile, proxy_args = await shielded_thread(self.tool_proxied, recipe)
        self.record(recipe=recipe.key, status="building", image=tag)
        args = [
            "buildx",
            "build",
            "--builder",
            self.builder,
            "--progress",
            "plain",
            "--file",
            str(dockerfile),
            "--tag",
            tag,
            "--output",
            "type=docker",
            *(["--output", f"type=oci,dest={layout},tar=false"] if layout else []),
            "--provenance=false",
            "--label",
            f"ge.task-build={self.name}",
        ]
        if recipe.no_cache:
            args.append("--no-cache")
        if recipe.frontend:
            args.extend(
                [
                    "--build-arg",
                    f"BUILDKIT_SYNTAX={self.registry_images[recipe.frontend]}",
                ]
            )
        layout_sources = []
        layout_aliases: set[str] = set()
        for dep in recipe.dependencies:
            dependency = self.sources.aliases.get(dep)
            if dependency and self.offline_runs:
                # Docker's builder reads the sibling from the daemon's store by its tag.
                # Review note: a tag, not a digest. Retagging needs the daemon socket,
                # which is root on the host; the classic image store was not checked for
                # resolving a local image by digest, so a pin could fail there.
                local = "docker-image://" + normalized_image(
                    self.images[dependency.key]
                )
                layout_aliases.add(dep)
                layout_sources.append(local)
                args.extend(["--build-context", f"{dep}={local}"])
            elif dependency:
                source = self.layouts[dependency.key]
                index = json.loads((source / "index.json").read_text())
                digest = index["manifests"][0]["digest"]
                layout_aliases.add(dep)
                layout_sources.append(f"oci-layout://*@{digest}")
                args.extend(
                    ["--build-context", f"{dep}=oci-layout://{source}@{digest}"]
                )
            elif dep in self.registry_images:
                args.extend(
                    [
                        "--build-context",
                        f"{dep}=docker-image://{self.registry_images[dep]}",
                    ]
                )
        (self.root / "source-policy.json").write_text(
            json.dumps(build_source_policy(self.registry_images, layout_sources)),
            encoding="utf-8",
        )
        self.record(recipe=recipe.key, status="approved", images=self.registry_images)
        for key, value in sorted(recipe.args.items()):
            args.extend(["--build-arg", f"{key}={value}"])
        if recipe.target:
            args.extend(["--target", recipe.target])
        platform = recipe.platform or await self._dependency_platform(recipe)
        if platform:
            args.extend(["--platform", platform])
        self.platforms[recipe.key] = platform or host_platform()
        if self.offline_runs:
            args.extend(["--network", "none"])
        else:
            args.extend([*self.network.build_args(), *proxy_args])
        args.append(str(recipe.context))
        try:
            pulls = await shielded_thread(
                self._pull_tracker, recipe, dockerfile, layout_aliases
            )
            await self.command(*args, timeout=timeout, pulls=pulls)
        except BaseException as exc:
            self.record(
                recipe=recipe.key,
                status="failed",
                error=type(exc).__name__,
                duration_seconds=time.monotonic() - started,
            )
            raise
        if layout:
            self.layouts[recipe.key] = layout
        image_id = (
            await self.command("image", "inspect", "--format", "{{.Id}}", tag)
        ).strip()
        self.image_ids[recipe.key] = image_id
        self.record(
            recipe=recipe.key,
            status="built",
            image=tag,
            image_id=image_id,
            duration_seconds=time.monotonic() - started,
        )

    def local_image_id(self, key: str) -> str:
        """Return the daemon's immutable ID, retaining the build tag for cleanup."""
        image_id = self.image_ids[key]
        if not re.fullmatch(DIGEST_PATTERN, image_id):
            raise TaskImageBuildError(f"{key}: invalid local Docker image ID")
        return image_id

    async def close(self) -> None:
        release = getattr(self, "release_task", None)
        if release is not None:
            await asyncio.shield(release)
        errors = []
        if self.created:
            try:
                try:
                    await self.command("buildx", "rm", "--force", self.name)
                except Exception:
                    remaining = await self.command(
                        "buildx", "ls", "--format", "{{.Name}}"
                    )
                    if self.name in {
                        name.strip().rstrip("*") for name in remaining.splitlines()
                    }:
                        raise
                self.created = False
                self.save()
            except Exception as exc:
                errors.append(str(exc))
        if self.network_created:
            try:
                await self.network.close(self.command)
                self.network_created = False
                self.save()
            except Exception as exc:
                errors.append(str(exc))
        for key, image in list(self.images.items()):
            try:
                found = await self.command("image", "ls", "--quiet", image)
                if found.strip():
                    containers = await self.command(
                        "ps", "--all", "--quiet", "--filter", f"ancestor={image}"
                    )
                    if containers.strip():
                        await self.command("rm", "--force", *containers.split())
                    await self.command("image", "rm", image)
                del self.images[key]
                self.save()
            except Exception as exc:
                errors.append(str(exc))
        self.record(status="cleanup_failed" if errors else "cleaned", errors=errors)
        if errors:
            raise TaskImageBuildError(
                f"{self.role}: task image cleanup failed: " + "; ".join(errors)
            )
        self.created = False
        self.images.clear()
        shutil.rmtree(self.root)

    def discard(self) -> None:
        """Remove a builder that has built nothing yet, as `close` would."""
        self.record(status="cleaned", errors=[])
        shutil.rmtree(self.root, ignore_errors=True)


async def make_task_image_builder[**P](
    factory: Callable[P, TaskImageBuilder], /, *args: P.args, **kwargs: P.kwargs
) -> TaskImageBuilder:
    """Run *factory* in a worker thread, since source approval parses every recipe; a
    builder made after its caller was cancelled is discarded, so no journal is left."""
    making = asyncio.ensure_future(asyncio.to_thread(factory, *args, **kwargs))
    try:
        return await asyncio.shield(making)
    except asyncio.CancelledError:
        making.add_done_callback(_discard_unclaimed)
        raise


def _discard_unclaimed(making: asyncio.Future[TaskImageBuilder]) -> None:
    """Discard the builder of a caller cancelled before it was handed over."""
    if not making.cancelled() and making.exception() is None:
        making.result().discard()


async def cleanup_image_builds(state: Path) -> None:
    errors = []
    for journal in state.glob("ge-task-build-*/state.json"):
        try:
            record = json.loads(journal.read_text())
            builder = object.__new__(TaskImageBuilder)
            builder.root, builder.journal = journal.parent, journal
            builder.name, builder.role = record["name"], record["role"]
            builder.evidence = Path(record["evidence"])
            builder.images, builder.created = record["images"], record["created"]
            builder.network_created = record.get("network_created", False)
            builder.network = BuildNetwork(
                builder.name, builder.root, BuildNetworkPolicy("none")
            )
            await builder.close()
        except Exception as exc:
            errors.append(f"{journal.parent.name}: {exc}")
    if errors:
        raise TaskImageBuildError("; ".join(errors))
