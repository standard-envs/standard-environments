/** One kind of resource Zero serves: the query namespace that names it, the argument fields
 *  holding its ids, and the `SyncContext` list the permission endpoint's answer fills. The
 *  next kind is one row here and one in the API's `READ_KINDS`. */
export type ReadKind = {kind: string; prefix?: string; ids?: string[]; context: string};

export const READ_KINDS: ReadKind[] = [
  {kind: 'analysis', prefix: 'analyses', ids: ['analysisId'], context: 'allowedAnalyses'},
  // Decided with its analysis, so no query names it.
  {kind: 'analysis_evidence', context: 'evidenceAnalyses'},
  {kind: 'task', prefix: 'tasks', ids: ['taskId', 'taskIds'], context: 'allowedTasks'},
  {kind: 'trial', prefix: 'trials', ids: ['trialId', 'trialIds'], context: 'allowedTrials'},
  {kind: 'job', prefix: 'jobs', ids: ['jobId', 'jobIds'], context: 'allowedJobs'},
  {kind: 'run_group', prefix: 'runGroups', ids: ['groupId', 'groupIds'], context: 'allowedGroups'},
];
