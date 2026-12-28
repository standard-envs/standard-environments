"""Task-wide Compose validation shared by ingestion and run admission."""

from __future__ import annotations

from ge_cli_core.task_layout import (
    COMPOSE_FILES,
    MAX_BUNDLE_ENTRIES,
    MAX_STEP_COMPOSE_BYTES,
    STEP_COMPOSE_FILES,
    step_compose_files,
)
from ge_core.harbor.compose_networks import (
    VerifierApprovalRequired,
    dedicated_verifier_phases,
    egress_controlled_phases,
    privileged_environment_unlocked,
    validate_compose_networks,
)
from ge_core.task_tree import TaskPath


def validate_task_compose(
    root: TaskPath, *, allow_privileged_verifier: bool = False
) -> bool:
    """Validate root and step files and report whether an agent needs host privilege."""
    needs_privilege = False
    task_toml = root / "task.toml"
    egress = egress_controlled_phases(root)
    verifiers = dedicated_verifier_phases(root)
    steps = step_compose_files(task_toml.read_bytes()) if task_toml.is_file() else ()
    if steps is None:
        if any(path for glob in STEP_COMPOSE_FILES for path in root.glob(glob)):
            raise ValueError(
                "a task with a malformed step list or more than "
                f"{MAX_BUNDLE_ENTRIES} steps may not ship a step Compose file"
            )
        steps = ()
    step_paths = frozenset(steps)
    for compose in (*COMPOSE_FILES, *steps):
        phase = compose.rpartition("/")[0]
        sidecar = compose.endswith("compose.yaml") and phase in egress
        path = root / compose
        if (
            compose in step_paths
            and path.is_file()
            and path.stat().st_size > MAX_STEP_COMPOSE_BYTES
        ):
            raise ValueError(f"{compose}: over {MAX_STEP_COMPOSE_BYTES} bytes")
        try:
            privileged = compose.endswith("compose.yaml") and (
                privileged_environment_unlocked(
                    root, phase, egress_controlled=phase in egress
                )
            )
            document = validate_compose_networks(
                path,
                egress_controlled=sidecar,
                dedicated_verifier=phase in verifiers,
                privileged_environment=privileged,
                allow_privileged_verifier=allow_privileged_verifier,
            )
            if privileged and document is not None:
                needs_privilege = needs_privilege or any(
                    service.get("privileged") is True
                    for service in document.get("services", {}).values()
                )
        except VerifierApprovalRequired as exc:
            raise VerifierApprovalRequired(f"{compose}: {exc}") from exc
        except ValueError as exc:
            raise ValueError(f"{compose}: {exc}") from exc
    return needs_privilege
