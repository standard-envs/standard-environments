"""Postgres aggregates behind the Analyze board, over the trials a leaderboard group
counts; the `BASE` queries share one set of binds, the others bind trial ids alone."""

from ge_api.services.agent_receipts import EARLIER_RECEIPT_TEXT
from ge_api.services.evaluation_config_lineage import LEVEL_SEPARATOR
from ge_api.services.metric_registry import REWARD_PREFIX, STORED_METRICS
from ge_api.services.trace_tool_metrics import TOOL_CLASS_NAMES
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    provider_for_harness,
    seat_harnesses,
)

#: Counted trials' (config, task `org/name`, key, value) rows, then per-task cells:
#: values from scored trials, `agent_failure` from agent failures too; void, grading and
#: platform failures from none. One a retry replaced (not `eligible`) is no measure.
RAW = """
WITH {MEMBERS},
o AS (
  SELECT m.config, t.failure_class AS fclass, t.* FROM m
    JOIN trial_outcomes t ON t.trial_id = m.trial_id),
counted AS (
  SELECT * FROM o WHERE o.outcome_class <> 'void'
    AND (o.outcome_class <> 'failed' OR COALESCE(o.fclass, 'agent') = 'agent')),
raw AS (
  SELECT o.config, o.task_org || '/' || o.task_name AS task, 'reward' AS key,
         o.score_reward AS value,
         o.trial_id
    FROM o WHERE o.outcome_class = 'scored' AND o.eligible
     AND o.score_reward IS NOT NULL{ONLY_REWARD}
  UNION ALL
  SELECT c.config, c.task_org || '/' || c.task_name, 'agent_failure',
         CASE WHEN c.outcome_class = 'failed' THEN 1 ELSE 0 END, c.trial_id
    FROM counted c WHERE c.outcome_class IN ('scored', 'failed'){ONLY_FAILURE}
  UNION ALL
  -- A regrade's run metrics are its run's (`root_trial_id`); graded ones its own.
  SELECT c.config, c.task_org || '/' || c.task_name, x.metric_key, x.value, c.trial_id
    FROM counted c JOIN trial_metric_values x
      ON x.trial_id IN (c.trial_id, c.root_trial_id) AND x.complete
     AND x.trial_id = CASE WHEN x.metric_key = ANY(CAST(:run_keys AS text[]))
                           THEN c.root_trial_id ELSE c.trial_id END
     -- Only registry keys and reward dimensions are measures: not the projector's
     -- inputs, nor a key the registry dropped whose rows are still stored (STA-110).
     AND (x.metric_key IN ({MEASURES})
          OR starts_with(x.metric_key, '{REWARD_PREFIX}')){ONLY_METRIC}
     -- Review, PR 4328. No `score_reward` test here or in `TASKS`: a run scored without
     -- one still has its cost, tokens and time, which that test would drop, and no
     -- eligible scored outcome on production lacks one (2026-12-22).
   WHERE c.outcome_class = 'scored' AND c.eligible)
"""

#: The counted trials as three bound arrays, the page's own selection.
MEMBERS_FROM_ARRAYS = """m(config, trial_id) AS (
  SELECT * FROM unnest(CAST(:configs AS text[]), CAST(:trials AS uuid[])))"""


#: The slot limiting each `RAW` branch to the keys bound as `:keys`; an unkeyed read
#: fills each slot with an empty string.
_ONLY = {
    "{ONLY_REWARD}": " AND 'reward' = ANY(CAST(:keys AS text[]))",
    "{ONLY_FAILURE}": " AND 'agent_failure' = ANY(CAST(:keys AS text[]))",
    "{ONLY_METRIC}": " AND x.metric_key = ANY(CAST(:keys AS text[]))",
}


#: The registry's stored keys, quoted for `RAW`'s `IN` list.
_MEASURES = ", ".join(f"'{m.key}'" for m in STORED_METRICS)


def _filled(body: str, members: str, keyed: bool = False) -> str:
    """*body* over this member source, with the registry's measure keys named; *keyed*
    reads only the keys bound as `:keys`."""
    for slot, limit in _ONLY.items():
        body = body.replace(slot, limit if keyed else "")
    return (
        body.replace("{MEMBERS}", members)
        .replace("{MEASURES}", _MEASURES)
        .replace("{REWARD_PREFIX}", REWARD_PREFIX)
    )


#: The board-wide part: which reward-dimension keys the run groups' task coverage keeps,
#: then the per-task cells of the kept keys.
SPANS = """
, -- A reward dimension's key stays only when a run group has it on two or more tasks,
-- or on every task the board covers; one graded on one case compares no run groups.
-- Review finding (PR 1251, count covered tasks from all outcomes) does not hold: void
-- and platform-failed attempts never enter a board's trials, so each task the board
-- lists has a `raw` row and this count is the task list's.
spans AS (
  SELECT key FROM (
    SELECT config, key, count(DISTINCT task) AS tasks FROM raw GROUP BY config, key) s
   GROUP BY key
  HAVING max(tasks) >= LEAST(2, (SELECT count(DISTINCT task) FROM raw))),
v AS (
  SELECT * FROM raw
   WHERE key IN (SELECT key FROM spans) OR NOT starts_with(raw.key, :reward)),
cells AS (
  SELECT config, task, key, avg(value) AS mean, count(*) AS n, min(value) AS lo,
         max(value) AS hi, stddev_samp(value) AS sd
    FROM v GROUP BY config, task, key)
"""

#: Cells before the reward-dimension rule, as the stored cells table holds them.
STORED_CELLS = """
, cells AS (
  SELECT config, task, key, avg(value) AS mean, count(*) AS n, min(value) AS lo,
         max(value) AS hi, stddev_samp(value) AS sd
    FROM raw GROUP BY config, task, key)
SELECT config, task, key, mean, n, lo, hi, sd FROM cells
"""

BASE = _filled(RAW, MEMBERS_FROM_ARRAYS) + _filled(SPANS, MEMBERS_FROM_ARRAYS)
#: `BASE` reading only the keys bound as `:keys`, for a part that carries a few.
KEYED_BASE = _filled(RAW, MEMBERS_FROM_ARRAYS, keyed=True) + _filled(
    SPANS, MEMBERS_FROM_ARRAYS, keyed=True
)

_CELLS = """
SELECT config, task, key, mean, n, lo, hi, sd FROM cells ORDER BY key, config, task
"""
#: Configuration × task × metric: mean, count, range and spread of the task's trials.
CELLS = BASE + _CELLS

#: `CELLS` for the reward key only, without the joins the other measures need.
REWARD_CELLS = f"""
WITH {MEMBERS_FROM_ARRAYS}
SELECT m.config, o.task_org || '/' || o.task_name AS task, 'reward' AS key,
       avg(o.score_reward) AS mean
  FROM m JOIN trial_outcomes o ON o.trial_id = m.trial_id
 WHERE o.outcome_class = 'scored' AND o.eligible AND o.score_reward IS NOT NULL
 GROUP BY 1, 2
"""

#: Every counted trial value, for the statistics that need trials, not means.
TRIALS = (
    BASE
    + """
SELECT config, task, key, value, trial_id::text AS trial FROM v
 ORDER BY config, task, key
"""
)

_AGG = """
, agg AS (
  SELECT config, key,
         CASE WHEN key = ANY(CAST(:medians AS text[]))
              THEN percentile_cont(0.5) WITHIN GROUP (ORDER BY mean)
              ELSE avg(mean) END AS value,
         avg(mean) AS mean, stddev_samp(mean) AS sd, count(*) AS n,
         percentile_cont(0.25) WITHIN GROUP (ORDER BY mean) AS q1,
         percentile_cont(0.5) WITHIN GROUP (ORDER BY mean) AS median,
         percentile_cont(0.75) WITHIN GROUP (ORDER BY mean) AS q3,
         min(mean) AS lo, max(mean) AS hi, sum(n) AS attempts
    FROM cells GROUP BY config, key)
"""
_CONFIGS = (
    _AGG
    + """SELECT * FROM agg ORDER BY key, config
"""
)
#: Configuration × metric over task means, `value` by the registry's aggregate;
#: `analyze_stats` adds the t interval of a mean.
CONFIGS = BASE + _CONFIGS
#: `CELLS` and `CONFIGS` of the bound `:keys` as one statement, two JSON arrays, so
#: the trials are read once: a CTE that two subqueries read is computed once.
KEYED_MEASURES = (
    KEYED_BASE
    + _AGG
    + """SELECT
  (SELECT coalesce(json_agg(c ORDER BY c.key, c.config, c.task), '[]')
     FROM (SELECT config, task, key, mean, n, lo, hi, sd FROM cells) c) AS cells,
  (SELECT coalesce(json_agg(a ORDER BY a.key, a.config), '[]') FROM agg a) AS configs
"""
)

# Review finding (PR 1174, cap configurations before pairing) does not hold: pairs grow
# with the square of a group's configurations, but no group's cost is measured as a
# problem, and this repo adds a cap only for a measured one.
#: Ordered configuration pairs: shared tasks, wins by the metric's direction (lower for
#: `:lower`), ties and the mean gap; a pair is joined once and its other order mirrored.
PAIRS = (
    BASE
    + """
, d AS (
  SELECT a.key, a.config AS a, b.config AS b, a.mean - b.mean AS diff,
         CASE WHEN a.key = ANY(CAST(:lower AS text[])) THEN b.mean - a.mean
              ELSE a.mean - b.mean END AS gain
    FROM cells a JOIN cells b
      ON a.key = b.key AND a.task = b.task AND a.config < b.config
   WHERE a.key IN ('reward', 'cost_usd', 'wall_seconds')
     -- A pair inside the compared set counts its shared tasks, as its tested gap does.
     AND (a.task = ANY(CAST(:shared AS text[]))
          OR NOT (a.config = ANY(CAST(:compared AS text[]))
                  AND b.config = ANY(CAST(:compared AS text[]))))),
agg AS (
  SELECT key, a, b, count(*) AS shared, avg(diff) AS delta, stddev_samp(diff) AS sd,
         count(*) FILTER (WHERE gain > 0) AS a_wins,
         count(*) FILTER (WHERE gain = 0) AS ties,
         count(*) FILTER (WHERE gain < 0) AS b_wins
    FROM d GROUP BY key, a, b),
ordered AS (
  SELECT key, a, b, shared, delta, sd, a_wins, ties, b_wins FROM agg
  UNION ALL
  SELECT key, b, a, shared, 0 - delta, sd, b_wins, ties, a_wins FROM agg)
SELECT * FROM ordered ORDER BY key, a, b
"""
)

#: Trials and tasks per configuration by outcome class and failure class.
OUTCOMES = (
    BASE
    + """
SELECT config, outcome_class, coalesce(fclass, '') AS fclass, no_answer, refusal,
       count(*) AS trials, count(DISTINCT task_org || '/' || task_name) AS tasks
  FROM o
 -- A regrade runs no agent: one that failed is no attempt of its own (STA-1518).
 WHERE o.trial_id = o.root_trial_id OR o.outcome_class NOT IN ('failed', 'void')
 GROUP BY 1, 2, 3, 4, 5 ORDER BY 1, 2
"""
)

#: Each measure's tasks every compared configuration recorded it on, which its field
#: reads beside the shared tasks, so a task some of them only failed keeps the failures.
RECORDED = """
, recorded AS (
  SELECT task, key FROM cells WHERE config = ANY(CAST(:compared AS text[]))
   GROUP BY task, key
  HAVING count(DISTINCT config) = cardinality(CAST(:compared AS text[])))"""

#: Task × metric across the compared configurations on their shared tasks and on each
#: measure's `RECORDED` tasks: quartiles and range.
TASK_FIELD = (
    BASE
    + RECORDED
    + """
SELECT task, key, count(*) AS n, avg(mean) AS mean, stddev_samp(mean) AS sd,
       min(mean) AS lo,
       percentile_cont(0.25) WITHIN GROUP (ORDER BY mean) AS q1,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY mean) AS median,
       percentile_cont(0.75) WITHIN GROUP (ORDER BY mean) AS q3, max(mean) AS hi
  FROM cells WHERE config = ANY(CAST(:compared AS text[]))
   AND (task = ANY(CAST(:shared AS text[])) OR (task, key) IN (SELECT * FROM recorded))
 GROUP BY task, key ORDER BY key, task
"""
)

#: Metric across the compared configurations' values on their shared tasks and each
#: measure's `RECORDED` tasks: quartiles and range.
METRIC_FIELD = (
    BASE
    + RECORDED
    + """
, cm AS (
  SELECT config, key,
         CASE WHEN key = ANY(CAST(:medians AS text[]))
              THEN percentile_cont(0.5) WITHIN GROUP (ORDER BY mean)
              ELSE avg(mean) END AS mean FROM cells
   WHERE config = ANY(CAST(:compared AS text[]))
     AND (task = ANY(CAST(:shared AS text[]))
          OR (task, key) IN (SELECT * FROM recorded))
   GROUP BY config, key)
SELECT key, count(*) AS n, min(mean) AS lo,
       percentile_cont(0.25) WITHIN GROUP (ORDER BY mean) AS q1,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY mean) AS median,
       percentile_cont(0.75) WITHIN GROUP (ORDER BY mean) AS q3, max(mean) AS hi
  FROM cm GROUP BY key ORDER BY key
"""
)

#: Each task's grader reward dimensions before the measure rule, which name its grader
#: when pairing graders even where the board keeps none of them.
DIMENSIONS = (
    BASE
    + """
SELECT task, array_agg(DISTINCT substr(key, length(:reward) + 1)) AS dimensions
  FROM raw WHERE starts_with(key, :reward) AND value IS NOT NULL GROUP BY task
"""
)

#: Each counted task's family, promoted case key, and workflow-capability flags;
#: a family whose scored versions name different cases (or some none) has no case.
TASKS = """
SELECT o.task_org || '/' || o.task_name AS task, o.task_org, o.task_name,
       CASE WHEN count(DISTINCT t.case_key) FILTER (WHERE o.scored) = 1
             AND bool_and(t.case_key IS NOT NULL) FILTER (WHERE o.scored)
            THEN min(t.case_key) FILTER (WHERE o.scored) END AS case_key,
       bool_or(COALESCE(t.runtime_has_explicit_steps, false)
               OR 'multi-step' = ANY(t.tags)) AS has_steps,
       bool_or('team-harness' = ANY(t.tags)
               OR 'start-sh' = ANY(t.tags)) AS has_team_tag
  FROM (SELECT *, outcome_class = 'scored' AND eligible AS scored FROM trial_outcomes
         WHERE trial_id = ANY(CAST(:trials AS uuid[]))) o
  JOIN tasks t ON t.task_id = o.task_id
 GROUP BY 1, 2, 3 ORDER BY 1
"""

#: Configuration × task × harness × tool name, and × MCP server: calls over the scored
#: trials with a read trace (a code-mode script's calls unpacked, `inner_tools`), trials
#: that made one, the task's `read` traces, the configuration's `traced` and `tasks`.
TOOL_NAMES = _filled(
    """
WITH {MEMBERS},
p AS (
  SELECT m.config, o.task_org || '/' || o.task_name AS task, tr.agent_name AS harness,
         -- Not a join by task: a generic plan looped over one, past 12 s for 6,406
         -- trials (production, 2026-12-22).
         count(*) OVER (PARTITION BY m.config, o.task_org, o.task_name) AS read,
         x.document->'mcp_servers' AS servers,
         COALESCE(NULLIF(x.document->'inner_tools', '{}'::jsonb), x.document->'tools')
           AS tools
    FROM m JOIN trial_outcomes o ON o.trial_id = m.trial_id
    -- The counted trial's trace, not root_trial_id's (Greptile, #1458): all 35
    -- counted regrades on the 2026-11-04 production copy are traced, with their
    -- run's exact tool counts.
    JOIN trials tr ON tr.trial_id = m.trial_id
    JOIN trial_metric_projections x ON x.trial_id = m.trial_id
   WHERE o.outcome_class = 'scored' AND o.eligible
     AND x.document->>'trace_status' = 'available'),
traced AS (
  SELECT config, count(DISTINCT task) AS tasks, count(*) AS traced
    FROM p GROUP BY config),
k AS (
  SELECT p.config, p.task, p.read, p.harness, 'tool' AS kind, e.name, e.n FROM p
   CROSS JOIN LATERAL jsonb_each_text(
     CASE WHEN jsonb_typeof(p.tools) = 'object' THEN p.tools END) AS e(name, n)
  UNION ALL
  SELECT p.config, p.task, p.read, p.harness, 'server', e.name, e.n FROM p
   CROSS JOIN LATERAL jsonb_each_text(
     CASE WHEN jsonb_typeof(p.servers) = 'object' THEN p.servers END) AS e(name, n))
SELECT k.config, k.task, k.harness, k.kind, k.name, sum(k.n::numeric) AS calls,
       count(*) AS trials, min(k.read) AS read, min(traced.tasks) AS tasks,
       min(traced.traced) AS traced
  FROM k JOIN traced USING (config)
 GROUP BY k.config, k.harness, k.kind, k.name, k.task
 ORDER BY k.config, k.harness, k.kind, k.name, k.task
""",
    MEMBERS_FROM_ARRAYS,
)

#: Configuration × task × usage key: what earlier attempts spent, each once: receipts of
#: retried ones and `:again_trials`; one that recorded no usage gives a row with no key.
RETRIED = (
    BASE
    + """
, earlier AS (
  SELECT DISTINCT c.config, c.task_org || '/' || c.task_name AS task,
         CAST(e->>'receipt_trial_id' AS uuid) AS receipt
    FROM counted c JOIN trial_outcomes r ON r.trial_id = c.root_trial_id
   CROSS JOIN LATERAL jsonb_array_elements(
         COALESCE(r.usage->'usage_receipts', '[]')) e
   WHERE c.outcome_class = 'scored' AND c.eligible
     AND {EARLIER}
  UNION
  SELECT o.config, o.task_org || '/' || o.task_name, o.trial_id
    FROM o JOIN unnest(CAST(:again_configs AS text[]), CAST(:again_trials AS uuid[]))
           AS again(config, trial_id) USING (config, trial_id))
SELECT e.config, e.task, x.metric_key AS key, sum(x.value) AS spent
  FROM earlier e LEFT JOIN trial_metric_values x
    ON x.trial_id = e.receipt AND x.complete
   AND x.metric_key = ANY(CAST(:usage AS text[]))
 GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
""".replace("{EARLIER}", EARLIER_RECEIPT_TEXT)
)

#: Each descriptive table of the board document and the query that fills it.
DESCRIPTIVE = (
    ("cells", CELLS),
    ("configs", CONFIGS),
    ("pairs", PAIRS),
    ("outcomes", OUTCOMES),
    ("task_field", TASK_FIELD),
    ("metric_field", METRIC_FIELD),
)

#: Counted team/multi-step outcomes deduplicated per `(config, root_trial_id)`;
#: joins run facts on `root_trial_id` (ADR-0067) and drops voids and failed regrades.
_TEAM_OUTCOMES = """
m(config, trial_id) AS MATERIALIZED (
  SELECT * FROM unnest(CAST(:configs AS text[]), CAST(:trials AS uuid[]))
),
o AS MATERIALIZED (
  SELECT DISTINCT ON (m.config, t.root_trial_id)
         m.config, t.trial_id, t.root_trial_id,
         t.task_org || '/' || t.task_name AS task,
         t.task_version,
         t.outcome_class,
         t.eligible,
         t.score_reward
    FROM m
    JOIN trial_outcomes t ON t.trial_id = m.trial_id
   WHERE t.outcome_class IN ('scored', 'failed')
     AND (t.outcome_class <> 'failed' OR COALESCE(t.failure_class, 'agent') = 'agent')
     AND (t.outcome_class = 'failed' OR t.eligible)
     AND (t.trial_id = t.root_trial_id OR t.outcome_class <> 'failed')
   ORDER BY m.config, t.root_trial_id,
            (t.outcome_class = 'scored') DESC,
            (t.trial_id <> t.root_trial_id) DESC,
            t.finished_at DESC NULLS LAST,
            t.trial_id DESC
)
"""

#: Max label-map bytes kept for seats and roles (2026-12-29: PG 18.7 500×256 KiB bound).
MAX_ROLE_LABEL_BYTES = 1024
#: Max uncompressed bytes for `trial_team_members` text columns before grouping
#: (2026-12-29: measured PG 18.7 500×256 KiB TOAST bound).
MAX_TEAM_TEXT_BYTES = 256
#: 2026-12-29: even 32 compressed seats returned 16.3 MB of role rows.
#: Bound both the identity fields and the number of groups.
MAX_TEAM_ROLE_GROUPS = 200
#: Max distinct seats kept per config in `TEAM_SEATS`
#: (2026-12-29: measured PG 18.7 500×1,000 seat bound).
MAX_CONFIG_SEATS = 100
#: Max `trial_team_members` rows sampled per config for seats and roles
#: (2026-12-29: measured PG 18.7 pre-GROUP BY scan bound).
MAX_CONFIG_SEAT_SCAN = 4_000
#: Max board-wide `trial_team_members` rows sampled for seats and roles
#: (2026-12-29: measured PG 18.7 pre-GROUP BY board scan bound).
MAX_BOARD_SEAT_SCAN = 64_000
#: Max board-wide `(config, trial, seat)` rows per seat or role join
#: (2026-12-30: measured PG 18.7 32×500×100 final-join bound).
MAX_BOARD_SEAT_ROWS = 160_000
#: Max board-wide `(config, seat_name)` rows kept in `TEAM_SEAT_TASKS`
#: (2026-12-29: measured PG 18.7 32×500×100 board-wide bound).
MAX_BOARD_SEAT_TASK_SEATS = 256
#: Max board-wide `(config, task, seat)` cells in `TEAM_SEAT_TASKS`
#: (2026-12-29: measured PG 18.7 32×500×100 board-wide bound).
MAX_BOARD_SEAT_TASK_CELLS = 32_000
#: Max uncompressed `trial_actor_metric_projections.document` bytes read in
#: `TEAM_SEATS` (2026-12-29: measured PG 18.7 inline bound, zero TOAST detoast).
MAX_ACTOR_DOCUMENT_BYTES = 2048
_SMALL_LABEL = (
    "pg_column_compression(tm.labels) IS NULL "
    f"AND pg_column_size(tm.labels) <= {MAX_ROLE_LABEL_BYTES}"
)
_BOUNDED_LABELS = f"CASE WHEN {_SMALL_LABEL} THEN tm.labels ELSE '{{}}'::jsonb END"
_SMALL_ACTOR_DOC = (
    "pg_column_compression(am.document) IS NULL "
    f"AND pg_column_size(am.document) <= {MAX_ACTOR_DOCUMENT_BYTES}"
)


def _doc_field(expr: str) -> str:
    """Dereference `am.document` only when inline and <= MAX_ACTOR_DOCUMENT_BYTES."""
    return f"(CASE WHEN {_SMALL_ACTOR_DOC} THEN {expr} END)"


def _text_ok(col: str) -> str:
    """O(1) predicate verifying text is uncompressed and <= MAX_TEAM_TEXT_BYTES."""
    return (
        f"pg_column_compression({col}) IS NULL "
        f"AND pg_column_size({col}) <= {MAX_TEAM_TEXT_BYTES}"
    )


def _bounded_text(col: str) -> str:
    """Reject TOAST-compressed or >MAX_TEAM_TEXT_BYTES text in O(1) before grouping."""
    return f"CASE WHEN {_text_ok(col)} THEN {col} END"


def _cli_harness_sql(cli_expr: str, model_expr: str) -> str:
    """SQL equivalent of `seat_harness(cli, model)` from the harness registry."""
    by_prog: dict[str, list[str]] = {}
    for harness, row in PINNED_HARNESS_PROVIDER_SUPPORT.items():
        for prog in row.programs:
            if prog not in PINNED_HARNESS_PROVIDER_SUPPORT:
                by_prog.setdefault(prog, []).append(harness)
    maker = f"split_part(split_part(COALESCE({model_expr}, ''), '/', 1), '-', 1)"
    clauses: list[str] = []
    for prog, harnesses in sorted(by_prog.items()):
        default = seat_harnesses(prog, None)[0]
        if len(harnesses) > 1:
            for h in harnesses:
                if h == default:
                    continue
                own = provider_for_harness(h)
                prefixes = (
                    sorted({p for p in (own.id, own.harbor_model_prefix) if p})
                    if own
                    else []
                )
                if prefixes:
                    quoted = ", ".join(f"'{p}'" for p in prefixes)
                    clauses.append(
                        f"WHEN {cli_expr} = '{prog}' AND {maker} IN ({quoted})"
                        f" THEN '{h}'"
                    )
        clauses.append(f"WHEN {cli_expr} = '{prog}' THEN '{default}'")
    return f"CASE {' '.join(clauses)} ELSE {cli_expr} END"


def _nonempty_o1(col: str) -> str:
    """O(1) non-empty check using CASE so Postgres never detoasts oversized text."""
    return (
        f"(CASE WHEN {col} IS NULL THEN false "
        f"WHEN {_text_ok(col)} THEN {col} <> '' ELSE true END)"
    )


def _oversized_pair(planned: str, observed: str, p: str, obs: str) -> str:
    """Whether both sides are non-empty and at least one exceeds O(1) text bounds."""
    return (
        f"({_nonempty_o1(planned)} AND {_nonempty_o1(observed)} "
        f"AND ({p} IS NULL OR {obs} IS NULL))"
    )


def _seat_drifted_sql() -> tuple[str, str]:
    """SQL `(proven_drift, unknown_drift)` mirroring `seat_drifted` in O(1)."""
    pc = f"NULLIF({_bounded_text('tm.planned_cli')}, '')"
    oc = f"NULLIF({_bounded_text('tm.observed_cli')}, '')"
    pm = f"NULLIF({_bounded_text('tm.planned_model')}, '')"
    om = f"NULLIF({_bounded_text('tm.observed_model')}, '')"
    pr = f"NULLIF({_bounded_text('tm.planned_reasoning')}, '')"
    or_ = f"NULLIF({_bounded_text('tm.observed_reasoning')}, '')"
    p_harness = _cli_harness_sql(pc, f"COALESCE({pm}, {om})")
    o_harness = _cli_harness_sql(oc, f"COALESCE({om}, {pm})")
    p_suffix = (
        f"CASE WHEN strpos({pm}, '/') > 0"
        f" THEN substr({pm}, strpos({pm}, '/') + 1) ELSE '' END"
    )
    o_suffix = (
        f"CASE WHEN strpos({om}, '/') > 0"
        f" THEN substr({om}, strpos({om}, '/') + 1) ELSE '' END"
    )
    sep = LEVEL_SEPARATOR.replace("'", "''")
    proven = " OR ".join(
        (
            f"({pc} IS NOT NULL AND {oc} IS NOT NULL AND {p_harness} <> {o_harness})",
            f"({pm} IS NOT NULL AND {om} IS NOT NULL AND {pm} <> {om}"
            f" AND {p_suffix} <> {om} AND {o_suffix} <> {pm})",
            f"({pr} IS NOT NULL AND {or_} IS NOT NULL"
            f" AND NOT (string_to_array({pr}, '{sep}')"
            f" @> string_to_array({or_}, '{sep}')))",
        )
    )
    unknown = " OR ".join(
        (
            _oversized_pair("tm.planned_cli", "tm.observed_cli", pc, oc),
            _oversized_pair("tm.planned_model", "tm.observed_model", pm, om),
            _oversized_pair("tm.planned_reasoning", "tm.observed_reasoning", pr, or_),
        )
    )
    return proven, unknown


_DRIFT_PROVEN, _DRIFT_UNKNOWN = _seat_drifted_sql()


def _top_config_seats(*, for_roles: bool) -> str:
    """Share scan and join budgets while limiting displayed seats independently."""
    display_limit = "" if for_roles else f"WHERE r.rn <= {MAX_CONFIG_SEATS}"
    return f"""
cfg_trials AS MATERIALIZED (
  SELECT config, array_agg(root_trial_id ORDER BY root_trial_id) AS trial_ids,
         count(*) AS cfg_trials
    FROM o GROUP BY config
),
config_seat_budget AS MATERIALIZED (
  SELECT LEAST({MAX_CONFIG_SEAT_SCAN},
               {MAX_BOARD_SEAT_SCAN} / GREATEST(count(*)::integer, 1))
         AS max_scan FROM cfg_trials
),
config_seat_sample AS (
  SELECT ct.config, s.seat_name
    FROM cfg_trials ct
    CROSS JOIN config_seat_budget cb
    CROSS JOIN LATERAL (
      SELECT tm.seat_name
        FROM trial_team_members tm
       WHERE tm.trial_id = ANY(ct.trial_ids) AND {_text_ok("tm.seat_name")}
       ORDER BY tm.trial_id, tm.seat_name
       LIMIT cb.max_scan
    ) s
),
top_seats AS MATERIALIZED (
  SELECT config, seat_name
    FROM (
      SELECT r.config, r.seat_name,
             sum(c.cfg_trials) OVER (
               ORDER BY r.rn, r.config COLLATE "C", r.seat_name COLLATE "C"
             ) AS cum_rows
        FROM (
          SELECT config, seat_name,
                 row_number() OVER (
                   PARTITION BY config ORDER BY count(*) DESC, seat_name COLLATE "C"
                 ) AS rn
            FROM config_seat_sample GROUP BY config, seat_name
        ) r
        JOIN cfg_trials c ON c.config = r.config
       {display_limit}
    ) budgeted
   WHERE cum_rows <= {MAX_BOARD_SEAT_ROWS}
)"""


def _single_val(col: str) -> str:
    """Return a seat text column only when all non-null values are bounded and agree."""
    out = col.split(".", 1)[-1]
    val = _bounded_text(col)
    ok = f"bool_and({col} IS NULL OR ({_text_ok(col)}))"
    return f"CASE WHEN {ok} AND min({val}) = max({val}) THEN min({val}) END AS {out}"


def _tc_val(name: str) -> str:
    """Inline-guarded numeric tool-class count from `am.document->'tool_classes'`."""
    return _doc_field(f"(am.document->'tool_classes'->>'{name}')::double precision")


def _doc_metric(key: str, field: str = "value") -> str:
    """Inline-guarded numeric metric field from `am.document->'metrics'`."""
    return _doc_field(
        f"NULLIF(am.document->'metrics'->'{key}'->>'{field}', '')::double precision"
    )


_TC_TOTAL = " + ".join(f"COALESCE({_tc_val(name)}, 0)" for name in TOOL_CLASS_NAMES)
_TC_SHARES = ",\n       ".join(
    f"avg(COALESCE({_tc_val(name)}, 0) / NULLIF({_TC_TOTAL}, 0))"
    f" FILTER (WHERE o.outcome_class = 'scored' AND {_TC_TOTAL} > 0) AS share_{name}"
    for name in TOOL_CLASS_NAMES
)


_SCORED = "FILTER (WHERE o.outcome_class = 'scored')"
_TOK_IN = "COALESCE(am.n_input_tokens, tm.n_input_tokens)"
_TOK_CA = "COALESCE(am.n_cache_tokens, tm.n_cache_tokens)"
_TOK_OUT = "COALESCE(am.n_output_tokens, tm.n_output_tokens)"
_LIFE_SQL = ",\n       ".join(
    f"count(*) FILTER (WHERE tm.lifecycle_status = '{s}') AS {s}"
    for s in (
        "completed",
        "unassigned",
        "startup_failed",
        "errored",
        "timed_out",
        "unknown",
    )
)
_TASK_ARR_COLS = (
    "n",
    "cost_usd",
    "estimated_cost_usd",
    "input_tokens",
    "output_tokens",
    "agent_seconds",
    "ttft_p50_ms",
    "tool_calls",
    "assigned_rate",
    "seat_score",
    "seat_scored_count",
    "seat_used_ungraded_count",
    "seat_not_used_count",
    "seat_unknown_count",
    "seat_conflict_count",
)
_TASK_ARR_SQL = ",\n       ".join(
    f'array_agg({c} ORDER BY task COLLATE "C") AS {c}_arr' for c in _TASK_ARR_COLS
)
#: Two-valued NULL-safe predicates matching `seat_grade_resolution.py` precedence.
_SG_OK = "COALESCE(sgr.status = 'ok', false)"
_SG_FINITE = (
    "COALESCE(sg.score > '-Infinity'::float8 AND sg.score < 'Infinity'::float8, false)"
)
_SG_USED = "COALESCE(tm.activity_state = 'used', false)"
_SG_NOT_USED = "COALESCE(tm.activity_state = 'not_used', false)"
_SG_SCORED = (
    f"({_SG_USED} AND {_SG_OK} AND NOT COALESCE(sg.grader_not_used, false)"
    f" AND {_SG_FINITE})"
)
_SG_CONFLICT = f"({_SG_USED} AND {_SG_OK} AND COALESCE(sg.grader_not_used, false))"
_SG_USED_UNGRADED = f"({_SG_USED} AND NOT {_SG_SCORED} AND NOT {_SG_CONFLICT})"
_SG_UNKNOWN = f"(NOT {_SG_USED} AND NOT {_SG_NOT_USED})"
_ERR_COV = _doc_metric("tool_errors", "covered")
_KNOWN_DOC = _doc_metric("known_cost_usd")
_MCP_USED = _doc_metric("mcp_servers_used")


def _sf(cond: str) -> str:
    """Scored-trial SQL aggregate filter with an extra condition."""
    return f"FILTER (WHERE o.outcome_class = 'scored' AND {cond})"


def _med(col: str) -> str:
    """Scored-trial median SQL expression for *col*."""
    filt = _sf(f"{col} IS NOT NULL")
    return f"percentile_cont(0.5) WITHIN GROUP (ORDER BY {col}) {filt}"


def _actor_metrics(*, step: bool) -> str:
    """Share the actor measures, using whole-seat token fallbacks only for seats."""

    def trials(column: str) -> str:
        """An overflow bucket may have several measurements from the same trial."""
        if step:
            return f"count(DISTINCT o.trial_id) FILTER (WHERE am.{column} IS NOT NULL)"
        return f"count(am.{column}) FILTER (WHERE o.outcome_class = 'scored')"

    trial = "DISTINCT o.trial_id" if step else "*"
    input_tokens = "am.n_input_tokens" if step else _TOK_IN
    cache_tokens = "am.n_cache_tokens" if step else _TOK_CA
    output_tokens = "am.n_output_tokens" if step else _TOK_OUT
    return f"""
       avg(am.turns) {_SCORED} AS turns_mean,
       avg(am.llm_calls) {_SCORED} AS llm_calls_mean,
       avg(am.truncated_turns) {_SCORED} AS truncated_turns_mean,
       avg({input_tokens}) {_SCORED} AS input_tokens_mean,
       avg({cache_tokens}) {_SCORED} AS cached_tokens_mean,
       avg(am.n_cache_write_tokens) {_SCORED} AS cache_write_tokens_mean,
       avg({output_tokens}) {_SCORED} AS output_tokens_mean,
       avg(am.n_reasoning_tokens) {_SCORED} AS reasoning_tokens_mean,
       avg(GREATEST({input_tokens} - {cache_tokens}, 0))
         {_sf(f"{input_tokens} IS NOT NULL AND {cache_tokens} IS NOT NULL")}
         AS uncached_input_tokens_mean,
       avg({cache_tokens}::double precision / {input_tokens})
         {_sf(f"{input_tokens} > 0 AND {cache_tokens} IS NOT NULL")} AS cache_hit_rate,
       avg(am.n_reasoning_tokens::double precision / {output_tokens})
         {_sf(f"{output_tokens} > 0 AND am.n_reasoning_tokens IS NOT NULL")}
         AS thinking_share,
       avg(am.cost_usd) {_SCORED} AS cost_usd_mean,
       sum(am.cost_usd) {_SCORED} AS cost_usd_total,
       {trials("cost_usd")} AS cost_priced_trials,
       avg(am.estimated_cost_usd) {_SCORED} AS estimated_cost_usd_mean,
       sum(am.estimated_cost_usd) {_SCORED} AS estimated_cost_usd_total,
       {trials("estimated_cost_usd")} AS estimated_cost_trials,
       count({trial})
         {_sf("(am.cost_usd IS NOT NULL OR am.estimated_cost_usd IS NOT NULL)")}
         AS known_cost_trials,
       count({trial}) {_sf("am.total_calls IS NULL")} AS unmeasured_call_trials,
       avg(COALESCE(am.cost_usd, am.estimated_cost_usd)) {_SCORED}
         AS effective_cost_usd_mean,
       sum(COALESCE(am.cost_usd, am.estimated_cost_usd)) {_SCORED}
         AS effective_cost_usd_total,
       sum(COALESCE(am.cost_usd, am.estimated_cost_usd, {_KNOWN_DOC}))
         {_SCORED} AS known_cost_usd_total,
       sum(am.priced_calls) {_SCORED} AS priced_calls,
       sum(am.total_calls) {_SCORED} AS total_calls,
       avg(am.wall_seconds) {_SCORED} AS wall_seconds_mean,
       {_med("am.wall_seconds")} AS wall_seconds_median,
       avg(am.agent_seconds) {_SCORED} AS agent_seconds_mean,
       {_med("am.agent_seconds")} AS agent_seconds_median,
       avg({output_tokens}::double precision / am.agent_seconds)
         {_sf(f"am.agent_seconds > 0 AND {output_tokens} IS NOT NULL")}
         AS output_tokens_per_second_mean,
       {_med("am.ttft_p50_ms")} AS ttft_p50_ms_median,
       avg(am.ttft_p50_ms) {_SCORED} AS ttft_p50_ms_mean,
       {_med("am.ttft_p90_ms")} AS ttft_p90_ms_median,
       avg(am.ttft_p90_ms) {_SCORED} AS ttft_p90_ms_mean,
       {trials("ttft_p50_ms")} AS ttft_trials,
       avg(am.tool_calls) {_SCORED} AS tool_calls_mean,
       avg(am.tool_errors) {_SCORED} AS tool_errors_mean,
       sum(am.tool_errors) {_SCORED} AS tool_errors_total,
       avg(am.tool_errors::double precision / NULLIF({_ERR_COV}, 0))
         {_sf(f"am.tool_errors IS NOT NULL AND {_ERR_COV} > 0")} AS tool_error_rate,
       {_TC_SHARES},
       avg((COALESCE({_tc_val("read")}, 0) + COALESCE({_tc_val("search")}, 0))
           / NULLIF({_tc_val("edit")}, 0)) {_sf(f"{_tc_val('edit')} > 0")}
         AS read_edit_ratio,
       avg({_doc_metric("commands_total")}) {_sf("am.status = 'available'")}
         AS commands_mean,
       avg(am.skill_calls) {_SCORED} AS skill_calls_mean,
       avg(CASE WHEN am.skill_calls = 0 THEN 0.0 ELSE {_doc_metric("skills_used")} END)
         {_sf("am.status = 'available' AND am.skill_calls IS NOT NULL")}
         AS skills_used_mean,
       avg(am.mcp_calls) {_SCORED} AS mcp_calls_mean,
       avg(CASE WHEN am.mcp_calls = 0 THEN 0.0 ELSE {_MCP_USED} END)
         {_sf("am.status = 'available' AND am.mcp_calls IS NOT NULL")}
         AS mcp_servers_used_mean
"""


#: Shared seat-metric aggregates over `trial_team_members` (`tm`),
#: `trial_actor_metric_projections` (`am`), and counted seat grades (`sgr`/`sg`).
_SEAT_METRIC_SELECT = f"""
       count(*) AS seat_trials, count(*) {_SCORED} AS scored_trials,
       {_LIFE_SQL},
       count(*) FILTER (WHERE tm.assigned IS TRUE) AS assigned_trials,
       avg(tm.assignment_count) {_SCORED} AS assignment_count_mean,
       avg(tm.n_steps) {_SCORED} AS n_steps_mean,
       sum(tm.unpriced_requests) {_SCORED} AS unpriced_requests_total,
       {_actor_metrics(step=False)},
       avg(o.score_reward) {_SCORED} AS team_reward_mean,
       avg(sg.score) {_sf(_SG_SCORED)} AS seat_score_mean,
       count(*) {_sf(_SG_SCORED)} AS seat_scored_count,
       count(*) {_sf(_SG_USED_UNGRADED)} AS seat_used_ungraded_count,
       count(*) {_sf(_SG_NOT_USED)} AS seat_not_used_count,
       count(*) {_sf(_SG_UNKNOWN)} AS seat_unknown_count,
       count(*) {_sf(_SG_CONFLICT)} AS seat_conflict_count
"""


def _drift_select(proven: str, unknown: str) -> str:
    """A proven mismatch takes precedence over any inconclusive comparisons."""
    return f"""CASE WHEN bool_or({proven}) THEN true
            WHEN bool_or({unknown}) THEN NULL
            ELSE false END AS drifted"""


#: Per-config × per-seat rollup joining run facts on `root_trial_id` (ADR-0067).
TEAM_SEATS = f"""
WITH {_TEAM_OUTCOMES},
{_top_config_seats(for_roles=False)}
SELECT o.config,
       tm.seat_name,
       {_single_val("tm.role")},
       CASE WHEN bool_and(tm.labels IS NULL OR ({_SMALL_LABEL}))
             AND min(({_BOUNDED_LABELS})::text) = max(({_BOUNDED_LABELS})::text)
            THEN min(({_BOUNDED_LABELS})::text)::jsonb END AS labels,
       {_single_val("tm.planned_cli")},
       {_single_val("tm.planned_model")},
       {_single_val("tm.planned_reasoning")},
       bool_or(tm.planned_cli IS NOT NULL) AS has_planned_cli,
       bool_or(tm.planned_model IS NOT NULL) AS has_planned_model,
       bool_or(tm.planned_reasoning IS NOT NULL) AS has_planned_reasoning,
       {_single_val("tm.observed_cli")},
       {_single_val("tm.observed_model")},
       {_single_val("tm.observed_version")},
       {_single_val("tm.observed_reasoning")},
       {_drift_select(_DRIFT_PROVEN, _DRIFT_UNKNOWN)},
       {_SEAT_METRIC_SELECT},
       avg(o.score_reward) {_sf("tm.assigned IS TRUE")} AS team_reward_when_assigned,
       count(o.score_reward) {_sf("tm.assigned IS TRUE")} AS assigned_scored_trials,
       avg(o.score_reward) {_sf("tm.assigned IS FALSE")} AS team_reward_when_unassigned,
       count(o.score_reward) {_sf("tm.assigned IS FALSE")} AS unassigned_scored_trials
  FROM o
  JOIN top_seats ts ON ts.config = o.config
  JOIN trial_team_members tm
    ON tm.trial_id = o.root_trial_id AND tm.seat_name = ts.seat_name
  LEFT JOIN trial_actor_metric_projections am
    ON am.trial_id = o.root_trial_id AND am.phase = '' AND am.actor = tm.seat_name
  LEFT JOIN trial_seat_grade_reports sgr
    ON sgr.grade_trial_id = o.trial_id AND o.outcome_class = 'scored'
  LEFT JOIN trial_seat_grades sg
    ON sg.grade_trial_id = sgr.grade_trial_id
   AND sg.seat_name = tm.seat_name
   AND sgr.status = 'ok'
 GROUP BY o.config, tm.seat_name
 ORDER BY o.config, tm.seat_name
"""


# 2026-12-29: grouping 512,000 skill names from 500 traces spilled to disk.
# Limit candidates per trace and per seat to the opening page of Analyze's ToolTable.
_SEAT_NAMES = 15
TEAM_SEAT_MAPS = f"""
WITH {_TEAM_OUTCOMES},
{_top_config_seats(for_roles=False)},
actors AS MATERIALIZED (
  SELECT o.config, ts.seat_name, am.skill_calls, am.mcp_calls,
         {_doc_field("am.document")} AS document
    FROM o
    JOIN top_seats ts ON ts.config = o.config
    JOIN trial_team_members tm
      ON tm.trial_id = o.root_trial_id AND tm.seat_name = ts.seat_name
    JOIN trial_actor_metric_projections am
      ON am.trial_id = o.root_trial_id AND am.phase = '' AND am.actor = tm.seat_name
   WHERE o.outcome_class = 'scored' AND am.status = 'available'
     AND (am.skill_calls IS NOT NULL OR am.mcp_calls IS NOT NULL)
),
maps AS NOT MATERIALIZED (
  SELECT a.config, a.seat_name, d.kind, d.entries
    FROM actors a
   CROSS JOIN LATERAL (VALUES
     ('skill', a.skill_calls, a.document->'skills'),
     ('server', a.mcp_calls, a.document->'mcp_servers')
   ) AS d(kind, calls, entries)
   WHERE d.calls IS NOT NULL AND jsonb_typeof(d.entries) = 'object'
),
totals AS (
  SELECT config, seat_name, kind, pick.name, sum(pick.calls) AS calls
    FROM maps
   CROSS JOIN LATERAL (
     SELECT e.name COLLATE "C" AS name, e.n::bigint AS calls
       FROM jsonb_each_text(maps.entries) AS e(name, n)
      ORDER BY calls DESC, name
      LIMIT {_SEAT_NAMES}
   ) pick
   GROUP BY 1, 2, 3, 4
),
ranked AS (
  SELECT *, row_number() OVER (
           PARTITION BY config, seat_name, kind ORDER BY calls DESC, name) AS rn
    FROM totals
),
shortlist AS (
  SELECT config, seat_name, kind, array_agg(name) AS names
    FROM ranked WHERE rn <= {_SEAT_NAMES}
   GROUP BY 1, 2, 3
),
-- Recount selected names even in traces where they missed the local cutoff.
recounted AS (
  SELECT config, seat_name, kind, bucket.name, bucket.calls, bucket.names
    FROM maps JOIN shortlist USING (config, seat_name, kind)
   CROSS JOIN LATERAL (
     SELECT CASE WHEN e.name COLLATE "C" = ANY(shortlist.names) THEN e.name END AS name,
            sum(e.n::bigint) AS calls, count(*) AS names
       FROM jsonb_each_text(maps.entries) AS e(name, n)
      GROUP BY 1
   ) bucket
)
SELECT config, seat_name, kind, name, sum(calls) AS calls, sum(names) AS names
  FROM recounted
 GROUP BY 1, 2, 3, 4
"""

#: Private comparison inputs and versions of the scored trials behind `TRIALS`.
TEAM_MATCH_INPUTS = f"""
WITH {MEMBERS_FROM_ARRAYS}
SELECT m.config, t.evaluation_config,
       jsonb_object_agg(o.trial_id, o.task_version) AS trial_versions,
       jsonb_agg(DISTINCT jsonb_build_array(o.task_org || '/' || o.task_name,
                                            o.task_version)) AS task_versions
  FROM m JOIN trial_outcomes o ON o.trial_id = m.trial_id
  JOIN trials t ON t.trial_id = o.trial_id
 WHERE o.outcome_class = 'scored' AND o.eligible
 GROUP BY m.config, t.evaluation_config
"""


def _role_runtime(field: str) -> str:
    """Prefer a bounded plan, then the observed value, for each runtime field."""
    planned = _bounded_text(f"tm.planned_{field}")
    observed = _bounded_text(f"tm.observed_{field}")
    return f"COALESCE({planned}, {observed}, '') AS {field}"


#: Count appearances across configurations, then use each run's seats once for
#: metrics even when two model groups count the same trial.
TEAM_ROLES = f"""
WITH {_TEAM_OUTCOMES},
{_top_config_seats(for_roles=True)},
raw_members AS MATERIALIZED (
  SELECT o.config, o.root_trial_id,
         {_bounded_text("tm.seat_name")} AS seat_name,
         COALESCE({_bounded_text("tm.role")}, '') AS role,
         {_BOUNDED_LABELS} AS labels,
         {_role_runtime("cli")},
         {_role_runtime("model")},
         {_role_runtime("reasoning")},
         ({_DRIFT_PROVEN}) AS drift_proven, ({_DRIFT_UNKNOWN}) AS drift_unknown,
         tm.lifecycle_status, tm.assigned, tm.assignment_count, tm.n_steps,
         tm.n_input_tokens, tm.n_cache_tokens, tm.n_output_tokens, tm.unpriced_requests,
         tm.activity_state
    FROM o
    JOIN top_seats ts ON ts.config = o.config
    JOIN trial_team_members tm
      ON tm.trial_id = o.root_trial_id AND tm.seat_name = ts.seat_name
   WHERE {_bounded_text("tm.seat_name")} IS NOT NULL
),
top_groups AS MATERIALIZED (
  SELECT role, labels, cli, model, reasoning,
         count(DISTINCT config) AS lineups,
         count(DISTINCT (config, seat_name)) AS seat_instances
    FROM raw_members
   GROUP BY role, labels, cli, model, reasoning
   ORDER BY count(*) DESC, role COLLATE "C", cli COLLATE "C", model COLLATE "C",
            reasoning COLLATE "C", labels::text COLLATE "C"
   LIMIT {MAX_TEAM_ROLE_GROUPS}
),
o_dedup AS (
  SELECT DISTINCT ON (o.root_trial_id)
         o.trial_id, o.root_trial_id, o.outcome_class, o.score_reward
    FROM o
   ORDER BY o.root_trial_id, (o.outcome_class = 'scored') DESC,
            (o.trial_id <> o.root_trial_id) DESC, o.trial_id DESC, o.config
),
run_members AS (
  SELECT DISTINCT ON (root_trial_id, seat_name) *
    FROM raw_members
    JOIN top_groups tg USING (role, labels, cli, model, reasoning)
   ORDER BY root_trial_id, seat_name, config
),
role_metrics AS (
  SELECT role, labels, cli, model, reasoning, tm.lineups, tm.seat_instances,
         {_drift_select("tm.drift_proven", "tm.drift_unknown")},
         {_SEAT_METRIC_SELECT}
    FROM o_dedup o
    JOIN run_members tm USING (root_trial_id)
    LEFT JOIN trial_actor_metric_projections am
      ON am.trial_id = o.root_trial_id AND am.phase = '' AND am.actor = tm.seat_name
    LEFT JOIN trial_seat_grade_reports sgr
      ON sgr.grade_trial_id = o.trial_id AND o.outcome_class = 'scored'
    LEFT JOIN trial_seat_grades sg
      ON sg.grade_trial_id = sgr.grade_trial_id
     AND sg.seat_name = tm.seat_name
     AND sgr.status = 'ok'
   GROUP BY role, labels, cli, model, reasoning, tm.lineups, tm.seat_instances
)
SELECT * FROM role_metrics
 ORDER BY role, cli, model, reasoning, labels::text
"""


#: Board-bounded, SQL-collapsed per-config × per-seat By-Task measures.
TEAM_SEAT_TASKS = f"""
WITH {_TEAM_OUTCOMES},
scored_o AS MATERIALIZED (
  SELECT config, task, trial_id, root_trial_id FROM o WHERE outcome_class = 'scored'
),
task_budget AS MATERIALIZED (
  SELECT LEAST({MAX_BOARD_SEAT_TASK_SEATS},
               {MAX_BOARD_SEAT_TASK_CELLS} / GREATEST(count(DISTINCT task)::integer, 1))
         AS max_seats FROM scored_o
),
board_seats AS MATERIALIZED (
  SELECT s.config, s.seat_name
    FROM unnest(CAST(:seat_configs AS text[]), CAST(:seat_names AS text[]))
         WITH ORDINALITY AS s(config, seat_name, ord)
    CROSS JOIN task_budget tb
   WHERE s.ord <= tb.max_seats
),
per_task AS (
  SELECT o.config, o.task, tm.seat_name, count(*) AS n,
         avg(am.cost_usd) AS cost_usd,
         avg(am.estimated_cost_usd) AS estimated_cost_usd,
         avg({_TOK_IN}) AS input_tokens,
         avg({_TOK_OUT}) AS output_tokens,
         avg(am.agent_seconds) AS agent_seconds,
         avg(am.ttft_p50_ms) AS ttft_p50_ms,
         avg(am.tool_calls) AS tool_calls,
         avg(CASE WHEN tm.assigned IS TRUE THEN 1.0
                  WHEN tm.assigned IS FALSE THEN 0.0 END) AS assigned_rate,
         avg(sg.score) FILTER (WHERE {_SG_SCORED}) AS seat_score,
         count(*) FILTER (WHERE {_SG_SCORED}) AS seat_scored_count,
         count(*) FILTER (WHERE {_SG_USED_UNGRADED}) AS seat_used_ungraded_count,
         count(*) FILTER (WHERE {_SG_NOT_USED}) AS seat_not_used_count,
         count(*) FILTER (WHERE {_SG_UNKNOWN}) AS seat_unknown_count,
         count(*) FILTER (WHERE {_SG_CONFLICT}) AS seat_conflict_count
    FROM scored_o o
    JOIN board_seats bs ON bs.config = o.config
    JOIN trial_team_members tm
      ON tm.trial_id = o.root_trial_id AND tm.seat_name = bs.seat_name
    LEFT JOIN trial_actor_metric_projections am
      ON am.trial_id = o.root_trial_id AND am.phase = '' AND am.actor = tm.seat_name
    LEFT JOIN trial_seat_grade_reports sgr
      ON sgr.grade_trial_id = o.trial_id
    LEFT JOIN trial_seat_grades sg
      ON sg.grade_trial_id = sgr.grade_trial_id
     AND sg.seat_name = tm.seat_name
     AND sgr.status = 'ok'
   GROUP BY o.config, o.task, tm.seat_name
)
SELECT config, seat_name,
       array_agg(task ORDER BY task COLLATE "C") AS tasks,
       {_TASK_ARR_SQL}
  FROM per_task
 GROUP BY config, seat_name
 ORDER BY config, seat_name
"""

#: 2026-12-29: two trials with 60 phases and four seats produced 600 actor rows.
#: Keeping 50 names plus overflow reduced the board output to 255 rows.
MAX_WORKFLOW_STEPS = 50

#: Test the counted grade's verifier keys, since a root dimension can contain a slash.
#: An oversized name cannot safely be split, so count such records per configuration.
WORKFLOW_STEP_REWARDS = f"""
rewards AS MATERIALIZED (
  SELECT o.config, o.trial_id, graded.*
    FROM o
   CROSS JOIN LATERAL (
     WITH names AS MATERIALIZED (
       SELECT d.name, r.value
         FROM trial_rewards r
        CROSS JOIN LATERAL (VALUES ({_bounded_text("r.dimension")})) d(name)
        WHERE r.trial_id = o.trial_id AND r.status = 'scored'
          AND (d.name IS NULL OR strpos(d.name, '/') > 1)
     ),
     verifiers AS (
       SELECT s->>'step_name' AS phase, s->'verifier_result'->'rewards' AS dimensions,
              count(*) OVER (PARTITION BY s->>'step_name') AS occurrences
         FROM trials t
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(t.harbor_payload->'step_results') = 'array'
                 THEN t.harbor_payload->'step_results' ELSE '[]'::jsonb END
        ) s
        WHERE t.trial_id = o.trial_id
          AND octet_length(s->>'step_name') <= {MAX_TEAM_TEXT_BYTES}
          AND EXISTS (SELECT FROM names WHERE name IS NOT NULL)
     )
     SELECT n.name, n.value, v.phase
       FROM names n
       LEFT JOIN verifiers v ON v.phase = split_part(n.name, '/', 1)
        AND v.occurrences = 1 AND jsonb_typeof(v.dimensions) = 'object'
        AND v.dimensions ? substr(n.name, strpos(n.name, '/') + 1)
   ) graded
   WHERE o.outcome_class = 'scored'
),
oversized AS (
  SELECT config, '' AS actor, count(*) AS oversized_reward_records FROM rewards
   WHERE name IS NULL GROUP BY config
),
verified_rewards AS MATERIALIZED (
  SELECT config, trial_id, phase,
         substr(name, strpos(name, '/') + 1) AS dimension, value
    FROM rewards WHERE phase IS NOT NULL
)"""


def _workflow_query(*, team: bool) -> str:
    """Rank phases once per configuration for usage, seat usage and grades."""
    seats = f"{_top_config_seats(for_roles=False)}," if team else ""
    actors = "am.kind = 'phase'"
    if team:
        actors += f""" OR (
          am.kind = 'step_seat'
          AND (o.config, o.root_trial_id, {_bounded_text("am.actor")}) IN (
            SELECT o.config, tm.trial_id, tm.seat_name
              FROM o JOIN top_seats ts ON ts.config = o.config
              JOIN trial_team_members tm
                ON tm.trial_id = o.root_trial_id AND tm.seat_name = ts.seat_name
          )
        )"""
    return f"""
WITH {_TEAM_OUTCOMES},
{seats}
{WORKFLOW_STEP_REWARDS},
phases AS MATERIALIZED (
  SELECT o.config, o.trial_id, {_bounded_text("am.phase")} AS phase
    FROM o JOIN trial_actor_metric_projections am ON am.trial_id = o.root_trial_id
   WHERE o.outcome_class = 'scored' AND am.kind = 'phase'
   UNION
  SELECT config, trial_id, phase FROM verified_rewards
),
top_steps AS MATERIALIZED (
  SELECT config, phase
    FROM (
      SELECT config, phase,
             row_number() OVER (
               PARTITION BY config ORDER BY count(*) DESC, phase COLLATE "C"
             ) AS rn
        FROM phases
       WHERE phase IS NOT NULL
       GROUP BY config, phase
    ) ranked
   WHERE rn <= {MAX_WORKFLOW_STEPS}
),
step_counts AS (
  SELECT p.config, COALESCE(ts.phase, '') AS step, '' AS actor,
         count(DISTINCT p.trial_id) AS phase_trials
    FROM phases p
    LEFT JOIN top_steps ts ON ts.config = p.config AND ts.phase = p.phase
   GROUP BY 1, 2
),
step_dimensions AS (
  SELECT r.config, COALESCE(ts.phase, '') AS step, r.dimension,
         avg(r.value) AS mean, count(DISTINCT r.trial_id) AS n
    FROM verified_rewards r
    LEFT JOIN top_steps ts ON ts.config = r.config AND ts.phase = r.phase
   GROUP BY 1, 2, 3
),
step_rewards AS (
  SELECT config, step, '' AS actor,
         jsonb_object_agg(dimension, jsonb_build_object('mean', mean, 'n', n))
           AS dimensions
    FROM step_dimensions GROUP BY config, step
),
step_metrics AS (
  SELECT o.config, COALESCE(ts.phase, '') AS step,
         {_bounded_text("am.actor")} AS actor,
         count(DISTINCT o.trial_id) AS metric_trials,
         {_actor_metrics(step=True)}
    FROM o JOIN trial_actor_metric_projections am ON am.trial_id = o.root_trial_id
    LEFT JOIN top_steps ts
      ON ts.config = o.config AND ts.phase = {_bounded_text("am.phase")}
   WHERE o.outcome_class = 'scored' AND ({actors})
   GROUP BY 1, 2, 3
)
SELECT *, NULLIF(actor, '') AS seat_name,
       COALESCE(phase_trials, metric_trials) AS trials
  FROM step_counts
  FULL JOIN step_metrics USING (config, step, actor)
  LEFT JOIN step_rewards USING (config, step, actor)
  FULL JOIN oversized USING (config, actor)
 ORDER BY config, actor, (step = ''), step COLLATE "C"
"""


WORKFLOW_STEPS = _workflow_query(team=False)
TEAM_STEP_SEATS = _workflow_query(team=True)
