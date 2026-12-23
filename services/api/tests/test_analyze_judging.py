"""The judging summary: judge pairs, a judge against itself, and Fleiss' kappa."""

import math
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from scipy import stats as scipy_stats
from sqlalchemy.dialects import postgresql

from ge_api.schemas import JudgeSelectorsRead
from ge_api.services.analyze_judging import (
    NO_JUDGE,
    ComparableGrade,
    board_judging,
    fleiss_kappa,
    judge_label,
    named_judge_label,
    reference_agreement,
    summarize,
    visible_grades,
)
from ge_core.ports.identity import Principal
from ge_core.reward_map import DEFAULT_ROW, RewardMapRow

HAIKU, LUNA, OPUS = "claude-code claude-haiku-5-5", "codex gpt-6-luna", "claude-code o"
#: The names `board_judging` counts those two judges under.
COUNTED_HAIKU, COUNTED_LUNA = "anthropic/claude-haiku-5-5", "openai/gpt-6-luna"


def test_a_judge_is_named_by_its_jobs_selectors():
    """Backend, model and effort, as the job's launch snapshot names them."""
    assert judge_label(JudgeSelectorsRead(backend="codex", model="gpt-6-luna")) == LUNA
    assert judge_label(None) == NO_JUDGE


def test_two_judges_are_compared_on_the_runs_both_graded():
    """Shaped as the study board's haiku-counted, luna-additional runs (2026-11-04)."""
    runs = [uuid4() for _ in range(4)]
    haiku, luna = [0.9, 0.6, 0.3, 0.8], [0.8, 0.5, 0.4, 0.6]
    grades = [(r, HAIKU, h) for r, h in zip(runs, haiku, strict=True)]
    grades += [(r, LUNA, x) for r, x in zip(runs, luna, strict=True)]
    grades.append((uuid4(), HAIKU, 1.0))
    out = summarize(grades, {runs[0]: {"cA"}, runs[1]: {"cB"}})
    [pair] = out["pairs"]
    assert (pair["a"], pair["b"], pair["runs"]) == (HAIKU, LUNA, 4)
    assert pair["mean_diff"] == pytest.approx(-0.075)
    assert pair["mae"] == pytest.approx(0.125)
    assert pair["r"] == pytest.approx(scipy_stats.pearsonr(haiku, luna).statistic)
    assert out["groups"] == [{"config": "cA", "runs": 1}, {"config": "cB", "runs": 1}]
    assert [j["runs"] for j in out["judges"]] == [5, 4]


def test_a_judge_that_graded_a_run_again_is_measured_against_itself():
    """Pooled within-run SD and first-against-second grade over the repeated runs."""
    runs = [uuid4() for _ in range(3)]
    repeats = [[0.5, 0.7], [0.2, 0.2], [0.9, 0.6]]
    grades = [(r, LUNA, x) for r, g in zip(runs, repeats, strict=True) for x in g]
    [retest] = summarize(grades, {})["retest"]
    assert (retest["runs"], retest["grades"]) == (3, 6)
    assert retest["sd"] == pytest.approx(((0.02 + 0 + 0.045) / 3) ** 0.5)
    assert retest["same"] == pytest.approx(1 / 3)
    assert retest["r"] == pytest.approx(
        scipy_stats.pearsonr([0.5, 0.2, 0.9], [0.7, 0.2, 0.6]).statistic
    )


def test_the_pooled_sd_weighs_each_run_by_its_degrees_of_freedom():
    """A run graded five times weighs four times a run graded twice: squared deviations
    over every run, divided by the total degrees of freedom."""
    runs = [uuid4() for _ in range(2)]
    repeats = [[0.4, 0.6], [0.2, 0.2, 0.2, 0.2, 0.7]]
    grades = [(r, LUNA, x) for r, g in zip(runs, repeats, strict=True) for x in g]
    [retest] = summarize(grades, {})["retest"]
    squares = 0.02 + 4 * 0.1**2 + 0.4**2
    assert retest["sd"] == pytest.approx((squares / (1 + 4)) ** 0.5)


def test_a_run_two_groups_share_counts_in_each():
    """Two model groups of one model may hold one run: it counts once in each."""
    run = uuid4()
    out = summarize([(run, HAIKU, 0.5), (run, LUNA, 0.7)], {run: {"cA", "cB"}})
    assert out["groups"] == [{"config": "cA", "runs": 1}, {"config": "cB", "runs": 1}]


def test_fleiss_kappa_reads_pass_fail_agreement_beyond_chance():
    """Three judges who always agree read 1; split verdicts read below chance."""
    assert fleiss_kappa([[True] * 3, [False] * 3, [True] * 3, [False] * 3]) == 1
    split = [[True, True, False], [True, False, False]] * 2
    assert fleiss_kappa(split) == pytest.approx(-1 / 3)
    assert fleiss_kappa([[True] * 3] * 2) is None


def test_fleiss_kappa_needs_three_judges_on_a_run():
    """Runs two judges graded give pairs, not kappa."""
    run = uuid4()
    assert summarize([(run, HAIKU, 1.0), (run, LUNA, 0.0)], {})["fleiss"] is None
    three = summarize([(run, HAIKU, 1.0), (run, LUNA, 0.0), (run, OPUS, 1.0)], {})
    assert three["fleiss"] == {
        "runs": 1,
        "judges": 3,
        "kappa": pytest.approx(-0.5),
        "line": 0.5,
    }


def _grade(
    run_trial_id,
    judge: str | None,
    reward: float | None,
    *,
    status: str = "scored",
    source_agent_job_id=None,
    retained_output_ref: str | None = "cas:sha256:aaa:job",
    source_evidence_digest: str | None = None,
    task_id=None,
    task_digest: str | None = "sha256:" + "a" * 64,
    task_version: int | None = 1,
    scoring_contract: RewardMapRow | None = DEFAULT_ROW,
    is_regrade: bool = False,
    retry_of_trial_id=None,
) -> ComparableGrade:
    """One schema-shaped grade row for comparable reference-judge pairing."""
    job_id = source_agent_job_id or uuid4()
    return ComparableGrade(
        run_trial_id=run_trial_id,
        grade_trial_id=uuid4() if is_regrade else run_trial_id,
        grading_job_id=uuid4() if is_regrade else job_id,
        judge=judge,
        reward=reward,
        status=status,
        task_id=task_id,
        task_digest=task_digest,
        task_version=task_version,
        scoring_contract=scoring_contract,
        retry_of_trial_id=run_trial_id
        if (is_regrade and retry_of_trial_id is None)
        else retry_of_trial_id,
        source_agent_job_id=job_id if is_regrade else None,
        retained_output_ref=retained_output_ref,
        source_evidence_digest=source_evidence_digest,
    )


def test_reference_agreement_computes_hand_checked_roc_auc_precision_and_recall():
    """Exact ROC-AUC (half credit for ties), precision, and recall at 0.5 inclusive."""
    task_id = uuid4()
    runs = [(uuid4(), uuid4()) for _ in range(5)]
    luna_scores = [0.8, 0.5, 0.49, 0.2, 0.9]
    haiku_scores = [0.9, 0.5, 0.5, 0.2, 0.4]
    rows = []
    for (run_id, src_job), ls, hs in zip(runs, luna_scores, haiku_scores, strict=True):
        rows.append(
            _grade(run_id, LUNA, ls, source_agent_job_id=src_job, task_id=task_id)
        )
        rows.append(
            _grade(
                run_id,
                HAIKU,
                hs,
                source_agent_job_id=src_job,
                task_id=task_id,
                is_regrade=True,
                source_evidence_digest="cas:sha256:aaa:job",
            )
        )
    out = reference_agreement(rows)
    by_ref = {entry["reference"]: entry for entry in out}
    assert set(by_ref) == {HAIKU, LUNA}
    assert by_ref[LUNA]["threshold"] == 0.5
    [cand_haiku] = by_ref[LUNA]["candidates"]
    assert cand_haiku == {
        "judge": HAIKU,
        "runs": 5,
        "reference_positive": 3,
        "reference_negative": 2,
        "roc_auc": pytest.approx(0.75),
        "precision": pytest.approx(2 / 3),
        "recall": pytest.approx(2 / 3),
    }
    [cand_luna] = by_ref[HAIKU]["candidates"]
    assert cand_luna == {
        "judge": LUNA,
        "runs": 5,
        "reference_positive": 3,
        "reference_negative": 2,
        "roc_auc": pytest.approx(0.5),
        "precision": pytest.approx(2 / 3),
        "recall": pytest.approx(2 / 3),
    }


def test_a_grade_rounded_just_under_the_pass_line_is_a_pass_for_every_judge():
    """0.49999999999999994 is a pass at 0.5, as the reference's, as the candidate's and
    in Fleiss' kappa (STA-1513)."""
    under, rows, task_id = 0.49999999999999994, [], uuid4()
    for luna, haiku in ((under, 0.9), (0.9, under), (0.1, 0.2)):
        run, job = uuid4(), uuid4()
        kept = {"source_agent_job_id": job, "task_id": task_id}
        rows.append(_grade(run, LUNA, luna, **kept))
        rows.append(_grade(run, HAIKU, haiku, is_regrade=True, **kept))
    for entry in reference_agreement(rows):
        [found] = entry["candidates"]
        assert (found["reference_positive"], found["reference_negative"]) == (2, 1)
        assert found["precision"] == found["recall"] == 1.0
    one, two = uuid4(), uuid4()
    graded = [(one, HAIKU, under), (one, LUNA, 0.9), (one, OPUS, 0.8)]
    graded += [(two, judge, 0.0) for judge in (HAIKU, LUNA, OPUS)]
    assert summarize(graded, {})["fleiss"]["kappa"] == 1


def test_two_judges_whose_grades_tie_but_for_rounding_rank_as_a_tie():
    """rho reads 0.7999999999999999 and 0.8 as one rank; a judge whose grades are all
    0.3 but for rounding holds one value, so neither r nor rho exists (STA-1513)."""
    exact, other = [0.8, 0.8, 0.5, 0.3], [0.6, 0.9, 0.4, 0.2]
    runs = [uuid4() for _ in exact]
    split = [0.7999999999999999, *exact[1:]]
    grades = [(r, HAIKU, x) for r, x in zip(runs, split, strict=True)]
    grades += [(r, LUNA, x) for r, x in zip(runs, other, strict=True)]
    [pair] = summarize(grades, {})["pairs"]
    assert pair["rho"] == pytest.approx(scipy_stats.spearmanr(exact, other).statistic)
    level = [0.3, 0.30000000000000004, 0.3, 0.3]
    grades = [(r, HAIKU, x) for r, x in zip(runs, level, strict=True)]
    grades += [(r, LUNA, x) for r, x in zip(runs, other, strict=True)]
    [pair] = summarize(grades, {})["pairs"]
    assert pair["r"] is None and pair["rho"] is None


def test_a_judge_that_repeats_a_grade_but_for_rounding_gave_the_same_grade():
    """0.3 then 0.30000000000000004 is one grade given twice; 0.9 then 0.899 is not."""
    repeats = [[0.3, 0.30000000000000004], [0.9, 0.899]]
    grades = [
        (run, LUNA, x)
        for run, g in zip([uuid4(), uuid4()], repeats, strict=True)
        for x in g
    ]
    [retest] = summarize(grades, {})["retest"]
    assert retest["same"] == 0.5


def test_roc_auc_gives_half_credit_to_a_tie_that_rounding_splits():
    """A passed and a failed run the candidate scored 0.6 and 0.6000000000000001 are a
    tie: 0.5, where ranking the floats gave 0 (STA-1513)."""
    rows, task_id = [], uuid4()
    for luna, haiku in ((0.9, 0.6), (0.1, 0.6000000000000001)):
        run, job = uuid4(), uuid4()
        kept = {"source_agent_job_id": job, "task_id": task_id}
        rows.append(_grade(run, LUNA, luna, **kept))
        rows.append(_grade(run, HAIKU, haiku, is_regrade=True, **kept))
    by_ref = {entry["reference"]: entry for entry in reference_agreement(rows)}
    assert by_ref[LUNA]["candidates"][0]["roc_auc"] == 0.5


def test_named_judge_label_excludes_deterministic_and_unnamed_cli_judges():
    """Only named judge configs identify references or candidates; BYOK routes pass."""
    assert named_judge_label(None) is None
    assert named_judge_label(JudgeSelectorsRead(backend="", model="m")) is None
    assert named_judge_label(JudgeSelectorsRead(backend="task_default")) is None
    assert named_judge_label(JudgeSelectorsRead(backend="claude-code")) is None
    assert (
        named_judge_label(
            JudgeSelectorsRead(backend="claude-code", model="task_default")
        )
        is None
    )
    assert (
        named_judge_label(JudgeSelectorsRead(backend="codex", model="gpt-6-luna"))
        == COUNTED_LUNA
    )
    byok = JudgeSelectorsRead(
        backend="openai/byok/anthropic/claude-haiku-5-5",
        model="task_default",
        effort="medium",
    )
    assert named_judge_label(byok) == f"{COUNTED_HAIKU} medium"


def test_reference_agreement_averages_repeat_grades_per_comparable_run():
    """Repeated grades of one judge on one run average into one pair before binning."""
    task_id = uuid4()
    r1, src1 = uuid4(), uuid4()
    r2, src2 = uuid4(), uuid4()
    rows = [
        # r1: LUNA mean 0.5 (pass); HAIKU mean 0.45 (fail).
        _grade(r1, LUNA, 0.3, source_agent_job_id=src1, task_id=task_id),
        _grade(
            r1, LUNA, 0.7, source_agent_job_id=src1, task_id=task_id, is_regrade=True
        ),
        _grade(
            r1, HAIKU, 0.4, source_agent_job_id=src1, task_id=task_id, is_regrade=True
        ),
        _grade(
            r1, HAIKU, 0.5, source_agent_job_id=src1, task_id=task_id, is_regrade=True
        ),
        # r2: LUNA 0.2 (fail); HAIKU 0.2 (fail).
        _grade(r2, LUNA, 0.2, source_agent_job_id=src2, task_id=task_id),
        _grade(
            r2, HAIKU, 0.2, source_agent_job_id=src2, task_id=task_id, is_regrade=True
        ),
    ]
    by_ref = {entry["reference"]: entry for entry in reference_agreement(rows)}
    [cand] = by_ref[LUNA]["candidates"]
    assert cand == {
        "judge": HAIKU,
        "runs": 2,
        "reference_positive": 1,
        "reference_negative": 1,
        "roc_auc": pytest.approx(1.0),
        "precision": None,
        "recall": pytest.approx(0.0),
    }


def test_reference_agreement_rejects_mismatched_lineage_version_and_contract():
    """Unrelated revisions, source jobs, evidence digests, or contracts never pair."""
    t1, t2 = uuid4(), uuid4()
    r, src1, src2 = uuid4(), uuid4(), uuid4()
    base = _grade(r, LUNA, 0.9, source_agent_job_id=src1, task_id=t1)
    non_pairs = [
        # Different task version / id
        _grade(r, HAIKU, 0.9, source_agent_job_id=src1, task_id=t2, is_regrade=True),
        # Different task digest
        _grade(
            r,
            HAIKU,
            0.9,
            source_agent_job_id=src1,
            task_id=t1,
            task_digest="sha256:" + "b" * 64,
            is_regrade=True,
        ),
        # Different task version number
        _grade(
            r,
            HAIKU,
            0.9,
            source_agent_job_id=src1,
            task_id=t1,
            task_version=2,
            is_regrade=True,
        ),
        # Different scoring contract
        _grade(
            r,
            HAIKU,
            0.9,
            source_agent_job_id=src1,
            task_id=t1,
            scoring_contract=RewardMapRow(score="f1"),
            is_regrade=True,
        ),
        # Different source agent job
        _grade(r, HAIKU, 0.9, source_agent_job_id=src2, task_id=t1, is_regrade=True),
        # Different retained_output_ref
        _grade(
            r,
            HAIKU,
            0.9,
            source_agent_job_id=src1,
            task_id=t1,
            retained_output_ref="cas:sha256:bbb:job",
            is_regrade=True,
        ),
        # Contradictory CAS source_evidence_digest
        _grade(
            r,
            HAIKU,
            0.9,
            source_agent_job_id=src1,
            task_id=t1,
            source_evidence_digest="cas:sha256:zzz:job",
            is_regrade=True,
        ),
        # Broken regrade lineage (regrade trial with retry_of_trial_id=None)
        ComparableGrade(
            run_trial_id=r,
            grade_trial_id=uuid4(),
            grading_job_id=uuid4(),
            judge=HAIKU,
            reward=0.9,
            status="scored",
            task_id=t1,
            task_digest="sha256:" + "a" * 64,
            task_version=1,
            scoring_contract=DEFAULT_ROW,
            retry_of_trial_id=None,
            source_agent_job_id=src1,
            retained_output_ref="cas:sha256:aaa:job",
            source_evidence_digest=None,
        ),
        # Missing task identity altogether
        _grade(
            r,
            HAIKU,
            0.9,
            source_agent_job_id=src1,
            task_id=None,
            task_digest=None,
            is_regrade=True,
        ),
    ]
    for bad in non_pairs:
        assert reference_agreement([base, bad]) == []

    # Two local regrades with conflicting source_evidence_digest do not pair either.
    g1 = _grade(
        r,
        LUNA,
        0.9,
        source_agent_job_id=src1,
        task_id=t1,
        retained_output_ref=None,
        source_evidence_digest="sha256:ev1",
        is_regrade=True,
    )
    g2 = _grade(
        r,
        HAIKU,
        0.9,
        source_agent_job_id=src1,
        task_id=t1,
        retained_output_ref=None,
        source_evidence_digest="sha256:ev2",
        is_regrade=True,
    )
    assert reference_agreement([g1, g2]) == []

    # Legacy regrade with NULL retained_output_ref still pairs with a CAS root grade.
    legacy = _grade(
        r,
        HAIKU,
        0.8,
        source_agent_job_id=src1,
        task_id=t1,
        retained_output_ref=None,
        source_evidence_digest="cas:sha256:aaa:job",
        is_regrade=True,
    )
    by_ref = {e["reference"]: e for e in reference_agreement([base, legacy])}
    assert by_ref[LUNA]["candidates"][0]["runs"] == 1


def test_reference_agreement_pairs_cross_lane_regrades_and_rejects_conflicts():
    """Cross-lane local/remote regrades pair; same-namespace conflicts are rejected."""
    t1 = uuid4()
    r_remote, src_remote = uuid4(), uuid4()
    r_local, src_local = uuid4(), uuid4()
    # Remote source regraded on remote (cas:) and on local docker (sha256: subtree).
    remote_regrade = _grade(
        r_remote,
        LUNA,
        0.9,
        source_agent_job_id=src_remote,
        task_id=t1,
        retained_output_ref="cas:sha256:tree1:job",
        source_evidence_digest="cas:sha256:tree1:job",
        is_regrade=True,
    )
    local_regrade = _grade(
        r_remote,
        HAIKU,
        0.8,
        source_agent_job_id=src_remote,
        task_id=t1,
        retained_output_ref="cas:sha256:tree1:job",
        source_evidence_digest="sha256:subtree1",
        is_regrade=True,
    )
    # Local source (retained_output_ref=None) regraded on docker and on gcpbatch.
    local_src_docker = _grade(
        r_local,
        LUNA,
        0.2,
        source_agent_job_id=src_local,
        task_id=t1,
        retained_output_ref=None,
        source_evidence_digest="sha256:subtree2",
        is_regrade=True,
    )
    local_src_batch = _grade(
        r_local,
        HAIKU,
        0.1,
        source_agent_job_id=src_local,
        task_id=t1,
        retained_output_ref=None,
        source_evidence_digest="cas:sha256:shipped2:job",
        is_regrade=True,
    )
    out = reference_agreement(
        [remote_regrade, local_regrade, local_src_docker, local_src_batch]
    )
    by_ref = {e["reference"]: e for e in out}
    [cand] = by_ref[LUNA]["candidates"]
    assert cand == {
        "judge": HAIKU,
        "runs": 2,
        "reference_positive": 1,
        "reference_negative": 1,
        "roc_auc": pytest.approx(1.0),
        "precision": pytest.approx(1.0),
        "recall": pytest.approx(1.0),
    }

    # Two remote regrades with conflicting CAS trees still do not pair.
    bad_cas = _grade(
        r_remote,
        HAIKU,
        0.8,
        source_agent_job_id=src_remote,
        task_id=t1,
        retained_output_ref=None,
        source_evidence_digest="cas:sha256:other:job",
        is_regrade=True,
    )
    assert reference_agreement([remote_regrade, bad_cas]) == []


def test_reference_agreement_excludes_digest_only_and_unproven_contract_rows():
    """Rows missing task_id, task_digest, task_version, or contract never pair."""
    r, src = uuid4(), uuid4()
    t1 = uuid4()
    digest = "sha256:" + "d" * 64
    cases = [
        # Unindexed local / deleted task: task_id is None, only task_digest set.
        (
            _grade(
                r,
                LUNA,
                0.9,
                source_agent_job_id=src,
                task_id=None,
                task_digest=digest,
                task_version=None,
                scoring_contract=None,
            ),
            _grade(
                r,
                HAIKU,
                0.8,
                source_agent_job_id=src,
                task_id=None,
                task_digest=digest,
                task_version=None,
                scoring_contract=None,
                is_regrade=True,
            ),
        ),
        # Missing task_version.
        (
            _grade(
                r,
                LUNA,
                0.9,
                source_agent_job_id=src,
                task_id=t1,
                task_version=None,
            ),
            _grade(
                r,
                HAIKU,
                0.8,
                source_agent_job_id=src,
                task_id=t1,
                task_version=None,
                is_regrade=True,
            ),
        ),
        # Unproven scoring_contract (None).
        (
            _grade(
                r,
                LUNA,
                0.9,
                source_agent_job_id=src,
                task_id=t1,
                scoring_contract=None,
            ),
            _grade(
                r,
                HAIKU,
                0.8,
                source_agent_job_id=src,
                task_id=t1,
                scoring_contract=None,
                is_regrade=True,
            ),
        ),
        # Blank task_digest.
        (
            _grade(
                r,
                LUNA,
                0.9,
                source_agent_job_id=src,
                task_id=t1,
                task_digest="   ",
            ),
            _grade(
                r,
                HAIKU,
                0.8,
                source_agent_job_id=src,
                task_id=t1,
                task_digest="   ",
                is_regrade=True,
            ),
        ),
    ]
    for left, right in cases:
        assert reference_agreement([left, right]) == []


def test_reference_agreement_excludes_errored_missing_non_finite_and_no_judge():
    """Unusable grades and `no judge` never supply labels or predictions."""
    task_id, run_id, src = uuid4(), uuid4(), uuid4()
    valid = _grade(run_id, LUNA, 0.8, source_agent_job_id=src, task_id=task_id)
    unusable = [
        _grade(
            run_id,
            HAIKU,
            0.8,
            status="errored",
            source_agent_job_id=src,
            task_id=task_id,
            is_regrade=True,
        ),
        _grade(
            run_id,
            HAIKU,
            0.8,
            status="missing",
            source_agent_job_id=src,
            task_id=task_id,
            is_regrade=True,
        ),
        _grade(
            run_id,
            HAIKU,
            None,
            source_agent_job_id=src,
            task_id=task_id,
            is_regrade=True,
        ),
        _grade(
            run_id,
            HAIKU,
            math.nan,
            source_agent_job_id=src,
            task_id=task_id,
            is_regrade=True,
        ),
        _grade(
            run_id,
            HAIKU,
            math.inf,
            source_agent_job_id=src,
            task_id=task_id,
            is_regrade=True,
        ),
        _grade(
            run_id,
            NO_JUDGE,
            0.8,
            source_agent_job_id=src,
            task_id=task_id,
            is_regrade=True,
        ),
        _grade(
            run_id,
            None,
            0.8,
            source_agent_job_id=src,
            task_id=task_id,
            is_regrade=True,
        ),
    ]
    assert reference_agreement([valid, *unusable]) == []


def test_reference_agreement_marks_zero_denominator_and_single_class_unavailable():
    """Single reference class leaves ROC-AUC None; zero TP+FN leaves recall None."""
    task_id = uuid4()
    r1, s1 = uuid4(), uuid4()
    r2, s2 = uuid4(), uuid4()
    # Both reference runs fail (< 0.5); candidate passes one, fails one.
    rows = [
        _grade(r1, LUNA, 0.1, source_agent_job_id=s1, task_id=task_id),
        _grade(
            r1, HAIKU, 0.8, source_agent_job_id=s1, task_id=task_id, is_regrade=True
        ),
        _grade(r2, LUNA, 0.4, source_agent_job_id=s2, task_id=task_id),
        _grade(
            r2, HAIKU, 0.2, source_agent_job_id=s2, task_id=task_id, is_regrade=True
        ),
    ]
    by_ref = {entry["reference"]: entry for entry in reference_agreement(rows)}
    [cand] = by_ref[LUNA]["candidates"]
    assert cand == {
        "judge": HAIKU,
        "runs": 2,
        "reference_positive": 0,
        "reference_negative": 2,
        "roc_auc": None,
        "precision": pytest.approx(0.0),
        "recall": None,
    }
    assert reference_agreement([]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["admin", "contributor"])
async def test_board_judging_compiles_for_both_roles_and_resolves_legacy_lineage(
    monkeypatch: pytest.MonkeyPatch, role: str
):
    """`visible_grades` compiles cleanly with aliased Task, and `board_judging` pairs
    legacy regrades from its rows."""
    board_id, task_id = uuid4(), uuid4()
    run1, run2, run_unindexed = uuid4(), uuid4(), uuid4()
    src1, src2, src_unindexed = uuid4(), uuid4(), uuid4()
    j1, j2, j3, j4, j5, j6 = uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    t_re1, t_re2 = uuid4(), uuid4()
    digest = "sha256:" + "c" * 64
    grade_rows = [
        # run1: original + legacy regrade (NULL source resolved via root row)
        SimpleNamespace(
            run_trial_id=run1,
            grade_trial_id=run1,
            grading_job_id=j1,
            reward=0.9,
            status="scored",
            task_id=task_id,
            task_digest=digest,
            task_version=1,
            task_row_digest=digest,
            retry_of_trial_id=None,
            source_agent_job_id=src1,
            retained_output_ref="cas:sha256:1:job",
            source_evidence_digest=None,
        ),
        SimpleNamespace(
            run_trial_id=run1,
            grade_trial_id=t_re1,
            grading_job_id=j2,
            reward=0.8,
            status="scored",
            task_id=task_id,
            task_digest=digest,
            task_version=1,
            task_row_digest=digest,
            retry_of_trial_id=run1,
            source_agent_job_id=None,
            retained_output_ref="cas:sha256:1:job",
            source_evidence_digest="cas:sha256:1:job",
        ),
        # run2: cross-lane remote (cas:) + legacy local (sha256:) without root row
        SimpleNamespace(
            run_trial_id=run2,
            grade_trial_id=t_re2,
            grading_job_id=j3,
            reward=0.2,
            status="scored",
            task_id=task_id,
            task_digest=digest,
            task_version=1,
            task_row_digest=digest,
            retry_of_trial_id=run2,
            source_agent_job_id=src2,
            retained_output_ref="cas:sha256:2:job",
            source_evidence_digest="cas:sha256:2:job",
        ),
        SimpleNamespace(
            run_trial_id=run2,
            grade_trial_id=uuid4(),
            grading_job_id=j4,
            reward=0.3,
            status="scored",
            task_id=task_id,
            task_digest=digest,
            task_version=1,
            task_row_digest=digest,
            retry_of_trial_id=run2,
            source_agent_job_id=None,
            retained_output_ref="cas:sha256:2:job",
            source_evidence_digest="sha256:local-subtree-2",
        ),
        # run_unindexed: task_id is None (digest-only); must not enter agreement pairs
        SimpleNamespace(
            run_trial_id=run_unindexed,
            grade_trial_id=run_unindexed,
            grading_job_id=j5,
            reward=0.9,
            status="scored",
            task_id=None,
            task_digest=digest,
            task_version=None,
            task_row_digest=None,
            retry_of_trial_id=None,
            source_agent_job_id=src_unindexed,
            retained_output_ref=None,
            source_evidence_digest=None,
        ),
        SimpleNamespace(
            run_trial_id=run_unindexed,
            grade_trial_id=uuid4(),
            grading_job_id=j6,
            reward=0.1,
            status="scored",
            task_id=None,
            task_digest=digest,
            task_version=None,
            task_row_digest=None,
            retry_of_trial_id=run_unindexed,
            source_agent_job_id=src_unindexed,
            retained_output_ref=None,
            source_evidence_digest="sha256:local-unindexed",
        ),
    ]
    executed = []

    async def fake_execute(stmt):
        """Compile each statement with PostgreSQL dialect and return canned rows."""
        stmt.compile(dialect=postgresql.dialect())
        executed.append(stmt)
        if len(executed) == 1:
            return SimpleNamespace(all=lambda: grade_rows)
        if len(executed) == 2:
            # Legacy root source lookup for run2
            return [(run2, src2, None)]
        return [(run1, "cfg1"), (run2, "cfg1")]

    session = SimpleNamespace(
        execute=AsyncMock(side_effect=fake_execute),
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: ["cfg1"])),
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_judging.judge_selectors_for_jobs",
        AsyncMock(
            return_value={
                j1: JudgeSelectorsRead(backend="codex", model="gpt-6-luna"),
                j2: JudgeSelectorsRead(backend="claude-code", model="claude-haiku-5-5"),
                j3: JudgeSelectorsRead(backend="codex", model="gpt-6-luna"),
                j4: JudgeSelectorsRead(backend="claude-code", model="claude-haiku-5-5"),
                j5: JudgeSelectorsRead(backend="codex", model="gpt-6-luna"),
                j6: JudgeSelectorsRead(backend="claude-code", model="claude-haiku-5-5"),
            }
        ),
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_judging.reward_rows",
        AsyncMock(return_value={task_id: DEFAULT_ROW}),
    )
    grades = await visible_grades(
        session, Principal(user_id="u1", role=role), [run1, run2]
    )
    out = await board_judging(session, board_id, grades)
    by_ref = {entry["reference"]: entry for entry in out["reference_agreement"]}
    [cand] = by_ref[COUNTED_LUNA]["candidates"]
    assert cand == {
        "judge": COUNTED_HAIKU,
        "runs": 2,
        "reference_positive": 1,
        "reference_negative": 1,
        "roc_auc": pytest.approx(1.0),
        "precision": pytest.approx(1.0),
        "recall": pytest.approx(1.0),
    }
