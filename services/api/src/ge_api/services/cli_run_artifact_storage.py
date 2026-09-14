"""Content-address and materialise complete historical trial snapshots."""

from __future__ import annotations

import json
import math
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from ge_api.services.trial_artifacts import (
    DEFAULT_ARTIFACT_CACHE_MAX_BYTES,
    DEFAULT_ARTIFACT_CACHE_MAX_FILES,
    DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
    materialise_retained_bundle,
)
from ge_core.harbor.batch_evidence import strict_tree_digest
from ge_core.layer_manifest import decode_layer_manifest, digest_bytes
from ge_core.live_trajectory import (
    LiveStreamMeta,
    make_stream_ref,
    read_authoritative,
    read_meta,
)
from ge_core.ports.storage import ObjectStorage


@dataclass(frozen=True, slots=True)
class StoredCliTrialArtifacts:
    snapshot_digest: str
    trial_digest: str
    output_dir: Path
    snapshot_files: dict[str, str] | None = None
    historical_aggregate_details: frozenset[str] = frozenset()


_RETAINED_SYMLINKS_NAME = ".ge-retained-symlinks.json"
_READ_EVIDENCE_PATHS = (
    Path("result.json"),
    Path("lock.json"),
    Path("analysis.json"),
    Path("artifacts/analysis.json"),
    Path("agent/trajectory.json"),
    Path("verifier/reward.json"),
    Path("verifier/reward-details.json"),
    Path("verifier/reward-errors.json"),
    Path("verifier/test-stdout.txt"),
    Path("exception.txt"),
)
_STEP_READ_EVIDENCE_NAMES = frozenset({"reward-details.json", "reward-errors.json"})
_MAX_LAYER_MANIFEST_BYTES = 32 * 1024 * 1024


def _is_historical_aggregate_details(path: Path) -> bool:
    try:
        document = json.loads(path.read_bytes())
    except (json.JSONDecodeError, OSError, RecursionError):
        return False
    if not isinstance(document, dict) or not document:
        return False
    for detail in document.values():
        if (
            not isinstance(detail, dict)
            or detail.get("kind") != "historical-aggregate"
            or detail.get("source") != "verifier_result.rewards"
            or not isinstance(detail.get("criteria"), list)
            or len(detail["criteria"]) != 1
        ):
            return False
        [criterion] = detail["criteria"]
        criterion_id = (
            str(criterion.get("id", "")) if isinstance(criterion, dict) else ""
        )
        if not criterion_id.startswith("historical_aggregate:"):
            return False
    return True


@dataclass(slots=True)
class _SnapshotBudget:
    max_bytes: int
    max_entries: int
    logical_bytes: int = 0
    entries: int = 0

    def reserve(self, *, size: int = 0) -> None:
        if (
            self.logical_bytes + size > self.max_bytes
            or self.entries + 1 > self.max_entries
        ):
            raise ValueError("historical artifact snapshot exceeds configured limits")
        self.logical_bytes += size
        self.entries += 1

    def replace_size(self, *, previous: int, replacement: int) -> None:
        logical_bytes = self.logical_bytes - previous + replacement
        if logical_bytes > self.max_bytes:
            raise ValueError("historical artifact snapshot exceeds configured limits")
        self.logical_bytes = logical_bytes


def _is_read_evidence_path(relative: Path) -> bool:
    if any(
        relative == path or relative in path.parents for path in _READ_EVIDENCE_PATHS
    ):
        return True
    parts = relative.parts
    if not parts or parts[0] != "steps":
        return False
    if len(parts) <= 2:
        return True
    if parts[2] != "verifier":
        return False
    return len(parts) == 3 or (
        len(parts) == 4 and parts[3] in _STEP_READ_EVIDENCE_NAMES
    )


def _reject_evidence_symlink(source: Path, root: Path) -> None:
    relative = source.relative_to(root)
    if _is_read_evidence_path(relative):
        raise ValueError(f"historical evidence must be a regular path: {source}")


def _retained_symlink(source: Path, root: Path) -> dict[str, str]:
    """Describe a link without resolving or opening its target."""
    before = source.lstat()
    if not stat.S_ISLNK(before.st_mode):
        raise ValueError(f"historical artifacts require regular paths: {source}")
    target = os.readlink(source)
    after = source.lstat()
    if (
        before.st_dev,
        before.st_ino,
        before.st_mode,
        before.st_mtime_ns,
        before.st_size,
    ) != (
        after.st_dev,
        after.st_ino,
        after.st_mode,
        after.st_mtime_ns,
        after.st_size,
    ) or os.readlink(source) != target:
        raise ValueError(f"historical symlink changed while reading: {source}")
    return {"path": source.relative_to(root).as_posix(), "target": target}


def _copy_regular_tree(source: Path, target: Path, budget: _SnapshotBudget) -> None:
    """Copy one settled Harbor trial without following special paths.

    Symlinks become an inert manifest of path and raw link text. The snapshot
    never recreates the link or reads through it.
    """
    source = Path(source)
    if source.is_symlink() or not source.is_dir():
        raise ValueError(f"historical trial must be a regular directory: {source}")
    reserved = source / _RETAINED_SYMLINKS_NAME
    if reserved.is_symlink() or reserved.exists():
        raise ValueError(f"historical trial uses reserved path: {reserved}")
    budget.reserve()
    target.mkdir(mode=0o755, parents=True)
    retained_symlinks: list[dict[str, str]] = []
    for root, directory_names, file_names in os.walk(source, followlinks=False):
        root_path = Path(root)
        relative = root_path.relative_to(source)
        destination_root = target / relative
        for name in sorted(directory_names):
            child = root_path / name
            child_stat = child.lstat()
            if stat.S_ISLNK(child_stat.st_mode):
                _reject_evidence_symlink(child, source)
                retained_symlinks.append(_retained_symlink(child, source))
                directory_names.remove(name)
                continue
            if not stat.S_ISDIR(child_stat.st_mode):
                raise ValueError(f"historical artifacts require regular paths: {child}")
            budget.reserve()
            (destination_root / name).mkdir(mode=0o755)
        for name in sorted(file_names):
            child = root_path / name
            child_stat = child.lstat()
            if stat.S_ISLNK(child_stat.st_mode):
                _reject_evidence_symlink(child, source)
                retained_symlinks.append(_retained_symlink(child, source))
                continue
            if not stat.S_ISREG(child_stat.st_mode):
                raise ValueError(f"historical artifacts require regular paths: {child}")
            destination = destination_root / name
            budget.reserve(size=child_stat.st_size)
            shutil.copyfile(child, destination, follow_symlinks=False)
            if destination.stat(follow_symlinks=False).st_size != child_stat.st_size:
                raise ValueError(f"historical artifact changed while copying: {child}")
            destination.chmod(0o644)
    if retained_symlinks:
        document = (
            json.dumps(
                {
                    "entries": sorted(
                        retained_symlinks, key=lambda entry: entry["path"]
                    ),
                    "schema_version": "ge.retained-symlinks/v1",
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        budget.reserve(size=len(document.encode()))
        (target / _RETAINED_SYMLINKS_NAME).write_text(document)
        (target / _RETAINED_SYMLINKS_NAME).chmod(0o644)


def _rebind_live_stream_identity(
    trial_dir: Path,
    *,
    projected_job_id: UUID,
    trial_name: str,
    budget: _SnapshotBudget,
) -> None:
    """Bind copied live controls to the projected job that will serve them."""
    live_dir = trial_dir / ".ge-live"
    meta_path = live_dir / "meta.json"
    if not meta_path.is_file():
        return
    live_dir.chmod(0o700)
    meta_path.chmod(0o600)
    trajectory_path = live_dir / "trajectory.json"
    if trajectory_path.is_file():
        trajectory_path.chmod(0o600)
    meta = read_meta(trial_dir)
    if meta is None:
        return
    projected_ref = make_stream_ref(projected_job_id, trial_name)
    original_ref = meta.stream_ref
    trajectory = read_authoritative(trial_dir, stream_ref=original_ref)
    if trajectory is not None:
        payload = json.dumps(
            {"stream_ref": projected_ref, "trajectory": trajectory},
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
        budget.replace_size(
            previous=trajectory_path.stat().st_size, replacement=len(payload)
        )
        trajectory_path.write_bytes(payload)
    rebound = LiveStreamMeta.model_validate(
        {
            **meta.model_dump(exclude={"authoritative_trajectory"}),
            "stream_ref": projected_ref,
        }
    )
    payload = rebound.model_dump_json(exclude={"authoritative_trajectory"}).encode()
    budget.replace_size(previous=meta_path.stat().st_size, replacement=len(payload))
    meta_path.write_bytes(payload)


def _copy_job_log(source_job_dir: Path, target: Path, budget: _SnapshotBudget) -> None:
    for name in ("harbor.log", "job.log"):
        source = Path(source_job_dir) / name
        if not source.exists():
            continue
        source_stat = source.lstat()
        if not stat.S_ISREG(source_stat.st_mode) or source.is_symlink():
            raise ValueError(f"historical artifacts require regular paths: {source}")
        budget.reserve(size=source_stat.st_size)
        shutil.copyfile(source, target, follow_symlinks=False)
        if target.stat(follow_symlinks=False).st_size != source_stat.st_size:
            raise ValueError(f"historical artifact changed while copying: {source}")
        target.chmod(0o644)
        return


def _json_object(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_bytes())
    except (json.JSONDecodeError, OSError, RecursionError) as exc:
        raise ValueError(f"historical JSON artifact is unreadable: {path}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"historical JSON artifact is not an object: {path}")
    return value


def _reconstruct_missing_reward_details(
    trial_dir: Path, budget: _SnapshotBudget
) -> None:
    """Write an aggregate-only sidecar when clause-level details are absent."""
    verifier_dir = trial_dir / "verifier"
    details_path = verifier_dir / "reward-details.json"
    if details_path.is_file():
        return
    result = _json_object(trial_dir / "result.json")
    if result is None:
        return
    verifier_result = result.get("verifier_result")
    if not isinstance(verifier_result, dict):
        return
    raw_rewards = verifier_result.get("rewards")
    if not isinstance(raw_rewards, dict) or not raw_rewards:
        return
    rewards: dict[str, float] = {}
    for dimension, raw_value in raw_rewards.items():
        if (
            not isinstance(dimension, str)
            or not dimension
            or isinstance(raw_value, bool)
            or not isinstance(raw_value, (int, float))
            or not math.isfinite(float(raw_value))
        ):
            raise ValueError("historical result contains an invalid reward map")
        rewards[dimension] = float(raw_value)
    reward_file = _json_object(verifier_dir / "reward.json")
    if reward_file is not None:
        normalized_reward_file: dict[str, float] = {}
        for key, value in reward_file.items():
            if not (
                isinstance(key, str)
                and key
                and isinstance(value, (bool, int, float))
                and math.isfinite(float(value))
            ):
                raise ValueError("reward.json contains an invalid reward map")
            normalized_reward_file[key] = float(value)
        if normalized_reward_file != rewards or len(normalized_reward_file) != len(
            reward_file
        ):
            raise ValueError("reward.json disagrees with retained Harbor result.json")
    document = {
        dimension: {
            "score": value,
            "kind": "historical-aggregate",
            "source": "verifier_result.rewards",
            "criteria": [
                {
                    "id": f"historical_aggregate:{dimension}",
                    "name": dimension,
                    "value": value,
                    "description": (
                        "Exact aggregate retained from Harbor result.json; the "
                        "original verifier emitted no criterion-level sidecar."
                    ),
                    "reasoning": (
                        "Aggregate reconstruction only; no per-clause judge "
                        "reasoning was present in the retained trial."
                    ),
                }
            ],
        }
        for dimension, value in sorted(rewards.items())
    }
    if not verifier_dir.exists():
        budget.reserve()
        verifier_dir.mkdir(mode=0o755, parents=True)
    payload = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    budget.reserve(size=len(payload.encode()))
    details_path.write_text(payload)
    details_path.chmod(0o644)


async def store_cli_trial_artifacts(
    storage: ObjectStorage,
    artifact_cache_root: Path,
    *,
    projected_job_id: UUID,
    trial_name: str,
    source_job_dir: Path,
    source_trial_dir: Path,
    max_snapshot_bytes: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    max_cache_bytes: int = DEFAULT_ARTIFACT_CACHE_MAX_BYTES,
    max_snapshot_files: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
    max_cache_files: int = DEFAULT_ARTIFACT_CACHE_MAX_FILES,
) -> StoredCliTrialArtifacts:
    """Upload and cache the complete artifact tree for one projected job."""
    artifact_cache_root = Path(artifact_cache_root)
    artifact_cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging_root = artifact_cache_root.parent / f".{artifact_cache_root.name}-staging"
    staging_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f"cli-run-{projected_job_id}-", dir=staging_root)
    )
    budget = _SnapshotBudget(max_snapshot_bytes, max_snapshot_files)
    try:
        _copy_regular_tree(source_trial_dir, staging / trial_name, budget)
        _rebind_live_stream_identity(
            staging / trial_name,
            projected_job_id=projected_job_id,
            trial_name=trial_name,
            budget=budget,
        )
        _reconstruct_missing_reward_details(staging / trial_name, budget)
        _copy_job_log(source_job_dir, staging / "harbor.log", budget)
        trial_digest = strict_tree_digest(staging / trial_name)
        stored = await storage.put_dir_layered(staging)
        raw_manifest = await storage.get_prefix(
            stored.digest, _MAX_LAYER_MANIFEST_BYTES + 1
        )
        if (
            len(raw_manifest) > _MAX_LAYER_MANIFEST_BYTES
            or digest_bytes(raw_manifest) != stored.digest
        ):
            raise ValueError("stored historical artifact manifest is invalid")
        entries = decode_layer_manifest(raw_manifest)
        snapshot_files = {
            entry.path: entry.digest.removeprefix("sha256:")
            for entry in entries
            if not entry.directory and entry.digest is not None
        }
        historical_aggregate_details = frozenset(
            name
            for name in snapshot_files
            if name.endswith("/verifier/reward-details.json")
            and _is_historical_aggregate_details(staging / name)
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    async def snapshot_requirements() -> tuple[int, int]:
        return budget.logical_bytes, budget.entries

    output_dir = await materialise_retained_bundle(
        storage,
        stored.digest,
        artifact_cache_root,
        requirements=snapshot_requirements,
        max_cache_bytes=max_cache_bytes,
        max_cache_files=max_cache_files,
        max_snapshot_bytes=max_snapshot_bytes,
        max_snapshot_files=max_snapshot_files,
    )
    if output_dir is None:
        raise ValueError("historical artifact cache exceeds configured limits")
    return StoredCliTrialArtifacts(
        snapshot_digest=stored.digest,
        trial_digest=trial_digest,
        output_dir=output_dir,
        snapshot_files=snapshot_files,
        historical_aggregate_details=historical_aggregate_details,
    )


__all__ = ["StoredCliTrialArtifacts", "store_cli_trial_artifacts"]
