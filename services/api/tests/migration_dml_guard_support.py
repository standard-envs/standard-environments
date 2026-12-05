"""AST and SQL static analyzer backing `test_migration_dml_guard.py`."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterator
from datetime import date
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[1]

_TOP_LEVEL_DML = re.compile(
    r"^\s*(?:(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|COPY|DO|CALL"
    r"|REFRESH\s+MATERIALIZED)\b"
    r"|CREATE\s+(?:TEMP(?:ORARY)?\s+|UNLOGGED\s+)?TABLE\b.*\bAS\s+\(*\s*"
    r"(?:SELECT|WITH|VALUES|TABLE)\b"
    r"|ALTER\s+TABLE\b.*\bUSING\b"
    r"|SELECT\b.*(?:\bINTO\b|\b[A-Za-z_]\w*\s*\()"
    r"|EXPLAIN\b.*\bANALYZE\b"
    r"|PREPARE\b|EXECUTE\b"
    r"|WITH\b.*\b(?:INSERT|UPDATE|DELETE|MERGE|"
    r"SELECT\b.*(?:\bINTO\b|\b[A-Za-z_]\w*\s*\()))",
    re.IGNORECASE | re.DOTALL,
)
_BOUNDED_COMMENT = re.compile(r"^#\s*bounded:\s*\S", re.IGNORECASE)
ALLOWLIST_CUTOFF = date(2026, 12, 4)
_DOLLAR_TAG = re.compile(r"\$[A-Za-z_0-9]*\$")
_CHECKED_METHODS = frozenset(
    {"execute", "exec_driver_sql", "bulk_insert", "scalar", "scalars"}
)

# Pre-existing migrations from on/before 2026-12-04 pinned by exact count.
_DATED_MIGRATION_DML_ALLOWLIST: dict[str, tuple[str, int]] = {
    "20260817_2200_007_task_visibility_and_lineage.py": ("2026-12-04", 1),
    "20260818_0130_017_image_origin.py": ("2026-12-04", 3),
    "20260818_1000_101_job_credential_roles.py": ("2026-12-04", 2),
    "20260818_1100_022_job_env_security_sweep.py": ("2026-12-04", 4),
    "20260818_1230_016_reward_errors.py": ("2026-12-04", 1),
    "20260818_1400_021_gate_batch.py": ("2026-12-04", 1),
    "20260819_1200_110_diagnostics_store.py": ("2026-12-04", 2),
    "20260820_1400_103_trial_provenance_and_submission_target.py": ("2026-12-04", 2),
    "20260820_1900_103_submission_gate_evidence.py": ("2026-12-04", 1),
    "20260821_0000_108_draft_gate_subject.py": ("2026-12-04", 4),
    "20260821_0500_108_draft_quality_checks.py": ("2026-12-04", 2),
    "20260821_0900_108_draft_review_approval.py": ("2026-12-04", 1),
    "20260821_1800_109_fork_drafts.py": ("2026-12-04", 1),
    "20260823_1700_118_openrouter_provider.py": ("2026-12-04", 1),
    "20260823_1800_118_model_routes.py": ("2026-12-04", 1),
    "20260825_0100_116_canonical_dataset_publication.py": ("2026-12-04", 1),
    "20260825_0200_116_private_apps_and_import_attempts.py": ("2026-12-04", 2),
    "20260826_0100_125_antigravity_provider.py": ("2026-12-04", 1),
    "20260826_0200_125_agy_judge_selector.py": ("2026-12-04", 1),
    "20260827_0100_126_judge_model_surface.py": ("2026-12-04", 1),
    "20260827_0200_127_provider_llm_judge.py": ("2026-12-04", 1),
    "20260827_0300_128_codex_catalog_models.py": ("2026-12-04", 1),
    "20260827_0400_135_task_quality_checks.py": ("2026-12-04", 1),
    "20260827_0500_136_canary_is_provenance.py": ("2026-12-04", 1),
    "20260827_0600_142_cost_measurement_source.py": ("2026-12-04", 1),
    "20260828_0000_145_codex_judge_effort.py": ("2026-12-04", 3),
    "20260828_0100_148_dataset_source_metadata.py": ("2026-12-04", 3),
    "20260828_0300_150_dataset_content_authority.py": ("2026-12-04", 1),
    "20260828_0400_151_task_taxonomy.py": ("2026-12-04", 3),
    "20260828_0600_154_asi_bench_source_dates.py": ("2026-12-04", 1),
    "20260828_0700_155_analysis_task_attribution.py": ("2026-12-04", 4),
    "20260828_0800_153_gate_quality_credential.py": ("2026-12-04", 1),
    "20260829_0400_157_dataset_admission_identity.py": ("2026-12-04", 1),
    "20260831_0200_159_source_publication_dates.py": ("2026-12-04", 1),
    "20260831_0600_154_attempt_slots.py": ("2026-12-04", 4),
    "20260831_0630_154_attempt_execution_lineage.py": ("2026-12-04", 4),
    "20260901_0300_152_anthropic_gateway_protocol.py": ("2026-12-04", 1),
    "20260902_1200_144_self_hosted_endpoints.py": ("2026-12-04", 1),
    "20260902_1300_144_gateway_judge_model.py": ("2026-12-04", 1),
    "20260903_0200_232_claude_live_oauth_catalog.py": ("2026-12-04", 2),
    "20260905_0100_workos_identity_lifecycle.py": ("2026-12-04", 1),
    "20260905_0200_aws_execution_fanout.py": ("2026-12-04", 1),
    "20260905_1200_182_capacity_retry_policy.py": ("2026-12-04", 1),
    "20260909_0100_aws_allocation_slot_active_index.py": ("2026-12-04", 2),
    "20260915_self_hosted_kinds_and_declared_quantization.py": ("2026-12-04", 1),
    "20260917_425_cheaperinference_judge.py": ("2026-12-04", 1),
    "20260918_445_operator_platform_failure_retry.py": ("2026-12-04", 1),
    "20260922_456_controlled_task_taxonomy.py": ("2026-12-04", 3),
    "20260922_460_deepseek_provider.py": ("2026-12-04", 1),
    "20260922_461_user_spend_cap.py": ("2026-12-04", 1),
    "20260922_462_agy_live_catalog.py": ("2026-12-04", 3),
    "20260923_harness_version_targets.py": ("2026-12-04", 1),
    "20260924_0100_taxonomy_rollout_operation.py": ("2026-12-04", 1),
    "20260925_invite_dev_role.py": ("2026-12-04", 1),
    "20260925_temporal_job_execution.py": ("2026-12-04", 7),
    "20260928_benchmark_imports_accepted.py": ("2026-12-04", 2),
    "20260930_custom_benchmarks.py": ("2026-12-04", 2),
    "20261001_runner_image_preparation.py": ("2026-12-04", 3),
    "20261001_skill2env.py": ("2026-12-04", 3),
    "20261002_0100_retire_aws_batch.py": ("2026-12-04", 2),
    "20261002_agy_base_effort.py": ("2026-12-04", 1),
    "20261003_runner_preparation_policy.py": ("2026-12-04", 1),
    "20261005_gateway_login_models.py": ("2026-12-04", 2),
    "20261006_self_hosted_route_entry.py": ("2026-12-04", 1),
    "20261007_huggingface_compute_credential.py": ("2026-12-04", 1),
    "20261007_operator_retry_no_spend_ceiling.py": ("2026-12-04", 1),
    "20261007_user_profile_columns.py": ("2026-12-04", 2),
    "20261008_round_identity_without_judge.py": ("2026-12-04", 4),
    "20261010_analyses_targets.py": ("2026-12-04", 4),
    "20261011_plugin_runs.py": ("2026-12-04", 1),
    "20261011_task_listing_indexes.py": ("2026-12-04", 1),
    "20261012_analysis_previous.py": ("2026-12-04", 1),
    "20261012_draft_delete_triggers.py": ("2026-12-04", 4),
    "20261014_skill_refinement.py": ("2026-12-04", 1),
    "20261016_benchmark_shares.py": ("2026-12-04", 1),
    "20261018_compute_usage_books.py": ("2026-12-04", 2),
    "20261018_sync_reads.py": ("2026-12-04", 3),
    "20261018_xai_provider.py": ("2026-12-04", 1),
    "20261019_comparison_reads.py": ("2026-12-04", 5),
    "20261020_score_projection.py": ("2026-12-04", 3),
    "20261020_trial_metric_values.py": ("2026-12-04", 4),
    "20261021_stored_leaderboard_reads.py": ("2026-12-04", 6),
    "20261022_in_transaction_scores.py": ("2026-12-04", 9),
    "20261022_own_key_provider_upstreams.py": ("2026-12-04", 1),
    "20261023_additional_gradings.py": ("2026-12-04", 1),
    "20261023_analyze_group_stats.py": ("2026-12-04", 2),
    "20261025_count_graded_trials.py": ("2026-12-04", 2),
    "20261025_void_trial_retry.py": ("2026-12-04", 2),
    "20261027_grader_failure_reasons.py": ("2026-12-04", 1),
    "20261027_public_analyze_boards.py": ("2026-12-04", 4),
    "20261027_stored_leaderboard_page.py": ("2026-12-04", 3),
    "20261028_analyze_board_parts.py": ("2026-12-04", 2),
    "20261028_dataset_group_boards.py": ("2026-12-04", 2),
    "20261028_grader_keys_span_tasks.py": ("2026-12-04", 1),
    "20261028_leaderboard_groups_table.py": ("2026-12-04", 2),
    "20261028_reward_is_a_mean.py": ("2026-12-04", 6),
    "20261030_look_at.py": ("2026-12-04", 2),
    "20261030_stored_flag_follows_mark.py": ("2026-12-04", 3),
    "20261031_fork_versions_keep_lineage.py": ("2026-12-04", 1),
    "20261031_proposal_kind.py": ("2026-12-04", 1),
    "20261031_round_identity_without_credential.py": ("2026-12-04", 3),
    "20261101_campaign_filling.py": ("2026-12-04", 2),
    "20261101_no_answer_counts.py": ("2026-12-04", 2),
    "20261101_review_across_groups.py": ("2026-12-04", 5),
    "20261102_model_boards_compared_cohort.py": ("2026-12-04", 3),
    "20261102_model_setup_boards.py": ("2026-12-04", 7),
    "20261102_review_across_versions.py": ("2026-12-04", 5),
    "20261102_site_counts.py": ("2026-12-04", 3),
    "20261102_site_counts_notify.py": ("2026-12-04", 1),
    "20261103_cancelled_trial_retry.py": ("2026-12-04", 2),
    "20261103_catalog_source_dates.py": ("2026-12-04", 2),
    "20261103_live_changes_notify.py": ("2026-12-04", 6),
    "20261103_trial_failure_class.py": ("2026-12-04", 2),
    "20261104_se_toml_manifest_paths.py": ("2026-12-04", 3),
    "20261105_custom_benchmark_publication.py": ("2026-12-04", 1),
    "20261105_live_activity_notify.py": ("2026-12-04", 4),
    "20261105_task_qa_commands.py": ("2026-12-04", 2),
    "20261106_campaign_custom_benchmarks.py": ("2026-12-04", 1),
    "20261106_dataset_stored_pages.py": ("2026-12-04", 2),
    "20261106_live_user_runs.py": ("2026-12-04", 1),
    "20261106_run_group_summaries.py": ("2026-12-04", 10),
    "20261106_score_insert_rows_defer.py": ("2026-12-04", 2),
    "20261106_studio_in_use_wakes.py": ("2026-12-04", 1),
    "20261106_zero_publication_revision.py": ("2026-12-04", 3),
    "20261107_analysis_events.py": ("2026-12-04", 1),
    "20261107_drop_studio_progress.py": ("2026-12-04", 1),
    "20261107_live_job_stage.py": ("2026-12-04", 1),
    "20261107_live_leaderboard_pages.py": ("2026-12-04", 3),
    "20261107_watch_visibility_and_share_edit.py": ("2026-12-04", 2),
    "20261108_plugin_roles.py": ("2026-12-04", 2),
    "20261108_user_plugin_picks.py": ("2026-12-04", 2),
    "20261109_analysis_event_issue.py": ("2026-12-04", 1),
    "20261109_catalog_search.py": ("2026-12-04", 2),
    "20261109_one_se_key.py": ("2026-12-04", 6),
    "20261109_own_key_judges.py": ("2026-12-04", 1),
    "20261110_gateway_call_records.py": ("2026-12-04", 1),
    "20261110_judge_effort.py": ("2026-12-04", 2),
    "20261111_admin_keys_and_usage_reads.py": ("2026-12-04", 1),
    "20261111_harbor_check_runs.py": ("2026-12-04", 3),
    "20261112_board_mark_changes_column.py": ("2026-12-04", 1),
    "20261112_flag_triggers_read_queue_by_family.py": ("2026-12-04", 2),
    "20261113_trial_evaluation_config_unrecorded.py": ("2026-12-04", 1),
    "20261114_campaign_newer_version_asks.py": ("2026-12-04", 7),
    "20261114_compute_usage_stored_reads.py": ("2026-12-04", 4),
    "20261114_live_run_group_retry.py": ("2026-12-04", 6),
    "20261114_run_list_rows.py": ("2026-12-04", 3),
    "20261114_serving_provider_calls_only.py": ("2026-12-04", 1),
    "20261114_summary_ask_provider_phases.py": ("2026-12-04", 13),
    "20261115_retry_state_missed_wakes.py": ("2026-12-04", 10),
    "20261116_cursor_provider.py": ("2026-12-04", 1),
    "20261117_draft_source_harbor_content.py": ("2026-12-04", 2),
    "20261117_user_cli_model_groups.py": ("2026-12-04", 2),
    "20261119_gateway_call_record_trace_fields.py": ("2026-12-04", 1),
    "20261119_se_key_access_minted_at.py": ("2026-12-04", 1),
    "20261120_muse_provider.py": ("2026-12-04", 1),
    "20261121_skill2env_retire_live_jobs.py": ("2026-12-04", 4),
    "20261121_user_cli_models_per_key.py": ("2026-12-04", 1),
    "20261122_live_credentials.py": ("2026-12-04", 2),
    "20261122_replacement_failure_messages.py": ("2026-12-04", 2),
    "20261122_restore_owner_failure_messages.py": ("2026-12-04", 2),
    "20261122_retry_watch_source_proof.py": ("2026-12-04", 4),
    "20261122_trial_outcome_refusal.py": ("2026-12-04", 1),
    "20261123_stamp_generated_origin.py": ("2026-12-04", 4),
    "20261125_campaigns_take_added_members.py": ("2026-12-04", 1),
    "20261126_benchmark_publish_marks_boards.py": ("2026-12-04", 4),
    "20261126_benchmark_share_marks_boards.py": ("2026-12-04", 3),
    "20261126_heal_holed_group_boards.py": ("2026-12-04", 1),
    "20261126_task_share_marks_boards.py": ("2026-12-04", 3),
    "20261127_live_rounds_header_built.py": ("2026-12-04", 4),
    "20261127_pg_stat_statements.py": ("2026-12-04", 2),
    "20261127_round_registry_marks.py": ("2026-12-04", 1),
    "20261127_run_group_trial_visibility.py": ("2026-12-04", 6),
    "20261127_score_cost_authority.py": ("2026-12-04", 2),
    "20261127_slot_regrade_newer_version.py": ("2026-12-04", 2),
    "20261128_drop_effort_count_check.py": ("2026-12-04", 1),
    "20261128_drop_length_checks.py": ("2026-12-04", 3),
    "20261128_one_unfinished_dataset_run.py": ("2026-12-04", 2),
    "20261128_run_list_ask_jit_off.py": ("2026-12-04", 1),
    "20261128_trialless_group_visibility_asks.py": ("2026-12-04", 4),
    "20261128_user_permissions.py": ("2026-12-04", 4),
    "20261129_catalog_search_community.py": ("2026-12-04", 2),
    "20261129_open_benchmark_key.py": ("2026-12-04", 5),
    "20261129_task_keys.py": ("2026-12-04", 6),
    "20261129_watch_unrecognized_quantization.py": ("2026-12-04", 1),
    "20261130_analyze_board_keys.py": ("2026-12-04", 2),
    "20261130_analyze_page_keys.py": ("2026-12-04", 2),
    "20261130_campaign_keys.py": ("2026-12-04", 9),
    "20261130_confirmed_server_kind.py": ("2026-12-04", 1),
    "20261130_custom_benchmark_header_zero.py": ("2026-12-04", 16),
    "20261130_keep_display_transcripts.py": ("2026-12-04", 1),
    "20261130_live_improvement_issues.py": ("2026-12-04", 6),
    "20261130_unvouched_generic_kind.py": ("2026-12-04", 2),
    "20261201_account_profile_rows.py": ("2026-12-04", 1),
    "20261201_custom_benchmark_behind_forks.py": ("2026-12-04", 5),
    "20261201_gateway_call_deletion.py": ("2026-12-04", 1),
    "20261201_leaderboard_totals_attempts.py": ("2026-12-04", 2),
    "20261201_rename_skill_refinement_plugin.py": ("2026-12-04", 4),
    "20261201_requeue_refused_regrade_transcripts.py": ("2026-12-04", 1),
    "20261201_run_group_failure_trace_asks.py": ("2026-12-04", 1),
    "20261201_sta110_board_cleanup.py": ("2026-12-04", 4),
    "20261202_activity_counts.py": ("2026-12-04", 3),
    "20261202_benchmark_access_marks_boards.py": ("2026-12-04", 7),
    "20261202_campaign_viewers.py": ("2026-12-04", 2),
    "20261202_compute_usage_month_views.py": ("2026-12-04", 5),
    "20261202_credential_usage_identity.py": ("2026-12-04", 2),
    "20261202_credential_vault_zero.py": ("2026-12-04", 1),
    "20261202_leaderboard_totals_sparse_creators.py": ("2026-12-04", 2),
    "20261202_people_directory.py": ("2026-12-04", 5),
    "20261202_people_snapshot_order.py": ("2026-12-04", 2),
    "20261202_publication_is_current.py": ("2026-12-04", 1),
    "20261202_shared_library_ranking.py": ("2026-12-04", 1),
    "20261202_vault_endpoint_rows.py": ("2026-12-04", 2),
    "20261203_agent_verdicts.py": ("2026-12-04", 3),
    "20261203_benchmark_facet_counts.py": ("2026-12-04", 1),
    "20261203_canonical_task_counts.py": ("2026-12-04", 1),
    "20261203_canonical_task_members.py": ("2026-12-04", 1),
    "20261203_compute_usage_attempt_views.py": ("2026-12-04", 1),
    "20261203_organizations.py": ("2026-12-04", 4),
    "20261203_organizations_launch_cols.py": ("2026-12-04", 4),
    "20261203_vault_endpoint_label.py": ("2026-12-04", 3),
    "20261204_canonical_member_statement_triggers.py": ("2026-12-04", 2),
    "20261204_custom_benchmark_task_members.py": ("2026-12-04", 1),
    "20261204_vault_endpoint_label_only.py": ("2026-12-04", 4),
}


def _scan_quoted_span(sql: str, idx: int, quote: str) -> int | None:
    """Scan past a single- or double-quoted SQL span; return end index or None."""
    idx += 1
    length = len(sql)
    while idx < length:
        if sql[idx] == quote:
            if idx + 1 < length and sql[idx + 1] == quote:
                idx += 2
            else:
                return idx + 1
        else:
            idx += 1
    return None


def _strip_sql_non_top_level(sql: str) -> str | None:
    """Strip comments, quoted spans, and dollar quotes; return None if unclosed."""
    out: list[str] = []
    idx, length = 0, len(sql)
    while idx < length:
        if sql.startswith("--", idx):
            end = sql.find("\n", idx)
            idx = length if end == -1 else end
            continue
        if sql.startswith("/*", idx):
            depth, idx = 1, idx + 2
            while idx < length and depth > 0:
                if sql.startswith("/*", idx):
                    depth, idx = depth + 1, idx + 2
                elif sql.startswith("*/", idx):
                    depth, idx = depth - 1, idx + 2
                else:
                    idx += 1
            if depth != 0:
                return None
            out.append(" ")
            continue
        if sql[idx] in {"'", '"'}:
            quote = sql[idx]
            span_end = _scan_quoted_span(sql, idx, quote)
            if span_end is None:
                return None
            idx = span_end
            out.append(" _ident_ " if quote == '"' else " ")
            continue
        if (
            sql[idx] == "$"
            and (idx == 0 or not (sql[idx - 1].isalnum() or sql[idx - 1] in {"_", "$"}))
            and (tag_m := _DOLLAR_TAG.match(sql, idx))
        ):
            tag = tag_m.group(0)
            close = sql.find(tag, tag_m.end())
            if close == -1:
                return None
            idx = close + len(tag)
            out.append(" ")
            continue
        out.append(sql[idx])
        idx += 1
    return "".join(out)


def _has_top_level_dml(sql: str) -> bool:
    """Return True when SQL runs top-level DML, calls, EXPLAIN ANALYZE, or unclosed."""
    cleaned = _strip_sql_non_top_level(sql)
    if cleaned is None:
        return True
    return any(_TOP_LEVEL_DML.match(stmt) for stmt in cleaned.split(";"))


def _bounded_comment_lines(source: str) -> set[int]:
    """Return 1-based line numbers carrying a `# bounded: <why>` Python comment."""
    bounded: set[int] = set()
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok_type, tok_str, start, _, _ in tokens:
            if tok_type == tokenize.COMMENT and _BOUNDED_COMMENT.match(tok_str):
                bounded.add(start[0])
    except tokenize.TokenError:
        return bounded
    return bounded


def _above_bounded_line(
    stmt_line: int, comment_lines: set[int], lines: list[str]
) -> bool:
    """True when the `#` block above `stmt_line` carries `# bounded:`."""
    cursor = stmt_line - 1
    while cursor >= 1 and lines[cursor - 1].lstrip().startswith("#"):
        if cursor in comment_lines:
            return True
        cursor -= 1
    return False


def _call_has_bounded_marker(
    call: ast.Call,
    stmt_line: int,
    stmt_calls_count: int,
    line_counts: dict[int, int],
    comment_lines: set[int],
    source_lines: list[str],
) -> bool:
    """True when a single DB call unambiguously owns an inline or preceding marker."""
    end_line = call.end_lineno or call.lineno
    if any(
        line in comment_lines and line_counts[line] == 1
        for line in range(call.lineno, end_line + 1)
    ):
        return True
    return (
        stmt_calls_count == 1
        and line_counts[call.lineno] == 1
        and _above_bounded_line(stmt_line, comment_lines, source_lines)
    )


def _eval_str_dict(node: ast.Dict, env: dict[str, str]) -> dict[str, str] | None:
    """Evaluate a literal string-keyed dict or fail closed with None."""
    mapping: dict[str, str] = {}
    for key_node, val_node in zip(node.keys, node.values, strict=True):
        if key_node is None:
            return None
        key = _eval_sql_expr(key_node, env)
        val = _eval_sql_expr(val_node, env)
        if key is None or val is None:
            return None
        mapping[key] = val
    return mapping


def _eval_percent_format(
    left_node: ast.AST, right_node: ast.AST, env: dict[str, str]
) -> str | None:
    """Resolve `%` SQL formatting only when template and arguments are static."""
    template = _eval_sql_expr(left_node, env)
    if template is None:
        return None
    if isinstance(right_node, ast.Tuple):
        parts = [_eval_sql_expr(elt, env) for elt in right_node.elts]
        rhs: str | tuple[str, ...] | dict[str, str] | None = (
            None
            if any(p is None for p in parts)
            else tuple(p for p in parts if p is not None)
        )
    elif isinstance(right_node, ast.Dict):
        rhs = _eval_str_dict(right_node, env)
    else:
        rhs = _eval_sql_expr(right_node, env)
    if rhs is None:
        return None
    try:
        return template % rhs
    except (KeyError, TypeError, ValueError):
        return None


def _eval_sql_expr(node: ast.AST, env: dict[str, str]) -> str | None:
    """Statically resolve SQL string expressions, returning None when unresolvable."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.Subscript):
        return None
    if isinstance(node, ast.JoinedStr):
        parts = [_eval_sql_expr(part, env) for part in node.values]
        if any(part is None for part in parts):
            return None
        return "".join(part for part in parts if part is not None)
    if isinstance(node, ast.FormattedValue):
        return _eval_sql_expr(node.value, env)
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Add):
            left, right = (
                _eval_sql_expr(node.left, env),
                _eval_sql_expr(node.right, env),
            )
            return None if left is None or right is None else left + right
        if isinstance(node.op, ast.Mod):
            return _eval_percent_format(node.left, node.right, env)
        return None
    if isinstance(node, (ast.List, ast.Set)):
        return None
    if isinstance(node, ast.Tuple):
        items = [_eval_sql_expr(elt, env) for elt in node.elts]
        if any(item is None for item in items):
            return None
        return "\n;\n".join(item for item in items if item is not None)
    if isinstance(node, ast.Dict):
        keys = [None if key is None else _eval_sql_expr(key, env) for key in node.keys]
        if any(key is None for key in keys):
            return None
        return "\n;\n".join(key for key in keys if key is not None)
    if isinstance(node, ast.Call):
        return _eval_sql_call(node, env)
    return None


def _eval_strip_call(node: ast.Call, method: str, env: dict[str, str]) -> str | None:
    """Evaluate `.strip`/`.lstrip`/`.rstrip` with resolved chars or return None."""
    if len(node.args) > 1 or node.keywords or not isinstance(node.func, ast.Attribute):
        return None
    base = _eval_sql_expr(node.func.value, env)
    if base is None:
        return None
    if not node.args:
        return str(getattr(base, method)())
    chars = _eval_sql_expr(node.args[0], env)
    return None if chars is None else str(getattr(base, method)(chars))


def _eval_sql_call(node: ast.Call, env: dict[str, str]) -> str | None:
    """Resolve string operations, SQLAlchemy text helpers, and local SQL functions."""
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr in {"strip", "lstrip", "rstrip"}:
            return _eval_strip_call(node, func.attr, env)
        if func.attr in {"bindparams", "execution_options", "columns", "params"}:
            return _eval_sql_expr(func.value, env)
        if func.attr == "join" and len(node.args) == 1 and not node.keywords:
            sep = _eval_sql_expr(func.value, env)
            seq = node.args[0]
            if sep is None or not isinstance(seq, (ast.List, ast.Tuple)):
                return None
            parts = [_eval_sql_expr(elt, env) for elt in seq.elts]
            return (
                None
                if any(part is None for part in parts)
                else sep.join(part for part in parts if part is not None)
            )
        if func.attr == "format":
            if any(isinstance(a, ast.Starred) for a in node.args) or any(
                k.arg is None for k in node.keywords
            ):
                return None
            base = _eval_sql_expr(func.value, env)
            pos = [_eval_sql_expr(a, env) for a in node.args]
            kw = {k.arg: _eval_sql_expr(k.value, env) for k in node.keywords if k.arg}
            if (
                base is None
                or any(p is None for p in pos)
                or any(v is None for v in kw.values())
            ):
                return None
            try:
                return base.format(*pos, **kw)
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                return None
        if func.attr == "text":
            return _eval_sql_expr(node.args[0], env) if node.args else None
    if isinstance(func, ast.Name):
        if func.id == "text":
            return _eval_sql_expr(node.args[0], env) if node.args else None
        if not node.args and not node.keywords:
            return env.get(func.id)
    return None


def _stmt_nodes_scoped(
    node: ast.AST,
) -> Iterator[tuple[ast.AST, frozenset[str]]]:
    """Yield `(node, shadowed_names)` within `node`, tracking lambda/comp scopes."""
    stack: list[tuple[ast.AST, frozenset[str]]] = [(node, frozenset())]
    while stack:
        current, shadows = stack.pop()
        yield current, shadows
        if isinstance(current, ast.Lambda):
            for d in [*current.args.defaults, *current.args.kw_defaults]:
                if d is not None:
                    stack.append((d, shadows))
            stack.append((current.body, shadows | _arg_names(current.args)))
            continue
        if isinstance(
            current, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
        ):
            comp_shadows = set(shadows)
            for gen_idx, gen in enumerate(current.generators):
                gen_shadows = shadows if gen_idx == 0 else frozenset(comp_shadows)
                stack.append((gen.iter, gen_shadows))
                _collect_target_names(gen.target, comp_shadows)
                for cond in gen.ifs:
                    stack.append((cond, frozenset(comp_shadows)))
            body_shadows = frozenset(comp_shadows)
            for child in ast.iter_child_nodes(current):
                if not isinstance(child, ast.comprehension):
                    stack.append((child, body_shadows))
            continue
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.stmt, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            stack.append((child, shadows))


def _stmt_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Yield AST nodes owned directly by `node`, stopping at nested definitions."""
    for child, _ in _stmt_nodes_scoped(node):
        yield child


def _arg_names(args: ast.arguments) -> set[str]:
    """Return every parameter name declared on a function signature."""
    positional = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    names = {arg.arg for arg in positional}
    for star in (args.vararg, args.kwarg):
        if star is not None:
            names.add(star.arg)
    return names


_MUTATING_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "pop",
        "clear",
        "update",
        "setdefault",
        "remove",
        "sort",
        "reverse",
        "add",
        "discard",
    }
)


def _subscript_root_name(node: ast.AST) -> str | None:
    """Return base variable name for nested `obj[k]` subscript targets."""
    cur = node
    while isinstance(cur, ast.Subscript):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def _collect_target_names(target: ast.AST, out: set[str]) -> None:
    """Collect variable names written directly or via subscript by `target`."""
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, ast.Subscript):
        if root := _subscript_root_name(target):
            out.add(root)
    elif isinstance(target, ast.Starred):
        _collect_target_names(target.value, out)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_target_names(elt, out)


def _invalidate_sql_target(target: ast.AST, env: dict[str, str]) -> None:
    """Drop stale SQL bindings for variables written by `target`."""
    names: set[str] = set()
    _collect_target_names(target, names)
    for name in names:
        env.pop(name, None)


def _mutated_names(nodes: list[ast.stmt]) -> set[str]:
    """Collect variable names rebound anywhere inside `nodes` in current scope."""
    mutated: set[str] = set()
    stack: list[ast.AST] = list(nodes)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            mutated.add(cur.name)
            continue
        if isinstance(cur, ast.Assign):
            for target in cur.targets:
                _collect_target_names(target, mutated)
        elif isinstance(cur, (ast.AnnAssign, ast.AugAssign)):
            _collect_target_names(cur.target, mutated)
        elif isinstance(cur, ast.Delete):
            for target in cur.targets:
                _collect_target_names(target, mutated)
        elif isinstance(cur, (ast.For, ast.AsyncFor)):
            _collect_target_names(cur.target, mutated)
        elif isinstance(cur, (ast.With, ast.AsyncWith)):
            for item in cur.items:
                if item.optional_vars is not None:
                    _collect_target_names(item.optional_vars, mutated)
        elif isinstance(cur, ast.ExceptHandler) and cur.name:
            mutated.add(cur.name)
        elif isinstance(cur, ast.NamedExpr):
            mutated.add(cur.target.id)
        elif isinstance(cur, ast.MatchAs) and cur.name:
            mutated.add(cur.name)
        elif (
            isinstance(cur, ast.Call)
            and isinstance(cur.func, ast.Attribute)
            and cur.func.attr in _MUTATING_METHODS
            and isinstance(cur.func.value, ast.Name)
        ):
            mutated.add(cur.func.value.id)
        stack.extend(ast.iter_child_nodes(cur))
    return mutated


def _exec_alias_method(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """Return checked DB method name when `node` names, aliases, or getattr's one."""
    if isinstance(node, ast.Attribute) and node.attr in _CHECKED_METHODS:
        return node.attr
    if isinstance(node, ast.Name) and node.id in aliases:
        return aliases[node.id]
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
        and node.args[1].value in _CHECKED_METHODS
    ):
        return node.args[1].value
    return None


def _checked_call_method(call: ast.Call, aliases: dict[str, str]) -> str | None:
    """Return checked DB method called directly or via alias, else None."""
    method = _exec_alias_method(call.func, aliases)
    if method in {"scalar", "scalars"} and not call.args and not call.keywords:
        return None
    return method


def _merge_aliases(dst: dict[str, str], src: dict[str, str]) -> None:
    """Keep all possible DB sink aliases across control-flow merges."""
    for name, method in src.items():
        if name not in dst:
            dst[name] = method
        elif dst[name] != method:
            dst[name] = "execute"


def _bind_assignment(
    stmt: ast.stmt, env: dict[str, str], aliases: dict[str, str]
) -> None:
    """Update or invalidate SQL bindings, preserving sink alias tracking."""
    if isinstance(stmt, ast.Assign):
        sql = _eval_sql_expr(stmt.value, env)
        alias = _exec_alias_method(stmt.value, aliases)
        for target in stmt.targets:
            _invalidate_sql_target(target, env)
            if isinstance(target, ast.Name):
                name = target.id
                if sql is not None:
                    env[name] = sql
                if alias is not None:
                    aliases[name] = alias
                else:
                    aliases.pop(name, None)
    elif isinstance(stmt, ast.AnnAssign):
        sql = None if stmt.value is None else _eval_sql_expr(stmt.value, env)
        alias = None if stmt.value is None else _exec_alias_method(stmt.value, aliases)
        _invalidate_sql_target(stmt.target, env)
        if isinstance(stmt.target, ast.Name):
            name = stmt.target.id
            if sql is not None:
                env[name] = sql
            if alias is not None:
                aliases[name] = alias
            elif stmt.value is not None:
                aliases.pop(name, None)
    elif isinstance(stmt, ast.AugAssign):
        prev = env.get(stmt.target.id) if isinstance(stmt.target, ast.Name) else None
        rhs = _eval_sql_expr(stmt.value, env) if isinstance(stmt.op, ast.Add) else None
        _invalidate_sql_target(stmt.target, env)
        if isinstance(stmt.target, ast.Name):
            if prev is not None and rhs is not None:
                env[stmt.target.id] = prev + rhs
            aliases.pop(stmt.target.id, None)
    elif isinstance(stmt, ast.Delete):
        for target in stmt.targets:
            _invalidate_sql_target(target, env)
            names: set[str] = set()
            _collect_target_names(target, names)
            for name in names:
                aliases.pop(name, None)


def _apply_named_exprs(
    stmt: ast.stmt, env: dict[str, str], aliases: dict[str, str]
) -> None:
    """Invalidate `:=` and collection-mutating calls before checking statement calls."""
    for node in _stmt_nodes(stmt):
        if isinstance(node, ast.NamedExpr):
            env.pop(node.target.id, None)
            if alias := _exec_alias_method(node.value, aliases):
                aliases[node.target.id] = alias
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _MUTATING_METHODS
            and isinstance(node.func.value, ast.Name)
        ):
            env.pop(node.func.value.id, None)


def _bind_target_names(target: ast.AST, sql: str, env: dict[str, str]) -> None:
    """Bind a variable or unpacked tuple of loop variables to resolved SQL text."""
    if isinstance(target, ast.Name):
        env[target.id] = sql
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _bind_target_names(elt, sql, env)


def _helper_direct_returns(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[ast.Return]:
    """Return `Return` nodes owned directly by `fn`, skipping nested definitions."""
    returns: list[ast.Return] = []
    stack: list[ast.AST] = list(fn.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, ast.Return):
            returns.append(cur)
        stack.extend(ast.iter_child_nodes(cur))
    return returns


def _collect_helper_returns(
    tree: ast.Module, base_env: dict[str, str]
) -> dict[str, str]:
    """Collect helper functions whose every `return` expression resolves statically."""
    out: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(
            stmt, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and stmt.name not in {
            "upgrade",
            "downgrade",
        }:
            fn_env = dict(base_env)
            for name in _arg_names(stmt.args) | _mutated_names(stmt.body):
                fn_env.pop(name, None)
            returns = _helper_direct_returns(stmt)
            if not returns:
                continue
            evals = [
                None if ret.value is None else _eval_sql_expr(ret.value, fn_env)
                for ret in returns
            ]
            if any(val is None for val in evals):
                continue
            out[stmt.name] = "\n;\n".join(val for val in evals if val is not None)
    return out


def _execute_sql_arg(call: ast.Call) -> ast.AST | None:
    """Return statement argument of execute/exec_driver_sql/scalar calls."""
    if call.args:
        return call.args[0]
    return next((kw.value for kw in call.keywords if kw.arg == "statement"), None)


def _child_stmt_blocks(stmt: ast.stmt) -> Iterator[list[ast.stmt]]:
    """Yield every nested statement list owned by any compound statement."""
    for _, field_val in ast.iter_fields(stmt):
        if isinstance(field_val, list):
            if field_val and all(isinstance(item, ast.stmt) for item in field_val):
                yield field_val
            for item in field_val:
                if isinstance(item, ast.AST) and not isinstance(item, ast.stmt):
                    for _, nested in ast.iter_fields(item):
                        if (
                            isinstance(nested, list)
                            and nested
                            and all(isinstance(x, ast.stmt) for x in nested)
                        ):
                            yield nested


def _param_default_pairs(args: ast.arguments) -> Iterator[tuple[str, ast.AST]]:
    """Yield `(param_name, default_expr)` pairs declared on `args`."""
    pos = [*args.posonlyargs, *args.args]
    if args.defaults:
        for arg, default in zip(pos[-len(args.defaults) :], args.defaults, strict=True):
            yield arg.arg, default
    for arg, kw_default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        if kw_default is not None:
            yield arg.arg, kw_default


def _file_checked_call_line_counts(tree: ast.AST) -> dict[int, int]:
    """Count checked DB and alias calls touching each 1-based line in the file."""
    candidate_aliases: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Assign, ast.AnnAssign))
            and getattr(node, "value", None) is not None
        ):
            val = node.value
            if val is not None and (
                _exec_alias_method(val, {}) is not None or isinstance(val, ast.Name)
            ):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    _collect_target_names(target, candidate_aliases)
        elif isinstance(node, ast.NamedExpr):
            candidate_aliases.add(node.target.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for name, default in _param_default_pairs(node.args):
                if _exec_alias_method(default, {}) is not None or isinstance(
                    default, ast.Name
                ):
                    candidate_aliases.add(name)
    dummy_aliases = {name: "execute" for name in candidate_aliases}
    counts: dict[int, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _checked_call_method(node, dummy_aliases):
            end_line = node.end_lineno or node.lineno
            for line in range(node.lineno, end_line + 1):
                counts[line] = counts.get(line, 0) + 1
    return counts


def _global_decl_names(tree: ast.AST) -> set[str]:
    """Return variable names declared `global` anywhere in the module."""
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            out.update(node.names)
    return out


def migration_dml_violations(source: str, filename: str) -> list[str]:
    """Return violations: `while` loops or unmarked/unresolvable DB DML calls."""
    tree = ast.parse(source)
    source_lines = source.splitlines()
    bounded_lines = _bounded_comment_lines(source)
    line_counts = _file_checked_call_line_counts(tree)
    violations: list[str] = []

    def check_stmt_calls(
        stmt: ast.stmt, env: dict[str, str], aliases: dict[str, str]
    ) -> None:
        """Flag forbidden while loops and unmarked or dynamic DB execution calls."""
        if isinstance(stmt, ast.While):
            violations.append(
                f"{filename}:{stmt.lineno}: while loop is forbidden in migrations"
            )
        checked = [
            (node, method, shadows)
            for node, shadows in _stmt_nodes_scoped(stmt)
            if isinstance(node, ast.Call)
            and (method := _checked_call_method(node, aliases)) is not None
        ]
        for call, method, shadows in checked:
            if method == "bulk_insert":
                needs_marker = True
            else:
                call_env = (
                    {k: v for k, v in env.items() if k not in shadows}
                    if shadows
                    else env
                )
                arg = _execute_sql_arg(call)
                sql = None if arg is None else _eval_sql_expr(arg, call_env)
                needs_marker = sql is None or _has_top_level_dml(sql)
            if needs_marker and not _call_has_bounded_marker(
                call,
                stmt.lineno,
                len(checked),
                line_counts,
                bounded_lines,
                source_lines,
            ):
                violations.append(
                    f"{filename}:{call.lineno}: DML or dynamic SQL in "
                    f"{method}() needs `# bounded: <why>`"
                )

    def walk_stmts(
        stmts: list[ast.stmt], env: dict[str, str], aliases: dict[str, str]
    ) -> dict[str, str]:
        """Walk statements sequentially; return union of DB aliases seen in blocks."""
        local_env = dict(env)
        local_aliases = dict(aliases)
        seen_aliases = dict(aliases)
        for idx, stmt in enumerate(stmts):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_env, fn_aliases = dict(local_env), dict(local_aliases)
                nonlocals: set[str] = {
                    name
                    for node in ast.walk(stmt)
                    if isinstance(node, ast.Nonlocal)
                    for name in node.names
                }
                for name in (
                    _arg_names(stmt.args) | nonlocals | _mutated_names(stmts[idx + 1 :])
                ):
                    fn_env.pop(name, None)
                for name in _arg_names(stmt.args):
                    fn_aliases.pop(name, None)
                for name, default in _param_default_pairs(stmt.args):
                    if method := _exec_alias_method(default, local_aliases):
                        fn_aliases[name] = method
                walk_stmts(stmt.body, fn_env, fn_aliases)
                continue
            if isinstance(stmt, ast.ClassDef):
                cls_env, cls_aliases = dict(local_env), dict(local_aliases)
                for name in _mutated_names(stmts[idx + 1 :]):
                    cls_env.pop(name, None)
                _merge_aliases(
                    local_aliases, walk_stmts(stmt.body, cls_env, cls_aliases)
                )
                _merge_aliases(seen_aliases, local_aliases)
                continue
            _bind_assignment(stmt, local_env, local_aliases)
            _apply_named_exprs(stmt, local_env, local_aliases)
            _merge_aliases(seen_aliases, local_aliases)
            check_stmt_calls(stmt, local_env, local_aliases)
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                iter_sql = _eval_sql_expr(stmt.iter, local_env)
                target_names: set[str] = set()
                _collect_target_names(stmt.target, target_names)
                for_env, for_aliases = dict(local_env), dict(local_aliases)
                for name in _mutated_names(stmt.body) - target_names:
                    for_env.pop(name, None)
                _invalidate_sql_target(stmt.target, for_env)
                if iter_sql is not None:
                    _bind_target_names(stmt.target, iter_sql, for_env)
                branch_aliases = walk_stmts(stmt.body, for_env, for_aliases)
                orelse_env = dict(local_env)
                for name in _mutated_names(stmt.body):
                    orelse_env.pop(name, None)
                orelse_aliases = walk_stmts(
                    stmt.orelse, orelse_env, dict(local_aliases)
                )
                for name in _mutated_names([stmt]):
                    local_env.pop(name, None)
                _merge_aliases(local_aliases, branch_aliases)
                _merge_aliases(local_aliases, orelse_aliases)
                _merge_aliases(seen_aliases, local_aliases)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                _merge_aliases(
                    local_aliases, walk_stmts(stmt.body, local_env, local_aliases)
                )
                try_mutated = _mutated_names(stmt.body)
                handler_stmts: list[ast.stmt] = []
                for handler in stmt.handlers:
                    h_env = dict(local_env)
                    for name in try_mutated | (
                        {handler.name} if handler.name else set()
                    ):
                        h_env.pop(name, None)
                    _merge_aliases(
                        local_aliases,
                        walk_stmts(handler.body, h_env, dict(local_aliases)),
                    )
                    handler_stmts.extend(handler.body)
                else_env = dict(local_env)
                for name in try_mutated:
                    else_env.pop(name, None)
                _merge_aliases(
                    local_aliases,
                    walk_stmts(stmt.orelse, else_env, dict(local_aliases)),
                )
                fin_env = dict(local_env)
                prior = [*stmt.body, *handler_stmts, *stmt.orelse]
                for name in _mutated_names(prior):
                    fin_env.pop(name, None)
                _merge_aliases(
                    local_aliases,
                    walk_stmts(stmt.finalbody, fin_env, dict(local_aliases)),
                )
                for name in _mutated_names([stmt]):
                    local_env.pop(name, None)
                _merge_aliases(seen_aliases, local_aliases)
            elif child_blocks := list(_child_stmt_blocks(stmt)):
                for block in child_blocks:
                    child_env, child_aliases = dict(local_env), dict(local_aliases)
                    if isinstance(stmt, (ast.With, ast.AsyncWith)):
                        for item in stmt.items:
                            if item.optional_vars is not None:
                                _invalidate_sql_target(item.optional_vars, child_env)
                    if isinstance(stmt, ast.While):
                        for name in _mutated_names(stmt.body):
                            child_env.pop(name, None)
                    _merge_aliases(
                        local_aliases, walk_stmts(block, child_env, child_aliases)
                    )
                for name in _mutated_names([stmt]):
                    local_env.pop(name, None)
                _merge_aliases(seen_aliases, local_aliases)
        return seen_aliases

    # Pass 1: finalize module globals across top-level statements before functions.
    mod_env: dict[str, str] = {}
    mod_aliases: dict[str, str] = {}
    top_defs: list[ast.stmt] = [
        s
        for s in tree.body
        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    top_stmts = [
        s
        for s in tree.body
        if not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    for top in top_stmts:
        if list(_child_stmt_blocks(top)):
            mod_aliases.update(walk_stmts([top], mod_env, mod_aliases))
            for name in _mutated_names([top]):
                mod_env.pop(name, None)
        else:
            _bind_assignment(top, mod_env, mod_aliases)
            _apply_named_exprs(top, mod_env, mod_aliases)
            check_stmt_calls(top, mod_env, mod_aliases)
    for name in _global_decl_names(tree):
        mod_env.pop(name, None)
    for def_node in top_defs:
        if hasattr(def_node, "name"):
            mod_env.pop(def_node.name, None)
            mod_aliases.pop(def_node.name, None)
    mod_env.update(_collect_helper_returns(tree, mod_env))

    # Pass 2: walk every function and class entrypoint with finalized bindings.
    walk_stmts(top_defs, mod_env, mod_aliases)
    return violations
