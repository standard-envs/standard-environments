import {boolean, createBuilder, createSchema, definePermissions, json, number, relationships, string, table} from '@rocicorp/zero';

const grants = table('syncReadGrants').from('sync_read_grants').columns({
  userId: string().from('user_id'), resourceKind: string().from('resource_kind'),
  resourceId: string().from('resource_id'), epoch: number(),
}).primaryKey('userId', 'resourceKind', 'resourceId');
const epoch = table('syncAuthorizationEpoch').from('sync_authorization_epoch').columns({
  id: number(), version: number(), enabled: boolean(),
}).primaryKey('id');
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
const runGroups = table('runGroups').from('run_groups').columns({
  groupId: string().from('group_id'), selectedTaskCount: number().from('selected_task_count'),
  totalTaskCount: number().from('total_task_count').optional(), plannedTrialCount: number().from('planned_trial_count'),
  cancelRequestedAt: number().from('cancel_requested_at').optional(), createdAt: number().from('created_at'),
}).primaryKey('groupId');
const comparisonReads = table('comparisonReads').from('comparison_reads').columns({
  snapshotId: string().from('snapshot_id'), userId: string().from('user_id'), benchmarkId: string().from('benchmark_id'),
  requestKey: string().from('request_key'), sourceVersion: number().from('source_version'), generation: number(), publishedGeneration: number().from('published_generation'),
  authorizationEpoch: number().from('authorization_epoch'), state: string(), document: json().optional(), updatedAt: number().from('updated_at'),
}).primaryKey('snapshotId');
const analysisFiles = table('analysisFiles').from('analysis_files').columns({
  analysisId: string().from('analysis_id'), path: string(), digest: string(),
  sizeBytes: number().from('size_bytes'), narrative: boolean(),
}).primaryKey('analysisId', 'path');
const analyzeBoardParts = table('analyzeBoardParts').from('analyze_board_parts').columns({
  boardId: string().from('board_id'), part: string(), digest: string(), content: json().from('value'),
}).primaryKey('boardId', 'part');
const analyzeBoardPartRelations = relationships(analyzeBoardParts, ({many}) => ({
  readGrants: many({sourceField: ['boardId'], destField: ['resourceId'], destSchema: grants}),
}));
const analysisFileRelations = relationships(analysisFiles, ({many}) => ({
  readGrants: many({sourceField: ['analysisId'], destField: ['resourceId'], destSchema: grants}),
}));
const comparisonRelations = relationships(comparisonReads, ({many}) => ({
  readGrants: many({sourceField: ['snapshotId'], destField: ['resourceId'], destSchema: grants}),
  activeEpoch: many({sourceField: ['authorizationEpoch'], destField: ['version'], destSchema: epoch}),
}));
const jobRelations = relationships(jobs, ({many}) => ({
  readGrants: many({sourceField: ['jobId'], destField: ['resourceId'], destSchema: grants}),
}));
const groupRelations = relationships(runGroups, ({many}) => ({
  readGrants: many({sourceField: ['groupId'], destField: ['resourceId'], destSchema: grants}),
}));
const grantEpoch = relationships(grants, ({many}) => ({
  activeEpoch: many({sourceField: ['epoch'], destField: ['version'], destSchema: epoch}),
}));
const taskRelations = relationships(tasks, ({many}) => ({
  readGrants: many({sourceField: ['taskId'], destField: ['resourceId'], destSchema: grants}),
}));
const taskDisplayRelations = relationships(taskDisplay, ({many}) => ({
  readGrants: many({sourceField: ['taskId'], destField: ['resourceId'], destSchema: grants}),
}));
const trialRelations = relationships(trials, ({many}) => ({
  readGrants: many({sourceField: ['trialId'], destField: ['resourceId'], destSchema: grants}),
}));
const trialDisplayRelations = relationships(trialDisplay, ({many}) => ({
  currentScrubOwner: many({sourceField: ['scrubOwnerId', 'scrubGeneration'], destField: ['userId', 'displayScrubGeneration'], destSchema: scrubOwners}),
  readGrants: many({sourceField: ['trialId'], destField: ['resourceId'], destSchema: grants}),
}));

export const schema = createSchema({enableLegacyQueries: false, enableLegacyMutators: false, tables: [grants, epoch, scrubOwners, tasks, taskDisplay, trials, trialDisplay, jobs, runGroups, comparisonReads, analysisFiles, analyzeBoardParts],
  relationships: [grantEpoch, taskRelations, taskDisplayRelations, trialRelations, trialDisplayRelations, jobRelations, groupRelations, comparisonRelations, analysisFileRelations, analyzeBoardPartRelations]});
export type Schema = typeof schema;
export type SyncContext = {userId: string; allowedTasks?: string[]; allowedTrials?: string[]; allowedJobs?: string[]; allowedGroups?: string[]; allowedComparisons?: string[]; allowedAnalyses?: string[]; evidenceAnalyses?: string[]; allowedBoards?: string[]};
export const zql = createBuilder(schema);

declare module '@rocicorp/zero' {
  interface DefaultTypes {schema: Schema; context: SyncContext;}
}

// Zero 1.10 legacy query ASTs receive no row grants; only named server queries authorize.
export const permissions = definePermissions(schema, () => ({}));
