"""Replay of the results-ingest classification path on local data.

Area: results-ingest.

REAL code executed (imported from the workspace, unmodified):
  ge_core.harbor.attempt_outcome   (classify_* , collect_verifier_stdout, ...)
  ge_core.harbor.verifier_details  (collect_verifier_details)
  ge_core.harbor.reward_details    (merge_reward_detail_document, parse_reward_details)
  ge_core.harbor.reward_dimensions (collect_reward_dimensions)

HAND-PORTED (cannot import: ge_api.services.results needs the private `harbor` fork):
  * the *order* in which results.py:1657-1701 calls those classifiers
  * _ingest_rewards / _ingest_criterion_results row shaping (results.py:2554-2704)
  * the run-group outcome CASE (run_groups.py:2064-2100), typed as SQL

Inputs: the real Harbor `result.json` + rewardkit `reward-details.json` checked in under
okf/research/harness-enablement-evidence/claude-code/; cases 2-6 are edited copies
of it. Writes ONLY to the local ge_test_rampup database, inside one transaction
that is rolled back.

usage: replay_ingest.py <workspace> <db-url> <out-json>
"""

from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

WORKSPACE = Path(sys.argv[1])
DB_URL = sys.argv[2]
OUT = Path(sys.argv[3])

from ge_core.harbor.attempt_outcome import (  # noqa: E402
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    SCORE_REASON_KEY,
    classify_agent_phase,
    classify_agent_record,
    classify_grader_attestation,
    classify_grader_refusal,
    classify_score_reason,
    classify_step_failures,
    classify_verifier_phase,
    collect_agent_model_call_evidence,
    collect_verifier_stdout,
    graded_agent_error,
    graded_zero_key,
    ungraded_agent_error,
    zero_reward_view,
)
from ge_core.harbor.reward_details import (  # noqa: E402
    merge_reward_detail_document,
    parse_reward_details,
)
from ge_core.harbor.reward_dimensions import collect_reward_dimensions  # noqa: E402
from ge_core.harbor.verifier_details import collect_verifier_details  # noqa: E402

EVIDENCE = WORKSPACE / "okf/research/harness-enablement-evidence/claude-code"
REAL_RESULT = json.loads((EVIDENCE / "result.json").read_text())
REAL_DETAILS = json.loads((EVIDENCE / "reward-details.json").read_text())
REAL_TRAJ = (EVIDENCE / "trajectory.json").read_text()

NO_ANSWER_DETAILS = {
    "reward": {
        "score": 0.0,
        "kind": "llm",
        "criteria": [],
        "note": "No agent output was produced; judge not invoked.",
    }
}


def zeroed_details() -> dict:
    """The real details with every programmatic check failed (value 0, raw False)."""
    doc = copy.deepcopy(REAL_DETAILS)
    doc["reward"]["score"] = 0.0
    for criterion in doc["reward"]["criteria"]:
        criterion["value"] = 0.0
        criterion["raw"] = False
    return doc


def case(name, *, result_patch=None, details=None, stdout=None, trajectory=True):
    """Describe one trial directory to materialise."""
    return dict(
        name=name,
        result_patch=result_patch or {},
        details=details,
        stdout=stdout,
        trajectory=trajectory,
    )


ZERO_USAGE = {
    "agent_result": {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
        "cost_usd": None,
        "rollout_details": None,
        "metadata": None,
    }
}
CASES = [
    case("1-scored", details=REAL_DETAILS),
    case(
        "2-scored-no-answer",
        result_patch={"verifier_result": {"rewards": {"reward": 0.0}}},
        details=NO_ANSWER_DETAILS,
    ),
    case(
        "3-failed-agent-no-model-calls",
        result_patch={**ZERO_USAGE, "verifier_result": {"rewards": {"reward": 0.0}}},
        details=zeroed_details(),
        trajectory=False,
    ),
    case(
        "4-failed-verifier-not-scored",
        result_patch={"verifier_result": {"rewards": {}}},
        stdout="[verifier] running judge\nERROR: agent CLI 'codex' exited with code 1: "
        "401 Unauthorized, token is expired\n[verifier] NOT SCORED\n",
    ),
    case(
        "5-void-harbor-exception",
        result_patch={
            "verifier_result": None,
            "exception_info": {
                "exception_type": "RuntimeError",
                "exception_message": "container exited 137",
                "exception_traceback": "...",
            },
        },
    ),
    case(
        "6-agent-timeout-no-reward",
        result_patch={
            "verifier_result": None,
            "exception_info": {
                "exception_type": "AgentTimeoutError",
                "exception_message": "agent exceeded 600s",
                "exception_traceback": "...",
            },
        },
    ),
]


def materialise(root: Path, spec: dict) -> tuple[Path, dict]:
    """Write result.json (+ verifier/ + agent/) for one case, like a trial dir."""
    trial_dir = root / spec["name"]
    (trial_dir / "verifier").mkdir(parents=True)
    result = copy.deepcopy(REAL_RESULT)
    result["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, spec["name"]))
    result["trial_name"] = spec["name"]
    result.update(spec["result_patch"])
    (trial_dir / "result.json").write_text(json.dumps(result, indent=2))
    if spec["details"] is not None:
        (trial_dir / "verifier" / "reward-details.json").write_text(
            json.dumps(spec["details"], indent=2)
        )
    if spec["stdout"] is not None:
        (trial_dir / "verifier" / "test-stdout.txt").write_text(spec["stdout"])
    if spec["trajectory"]:
        (trial_dir / "agent").mkdir()
        (trial_dir / "agent" / "trajectory.json").write_text(REAL_TRAJ)
    return trial_dir, result


def classify(trial_dir: Path, trial: dict):
    """Mirror results.py:1657-1701 + 1794-1798 on a local (non-Batch) lane."""
    stdout = collect_verifier_stdout(trial_dir)
    calls, _digest = collect_agent_model_call_evidence(trial_dir)
    details = collect_verifier_details(trial_dir / "verifier", task_dir=None)
    reward_details = {}
    if details is not None:
        merge_reward_detail_document(reward_details, details, None)
    reward_details = reward_details or None

    timeout_zero = ungraded_agent_error(trial, agent_record=None, reward_errors=None)
    scored_error = graded_agent_error(
        zero_reward_view(trial) if timeout_zero else trial,
        agent_record=None,
        reward_errors=None,
    )
    failure = (
        (None if scored_error else classify_agent_record(None))
        or classify_step_failures(trial, agent_record=None)
        or classify_agent_phase(
            trial,
            final_message=None,
            gateway_requests=None,
            gateway_requests_scope="job",
            graded_error=scored_error,
            trajectory_model_calls=None,
        )  # untrusted off the Batch lane
        or classify_verifier_phase(trial, stdout)
        # Mirrors results.py; test_reward_details covers the crashed-apex case there.
        or classify_grader_refusal(reward_details)
        or classify_grader_attestation(None, verifier_stdout=stdout)
    )
    score_reason = None
    if failure is None and not scored_error:
        score_reason = classify_score_reason(reward_details)
    return dict(
        stdout=stdout,
        atif_calls=calls,
        reward_details=reward_details,
        timeout_zero=timeout_zero,
        scored_error=scored_error,
        failure=failure,
        score_reason=score_reason,
    )


def shape_rows(trial_id, trial, verdict):
    """Hand port of _ingest_rewards + _ingest_criterion_results (results.py:2554)."""
    failure = verdict["failure"]
    source = (
        zero_reward_view(trial)
        if verdict["timeout_zero"] and failure is None
        else trial
    )
    dims, _authoritative = collect_reward_dimensions(
        source, failed_attempt_rewrite=failure is not None
    )
    rewards = []
    for dim, value in dims.items():
        if failure is not None:  # scored -> errored / agent_failed
            rewards.append(
                (trial_id, dim, None, "errored", failure.code, None, "agent_failed")
            )
        else:
            rewards.append((trial_id, dim, value, "scored", None, None, None))
    criteria = []
    if failure is None and verdict["reward_details"]:
        for row in parse_reward_details(verdict["reward_details"]):
            criteria.append(
                (
                    trial_id,
                    row.dimension,
                    row.criterion_id,
                    row.criterion_name,
                    row.score,
                    row.weight,
                    row.passed,
                    row.raw,
                    row.reasoning,
                    row.description,
                    row.status.value,
                    row.error,
                    row.attempts,
                    row.kind,
                    row.judge_agent,
                    row.judge_model,
                )
            )
    return rewards, criteria


OUTCOME_SQL = (
    """
-- port of run_groups.py:2064-2100 (trial_outcomes)
WITH reward_statuses AS (
  SELECT trial_id,
         bool_or(status = 'scored')  AS has_scored,
         bool_or(status = 'errored') AS has_errored
  FROM trial_rewards GROUP BY trial_id)
SELECT t.trial_name,
  CASE
    WHEN t.harbor_payload->>'_ge_attempt_outcome' = 'failed' THEN 'failed'
    WHEN t.exception_type IS NOT NULL
      OR t.trial_id IN (SELECT trial_id FROM reward_statuses """
    """WHERE has_errored) THEN 'void'
    WHEN t.trial_id IN (SELECT trial_id FROM reward_statuses """
    """WHERE has_scored) THEN 'scored'
    ELSE 'unscored' END AS outcome,
  (t.harbor_payload->>'_ge_score_reason') = 'no_answer' AS no_answer
FROM trials t ORDER BY t.trial_name
"""
)


def main() -> None:
    """Replay each case, write rows in a rolled-back transaction, print outcomes."""
    scratch = Path.home() / ".cache" / "ge-ramp-up"
    scratch.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="trials-", dir=scratch))
    print(f"# trial dirs materialised under {root}\n")
    report = []
    conn = psycopg.connect(DB_URL)
    cur = conn.cursor()
    try:
        for spec in CASES:
            trial_dir, trial = materialise(root, spec)
            trial_id = trial["id"]
            files = sorted(
                str(p.relative_to(trial_dir)).replace("\\", "/")
                for p in trial_dir.rglob("*")
                if p.is_file()
            )
            verdict = classify(trial_dir, trial)
            failure = verdict["failure"]
            payload = dict(trial)
            if failure is not None:
                payload[ATTEMPT_OUTCOME_KEY] = "failed"
                payload[ATTEMPT_FAILURE_KEY] = failure.projection()
            else:
                if verdict["timeout_zero"]:
                    payload[graded_zero_key(trial)] = True
                if verdict["score_reason"]:
                    payload[SCORE_REASON_KEY] = verdict["score_reason"]
            exception_type = (trial.get("exception_info") or {}).get("exception_type")
            if verdict["scored_error"] and failure is None:
                exception_type = None  # results.py:1707-1709
            rewards, criteria = shape_rows(trial_id, trial, verdict)

            cur.execute(
                "INSERT INTO trials (trial_id, trial_name, task_name, agent_name,"
                " model_name, exception_type, started_at, finished_at,"
                " n_input_tokens, n_output_tokens, cost_usd,"
                " cost_measurement_source, credential_source, harbor_payload)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'unknown',%s)",
                (
                    trial_id,
                    spec["name"],
                    trial["task_name"],
                    trial["agent_info"]["name"],
                    trial["agent_info"]["model_info"]["name"],
                    exception_type,
                    trial["started_at"],
                    trial["finished_at"],
                    trial["agent_result"]["n_input_tokens"],
                    trial["agent_result"]["n_output_tokens"],
                    trial["agent_result"]["cost_usd"],
                    "harbor_context"
                    if trial["agent_result"]["cost_usd"] is not None
                    else None,
                    Jsonb(payload),
                ),
            )
            for row in rewards:
                cur.execute(
                    "INSERT INTO trial_rewards (trial_id, dimension, value, status,"
                    " error, attempts, kind) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    row,
                )
            for row in criteria:
                cur.execute(
                    "INSERT INTO trial_criterion_results (trial_id, dimension,"
                    " criterion_id, criterion_name, score, weight, passed, raw,"
                    " reasoning, description, status, error, attempts, kind,"
                    " judge_agent, judge_model)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    row,
                )
            report.append(
                dict(
                    case=spec["name"],
                    trial_id=trial_id,
                    files=files,
                    failure=failure.projection() if failure else None,
                    score_reason=verdict["score_reason"],
                    timeout_zero=verdict["timeout_zero"],
                    scored_error=verdict["scored_error"],
                    exception_type=exception_type,
                    atif_agent_calls=verdict["atif_calls"],
                    rewards=[
                        dict(
                            dimension=r[1],
                            value=r[2],
                            status=r[3],
                            error=r[4],
                            kind=r[6],
                        )
                        for r in rewards
                    ],
                    n_criteria=len(criteria),
                )
            )

        cur.execute(OUTCOME_SQL)
        outcomes = {name: (outcome, na) for name, outcome, na in cur.fetchall()}
        for item in report:
            item["db_outcome"], item["db_no_answer"] = outcomes[item["case"]]
        cur.execute("SELECT count(*) FROM trials")
        n_t = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM trial_rewards")
        n_r = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM trial_criterion_results")
        n_c = cur.fetchone()[0]
        # Everything the wire needs for the mock browser step, read back from the DB.
        cur.execute(
            "SELECT trial_id, trial_name, task_name, agent_name, model_name,"
            " exception_type, started_at, finished_at, n_input_tokens,"
            " n_cache_tokens, n_output_tokens, cost_usd, cost_measurement_source,"
            " harbor_payload FROM trials"
        )
        cols = [d.name for d in cur.description]
        trials_rows = [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
        cur.execute(
            "SELECT trial_id, dimension, value, status, error, attempts, kind"
            " FROM trial_rewards"
        )
        rw = [
            dict(zip([d.name for d in cur.description], r, strict=False))
            for r in cur.fetchall()
        ]
        cur.execute("SELECT * FROM trial_criterion_results")
        cr = [
            dict(zip([d.name for d in cur.description], r, strict=False))
            for r in cur.fetchall()
        ]
        print(
            f"rows written in this (rolled back) transaction: trials={n_t} "
            f"trial_rewards={n_r} trial_criterion_results={n_c}\n"
        )
        OUT.write_text(
            json.dumps(
                dict(report=report, trials=trials_rows, rewards=rw, criteria=cr),
                default=str,
                indent=1,
            )
        )
    finally:
        conn.rollback()
        cur.execute("SELECT count(*) FROM trials")
        left = cur.fetchone()[0]
        conn.close()
        shutil.rmtree(root)
    print(f"after ROLLBACK trials in ge_test_rampup = {left}\n")

    hdr = (
        f"{'case':34} {'attempt failure':38} {'score_reason':12} {'exception':18} "
        "rewards -> run-group outcome"
    )
    print(hdr)
    print("-" * len(hdr))
    for r in report:
        failure = (
            f"{r['failure']['phase']}/{r['failure']['code']}" if r["failure"] else "-"
        )
        rewards = (
            ",".join(
                f"{x['dimension']}="
                f"{
                    x['value']
                    if x['status'] == 'scored'
                    else 'errored:' + str(x['kind'])
                }"
                for x in r["rewards"]
            )
            or "(none)"
        )
        outcome = r["db_outcome"] + (" (no_answer)" if r["db_no_answer"] else "")
        print(
            f"{r['case']:34} {failure:38} {str(r['score_reason'] or '-'):12} "
            f"{str(r['exception_type'] or '-'):18} {rewards} -> {outcome}  "
            f"[{r['n_criteria']} criterion rows]"
        )
    print("\nfiles per trial dir (case 1):", *report[0]["files"], sep="\n  ")


if __name__ == "__main__":
    main()
