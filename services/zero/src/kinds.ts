/** One kind of resource the permission endpoint still decides: its query namespace, the argument fields holding its ids
 *  and the `SyncContext` list the endpoint fills; a kind leaves when its rows hold keys (`KEYED_QUERIES` in queries.ts). */
export type ReadKind = {kind: string; prefix?: string; ids?: string[]; context: string};

export const READ_KINDS: ReadKind[] = [
  {kind: 'analysis', prefix: 'analyses', ids: ['analysisId'], context: 'allowedAnalyses'},
  // Decided with its analysis, so no query names it.
  {kind: 'analysis_evidence', context: 'evidenceAnalyses'},
  {kind: 'task', prefix: 'tasks', ids: ['taskId'], context: 'allowedTasks'},
  {kind: 'trial', prefix: 'trials', ids: ['trialId'], context: 'allowedTrials'},
  {kind: 'analyze_board', prefix: 'analyzeBoards', ids: ['boardId'], context: 'allowedBoards'},
  {kind: 'campaign', prefix: 'campaigns', ids: ['campaignId', 'campaignIds'], context: 'allowedCampaigns'},
  {kind: 'improvement_issue', prefix: 'improvementIssues', ids: ['issueIds'], context: 'allowedIssues'},
];
