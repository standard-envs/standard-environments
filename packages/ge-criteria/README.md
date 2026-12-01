# ge-criteria

Domain criteria for general-environments, built **on** rewardkit rather than
beside it. Rewardkit owns discovery, weighting, judge execution, aggregation,
and isolation. The platform invokes those contracts through `ge-rewardkit`, a
thin runner that isolates terminal judge failures to their reward dimension and
records them in `reward-errors.json` instead of turning them into numeric zeroes.

```python
# tests/checks.py
import rewardkit as rk
import ge_criteria  # noqa: F401 -- the import is what registers the criteria

rk.sheet_cell_matches("out.xlsx", "B5", op="equals_number", expected=3681.5)
rk.sheet_bold("out.xlsx", "A1:C1", bold=True)
rk.json_schema_valid("result.json", schema="schema.json", weight=2.0)
```

Criteria are reached through `rk.<name>` exactly like built-ins, because they
register into the same global factory registry. They accept the same
`weight`, `name`, and `isolated` arguments.

## What rewardkit already covers (do not reimplement)

Rewardkit ships **23** built-in criteria. It comes from the harbor-patches fork that
ge-core pins (`harbor-rewardkit` 0.2.4 at `5f779de2` in `uv.lock`), not from PyPI. The
23 below are the public modules in its `rewardkit/criteria/` (recounted 2026-11-11 at
`9aa40e3f`, the Harbor 0.25 pin). Before adding anything here,
check this list:

| Family | Built-ins |
| --- | --- |
| Files | `file_exists`, `file_not_exists`, `file_contains`, `file_contains_regex`, `file_matches`, `files_equal`, `diff_ratio` |
| Commands | `command_succeeds`, `command_output_contains`, `command_output_matches`, `command_output_matches_regex` |
| Data formats | `json_key_equals`, `json_path_equals`, `csv_cell_equals`, `xlsx_cell_equals`, `sqlite_query_equals` |
| HTTP | `http_status_equals`, `http_response_contains` |
| Images | `image_similarity`, `image_size_equals` |
| Trajectory | `trajectory_tool_used`, `trajectory_tool_not_used`, `trajectory_turn_count` |

Judging free-form output is **also** already covered, by rewardkit's judge
TOML (`[judge]` + `[[criterion]]`, binary/likert/numeric types, negation,
agent judges with MCP access, `atif-trajectory` evaluation). Do not write
Python for it.

## What this package adds

| Module | Criteria | Why it is not a built-in |
| --- | --- | --- |
| `spreadsheet` | `sheet_cell_matches`, `sheet_fill_color`, `sheet_font_color`, `sheet_bold`, `sheet_formula_equals`, `sheet_exists`, `sheet_row_count` | `xlsx_cell_equals` is one of the 14 legacy check types: scalar equality on one cell. No ranges, operators, formatting, formulas, `.xls`, or partial credit. |
| `documents` | `document_text_matches`, `document_part_count`, `docx_table_cell_matches`, `document_text_similarity` | No built-in reads docx, pptx, or pdf. |
| `database` | `db_query_matches`, `db_query_row_count`, `db_query_matches_csv` | `sqlite_query_equals` is sqlite-only and equality-only; no duckdb, postgres, or result-set comparison. |
| `structured` | `json_schema_valid`, `json_parses`, `json_query_matches`, `json_query_count`, `json_contains`, `ical_event_matches` | No schema validation; `json_path_equals` is dot-path equality, not JSONPath with operators. |
| `images` | `image_not_blank`, `image_region_similarity`, `pdf_page_similarity` | The two built-ins cannot detect a blank render, compare a crop, or rasterise a PDF. |

## Design

**One check, one criterion.** Rewardkit accepts only `bool`, `int`, or `float`
back from a criterion, so the legacy pattern of returning a rich result object
describing twenty sub-checks is not expressible. Rather than collapse that
detail, each check registers separately — which puts every check in
`reward-details.json` by name and hands weighting and aggregation to rewardkit
instead of reimplementing them.

**Operators, not check types.** The legacy verifier had ten value check types
as distinct code paths. They differ only in the comparison, so here they are
one `op` argument shared by spreadsheets, documents, databases, and JSON.
Adding `not_contains` to every family is a no-op.

**Partial credit via `mode`.** Range and multi-node criteria take
`mode="all"` (default, strict), `"any"`, or `"ratio"`. `ratio` returns a float,
turning a 50-row column into a gradient instead of a cliff.

**Lazy imports.** Heavy dependencies load inside the functions that use them,
so `import ge_criteria` stays cheap and a task can install one extra rather
than all of them.

## Installation

```bash
uv add ge-criteria[all]            # everything (what the verifier image does)
uv add ge-criteria[spreadsheet]    # openpyxl, xlrd, xls2xlsx
uv add ge-criteria[documents]      # python-docx, python-pptx, pypdf, pdf2image, pillow
uv add ge-criteria[database]       # duckdb, asyncpg, sqlglot
uv add ge-criteria[structured]     # jsonschema, jsonpath-ng, icalendar
```

Tasks normally install nothing: they reference the platform verifier image
(`images/verifier`), which has all of it preinstalled so verification runs
under `network_mode = "no-network"`.

Run `ge-rewardkit /tests` inside that image. It accepts Rewardkit's usual
single-directory CLI options. Empty declared evidence becomes a deterministic
zero without a judge call; judge failures are omitted from `reward.json` and
written to `reward-errors.json` with their attempt count.

## Three rewardkit contracts this package has to honour

Each of these was found by running real grading, and each one silently breaks a
criteria *library* that ignores it.

**1. Return `bool`, `int`, or `float` — nothing else.** `rewardkit/reward.py`
raises `TypeError` on anything richer. This is why the legacy result object had
to become one-criterion-per-check.

**2. Every criterion needs `shared=True`.** `rewardkit/runner.py` warns for each
criterion registered while importing a task's `tests/` files but never called.
A task imports `ge_criteria` to get *one* criterion, so the other 22 would each
warn — about twenty warnings per reward directory. `shared=True` is rewardkit's
own mechanism for "defined here, used from other files".

**3. A missing artifact must score 0.0, not raise.** Rewardkit turns any
exception into a `RuntimeError` that fails the whole reward. The `nop` agent
produces nothing by definition, so a criterion that raised on an absent file
would make SPEC §3.4's "nop scores 0.0" check *error* rather than pass — no task
using it could ever be submitted. `_missing.missing_artifact_fails` draws the
line: **missing artifact → 0.0** (the agent did not do the work), **everything
else → raise** (the rubric is buggy and must not hide behind a plausible zero).

## Known limitation: criterion names collide by default

Rewardkit auto-names a criterion `{function}:{first_argument}`, and our first
argument is `path`. Three checks on the same file therefore all land in
`reward-details.json` as `sheet_cell_matches:out.xlsx`.

That matters beyond cosmetics: SPEC §3.3 keys `gt-grades.json` on the criterion
ids rewardkit emits, and colliding ids make judge-vs-GT agreement — the
calibration loop of §5.2 — uncomputable.

**Pass `name=` on every criterion whose score you will key ground-truth grades
to.** It is the one piece of boilerplate this package cannot remove for you.

```python
rk.sheet_cell_matches(
    "out.xlsx", "B2", op="equals_number", expected=42, name="north-revenue"
)
```

## Notes

- `path` arguments accept a glob (`report_*.xlsx`). Several matches resolve to
  the lexicographically first, so grading stays deterministic.
- The agent's output must be a regular file inside the workspace. A symbolic
  link, a path out of the workspace, a `tests/reference` path or a directory
  scores 0.0. Reference and schema paths your rubric names still resolve.
- Sheet-qualified cell references (`Sheet1!A1`) are rejected. Pass `sheet=`
  instead, so a rubric cannot disagree with itself about which sheet it grades.
- Excel values are read with `data_only=True`, so a formula cell yields its
  cached result. Assert formula *text* with `sheet_formula_equals`.
- A misconfigured check (unknown operator, missing bound, invalid schema)
  raises rather than scoring 0.0. An authoring bug must not look like a
  failing task.
- Database criteria in a separate verifier container can only read **copied
  artifacts**, not live container state (SPEC §5.2a/D9). Dump the database to
  an artifact path in a pre-verify step. The postgres path needs network and
  will not work under `no-network`.
- A database criterion's SQL on a data file (CSV, TSV, JSON, JSONL, Parquet)
  reads only that file, loaded once into memory, and writes no file; on a
  DuckDB database file it cannot read files outside it. A query that tries
  fails with a permission error. A data file's name is a bound parameter in the DuckDB SQL
  and becomes a `file:` URI for sqlite, and `*`, `?` and `[` in it are read
  literally, so a name cannot add SQL, URI options or other files to the read.
