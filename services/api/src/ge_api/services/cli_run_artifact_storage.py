"""Content-address and materialise complete historical trial snapshots.

Accepted CLI runs predate the platform job queue, so their Harbor trees live
under the dataset workspace rather than under the API runner's private output
root.  Serving those paths directly would be both fragile and unsafe: retained
jobs are commonly group-writable, while the trace reader intentionally accepts
only immutable-looking regular files owned by the API user.

One projected job contains one trial.  We therefore snapshot the complete
trial directory plus its job log into a canonical one-trial output tree, upload
that tree to object storage, and materialise the content-addressed snapshot in
the API cache.  The database can retain both the durable digest and the local
cache path, matching an ordinary run's artifact-serving contract.
"""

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

from ge_core.bundle import materialise_bundle
from ge_core.ports.storage import ObjectStorage


@dataclass(frozen=True, slots=True)
class StoredCliTrialArtifacts:
    digest: str
    output_dir: Path


def _copy_regular_tree(source: Path, target: Path) -> None:
    """Copy one settled Harbor trial without following special paths."""
    source = Path(source)
    if source.is_symlink() or not source.is_dir():
        raise ValueError(f"historical trial must be a regular directory: {source}")
    target.mkdir(mode=0o755, parents=True)
    for root, directory_names, file_names in os.walk(source, followlinks=False):
        root_path = Path(root)
        relative = root_path.relative_to(source)
        destination_root = target / relative
        for name in sorted(directory_names):
            child = root_path / name
            child_stat = child.lstat()
            if not stat.S_ISDIR(child_stat.st_mode) or child.is_symlink():
                raise ValueError(f"historical artifacts require regular paths: {child}")
            (destination_root / name).mkdir(mode=0o755)
        for name in sorted(file_names):
            child = root_path / name
            child_stat = child.lstat()
            if not stat.S_ISREG(child_stat.st_mode) or child.is_symlink():
                raise ValueError(f"historical artifacts require regular paths: {child}")
            destination = destination_root / name
            shutil.copyfile(child, destination, follow_symlinks=False)
            destination.chmod(0o644)


def _copy_job_log(source_job_dir: Path, target: Path) -> None:
    for name in ("harbor.log", "job.log"):
        source = Path(source_job_dir) / name
        if not source.exists():
            continue
        source_stat = source.lstat()
        if not stat.S_ISREG(source_stat.st_mode) or source.is_symlink():
            raise ValueError(f"historical artifacts require regular paths: {source}")
        shutil.copyfile(source, target, follow_symlinks=False)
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


def _reconstruct_missing_reward_details(trial_dir: Path) -> None:
    """Write an explicitly aggregate-only sidecar from retained Harbor truth.

    Older Harbor and analyzer jobs often wrote only the terminal reward map.
    That cannot recover clause-level judge prose, so the generated document
    says exactly that while preserving each recorded dimension and value.
    """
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
        normalized_reward_file = {
            key: float(value)
            for key, value in reward_file.items()
            if isinstance(key, str)
            and not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(float(value))
        }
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
    verifier_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    details_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    details_path.chmod(0o644)


async def store_cli_trial_artifacts(
    storage: ObjectStorage,
    artifact_cache_root: Path,
    *,
    projected_job_id: UUID,
    trial_name: str,
    source_job_dir: Path,
    source_trial_dir: Path,
) -> StoredCliTrialArtifacts:
    """Upload and cache the complete artifact tree for one projected job."""
    artifact_cache_root = Path(artifact_cache_root)
    artifact_cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(
            prefix=f".cli-run-{projected_job_id}-", dir=artifact_cache_root
        )
    )
    try:
        _copy_regular_tree(source_trial_dir, staging / trial_name)
        _reconstruct_missing_reward_details(staging / trial_name)
        _copy_job_log(source_job_dir, staging / "harbor.log")
        stored = await storage.put_dir_layered(staging)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    output_dir = await materialise_bundle(storage, stored.digest, artifact_cache_root)
    return StoredCliTrialArtifacts(digest=stored.digest, output_dir=output_dir)


__all__ = ["StoredCliTrialArtifacts", "store_cli_trial_artifacts"]
