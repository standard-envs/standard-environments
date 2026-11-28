/** One kind of resource Zero serves: its query namespace, the argument fields holding its ids
 *  and the `SyncContext` list the permission endpoint fills; the next kind is a row here and in `READ_KINDS`. */
export type ReadKind = {kind: string; prefix?: string; ids?: string[]; context: string};

export const READ_KINDS: ReadKind[] = [
  {kind: 'analysis', prefix: 'analyses', ids: ['analysisId'], context: 'allowedAnalyses'},
  // Decided with its analysis, so no query names it.
  {kind: 'analysis_evidence', context: 'evidenceAnalyses'},
  {kind: 'task', prefix: 'tasks', ids: ['taskId'], context: 'allowedTasks'},
  {kind: 'trial', prefix: 'trials', ids: ['trialId'], context: 'allowedTrials'},
  {kind: 'job', prefix: 'jobs', ids: ['jobId', 'jobIds'], context: 'allowedJobs'},
  {kind: 'run_group', prefix: 'runGroups', ids: ['groupId'], context: 'allowedGroups'},
  // Decided per source by the REST list's rule, so a list grant never widens a single-group read.
  {kind: 'run_group_list', context: 'listedGroups'},
  // The viewer's own groups of a source, for `runGroups.ownForSource`.
  {kind: 'own_run_group_list', context: 'ownGroups'},
  // A source-list row whose current stored projection still contains unreadable trial data.
  {kind: 'run_group_withheld', context: 'withheldGroupLists'},
  // The live-share keys of preference sources a viewer reads beyond its run keys; no query names them.
  {kind: 'run_preference_source', context: 'runPreferenceSources'},
  // Runs with a waiting ask or hold whose stored row the reader must not be served yet (`withheld_runs`), dropped on either path.
  {kind: 'run_withheld', context: 'runWithheld'},
  {kind: 'analyze_board', prefix: 'analyzeBoards', ids: ['boardId'], context: 'allowedBoards'},
  {kind: 'campaign', prefix: 'campaigns', ids: ['campaignId', 'campaignIds'], context: 'allowedCampaigns'},
  {kind: 'improvement_issue', prefix: 'improvementIssues', ids: ['issueIds'], context: 'allowedIssues'},
];
