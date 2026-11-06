import {boolean, createBuilder, createSchema, definePermissions, json, number, relationships, string, table} from '@rocicorp/zero';
import {publicBenchmarkParts} from './public-schema.ts';

const scrubOwners = table('scrubOwners').from('users').columns({
  userId: string().from('user_id'), displayScrubGeneration: number().from('display_scrub_generation'),
}).primaryKey('userId');
const tasks = table('tasks').columns({
  taskId: string().from('task_id'), org: string(), name: string(), version: number(),
  digest: string(), state: string(), visibility: string(),
}).primaryKey('taskId');
const taskDisplay = table('taskDisplay').from('task_display_projections').columns({
  taskId: string().from('task_id'), sourceDigest: string().from('source_digest'),
  archiveDigest: string().from('archive_digest'), sourceRevision: string().from('source_revision'),
  projectorVersion: number().from('projector_version'), state: string(), document: json().optional(),
  reason: string().optional(), updatedAt: number().from('updated_at'),
}).primaryKey('taskId');
const trials = table('trials').columns({
  trialId: string().from('trial_id'), jobId: string().from('job_id').optional(),
  taskId: string().from('task_id').optional(), trialName: string().from('trial_name'),
  taskName: string().from('task_name'), agentName: string().from('agent_name'),
  modelName: string().from('model_name').optional(), startedAt: number().from('started_at').optional(),
  finishedAt: number().from('finished_at').optional(), exceptionType: string().from('exception_type').optional(),
}).primaryKey('trialId');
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
const runGroups = table('runGroups').from('run_groups').columns({
  groupId: string().from('group_id'), selectedTaskCount: number().from('selected_task_count'),
  totalTaskCount: number().from('total_task_count').optional(), plannedTrialCount: number().from('planned_trial_count'),
  cancelRequestedAt: number().from('cancel_requested_at').optional(), createdAt: number().from('created_at'),
}).primaryKey('groupId');
const leaderboardPages = table('leaderboardPages').from('analyze_group_stats').columns({
  benchmarkId: string().from('benchmark_id'), groupId: string().from('group_id'), partitionId: string().from('partition_id'),
  pageId: string().from('page_id').optional(), groupPosition: number().from('group_position').optional(), isDefault: boolean().from('is_default'),
  page: json().optional(), pageOrders: json().from('page_orders').optional(), scoresUpdating: boolean().from('scores_updating'),
  scoresStale: boolean().from('scores_stale'), computedAt: number().from('computed_at'),
}).primaryKey('benchmarkId', 'groupId', 'partitionId');
/** A model setup's stored page columns, the same on its benchmark and dataset tables. */
const modelPageColumns = {
  settingsId: string().from('settings_id'), pageId: string().from('page_id').optional(), page: json().optional(),
  pageOrders: json().from('page_orders').optional(), scoresUpdating: boolean().from('scores_updating'),
  scoresStale: boolean().from('scores_stale'), computedAt: number().from('computed_at'),
};
const modelLeaderboardPages = table('modelLeaderboardPages').from('analyze_model_stats').columns(modelPageColumns).primaryKey('settingsId');
// A dataset group's stored page: no position or default, since a dataset page always names its group.
const datasetLeaderboardPages = table('datasetLeaderboardPages').from('analyze_dataset_stats').columns({
  datasetId: string().from('dataset_id'), groupId: string().from('group_id'), partitionId: string().from('partition_id'),
  pageId: string().from('page_id').optional(), page: json().optional(), pageOrders: json().from('page_orders').optional(),
  scoresUpdating: boolean().from('scores_updating'), scoresStale: boolean().from('scores_stale'), computedAt: number().from('computed_at'),
}).primaryKey('datasetId', 'groupId', 'partitionId');
const datasetModelLeaderboardPages = table('datasetModelLeaderboardPages').from('analyze_dataset_model_stats').columns(modelPageColumns).primaryKey('settingsId');
const analysisFiles = table('analysisFiles').from('analysis_files').columns({
  analysisId: string().from('analysis_id'), path: string(), digest: string(),
  sizeBytes: number().from('size_bytes'), narrative: boolean(),
}).primaryKey('analysisId', 'path');
const analyzeBoardParts = table('analyzeBoardParts').from('analyze_board_parts').columns({
  boardId: string().from('board_id'), part: string(), digest: string(), content: json().from('value'),
}).primaryKey('boardId', 'part');
// Named columns only: a board shows no user id, no join key, no group and no setup document.
const campaigns = table('campaigns').columns({
  campaignId: string().from('campaign_id'), datasetId: string().from('dataset_id').optional(),
  customBenchmarkId: string().from('custom_benchmark_id').optional(), status: string(),
  harness: string(), harnessVersion: string().from('harness_version'), provider: string(), model: string(),
  reasoningEffort: string().from('reasoning_effort').optional(), taskTotal: number().from('task_total'),
  finishedCount: number().from('finished_count'), runningCount: number().from('running_count'),
  claimedCount: number().from('claimed_count'), contributorCount: number().from('contributor_count'), scoreSoFar: number().from('score_so_far').optional(),
  publishError: string().from('publish_error').optional(), createdAt: number().from('created_at'), firedAt: number().from('fired_at').optional(),
  completedAt: number().from('completed_at').optional(), endedAt: number().from('ended_at').optional(),
  publishedAt: number().from('published_at').optional(), updatedAt: number().from('updated_at'),
}).primaryKey('campaignId');
const campaignTasks = table('campaignTasks').from('campaign_tasks').columns({
  campaignId: string().from('campaign_id'), taskId: string().from('task_id'), ordinal: number(),
  taskName: string().from('task_name'), state: string(), contributorRef: string().from('contributor_ref').optional(),
  contributorLabel: string().from('contributor_label').optional(), jobId: string().from('job_id').optional(),
  trialId: string().from('trial_id').optional(), reward: number().optional(), returnCount: number().from('return_count'),
  lastFailure: string().from('last_failure').optional(), finishedAt: number().from('finished_at').optional(),
  updatedAt: number().from('updated_at'),
}).primaryKey('campaignId', 'taskId');
// Named columns only: the suggestion, its tasks and its report stay behind the REST list.
const improvementIssues = table('improvementIssues').from('improvement_issues').columns({
  issueId: string().from('issue_id'), state: string(), lastSeenAt: number().from('last_seen_at'),
  dismissedReason: string().from('dismissed_reason').optional(), dismissedAt: number().from('dismissed_at').optional(),
}).primaryKey('issueId');
// Named columns only: `detail` (children, Harbor aggregates, up to 170 KB) stays behind REST.
const runGroupSummaries = table('runGroupSummaries').from('run_group_summaries').columns({
  groupId: string().from('group_id'), datasetId: string().from('dataset_id').optional(),
  customBenchmarkId: string().from('custom_benchmark_id').optional(), createdAt: number().from('created_at'),
  summary: json(),
}).primaryKey('groupId');
const trialDisplayRelations = relationships(trialDisplay, ({many}) => ({
  currentScrubOwner: many({sourceField: ['scrubOwnerId', 'scrubGeneration'], destField: ['userId', 'displayScrubGeneration'], destSchema: scrubOwners}),
}));

export const schema = createSchema({enableLegacyQueries: false, enableLegacyMutators: false, tables: [scrubOwners, tasks, taskDisplay, trials, trialDisplay, jobs, runGroups, runGroupReviewEvents, leaderboardPages, datasetLeaderboardPages, modelLeaderboardPages, datasetModelLeaderboardPages, analysisFiles, analyzeBoardParts, campaigns, campaignTasks, improvementIssues, runGroupSummaries, publicBenchmarkParts],
  relationships: [trialDisplayRelations]});
export type Schema = typeof schema;
export type SyncContext = {userId: string; allowedTasks?: string[]; allowedTrials?: string[]; allowedJobs?: string[]; allowedGroups?: string[]; listedGroups?: string[]; allowedIssues?: string[]; allowedLeaderboardPages?: string[]; allowedAnalyses?: string[]; evidenceAnalyses?: string[]; allowedBoards?: string[]; allowedCampaigns?: string[]};
export const zql = createBuilder(schema);

declare module '@rocicorp/zero' {
  interface DefaultTypes {schema: Schema; context: SyncContext;}
}

// Zero 1.10 legacy query ASTs receive no row filters; only named server queries authorize.
export const permissions = definePermissions(schema, () => ({}));
