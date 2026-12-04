"""Migrations apply cleanly -- and reverse cleanly.

`alembic upgrade head` working is the easy half. The half that actually breaks
is the *round trip*, and it breaks for a specific reason worth encoding in a
test: Postgres does not drop a native enum type when the table that caused its
creation is dropped. A downgrade that only drops tables therefore leaves fifteen
types behind, and the next upgrade fails with "type already exists" -- on a
developer's machine, days later, with no obvious cause.

The drift check is the other guard. `alembic check` compares the models against
the migrated database; if it reports work to do, someone edited a table and did
not generate a migration, and the schema the tests run against is not the schema
that will be deployed.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterator
from datetime import date

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from ge_api import testing
from ge_api.db.schema_revision import alembic_head
from ge_api.testing import API_ROOT


def _restore_autovacuum(database_url: str) -> None:
    """Restore autovacuum-off and clear stale stats on *database_url* after rebuilds."""
    testing._disable_autovacuum(sa.engine.make_url(database_url))


@pytest.fixture(autouse=True)
def _restore_suite_autovacuum(request: pytest.FixtureRequest) -> Iterator[None]:
    """Leave `migrated_database` with autovacuum disabled after round trips."""
    yield
    if "migrated_database" in request.fixturenames:
        _restore_autovacuum(request.getfixturevalue("migrated_database"))


def test_exactly_one_alembic_head() -> None:
    """Only one Alembic head may exist."""

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1, (
        f"expected exactly one alembic head, found {len(heads)}: {heads}. "
        "Rebase the newer migration's down_revision onto the current head -- "
        "see the reserved-revision convention in .notes/tickets/README.md."
    )


def test_runtime_schema_revision_is_the_single_alembic_head() -> None:

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))

    assert ScriptDirectory.from_config(config).get_heads() == [alembic_head()]


def test_no_downgrade_commits_part_way() -> None:
    """A downgrade stays in one transaction, so a later refusal rolls it all back."""
    import ast

    committing = []
    for path in sorted((API_ROOT / "migrations" / "versions").glob("*.py")):
        functions = {
            node.name: node
            for node in ast.parse(path.read_text()).body
            if isinstance(node, ast.FunctionDef)
        }
        reached: set[str] = set()
        pending = ["downgrade"]
        while pending:
            name = pending.pop()
            if name in reached or name not in functions:
                continue
            reached.add(name)
            for node in ast.walk(functions[name]):
                if isinstance(node, ast.Name):
                    pending.append(node.id)
                elif (
                    isinstance(node, ast.Attribute) and node.attr == "autocommit_block"
                ):
                    committing.append(path.name)
    assert not committing, (
        f"{sorted(set(committing))} commit inside downgrade(): a refusal further "
        "down the chain then leaves the schema below head with no way back up."
    )


def test_canonical_dataset_migration_descends_from_ratified_head() -> None:

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    script = ScriptDirectory.from_config(config)
    revision = script.get_revision("116a1b2c3d4e")

    assert revision is not None
    assert revision.down_revision == "118b1c2d3e4f"
    # No head assertion here any more: M3's `116b1c2d3e4f` now descends from
    # this revision, so "M2 is the head" was true for exactly one milestone.
    # The head is asserted once, against the newest migration below.


def test_private_app_migration_descends_from_the_merged_m2_head() -> None:

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    revision = scripts.get_revision("116b1c2d3e4f")

    assert revision is not None
    assert revision.down_revision == "116a1b2c3d4e"
    # This revision's *parent* is what the test is about. Asserting it is also
    # the head made the assertion expire the moment anything landed after it,
    # and the single-head invariant already has its own enforcement in
    # `test_exactly_one_alembic_head` -- restating it here only produced a
    # second place to update.
    assert len(scripts.get_heads()) == 1


def test_dataset_pipeline_migration_descends_from_private_dataset_apps() -> None:

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    revision = scripts.get_revision("117a1b2c3d4e")

    assert revision is not None
    assert revision.down_revision == "125b1c2d3e4f"
    # 117's durable claim is its parentage above. Which revision is THE head
    # changes with every landed migration and is owned by
    # test_exactly_one_alembic_head; pinning the then-head here made this
    # test fail for every later migration (it broke on 126).
    assert len(scripts.get_heads()) == 1


def test_authoring_migration_header_matches_the_executable_graph() -> None:
    """108's human-readable ``Revises`` line must name Alembic's real parent."""

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    revision = ScriptDirectory.from_config(config).get_revision("108a1b2c3d4e")
    assert revision is not None
    match = re.search(r"^Revises:\s*(.*)$", revision.module.__doc__ or "", re.MULTILINE)
    assert match is not None, "migration 108a1b2c3d4e has no Revises header"
    documented_parent = match.group(1).strip() or None
    assert documented_parent == revision.down_revision, (
        f"migration {revision.revision} documents parent {documented_parent!r} "
        f"but down_revision is {revision.down_revision!r}"
    )


_SQL_NON_TOP_LEVEL = re.compile(
    r"--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'|(\$[A-Za-z_0-9]*\$).*?\1",
    re.DOTALL,
)
_TOP_LEVEL_DML = re.compile(
    r"^\s*(?:(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|COPY)\b"
    r"|WITH\b.*\b(?:INSERT|UPDATE|DELETE|MERGE)\b)",
    re.IGNORECASE | re.DOTALL,
)
_BOUNDED_COMMENT = re.compile(r"^#\s*bounded:\s*\S", re.IGNORECASE)

# Pre-existing applied migrations from on/before 2026-12-04 (recorded after STA-307
# e3b7a9d41c20 ran 99 min in Migrate 47280581305 on 2026-12-04 06:21-08:00 UTC).
_DATED_MIGRATION_DML_ALLOWLIST: dict[str, str] = {
    "20260817_2200_007_task_visibility_and_lineage.py": "2026-12-04",
    "20260818_0130_017_image_origin.py": "2026-12-04",
    "20260818_1000_101_job_credential_roles.py": "2026-12-04",
    "20260818_1100_022_job_env_security_sweep.py": "2026-12-04",
    "20260818_1230_016_reward_errors.py": "2026-12-04",
    "20260818_1400_021_gate_batch.py": "2026-12-04",
    "20260819_1200_110_diagnostics_store.py": "2026-12-04",
    "20260820_1400_103_trial_provenance_and_submission_target.py": "2026-12-04",
    "20260821_0000_108_draft_gate_subject.py": "2026-12-04",
    "20260821_0500_108_draft_quality_checks.py": "2026-12-04",
    "20260827_0600_142_cost_measurement_source.py": "2026-12-04",
    "20260828_0100_148_dataset_source_metadata.py": "2026-12-04",
    "20260828_0300_150_dataset_content_authority.py": "2026-12-04",
    "20260828_0400_151_task_taxonomy.py": "2026-12-04",
    "20260828_0600_154_asi_bench_source_dates.py": "2026-12-04",
    "20260828_0700_155_analysis_task_attribution.py": "2026-12-04",
    "20260828_0800_153_gate_quality_credential.py": "2026-12-04",
    "20260829_0400_157_dataset_admission_identity.py": "2026-12-04",
    "20260831_0200_159_source_publication_dates.py": "2026-12-04",
    "20260831_0600_154_attempt_slots.py": "2026-12-04",
    "20260831_0630_154_attempt_execution_lineage.py": "2026-12-04",
    "20260905_1200_182_capacity_retry_policy.py": "2026-12-04",
    "20260909_0100_aws_allocation_slot_active_index.py": "2026-12-04",
    "20260915_self_hosted_kinds_and_declared_quantization.py": "2026-12-04",
    "20260918_445_operator_platform_failure_retry.py": "2026-12-04",
    "20260922_456_controlled_task_taxonomy.py": "2026-12-04",
    "20260925_temporal_job_execution.py": "2026-12-04",
    "20260928_benchmark_imports_accepted.py": "2026-12-04",
    "20261001_runner_image_preparation.py": "2026-12-04",
    "20261005_gateway_login_models.py": "2026-12-04",
    "20261007_operator_retry_no_spend_ceiling.py": "2026-12-04",
    "20261007_user_profile_columns.py": "2026-12-04",
    "20261008_round_identity_without_judge.py": "2026-12-04",
    "20261010_analyses_targets.py": "2026-12-04",
    "20261011_plugin_runs.py": "2026-12-04",
    "20261012_analysis_previous.py": "2026-12-04",
    "20261018_compute_usage_books.py": "2026-12-04",
    "20261018_sync_reads.py": "2026-12-04",
    "20261019_comparison_reads.py": "2026-12-04",
    "20261020_score_projection.py": "2026-12-04",
    "20261020_trial_metric_values.py": "2026-12-04",
    "20261022_in_transaction_scores.py": "2026-12-04",
    "20261023_analyze_group_stats.py": "2026-12-04",
    "20261025_count_graded_trials.py": "2026-12-04",
    "20261025_void_trial_retry.py": "2026-12-04",
    "20261027_grader_failure_reasons.py": "2026-12-04",
    "20261027_public_analyze_boards.py": "2026-12-04",
    "20261027_stored_leaderboard_page.py": "2026-12-04",
    "20261028_analyze_board_parts.py": "2026-12-04",
    "20261028_dataset_group_boards.py": "2026-12-04",
    "20261028_leaderboard_groups_table.py": "2026-12-04",
    "20261028_reward_is_a_mean.py": "2026-12-04",
    "20261030_stored_flag_follows_mark.py": "2026-12-04",
    "20261031_fork_versions_keep_lineage.py": "2026-12-04",
    "20261031_proposal_kind.py": "2026-12-04",
    "20261031_round_identity_without_credential.py": "2026-12-04",
    "20261101_campaign_filling.py": "2026-12-04",
    "20261101_no_answer_counts.py": "2026-12-04",
    "20261101_review_across_groups.py": "2026-12-04",
    "20261102_model_boards_compared_cohort.py": "2026-12-04",
    "20261102_model_setup_boards.py": "2026-12-04",
    "20261102_review_across_versions.py": "2026-12-04",
    "20261102_site_counts.py": "2026-12-04",
    "20261103_cancelled_trial_retry.py": "2026-12-04",
    "20261103_catalog_source_dates.py": "2026-12-04",
    "20261104_se_toml_manifest_paths.py": "2026-12-04",
    "20261105_custom_benchmark_publication.py": "2026-12-04",
    "20261106_campaign_custom_benchmarks.py": "2026-12-04",
    "20261106_zero_publication_revision.py": "2026-12-04",
    "20261107_analysis_events.py": "2026-12-04",
    "20261108_plugin_roles.py": "2026-12-04",
    "20261108_user_plugin_picks.py": "2026-12-04",
    "20261109_analysis_event_issue.py": "2026-12-04",
    "20261109_one_se_key.py": "2026-12-04",
    "20261110_gateway_call_records.py": "2026-12-04",
    "20261112_board_mark_changes_column.py": "2026-12-04",
    "20261114_campaign_newer_version_asks.py": "2026-12-04",
    "20261114_compute_usage_stored_reads.py": "2026-12-04",
    "20261114_serving_provider_calls_only.py": "2026-12-04",
    "20261114_summary_ask_provider_phases.py": "2026-12-04",
    "20261117_user_cli_model_groups.py": "2026-12-04",
    "20261119_se_key_access_minted_at.py": "2026-12-04",
    "20261121_skill2env_retire_live_jobs.py": "2026-12-04",
    "20261121_user_cli_models_per_key.py": "2026-12-04",
    "20261122_replacement_failure_messages.py": "2026-12-04",
    "20261122_restore_owner_failure_messages.py": "2026-12-04",
    "20261122_trial_outcome_refusal.py": "2026-12-04",
    "20261123_stamp_generated_origin.py": "2026-12-04",
    "20261125_campaigns_take_added_members.py": "2026-12-04",
    "20261126_benchmark_publish_marks_boards.py": "2026-12-04",
    "20261126_benchmark_share_marks_boards.py": "2026-12-04",
    "20261126_heal_holed_group_boards.py": "2026-12-04",
    "20261126_task_share_marks_boards.py": "2026-12-04",
    "20261127_round_registry_marks.py": "2026-12-04",
    "20261128_one_unfinished_dataset_run.py": "2026-12-04",
    "20261128_trialless_group_visibility_asks.py": "2026-12-04",
    "20261129_task_keys.py": "2026-12-04",
    "20261130_campaign_keys.py": "2026-12-04",
    "20261130_confirmed_server_kind.py": "2026-12-04",
    "20261130_custom_benchmark_header_zero.py": "2026-12-04",
    "20261130_keep_display_transcripts.py": "2026-12-04",
    "20261130_unvouched_generic_kind.py": "2026-12-04",
    "20261201_account_profile_rows.py": "2026-12-04",
    "20261201_custom_benchmark_behind_forks.py": "2026-12-04",
    "20261201_gateway_call_deletion.py": "2026-12-04",
    "20261201_leaderboard_totals_attempts.py": "2026-12-04",
    "20261201_requeue_refused_regrade_transcripts.py": "2026-12-04",
    "20261201_sta110_board_cleanup.py": "2026-12-04",
    "20261202_activity_counts.py": "2026-12-04",
    "20261202_benchmark_access_marks_boards.py": "2026-12-04",
    "20261202_campaign_viewers.py": "2026-12-04",
    "20261202_compute_usage_month_views.py": "2026-12-04",
    "20261202_credential_vault_zero.py": "2026-12-04",
    "20261202_leaderboard_totals_sparse_creators.py": "2026-12-04",
    "20261202_people_directory.py": "2026-12-04",
    "20261202_people_snapshot_order.py": "2026-12-04",
    "20261202_publication_is_current.py": "2026-12-04",
    "20261202_shared_library_ranking.py": "2026-12-04",
    "20261202_vault_endpoint_rows.py": "2026-12-04",
    "20261203_canonical_task_counts.py": "2026-12-04",
    "20261203_canonical_task_members.py": "2026-12-04",
    "20261203_compute_usage_attempt_views.py": "2026-12-04",
    "20261203_organizations.py": "2026-12-04",
    "20261203_organizations_launch_cols.py": "2026-12-04",
    "20261203_vault_endpoint_label.py": "2026-12-04",
}


def _has_top_level_dml(sql: str) -> bool:
    """Return True when SQL executes top-level data DML outside function/trigger DDL."""
    cleaned = _SQL_NON_TOP_LEVEL.sub(" ", sql)
    return any(_TOP_LEVEL_DML.match(stmt) for stmt in cleaned.split(";"))


def _bounded_comment_lines(source: str) -> set[int]:
    """Return 1-based line numbers carrying a `# bounded: <reason>` comment."""
    bounded: set[int] = set()
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok_type, tok_str, start, _, _ in tokens:
            if tok_type == tokenize.COMMENT and _BOUNDED_COMMENT.match(tok_str):
                bounded.add(start[0])
    except tokenize.TokenError:
        return bounded
    return bounded


def _call_has_bounded_marker(
    call: ast.Call, comment_lines: set[int], source_lines: list[str]
) -> bool:
    """True when `call` or its preceding `#` comment block has `# bounded:`."""
    end_line = call.end_lineno or call.lineno
    if any(line in comment_lines for line in range(call.lineno, end_line + 1)):
        return True
    cursor = call.lineno - 1
    while cursor >= 1 and source_lines[cursor - 1].lstrip().startswith("#"):
        if cursor in comment_lines:
            return True
        cursor -= 1
    return False


def _eval_sql_expr(node: ast.AST, env: dict[str, str]) -> str:
    """Best-effort static evaluation of SQL string expressions passed to `execute`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id, "")
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        return env.get(node.value.id, "")
    if isinstance(node, ast.JoinedStr):
        return "".join(_eval_sql_expr(part, env) for part in node.values)
    if isinstance(node, ast.FormattedValue):
        return _eval_sql_expr(node.value, env)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _eval_sql_expr(node.left, env) + _eval_sql_expr(node.right, env)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return "\n;\n".join(_eval_sql_expr(elt, env) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return "\n;\n".join(
            _eval_sql_expr(val, env) for val in node.values if val is not None
        )
    if isinstance(node, ast.DictComp):
        return _eval_sql_expr(node.value, env)
    if isinstance(node, ast.ListComp):
        return _eval_sql_expr(node.elt, env)
    if isinstance(node, ast.Call):
        return _eval_sql_call(node, env)
    return ""


def _eval_sql_call(node: ast.Call, env: dict[str, str]) -> str:
    """Resolve `.strip()`, `.format(...)`, and `sa.text(...)` string wrappers."""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in {"strip", "lstrip", "rstrip"}:
        return _eval_sql_expr(func.value, env)
    if isinstance(func, ast.Attribute) and func.attr == "format":
        base = _eval_sql_expr(func.value, env)
        for kw in node.keywords:
            if kw.arg:
                base = base.replace("{" + kw.arg + "}", _eval_sql_expr(kw.value, env))
        return base
    if (isinstance(func, ast.Attribute) and func.attr == "text") or (
        isinstance(func, ast.Name) and func.id == "text"
    ):
        return _eval_sql_expr(node.args[0], env) if node.args else ""
    return ""


def _stmt_calls(node: ast.AST) -> Iterator[ast.Call]:
    """Yield `ast.Call` nodes directly in `node`, stopping at nested blocks."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.Call):
            yield current
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            stack.append(child)


def _bind_assignment(stmt: ast.stmt, env: dict[str, str]) -> None:
    """Record a single-target string or SQL container assignment into `env`."""
    if (
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and (sql := _eval_sql_expr(stmt.value, env))
    ):
        env[stmt.targets[0].id] = sql
    elif (
        isinstance(stmt, ast.AnnAssign)
        and isinstance(stmt.target, ast.Name)
        and stmt.value is not None
        and (sql := _eval_sql_expr(stmt.value, env))
    ):
        env[stmt.target.id] = sql


def _execute_sql_arg(call: ast.Call) -> ast.AST | None:
    """Return the statement argument of an `.execute(...)` call, if present."""
    if call.args:
        return call.args[0]
    return next((kw.value for kw in call.keywords if kw.arg == "statement"), None)


def _migration_dml_violations(source: str, filename: str) -> list[str]:
    """Return violations: `while` loops or unmarked `execute` DML in `source`."""
    tree = ast.parse(source)
    source_lines = source.splitlines()
    bounded_lines = _bounded_comment_lines(source)
    violations: list[str] = []

    def walk_stmts(stmts: list[ast.stmt], env: dict[str, str]) -> None:
        """Walk statements sequentially while resolving scoped SQL constants."""
        local_env = dict(env)
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk_stmts(stmt.body, local_env)
                continue
            _bind_assignment(stmt, local_env)
            if isinstance(stmt, ast.While):
                violations.append(
                    f"{filename}:{stmt.lineno}: while loop is forbidden in migrations"
                )
            for call in _stmt_calls(stmt):
                if not isinstance(call.func, ast.Attribute):
                    continue
                is_bulk = call.func.attr == "bulk_insert"
                is_exec = call.func.attr == "execute"
                if not (is_bulk or is_exec):
                    continue
                needs_marker = is_bulk
                if is_exec and (arg := _execute_sql_arg(call)) is not None:
                    needs_marker = _has_top_level_dml(_eval_sql_expr(arg, local_env))
                if needs_marker and not _call_has_bounded_marker(
                    call, bounded_lines, source_lines
                ):
                    violations.append(
                        f"{filename}:{call.lineno}: DML in execute() needs "
                        "`# bounded: <why>`"
                    )
            if isinstance(stmt, ast.For):
                for_env = dict(local_env)
                if isinstance(stmt.target, ast.Name) and (
                    sql := _eval_sql_expr(stmt.iter, local_env)
                ):
                    for_env[stmt.target.id] = sql
                walk_stmts(stmt.body, for_env)
                walk_stmts(stmt.orelse, local_env)
            elif isinstance(
                stmt, (ast.While, ast.If, ast.With, ast.AsyncWith, ast.Try)
            ):
                for attr in ("body", "orelse", "finalbody"):
                    if branch := getattr(stmt, attr, None):
                        walk_stmts(branch, local_env)
                for handler in getattr(stmt, "handlers", []):
                    walk_stmts(handler.body, local_env)

    walk_stmts(tree.body, {})
    return violations


def test_migration_dml_allowlist_is_dated() -> None:
    """Every allowlist entry names an existing migration and an ISO date."""
    versions = {
        path.name for path in (API_ROOT / "migrations" / "versions").glob("*.py")
    }
    for filename, recorded_at in _DATED_MIGRATION_DML_ALLOWLIST.items():
        assert filename in versions, f"stale allowlist entry: {filename}"
        date.fromisoformat(recorded_at)


def test_migrations_require_bounded_dml() -> None:
    """New migrations forbid `while` loops and require `# bounded: <why>` on DML."""
    violations: list[str] = []
    for path in sorted((API_ROOT / "migrations" / "versions").glob("*.py")):
        if path.name in _DATED_MIGRATION_DML_ALLOWLIST:
            continue
        violations.extend(_migration_dml_violations(path.read_text(), path.name))
    assert not violations, "\n".join(violations)


def test_dml_guard_rejects_unbounded_dml_and_while_loops() -> None:
    """Unmarked `execute` DML, fake string markers, and `while` loops are caught."""
    unmarked = (
        'from alembic import op\ndef upgrade():\n    op.execute("UPDATE t SET x = 1")\n'
    )
    const_dml = (
        "from alembic import op\n"
        'SQL = "INSERT INTO t SELECT * FROM s"\n'
        "def upgrade():\n"
        "    op.execute(SQL)\n"
    )
    sa_text_dml = (
        "import sqlalchemy as sa\n"
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.get_bind().execute(sa.text("DELETE FROM rows"))\n'
    )
    for_dml = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    for s in ("INSERT INTO a VALUES (1)",):\n'
        "        op.execute(s)\n"
    )
    bulk_dml = (
        'from alembic import op\ndef upgrade():\n    op.bulk_insert(tbl, [{"x": 1}])\n'
    )
    fake_string = (
        "from alembic import op\n"
        "def upgrade():\n"
        '    op.execute("UPDATE t SET x = 1 -- # bounded: fake")\n'
    )
    empty_marker = (
        'from alembic import op\ndef upgrade():\n    op.execute("DELETE FROM t")'
        "  # bounded:\n"
    )
    while_loop = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    while True:\n"
        '        op.execute("SELECT 1")\n'
    )
    for bad in (
        unmarked,
        const_dml,
        sa_text_dml,
        for_dml,
        bulk_dml,
        fake_string,
        empty_marker,
        while_loop,
    ):
        assert len(_migration_dml_violations(bad, "m.py")) == 1


def test_dml_guard_allows_ddl_and_marked_bounded_dml() -> None:
    """Triggers, PL/pgSQL functions, and `# bounded: <why>` DML are accepted."""
    trigger_fn = (
        "from alembic import op\n"
        '_SQL = """\n'
        "CREATE FUNCTION f() RETURNS trigger LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        "    DELETE FROM cache WHERE id = OLD.id;\n"
        "    RETURN NULL;\n"
        "END;\n"
        "$$;\n"
        "CREATE TRIGGER trg AFTER UPDATE ON items "
        "FOR EACH ROW EXECUTE FUNCTION f();\n"
        '"""\n'
        "def upgrade():\n"
        "    op.execute(_SQL)\n"
    )
    inline_marked = (
        "from alembic import op\n"
        'def upgrade():\n    op.execute("INSERT INTO q SELECT id FROM t")'
        "  # bounded: queues ask ids\n"
    )
    above_marked = (
        "from alembic import op\n"
        "def upgrade():\n"
        "    # bounded: updates 4 static seed rows\n"
        '    op.execute("UPDATE seed SET ok = true")\n'
    )
    assert _migration_dml_violations(trigger_fn, "m.py") == []
    assert _migration_dml_violations(inline_marked, "m.py") == []
    assert _migration_dml_violations(above_marked, "m.py") == []
