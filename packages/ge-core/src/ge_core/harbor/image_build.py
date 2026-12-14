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
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from uuid import uuid4

from ge_cli_core.scrubber import scrub
from ge_core.harbor.image_sources import (
    ImageRecipe,
    ImageSourceError,
    ImageSources,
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
    approved_mirrors,
    approved_source_images,
    build_source_policy,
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
from ge_core.models.sandbox_images import CENTRAL_REGISTRY_PLATFORM
from ge_core.thread_work import shielded_thread

_LOG = logging.getLogger(__name__)

BUILDKIT_IMAGE = (
    "moby/buildkit@sha256:"
    "28a898719c18a33f4e8000685287fa36fd0dd9560c6440227d3a732d79bb41d8"
)
#: Prefix of the build arguments carrying tool settings, never a recipe's own name.
TOOL_PROXY_ARG = "GE_BUILD_PROXY_"
_BUILDKIT_STEP_RE = re.compile(r"^#(\d+)\s+(.*)$")
_BUILDKIT_FETCH_HEADER_RE = re.compile(
    r"^(?:"
    r"\[[^\]]+\]\s+FROM\s+(?:docker-image://)?(\S+)"
    r"|\[context\s+([^\]]+)\]\s+docker-image://(\S+)"
    r"|resolve image config for\s+docker-image://(\S+)"
    r"|docker-image://(\S+)"
    r")"
)
_BUILDKIT_HEADER_PLATFORM_RE = re.compile(
    r"^\[([a-z][a-z0-9._-]*/[a-z0-9._-]+(?:/[a-z0-9._-]+)?)(?:\s|\])",
    re.I,
)
_BUILDKIT_HEADER_BRACKET_RE = re.compile(r"^\[([^\]]+)\]\s+FROM\s+")
_BUILDKIT_STEP_FRAC_RE = re.compile(r"^\d+/\d+$")
_BUILDKIT_BLOB_PROGRESS_RE = re.compile(
    r"^(sha256:[0-9a-f]{64})\s+([0-9]+(?:\.[0-9]+)?)\s*"
    r"(B|kB|KB|KiB|MB|MiB|GB|GiB|TB|TiB)\s*/"
)
_SIZE_UNIT_BYTES: dict[str, int] = {
    "B": 1,
    "kB": 1_000,
    "KB": 1_000,
    "KiB": 1024,
    "MB": 1_000_000,
    "MiB": 1024**2,
    "GB": 1_000_000_000,
    "GiB": 1024**3,
    "TB": 1_000_000_000_000,
    "TiB": 1024**4,
}


def _build_platform_from_args(
    args: tuple[str, ...], *, default: str | None = None
) -> str:
    """Extract `--platform` from `buildx build` *args*, defaulting to *default* or
    `host_platform()`."""
    for idx, arg in enumerate(args):
        if arg.startswith("--platform=") and (val := arg.split("=", 1)[1].strip()):
            return val
        if arg == "--platform" and idx + 1 < len(args) and args[idx + 1].strip():
            return args[idx + 1].strip()
    return default or host_platform()


def _strip_ref_tag(ref: str) -> str:
    """Drop an optional `:tag` before `@sha256:` for full-ref equality matching."""
    if "@sha256:" not in ref:
        return ref
    head, digest = ref.split("@", 1)
    host_repo, colon, tag = head.rpartition(":")
    if colon and "/" not in tag:
        head = host_repo
    return f"{head}@{digest}"


def _parse_buildkit_fetch_header(
    body: str,
) -> tuple[str | None, str | None, bool] | None:
    """Extract `(parsed_ref, parsed_context, is_frontend)` from a fetch step header."""
    match = _BUILDKIT_FETCH_HEADER_RE.match(body)
    if not match:
        return None
    if match.group(1):
        return match.group(1), None, False
    if match.group(2) is not None and match.group(3):
        return match.group(3), match.group(2).strip(), False
    if match.group(4):
        return match.group(4), None, True
    if match.group(5):
        return match.group(5), None, True
    return None


def _dockerfile_stage_platforms(
    dockerfile: Path,
    registry_images: Mapping[str, str],
    *,
    build_args: Mapping[str, str] | None = None,
    build_platform: str | None = None,
    target_platform: str | None = None,
) -> dict[tuple[str, str], str | None]:
    """Map `(stage_key, ref) -> platform_or_None` for every `FROM` in *dockerfile*.

    Reuses `image_sources.dockerfile_stage_platforms` for full global `ARG`,
    BuildKit automatic platform ARG, and recipe *build_args* resolution. Explicit
    `AS <name>` aliases always take precedence over generated `stage-<idx>` keys
    regardless of stage order.
    """
    from ge_core.harbor.image_sources import dockerfile_stage_platforms

    resolved_build = build_platform or host_platform()
    resolved_target = target_platform or resolved_build
    generated: dict[tuple[str, str], str | None] = {}
    explicit: dict[tuple[str, str], str | None] = {}
    with contextlib.suppress(OSError, UnicodeDecodeError, ImageSourceError):
        text = dockerfile.read_text(encoding="utf-8")
        for stage_idx, stage_alias, dep, platform in dockerfile_stage_platforms(
            text,
            build_args,
            build_platform=resolved_build,
            target_platform=resolved_target,
        ):
            ref = registry_images.get(dep) or (
                dep if dep in registry_images.values() else None
            )
            if ref:
                generated[(f"stage-{stage_idx}", ref)] = platform
                if stage_alias:
                    explicit[(stage_alias, ref)] = platform
    return {**generated, **explicit}


def _dockerfile_ref_platforms(
    dockerfile: Path,
    registry_images: Mapping[str, str],
    *,
    build_args: Mapping[str, str] | None = None,
    build_platform: str | None = None,
    target_platform: str | None = None,
) -> dict[str, list[str]]:
    """Extract all per-ref `FROM --platform=<p>` overrides declared in *dockerfile*."""
    found: dict[str, set[str]] = {}
    for (_stage, ref), platform in _dockerfile_stage_platforms(
        dockerfile,
        registry_images,
        build_args=build_args,
        build_platform=build_platform,
        target_platform=target_platform,
    ).items():
        if platform:
            found.setdefault(ref, set()).add(platform)
    return {ref: sorted(plats) for ref, plats in found.items()}


class _BuildPullTracker:
    """Scan BuildKit `--progress plain` output incrementally before tail truncation."""

    def __init__(
        self,
        registry_images: Mapping[str, str],
        *,
        default_platform: str = "linux/amd64",
        builder_platform: str | None = None,
        frontend_refs: Sequence[str] | set[str] | frozenset[str] | None = None,
        ref_platforms: Mapping[str, Sequence[str] | str] | None = None,
        stage_platforms: Mapping[tuple[str, str], str | None] | None = None,
    ) -> None:
        self._default_platform = default_platform
        self._builder_platform = (builder_platform or host_platform()).strip().lower()
        self._frontend_refs: frozenset[str] | None = (
            frozenset(frontend_refs) if frontend_refs is not None else None
        )
        self._declared_platforms: dict[str, list[str]] = {}
        for ref, value in (ref_platforms or {}).items():
            if isinstance(value, str):
                if value.strip():
                    self._declared_platforms[ref] = [value.strip().lower()]
            else:
                plats = sorted({p.strip().lower() for p in value if p.strip()})
                if plats:
                    self._declared_platforms[ref] = plats
        self._stage_platforms: dict[tuple[str, str], str | None] = {
            (stage.strip().lower(), ref): (
                plat.strip().lower() if isinstance(plat, str) and plat.strip() else None
            )
            for (stage, ref), plat in (stage_platforms or {}).items()
            if stage.strip() and ref
        }
        self._ref_by_exact: dict[str, str] = {}
        self._ref_by_alias: dict[str, str] = {}
        digest_refs: dict[str, set[str]] = {}
        for alias, ref in registry_images.items():
            if not ref:
                continue
            self._ref_by_exact[ref] = ref
            self._ref_by_exact.setdefault(_strip_ref_tag(ref), ref)
            if alias:
                self._ref_by_alias[alias] = ref
            if "@sha256:" in ref:
                digest_token = "@" + ref.split("@", 1)[1]
                digest_refs.setdefault(digest_token, set()).add(ref)
        # Use digest-only matching only when that digest uniquely identifies one target.
        self._ref_by_unique_digest: dict[str, str] = {
            digest_token: next(iter(refs))
            for digest_token, refs in digest_refs.items()
            if len(refs) == 1
        }
        self._has_targets = bool(self._ref_by_exact)
        self._pending = ""
        self._step_refs: dict[str, list[str]] = {}
        self._step_platform: dict[str, str] = {}
        self._step_stage: dict[str, str] = {}
        self._step_is_frontend: set[str] = set()
        self._step_done: set[str] = set()
        self._step_transferred: set[str] = set()
        self._step_transfer_order: list[str] = []
        self._step_cached: set[str] = set()
        self._step_blob_bytes: dict[str, dict[str, int]] = {}

    def feed(self, chunk: bytes) -> None:
        """Scan *chunk* line by line so 1 MiB tail eviction never drops pull lines."""
        if not self._has_targets or not chunk:
            return
        text = self._pending + chunk.decode(errors="replace")
        lines = text.splitlines(keepends=True)
        if lines and not lines[-1].endswith(("\n", "\r")):
            self._pending = lines.pop()
        else:
            self._pending = ""
        for line in lines:
            self._scan_line(line)

    def _flush_pending(self) -> None:
        """Scan any buffered trailing partial line once."""
        if self._pending:
            self._scan_line(self._pending)
            self._pending = ""

    def _step_platform_for(self, step_id: str, ref: str) -> str:
        """Return the single normalized platform pulled by *step_id* for *ref*."""
        if step_plat := self._step_platform.get(step_id):
            return step_plat
        if step_id in self._step_is_frontend and (
            self._frontend_refs is None or ref in self._frontend_refs
        ):
            return self._builder_platform
        if (stage := self._step_stage.get(step_id)) is not None:
            key = (stage, ref)
            if key in self._stage_platforms:
                return self._stage_platforms[key] or self._default_platform
        elif self._stage_platforms:
            stage_vals = {
                plat or self._default_platform
                for (_stage, stage_ref), plat in self._stage_platforms.items()
                if stage_ref == ref
            }
            if len(stage_vals) == 1:
                return next(iter(stage_vals))
            return self._default_platform
        declared = self._declared_platforms.get(ref)
        if declared and len(declared) == 1 and not self._stage_platforms:
            return declared[0]
        return self._default_platform

    def _completed_targets_ordered(self) -> list[tuple[str, str]]:
        """Return completed `(ref, platform)` pairs in first-observed transfer order."""
        ordered: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for step_id in self._step_transfer_order:
            if step_id not in self._step_done:
                continue
            for ref in self._step_refs.get(step_id, ()):
                target = (ref, self._step_platform_for(step_id, ref))
                if target not in seen:
                    seen.add(target)
                    ordered.append(target)
        return ordered

    def _completed_targets(self) -> set[tuple[str, str]]:
        """Return every `(ref, platform)` pair completed with observed transfer."""
        return set(self._completed_targets_ordered())

    def finish_pulled_targets(self) -> list[list[str]]:
        """Return completed `[ref, platform]` pairs in first-observed transfer order."""
        self._flush_pending()
        return [[ref, plat] for ref, plat in self._completed_targets_ordered()]

    def finish_pulled_blobs(self) -> dict[str, dict[str, list[str]]]:
        """Return `{ref: {platform: sorted_blob_digests}}` for completed steps."""
        self._flush_pending()
        by_target: dict[tuple[str, str], set[str]] = {}
        for step_id in self._step_transfer_order:
            if step_id not in self._step_done:
                continue
            blobs = self._step_blob_bytes.get(step_id)
            if not blobs:
                continue
            for ref in self._step_refs.get(step_id, ()):
                target = (ref, self._step_platform_for(step_id, ref))
                by_target.setdefault(target, set()).update(blobs.keys())
        out: dict[str, dict[str, list[str]]] = {}
        for ref, plat in sorted(by_target):
            out.setdefault(ref, {})[plat] = sorted(by_target[(ref, plat)])
        return out

    def _completed_blobs(self) -> set[str]:
        """Return every `sha256:` blob digest observed on completed pull steps."""
        digests: set[str] = set()
        for step_id in self._step_transfer_order:
            if step_id not in self._step_done:
                continue
            if blobs := self._step_blob_bytes.get(step_id):
                digests.update(blobs.keys())
        return digests

    def finish_partial_blobs_by_platform(self) -> dict[str, dict[str, dict[str, int]]]:
        """Return `{ref: {platform: {blob_digest: bytes}}}` for unfinished pulls,
        excluding any blob already transferred by a completed pull in this builder."""
        self._flush_pending()
        completed_targets = self._completed_targets()
        completed_blobs = self._completed_blobs()
        partial_by_target_blob: dict[tuple[str, str], dict[str, int]] = {}
        seen_partial_owner: dict[str, tuple[str, str]] = {}
        for step_id, blobs in self._step_blob_bytes.items():
            if step_id in self._step_done:
                continue
            refs = sorted(set(self._step_refs.get(step_id, ())))
            if not refs:
                continue
            ref = refs[0]
            step_plat = self._step_platform_for(step_id, ref)
            if any((r, step_plat) in completed_targets for r in refs):
                continue
            target = (ref, step_plat)
            for blob_digest, n_bytes in blobs.items():
                if blob_digest in completed_blobs:
                    continue
                owner = seen_partial_owner.setdefault(blob_digest, target)
                owner_blobs = partial_by_target_blob.setdefault(owner, {})
                owner_blobs[blob_digest] = max(owner_blobs.get(blob_digest, 0), n_bytes)
        by_ref: dict[str, dict[str, dict[str, int]]] = {}
        for ref, plat in sorted(partial_by_target_blob):
            filtered = {
                digest: n
                for digest, n in sorted(partial_by_target_blob[(ref, plat)].items())
                if n > 0
            }
            if filtered:
                by_ref.setdefault(ref, {})[plat] = filtered
        return by_ref

    def finish_partial_by_platform(self) -> dict[str, dict[str, int]]:
        """Return `{ref: {platform: bytes}}` for unfinished pulls."""
        by_blob = self.finish_partial_blobs_by_platform()
        by_ref: dict[str, dict[str, int]] = {}
        for ref, plats in sorted(by_blob.items()):
            for plat, blobs in sorted(plats.items()):
                total = sum(blobs.values())
                if total > 0:
                    by_ref.setdefault(ref, {})[plat] = total
        return by_ref

    def finish(self) -> tuple[list[str], dict[str, int]]:
        """Flush trailing line and return `(ordered_completed_refs, partial_bytes)`."""
        self._flush_pending()
        completed = list(
            dict.fromkeys(ref for ref, _ in self._completed_targets_ordered())
        )
        partial_by_plat = self.finish_partial_by_platform()
        partial_bytes = {
            ref: sum(plats.values()) for ref, plats in sorted(partial_by_plat.items())
        }
        return completed, partial_bytes

    def finish_platforms(self) -> dict[str, list[str]]:
        """Return `{ref: sorted_platforms}` for every completed pull step."""
        self._flush_pending()
        by_ref: dict[str, set[str]] = {}
        for ref, plat in self._completed_targets():
            by_ref.setdefault(ref, set()).add(plat)
        return {ref: sorted(plats) for ref, plats in sorted(by_ref.items())}

    def _record_step_ref(self, step_id: str, ref: str) -> None:
        refs = self._step_refs.setdefault(step_id, [])
        if ref not in refs:
            refs.append(ref)

    def _mark_transferred(self, step_id: str) -> None:
        if step_id not in self._step_transferred:
            self._step_transferred.add(step_id)
            self._step_transfer_order.append(step_id)

    def _scan_line(self, raw_line: str) -> None:
        match = _BUILDKIT_STEP_RE.match(raw_line.strip())
        if not match:
            return
        step_id, body = match.group(1), match.group(2)
        if "[internal] load metadata" in body:
            return
        header_match = _parse_buildkit_fetch_header(body)
        if header_match is not None:
            parsed_ref, parsed_context, is_frontend = header_match
            plat_match = _BUILDKIT_HEADER_PLATFORM_RE.match(body)
            if plat_match:
                self._step_platform[step_id] = plat_match.group(1).lower()
            elif is_frontend:
                self._step_is_frontend.add(step_id)
            elif bracket_match := _BUILDKIT_HEADER_BRACKET_RE.match(body):
                tokens = bracket_match.group(1).split()
                if len(tokens) == 1 and _BUILDKIT_STEP_FRAC_RE.match(tokens[0]):
                    self._step_stage[step_id] = "stage-0"
                elif len(tokens) >= 2 and _BUILDKIT_STEP_FRAC_RE.match(tokens[-1]):
                    self._step_stage[step_id] = tokens[0].lower()
            matched: str | None = None
            if parsed_ref:
                matched = self._ref_by_exact.get(parsed_ref) or self._ref_by_exact.get(
                    _strip_ref_tag(parsed_ref)
                )
            if matched is None and parsed_context:
                matched = self._ref_by_alias.get(parsed_context)
            if matched is None and parsed_ref and "@sha256:" in parsed_ref:
                digest_token = "@" + parsed_ref.split("@", 1)[1]
                matched = self._ref_by_unique_digest.get(digest_token)
            if matched is not None:
                self._record_step_ref(step_id, matched)
            return
        if body.startswith("CACHED"):
            self._step_cached.add(step_id)
            return
        if body.startswith("DONE"):
            self._step_done.add(step_id)
            return
        if body.startswith("extracting sha256:"):
            self._mark_transferred(step_id)
            return
        progress = _BUILDKIT_BLOB_PROGRESS_RE.match(body)
        if progress:
            self._mark_transferred(step_id)
            blob_digest = progress.group(1)
            n_bytes = int(
                round(float(progress.group(2)) * _SIZE_UNIT_BYTES[progress.group(3)])
            )
            if n_bytes > 0:
                blobs = self._step_blob_bytes.setdefault(step_id, {})
                blobs[blob_digest] = max(blobs.get(blob_digest, 0), n_bytes)


class TaskImageBuildError(RuntimeError):
    """An individual task's source image failed to build."""


class TaskImageBuildSetupError(RuntimeError):
    """The execution host could not prepare the task image builder."""


class TaskImageBuilder:
    def __init__(
        self,
        sources: ImageSources,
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
        self.sources, self.role = sources, role
        if sources.task_root is None:
            raise TaskImageBuildError(f"{role}: source approval has no task bundle")
        try:
            policy = read_build_network_policy(sources.task_root)
            self.offline_runs = policy.mode == "none"
            if self.offline_runs and any(r.frontend for r in sources.recipes):
                raise ImageSourceError("offline builds cannot use external frontends")
            approved = approved_source_images(sources.task_root, sources)
            self.registry_images = approved_mirrors(
                approved, approved if registry_images is None else registry_images
            )
            fetches = registry_fetch_policy(self.registry_images)
            # The daemon fetches approved bases in every mode; RUN steps keep the
            # task's own hosts, on their own proxy port.
            daemon_policy = (
                fetches
                if self.offline_runs
                else BuildNetworkPolicy(
                    "allowlist",
                    tuple(sorted({*policy.allowed_hosts, *fetches.allowed_hosts})),
                )
            )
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
            self.layouts: dict[str, Path] = {}
            self.platforms: dict[str, str] = {}
            self.created = False
            self.network_created = False
            self._client_setup_pending = False
            self._active_build_images: dict[str, str] | None = None
            self._active_build_ref_platforms: dict[str, list[str]] | None = None
            self._active_build_stage_platforms: (
                dict[tuple[str, str], str | None] | None
            ) = None
            # Task builds share the platform hosts; `mode = "none"` stays registry-only.
            self.network = BuildNetwork(
                self.name,
                self.root,
                daemon_policy,
                run_policy,
                platform_hosts=not self.offline_runs,
            )
            self.journal = self.root / "state.json"
            self.save()
        except BaseException:
            if state is None:
                shutil.rmtree(self.root, ignore_errors=True)
            raise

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

    def _active_role_registry_images(self) -> dict[str, str]:
        """Approved registry images belonging to this builder's active role only."""
        registry_images = getattr(self, "registry_images", {})
        sources = getattr(self, "sources", None)
        role = getattr(self, "role", None)
        if not registry_images or sources is None or not role:
            return dict(registry_images)
        active_deps: set[str] = set()
        for recipe in sources.ordered(role):
            active_deps.update(recipe.dependencies)
            if recipe.frontend:
                active_deps.add(recipe.frontend)
        for key, alias in sources.image_services.items():
            if key.startswith(role + "/") and alias not in sources.aliases:
                active_deps.add(alias)
        return {
            alias: ref
            for alias, ref in registry_images.items()
            if alias in active_deps or ref in active_deps
        }

    async def command(self, *args: str, timeout: float = 120) -> str:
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
        is_build = args[:2] == ("buildx", "build")
        active_images = getattr(self, "_active_build_images", None)
        pull_targets = (
            active_images
            if active_images is not None
            else self._active_role_registry_images()
        )
        builder_host_platform = host_platform()
        build_platform = (
            _build_platform_from_args(args, default=builder_host_platform)
            if is_build
            else builder_host_platform
        )
        pull_tracker = (
            _BuildPullTracker(
                pull_targets,
                default_platform=build_platform,
                builder_platform=builder_host_platform,
                frontend_refs=getattr(self, "_active_build_frontend_refs", None),
                ref_platforms=getattr(self, "_active_build_ref_platforms", None),
                stage_platforms=getattr(self, "_active_build_stage_platforms", None),
            )
            if is_build
            else None
        )

        async def drain() -> None:
            assert process.stdout is not None
            while chunk := await process.stdout.read(65536):
                if pull_tracker is not None:
                    pull_tracker.feed(chunk)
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
            extra: dict[str, object] = {}
            if pull_tracker is not None:
                pulled_refs, partial_pull_bytes = pull_tracker.finish()
                extra["pulled_refs"] = pulled_refs
                extra["platform"] = build_platform
                pulled_targets = pull_tracker.finish_pulled_targets()
                if pulled_targets:
                    extra["pulled_targets"] = pulled_targets
                ref_platforms = pull_tracker.finish_platforms()
                if ref_platforms:
                    extra["pulled_ref_platforms"] = ref_platforms
                pulled_blobs = pull_tracker.finish_pulled_blobs()
                if pulled_blobs:
                    extra["pulled_ref_blobs"] = pulled_blobs
                if partial_pull_bytes:
                    extra["partial_pull_bytes"] = partial_pull_bytes
                partial_by_plat = pull_tracker.finish_partial_by_platform()
                if partial_by_plat:
                    extra["partial_pull_bytes_by_platform"] = partial_by_plat
                partial_blobs_by_plat = pull_tracker.finish_partial_blobs_by_platform()
                if partial_blobs_by_plat:
                    extra["partial_pull_blobs_by_platform"] = partial_blobs_by_plat
            self.record(
                command=args[:3],
                output=output.decode(errors="replace"),
                **extra,
            )
        if process.returncode:
            raise TaskImageBuildError(
                f"{self.role}: docker {args[0]} failed (exit {process.returncode}); "
                f"see {self.evidence.name}"
            )
        return output.decode(errors="replace")

    async def build(self, timeout: float) -> dict[str, str]:
        setup_complete = False
        try:
            async with asyncio.timeout(timeout):
                self.network_created = True
                self.save()
                await self.network.start(self.command)
                self.created = True
                self.save()
                limits = []
                if self.cpus:
                    limits.extend(
                        [
                            "--driver-opt",
                            f"cpu-period=100000,cpu-quota={self.cpus * 100000}",
                        ]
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
                setup_complete = True
                for recipe in self.sources.ordered(self.role):
                    await self.build_recipe(recipe, timeout)
                for key, alias in self.sources.image_services.items():
                    if (
                        key.startswith(self.role + "/")
                        and alias not in self.sources.aliases
                    ):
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
        host = host_platform()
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
            await self.command("buildx", "inspect", self.name)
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

    async def build_recipe(self, recipe: ImageRecipe, timeout: float) -> None:
        """Build *recipe* to its tag and OCI layout within *timeout*, behind the build
        network, from tool_proxied's copy when its tools need the proxy passed."""
        tag = f"{self.name}:{recipe.key.replace('/', '-')}"
        layout = self.root / recipe.key.replace("/", "-")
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
            self.name,
            "--progress",
            "plain",
            "--file",
            str(dockerfile),
            "--tag",
            tag,
            "--output",
            "type=docker",
            "--output",
            f"type=oci,dest={layout},tar=false",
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
        for dep in recipe.dependencies:
            dependency = self.sources.aliases.get(dep)
            if dependency:
                source = self.layouts[dependency.key]
                index = json.loads((source / "index.json").read_text())
                digest = index["manifests"][0]["digest"]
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
        recipe_deps = {
            *recipe.dependencies,
            *((recipe.frontend,) if recipe.frontend else ()),
        }
        self._active_build_images = {
            alias: ref
            for alias, ref in self.registry_images.items()
            if alias in recipe_deps or ref in recipe_deps
        }
        frontend_ref = (
            self.registry_images.get(recipe.frontend)
            or (
                recipe.frontend
                if recipe.frontend in self.registry_images.values()
                else None
            )
            if recipe.frontend
            else None
        )
        self._active_build_frontend_refs: frozenset[str] | None = (
            frozenset({frontend_ref}) if frontend_ref else frozenset()
        )
        builder_host_platform = host_platform()
        target_build_platform = self.platforms[recipe.key]
        self._active_build_stage_platforms = _dockerfile_stage_platforms(
            dockerfile,
            self._active_build_images,
            build_args=recipe.args,
            build_platform=builder_host_platform,
            target_platform=target_build_platform,
        )
        self._active_build_ref_platforms = _dockerfile_ref_platforms(
            dockerfile,
            self._active_build_images,
            build_args=recipe.args,
            build_platform=builder_host_platform,
            target_platform=target_build_platform,
        )
        try:
            await self.command(*args, timeout=timeout)
        except BaseException as exc:
            self.record(
                recipe=recipe.key,
                status="failed",
                error=type(exc).__name__,
                duration_seconds=time.monotonic() - started,
            )
            raise
        finally:
            self._active_build_images = None
            self._active_build_frontend_refs = None
            self._active_build_ref_platforms = None
            self._active_build_stage_platforms = None
        self.layouts[recipe.key] = layout
        image_id = (
            await self.command("image", "inspect", "--format", "{{.Id}}", tag)
        ).strip()
        self.record(
            recipe=recipe.key,
            status="built",
            image=tag,
            image_id=image_id,
            duration_seconds=time.monotonic() - started,
        )

    async def close(self) -> None:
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
