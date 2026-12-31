import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {publicationDocument, publicationTables} from '../src/publication.ts';

const committed = JSON.parse(readFileSync(new URL('../publication.json', import.meta.url), 'utf8'));

test('publication.json lists every table the client schema names (run `npm run publication`)', () => {
  assert.deepEqual(committed, publicationDocument());
});

test('upstream names win over client keys, and columns sort', () => {
  // Shaped like schema.ts columns: each carries its type, some an upstream serverName.
  const tables = {scrubOwners: {serverName: 'users', columns: {userId: {type: 'string', serverName: 'user_id'}, id: {type: 'string'}}},
    tasks: {columns: {taskId: {type: 'string', serverName: 'task_id'}}}};
  assert.deepEqual(publicationTables(tables), [
    {table: 'tasks', columns: ['task_id']}, {table: 'users', columns: ['id', 'user_id']}]);
});

test('the login that is granted the columns is named once, beside the list', () => {
  assert.match(committed.zero_server_db_login, /^ge-dev-zero@.+\.iam$/);
});

test('model setup pages replicate their page columns, and no setup definition', /** Publish each setup table's page columns only. */ () => {
  const page = ['board_id', 'computed_at', 'page', 'page_id', 'page_orders', 'scores_stale', 'scores_updating', 'settings_id'];
  for (const name of ['analyze_model_stats', 'analyze_dataset_model_stats']) {
    assert.deepEqual(committed.tables.find(/** Locate the setup table. */ (entry: {table: string}) => entry.table === name).columns, page);
  }
  assert.equal(committed.tables.find(/** The settings table is not published. */ (entry: {table: string}) => entry.table === 'leaderboard_model_settings'), undefined);
});

test('the public site replicates its stored documents and admin-only listing timestamps without linking columns', /** Publish only non-linking columns on `public_benchmarks`. */ () => {
  const columns = /** One table's published columns. */ (name: string) => committed.tables.find(/** The table of that name. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('public_benchmark_parts'), ['digest', 'listing_id', 'part', 'value']);
  assert.deepEqual(columns('public_benchmarks'), ['benchmark_id', 'listed_at', 'listing_id', 'refreshed_at']);
});

test('custom benchmark header tables replicate approved columns and keep private tables unpublished', /** Pin the benchmark header allowlist. */ () => {
  const columns = /** One table's published columns. */ (name: string) => committed.tables.find(/** The table of that name. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('custom_benchmarks'), [
    'approved_task_count', 'archived_at', 'benchmark_id', 'capability_keys', 'created_at', 'deletion_started_at', 'description',
    'domain_keys', 'environment_keys', 'has_prompts', 'name', 'owner_id', 'published_at', 'tags',
    'taxonomy_version', 'updated_at', 'visibility',
  ]);
  assert.deepEqual(columns('custom_benchmark_keys'), ['benchmark_id', 'key']);
  assert.deepEqual(columns('custom_benchmark_shares'), ['benchmark_id', 'can_edit', 'user_id']);
  assert.deepEqual(columns('custom_benchmark_unapproved_counts'), ['benchmark_id', 'key', 'task_count']);
  assert.deepEqual(columns('custom_benchmark_behind_forks'), ['benchmark_id', 'has_updates', 'owner_id']);
  assert.equal(columns('custom_benchmark_tasks'), undefined);
  assert.equal(columns('behind_fork_asks'), undefined);
});

test('run list rows and their preference and outcome parts replicate approved columns only', /** Pin the run-list allowlist, so a widened schema fails here. */ () => {
  const table = /** Locate a published table's columns. */ (name: string) => committed.tables.find((entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(table('run_list_rows'), ['best_reward', 'computed_at', 'graded', 'grouped', 'has_reward', 'job_id', 'purged', 'row', 'status', 'status_rank',
    'submitted_at', 'submitted_by', 'task_id']);
  assert.deepEqual(table('run_list_keys'), ['job_id', 'key']);
  assert.deepEqual(table('run_list_parts'), ['has_outcomes', 'has_preference', 'job_id', 'key', 'outcomes', 'part', 'preference']);
  assert.equal(table('run_list_asks'), undefined);
});

test('run_groups replicates only its group id and source foreign keys', /** Pin the run_groups allowlist so no other metadata is published. */ () => {
  const columns = committed.tables.find(/** Locate the run_groups table. */ (entry: {table: string}) => entry.table === 'run_groups')?.columns;
  assert.deepEqual(columns, ['custom_benchmark_id', 'dataset_id', 'group_id']);
});

test('run_group_activity replicates the submitter and the active flag, and no progress', /** Pin the activity allowlist. */ () => {
  const columns = committed.tables.find(/** Locate the activity table. */ (entry: {table: string}) => entry.table === 'run_group_activity')?.columns;
  assert.deepEqual(columns, ['active', 'group_id', 'submitted_by']);
});

test('task_keys replicates the two columns a task is read through', /** Pin the task key allowlist. */ () => {
  assert.deepEqual(committed.tables.find((entry: {table: string}) => entry.table === 'task_keys')?.columns, ['key', 'task_id']);
});

test('trial_keys replicates the two columns a trial is read through', /** Pin the trial key allowlist. */ () => {
  assert.deepEqual(committed.tables.find((entry: {table: string}) => entry.table === 'trial_keys')?.columns, ['key', 'trial_id']);
});

test('trial seat scores publish sanitized parts and pending markers, not raw grades', /** Pin the seat-score allowlist. */ () => {
  const columns = /** Find a table's published columns. */ (name: string) => committed.tables.find((entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('trial_seat_score_parts'), [
    'grade_job_id', 'grade_purged', 'grade_trial_id', 'part', 'payload', 'root_job_id', 'root_purged',
    'root_trial_id', 'subject_job_id', 'subject_purged', 'subject_trial_id',
  ]);
  assert.deepEqual(columns('trial_seat_score_pending'), ['ask_id', 'job_id', 'scope']);
  assert.equal(columns('trial_seat_grade_reports'), undefined);
  assert.equal(columns('trial_seat_grades'), undefined);
});

test('run_group_keys replicates the two columns a group is read through, and the asks stay out', /** Pin the group key allowlist. */ () => {
  const columns = /** One table's published columns. */ (name: string) => committed.tables.find(/** The table of that name. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('run_group_keys'), ['group_id', 'key']);
  assert.equal(columns('run_group_summary_asks'), undefined);
});

test('analyze_page_keys replicates the three columns a stored page and its evidence are read through', /** Pin the page key allowlist. */ () => {
  assert.deepEqual(committed.tables.find(/** The page keys table. */ (entry: {table: string}) => entry.table === 'analyze_page_keys')?.columns, ['board_id', 'key', 'page_id']);
});

test('reader pages publish display data and grants without evidence, coverage or queues', /** Pin the three allowlists. */ () => {
  assert.deepEqual(columnsOf('analyze_reader_group_stats'), [
    'benchmark_id', 'board_id', 'computed_at', 'group_id', 'group_position', 'is_default', 'page', 'page_id', 'page_orders',
    'partition_id', 'scores_stale', 'scores_updating',
  ]);
  assert.deepEqual(columnsOf('analyze_reader_model_stats'), [
    'benchmark_id', 'board_id', 'computed_at', 'owner_computed_at', 'page', 'page_id', 'page_orders', 'scores_stale', 'scores_updating', 'settings_id',
  ]);
  assert.deepEqual(columnsOf('analyze_reader_page_grants'), [
    'benchmark_id', 'board_id', 'group_id', 'group_position', 'is_default', 'key', 'page_id', 'partition_id', 'settings_id', 'updating',
  ]);
  assert.equal(columnsOf('analyze_reader_page_inputs'), undefined);
  assert.equal(columnsOf('analyze_reader_page_asks'), undefined);
});

test('analyze_board_keys replicates the two columns a board is read through', /** Pin the board key allowlist. */ () => {
  assert.deepEqual(committed.tables.find(/** The board keys table. */ (entry: {table: string}) => entry.table === 'analyze_board_keys')?.columns, ['board_id', 'key']);
});

test('campaign_keys replicates the two columns a campaign is read through, and its pending rows stay out', /** Pin the campaign key allowlist. */ () => {
  const columns = /** One table's published columns. */ (name: string) => committed.tables.find(/** The table of that name. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('campaign_keys'), ['campaign_id', 'key']);
  assert.deepEqual(columns('campaign_comparisons'), ['campaign_id', 'payload']);
  assert.equal(columns('campaign_key_pending'), undefined);
});

test('the owner account tables publish only the columns the browser reads, and no secret', /** Pin the profile, key and repository allowlists. */ () => {
  const columns = /** One table's published columns. */ (name: string) => committed.tables.find(/** The table of that name. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('api_keys'), ['created_at', 'expires_at', 'label', 'last_used_at', 'prefix', 'revoked_at', 'user_id', 'workflow_id']);
  assert.deepEqual(columns('gateway_call_deletions'), ['generation', 'pending', 'user_id']);
  assert.equal(columns('gateway_call_records'), undefined);
  assert.equal(columns('gateway_call_work'), undefined);
  assert.deepEqual(columns('account_profile_rows'), ['building', 'first_name', 'github_username', 'heard_about', 'last_name', 'linkedin_url', 'onboarding_pending', 'profile_complete', 'record_gateway_calls', 'user_id', 'website_url']);
  assert.deepEqual(columns('repo_sources'), ['created_at', 'default_branch', 'full_name', 'github_repo_id', 'installation_id', 'manifest_path', 'owner_id', 'snapshot', 'snapshot_stale_at', 'source_id']);
  assert.deepEqual(columns('repo_benchmarks'), ['benchmark_id', 'import_id', 'manifest_path', 'source_id']);
  assert.ok(columns('custom_benchmarks')?.includes('archived_at'));
  assert.ok(columns('custom_benchmarks')?.includes('benchmark_id'));
  for (const table of ['api_keys', 'account_profile_rows', 'repo_sources', 'repo_benchmarks', 'custom_benchmarks']) {
    for (const column of columns(table)) assert.doesNotMatch(column, /hash|salt|secret|token|email/);
  }
});

test('the vault publishes only owner metadata, prepared usage and deployment options', /** Pin every Vault column and keep secret-bearing source tables private. */ () => {
  const columns = /** One table's published columns. */ (name: string) => committed.tables.find(/** Match the requested table. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('user_credentials'), [
    'admin_credential_id', 'created_at', 'credential_id', 'display_health', 'display_unusable_reason', 'expires_at',
    'hint', 'is_default', 'kind', 'label', 'last_used_at', 'provider', 'proxy_url', 'revoked_at', 'tailnet_id', 'user_id', 'vault_stated_balance', 'vault_usage',
  ]);
  assert.deepEqual(columns('credential_vault_options'), ['display_facts', 'id', 'options']);
  for (const name of ['user_credentials', 'credential_vault_options']) {
    for (const column of columns(name)) assert.doesNotMatch(column, /secret|fingerprint|generation|connector|token|usage_version/);
  }
  for (const name of ['credential_usage_reads', 'model_endpoints', 'endpoint_models', 'relay_slots']) assert.equal(columns(name), undefined);
});

// Review finding (docstrings sit inline before the callbacks), shown invalid: Code rule 2 asks a docstring of every function, an inline callback included.
test('accounts replicate their id, name, role and two counters, and the permission list, role and email stay a server read', /** Pin the accounts allowlist: of a profile only the display name and role reach a browser, never email or the permission list; the query server reads the stored list, role and email. */ () => {
  const columns = committed.tables.find(/** Locate the accounts table. */ (entry: {table: string}) => entry.table === 'users')?.columns;
  assert.deepEqual(columns, ['display_name', 'display_scrub_generation', 'permissions_generation', 'role', 'user_id']);
  assert.deepEqual(committed.server_reads, [{table: 'users', columns: ['user_id', 'permissions', 'role', 'email']}]);
});

test('org tables publish their display columns, and grants only non-secret columns', /** Pin the org allowlist. */ () => {
  const columns = /** One table's published columns. */ (name: string) => committed.tables.find(/** The table of that name. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('orgs'), ['display_name', 'github_installation_id', 'github_login', 'name']);
  assert.deepEqual(columns('org_members'), ['org', 'role', 'user_id']);
  assert.deepEqual(columns('github_installation_grants'), ['account_login', 'account_type', 'installation_id', 'user_id', 'verified_at']);
});

test('billing organizations publish no email, invitation, balance or charge', /** Pin the billing organization allowlist. */ () => {
  const columns = /** One table's published columns. */ (name: string) => committed.tables.find(/** The table of that name. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('organizations'), ['created_at', 'kind', 'name', 'organization_id']);
  assert.deepEqual(columns('organization_members'), ['created_at', 'organization_id', 'role', 'user_id']);
  for (const name of ['organization_invitations', 'organization_billing', 'ledger_entries', 'compute_charges']) assert.equal(columns(name), undefined, `${name} must stay unpublished`);
});

test('canonical datasets and publications publish approved Library and header columns only', /** Pin datasets and canonical_dataset_publications allowlists. */ () => {
  const columns = /** One table's published columns. */ (name: string) => committed.tables.find(/** The table of that name. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('datasets'), ['dataset_id', 'description', 'name', 'org', 'task_count']);
  assert.deepEqual(columns('canonical_dataset_publications'), [
    'converter_name', 'converter_version', 'created_at', 'dataset_id', 'harbor_version', 'is_current',
    'license_expression', 'license_source', 'name', 'notices', 'signed_in_scored_run_count',
    'source_digest', 'source_published_at', 'source_revision_kind', 'source_revision_value', 'source_upstream', 'version',
  ]);
  for (const hidden of ['created_by', 'manifest_digest', 'manifest_format', 'public_scored_run_count']) {
    assert.equal(columns('canonical_dataset_publications')?.includes(hidden), false, `${hidden} must stay unpublished`);
  }
  assert.equal(columns('canonical_dataset_tasks'), undefined);
  assert.equal(columns('canonical_dataset_components'), undefined);
  assert.deepEqual(columns('benchmark_facet_pairs'), [
    'capability_key', 'capability_label', 'dataset_id', 'domain_key', 'domain_label', 'pair_id',
  ]);
  assert.deepEqual(columns('benchmark_facet_counts'), [
    'capability_key', 'count_id', 'dataset_id', 'domain_key', 'task_count',
  ]);
  assert.deepEqual(columns('benchmark_facet_summaries'), ['dataset_id', 'pairs']);
  assert.deepEqual(columns('benchmark_facet_stale'), ['dataset_id', 'mark_id']);
  assert.deepEqual(columns('benchmark_facet_count_stale'), ['dataset_id', 'mark_id']);
  assert.deepEqual(columns('benchmark_facet_summary_stale'), ['dataset_id', 'mark_id']);
  assert.deepEqual(columns('benchmark_facet_viewer_only_counts'), ['dataset_id', 'key', 'member_count']);
  assert.deepEqual(columns('benchmark_facet_viewer_only_stale'), ['dataset_id', 'mark_id']);
  assert.deepEqual(columns('site_counts'), [
    'facet_counts_taxonomy_version', 'facet_summaries_taxonomy_version', 'facets_taxonomy_version', 'id', 'viewer_only_facet_counts_ready',
  ]);
});

/** One published table's columns, for the People directory pin beside the accounts pin. */
function columnsOf(name: string): string[] | undefined {
  return committed.tables.find((entry: {table: string}) => entry.table === name)?.columns;
}

test('campaign boards publish the viewer rows and the starter answer', /** Pin the board's shared and viewer columns. */ () => {
  assert.deepEqual(columnsOf('campaign_viewers'), ['campaign_id', 'contributor_ref', 'group_ids', 'is_starter', 'user_id']);
  const campaigns = columnsOf('campaigns') ?? [];
  for (const column of ['setup', 'config_digest', 'starter_may_end']) assert.ok(campaigns.includes(column), column);
});

test('Vault endpoints publish only prepared display and liveness columns', /** Guard private source fields and dirty versions from replication. */ () => {
  const columns = /** Locate one table's published columns. */ (name: string) =>
    committed.tables.find(/** Match the upstream name. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('vault_endpoint_rows'), ['created_at', 'display', 'endpoint_id', 'label', 'last_seen_at', 'revoked_at', 'status', 'user_id']);
  for (const source of ['model_endpoints', 'endpoint_models', 'relay_slots']) assert.equal(columns(source), undefined);
});

test('activity tables publish only owner-scoped aggregate counts, never per-row launch sources', /** Pin the three Activity count tables and keep analyses, chats, and generations unpublished. */ () => {
  assert.deepEqual(columnsOf('activity_in_flight_counts'), ['count', 'name', 'owner_key', 'source', 'source_table', 'status']);
  assert.deepEqual(columnsOf('activity_in_flight_deltas'), ['delta', 'delta_id', 'name', 'owner_key', 'source', 'source_table', 'status']);
  assert.deepEqual(columnsOf('activity_launch_buckets'), ['bucket_at', 'launches', 'owner_key', 'plugin', 'source_table', 'user_id', 'user_key']);
  for (const sourceTable of ['analyses', 'task_qa_sessions', 'skill2env_generations']) {
    assert.equal(columnsOf(sourceTable), undefined);
  }
});


test('verdicts publish only the owner marker and deferred roster fields', /** Pin the private roster publication allowlist. */ () => {
  assert.deepEqual(columnsOf('agent_verdict_viewers'), ['cards_version', 'dirty_version', 'user_id']);
  assert.deepEqual(columnsOf('agent_verdicts'), ['context', 'harness', 'position', 'reprobe_due', 'user_id', 'verdict']);
  assert.deepEqual(columnsOf('agent_pick_cards'), ['card', 'harness', 'user_id']);
  assert.equal(columnsOf('agent_verdict_inputs'), undefined);
  assert.deepEqual(columnsOf('judge_sources'), ['credential_key', 'position', 'shared_provider_id', 'source', 'source_id', 'user_id']);
  assert.deepEqual(columnsOf('judge_shared_models'), ['models', 'provider_id']);
});

test('repo imports publish only display columns and keep internal scan and review payloads private', /** Pin repo_imports and repo_import_tasks allowlists and unpublished helper tables. */ () => {
  assert.deepEqual(columnsOf('repo_imports'), ['commit_sha', 'created_at', 'finished_at', 'import_id', 'manifest_path', 'reason', 'source_id', 'state']);
  assert.deepEqual(columnsOf('repo_import_tasks'), ['has_review_snapshot', 'import_id', 'path', 'reason', 'state', 'task_id', 'trusted']);
  assert.equal(columnsOf('repo_import_trees'), undefined);
  assert.equal(columnsOf('repo_blob_objects'), undefined);
});

test('stored dataset rounds publish the header gates, the public row by its random key and the latest analysis, and never the payload or digest', /** Pin the stored rounds allowlist (STA-1019). */ () => {
  assert.deepEqual(columnsOf('stored_dataset_rounds'), [
    'complete_round_count', 'dataset_id', 'public_rows', 'published', 'scores_stale', 'scores_updating', 'stored_at', 'task_count', 'task_modes']);
  assert.deepEqual(columnsOf('stored_dataset_round_rows'), [
    'complete', 'completed_at', 'covered_tasks', 'dataset_id', 'has_public_gap', 'missing_ordinals', 'public_row', 'round_id', 'round_number',
    'row_id', 'score', 'tie_rank']);
  assert.deepEqual(columnsOf('completed_rounds'), ['latest_analysis_id', 'round_id']);
  // The raw payload holds the evaluation config, judge routes, credential sources and user ids; the digest is over argument text.
  for (const withheld of ['payload', 'config_digest', 'round_pool', 'task_ids', 'trial_ids', 'gap_task_ids', 'withdrawal_seq',
    'member_trial_ids', 'membership_digest', 'board_id', 'computed_at']) {
    for (const table of ['stored_dataset_rounds', 'stored_dataset_round_rows', 'completed_rounds']) {
      assert.ok(!(columnsOf(table) ?? []).includes(withheld), `${table}.${withheld}`);
    }
  }
  assert.equal(columnsOf('configuration_observed_efforts'), undefined);
});

test('public Run scores publish the versioned answer without its proof', /** Keep the private source and work tables out. */ () => {
  assert.deepEqual(columnsOf('public_benchmark_rounds'), ['answer', 'benchmark_id', 'key', 'page_version']);
  for (const name of ['stored_benchmark_rounds', 'stored_benchmark_round_rows', 'public_benchmark_round_asks',
    'public_benchmark_round_pending', 'public_benchmark_round_watches']) assert.equal(columnsOf(name), undefined, name);
});

test('authorized Run scores publish the versioned answer and its audience without its proof', /** The three upstream columns stay in Postgres. */ () => {
  assert.deepEqual(columnsOf('authorized_benchmark_rounds'), ['answer', 'benchmark_id', 'key', 'organization_id', 'page_version', 'priority']);
});

test('a public Analyze answer and outcome replicate every column the selection and key read, and the writer\'s queue stays out', /** Pin the public Analyze allowlist. */ () => {
  const columns = /** One table's published columns. */ (name: string) => committed.tables.find(/** The table of that name. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('public_analyze_boards'), ['benchmark_id', 'board_id', 'computed_at', 'group_id', 'is_default', 'judge_board_id', 'judge_computed_at', 'key', 'partition_id', 'settings_id', 'status']);
  assert.deepEqual(columns('public_analyze_states'), ['benchmark_id', 'board_id', 'group_id', 'is_default', 'key', 'partition_id', 'settings_id', 'waiting']);
  // A grant's `parts` and `judgeParts` relations send these columns to every signed-in reader.
  assert.deepEqual(columns('analyze_board_parts'), ['board_id', 'digest', 'part', 'value']);
  for (const name of ['public_analyze_access', 'public_analyze_asks', 'public_analyze_inputs', 'public_analyze_pending', 'public_analyze_rebuilds', 'public_analyze_markers']) assert.equal(columns(name), undefined, name);
});

test('authorized Analyze board grants and states publish their selection and priority columns, and archive captures stay out', /** Pin the authorized Analyze allowlist (ADR-0125). */ () => {
  assert.deepEqual(columnsOf('analyze_board_grants'), [
    'board_id', 'computed_at', 'group_id', 'is_default', 'judge_board_id', 'judge_computed_at', 'key', 'owner_id', 'owner_kind', 'partition_id', 'priority', 'settings_id', 'status',
  ]);
  assert.deepEqual(columnsOf('analyze_board_states'), [
    'board_id', 'group_id', 'is_default', 'key', 'owner_id', 'owner_kind', 'partition_id', 'priority', 'settings_id', 'waiting',
  ]);
  assert.equal(columnsOf('public_analyze_archives'), undefined);
});

test('ranked search publishes compact task fields and metrics without source documents', /** Check the upstream column grants. */ () => {
  assert.deepEqual(columnsOf('tasks'), ['app_slugs', 'difficulty', 'digest', 'name', 'task_id', 'title']);
  assert.deepEqual(columnsOf('task_search_mcps'), ['digest', 'names', 'task_id']);
  assert.deepEqual(columnsOf('task_search_metrics'), [
    'audience', 'difficulty_band', 'digest', 'mean_score', 'model_count', 'source', 'strongest_score', 'task_id', 'typical_runtime_sec', 'weakest_score',
  ]);
  assert.deepEqual(columnsOf('benchmark_search_metrics'), [
    'audience', 'dataset_id', 'difficulty_band', 'mean_score', 'model_count', 'scored_task_count', 'source', 'strongest_score', 'total_task_count',
    'typical_runtime_sec', 'weakest_score',
  ]);
  assert.equal(columnsOf('task_metadata_documents'), undefined);
  assert.equal(columnsOf('task_public_score_snapshots'), undefined);
  assert.equal(columnsOf('benchmark_public_score_snapshots'), undefined);
});
