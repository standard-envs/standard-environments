"""Content-address and store complete historical trial snapshots."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from ge_api.services.cli_evidence_policy import (
    EvidencePolicy,
    EvidenceRole,
    numeric_analysis_report,
    numeric_rewards,
)
from ge_api.services.cli_evidence_storage import private_storage_scope
from ge_api.services.cli_run_artifacts import _artifact_digest
from ge_api.services.retained_agent_metadata import _agent_directories
from ge_api.services.trial_artifacts import (
    DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
)
from ge_cli_core.harbor.seat_scores import team_rewards
from ge_cli_core.native_projection_registry import agent_log_name
from ge_core.bundle import task_reference
from ge_core.harbor.batch_evidence import strict_tree_digest
from ge_core.harbor.verifier_details import VERIFIER_DETAIL_FORMATS
from ge_core.layer_manifest import (
    MAX_LAYER_MANIFEST_BYTES,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    tree_entries,
)
from ge_core.live_trajectory import (
    LiveStreamMeta,
    make_stream_ref,
    read_authoritative,
    read_meta,
)
from ge_core.ports.storage import ObjectStorage


@dataclass(frozen=True, slots=True)
class StoredCliTrialArtifacts:
    """A CLI import's stored snapshot and trial digests."""

    snapshot_digest: str
    trial_digest: str
    #: `cas:<snapshot_digest>`: rows name a snapshot by content (SN-U9).
    output_dir: str
    snapshot_files: dict[str, str] | None = None
    historical_aggregate_details: frozenset[str] = frozenset()
    #: `historical_aggregate_payload` of each snapshot directory holding a
    #: result.json, by "<dir>/" prefix, read while the staged copy existed.
    historical_aggregate_payloads: dict[str, str] | None = None
    private_snapshot_digest: str | None = None
    private_storage_scope: str | None = None
    evidence_policy: EvidencePolicy = "full"


_RETAINED_SYMLINKS_NAME = ".ge-retained-symlinks.json"
_READ_EVIDENCE_PATHS = (
    Path("result.json"),
    Path("lock.json"),
    Path("analysis.json"),
    Path("artifacts/analysis.json"),
    Path("agent/trajectory.json"),
    Path("verifier/reward.json"),
    *(Path("verifier") / row.filename for row in VERIFIER_DETAIL_FORMATS),
    Path("verifier/reward-errors.json"),
    Path("verifier/test-stdout.txt"),
    Path("exception.txt"),
)
_STEP_READ_EVIDENCE_NAMES = frozenset(
    {"reward-errors.json", *(row.filename for row in VERIFIER_DETAIL_FORMATS)}
)
_SAFE_AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_MAX_LAYER_MANIFEST_BYTES = MAX_LAYER_MANIFEST_BYTES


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
    """Admit retained root evidence and each step's agent or verifier artifacts."""
    if any(
        relative == path or relative in path.parents for path in _READ_EVIDENCE_PATHS
    ):
        return True
    parts = relative.parts
    if not parts or parts[0] != "steps":
        return False
    if len(parts) <= 2:
        return True
    if parts[2] == "agent":
        return len(parts) == 3 or (len(parts) == 4 and parts[3] == "trajectory.json")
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
    """Write an aggregate-only sidecar when no registered details file exists."""
    verifier_dir = trial_dir / "verifier"
    if any((verifier_dir / row.filename).is_file() for row in VERIFIER_DETAIL_FORMATS):
        return
    payload = historical_aggregate_payload(trial_dir)
    if payload is None:
        return
    if not verifier_dir.exists():
        budget.reserve()
        verifier_dir.mkdir(mode=0o755, parents=True)
    details_path = verifier_dir / "reward-details.json"
    budget.reserve(size=len(payload.encode()))
    details_path.write_text(payload)
    details_path.chmod(0o644)


def historical_aggregate_payload(trial_dir: Path) -> str | None:
    """The exact synthetic sidecar bytes a trial's result.json reconstructs to."""
    verifier_dir = trial_dir / "verifier"
    result = _json_object(trial_dir / "result.json")
    if result is None:
        return None
    verifier_result = result.get("verifier_result")
    if not isinstance(verifier_result, dict):
        return None
    raw_rewards = verifier_result.get("rewards")
    if not isinstance(raw_rewards, dict) or not raw_rewards:
        return None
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
        for dimension, value in sorted(team_rewards(rewards).items())
    }
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _protected_projection(
    staging: Path,
    trial_name: str,
    role: EvidenceRole,
    agent_name: str | None,
    report: dict | None,
    source_staging: Path,
) -> None:
    trial = staging / trial_name
    source_trial = source_staging / trial_name
    trial.mkdir()
    payload = _json_object(source_trial / "result.json")
    if payload is None:
        raise ValueError("protected evidence result is absent")
    rewards = numeric_rewards(payload)
    keep = set()
    if role == "real_agent":
        if (
            not isinstance(agent_name, str)
            or _SAFE_AGENT_NAME.fullmatch(agent_name) is None
        ):
            raise ValueError(
                "protected real-agent evidence requires safe explicit agent name"
            )
        # The log the harness really writes: `agent/cline.txt` for cline-cli.
        keep = {
            (agent.relative_to(source_trial) / name).as_posix()
            for agent in _agent_directories(source_trial)
            for name in ("trajectory.json", agent_log_name(agent_name))
        }
    for relative in sorted(keep):
        source = source_trial / relative
        if source.is_file():
            destination = trial / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination, follow_symlinks=False)
    verifier = trial / "verifier"
    verifier.mkdir(exist_ok=True)

    def write(path, value):
        path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")

    write(
        trial / "result.json",
        {"verifier_result": {"rewards": rewards}, "reference_diagnostics": "withheld"},
    )
    write(verifier / "reward.json", rewards)
    write(
        verifier / "reward-details.json",
        {
            key: {
                "score": value,
                "kind": "protected-numeric",
                "reference_diagnostics": "withheld",
            }
            for key, value in rewards.items()
        },
    )
    if role == "analysis":
        write(trial / "analysis.json", numeric_analysis_report(report or {}))


def _read_bound_json(
    path: Path, expected_digest: str | None, limit: int, label: str
) -> bytes:
    """Freeze bounded ordinary source bytes before any content-store upload."""
    if any(parent.is_symlink() for parent in path.parents):
        raise ValueError(f"protected source {label} uses a symlink")
    limit = min(limit, _MAX_LAYER_MANIFEST_BYTES)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_size > limit
        ):
            raise ValueError(f"protected source {label} is not a bounded regular file")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if (
        any(
            getattr(before, field) != getattr(after, field)
            for field in (
                "st_dev",
                "st_ino",
                "st_mode",
                "st_nlink",
                "st_size",
                "st_mtime_ns",
                "st_ctime_ns",
            )
        )
        or len(raw) != before.st_size
        or not expected_digest
        or digest_bytes(raw) != expected_digest
    ):
        raise ValueError(f"protected source {label} identity changed")
    return raw


async def store_cli_trial_artifacts(
    storage: ObjectStorage,
    snapshot_root: Path,
    *,
    projected_job_id: UUID,
    trial_name: str,
    source_job_dir: Path,
    source_trial_dir: Path,
    evidence_policy: EvidencePolicy = "full",
    private_storage: ObjectStorage | None = None,
    evidence_role: EvidenceRole | None = None,
    agent_name: str | None = None,
    analysis_report: dict | None = None,
    source_analysis_report_path: Path | None = None,
    expected_analysis_report_digest: str | None = None,
    expected_trial_digest: str | None = None,
    expected_job_digest: str | None = None,
    expected_trajectory_digest: str | None = None,
    before_upload: Callable[[], None] | None = None,
    expected_projection: dict | None = None,
    max_snapshot_bytes: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_BYTES,
    max_snapshot_files: int = DEFAULT_ARTIFACT_SNAPSHOT_MAX_FILES,
) -> StoredCliTrialArtifacts:
    """Upload the complete artifact tree for one projected job, staged under
    *snapshot_root*'s parent; its job row names it `cas:<digest>`."""
    if evidence_policy not in {"full", "numeric-grading-v1"}:
        raise ValueError("unknown evidence policy")
    if evidence_policy != "full" and evidence_role not in {"real_agent", "analysis"}:
        raise ValueError("protected evidence requires explicit projection role")
    if evidence_policy != "full" and private_storage is None:
        private_storage = storage
    snapshot_root = Path(snapshot_root)
    staging_root = snapshot_root.parent / f".{snapshot_root.name}-staging"
    staging_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(
        tempfile.mkdtemp(prefix=f"cli-run-{projected_job_id}-", dir=staging_root)
    )
    budget = _SnapshotBudget(max_snapshot_bytes, max_snapshot_files)
    private_staging = None
    try:
        _copy_regular_tree(source_trial_dir, staging / trial_name, budget)
        if expected_trajectory_digest is not None:
            from ge_core.harbor.attempt_outcome import collect_agent_model_call_evidence

            _, copied_digest = collect_agent_model_call_evidence(staging / trial_name)
            if copied_digest != expected_trajectory_digest:
                raise ValueError(
                    "retained typed model-call evidence changed during copy"
                )
        if (
            evidence_policy == "full"
            and (expected_trajectory_digest is not None or before_upload is not None)
            and expected_trial_digest is not None
            and _artifact_digest(
                staging / trial_name / "result.json", staging / trial_name / "lock.json"
            )
            != expected_trial_digest
        ):
            raise ValueError("retained typed-call trial identity changed during copy")
        private_snapshot_digest = None
        scope = None
        if evidence_policy != "full":
            copied_trial = staging / trial_name
            if any(
                (copied_trial / name).stat().st_size
                > min(max_snapshot_bytes, _MAX_LAYER_MANIFEST_BYTES)
                for name in ("result.json", "lock.json")
            ):
                raise ValueError("protected source trial JSON exceeds bounded limit")
            if (
                not expected_trial_digest
                or _artifact_digest(
                    copied_trial / "result.json", copied_trial / "lock.json"
                )
                != expected_trial_digest
            ):
                raise ValueError("protected source trial identity changed")
            source_job_result = Path(source_job_dir) / "result.json"
            raw_job = _read_bound_json(
                source_job_result, expected_job_digest, max_snapshot_bytes, "job"
            )
            budget.reserve(size=len(raw_job))
            (staging / "source-job-result.json").write_bytes(raw_job)
            if evidence_role == "analysis":
                if (
                    source_analysis_report_path is None
                    or not expected_analysis_report_digest
                ):
                    raise ValueError("protected analysis source report is unavailable")
                raw_report = _read_bound_json(
                    Path(source_analysis_report_path),
                    expected_analysis_report_digest,
                    max_snapshot_bytes,
                    "analysis report",
                )
                budget.reserve(size=len(raw_report))
                (staging / "source-analysis-report.json").write_bytes(raw_report)
            _copy_job_log(source_job_dir, staging / "harbor.log", budget)
            private_staging = staging
            private_snapshot_digest = digest_bytes(
                encode_layer_manifest(tree_entries(private_staging))
            )
            if (
                evidence_role == "analysis"
                and expected_projection is not None
                and "private_storage_scope" not in expected_projection
                and expected_projection.get("private_snapshot_digest")
                != private_snapshot_digest
            ):
                # Pre-393 originals did not include this additional root file.
                # Keep their exact layout; the source report was verified above.
                extra_report = private_staging / "source-analysis-report.json"
                budget.logical_bytes -= extra_report.stat().st_size
                budget.entries -= 1
                extra_report.unlink()
                private_snapshot_digest = digest_bytes(
                    encode_layer_manifest(tree_entries(private_staging))
                )
            staging = Path(
                tempfile.mkdtemp(
                    prefix=f"cli-public-{projected_job_id}-", dir=staging_root
                )
            )
            if evidence_role is None:
                raise ValueError("protected evidence requires explicit projection role")
            _protected_projection(
                staging,
                trial_name,
                evidence_role,
                agent_name,
                analysis_report,
                private_staging,
            )
            # The public derivative has its own cap; the private original was
            # already capped while copying. No reread of the mutable source.
            budget = _SnapshotBudget(max_snapshot_bytes, max_snapshot_files)
            for path in staging.rglob("*"):
                budget.reserve(size=path.stat().st_size if path.is_file() else 0)
        _rebind_live_stream_identity(
            staging / trial_name,
            projected_job_id=projected_job_id,
            trial_name=trial_name,
            budget=budget,
        )
        if evidence_policy == "full":
            _reconstruct_missing_reward_details(staging / trial_name, budget)
            _copy_job_log(source_job_dir, staging / "harbor.log", budget)
        trial_digest = strict_tree_digest(staging / trial_name)
        if evidence_policy != "full":
            scope = private_storage_scope(storage, private_storage)
            public_digest = digest_bytes(encode_layer_manifest(tree_entries(staging)))
            actual_projection = {
                "private_storage_scope": scope,
                "policy": evidence_policy,
                "role": evidence_role,
                "private_snapshot_digest": private_snapshot_digest,
                "public_snapshot_digest": public_digest,
            }
            if (
                expected_projection is not None
                and "private_storage_scope" not in expected_projection
            ):
                actual_projection.pop("private_storage_scope")
            if (
                expected_projection is not None
                and expected_projection != actual_projection
            ):
                raise ValueError(
                    "historical evidence projection provenance changed before upload"
                )
            if private_staging is None:
                raise ValueError("protected original staging is unavailable")
            if private_storage is None:
                raise ValueError("protected original storage is unavailable")
            if before_upload is not None:
                before_upload()
            original = await private_storage.put_dir_layered(private_staging)
            original_manifest = await private_storage.get_prefix(
                original.digest, _MAX_LAYER_MANIFEST_BYTES + 1
            )
            if (
                original.digest != private_snapshot_digest
                or len(original_manifest) > _MAX_LAYER_MANIFEST_BYTES
                or digest_bytes(original_manifest) != original.digest
            ):
                raise ValueError("private historical artifact manifest is invalid")
            decode_layer_manifest(original_manifest)
        if evidence_policy == "full" and before_upload is not None:
            before_upload()
        stored = await storage.put_dir_layered(staging)
        if evidence_policy != "full" and stored.digest != public_digest:
            raise ValueError("public historical artifact manifest changed")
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
        historical_aggregate_payloads = _aggregate_payloads(staging, snapshot_files)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if private_staging is not None:
            shutil.rmtree(private_staging, ignore_errors=True)

    return StoredCliTrialArtifacts(
        snapshot_digest=stored.digest,
        private_snapshot_digest=private_snapshot_digest,
        private_storage_scope=scope,
        evidence_policy=evidence_policy,
        trial_digest=trial_digest,
        output_dir=task_reference(stored.digest),
        snapshot_files=snapshot_files,
        historical_aggregate_details=historical_aggregate_details,
        historical_aggregate_payloads=historical_aggregate_payloads,
    )


def _aggregate_payloads(staging: Path, files: dict[str, str]) -> dict[str, str]:
    """Each staged directory's reconstructable sidecar bytes, by "<dir>/" prefix."""
    payloads: dict[str, str] = {}
    for name in files:
        if name != "result.json" and not name.endswith("/result.json"):
            continue
        prefix = name.removesuffix("result.json")
        try:
            payload = historical_aggregate_payload(staging / prefix)
        except ValueError:
            continue
        if payload is not None:
            payloads[prefix] = payload
    return payloads


__all__ = ["StoredCliTrialArtifacts", "store_cli_trial_artifacts"]
