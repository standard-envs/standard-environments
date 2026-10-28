"""Every current execution lane preserves required human-output verification."""

from uuid import uuid4

import pytest

from ge_core.adapters.gcp_batch_runner import GcpBatchRefused, GcpBatchRunner
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.evaluation import EVALUATION_MODE_KEY, EvaluationMode
from ge_core.ports.runner import JobSpec


def _spec(*, disabled=False):
    """A human-preference job carrying its server-frozen mode."""
    return JobSpec(
        job_id=uuid4(),
        harbor_job_config={
            EVALUATION_MODE_KEY: EvaluationMode.HUMAN_PREFERENCE,
            "verifier": {"disable": disabled},
        },
    )


@pytest.mark.parametrize("environment", ["docker", "gke"])
def test_local_lanes_refuse_disabled_human_verification(tmp_path, environment):
    """Neither local Harbor-backed lane may disable a human-output verifier."""
    runner = LocalHarborRunner(tmp_path, environment=environment)
    with pytest.raises(ValueError, match="requires verification"):
        runner._render_config(_spec(disabled=True))


@pytest.mark.parametrize("disabled,in_place", [(False, False), (True, True)])
def test_batch_refuses_split_or_disabled_human_verification(disabled, in_place):
    """Batch must run its human verifier in place and leave that verifier enabled."""
    runner = object.__new__(GcpBatchRunner)
    with pytest.raises(GcpBatchRefused, match="verification in the agent phase"):
        runner._agent_config(_spec(disabled=disabled), [], graded_in_place=in_place)


def test_batch_preserves_in_place_human_verification():
    """The admitted agent phase retains verification and the frozen task mode."""
    runner = object.__new__(GcpBatchRunner)
    config = runner._agent_config(_spec(), [], graded_in_place=True)
    assert not config["verifier"]["disable"]
    assert config[EVALUATION_MODE_KEY] == EvaluationMode.HUMAN_PREFERENCE
