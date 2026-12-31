import {boolean, createBuilder, createSchema, definePermissions, json, number, relationships, string, table} from '@rocicorp/zero';
import type {SearchAxis} from './search-words.ts';
import {publicBenchmarkParts} from './public-schema.ts';
import {createExtraRelationships, extraTables} from './schema-extensions.ts';

// `people.names` sends any signed-in account these rows whole, so the display name and role are its only profile columns, never email or permissions.
// Review finding (another account is sent this account's permission counter), left as designed: Zero sends a row whole, and the counter
// says only that the list changed (the list is a server read, sent to no browser); it names no key or grant (`security-threat-model.md`).
const scrubOwners = table('scrubOwners').from('users').columns({
  userId: string().from('user_id'), displayName: string().from('display_name').optional(), role: string(),
  displayScrubGeneration: number().from('display_scrub_generation'),
  permissionsGeneration: number().from('permissions_generation'),
}).primaryKey('userId');
// One account's owner-only profile row and call-record switch, written by the database with
// `users`; no email, hash or token is copied here.
const accountProfile = table('accountProfile').from('account_profile_rows').columns({
  userId: string().from('user_id'), firstName: string().from('first_name').optional(),
  lastName: string().from('last_name').optional(), githubUsername: string().from('github_username').optional(),
  linkedinUrl: string().from('linkedin_url').optional(), websiteUrl: string().from('website_url').optional(),
  building: string().optional(), heardAbout: string().from('heard_about').optional(),
  onboardingPending: boolean().from('onboarding_pending').optional(),
  profileComplete: boolean().from('profile_complete'), recordGatewayCalls: boolean().from('record_gateway_calls'),
}).primaryKey('userId');
// Owner-only Activity counts and uncontended deltas; per-row launch sources stay out of Zero.
const activityInFlightCounts = table('activityInFlightCounts').from('activity_in_flight_counts').columns({
  sourceTable: string().from('source_table'), source: string(), name: string(), status: string(),
  count: number(), ownerKey: string().from('owner_key'),
}).primaryKey('sourceTable', 'source', 'name', 'status');
const activityInFlightDeltas = table('activityInFlightDeltas').from('activity_in_flight_deltas').columns({
  deltaId: number().from('delta_id'), sourceTable: string().from('source_table'), source: string(),
  name: string(), status: string(), delta: number(), ownerKey: string().from('owner_key'),
}).primaryKey('deltaId');
const activityLaunchBuckets = table('activityLaunchBuckets').from('activity_launch_buckets').columns({
  sourceTable: string().from('source_table'), plugin: string(), userKey: string().from('user_key'),
  bucketAt: number().from('bucket_at'), userId: string().from('user_id').optional(),
  launches: number(), ownerKey: string().from('owner_key'),
}).primaryKey('sourceTable', 'plugin', 'userKey', 'bucketAt');
// Named columns only: the salt, hash and secret stay behind REST.
const apiKeys = table('apiKeys').from('api_keys').columns({
  prefix: string(), userId: string().from('user_id'), label: string().optional(),
  workflowId: string().from('workflow_id').optional(),
  createdAt: number().from('created_at'), lastUsedAt: number().from('last_used_at').optional(),
  expiresAt: number().from('expires_at').optional(), revokedAt: number().from('revoked_at').optional(),
}).primaryKey('prefix');
// Only the owner's deletion status and its ordering counter; no cutoff or account tombstone.
const gatewayCallDeletions = table('gatewayCallDeletions').from('gateway_call_deletions').columns({
  userId: string().from('user_id'), pending: boolean(), generation: number(),
}).primaryKey('userId');
// Per-key aggregate display fields only; raw call records and storage references stay private.
const gatewayKeyRuns = table('gatewayKeyRuns').from('gateway_key_runs').columns({
  userId: string().from('user_id'), seKeyPrefix: string().from('se_key_prefix'), runId: string().from('run_id'),
  hasSession: boolean().from('has_session'), callCount: number().from('call_count'),
  promptTokens: number().from('prompt_tokens'), promptTokensKnown: number().from('prompt_tokens_known'),
  completionTokens: number().from('completion_tokens'), completionTokensKnown: number().from('completion_tokens_known'),
  cacheReadTokens: number().from('cache_read_tokens'), cacheReadTokensKnown: number().from('cache_read_tokens_known'),
  cacheWriteTokens: number().from('cache_write_tokens'), cacheWriteTokensKnown: number().from('cache_write_tokens_known'),
  costUsd: number().from('cost_usd'), costUsdKnown: number().from('cost_usd_known'),
  startedAt: number().from('started_at').optional(), endedAt: number().from('ended_at').optional(),
}).primaryKey('userId', 'seKeyPrefix', 'runId');
// Owner-visible metadata and prepared allowance only; private guards and vault references are never replicated.
const userCredentials = table('userCredentials').from('user_credentials').columns({
  credentialId: string().from('credential_id'), userId: string().from('user_id'), provider: string(), kind: string(), label: string(), hint: string(),
  isDefault: boolean().from('is_default'), createdAt: number().from('created_at'), lastUsedAt: number().from('last_used_at').optional(),
  expiresAt: number().from('expires_at').optional(), revokedAt: number().from('revoked_at').optional(),
  displayHealth: string().from('display_health').optional(), displayUnusableReason: string().from('display_unusable_reason').optional(),
  proxyUrl: string().from('proxy_url').optional(),
  tailnetId: string().from('tailnet_id').optional(),
  adminCredentialId: string().from('admin_credential_id').optional(), vaultStatedBalance: json().from('vault_stated_balance').optional(),
  vaultUsage: json().from('vault_usage').optional(),
}).primaryKey('credentialId');
// One deployment's registry-derived options and display facts, containing only public format and setting values.
const credentialVaultOptions = table('credentialVaultOptions').from('credential_vault_options').columns({
  id: string(), options: json(), displayFacts: json().from('display_facts'),
}).primaryKey('id');
// A viewer's built marker and deferred verdicts, scoped to the token owner.
const agentVerdictViewers = table('agentVerdictViewers').from('agent_verdict_viewers').columns({
  userId: string().from('user_id'), dirtyVersion: string().from('dirty_version').optional(), cardsVersion: string().from('cards_version').optional(),
}).primaryKey('userId');
const agentVerdicts = table('agentVerdicts').from('agent_verdicts').columns({
  userId: string().from('user_id'), context: string(), harness: string(), position: number(),
  verdict: json(), reprobeDue: boolean().from('reprobe_due'),
}).primaryKey('userId', 'context', 'harness');
// The card each saved plugin pick opens on, read only through its owner's marker.
const agentPickCards = table('agentPickCards').from('agent_pick_cards').columns({
  userId: string().from('user_id'), harness: string(), card: json(),
}).primaryKey('userId', 'harness');
// One viewer's default judge sources and, under a credential's id, the sources that credential changes.
const judgeSources = table('judgeSources').from('judge_sources').columns({
  userId: string().from('user_id'), credentialKey: string().from('credential_key'), sourceId: string().from('source_id'),
  position: number(), sharedProviderId: string().from('shared_provider_id').optional(), source: json(),
}).primaryKey('userId', 'credentialKey', 'sourceId');
// A default model list many viewers share, read only through a viewer's own source row.
const judgeSharedModels = table('judgeSharedModels').from('judge_shared_models').columns({
  providerId: string().from('provider_id'), models: json(),
}).primaryKey('providerId');
// Only owner-visible endpoint display fields; source rows and dirty versions remain private.
const vaultEndpoints = table('vaultEndpoints').from('vault_endpoint_rows').columns({
  endpointId: string().from('endpoint_id'), userId: string().from('user_id'), createdAt: number().from('created_at'),
  revokedAt: number().from('revoked_at').optional(), status: string(), lastSeenAt: number().from('last_seen_at').optional(),
  label: string().optional(), display: json().optional(),
}).primaryKey('endpointId');
// Plugin cards the API writes at start, and the saved picks beside them; no row says who saved a switch.
const pluginCards = table('pluginCards').from('plugin_cards').columns({
  plugin: string(), launch: string(), card: json(),
}).primaryKey('plugin');
// The harness catalog the API writes at start, and why each source view has no source here.
const harnessCatalog = table('harnessCatalog').from('harness_catalog').columns({
  id: string(), position: number(), item: json(),
  originalUnavailable: string().from('original_unavailable').optional(), adapterUnavailable: string().from('adapter_unavailable').optional(),
}).primaryKey('id');
// Saved source forms and provider checks only; credentials and trigger state stay private.
const pluginSourceDisplays = table('pluginSourceDisplays').from('plugin_source_displays').columns({
  plugin: string(), revision: number(), view: json(),
}).primaryKey('plugin');
// Review finding (cap `agentOptions` before replicating it), kept: no measured or
// experienced incident calls for a size limit (CLAUDE.md, Code rule 12).
/** The columns one saved plugin pick keeps, the same in each of its three tables. */
const pickColumns = {
  agent: string().optional(), model: string().optional(), pickedModel: string().from('picked_model').optional(),
  agentOptions: json().from('agent_options'), credentialId: string().from('credential_id').optional(),
  viaGateway: boolean().from('via_gateway'), updatedAt: number().from('updated_at'),
};
const pluginSettings = table('pluginSettings').from('plugin_settings').columns({plugin: string(), ...pickColumns}).primaryKey('plugin');
const pluginRoleSettings = table('pluginRoleSettings').from('plugin_role_settings')
  .columns({plugin: string(), role: string(), ...pickColumns}).primaryKey('plugin', 'role');
const userPluginPicks = table('userPluginPicks').from('user_plugin_picks')
  .columns({userId: string().from('user_id'), plugin: string(), role: string(), ...pickColumns}).primaryKey('userId', 'plugin', 'role');
// A service slot stores only the viewer's vault reference.
const userPluginCredentials = table('userPluginCredentials').from('user_plugin_credentials').columns({
  userId: string().from('user_id'), plugin: string(), slot: string(),
  credentialId: string().from('credential_id').optional(),
}).primaryKey('userId', 'plugin', 'slot');
// Plugin run history summaries; `ownerId` is NULL for shared runs and the submitter for owner-only runs.
const pluginHistoryRuns = table('pluginHistoryRuns').from('plugin_history_runs').columns({
  analysisId: string().from('analysis_id'), plugin: string(), createdAt: string().from('created_at'),
  targetKind: string().from('target_kind'), status: string(), producer: string(), model: string().optional(),
  ownerId: string().from('owner_id').optional(),
}).primaryKey('analysisId');
/** The safe file metadata the REST conversation list returns, with its original field names. */
type PluginConversationFile = {index: number; path: string; format: string; atif_status: string | null; size_bytes: number};
const pluginHistoryConversations = table('pluginHistoryConversations').from('plugin_history_conversations').columns({
  sessionId: string().from('session_id'), plugin: string(), createdAt: string().from('created_at'),
  ownerId: string().from('owner_id'), status: string(), agent: string(), model: string(), files: json<PluginConversationFile[]>(),
}).primaryKey('sessionId');
// One repository its owner connected through the GitHub App; its eval-set links follow it.
const repoSources = table('repoSources').from('repo_sources').columns({
  sourceId: string().from('source_id'), ownerId: string().from('owner_id'),
  installationId: number().from('installation_id'), githubRepoId: number().from('github_repo_id'),
  fullName: string().from('full_name'), defaultBranch: string().from('default_branch'),
  manifestPath: string().from('manifest_path'), createdAt: number().from('created_at'),
  snapshot: json().optional(), snapshotStaleAt: number().from('snapshot_stale_at').optional(),
}).primaryKey('sourceId');
// One repository eval-set import; internal manifest, review and scan config stay in PostgreSQL.
const repoImports = table('repoImports').from('repo_imports').columns({
  importId: string().from('import_id'), sourceId: string().from('source_id'),
  manifestPath: string().from('manifest_path').optional(), commitSha: string().from('commit_sha'),
  state: string(), reason: string().optional(),
  createdAt: number().from('created_at'), finishedAt: number().from('finished_at').optional(),
}).primaryKey('importId');
// One task folder of a repository import; internal tree hash, role and review snapshot stay in PostgreSQL.
const repoImportTasks = table('repoImportTasks').from('repo_import_tasks').columns({
  importId: string().from('import_id'), path: string(), state: string(),
  taskId: string().from('task_id').optional(), trusted: boolean(), reason: string().optional(),
  hasReviewSnapshot: boolean().from('has_review_snapshot'),
}).primaryKey('importId', 'path');
// One org a task identity's `org` names; only the columns the Settings page shows.
const orgs = table('orgs').from('orgs').columns({
  name: string(), displayName: string().from('display_name').optional(),
  githubLogin: string().from('github_login').optional(),
  githubInstallationId: number().from('github_installation_id').optional(),
}).primaryKey('name');
// One named member of an org; GitHub-only members come from the grant rows instead.
const orgMembers = table('orgMembers').from('org_members').columns({
  org: string(), userId: string().from('user_id'), role: string(),
}).primaryKey('org', 'userId');
// One user's GitHub App grant; a linked org's installation makes its fresh rows members.
const githubInstallationGrants = table('githubInstallationGrants').from('github_installation_grants').columns({
  userId: string().from('user_id'), installationId: number().from('installation_id'),
  accountLogin: string().from('account_login'), accountType: string().from('account_type'),
  verifiedAt: number().from('verified_at'),
}).primaryKey('userId', 'installationId');
// A billing organization, not a task org (`okf/architectures/organizations.md`); who created it stays unpublished.
const billingOrganizations = table('billingOrganizations').from('organizations').columns({
  organizationId: string().from('organization_id'), name: string(), kind: string(), createdAt: number().from('created_at'),
}).primaryKey('organizationId');
// One account's role in a billing organization; its name comes from `users`, and no email is published.
const billingOrganizationMembers = table('billingOrganizationMembers').from('organization_members').columns({
  organizationId: string().from('organization_id'), userId: string().from('user_id'), role: string(), createdAt: number().from('created_at'),
}).primaryKey('organizationId', 'userId');
// The benchmark each eval set of a connected repository keeps.
const repoBenchmarks = table('repoBenchmarks').from('repo_benchmarks').columns({
  benchmarkId: string().from('benchmark_id'), sourceId: string().from('source_id'),
  manifestPath: string().from('manifest_path').optional(), importId: string().from('import_id').optional(),
}).primaryKey('benchmarkId');
// Custom benchmark header fields (`archived_at` + `benchmark_id` also feed `STA-130` repo links);
// membership (`custom_benchmark_tasks`), unfiltered `task_count`, and owner display name (`users`) remain excluded.
const customBenchmarks = table('customBenchmarks').from('custom_benchmarks').columns({
  benchmarkId: string().from('benchmark_id'), ownerId: string().from('owner_id'), name: string(), description: string(), visibility: string(),
  publishedAt: number().from('published_at').optional(), domainKeys: json<string[]>().from('domain_keys'),
  capabilityKeys: json<string[]>().from('capability_keys'), environmentKeys: json<string[]>().from('environment_keys'),
  taxonomyVersion: string().from('taxonomy_version'), tags: json<string[]>(), approvedTaskCount: number().from('approved_task_count'),
  hasPrompts: boolean().from('has_prompts'), deletionStartedAt: number().from('deletion_started_at').optional(),
  archivedAt: number().from('archived_at').optional(), updatedAt: number().from('updated_at'), createdAt: number().from('created_at'),
}).primaryKey('benchmarkId');
const customBenchmarkKeys = table('customBenchmarkKeys').from('custom_benchmark_keys').columns({
  benchmarkId: string().from('benchmark_id'), key: string(),
}).primaryKey('benchmarkId', 'key');
const customBenchmarkShares = table('customBenchmarkShares').from('custom_benchmark_shares').columns({
  benchmarkId: string().from('benchmark_id'), userId: string().from('user_id'), canEdit: boolean().from('can_edit'),
}).primaryKey('benchmarkId', 'userId');
const customBenchmarkUnapprovedCounts = table('customBenchmarkUnapprovedCounts').from('custom_benchmark_unapproved_counts').columns({
  benchmarkId: string().from('benchmark_id'), key: string(), taskCount: number().from('task_count'),
}).primaryKey('benchmarkId', 'key');
// Admin-only listing timestamps; `listing_id` is Postgres's PK (`benchmark_id` is unique) while `settings_id`, `listed_by`, and `source_digests` stay unpublished.
const publicBenchmarks = table('publicBenchmarks').from('public_benchmarks').columns({
  listingId: string().from('listing_id'), benchmarkId: string().from('benchmark_id'),
  listedAt: number().from('listed_at'), refreshedAt: number().from('refreshed_at').optional(),
}).primaryKey('listingId');
// Owner-only behind-forks summary flag; `owner_id` scopes Zero reads strictly to the benchmark owner.
const customBenchmarkBehindForks = table('customBenchmarkBehindForks').from('custom_benchmark_behind_forks').columns({
  benchmarkId: string().from('benchmark_id'), ownerId: string().from('owner_id'), hasUpdates: boolean().from('has_updates'),
}).primaryKey('benchmarkId');
// A custom benchmark's member projection, gated by both `custom_benchmark_keys` and `task_keys`.
const customBenchmarkTaskMembers = table('customBenchmarkTaskMembers').from('custom_benchmark_task_members').columns({
  benchmarkId: string().from('benchmark_id'), ordinal: number(), taskId: string().from('task_id'),
  taskDigest: string().from('task_digest'), contributorId: string().from('contributor_id'),
  org: string(), name: string(), title: string(),
  domain: string().optional(), category: string().optional(), difficulty: string().optional(),
  tags: json<string[]>(), appSlugs: json<string[]>().from('app_slugs'),
  primaryDomainKey: string().from('primary_domain_key').optional(),
  primaryCapabilityKey: string().from('primary_capability_key').optional(),
  visibility: string(), provenance: string(), state: string(),
  version: number(), digest: string(), forkedFromDigest: string().from('forked_from_digest').optional(),
  createdAt: number().from('created_at'),
  signedInRunCount: number().from('signed_in_run_count'),
  signedInGradedTrialCount: number().from('signed_in_graded_trial_count'),
  runReadiness: json().from('run_readiness').optional(),
}).primaryKey('benchmarkId', 'ordinal');
// Settings reads the signed-in REST list fields; worker paths and admission reports stay private.
const datasetPipelineDefinitions = table('datasetPipelineDefinitions').from('dataset_pipeline_definitions').columns({
  definitionId: string().from('definition_id'), catalogDatasetId: string().from('catalog_dataset_id'),
  manifestPath: string().from('manifest_path'), sourceId: string().from('source_id'), sourceRevision: string().from('source_revision'),
  family: string(), readiness: string(), taskCount: number().from('task_count'), adapterName: string().from('adapter_name'),
  adapterVersion: string().from('adapter_version'), mappingDigest: string().from('mapping_digest'), catalogDigest: string().from('catalog_digest'),
  blockedReasons: json<string[]>().from('blocked_reasons'), active: boolean(), observedAt: number().from('observed_at'),
}).primaryKey('definitionId');
const datasetPipelineRuns = table('datasetPipelineRuns').from('dataset_pipeline_runs').columns({
  runId: string().from('run_id'), definitionId: string().from('definition_id'), workflowId: string().from('workflow_id').optional(),
  status: string(), stage: string(), requestedBy: string().from('requested_by'), forceAdd: boolean().from('force_add'),
  conversionIdentity: string().from('conversion_identity'), manifestDigest: string().from('manifest_digest').optional(),
  publicationDatasetId: string().from('publication_dataset_id').optional(), taskTotal: number().from('task_total').optional(),
  failureTotal: number().from('failure_total').optional(), logicalBytes: number().from('logical_bytes').optional(),
  uniqueBytes: number().from('unique_bytes').optional(), dedupRatio: number().from('dedup_ratio').optional(),
  uploadProgress: json().from('upload_progress').optional(), retryAt: number().from('retry_at').optional(),
  walkSeconds: number().from('walk_seconds').optional(), uploadSeconds: number().from('upload_seconds').optional(),
  replayVerified: boolean().from('replay_verified').optional(), errorCode: string().from('error_code').optional(),
  errorDetail: string().from('error_detail').optional(), createdAt: number().from('created_at'),
  startedAt: number().from('started_at').optional(), finishedAt: number().from('finished_at').optional(),
}).primaryKey('runId');
// A canonical benchmark's public member row, with the task fields the Tasks table prints.
const canonicalDatasetTaskMembers = table('canonicalDatasetTaskMembers').from('canonical_dataset_task_members').columns({
  datasetId: string().from('dataset_id'), ordinal: number().from('ordinal'), taskId: string().from('task_id'),
  taskDigest: string().from('task_digest'), org: string(), name: string(), title: string(),
  domain: string().optional(), category: string().optional(), difficulty: string().optional(),
  tags: json(), appSlugs: json().from('app_slugs'), primaryDomainKey: string().from('primary_domain_key').optional(),
  primaryCapabilityKey: string().from('primary_capability_key').optional(), visibility: string(), provenance: string(), state: string(),
  version: number(), digest: string(), forkedFromDigest: string().from('forked_from_digest').optional(), createdAt: number().from('created_at'),
  searchText: string().from('search_text'),
  signedInRunCount: number().from('signed_in_run_count'),
  signedInGradedTrialCount: number().from('signed_in_graded_trial_count'),
  runReadiness: json().from('run_readiness').optional(),
}).primaryKey('datasetId', 'ordinal');
// Sparse per-viewer (`user:<id>`) or operator (`audience:evidence`) counts where a viewer differs from baseline.
const canonicalTaskViewerCounts = table('canonicalTaskViewerCounts').from('canonical_task_viewer_counts').columns({
  key: string(), taskOrg: string().from('task_org'), taskName: string().from('task_name'),
  runCount: number().from('run_count'), gradedTrialCount: number().from('graded_trial_count'),
}).primaryKey('key', 'taskOrg', 'taskName');
// The source benchmark fact is shared by every membership of the same task; pending facts are not served.
const benchmarkMemberForkFacts = table('benchmarkMemberForkFacts').from('benchmark_member_fork_facts').columns({
  taskId: string().from('task_id'), sourceBenchmark: string().from('source_benchmark').optional(), ready: boolean(),
}).primaryKey('taskId');
// Each account's origin, including explicit null, with the task ids needed to recheck visibility.
const benchmarkMemberForkOrigins = table('benchmarkMemberForkOrigins').from('benchmark_member_fork_origins').columns({
  taskId: string().from('task_id'), viewerId: string().from('viewer_id'), origin: json().optional(),
  originTaskId: string().from('origin_task_id').optional(), latestTaskId: string().from('latest_task_id').optional(),
}).primaryKey('taskId', 'viewerId');
// Search results use task columns directly, including versions with no prepared workspace.
const searchTasks = table('searchTasks').from('tasks').columns({
  taskId: string().from('task_id'), digest: string(), name: string(), title: string(),
  appSlugs: json<string[]>().from('app_slugs'), difficulty: string().optional(),
}).primaryKey('taskId');
const taskSearchKeyed = table('taskSearchKeyed').from('task_search_keyed').columns({
  taskId: string().from('task_id'), digest: string(), name: string(), title: string(), searchText: string().from('search_text'),
  facets: json<Partial<Record<SearchAxis, (string | number)[]>>>(),
}).primaryKey('taskId');
const benchmarkSearchWords = table('benchmarkSearchWords').from('benchmark_search_words').columns({
  word: string(), datasetId: string().from('dataset_id'), directScore: number().from('direct_score'),
  taskCount: number().from('task_count'), bestScore: number().from('best_score'), hits: string(),
}).primaryKey('word', 'datasetId');
const benchmarkSearchFacets = table('benchmarkSearchFacets').from('benchmark_search_facets').columns({
  datasetId: string().from('dataset_id'), axis: string<SearchAxis>(), vals: json<ReadonlyArray<readonly [string | number, number, string]>>(),
}).primaryKey('datasetId', 'axis');
const taskSearchMcps = table('taskSearchMcps').from('task_search_mcps').columns({
  taskId: string().from('task_id'), digest: string(), names: json<string[]>(),
}).primaryKey('taskId');
const searchMetricColumns = {
  audience: string<'public' | 'signed_in'>(), source: string<'internal_ge' | 'public_leaderboard' | 'blended'>(),
  modelCount: number().from('model_count'), strongestScore: number().from('strongest_score').optional(),
  weakestScore: number().from('weakest_score').optional(), meanScore: number().from('mean_score').optional(),
  difficultyBand: string().from('difficulty_band').optional(), typicalRuntimeSec: number().from('typical_runtime_sec').optional(),
};
const taskSearchMetrics = table('taskSearchMetrics').from('task_search_metrics').columns({
  taskId: string().from('task_id'), digest: string(), ...searchMetricColumns,
}).primaryKey('taskId', 'audience');
const benchmarkSearchMetrics = table('benchmarkSearchMetrics').from('benchmark_search_metrics').columns({
  datasetId: string().from('dataset_id'), scoredTaskCount: number().from('scored_task_count'),
  totalTaskCount: number().from('total_task_count'), ...searchMetricColumns,
}).primaryKey('datasetId', 'audience');
const taskDisplay = table('taskDisplay').from('task_display_projections').columns({
  taskId: string().from('task_id'), sourceDigest: string().from('source_digest'),
  archiveDigest: string().from('archive_digest'), sourceRevision: string().from('source_revision'),
  projectorVersion: number().from('projector_version'), state: string(), document: json().optional(),
  reason: string().optional(), updatedAt: number().from('updated_at'),
}).primaryKey('taskId');
const trialDisplay = table('trialDisplay').from('trial_display_projections').columns({
  trialId: string().from('trial_id'), artifactPath: string().from('artifact_path'), revision: string(),
  sourceRevision: string().from('source_revision'), projectorVersion: number().from('projector_version'),
  scrubVersion: number().from('scrub_version'), scrubFingerprint: string().from('scrub_fingerprint'),
  scrubOwnerId: string().from('scrub_owner_id').optional(), scrubGeneration: number().from('scrub_generation'),
  state: string(), metadata: json().optional(), chunkCount: number().from('chunk_count'),
  totalBytes: number().from('total_bytes'), reason: string().optional(), updatedAt: number().from('updated_at'),
}).primaryKey('trialId', 'artifactPath');
const jobs = table('jobs').from('job_submissions').columns({
  jobId: string().from('job_id'), taskId: string().from('task_id').optional(),
  kind: string(), status: string(), submittedAt: number().from('submitted_at'),
  startedAt: number().from('started_at').optional(), finishedAt: number().from('finished_at').optional(),
}).primaryKey('jobId');
const runGroupReviewEvents = table('runGroupReviewEvents').from('run_group_review_events').columns({
  groupId: string().from('group_id'), revision: number(),
}).primaryKey('groupId');
/** The page payload every stored-page table publishes; each table adds only its owner keys. */
const storedPageColumns = {
  boardId: string().from('board_id'), pageId: string().from('page_id').optional(), page: json().optional(),
  pageOrders: json().from('page_orders').optional(),
  scoresUpdating: boolean().from('scores_updating'), scoresStale: boolean().from('scores_stale'), computedAt: number().from('computed_at'),
};
const groupPageColumns = {
  benchmarkId: string().from('benchmark_id'), groupId: string().from('group_id'), partitionId: string().from('partition_id'),
  groupPosition: number().from('group_position').optional(), isDefault: boolean().from('is_default'), ...storedPageColumns,
};
const leaderboardPages = table('leaderboardPages').from('analyze_group_stats').columns(groupPageColumns).primaryKey('benchmarkId', 'groupId', 'partitionId');
const readerPages = table('readerPages').from('analyze_reader_group_stats').columns(groupPageColumns).primaryKey('benchmarkId', 'groupId', 'partitionId');
/** A model setup's stored page columns, the same on its benchmark and dataset tables. */
const modelPageColumns = {settingsId: string().from('settings_id'), ...storedPageColumns};
const modelLeaderboardPages = table('modelLeaderboardPages').from('analyze_model_stats').columns(modelPageColumns).primaryKey('settingsId');
const readerModelPages = table('readerModelPages').from('analyze_reader_model_stats').columns({
  benchmarkId: string().from('benchmark_id'), ownerComputedAt: number().from('owner_computed_at').optional(), ...modelPageColumns,
}).primaryKey('settingsId');
const readerPageGrants = table('readerPageGrants').from('analyze_reader_page_grants').columns({
  boardId: string().from('board_id'), key: string(), pageId: string().from('page_id'), benchmarkId: string().from('benchmark_id'),
  settingsId: string().from('settings_id').optional(), groupId: string().from('group_id').optional(), partitionId: string().from('partition_id').optional(),
  isDefault: boolean().from('is_default'), groupPosition: number().from('group_position').optional(), updating: boolean(),
}).primaryKey('boardId', 'key');
// A dataset group's stored page: no position or default, since a dataset page always names its group.
const datasetLeaderboardPages = table('datasetLeaderboardPages').from('analyze_dataset_stats').columns({
  datasetId: string().from('dataset_id'), groupId: string().from('group_id'), partitionId: string().from('partition_id'),
  ...storedPageColumns,
}).primaryKey('datasetId', 'groupId', 'partitionId');
const datasetModelLeaderboardPages = table('datasetModelLeaderboardPages').from('analyze_dataset_model_stats').columns(modelPageColumns).primaryKey('settingsId');
// A dataset's stored Standard board header (ADR-0053): its gates and flags; the task, trial and gap ids stay behind REST.
const storedDatasetRounds = table('storedDatasetRounds').from('stored_dataset_rounds').columns({
  datasetId: string().from('dataset_id'), published: boolean(), publicRows: boolean().from('public_rows'),
  storedAt: number().from('stored_at').optional(), taskCount: number().from('task_count').optional(),
  completeRoundCount: number().from('complete_round_count'), scoresUpdating: boolean().from('scores_updating'), scoresStale: boolean().from('scores_stale'),
  taskModes: json<('single' | 'team' | 'multi_step')[]>().from('task_modes').optional(),
}).primaryKey('datasetId');
// One stored round by its random key: REST's own row and the columns its order reads; the payload and digest key stay behind REST.
const storedDatasetRoundRows = table('storedDatasetRoundRows').from('stored_dataset_round_rows').columns({
  rowId: string().from('row_id'), datasetId: string().from('dataset_id'), complete: boolean(), score: number(),
  completedAt: number().from('completed_at'), coveredTasks: number().from('covered_tasks'), roundNumber: number().from('round_number'),
  tieRank: number().from('tie_rank'), roundId: string().from('round_id').optional(), hasPublicGap: boolean().from('has_public_gap'),
  missingOrdinals: json<number[]>().from('missing_ordinals').optional(), publicRow: json().from('public_row').optional(),
}).primaryKey('rowId');
// A registered round's latest shared analysis, kept by triggers on `analyses`; its members and digest stay behind REST.
const completedRounds = table('completedRounds').from('completed_rounds').columns({
  roundId: string().from('round_id'), latestAnalysisId: string().from('latest_analysis_id').optional(),
}).primaryKey('roundId');
const analyzeBoardParts = table('analyzeBoardParts').from('analyze_board_parts').columns({
  boardId: string().from('board_id'), part: string(), digest: string(), content: json().from('value'),
}).primaryKey('boardId', 'part');
// The keys a stored board is read through: every account, operators, or the one account it is calculated for (`board_keys.py`).
const analyzeBoardKeys = table('analyzeBoardKeys').from('analyze_board_keys').columns({
  boardId: string().from('board_id'), key: string(),
}).primaryKey('boardId', 'key');
// ADR-0126 keeps the snapshot proof and request sequence off the replica.
const publicBenchmarkRounds = table('publicBenchmarkRounds').from('public_benchmark_rounds').columns({
  benchmarkId: string().from('benchmark_id'), key: string(), pageVersion: string().from('page_version'), answer: json(),
}).primaryKey('benchmarkId');
// One audience's Run scores answer for a benchmark with no public one (ADR-0126); `organizationId` names a member grant's organization.
const authorizedBenchmarkRounds = table('authorizedBenchmarkRounds').from('authorized_benchmark_rounds').columns({
  benchmarkId: string().from('benchmark_id'), key: string(), priority: number(), pageVersion: string().from('page_version'),
  answer: json(), organizationId: string().from('organization_id').optional(),
}).primaryKey('benchmarkId', 'key');
// A public benchmark's shared Analyze answer: one main board, its judge and their stored status (ADR-0061, `board_keys.py`).
const publicAnalyzeBoards = table('publicAnalyzeBoards').from('public_analyze_boards').columns({
  boardId: string().from('board_id'), key: string(), benchmarkId: string().from('benchmark_id'), settingsId: string().from('settings_id').optional(),
  groupId: string().from('group_id').optional(), partitionId: string().from('partition_id').optional(), isDefault: boolean().from('is_default'),
  computedAt: number().from('computed_at'), judgeBoardId: string().from('judge_board_id').optional(),
  judgeComputedAt: number().from('judge_computed_at').optional(), status: json(),
}).primaryKey('boardId');
// A public board with no shared answer: still being built (`waiting`) or refused; it opens no parts.
const publicAnalyzeStates = table('publicAnalyzeStates').from('public_analyze_states').columns({
  boardId: string().from('board_id'), key: string(), benchmarkId: string().from('benchmark_id'), settingsId: string().from('settings_id').optional(),
  groupId: string().from('group_id').optional(), partitionId: string().from('partition_id').optional(), isDefault: boolean().from('is_default'),
  waiting: boolean(),
}).primaryKey('boardId');
// An authorized audience's Analyze grant: one main board, its judge and stored status (ADR-0125, `authorized_analyze_grants.py`).
const analyzeBoardGrants = table('analyzeBoardGrants').from('analyze_board_grants').columns({
  boardId: string().from('board_id'), key: string(), priority: number(), ownerKind: string().from('owner_kind'),
  ownerId: string().from('owner_id'), settingsId: string().from('settings_id').optional(),
  groupId: string().from('group_id').optional(), partitionId: string().from('partition_id').optional(),
  isDefault: boolean().from('is_default'), computedAt: number().from('computed_at'),
  judgeBoardId: string().from('judge_board_id').optional(), judgeComputedAt: number().from('judge_computed_at').optional(),
  status: json(),
}).primaryKey('boardId', 'key');
// An authorized audience's non-grant outcome: waiting while its board rebuilds or refused; it opens no parts.
const analyzeBoardStates = table('analyzeBoardStates').from('analyze_board_states').columns({
  boardId: string().from('board_id'), key: string(), priority: number(), ownerKind: string().from('owner_kind'),
  ownerId: string().from('owner_id'), settingsId: string().from('settings_id').optional(),
  groupId: string().from('group_id').optional(), partitionId: string().from('partition_id').optional(),
  isDefault: boolean().from('is_default'), waiting: boolean(),
}).primaryKey('boardId', 'key');
// The keys a stored leaderboard page and its evidence are read through, by the page version they open (`page_keys.py`).
const analyzePageKeys = table('analyzePageKeys').from('analyze_page_keys').columns({
  boardId: string().from('board_id'), pageId: string().from('page_id'), key: string(),
}).primaryKey('boardId', 'pageId', 'key');
// Named columns only: a board shows no user id, join key or group; the keyed campaign row carries its setup.
const campaigns = table('campaigns').columns({
  campaignId: string().from('campaign_id'), datasetId: string().from('dataset_id').optional(),
  customBenchmarkId: string().from('custom_benchmark_id').optional(), status: string(),
  setup: json(), configDigest: string().from('config_digest').optional(),
  starterMayEnd: boolean().from('starter_may_end').optional(),
  harness: string(), harnessVersion: string().from('harness_version'), provider: string(), model: string(),
  reasoningEffort: string().from('reasoning_effort').optional(), taskTotal: number().from('task_total'),
  finishedCount: number().from('finished_count'), runningCount: number().from('running_count'),
  claimedCount: number().from('claimed_count'), contributorCount: number().from('contributor_count'), scoreSoFar: number().from('score_so_far').optional(),
  publishError: string().from('publish_error').optional(), createdAt: number().from('created_at'), firedAt: number().from('fired_at').optional(),
  completedAt: number().from('completed_at').optional(), endedAt: number().from('ended_at').optional(),
  publishedAt: number().from('published_at').optional(), updatedAt: number().from('updated_at'),
}).primaryKey('campaignId');
// Canonical dataset summary fields shared by campaigns, Library cards, and detail headers.
const datasets = table('datasets').from('datasets').columns({
  datasetId: string().from('dataset_id'), name: string(), org: string(),
  taskCount: number().from('task_count'), description: string().optional(),
}).primaryKey('datasetId');
// Canonical publication provenance, current flag, and shared signed-in run count; `created_by` and internal digests stay unpublished.
const canonicalDatasetPublications = table('canonicalDatasetPublications').from('canonical_dataset_publications').columns({
  datasetId: string().from('dataset_id'), name: string(), version: string(),
  sourceRevisionKind: string().from('source_revision_kind'), sourceRevisionValue: string().from('source_revision_value'),
  converterName: string().from('converter_name'), converterVersion: string().from('converter_version'),
  harborVersion: string().from('harbor_version'), sourceUpstream: string().from('source_upstream'),
  sourceDigest: string().from('source_digest').optional(), sourcePublishedAt: number().from('source_published_at').optional(),
  licenseExpression: string().from('license_expression'), licenseSource: string().from('license_source').optional(),
  notices: json<string[]>(), createdAt: number().from('created_at'),
  signedInScoredRunCount: number().from('signed_in_scored_run_count'), isCurrent: boolean().from('is_current'),
}).primaryKey('datasetId');
// Stored Library facet pairs for benchmark-visible members, rebuilt asynchronously when stale marks appear.
const benchmarkFacetPairs = table('benchmarkFacetPairs').from('benchmark_facet_pairs').columns({
  pairId: number().from('pair_id'), datasetId: string().from('dataset_id'),
  domainKey: string().from('domain_key').optional(), domainLabel: string().from('domain_label').optional(),
  capabilityKey: string().from('capability_key').optional(), capabilityLabel: string().from('capability_label').optional(),
}).primaryKey('pairId');
// Stored Library distinct-member task counts for single domain, single capability, and pair filters.
const benchmarkFacetCounts = table('benchmarkFacetCounts').from('benchmark_facet_counts').columns({
  countId: number().from('count_id'), datasetId: string().from('dataset_id'),
  domainKey: string().from('domain_key').optional(), capabilityKey: string().from('capability_key').optional(),
  taskCount: number().from('task_count'),
}).primaryKey('countId');
// Stale publication marks awaiting `rebuild_benchmark_facets`; non-empty triggers REST facet fallback.
const benchmarkFacetStale = table('benchmarkFacetStale').from('benchmark_facet_stale').columns({
  markId: number().from('mark_id'), datasetId: string().from('dataset_id'),
}).primaryKey('markId');
// Stale publication marks dedicated to `benchmark_facet_counts`; survives old-API drains of `benchmark_facet_stale` during rolling deploys.
const benchmarkFacetCountStale = table('benchmarkFacetCountStale').from('benchmark_facet_count_stale').columns({
  markId: number().from('mark_id'), datasetId: string().from('dataset_id'),
}).primaryKey('markId');
// One compact JSONB row per publication holding all distinct `(domain, capability)` pairs for Zero Library facets.
const benchmarkFacetSummaries = table('benchmarkFacetSummaries').from('benchmark_facet_summaries').columns({
  datasetId: string().from('dataset_id'),
  pairs: json<ReadonlyArray<readonly [string | null, string | null, string | null, string | null]>>(),
}).primaryKey('datasetId');
// Stale publication marks dedicated to `benchmark_facet_summaries`; survives old-API drains of `benchmark_facet_stale`.
const benchmarkFacetSummaryStale = table('benchmarkFacetSummaryStale').from('benchmark_facet_summary_stale').columns({
  markId: number().from('mark_id'), datasetId: string().from('dataset_id'),
}).primaryKey('markId');
// Stored per-key counts of non-benchmark current canonical members; lets Zero check viewer-only fallback without scanning all members.
const benchmarkFacetViewerOnlyCounts = table('benchmarkFacetViewerOnlyCounts').from('benchmark_facet_viewer_only_counts').columns({
  key: string(), datasetId: string().from('dataset_id'), memberCount: number().from('member_count'),
}).primaryKey('key', 'datasetId');
// Stale publication marks dedicated to `benchmark_facet_viewer_only_counts`; survives old-API drains and covers `task_keys` / `is_current` writes.
const benchmarkFacetViewerOnlyStale = table('benchmarkFacetViewerOnlyStale').from('benchmark_facet_viewer_only_stale').columns({
  markId: number().from('mark_id'), datasetId: string().from('dataset_id'),
}).primaryKey('markId');
// A current publication's stored word set, packed tokens or overlapping windows of one long token.
const benchmarkSearchChunks = table('benchmarkSearchChunks').from('benchmark_search_chunks').columns({
  datasetId: string().from('dataset_id'), chunk: number(), words: string(),
}).primaryKey('datasetId', 'chunk');
// One-row catalog taxonomy stamps confirming stored facet pairs, counts, summaries, and viewer-only counts are built.
const siteCounts = table('siteCounts').from('site_counts').columns({
  id: boolean(), facetsTaxonomyVersion: string().from('facets_taxonomy_version').optional(),
  facetCountsTaxonomyVersion: string().from('facet_counts_taxonomy_version').optional(),
  facetSummariesTaxonomyVersion: string().from('facet_summaries_taxonomy_version').optional(),
  viewerOnlyFacetCountsReady: boolean().from('viewer_only_facet_counts_ready'),
}).primaryKey('id');
// One viewer's board facts on one campaign; the relation is expanded only inside a keyed campaign.
const campaignViewers = table('campaignViewers').from('campaign_viewers').columns({
  campaignId: string().from('campaign_id'), userId: string().from('user_id'),
  contributorRef: string().from('contributor_ref'), groupIds: json<string[]>().from('group_ids'),
  isStarter: boolean().from('is_starter'),
}).primaryKey('campaignId', 'userId');
const campaignTasks = table('campaignTasks').from('campaign_tasks').columns({
  campaignId: string().from('campaign_id'), taskId: string().from('task_id'), ordinal: number(),
  taskName: string().from('task_name'), state: string(), contributorRef: string().from('contributor_ref').optional(),
  contributorLabel: string().from('contributor_label').optional(), jobId: string().from('job_id').optional(),
  trialId: string().from('trial_id').optional(), reward: number().optional(), returnCount: number().from('return_count'),
  lastFailure: string().from('last_failure').optional(), finishedAt: number().from('finished_at').optional(),
  updatedAt: number().from('updated_at'),
}).primaryKey('campaignId', 'taskId');
// The public standings snapshot; pending build state is kept in Postgres.
const campaignComparisons = table('campaignComparisons').from('campaign_comparisons').columns({
  campaignId: string().from('campaign_id'), payload: json().optional(),
}).primaryKey('campaignId');
// The key a campaign's board is read through, held while `campaign_readable` serves the campaign (`campaign_keys.py`).
const campaignKeys = table('campaignKeys').from('campaign_keys').columns({
  campaignId: string().from('campaign_id'), key: string(),
}).primaryKey('campaignId', 'key');
// Id and source only: lets the browser confirm a source's summary list is complete.
const runGroups = table('runGroups').from('run_groups').columns({
  groupId: string().from('group_id'), datasetId: string().from('dataset_id').optional(),
  customBenchmarkId: string().from('custom_benchmark_id').optional(),
}).primaryKey('groupId');
// A custom benchmark group's submitter and active flag, null when unknown; read only through a listed group.
const runGroupActivity = table('runGroupActivity').from('run_group_activity').columns({
  groupId: string().from('group_id'), submittedBy: string().from('submitted_by').optional(), active: boolean().optional(),
}).primaryKey('groupId');
// Named columns only: `detail` (children, Harbor aggregates, up to 170 KB) stays behind REST.
const runGroupSummaries = table('runGroupSummaries').from('run_group_summaries').columns({
  groupId: string().from('group_id'), datasetId: string().from('dataset_id').optional(),
  customBenchmarkId: string().from('custom_benchmark_id').optional(), createdAt: number().from('created_at'),
  trialDataVisible: boolean().from('trial_data_visible').optional(),
  summary: json(),
}).primaryKey('groupId');
// The keys a task is read through: every account, or operators, its author, its shares and its benchmarks.
const taskKeys = table('taskKeys').from('task_keys').columns({
  taskId: string().from('task_id'), key: string(),
}).primaryKey('taskId', 'key');
// The keys a custom benchmark member runs through, the rule `runnable_to` answers.
const taskRunKeys = table('taskRunKeys').from('task_run_keys').columns({
  taskId: string().from('task_id'), key: string(),
}).primaryKey('taskId', 'key');
// The keys a trial is read through: operators, every account, its submitter, its run's benchmark shares and a graded run's owner.
const trialKeys = table('trialKeys').from('trial_keys').columns({
  trialId: string().from('trial_id'), key: string(),
}).primaryKey('trialId', 'key');
const trialSeatScoreParts = table('trialSeatScoreParts').from('trial_seat_score_parts').columns({
  subjectTrialId: string().from('subject_trial_id'), part: string(),
  subjectJobId: string().from('subject_job_id').optional(), subjectPurged: boolean().from('subject_purged').optional(),
  rootTrialId: string().from('root_trial_id'), rootJobId: string().from('root_job_id'), rootPurged: boolean().from('root_purged'),
  gradeTrialId: string().from('grade_trial_id').optional(), gradeJobId: string().from('grade_job_id').optional(),
  gradePurged: boolean().from('grade_purged').optional(), payload: json().optional(),
}).primaryKey('subjectTrialId', 'part');
const trialSeatScorePending = table('trialSeatScorePending').from('trial_seat_score_pending').columns({
  jobId: string().from('job_id'), scope: string(), askId: number().from('ask_id'),
}).primaryKey('jobId', 'scope', 'askId');
// The keys a run group is read through: its submitter, the operator audience and the benchmark shares that open it.
const runGroupKeys = table('runGroupKeys').from('run_group_keys').columns({
  groupId: string().from('group_id'), key: string(),
}).primaryKey('groupId', 'key');
// Named columns only: the owner part, the search text, the digest, the shape and `live_check` stay behind REST.
const runList = table('runList').from('run_list_rows').columns({
  jobId: string().from('job_id'), row: json(), submittedBy: string().from('submitted_by').optional(),
  submittedAt: number().from('submitted_at'), status: string(), statusRank: number().from('status_rank'),
  hasReward: boolean().from('has_reward'), bestReward: number().from('best_reward').optional(),
  taskId: string().from('task_id').optional(), grouped: boolean(), graded: boolean(), purged: boolean(),
  computedAt: number().from('computed_at'),
}).primaryKey('jobId');
// The keys a run is read through: the audiences, owner and shares that open it, and the values it filters by.
const runListKeys = table('runListKeys').from('run_list_keys').columns({
  jobId: string().from('job_id'), key: string(),
}).primaryKey('jobId', 'key');
// Only the generated preference and trial-outcome projections are published; the rest of the part body stays private.
// Review note (2026-11-26): PostgreSQL 18 publishes generated columns named in the
// column list regardless of publish_generated_columns; a connected Zero walk confirmed
// both the initial copy and a later update. https://www.postgresql.org/docs/18/logical-replication-col-lists.html
const runListParts = table('runListParts').from('run_list_parts').columns({
  jobId: string().from('job_id'), part: string(), key: string(), hasPreference: boolean().from('has_preference'), preference: json().optional(),
  hasOutcomes: boolean().from('has_outcomes'), outcomes: json().optional(),
}).primaryKey('jobId', 'part', 'key');
const agentVerdictViewerRelations = relationships(agentVerdictViewers, /** A marker and its verdicts, pick cards or judge sources form one committed answer. */ ({many}) => ({
  verdicts: many({sourceField: ['userId'], destField: ['userId'], destSchema: agentVerdicts}),
  cards: many({sourceField: ['userId'], destField: ['userId'], destSchema: agentPickCards}),
  judgeSources: many({sourceField: ['userId'], destField: ['userId'], destSchema: judgeSources}),
}));
const judgeSourceRelations = relationships(judgeSources, /** The shared list this source names. */ ({one}) => ({
  sharedModels: one({sourceField: ['sharedProviderId'], destField: ['providerId'], destSchema: judgeSharedModels}),
}));
const trialDisplayRelations = relationships(trialDisplay, /** A trial's display rows are read through its trial's keys. */ ({many}) => ({
  currentScrubOwner: many({sourceField: ['scrubOwnerId', 'scrubGeneration'], destField: ['userId', 'displayScrubGeneration'], destSchema: scrubOwners}),
  keys: many({sourceField: ['trialId'], destField: ['trialId'], destSchema: trialKeys}),
}));
const trialSeatScorePartRelations = relationships(trialSeatScoreParts, /** Score parts have separate trial keys and pending scopes. */ ({many}) => ({
  subjectKeys: many({sourceField: ['subjectTrialId'], destField: ['trialId'], destSchema: trialKeys}),
  rootKeys: many({sourceField: ['rootTrialId'], destField: ['trialId'], destSchema: trialKeys}),
  gradeKeys: many({sourceField: ['gradeTrialId'], destField: ['trialId'], destSchema: trialKeys}),
  subjectPending: many({sourceField: ['subjectJobId'], destField: ['jobId'], destSchema: trialSeatScorePending}),
  rootPending: many({sourceField: ['rootJobId'], destField: ['jobId'], destSchema: trialSeatScorePending}),
  gradePending: many({sourceField: ['gradeJobId'], destField: ['jobId'], destSchema: trialSeatScorePending}),
}));
const taskSearchKeyedRelations = relationships(taskSearchKeyed, /** Standalone versions use task read grants. */ ({many}) => ({
  keys: many({sourceField: ['taskId'], destField: ['taskId'], destSchema: taskKeys}),
}));
const benchmarkSearchWordRelations = relationships(benchmarkSearchWords, /** Check the publication at read time. */ ({one}) => ({
  publication: one({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: canonicalDatasetPublications}),
}));
const benchmarkSearchFacetRelations = relationships(benchmarkSearchFacets, /** Facets withdraw with their publication. */ ({one}) => ({
  publication: one({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: canonicalDatasetPublications}),
}));
const searchTaskRelations = relationships(searchTasks, /** Task read keys, named servers and metrics for this digest. */ ({many, one}) => ({
  keys: many({sourceField: ['taskId'], destField: ['taskId'], destSchema: taskKeys}),
  mcps: one({sourceField: ['taskId', 'digest'], destField: ['taskId', 'digest'], destSchema: taskSearchMcps}),
  metrics: one({sourceField: ['taskId', 'digest'], destField: ['taskId', 'digest'], destSchema: taskSearchMetrics}),
}));
const taskDisplayRelations = relationships(taskDisplay, /** A task's display row is read through its task's keys. */ ({many}) => ({
  keys: many({sourceField: ['taskId'], destField: ['taskId'], destSchema: taskKeys}),
}));
const benchmarkMemberForkFactRelations = relationships(benchmarkMemberForkFacts, /** The viewer's own origin is served only through a ready fact. */ ({many}) => ({
  viewerOrigins: many({sourceField: ['taskId'], destField: ['taskId'], destSchema: benchmarkMemberForkOrigins}),
}));
const benchmarkMemberForkOriginRelations = relationships(benchmarkMemberForkOrigins, /** The origin and its latest version independently require visible task keys. */ ({many}) => ({
  originTaskKeys: many({sourceField: ['originTaskId'], destField: ['taskId'], destSchema: taskKeys}),
  latestTaskKeys: many({sourceField: ['latestTaskId'], destField: ['taskId'], destSchema: taskKeys}),
}));
const canonicalDatasetTaskMemberRelations = relationships(canonicalDatasetTaskMembers, /** A member reads its task document through the task's keys, its publication, and viewer count overrides by family. */ ({many, one}) => ({
  keys: many({sourceField: ['taskId'], destField: ['taskId'], destSchema: taskKeys}),
  document: one({sourceField: ['taskId'], destField: ['taskId'], destSchema: taskDisplay}),
  publication: one({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: canonicalDatasetPublications}),
  task: one({sourceField: ['taskId', 'taskDigest'], destField: ['taskId', 'digest'], destSchema: searchTasks}),
  viewerCounts: many({sourceField: ['org', 'name'], destField: ['taskOrg', 'taskName'], destSchema: canonicalTaskViewerCounts}),
  forkFacts: one({sourceField: ['taskId'], destField: ['taskId'], destSchema: benchmarkMemberForkFacts}),
}));
const analyzeBoardPartRelations = relationships(analyzeBoardParts, /** A page's evidence is read through its page's keys. */ ({many}) => ({
  pageKeys: many({sourceField: ['boardId'], destField: ['boardId'], destSchema: analyzePageKeys}),
  readerGrants: many({sourceField: ['boardId'], destField: ['boardId'], destSchema: readerPageGrants}),
}));
const readerVersion = ['boardId', 'pageId', 'benchmarkId'] as const;
const groupPartition = ['benchmarkId', 'groupId', 'partitionId'] as const;
const readerPageRelations = relationships(readerPages, /** A Standard partition's grant and the owner timestamp REST reports. */ ({many}) => ({
  grants: many({sourceField: readerVersion, destField: readerVersion, destSchema: readerPageGrants}),
  ownerComputedAt: many({sourceField: groupPartition, destField: groupPartition, destSchema: leaderboardPages}),
}));
const readerModelPageRelations = relationships(readerModelPages, /** A Model page's matching grant. */ ({many}) => ({
  grants: many({sourceField: readerVersion, destField: readerVersion, destSchema: readerPageGrants}),
}));
const readerGrantRelations = relationships(readerPageGrants, /** Check the viewer and live page version before sending reader evidence. */ ({many, one}) => ({
  viewerShare: many({sourceField: ['benchmarkId'], destField: ['benchmarkId'], destSchema: customBenchmarkShares}),
  benchmark: one({sourceField: ['benchmarkId'], destField: ['benchmarkId'], destSchema: customBenchmarks}),
  standard: one({sourceField: readerVersion, destField: readerVersion, destSchema: readerPages}),
  model: one({sourceField: readerVersion, destField: readerVersion, destSchema: readerModelPages}),
}));
const benchmarkShareRelations = relationships(customBenchmarkShares, /** Match the generation that supplied the viewer's keys. */ ({one}) => ({
  viewer: one({sourceField: ['userId'], destField: ['userId'], destSchema: scrubOwners}),
}));
const analyzeBoardKeyRelations = relationships(analyzeBoardKeys, /** A board's parts are read under one of its keys. */ ({many}) => ({
  parts: many({sourceField: ['boardId'], destField: ['boardId'], destSchema: analyzeBoardParts}),
}));
const publicAnalyzeBoardRelations = relationships(publicAnalyzeBoards, /** The shared answer's main and judge parts, under its one row. */ ({many}) => ({
  parts: many({sourceField: ['boardId'], destField: ['boardId'], destSchema: analyzeBoardParts}),
  judgeParts: many({sourceField: ['judgeBoardId'], destField: ['boardId'], destSchema: analyzeBoardParts}),
}));
const analyzeBoardGrantRelations = relationships(analyzeBoardGrants, /** An authorized grant's main and judge parts, under its one row. */ ({many}) => ({
  parts: many({sourceField: ['boardId'], destField: ['boardId'], destSchema: analyzeBoardParts}),
  judgeParts: many({sourceField: ['judgeBoardId'], destField: ['boardId'], destSchema: analyzeBoardParts}),
}));
// A stored page is read through the keys of its page version, whichever of the four tables stores it; one declaration each keeps Zero's types.
// The match names the board with the page: a page id (`page_id_for`) hashes no table, so a group and a setup that share an id and a coverage share one.
const leaderboardPageRelations = relationships(leaderboardPages, /** A Standard page's keys: the rows that share its board and page id. */ ({many}) => ({
  keys: many({sourceField: ['boardId', 'pageId'], destField: ['boardId', 'pageId'], destSchema: analyzePageKeys}),
}));
const datasetLeaderboardPageRelations = relationships(datasetLeaderboardPages, /** A dataset group page's keys. */ ({many}) => ({
  keys: many({sourceField: ['boardId', 'pageId'], destField: ['boardId', 'pageId'], destSchema: analyzePageKeys}),
}));
const storedDatasetRoundRelations = relationships(storedDatasetRounds, /** A header's rows, which a query splits into complete and incomplete. */ ({many}) => ({
  completedRows: many({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: storedDatasetRoundRows}),
  incompleteRows: many({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: storedDatasetRoundRows}),
}));
const storedDatasetRoundRowRelations = relationships(storedDatasetRoundRows, /** A complete row's registered round. */ ({one}) => ({
  completedRound: one({sourceField: ['roundId'], destField: ['roundId'], destSchema: completedRounds}),
}));
const modelLeaderboardPageRelations = relationships(modelLeaderboardPages, /** A benchmark model setup page's keys. */ ({many}) => ({
  keys: many({sourceField: ['boardId', 'pageId'], destField: ['boardId', 'pageId'], destSchema: analyzePageKeys}),
}));
const datasetModelLeaderboardPageRelations = relationships(datasetModelLeaderboardPages, /** A dataset model setup page's keys. */ ({many}) => ({
  keys: many({sourceField: ['boardId', 'pageId'], destField: ['boardId', 'pageId'], destSchema: analyzePageKeys}),
}));
const campaignRelations = relationships(campaigns, /** A campaign's keys, dataset and custom benchmark for its card. */ ({many, one}) => ({
  keys: many({sourceField: ['campaignId'], destField: ['campaignId'], destSchema: campaignKeys}),
  dataset: one({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: datasets}),
  benchmark: one({sourceField: ['customBenchmarkId'], destField: ['benchmarkId'], destSchema: customBenchmarks}),
  viewers: many({sourceField: ['campaignId'], destField: ['campaignId'], destSchema: campaignViewers}),
}));
const campaignComparisonRelations = relationships(campaignComparisons, /** A comparison is read through its campaign's keys. */ ({many}) => ({
  keys: many({sourceField: ['campaignId'], destField: ['campaignId'], destSchema: campaignKeys}),
}));
const campaignTaskRelations = relationships(campaignTasks, /** A tile is read through its campaign's keys. */ ({many}) => ({
  keys: many({sourceField: ['campaignId'], destField: ['campaignId'], destSchema: campaignKeys}),
}));
const runListRelations = relationships(runList, /** A run's keys: the `runListKeys` rows that share its job id. */ ({many}) => ({
  keys: many({sourceField: ['jobId'], destField: ['jobId'], destSchema: runListKeys}),
  preferenceParts: many({sourceField: ['jobId'], destField: ['jobId'], destSchema: runListParts}),
  outcomeParts: many({sourceField: ['jobId'], destField: ['jobId'], destSchema: runListParts}),
}));
const jobRelations = relationships(jobs, /** A job is read through its run's keys. */ ({many}) => ({
  keys: many({sourceField: ['jobId'], destField: ['jobId'], destSchema: runListKeys}),
}));
const runGroupRelations = relationships(runGroups, /** A group's keys, and the one activity row a custom benchmark's group has. */ ({many, one}) => ({
  keys: many({sourceField: ['groupId'], destField: ['groupId'], destSchema: runGroupKeys}),
  activity: one({sourceField: ['groupId'], destField: ['groupId'], destSchema: runGroupActivity}),
}));
const runGroupSummaryRelations = relationships(runGroupSummaries, /** A summary is read through its group's keys. */ ({many}) => ({
  keys: many({sourceField: ['groupId'], destField: ['groupId'], destSchema: runGroupKeys}),
}));
const runGroupReviewEventRelations = relationships(runGroupReviewEvents, /** A review counter is read through its group's keys. */ ({many}) => ({
  keys: many({sourceField: ['groupId'], destField: ['groupId'], destSchema: runGroupKeys}),
}));
const apiKeyRelations = relationships(apiKeys, /** A key's summaries match both its prefix and its owner. */ ({many}) => ({
  runs: many({sourceField: ['prefix', 'userId'], destField: ['seKeyPrefix', 'userId'], destSchema: gatewayKeyRuns}),
}));
const repoSourcesRelations = relationships(repoSources, /** A repository's links follow the source row its owner read. */ ({many}) => ({
  benchmarks: many({sourceField: ['sourceId'], destField: ['sourceId'], destSchema: repoBenchmarks}),
}));
const repoImportsRelations = relationships(repoImports, /** An import's source authorizes it and its folders follow it. */ ({many, one}) => ({
  source: one({sourceField: ['sourceId'], destField: ['sourceId'], destSchema: repoSources}),
  tasks: many({sourceField: ['importId'], destField: ['importId'], destSchema: repoImportTasks}),
}));
const repoBenchmarkRelations = relationships(repoBenchmarks, /** A link names the benchmark whose archive state frees or keeps its set. */ ({one}) => ({
  benchmark: one({sourceField: ['benchmarkId'], destField: ['benchmarkId'], destSchema: customBenchmarks}),
}));
const orgRelations = relationships(orgs, /** An org's named members and the GitHub grants on its linked installation. */ ({many}) => ({
  members: many({sourceField: ['name'], destField: ['org'], destSchema: orgMembers}),
  githubGrants: many({sourceField: ['githubInstallationId'], destField: ['installationId'], destSchema: githubInstallationGrants}),
}));
const orgMemberRelations = relationships(orgMembers, /** A named member's published account name and role. */ ({one}) => ({
  user: one({sourceField: ['userId'], destField: ['userId'], destSchema: scrubOwners}),
}));
const githubInstallationGrantRelations = relationships(githubInstallationGrants, /** A grant holder's published account name and role. */ ({one}) => ({
  user: one({sourceField: ['userId'], destField: ['userId'], destSchema: scrubOwners}),
}));
const billingOrganizationRelations = relationships(billingOrganizations, /** A billing organization's members. */ ({many}) => ({
  members: many({sourceField: ['organizationId'], destField: ['organizationId'], destSchema: billingOrganizationMembers}),
}));
const billingOrganizationMemberRelations = relationships(billingOrganizationMembers, /** A member's published account name and role. */ ({one}) => ({
  user: one({sourceField: ['userId'], destField: ['userId'], destSchema: scrubOwners}),
}));
const canonicalDatasetPublicationRelations = relationships(canonicalDatasetPublications, /** Each publication joins its legacy datasets row, stored facet pairs, counts, summary, stale marks, and search chunks. */ ({many, one}) => ({
  dataset: one({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: datasets}),
  facetPairs: many({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: benchmarkFacetPairs}),
  facetCounts: many({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: benchmarkFacetCounts}),
  facetSummary: one({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: benchmarkFacetSummaries}),
  staleMarks: many({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: benchmarkFacetStale}),
  countStaleMarks: many({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: benchmarkFacetCountStale}),
  summaryStaleMarks: many({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: benchmarkFacetSummaryStale}),
  viewerOnlyStaleMarks: many({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: benchmarkFacetViewerOnlyStale}),
  metrics: one({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: benchmarkSearchMetrics}),
  searchChunks: many({sourceField: ['datasetId'], destField: ['datasetId'], destSchema: benchmarkSearchChunks}),
}));
const customBenchmarkRelations = relationships(customBenchmarks, /** A custom benchmark's read keys and header metadata links. */ ({many, one}) => ({
  keys: many({sourceField: ['benchmarkId'], destField: ['benchmarkId'], destSchema: customBenchmarkKeys}),
  viewerShare: many({sourceField: ['benchmarkId'], destField: ['benchmarkId'], destSchema: customBenchmarkShares}),
  unapprovedCounts: many({sourceField: ['benchmarkId'], destField: ['benchmarkId'], destSchema: customBenchmarkUnapprovedCounts}),
  publicListing: one({sourceField: ['benchmarkId'], destField: ['benchmarkId'], destSchema: publicBenchmarks}),
  behindForks: one({sourceField: ['benchmarkId'], destField: ['benchmarkId'], destSchema: customBenchmarkBehindForks}),
}));
const authorizedBenchmarkRoundRelations = relationships(authorizedBenchmarkRounds, /** The share or membership a grant's reader must still hold. */ ({many}) => ({
  viewerShare: many({sourceField: ['benchmarkId'], destField: ['benchmarkId'], destSchema: customBenchmarkShares}),
  viewerMembership: many({sourceField: ['organizationId'], destField: ['organizationId'], destSchema: billingOrganizationMembers}),
}));
const customBenchmarkTaskMemberRelations = relationships(customBenchmarkTaskMembers, /** A custom member opens through both its benchmark's keys and its task's keys, links its visible task document, and carries its run keys and viewer count overrides by family. */ ({many, one}) => ({
  benchmarkKeys: many({sourceField: ['benchmarkId'], destField: ['benchmarkId'], destSchema: customBenchmarkKeys}),
  taskKeys: many({sourceField: ['taskId'], destField: ['taskId'], destSchema: taskKeys}),
  document: one({sourceField: ['taskId'], destField: ['taskId'], destSchema: taskDisplay}),
  runKeys: many({sourceField: ['taskId'], destField: ['taskId'], destSchema: taskRunKeys}),
  viewerCounts: many({sourceField: ['org', 'name'], destField: ['taskOrg', 'taskName'], destSchema: canonicalTaskViewerCounts}),
  forkFacts: one({sourceField: ['taskId'], destField: ['taskId'], destSchema: benchmarkMemberForkFacts}),
}));

/** Shared core table builders exposed so private relationships can reference public tables. */
export const coreSchemaTables = {
  scrubOwners,
  billingOrganizations,
  billingOrganizationMembers,
  orgs,
  datasets,
  customBenchmarks,
  taskKeys,
  trialKeys,
  runGroupKeys,
  runListKeys,
  campaignKeys,
} as const;
export type CoreSchemaTables = typeof coreSchemaTables;

/** Public core Zero tables; private builds append to this tuple inside one `createSchema`. */
export const coreTables = [agentVerdictViewers, agentVerdicts, agentPickCards, judgeSources, judgeSharedModels, datasetPipelineDefinitions, datasetPipelineRuns, scrubOwners, accountProfile, activityInFlightCounts, activityInFlightDeltas, activityLaunchBuckets, apiKeys, gatewayCallDeletions, gatewayKeyRuns, userCredentials, credentialVaultOptions, vaultEndpoints, pluginCards, harnessCatalog, pluginSourceDisplays, pluginSettings, pluginRoleSettings, userPluginPicks, userPluginCredentials, pluginHistoryRuns, pluginHistoryConversations, repoSources, repoImports, repoImportTasks, orgs, orgMembers, githubInstallationGrants, billingOrganizations, billingOrganizationMembers, datasets, canonicalDatasetPublications, benchmarkFacetPairs, benchmarkFacetCounts, benchmarkFacetSummaries, benchmarkFacetStale, benchmarkFacetCountStale, benchmarkFacetSummaryStale, benchmarkFacetViewerOnlyCounts, benchmarkFacetViewerOnlyStale, benchmarkSearchChunks, benchmarkSearchWords, benchmarkSearchFacets, taskSearchKeyed, searchTasks, taskSearchMcps, taskSearchMetrics, benchmarkSearchMetrics, siteCounts, repoBenchmarks, customBenchmarks, campaignViewers, customBenchmarkKeys, customBenchmarkShares, customBenchmarkUnapprovedCounts, publicBenchmarks, customBenchmarkBehindForks, customBenchmarkTaskMembers, taskDisplay, canonicalDatasetTaskMembers, canonicalTaskViewerCounts, benchmarkMemberForkFacts, benchmarkMemberForkOrigins, taskKeys, taskRunKeys, trialDisplay, trialKeys, trialSeatScoreParts, trialSeatScorePending, jobs, runGroupReviewEvents, leaderboardPages, readerPages, readerModelPages, readerPageGrants, datasetLeaderboardPages, modelLeaderboardPages, datasetModelLeaderboardPages, storedDatasetRounds, storedDatasetRoundRows, completedRounds, publicBenchmarkRounds, authorizedBenchmarkRounds, analyzeBoardParts, analyzeBoardKeys, publicAnalyzeBoards, publicAnalyzeStates, analyzeBoardGrants, analyzeBoardStates, analyzePageKeys, campaigns, campaignTasks, campaignComparisons, campaignKeys, runGroups, runGroupActivity, runGroupSummaries, runGroupKeys, runList, runListKeys, runListParts, publicBenchmarkParts] as const;

/** Public core Zero relationships; private builds append to this tuple inside one `createSchema`. */
export const coreRelationships = [agentVerdictViewerRelations, judgeSourceRelations, benchmarkSearchWordRelations, benchmarkSearchFacetRelations, taskSearchKeyedRelations, searchTaskRelations, taskDisplayRelations, canonicalDatasetTaskMemberRelations, authorizedBenchmarkRoundRelations, customBenchmarkTaskMemberRelations, benchmarkMemberForkFactRelations, benchmarkMemberForkOriginRelations, trialDisplayRelations, trialSeatScorePartRelations, analyzeBoardPartRelations, analyzeBoardKeyRelations, publicAnalyzeBoardRelations, analyzeBoardGrantRelations, leaderboardPageRelations, readerPageRelations, readerModelPageRelations, readerGrantRelations, benchmarkShareRelations, datasetLeaderboardPageRelations, modelLeaderboardPageRelations, datasetModelLeaderboardPageRelations, storedDatasetRoundRelations, storedDatasetRoundRowRelations, campaignRelations, campaignTaskRelations, campaignComparisonRelations, runListRelations, jobRelations, runGroupRelations, runGroupSummaryRelations, runGroupReviewEventRelations, apiKeyRelations, repoSourcesRelations, repoImportsRelations, orgRelations, orgMemberRelations, githubInstallationGrantRelations, billingOrganizationRelations, billingOrganizationMemberRelations, repoBenchmarkRelations, canonicalDatasetPublicationRelations, customBenchmarkRelations] as const;

type SchemaTableInput = Parameters<typeof createSchema>[0]['tables'][number];
type SchemaRelationshipInput = NonNullable<Parameters<typeof createSchema>[0]['relationships']>[number];

/** Build one typed Zero schema by appending private tables and relationships after core definitions. */
export function composeSchema<
  const ExtraTables extends readonly SchemaTableInput[] = readonly [],
  const ExtraRelationships extends readonly SchemaRelationshipInput[] = readonly [],
>(
  tables: ExtraTables = [] as unknown as ExtraTables,
  relations: ExtraRelationships = [] as unknown as ExtraRelationships,
) {
  return createSchema({
    enableLegacyQueries: false,
    enableLegacyMutators: false,
    tables: [...coreTables, ...tables] as const,
    relationships: [...coreRelationships, ...relations] as const,
  });
}

/** The Zero schema core builds with no extensions; every composed schema, this build's `Schema` included, extends it. */
export type CoreSchema = ReturnType<typeof composeSchema<readonly [], readonly []>>;
export const schema = composeSchema(extraTables, createExtraRelationships(coreSchemaTables));
export type Schema = typeof schema;
/** `keys` is the viewer's stored permission list (`users.permissions`); a client evaluating a query has none, nor `runDrivers` (`queries.ts`).
 *  `email` is the viewer's own, in lower case: the server's is the stored one, a client's only narrows what it was sent. */
export type SyncContext = {userId: string; keys?: string[]; permissionsGeneration?: number; role?: string; email?: string | null; runDrivers?: Record<string, string | null>};
export const zql = createBuilder(schema);

declare module '@rocicorp/zero' {
  interface DefaultTypes {schema: Schema; context: SyncContext;}
}

// Zero 1.10 legacy query ASTs receive no row filters; only named server queries authorize.
export const permissions = definePermissions(schema, () => ({}));
