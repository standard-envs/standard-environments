import {defineQueries, defineQuery} from '@rocicorp/zero';
import {z} from 'zod';
import {zql} from './schema.ts';

const taskId = z.object({taskId: z.uuid()});
const trialId = z.object({trialId: z.uuid()});
const taskIds = z.object({taskIds: z.array(z.uuid()).min(1).max(100)});
const trialIds = z.object({trialIds: z.array(z.uuid()).min(1).max(100)});
/** The Standard page a leaderboard read names: the benchmark, and a group and partition (the first group and its default partition when null). */
export const leaderboardPageArgs = z.object({
  benchmarkId: z.uuid(), groupId: z.uuid().nullable().default(null), partitionId: z.string().max(256).nullable().default(null),
}).strict();
/** A dataset group's page: a dataset page always names its group, as its REST read does. */
export const datasetPageArgs = z.object({
  datasetId: z.uuid(), groupId: z.uuid(), partitionId: z.string().max(256).nullable().default(null),
}).strict();
/** A model setup's page, which `leaderboards.modelPage` or `leaderboards.datasetModelPage` reads by its owner kind's table. */
export const modelPageArgs = z.object({settingsId: z.uuid()}).strict();
/** Every stored page the permission endpoint answers: a Standard or dataset group's, or a model setup's with the owner kind storing it. */
export const pageSelection = z.union([leaderboardPageArgs, datasetPageArgs,
  z.object({settingsId: z.uuid(), owner: z.enum(['benchmark', 'dataset'])}).strict()]);
/** Each page query: the arguments naming its page, and for a model page the owner kind whose table stores it. */
export const PAGE_QUERIES: Record<string, {args: typeof leaderboardPageArgs | typeof datasetPageArgs | typeof modelPageArgs; owner?: 'benchmark' | 'dataset'}> = {
  'leaderboards.page': {args: leaderboardPageArgs}, 'leaderboards.datasetPage': {args: datasetPageArgs},
  'leaderboards.modelPage': {args: modelPageArgs, owner: 'benchmark'}, 'leaderboards.datasetModelPage': {args: modelPageArgs, owner: 'dataset'},
};
type StandardSelection = {benchmarkId: string; groupId: string | null; partitionId: string | null};
type DatasetSelection = {datasetId: string; groupId: string; partitionId: string | null};
type ModelSelection = {settingsId: string; owner: 'benchmark' | 'dataset'};
type PageSelection = StandardSelection | DatasetSelection | ModelSelection;
/** A page selection with its ids lower-cased, the form Zero queries and the permission endpoint compare. */
export const normalizedPage = (page: PageSelection): PageSelection => 'settingsId' in page
  ? {settingsId: page.settingsId.toLowerCase(), owner: page.owner}
  : 'datasetId' in page
    ? {datasetId: page.datasetId.toLowerCase(), groupId: page.groupId.toLowerCase(), partitionId: page.partitionId}
    : {benchmarkId: page.benchmarkId.toLowerCase(), groupId: page.groupId?.toLowerCase() ?? null, partitionId: page.partitionId};
/** The one key that identifies a stored page selection, whatever case its ids were written in. */
export const pageKey = (page: PageSelection): string => JSON.stringify(Object.values(normalizedPage(page)));
/** A source whose run group list a viewer reads: exactly one of a dataset and a custom benchmark. */
export const groupListArgs = z.union([z.object({datasetId: z.uuid()}).strict(), z.object({customBenchmarkId: z.uuid()}).strict()]);
/** Each list query, answered per source by the permission endpoint rather than by named ids. */
export const LIST_QUERIES: Record<string, true> = {'runGroups.forSource': true};
const analysisPage = z.object({analysisId: z.uuid(), after: z.string().min(1).max(4096).optional()});
/** Files a page holds, as `GET /analyses/{id}/files` returns at most. */
export const ANALYSIS_FILE_PAGE = 1000;

// Every root query ends in `IN ctx.allowedX`, the lists the permission endpoint answers; revocation lands at the next retransform.
export const queries = defineQueries({
  analyses: {
    // Narrative files for every reader of the analysis; evidence only when the endpoint allowed it.
    files: defineQuery(analysisPage, ({args, ctx}) => {
      const page = zql.analysisFiles.where('analysisId', args.analysisId).where('analysisId', 'IN', ctx.allowedAnalyses ?? [args.analysisId])
        // A client evaluates without the server's lists; the server always passes them.
        .where(({or, cmp}) => or(cmp('narrative', true), cmp('analysisId', 'IN', ctx.evidenceAnalyses ?? [args.analysisId])))
        .orderBy('path', 'asc').limit(ANALYSIS_FILE_PAGE);
      return args.after === undefined ? page : page.start({analysisId: args.analysisId, path: args.after});
    }),
  },
  analyzeBoards: {
    // Every part of one stored Analyze board, which the page assembles into the document.
    parts: defineQuery(z.object({boardId: z.uuid()}), ({args, ctx}) => zql.analyzeBoardParts.where('boardId', args.boardId)
      .where('boardId', 'IN', ctx.allowedBoards ?? [args.boardId])),
  },
  campaigns: {
    get: defineQuery(z.object({campaignId: z.uuid()}), ({args, ctx}) => zql.campaigns.where('campaignId', args.campaignId)
      .where('campaignId', 'IN', ctx.allowedCampaigns ?? [args.campaignId]).one()),
    viewport: defineQuery(z.object({campaignIds: z.array(z.uuid()).min(1).max(100)}), ({args, ctx}) => zql.campaigns
      .where('campaignId', 'IN', args.campaignIds).where('campaignId', 'IN', ctx.allowedCampaigns ?? args.campaignIds).limit(100)),
    // Every cell of one campaign, up to its benchmark's size, in benchmark order.
    tasks: defineQuery(z.object({campaignId: z.uuid()}), ({args, ctx}) => zql.campaignTasks.where('campaignId', args.campaignId)
      .where('campaignId', 'IN', ctx.allowedCampaigns ?? [args.campaignId]).orderBy('ordinal', 'asc')),
  },
  improvementIssues: {
    // The page's listed issues, so a verdict or a dismissal reaches an open panel.
    viewport: defineQuery(z.object({issueIds: z.array(z.uuid()).min(1).max(100)}), ({args, ctx}) => zql.improvementIssues
      .where('issueId', 'IN', args.issueIds).where('issueId', 'IN', ctx.allowedIssues ?? args.issueIds).limit(100)),
  },
  leaderboards: {
    // One stored page, shared by every viewer the endpoint allowed it to; a viewer's order and offset apply in the client.
    // A benchmark's and a dataset's model setup page, under Standard's allow list; one query each, as each reads its own table.
    modelPage: defineQuery(modelPageArgs, /** A benchmark setup's stored page, when the allow list grants it. */ ({args, ctx}) => {
      const page = zql.modelLeaderboardPages.where('settingsId', args.settingsId);
      return (ctx.allowedLeaderboardPages ? page.where('pageId', 'IN', ctx.allowedLeaderboardPages) : page).one();
    }),
    datasetModelPage: defineQuery(modelPageArgs, /** A dataset setup's stored page, when the allow list grants it. */ ({args, ctx}) => {
      const page = zql.datasetModelLeaderboardPages.where('settingsId', args.settingsId);
      return (ctx.allowedLeaderboardPages ? page.where('pageId', 'IN', ctx.allowedLeaderboardPages) : page).one();
    }),
    // A dataset group's stored page, one partition per group; null names the group's only one.
    datasetPage: defineQuery(datasetPageArgs, /** A dataset group's stored page, when the allow list grants it. */ ({args, ctx}) => {
      const group = zql.datasetLeaderboardPages.where('datasetId', args.datasetId).where('groupId', args.groupId);
      const page = args.partitionId === null ? group : group.where('partitionId', args.partitionId);
      return (ctx.allowedLeaderboardPages ? page.where('pageId', 'IN', ctx.allowedLeaderboardPages) : page).one();
    }),
    page: defineQuery(leaderboardPageArgs, ({args, ctx}) => {
      const page = zql.leaderboardPages.where('benchmarkId', args.benchmarkId)
        .where(({cmp}) => args.groupId === null ? cmp('groupPosition', 0) : cmp('groupId', args.groupId))
        .where(({cmp}) => args.partitionId === null ? cmp('isDefault', true) : cmp('partitionId', args.partitionId));
      // A client evaluates without the server's list; the server always passes it, empty when nothing is allowed.
      // Review finding (PR 1260, fail closed while /sync/authorize is down) stands as decided: Zero keeps what a
      // viewer was already allowed during an outage (PR rules box, approved 2026-10-28).
      return (ctx.allowedLeaderboardPages ? page.where('pageId', 'IN', ctx.allowedLeaderboardPages) : page).one();
    }),
  },
  tasks: {
    get: defineQuery(taskId, ({args, ctx}) => zql.tasks.where('taskId', args.taskId).where('taskId', 'IN', ctx.allowedTasks ?? [args.taskId]).one()),
    viewport: defineQuery(taskIds, ({args, ctx}) => zql.tasks.where('taskId', 'IN', args.taskIds).where('taskId', 'IN', ctx.allowedTasks ?? args.taskIds).limit(100)),
    display: defineQuery(taskId, ({args, ctx}) => zql.taskDisplay.where('state', 'ready').where('projectorVersion', 1).where('taskId', args.taskId).where('taskId', 'IN', ctx.allowedTasks ?? [args.taskId]).one()),
  },
  trials: {
    get: defineQuery(trialId, ({args, ctx}) => zql.trials.where('trialId', args.trialId).where('trialId', 'IN', ctx.allowedTrials ?? [args.trialId]).one()),
    viewport: defineQuery(trialIds, ({args, ctx}) => zql.trials.where('trialId', 'IN', args.trialIds).where('trialId', 'IN', ctx.allowedTrials ?? args.trialIds).limit(100)),
    display: defineQuery(trialId.extend({artifactPath: z.string().max(300).default('agent/trajectory.json')}),
      ({args, ctx}) => zql.trialDisplay.where('state', 'ready').where('projectorVersion', 1).where('scrubVersion', 1).where('trialId', args.trialId).where('trialId', 'IN', ctx.allowedTrials ?? [args.trialId]).where('artifactPath', args.artifactPath)
        .where(({or, cmp, exists}) => or(cmp('scrubOwnerId', 'IS', null), exists('currentScrubOwner'))).one()),
  },
  jobs: {
    get: defineQuery(z.object({jobId: z.uuid()}), ({args, ctx}) => zql.jobs.where('jobId', args.jobId)
      .where('jobId', 'IN', ctx.allowedJobs ?? [args.jobId]).one()),
    viewport: defineQuery(z.object({jobIds: z.array(z.uuid()).min(1).max(100)}), ({args, ctx}) => zql.jobs.where('jobId', 'IN', args.jobIds)
      .where('jobId', 'IN', ctx.allowedJobs ?? args.jobIds).limit(100)),
  },
  runGroups: {
    reviewEvents: defineQuery(z.object({groupId: z.uuid()}), ({args, ctx}) => zql.runGroupReviewEvents.where('groupId', args.groupId)
      .where('groupId', 'IN', ctx.allowedGroups ?? [args.groupId]).one()),
    get: defineQuery(z.object({groupId: z.uuid()}), ({args, ctx}) => zql.runGroups.where('groupId', args.groupId)
      .where('groupId', 'IN', ctx.allowedGroups ?? [args.groupId]).one()),
    viewport: defineQuery(z.object({groupIds: z.array(z.uuid()).min(1).max(100)}), ({args, ctx}) => zql.runGroups.where('groupId', 'IN', args.groupIds)
      .where('groupId', 'IN', ctx.allowedGroups ?? args.groupIds).limit(100)),
    // A source's stored group rows in the REST list's order; the viewer pages them in the client.
    // Review finding (PR 1567, whole source per page): production's largest source holds 84 groups
    // at about 1.75 KB a summary (detail stays behind REST), about 150 KB, so a cursor buys nothing yet.
    forSource: defineQuery(groupListArgs, ({args, ctx}) => {
      const rows = zql.runGroupSummaries.where(({cmp}) => 'datasetId' in args ? cmp('datasetId', args.datasetId)
        : cmp('customBenchmarkId', args.customBenchmarkId)).orderBy('createdAt', 'desc').orderBy('groupId', 'desc');
      // A client evaluates without the server's list; the server always passes it, empty when nothing is listed.
      return ctx.listedGroups ? rows.where('groupId', 'IN', ctx.listedGroups) : rows;
    }),
  },
});
