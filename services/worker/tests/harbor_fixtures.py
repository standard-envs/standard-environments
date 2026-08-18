"""Harbor result payloads, shaped from the real models.

Not invented: the field names and nesting come from
`harbor/src/harbor/models/` -- `TrialResult`, `JobResult`, `JobStats`,
`VerifierResult`, `AgentInfo`, `ModelInfo`. A fixture that drifts from the
upstream shape would let ingest tests pass against data Harbor never produces,
which is worse than having no tests: it would give false confidence in exactly
the seam that matters most (D11).

Shared by `test_ingest.py` and `test_durability.py` so there is one definition
of what Harbor's output looks like.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

#: Harbor's durable content digest, as it appears in a trial's `lock.json`.
DIGEST = "sha256:" + "e" * 64

#: `TrialResult.task_checksum` as Harbor actually emits it: the deprecated
#: `Task.checksum` dirhash, bare hex with no `sha256:` prefix. Observed on a
#: real run; a fixture using the prefixed form would hide the bug that
#: distinction caused.
CHECKSUM = "0" * 64


def trial_result(**overrides) -> dict:
    """A `TrialResult` as Harbor serializes it.

    `trial_name` is unique per call, matching Harbor's own
    `f"{task_name[:32]}__{ShortUUID().random(length=7)}"`. It has to be: the
    trial name *is* the output subdirectory, so two trials sharing one would
    overwrite each other on disk -- which is a real property of the layout, not
    a fixture detail.
    """
    trial_id = str(uuid4())
    payload = {
        "id": trial_id,
        "task_name": "acme/widget",
        "trial_name": f"widget__{trial_id[:7]}",
        "trial_uri": "file:///trials/widget__ab12cd3",
        "task_id": {"org": "acme", "name": "widget", "ref": "1"},
        "source": "acme/benchmark-v1",
        "task_checksum": CHECKSUM,
        # Merged in by `read_trial_results` from the trial's lock.json. The
        # underscore marks it as ours, not a field of TrialResult.
        "_lock_task_digest": DIGEST,
        "config": {"trial_name": f"widget__{trial_id[:7]}"},
        "agent_info": {
            "name": "claude-code",
            "version": "1.4.2",
            "model_info": {"name": "claude-opus-5", "provider": "anthropic"},
        },
        "agent_result": {
            "n_input_tokens": 1200,
            "n_cache_tokens": 400,
            "n_output_tokens": 300,
            "cost_usd": 0.42,
        },
        "verifier_result": {"rewards": {"reward": 1.0, "accuracy": 0.75}},
        "verifier_environment_mode": "separate",
        "exception_info": None,
        "started_at": datetime(2026, 8, 17, 10, 0, tzinfo=UTC).isoformat(),
        "finished_at": datetime(2026, 8, 17, 10, 4, tzinfo=UTC).isoformat(),
    }
    payload.update(overrides)
    return payload


def job_result(trials: list[dict], **overrides) -> dict:
    """A `JobResult`, with `JobStats` shaped as Harbor emits it."""
    payload = {
        "id": str(uuid4()),
        "started_at": datetime(2026, 8, 17, 9, 0, tzinfo=UTC).isoformat(),
        "updated_at": datetime(2026, 8, 17, 10, 5, tzinfo=UTC).isoformat(),
        "finished_at": datetime(2026, 8, 17, 10, 5, tzinfo=UTC).isoformat(),
        "n_total_trials": len(trials),
        "stats": {
            "n_completed_trials": len(trials),
            "n_errored_trials": 0,
            "n_running_trials": 0,
            "n_pending_trials": 0,
            "n_cancelled_trials": 0,
            "n_retries": 0,
            "n_input_tokens": 1200 * len(trials),
            "n_cache_tokens": 400 * len(trials),
            "n_output_tokens": 300 * len(trials),
            "cost_usd": 0.42 * len(trials),
            # Harbor computes this. It arrives in the payload and stays there.
            "evals": {
                "claude-code__claude-opus-5__acme/benchmark-v1": {
                    "n_trials": len(trials),
                    "n_errors": 0,
                    "pass_at_k": {"1": 1.0},
                }
            },
        },
        "trial_results": trials,
    }
    payload.update(overrides)
    return payload


#: The two rungs of the validity gate, as Harbor names them
#: (`harbor.models.agent.name.AgentName`). A gate job is one job with both
#: agents, so `TrialResult.agent_info.name` is the only thing that says which
#: rung a trial belongs to.
GATE_AGENTS = ("nop", "oracle")


def rung_trial(agent: str, reward: float | None, **overrides) -> dict:
    """One rung of a gate run, as Harbor serializes it.

    `reward=None` means the rung produced no reward file at all, which is what
    a *void* trial looks like on disk: `verifier_result` absent, not present
    with a zero in it (SPEC 5.3a, R9). Passing 0.0 gives the other thing --
    a trial that ran and scored zero -- and the two shapes must stay distinct
    here or the tests asserting the difference are asserting nothing.
    """
    payload = trial_result(
        task_name="ge/gate-probe",
        agent_info={
            "name": agent,
            "version": "1.0.0",
            # nop and oracle drive no model. Harbor emits no `model_info` for
            # them, and inventing one would have ingest intern a model row that
            # a real gate run never produces.
            "model_info": {},
        },
        agent_result=None,
        verifier_result=(
            {"rewards": {"reward": reward}} if reward is not None else None
        ),
    )
    payload["trial_name"] = f"gate-probe__{agent}"
    payload.update(overrides)
    return payload


def rung_job_result(agent: str, reward: float | None, **overrides) -> dict:
    """A `JobResult` for one rung: one job, one agent, one trial.

    The gate is a ladder of single-agent jobs, not one job with two agents, so
    this is the shape the worker actually sees. A two-agent fixture would let a
    test assert "oracle never ran" against a payload that silently contained an
    oracle trial.
    """
    return job_result([rung_trial(agent, reward)], **overrides)


def gate_job_result(
    *, nop: float | None = 0.0, oracle: float | None = 1.0, **overrides
) -> dict:
    """A `JobResult` carrying both rungs in one job.

    The pre-ladder shape. Kept because rows written that way still exist and
    `record_gate_result` still has to read them (`validity_gate_runs.rung` is
    NULL on exactly those), not because anything new should produce it.
    """
    return job_result(
        [rung_trial("nop", nop), rung_trial("oracle", oracle)], **overrides
    )
