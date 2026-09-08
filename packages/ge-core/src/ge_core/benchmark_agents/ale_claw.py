"""Native ALE deployer seam, not a Harbor BaseAgent or Harbor ATIF converter.
Requires an environment-owned desktop; see ale_claw_README.md.
"""

from pathlib import Path
from typing import Any

UPSTREAM_REVISION = "75a3f866535946b67f9a57e4f158eb30ad50be8a"


async def run_task(executor: Any, instruction: str, builder: Any) -> Any:
    """Use native install/launch/parse against an already prepared executor.
    The caller owns timeout, cancellation and partial artifact collection.
    """
    if executor.type not in {"local", "docker"}:
        raise ValueError("ALE Claw requires its local or docker executor contract")
    if not executor.sandbox.endpoint or not executor.cua_bridge_url():
        raise ValueError("ALE Claw requires a live desktop and CUA bridge endpoint")
    if not Path(executor.work_dir).is_absolute():
        raise ValueError("ALE Claw requires an absolute task-owned work directory")

    from ale_run.agents.ale_claw.deployer import AleClawDeployer

    deployer = AleClawDeployer(executor)
    await deployer.install()
    result = await deployer.launch(instruction)
    # Parse even native failed results so their transcript survives. The
    # caller must map result.status; failed never means successful completion.
    deployer.parse_artifacts(
        work_dir=Path(executor.work_dir),
        config=executor.config,
        run_result=result,
        builder=builder,
    )
    return result
