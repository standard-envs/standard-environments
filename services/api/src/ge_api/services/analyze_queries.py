"""Postgres aggregates behind the Analyze board, over the trials a leaderboard group
counts; the `BASE` queries share one set of binds, the others bind trial ids alone."""

from ge_api.services.agent_receipts import EARLIER_RECEIPT_TEXT
from ge_api.services.metric_registry import (
    AGENT_FAILURE,
    RETRIED_ATTEMPTS,
    RETRIED_PREFIX,
)

#: Counted trials' (config, task `org/name`, key, value) rows, then per-task cells:
#: values from scored trials, `agent_failure` from agent failures too, void from none.
RAW = """
WITH {MEMBERS},
o AS (
  SELECT m.config, t.failure_class AS fclass, t.* FROM m
    JOIN trial_outcomes t ON t.trial_id = m.trial_id),
counted AS (
  SELECT * FROM o WHERE o.outcome_class <> 'void'
    AND (o.outcome_class <> 'failed' OR o.fclass IS DISTINCT FROM 'system')),
raw AS (
  SELECT o.config, o.task_org || '/' || o.task_name AS task, 'reward' AS key,
         o.score_reward AS value,
         o.trial_id
    FROM o WHERE o.outcome_class = 'scored' AND o.score_reward IS NOT NULL
  UNION ALL
  SELECT c.config, c.task_org || '/' || c.task_name, 'agent_failure',
         CASE WHEN c.outcome_class = 'failed' THEN 1 ELSE 0 END, c.trial_id
    FROM counted c WHERE c.outcome_class IN ('scored', 'failed')
  UNION ALL
  -- A regrade's run metrics are its run's (`root_trial_id`); graded ones its own.
  SELECT c.config, c.task_org || '/' || c.task_name, x.metric_key, x.value, c.trial_id
    FROM counted c JOIN trial_metric_values x
      ON x.trial_id IN (c.trial_id, c.root_trial_id) AND x.complete
     AND x.trial_id = CASE WHEN x.metric_key = ANY(CAST(:run_keys AS text[]))
                           THEN c.root_trial_id ELSE c.trial_id END
     -- The projector's own inputs, stored beside the registry's keys, are no measure.
     AND x.metric_key NOT IN ('{AGENT_FAILURE}', '{RETRIED_ATTEMPTS}')
     AND NOT starts_with(x.metric_key, '{RETRIED_PREFIX}')
   WHERE c.outcome_class = 'scored'
  UNION ALL
  -- Rewards may share a local criterion id, so another reward's names its dimension.
  SELECT c.config, c.task_org || '/' || c.task_name,
         'judge:' || CASE WHEN r.dimension = :primary THEN ''
                          ELSE r.dimension || '/' END || r.criterion_id,
         r.score, c.trial_id
    FROM counted c JOIN trial_criterion_results r ON r.trial_id = c.trial_id
   WHERE c.outcome_class = 'scored' AND r.kind = ANY(CAST(:judge_kinds AS text[]))
     AND r.status = 'scored'
     AND r.score IS NOT NULL)
"""

#: The counted trials as three bound arrays, the page's own selection.
MEMBERS_FROM_ARRAYS = """m(config, trial_id) AS (
  SELECT * FROM unnest(CAST(:configs AS text[]), CAST(:trials AS uuid[])))"""

#: The counted trials of a stored board's configurations, optionally of some tasks.
MEMBERS_FROM_TABLE = """m(config, trial_id) AS (
  SELECT config_key, trial_id FROM analyze_board_trials
   WHERE board_id = :board AND config_key = ANY(CAST(:config_keys AS text[]))
     AND (CAST(:tasks AS text[]) IS NULL
          OR task_org || '/' || task_name = ANY(CAST(:tasks AS text[]))))"""


def _filled(body: str, members: str) -> str:
    """*body* over this member source, with the stored inputs' keys named."""
    return (
        body.replace("{MEMBERS}", members)
        .replace("{AGENT_FAILURE}", AGENT_FAILURE)
        .replace("{RETRIED_ATTEMPTS}", RETRIED_ATTEMPTS)
        .replace("{RETRIED_PREFIX}", RETRIED_PREFIX)
    )


#: The board-wide part: a grader's key kept or dropped by every run group's coverage,
#: then the per-task cells of what is kept.
SPANS = """
, -- A grader's own key stays only when a run group has it on two or more tasks, or on
-- every task the board covers; one graded on a single case compares no run groups.
-- Review finding (PR 1251, count covered tasks from all outcomes) does not hold: void
-- and platform-failed attempts never enter a board's trials, so each task the board
-- lists has a `raw` row and this count is the task list's.
spans AS (
  SELECT key FROM (
    SELECT config, key, count(DISTINCT task) AS tasks FROM raw GROUP BY config, key) s
   GROUP BY key
  HAVING max(tasks) >= LEAST(2, (SELECT count(DISTINCT task) FROM raw))),
-- A criterion id is local to its task's rubric (RandomBench's r003 names 8 criteria
-- on 8 tasks, 2026-11-04): one worded apart on two tasks is no one measure; dropped.
mixed AS (
  SELECT 'judge:'
         || CASE WHEN r.dimension = :primary THEN '' ELSE r.dimension || '/' END
         || r.criterion_id AS key
    FROM counted c JOIN trial_criterion_results r ON r.trial_id = c.trial_id
   WHERE c.outcome_class = 'scored' AND r.kind = ANY(CAST(:judge_kinds AS text[]))
     AND r.status = 'scored' AND r.score IS NOT NULL
   GROUP BY 1
  HAVING count(DISTINCT coalesce(r.description, r.criterion_name, '')) > 1),
v AS (
  SELECT * FROM raw
   WHERE (key IN (SELECT key FROM spans)
          OR NOT EXISTS (SELECT 1 FROM unnest(CAST(:graders AS text[])) AS g(prefix)
                          WHERE starts_with(raw.key, g.prefix)))
     AND key NOT IN (SELECT key FROM mixed)),
cells AS (
  SELECT config, task, key, avg(value) AS mean, count(*) AS n, min(value) AS lo,
         max(value) AS hi, stddev_samp(value) AS sd
    FROM v GROUP BY config, task, key)
"""

#: Cells before the grader-key rule, as the stored cells table holds them.
STORED_CELLS = """
, cells AS (
  SELECT config, task, key, avg(value) AS mean, count(*) AS n, min(value) AS lo,
         max(value) AS hi, stddev_samp(value) AS sd
    FROM raw GROUP BY config, task, key)
SELECT config, task, key, mean, n, lo, hi, sd FROM cells
"""

BASE = _filled(RAW, MEMBERS_FROM_ARRAYS) + _filled(SPANS, MEMBERS_FROM_ARRAYS)

#: Configuration × task × metric: mean, count, range and spread of the task's trials.
CELLS = (
    BASE
    + """
SELECT config, task, key, mean, n, lo, hi, sd FROM cells ORDER BY key, config, task
"""
)

#: Every counted trial value, for the statistics that need trials, not means.
TRIALS = (
    BASE
    + """
SELECT config, task, key, value, trial_id::text AS trial FROM v
 ORDER BY config, task, key
"""
)

#: Configuration × metric over task means, `value` by the registry's aggregate;
#: `analyze_stats` adds the t interval of a mean.
CONFIGS = (
    BASE
    + """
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
SELECT * FROM agg ORDER BY key, config
"""
)

# Review finding (PR 1174, cap configurations before pairing) does not hold: pairs grow
# with the square of a group's configurations, but no group's cost is measured as a
# problem, and this repo adds a cap only for a measured one.
#: Ordered configuration pairs: shared tasks, wins, ties, losses and the mean gap;
#: A wins a task by the metric's direction, lower for the keys in `:lower`. Each pair is
#: joined once and its other order written from it (0 - delta, so a tie stays 0).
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
SELECT config, outcome_class, coalesce(fclass, '') AS fclass, no_answer,
       count(*) AS trials, count(DISTINCT task_org || '/' || task_name) AS tasks
  FROM o GROUP BY 1, 2, 3, 4 ORDER BY 1, 2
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

#: Reward, cost and median time per configuration over its own tasks; the frontier
#: marks rank complete ones on those; one missing a cost or time on a task is on none.
FRONTIER = (
    BASE
    + """
, p AS (
  SELECT config,
         avg(mean) FILTER (WHERE key = 'reward') AS reward,
         avg(mean) FILTER (WHERE key = 'cost_usd') AS cost,
         percentile_cont(0.5) WITHIN GROUP (ORDER BY mean)
           FILTER (WHERE key = 'wall_seconds') AS wall
    FROM cells GROUP BY config),
cov AS (
  SELECT r.config, bool_and(c.task IS NOT NULL) AS cost_full,
         bool_and(w.task IS NOT NULL) AS wall_full
    FROM cells r
    LEFT JOIN cells c ON c.config = r.config AND c.task = r.task AND c.key = 'cost_usd'
    LEFT JOIN cells w
      ON w.config = r.config AND w.task = r.task AND w.key = 'wall_seconds'
   WHERE r.key = 'reward' GROUP BY r.config),
-- A partial group's means cover fewer tasks than a complete one's: drawn, never ranked.
q AS (
  SELECT p.*, cov.cost_full, cov.wall_full FROM p JOIN cov USING (config)
   WHERE p.config = ANY(CAST(:finished AS text[])))
SELECT p.*, p.config = ANY(CAST(:finished AS text[])) AS complete,
       p.cost / nullif(p.reward / 0.1, 0) AS cost_per_tenth,
       coalesce(q.cost_full AND q.cost IS NOT NULL AND q.reward IS NOT NULL
         AND NOT EXISTS (
         SELECT 1 FROM q o WHERE o.config <> q.config AND o.cost_full
            AND o.cost <= q.cost AND o.reward >= q.reward
            AND (o.cost < q.cost OR o.reward > q.reward)), false) AS cost_frontier,
       coalesce(q.wall_full AND q.wall IS NOT NULL AND q.reward IS NOT NULL
         AND NOT EXISTS (
         SELECT 1 FROM q o WHERE o.config <> q.config AND o.wall_full
            AND o.wall <= q.wall AND o.reward >= q.reward
            AND (o.wall < q.wall OR o.reward > q.reward)), false) AS time_frontier
  FROM p LEFT JOIN q USING (config) ORDER BY p.reward DESC NULLS LAST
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

#: Spread of repeated attempts per configuration and metric.
REPEATS = (
    BASE
    + """
SELECT config, key, avg(sd) AS mean_task_sd, count(*) AS repeated_tasks,
       max(n) AS max_attempts
  FROM cells WHERE n > 1 GROUP BY config, key ORDER BY key, config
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

#: Each counted task's family and promoted case key, for pairing graders; a family
#: whose scored versions name different cases (or some none) has no case.
TASKS = """
SELECT o.task_org || '/' || o.task_name AS task, o.task_org, o.task_name,
       CASE WHEN count(DISTINCT t.case_key) FILTER (WHERE o.scored) = 1
             AND bool_and(t.case_key IS NOT NULL) FILTER (WHERE o.scored)
            THEN min(t.case_key) FILTER (WHERE o.scored) END AS case_key
  FROM (SELECT *, outcome_class = 'scored' AS scored FROM trial_outcomes
         WHERE trial_id = ANY(CAST(:trials AS uuid[]))) o
  JOIN tasks t ON t.task_id = o.task_id
 GROUP BY 1, 2, 3 ORDER BY 1
"""

#: The trials a judge graded: one judge criterion scored, as the board's `judge:` keys.
JUDGED = """
SELECT DISTINCT trial_id::text FROM trial_criterion_results
 WHERE trial_id = ANY(CAST(:trials AS uuid[]))
   AND kind = ANY(CAST(:judge_kinds AS text[])) AND status = 'scored'
"""

#: Configuration × harness × tool name, and × MCP server: calls over the scored trials
#: whose trace was read (a code-mode script's calls unpacked, `inner_tools`), how many
#: trials made one, and `traced`, the configuration's count of read traces.
TOOL_NAMES = _filled(
    """
WITH {MEMBERS},
p AS (
  SELECT m.config, tr.agent_name AS harness, x.document->'mcp_servers' AS servers,
         COALESCE(NULLIF(x.document->'inner_tools', '{}'::jsonb), x.document->'tools')
           AS tools
    FROM m JOIN trial_outcomes o ON o.trial_id = m.trial_id
    -- The counted trial's trace, not root_trial_id's (Greptile, #1458): all 35
    -- counted regrades on the 2026-11-04 production copy are traced, with their
    -- run's exact tool counts.
    JOIN trials tr ON tr.trial_id = m.trial_id
    JOIN trial_metric_projections x ON x.trial_id = m.trial_id
   WHERE o.outcome_class = 'scored'
     AND x.document->>'trace_status' = 'available'),
traced AS (SELECT config, count(*) AS traced FROM p GROUP BY config),
k AS (
  SELECT p.config, p.harness, 'tool' AS kind, e.name, e.n FROM p
   CROSS JOIN LATERAL jsonb_each_text(
     CASE WHEN jsonb_typeof(p.tools) = 'object' THEN p.tools END) AS e(name, n)
  UNION ALL
  SELECT p.config, p.harness, 'server', e.name, e.n FROM p
   CROSS JOIN LATERAL jsonb_each_text(
     CASE WHEN jsonb_typeof(p.servers) = 'object' THEN p.servers END) AS e(name, n))
SELECT k.config, k.harness, k.kind, k.name, sum(k.n::numeric) AS calls,
       count(*) AS trials, min(traced.traced) AS traced
  FROM k JOIN traced USING (config)
 GROUP BY k.config, k.harness, k.kind, k.name
 ORDER BY k.config, k.harness, k.kind, k.name
""",
    MEMBERS_FROM_ARRAYS,
)

#: Configuration × task × usage key: what the counted runs' earlier, retried attempts
#: spent, each once, from the receipts the projector stores on each run's outcome; an
#: attempt that recorded no usage gives one row with no key, so its task still retried.
RETRIED = (
    BASE
    + """
, earlier AS (
  SELECT DISTINCT c.config, c.task_org || '/' || c.task_name AS task,
         CAST(e->>'receipt_trial_id' AS uuid) AS receipt
    FROM counted c JOIN trial_outcomes r ON r.trial_id = c.root_trial_id
   CROSS JOIN LATERAL jsonb_array_elements(
         COALESCE(r.usage->'usage_receipts', '[]')) e
   WHERE c.outcome_class = 'scored'
     AND {EARLIER})
SELECT e.config, e.task, x.metric_key AS key, sum(x.value) AS spent
  FROM earlier e LEFT JOIN trial_metric_values x
    ON x.trial_id = e.receipt AND x.complete
   AND x.metric_key = ANY(CAST(:usage AS text[]))
 GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
""".replace("{EARLIER}", EARLIER_RECEIPT_TEXT)
)

#: A board's stored cells in a scope (its groups, and optionally tasks and measures),
#: under the short keys a document names groups by, without the dropped grader keys.
SCOPED_CELLS = """
WITH names(config_key, config) AS (
  SELECT * FROM unnest(CAST(:row_ids AS text[]), CAST(:names AS text[]))),
cells AS (
  SELECT n.config, c.task, c.key, c.mean, c.n, c.lo, c.hi, c.sd
    FROM analyze_board_cells c JOIN names n ON n.config_key = c.config_key
   WHERE c.board_id = :board
     AND (CAST(:tasks AS text[]) IS NULL OR c.task = ANY(CAST(:tasks AS text[])))
     AND (CAST(:keys AS text[]) IS NULL OR c.key = ANY(CAST(:keys AS text[])))
     AND c.key <> ALL(CAST(:dropped AS text[])))
"""


def over_cells(query: str) -> str:
    """A `BASE` query's own part, reading a scope of stored cells instead of trials."""
    return SCOPED_CELLS + query[len(BASE) :]


#: Each measure a board's stored cells hold and whether `SPANS` drops it: a grader's
#: key on fewer than two tasks in every group, and not on every task the board covers.
BOARD_KEYS = """
WITH stored AS (
  SELECT config_key, task, key FROM analyze_board_cells
   WHERE board_id = :board AND config_key = ANY(CAST(:row_ids AS text[]))),
per AS (
  SELECT key, max(tasks) AS most FROM (
    SELECT config_key, key, count(DISTINCT task) AS tasks FROM stored GROUP BY 1, 2) s
   GROUP BY key)
SELECT key,
       most < LEAST(2, (SELECT count(DISTINCT task) FROM stored))
       AND EXISTS (SELECT 1 FROM unnest(CAST(:graders AS text[])) AS g(prefix)
                    WHERE starts_with(per.key, g.prefix)) AS dropped
  FROM per
"""

#: The judge keys `SPANS` drops as worded apart on two tasks, over a board's stored
#: trials: the one fact of the measure rule the cells do not hold.
MIXED_KEYS = """
SELECT 'judge:' || CASE WHEN r.dimension = :primary THEN '' ELSE r.dimension || '/' END
       || r.criterion_id AS key
  FROM analyze_board_trials m
  JOIN trial_outcomes c ON c.trial_id = m.trial_id
  JOIN trial_criterion_results r ON r.trial_id = c.trial_id
 WHERE m.board_id = :board AND m.config_key = ANY(CAST(:row_ids AS text[]))
   AND c.outcome_class = 'scored' AND r.kind = ANY(CAST(:judge_kinds AS text[]))
   AND r.status = 'scored' AND r.score IS NOT NULL
 GROUP BY 1
HAVING count(DISTINCT coalesce(r.description, r.criterion_name, '')) > 1
"""

#: `OUTCOMES` over the stored trials of some of a board's groups, keyed by row id.
STORED_OUTCOMES = _filled(RAW, MEMBERS_FROM_TABLE) + OUTCOMES[len(BASE) :]

#: `DIMENSIONS` from the stored cells of a scope, before the measure rule as it is.
STORED_DIMENSIONS = """
SELECT task, array_agg(DISTINCT substr(key, length(:reward) + 1)) AS dimensions
  FROM analyze_board_cells
 WHERE board_id = :board AND config_key = ANY(CAST(:row_ids AS text[]))
   AND (CAST(:tasks AS text[]) IS NULL OR task = ANY(CAST(:tasks AS text[])))
   AND starts_with(key, :reward) AND mean IS NOT NULL GROUP BY task
"""

#: The stored trials of a board's groups on some tasks, for `TASKS`.
STORED_TASK_TRIALS = """
SELECT trial_id FROM analyze_board_trials
 WHERE board_id = :board AND config_key = ANY(CAST(:row_ids AS text[]))
   AND task_org || '/' || task_name = ANY(CAST(:tasks AS text[]))
"""

#: Each descriptive table of the board document and the query that fills it.
DESCRIPTIVE = (
    ("cells", CELLS),
    ("configs", CONFIGS),
    ("pairs", PAIRS),
    ("outcomes", OUTCOMES),
    ("task_field", TASK_FIELD),
    ("frontier", FRONTIER),
    ("metric_field", METRIC_FIELD),
    ("repeats", REPEATS),
)
