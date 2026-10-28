import {defineQueries, defineQuery} from '@rocicorp/zero';
import {z} from 'zod';
import {zql} from './schema.ts';
import {comparisonArgs, comparisonRequestKey} from './comparison.ts';

const taskId = z.object({taskId: z.uuid()});
const trialId = z.object({trialId: z.uuid()});
const taskIds = z.object({taskIds: z.array(z.uuid()).min(1).max(100)});
const trialIds = z.object({trialIds: z.array(z.uuid()).min(1).max(100)});
const analysisPage = z.object({analysisId: z.uuid(), after: z.string().min(1).max(4096).optional()});
/** Files a page holds, as `GET /analyses/{id}/files` returns at most. */
export const ANALYSIS_FILE_PAGE = 1000;

// Every root query joins grants to the current epoch; revocation removes rows via replication.
export const queries = defineQueries({
  analyses: {
    // Narrative files for every reader of the analysis; evidence only with its evidence grant.
    files: defineQuery(analysisPage, ({args, ctx}) => {
      const page = zql.analysisFiles.where('analysisId', args.analysisId).where('analysisId', 'IN', ctx.allowedAnalyses ?? [args.analysisId])
        .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'analysis')
          .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true)))
        // A client evaluates without the server's lists; the server always passes them.
        .where(({or, and, cmp, exists}) => or(cmp('narrative', true), and(cmp('analysisId', 'IN', ctx.evidenceAnalyses ?? [args.analysisId]),
          exists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'analysis_evidence')
            .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))))))
        .orderBy('path', 'asc').limit(ANALYSIS_FILE_PAGE);
      return args.after === undefined ? page : page.start({analysisId: args.analysisId, path: args.after});
    }),
  },
  analyzeBoards: {
    // Every part of one stored Analyze board, which the page assembles into the document.
    parts: defineQuery(z.object({boardId: z.uuid()}), ({args, ctx}) => zql.analyzeBoardParts.where('boardId', args.boardId)
      .where('boardId', 'IN', ctx.allowedBoards ?? [args.boardId])
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'analyze_board')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true)))),
  },
  comparisons: {
    page: defineQuery(comparisonArgs, ({args, ctx}) => zql.comparisonReads
      .where('userId', ctx.userId).where('requestKey', comparisonRequestKey(args))
      .where('requestKey', 'IN', ctx.allowedComparisons ?? []).where('state', 'IN', ['ready', 'unavailable'])
      .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'comparison')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).one()),
  },
  tasks: {
    get: defineQuery(taskId, ({args, ctx}) => zql.tasks.where('taskId', args.taskId).where('taskId', 'IN', ctx.allowedTasks ?? [args.taskId])
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'task')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).one()),
    viewport: defineQuery(taskIds, ({args, ctx}) => zql.tasks.where('taskId', 'IN', args.taskIds).where('taskId', 'IN', ctx.allowedTasks ?? args.taskIds)
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'task')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).limit(100)),
    display: defineQuery(taskId, ({args, ctx}) => zql.taskDisplay.where('state', 'ready').where('projectorVersion', 1).where('taskId', args.taskId).where('taskId', 'IN', ctx.allowedTasks ?? [args.taskId])
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'task')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).one()),
  },
  trials: {
    get: defineQuery(trialId, ({args, ctx}) => zql.trials.where('trialId', args.trialId).where('trialId', 'IN', ctx.allowedTrials ?? [args.trialId])
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'trial')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).one()),
    viewport: defineQuery(trialIds, ({args, ctx}) => zql.trials.where('trialId', 'IN', args.trialIds).where('trialId', 'IN', ctx.allowedTrials ?? args.trialIds)
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'trial')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).limit(100)),
    display: defineQuery(trialId.extend({artifactPath: z.string().max(300).default('agent/trajectory.json')}),
      ({args, ctx}) => zql.trialDisplay.where('state', 'ready').where('projectorVersion', 1).where('scrubVersion', 1).where('trialId', args.trialId).where('trialId', 'IN', ctx.allowedTrials ?? [args.trialId]).where('artifactPath', args.artifactPath)
        .where(({or, cmp, exists}) => or(cmp('scrubOwnerId', 'IS', null), exists('currentScrubOwner')))
        .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'trial')
          .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).one()),
  },
  jobs: {
    get: defineQuery(z.object({jobId: z.uuid()}), ({args, ctx}) => zql.jobs.where('jobId', args.jobId)
      .where('jobId', 'IN', ctx.allowedJobs ?? [args.jobId])
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'job')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).one()),
    viewport: defineQuery(z.object({jobIds: z.array(z.uuid()).min(1).max(100)}), ({args, ctx}) => zql.jobs.where('jobId', 'IN', args.jobIds)
      .where('jobId', 'IN', ctx.allowedJobs ?? args.jobIds)
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'job')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).limit(100)),
  },
  runGroups: {
    get: defineQuery(z.object({groupId: z.uuid()}), ({args, ctx}) => zql.runGroups.where('groupId', args.groupId)
      .where('groupId', 'IN', ctx.allowedGroups ?? [args.groupId])
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'run_group')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).one()),
    viewport: defineQuery(z.object({groupIds: z.array(z.uuid()).min(1).max(100)}), ({args, ctx}) => zql.runGroups.where('groupId', 'IN', args.groupIds)
      .where('groupId', 'IN', ctx.allowedGroups ?? args.groupIds)
      .whereExists('readGrants', q => q.where('userId', ctx.userId).where('resourceKind', 'run_group')
        .whereExists('activeEpoch', e => e.where('id', 1).where('enabled', true))).limit(100)),
  },
});
