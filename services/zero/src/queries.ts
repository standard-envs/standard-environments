import {
  defineQueries,
  defineQuery,
  type AnyQueryDefinition,
  type Query,
  type QueryDefinition,
  type ReadonlyJSONValue,
  type Row,
  type Schema as ZeroSchema,
} from '@rocicorp/zero';
import {z} from 'zod';
import {isAdminRole, MEMBER_KEY, roundKeys} from './benchmark-flags.ts';
import {PLUGIN_HISTORY_PAGE_SIZE} from './plugin-history-page.ts';
import {zql, type CoreSchema, type Schema, type SyncContext} from './schema.ts';
import {createExtraQueries} from './queries-extensions.ts';
import {isAlphanumeric, isSearchWord, pinnedLower, SEARCH_AXES, splitSearchWords} from './search-words.ts';

const taskId = z.object({taskId: z.uuid()});
/** One artifact of a trial, the agent's trajectory unless another path is named. */
const trialDisplayArgs = z.object({trialId: z.uuid(), artifactPath: z.string().max(300).default('agent/trajectory.json')});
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
/** Every stored page a reader names: a Standard or dataset group's, or a model setup's with the owner kind storing it. */
const modelSelection = z.object({settingsId: z.uuid(), owner: z.enum(['benchmark', 'dataset'])}).strict();
export const pageSelection = z.union([leaderboardPageArgs, datasetPageArgs, modelSelection]);
const PAGE_EVIDENCE = 'pageEvidence';
const TASK_VALUES = 'task_values';
/** The board parts a page opens from: the board-wide part, the task list and the stale mark (ADR-0089). */
const FIRST_VIEW = ['["board"]', '["tasks"]', '["stale"]'];
const evidencePage = z.object({page: pageSelection, pageId: z.uuid(), boardId: z.uuid(), readerBenchmarkId: z.uuid().optional()}).strict();
/** A reader reference belongs to the named benchmark, never a dataset. */
function validReaderPage({readerBenchmarkId, page}: z.infer<typeof evidencePage>) {
  return !readerBenchmarkId || ('settingsId' in page ? page.owner === 'benchmark'
    : 'benchmarkId' in page && page.benchmarkId.toLowerCase() === readerBenchmarkId.toLowerCase());
}
/** A literal stored name for one row of the requested page version. */
function isPageEvidence(pageId: string, part: string) {
  try {
    const fields: unknown = JSON.parse(part);
    return Array.isArray(fields) && fields.length === 3 && fields[0] === PAGE_EVIDENCE
      && fields[1] === pageId.toLowerCase() && typeof fields[2] === 'string';
  } catch {return false;}
}
export const evidenceArgs = evidencePage.extend({part: z.string()}).refine(validReaderPage)
  .refine(({pageId, part}) => isPageEvidence(pageId, part));
export const evidencePartsArgs = evidencePage.extend({parts: z.array(z.string())}).refine(validReaderPage)
  .refine(({pageId, parts}) => parts.every(part => isPageEvidence(pageId, part)));

/** A part joins keys on board alone, so the server must also match its page version and a held key. */
function evidenceRows({boardId, pageId, page, readerBenchmarkId}: z.infer<typeof evidencePage>, ctx: SyncContext) {
  const rows = zql.analyzeBoardParts.where('boardId', boardId.toLowerCase());
  const {keys} = ctx;
  if (!keys) return rows;
  if (readerBenchmarkId) {
    const allowed = readerGrant(readerBenchmarkId.toLowerCase(), ctx);
    return rows.whereExists('readerGrants', /** Bind the part to the granted version still on the selected page. */ grants => {
      const version = allowed(grants).where('pageId', pageId.toLowerCase());
      return 'settingsId' in page
        ? version.whereExists('model', /** The requested setup. */ model => model.where('settingsId', page.settingsId.toLowerCase()))
        : version.whereExists('standard', /** The requested group and partition. */ group => group
          .where(({cmp}) => page.groupId ? cmp('groupId', page.groupId.toLowerCase()) : cmp('groupPosition', 0))
          .where(({cmp}) => page.partitionId === null ? cmp('isDefault', true) : cmp('partitionId', page.partitionId)));
    });
  }
  return rows.whereExists('pageKeys', /** A key of that page version the viewer holds. */
    held => held.where('pageId', pageId.toLowerCase()).where('key', 'IN', keys));
}
type StandardSelection = {benchmarkId: string; groupId: string | null; partitionId: string | null};
type DatasetSelection = {datasetId: string; groupId: string; partitionId: string | null};
type ModelSelection = {settingsId: string; owner: 'benchmark' | 'dataset'};
type PageSelection = StandardSelection | DatasetSelection | ModelSelection;
/** A page selection with its ids lower-cased, the form Zero queries compare. */
export const normalizedPage = (page: PageSelection): PageSelection => 'settingsId' in page
  ? {settingsId: page.settingsId.toLowerCase(), owner: page.owner}
  : 'datasetId' in page
    ? {datasetId: page.datasetId.toLowerCase(), groupId: page.groupId.toLowerCase(), partitionId: page.partitionId}
    : {benchmarkId: page.benchmarkId.toLowerCase(), groupId: page.groupId?.toLowerCase() ?? null, partitionId: page.partitionId};
/** The one key that identifies a stored page selection, whatever case its ids were written in. */
export const pageKey = (page: PageSelection): string => JSON.stringify(Object.values(normalizedPage(page)));
/** A source whose run group list a viewer reads: exactly one of a dataset and a custom benchmark. */
export const groupListArgs = z.union([z.object({datasetId: z.uuid()}).strict(), z.object({customBenchmarkId: z.uuid()}).strict()]);
/** A custom benchmark, the one source whose groups have activity rows. */
const groupActivityArgs = z.object({customBenchmarkId: z.uuid()}).strict();
/** One group, named by its id. */
const groupArgs = z.object({groupId: z.uuid()});
/** A source's stored group rows that hold one of *keys*, in the REST list's order; a client has no keys and keeps what the server synced. */
// Review finding (a summary syncs trial-derived values until its scrub lands) is not this query's: the endpoint's lists stopped
// withholding on 2026-11-28 (#2971), and the summary pass scrubs the stored row itself (`trial_data_visible: false`).
const sourceRows = (args: z.output<typeof groupListArgs>, keys: string[] | undefined) => {
  const rows = zql.runGroupSummaries.where(({cmp}) => 'datasetId' in args ? cmp('datasetId', args.datasetId)
    : cmp('customBenchmarkId', args.customBenchmarkId)).orderBy('createdAt', 'desc').orderBy('groupId', 'desc');
  return keys ? rows.whereExists('keys', held => held.where('key', 'IN', keys)) : rows;
};
/** The ids of a source's groups that hold one of *keys*; a client has no keys and keeps what the server synced. */
const sourceIds = (args: z.output<typeof groupListArgs>, keys: string[] | undefined) => {
  const rows = zql.runGroups.where(({cmp}) => 'datasetId' in args ? cmp('datasetId', args.datasetId) : cmp('customBenchmarkId', args.customBenchmarkId));
  return keys ? rows.whereExists('keys', held => held.where('key', 'IN', keys)) : rows;
};
const runStatus = z.enum(['pending', 'running', 'succeeded', 'failed', 'cancelled']);
/** A UUID in the lower case the replica stores, whatever case its caller wrote it in, as REST parses one in any case. */
export const lowerUuid = z.uuid().transform(id => id.toLowerCase());
/** One existing REST history page, with the extra row that tells the client another page exists. */
const PLUGIN_HISTORY_WINDOW = PLUGIN_HISTORY_PAGE_SIZE + 1;
/** Exact plugin selection and an exclusive cursor in the projection's canonical UTC microsecond form. */
const pluginHistoryArgs = z.strictObject({plugin: z.string().min(1), after: z.strictObject({
  createdAt: z.iso.datetime({precision: 6}), id: z.guid().transform(/** Match PostgreSQL UUID text without requiring RFC version bits. */ id => id.toLowerCase()),
}).optional()});
/** What a runs query narrows to as `GET /runs` does, bar `q` and `all_versions` (which REST resolves from a task id): none widens the viewer's keys. */
const runScope = z.object({datasetId: lowerUuid.optional(), customBenchmarkId: lowerUuid.optional(), taskId: lowerUuid.optional(),
  grouped: z.boolean().optional()}).strict()
  .refine(scope => !(scope.datasetId && scope.customBenchmarkId), {message: 'filter by dataset or custom_benchmark, not both'});
// Review finding (null bestReward cursor) does not hold: Zero 1.11.5 reads a null cursor field as null (zqlite gatherStartConstraints),
// and run-paging.test.ts pages across the with-reward/without-reward boundary on an in-memory replica.
/** The last row of the page before, whose id and sort values the next page starts after. */
const runCursor = z.object({jobId: lowerUuid, submittedAt: z.number(), statusRank: z.number(), hasReward: z.boolean(),
  bestReward: z.number().nullable()}).strict();
/** One page of the runs list: `GET /runs`' filters and sorts on stored columns, and the cursor row that replaces its offset. */
export const runListArgs = z.object({scope: runScope.default({}), statuses: z.array(runStatus).min(1).optional(), since: z.number().optional(),
  submittedBy: z.string().min(1).optional(), agent: z.string().min(1).optional(), gradedOnly: z.boolean().default(false),
  includePurged: z.boolean().default(false), sort: z.enum(['submittedAt', 'status', 'reward']).default('submittedAt'),
  order: z.enum(['asc', 'desc']).default('desc'), start: runCursor.optional()}).strict();
/** The runs in flight, which `GET /runs/active` narrows by the same scope and submitter. */
export const runActiveArgs = z.object({scope: runScope.default({}), submittedBy: z.string().min(1).optional()}).strict();
/** The listed runs a search result names, so their rows stay live. */
export const runByIdsArgs = z.object({jobIds: z.array(lowerUuid).min(1)}).strict();
/** One task family as its runs' `family:` key names it (`run_list_reads._family_key`): the task's `org/name`. */
export const runFamilyArgs = z.object({family: z.string().regex(/^[^/]+\/.+$/)}).strict();
/** The jobs a page lists, so each one's status stays live. */
const jobViewportArgs = z.object({jobIds: z.array(z.uuid()).min(1).max(100)});
/** One stored Analyze board, by the id its parts carry. */
const boardArgs = z.object({boardId: z.uuid()});
/** A public benchmark's Analyze selection: its model setup, or a group and a partition (its default when null or empty, as REST reads it). */
export const publicBoardArgs = z.union([z.object({benchmarkId: z.uuid(), settingsId: z.uuid()}).strict(),
  z.object({benchmarkId: z.uuid(), groupId: z.uuid(), partitionId: leaderboardPageArgs.shape.partitionId}).strict()]);
/** An authorized Analyze selection: owner kind and id plus a model setup, or a group and optional partition (ADR-0125). */
export const grantBoardArgs = z.union([
  z.object({ownerKind: z.enum(['benchmark', 'dataset']), ownerId: lowerUuid, settingsId: lowerUuid}).strict(),
  z.object({ownerKind: z.enum(['benchmark', 'dataset']), ownerId: lowerUuid, groupId: lowerUuid, partitionId: leaderboardPageArgs.shape.partitionId}).strict(),
]);
/** One campaign, by id. */
const campaignArgs = z.object({campaignId: z.uuid()});
/** The campaigns a page lists, so each card stays live. */
const campaignViewportArgs = z.object({campaignIds: z.array(z.uuid()).min(1).max(100)});
/** One custom benchmark, by id. */
const benchmarkArgs = z.object({benchmarkId: lowerUuid}).strict();
/** Default window of newest repository imports the UI reads and overlays. */
export const REPO_IMPORTS_WINDOW = 20;
/** One repository's import history, optionally narrowed to one canonical eval-set manifest path. */
const repoImportsArgs = z.object({
  sourceId: lowerUuid,
  manifestPath: z.string().min(1).max(255).nullable().default(null),
  limit: z.number().int().min(1).max(50).default(REPO_IMPORTS_WINDOW),
}).strict();
/** One billing organization, by id. */
const billingOrganizationArgs = z.object({organizationId: lowerUuid}).strict();
/** One canonical dataset publication header, by id. */
const datasetArgs = z.object({datasetId: lowerUuid}).strict();
/** One Library search word, as `splitSearchWords` cuts it from the keywords. */
// The browser splits long keywords into chunks; Code rule 12 ties server length limits to measured incidents.
const searchWordArgs = z.strictObject({word: z.string().refine(isSearchWord)});
/** The viewer's own row takes no argument: the account is the token's, never one a client names. */
export const viewerArgs = z.strictObject({});
/** One SE key's summaries; the verified context supplies the owner. */
const apiKeyRunsArgs = z.strictObject({prefix: z.string()});
/** One plugin's stored source display; authority always comes from the verified context. */
const pluginSourcesArgs = z.strictObject({plugin: z.string()});
/** One deferred roster context for the signed-in viewer. */
const agentVerdictArgs = z.strictObject({plugin: z.boolean()});
/** How long a GitHub App grant proves org membership; `GITHUB_MEMBERSHIP_LIFETIME` in `services/api/src/ge_api/services/orgs.py` is the API's authority. */
export const GITHUB_MEMBERSHIP_MS = 30 * 24 * 60 * 60 * 1000;

/** Whether the viewer may read org lists, as `GET /orgs` requires Contributor; the browser's local context carries no role, so the server decides. */
function mayReadOrganizations(ctx?: SyncContext): boolean | undefined {
  if (!ctx?.role) return undefined;
  return ctx.role === 'contributor' || isAdminRole(ctx.role);
}

/** Whether the viewer reads the admin plugin rows, as the REST routes require; a browser's context carries no role, so the server decides. */
function mayReadAdminRows(ctx?: SyncContext): boolean | undefined {
  return ctx?.role === undefined ? undefined : isAdminRole(ctx.role);
}

/** One org as Settings lists it: named members and the fresh Organization grants on its installation. */
function withOrgMembers(rows: Query<'orgs', Schema>) {
  return rows
    .related('members', /** Every named member, owners first as REST orders them. */ members =>
      members.related('user').orderBy('role', 'desc').orderBy('userId', 'asc'))
    .related('githubGrants', /** Only fresh Organization grants, the org's GitHub-only members. */ grants =>
      grants.where('accountType', 'Organization')
        .where('verifiedAt', '>', Date.now() - GITHUB_MEMBERSHIP_MS)
        .related('user').orderBy('userId', 'asc'));
}
// Review finding (send an oversized id set to REST before asking Zero), shown invalid: that is the same maximum by another route;
// only about 7,000 account ids fill zero-cache's 256 KiB transform body, and no incident calls for it (Code rule 12).
/** The account ids a page shows: the identity provider's text, with no maximum, as no incident asks for one (Code rule 12). */
const personNamesArgs = z.strictObject({userIds: z.array(z.string().min(1)).min(1)});
// Review (REST's page-size cap): a client can request more windows even with a cap, and no measured incident calls for one here (Code rule 12).
/** A bounded definitions window, starting after the previous window's last row. */
export const pipelineDefinitionsArgs = z.strictObject({limit: z.int().positive(), start: z.strictObject({
  catalogDatasetId: z.string(), manifestPath: z.string(), definitionId: lowerUuid,
}).optional()});
/** A bounded runs window in creation order, with a stable id tie-break. */
export const pipelineRunsArgs = z.strictObject({limit: z.int().positive(), start: z.strictObject({
  createdAt: z.number(), runId: lowerUuid,
}).optional()});
/** Every query, with its arguments: a verified token and the viewer's stored keys or own id answer each, and none asks the API. */
// Review finding (keep the old limit of 8 distinct pages a request) does not hold: that limit sized the page list posted to the
// permission endpoint, which a keyed page query no longer reaches, and it carried no dated incident (Code rule 12). A page query is one
// query of a transform batch, as a run or task query is, and the handler answers with the query, never with the page's rows.
// Review finding shown invalid (2026-12-01, keep the endpoint for campaigns because the replica can trail the primary): the replica
// applies whole commits in order and a campaign's key is rewritten in the commit that changes its rule, so a trailing replica gives a
// campaign with the key it held at that commit, never later rows under an earlier key. The endpoint's ids filtered rows of this same
// replica, and an open view was asked again only every 5 s.
/** Page-size maximum matching `ApiSettings.max_page_size` (`settings.py`). */
export const MAX_MEMBER_PAGE_SIZE = 500;
/** One canonical benchmark's members: keyset by ordinal, REST's filters in the query. */
const canonicalTaskArgs = z.object({
  datasetId: lowerUuid,
  after: z.number().int().nonnegative().optional(),
  // Review note, shown invalid: 500 is max_page_size from 2026-08-26
  // (settings.py), the recorded page, not a new cap. Zero refuses past it
  // and REST clamps. Zero does not load ApiSettings, so a GE_API_* override
  // stays on the API process and the literal stays here.
  limit: z.number().int().min(1).max(MAX_MEMBER_PAGE_SIZE).default(50),
  // The words decide the filter: `split_words` adds none for a q of separators alone.
  q: z.string().optional(),
  domain: z.string().trim().min(1).optional(),
  category: z.string().trim().min(1).optional(),
}).strict();
/** The count's arguments: the benchmark-visible (`open`) or every other (`keyed`) member, or both when *part* is omitted, as older tabs ask. */
const canonicalTaskCountArgs = canonicalTaskArgs.extend({part: z.enum(['open', 'keyed']).optional()});
/** Domain or category, the two fields used by benchmark task facets, optionally narrowed by the other filter. */
const taskFacetArgs = z.object({
  datasetId: lowerUuid,
  field: z.enum(['domain', 'category']),
  domain: z.string().trim().min(1).optional(),
  category: z.string().trim().min(1).optional(),
}).strict();
/** A LIKE pattern holding *word* anywhere, with `\`, `%` and `_` taken literally. */
const containing = (word: string) => `%${word.replace(/[\\%_]/g, '\\$&')}%`;
type CanonicalTaskFilter = Partial<z.output<typeof canonicalTaskArgs>> & {datasetId: string};
/** One benchmark's member rows after the `after` ordinal and matching the filters, with no key check. */
const filteredMemberRows = (args: CanonicalTaskFilter) => {
  let rows = zql.canonicalDatasetTaskMembers.where('datasetId', args.datasetId);
  if (args.after !== undefined) rows = rows.where('ordinal', '>', args.after);
  // Review note, shown invalid: each 100-code-point piece matches alone, as in REST's
  // `GET /tasks` fallback (`split_words`, routers/tasks.py), so a long word may add rows and
  // never drops one; matching it whole would make Zero and that fallback disagree.
  for (const word of splitSearchWords(args.q ?? '')) rows = rows.where('searchText', 'LIKE', containing(word));
  if (args.domain) rows = rows.where('domain', args.domain);
  if (args.category) rows = rows.where('category', args.category);
  return rows;
};
type CanonicalTaskRows = typeof zql.canonicalDatasetTaskMembers;
/** The members whose task holds one of the viewer's keys; a client has no keys and keeps what the server synced. */
const heldMemberRows = (rows: CanonicalTaskRows, keys: string[] | undefined) =>
  keys ? rows.whereExists('keys', held => held.where('key', 'IN', keys)) : rows;
/** The filtered members of one benchmark that the viewer can open. */
const canonicalTaskRows = (args: CanonicalTaskFilter, keys: string[] | undefined) => heldMemberRows(filteredMemberRows(args), keys);
/** The key every active account holds (`SIGNED_IN_KEY`, `task_keys.py`). */
export const SIGNED_IN_KEY = 'audience:signed_in';
/** Accept the same GUIDs as the ranked HTTP client. */
const searchArgs = z.strictObject({ids: z.array(z.guid().toLowerCase()).min(1)});
/** The server requires the signed-in audience. Local evaluation keeps what the server synced. */
function signedInValues<T>(values: T[], {keys}: SyncContext) {
  return keys && !keys.includes(SIGNED_IN_KEY) ? [] : values;
}
/** Zero hashes wire arguments before validation, so accept the codec's canonical words and sorted sets. */
const rankedWordArgs = z.strictObject({word: z.string().min(1).refine(/** Exactly one normalized token. */ word =>
  word === pinnedLower(word) && Array.from(word).every(isAlphanumeric))});
const rankedFacetArgs = z.strictObject({axes: z.array(z.enum(SEARCH_AXES)).min(1).refine(/** No duplicates or reordered axes. */ axes =>
  axes.every(/** Compare adjacent axes. */ (axis, i) => !i || axes[i - 1] < axis))});
const rankedMember = z.strictObject({datasetId: z.guid().lowercase(), ordinal: z.int().nonnegative()});
const rankedMemberArgs = z.strictObject({members: z.array(rankedMember).min(1).refine(/** One order per set of pins. */ members =>
  members.every(/** Compare ordinals within a dataset. */ ({datasetId, ordinal}, i) => !i || members[i - 1].datasetId < datasetId ||
    (members[i - 1].datasetId === datasetId && members[i - 1].ordinal < ordinal)))});

/** Check current status on the replica without sending the publication with every hit. */
function currentPublication(rows: Query<'canonicalDatasetPublications', Schema>) {
  return rows.where('isCurrent', true);
}

/** Match exact publication and ordinal pairs across one ranked page. */
function rankedMembers(members: z.infer<typeof rankedMember>[], ctx: SyncContext) {
  const groups = new Map<string, number[]>();
  for (const {datasetId, ordinal} of signedInValues(members, ctx)) {
    const ordinals = groups.get(datasetId) ?? [];
    ordinals.push(ordinal);
    groups.set(datasetId, ordinals);
  }
  const rows = zql.canonicalDatasetTaskMembers.where(/** Keep each ordinal with its dataset. */ ({or, and, cmp}) =>
    or(...Array.from(groups, /** One clause per publication. */ ([id, ordinals]) =>
      and(cmp('datasetId', id), cmp('ordinal', 'IN', ordinals)))));
  const visible = ctx.keys ? heldMemberRows(rows, ctx.keys).whereExists('publication', currentPublication).whereExists('task') : rows;
  return visible.related('task', /** Hydrate the pinned version even when measurements are absent. */ task => task.related('mcps')
    .related('metrics', /** Only account metrics. */ metrics => metrics.where('audience', 'signed_in')));
}
// The per-row key check keeps Zero from counting in SQL (12,000 members: about 1 s with it, 10 ms without, 2026-12-29). A holder of
// the signed-in key skips it, as `task_keys.py` gives every benchmark-visible task that key (pinned in `test_task_keys.py`).
/** The filtered benchmark-visible members that the viewer can open. */
const openMemberRows = (args: CanonicalTaskFilter, keys: string[] | undefined) => {
  const rows = filteredMemberRows(args).where('visibility', 'benchmark');
  return keys?.includes(SIGNED_IN_KEY) ? rows : heldMemberRows(rows, keys);
};
/** The members of one benchmark at these ordinals: the tasks a stored incomplete round lacks. */
const memberOrdinalArgs = z.object({datasetId: lowerUuid, ordinals: z.array(z.number().int().nonnegative())}).strict();
/** One custom benchmark's members: keyset by ordinal, sharing `MAX_MEMBER_PAGE_SIZE`. */
const customMemberArgs = z.object({
  benchmarkId: lowerUuid,
  after: z.number().int().nonnegative().optional(),
  limit: z.number().int().min(1).max(MAX_MEMBER_PAGE_SIZE).default(50),
}).strict();
/** One custom benchmark's member page: keeps inline fork facts by default for older tabs. */
const customMemberPageArgs = customMemberArgs.extend({forkFacts: z.boolean().default(true)});
/** Visible-page member task documents: requested task ids on one benchmark, no extra cap. */
const customMemberDocumentsArgs = z.object({
  benchmarkId: lowerUuid,
  taskIds: z.array(lowerUuid).min(1),
}).strict();
/** Single-select Library taxonomy count arguments: at least one axis key must be named. */
const datasetFacetCountsArgs = z.object({
  domainKey: z.string().min(1).nullable(),
  capabilityKey: z.string().min(1).nullable(),
}).strict().refine(
  /** Enforce the `benchmark_facet_counts.axis_present` invariant. */
  value => value.domainKey !== null || value.capabilityKey !== null,
  {message: 'domainKey or capabilityKey is required'},
);
/** One custom benchmark's member rows gated by both benchmark read keys and task visibility keys. */
const accessibleCustomMemberRows = (benchmarkId: string, keys: string[] | undefined) => {
  const rows = zql.customBenchmarkTaskMembers.where('benchmarkId', benchmarkId);
  if (!keys) return rows;
  return rows
    .whereExists('benchmarkKeys', /** A benchmark read key the viewer holds. */ held => held.where('key', 'IN', keys))
    .whereExists('taskKeys', /** A task visibility key the viewer holds. */ held => held.where('key', 'IN', keys));
};
/** Custom benchmark member rows after the optional keyset cursor, gated by both benchmark and task keys. */
const customMemberRows = (args: z.output<typeof customMemberArgs>, keys: string[] | undefined) => {
  const rows = accessibleCustomMemberRows(args.benchmarkId, keys);
  return args.after !== undefined ? rows.where('ordinal', '>', args.after) : rows;
};
/** A viewer's count override keys: its own, and operators' evidence audience; all without keys. */
const viewerCountKeys = (ctx: SyncContext) => {
  if (!ctx.keys) return undefined;
  return ctx.keys.includes('audience:evidence') ? ['audience:evidence', `user:${ctx.userId}`] : [`user:${ctx.userId}`];
};
/** Ready fork facts include only the account's origin, still readable through both referenced tasks' keys. */
function readyForkFacts(facts: Query<'benchmarkMemberForkFacts', Schema, Row<Schema>['benchmarkMemberForkFacts'] | undefined>, ctx: SyncContext) {
  return facts.where('ready', true).related('viewerOrigins', /** The server selects one viewer; the client retains only synced rows. */ origins => {
    const heldKeys = ctx.keys;
    if (!heldKeys) return origins;
    if (!ctx.userId) return origins.where(/** No viewer, no origin. */ ({or}) => or());
    // Ownership alone does not authorize another owner's private task through a benchmark's share key.
    const keys = heldKeys.filter(key => !key.startsWith('bench:') || !heldKeys.includes(`bench_owner:${key.slice('bench:'.length)}`));
    return origins.where('viewerId', ctx.userId)
      .where(({or, cmp, exists}) => or(cmp('originTaskId', 'IS', null), exists('originTaskKeys', held => held.where('key', 'IN', keys))))
      .where(({or, cmp, exists}) => or(cmp('latestTaskId', 'IS', null), exists('latestTaskKeys', held => held.where('key', 'IN', keys))));
  });
}

// Review note (STA-220): mirrors `ACTIVITY_WINDOW_DAYS = 30` in `ge_api/services/activity.py`
// and `WINDOWS = [7, 30]` in `activity.tsx`; Node cannot share Python constants without a generated JSON artifact.
/** Widest rolling plugin-launch window served to the owner's Activity section (30 days). */
const ACTIVITY_WINDOW_DAYS = 30;
const ACTIVITY_WINDOW_MS = ACTIVITY_WINDOW_DAYS * 24 * 60 * 60 * 1000;
// Review finding (RUN_WINDOW is a cap with no incident) does not hold: a page size refuses nothing, and every later page starts after its cursor row.
// `GET /runs` pages with `limit` the same way: default 50 and no server maximum (routers/runs.py); the Runs table asks for 50 (PAGE_SIZE in
// runs-table.tsx) and its client clamps at 200 (MAX_RUN_PAGE in runs-client.ts), so 51 is that page and the one row that says a next page exists.
/** Rows a page holds: the 50 the table shows and one that tells it a next page exists. */
export const RUN_WINDOW = 51;
// Review finding (a five-second authorization check bounds revocation), shown invalid: permission-generation events
// refresh the token; zero-cache retains its own 300-second check (`config.ts` and `zero-display-sync.md`).
// Review finding (public benchmark keys do not match the viewer) is invalid: custom_benchmark_keys.py uses
// OPEN_BENCHMARK_KEY (`bench:open`), which user_permissions.py grants signed-in viewers.
/** The keys a viewer holds as a member of a shared organization. */
const memberKeys = (keys: readonly string[]) => keys.filter(key => key.startsWith(MEMBER_KEY));
/** Scope benchmark rows and their access metadata to the viewer. */
function visibleCustomBenchmarks(rows: Query<'customBenchmarks', Schema>, ctx: SyncContext | undefined, includeListing = true) {
  const keys = ctx?.keys;
  const userId = ctx?.userId;
  const isAdmin = keys?.includes('audience:evidence') ?? false;
  if (keys) rows = rows.whereExists('keys', /** Keep rows open to the viewer. */ held => held.where('key', 'IN', keys));
  rows = rows.related('keys', /** Say which of the viewer's organizations opens the row. */ held =>
    keys ? held.where('key', 'IN', memberKeys(keys)) : held.where('key', 'LIKE', `${MEMBER_KEY}%`));
  const countKeys = isAdmin ? ['audience:evidence'] : keys;
  rows = rows.related('unapprovedCounts', /** Limit counts to the viewer's keys. */ counts =>
    countKeys ? counts.where('key', 'IN', countKeys) : counts);
  if (!keys || userId) rows = rows.related('viewerShare', /** Limit shares to the viewer. */ share => userId ? share.where('userId', userId) : share);
  if (includeListing && (!keys || isAdmin)) rows = rows.related('publicListing');
  return rows;
}

/** Apply the REST list order and keep benchmarks until they are archived or removed. */
function customBenchmarkList(rows: Query<'customBenchmarks', Schema>, ctx: SyncContext) {
  return visibleCustomBenchmarks(rows.where('archivedAt', 'IS', null)
    .orderBy('updatedAt', 'desc').orderBy('name', 'asc').orderBy('benchmarkId', 'asc'), ctx, false);
}

type RunRows = Query<'runList', Schema>;
/** How a run query joins its key checks: unset lets Zero's planner choose, and `{flip: false}` makes the runs drive each check. */
type KeyJoin = {flip: boolean} | undefined;
/** The rows holding one key, which is how a run is filtered by a value a column cannot hold. */
const keyed = (rows: RunRows, key: string, join?: KeyJoin): RunRows => rows.whereExists('keys', held => held.where('key', key), join);
/** The rows the viewer's stored keys open; a client has no keys and keeps what the server synced. */
function visibleRuns(rows: RunRows, ctx: SyncContext, join?: KeyJoin): RunRows {
  // The handler always sets the keys (pinned in handler.test.ts), so only a client lacks them.
  // Review finding (a run read only through a per-reader live share leaves these lists) stands as decided: access follows the stored
  // keys with no per-viewer exception, `GET /runs` still answers `shared_job`, and on production no non-operator account read a run
  // only that way (2026-11-29, 79 crossing runs; `okf/architectures/zero-display-sync.md`).
  // Review finding (a narrowed run stays listed until its rewritten row replicates, the withheld and floor checks being gone) stands as
  // approved (STA-69 plan, "What changes for a viewer" 2): the pass rewrites the row on the write's own event, ahead of a rebuild's
  // waiting batches (`drain_run_asks`), drops the row of a run it cannot rewrite (`_withhold`), and REST by-id reads keep the live
  // rule.
  const keys = ctx.keys;
  return keys ? rows.whereExists('keys', held => held.where('key', 'IN', keys), join) : rows;
}
/** Attach only the preference parts this reader's keys open. */
function withRunPreferences(rows: RunRows, ctx: SyncContext) {
  // Review finding (a part keyed `live:<job>` never reaches a reader REST lends its source run to) stands as decided for `visibleRuns`:
  // access follows the stored keys with no per-viewer exception, and `GET /runs` still unlocks such a part (`viewer_run_grants`).
  return rows.related('preferenceParts', parts => {
    const preferences = parts.where('hasPreference', true);
    return ctx.keys ? preferences.where('key', 'IN', ctx.keys) : preferences;
  });
}
/** Attach only the trial-outcome parts this reader's keys open, which a family's totals fold over the row's own outcomes. */
function withRunOutcomes(rows: RunRows, ctx: SyncContext) {
  return rows.related('outcomeParts', parts => {
    const outcomes = parts.where('hasOutcomes', true);
    return ctx.keys ? outcomes.where('key', 'IN', ctx.keys) : outcomes;
  });
}
/** The run key of a dataset's runs. */
const datasetKey = (id: string) => `dataset:${id}`;
/** The keys, any one of which puts a run in a custom benchmark's scope for a viewer holding *keys*, as `benchmarkRuns` describes. */
function benchmarkKeys(id: string, keys: readonly string[]): string[] {
  if (keys.some(key => key === `bench:${id}` || key === `bench_owner:${id}` || key === 'audience:evidence')) return [`cb:${id}`];
  return [`cb:open:${id}`, ...memberKeys(keys).map(key => `cb:${key}:${id}`)];
}
/** A custom benchmark's runs: by its `cb:` key for a viewer whose list opens it (owner, sharee) or an operator, else by `cb:open:`, held only
 *  by a published one's runs, or its organization's own key, so a scope tells no one else which runs a private benchmark's tasks have. */
function benchmarkRuns(rows: RunRows, id: string, ctx: SyncContext, join?: KeyJoin): RunRows {
  const own = `cb:${id}`, open = `cb:open:${id}`;
  // A client has no keys and keeps what the server synced under any of these keys.
  if (!ctx.keys) return rows.whereExists('keys', held => held.where(({or, cmp}) => or(cmp('key', 'IN', [own, open]), cmp('key', 'LIKE', `cb:${MEMBER_KEY}%:${id}`))), join);
  const keys = benchmarkKeys(id, ctx.keys);
  return keys.length === 1 ? keyed(rows, keys[0], join) : rows.whereExists('keys', held => held.where('key', 'IN', keys), join);
}
// Review finding (one *join* would flip both a dataset's and a benchmark's check) does not hold: `runScope` refuses the two together.
/** The rows within a scope; a scope narrows the runs the viewer already reads and widens nothing. */
function scopedRuns(rows: RunRows, scope: z.output<typeof runScope>, ctx: SyncContext, join?: KeyJoin): RunRows {
  let scoped = rows;
  if (scope.datasetId) scoped = keyed(scoped, datasetKey(scope.datasetId), join);
  if (scope.customBenchmarkId) scoped = benchmarkRuns(scoped, scope.customBenchmarkId, ctx, join);
  if (scope.taskId) scoped = scoped.where('taskId', scope.taskId);
  return scope.grouped === undefined ? scoped : scoped.where('grouped', scope.grouped);
}
/** A page in REST's order on stored columns, each order ending in the job id, and after the cursor row when one is given. */
function pagedRuns(rows: RunRows, {sort, order, start}: z.output<typeof runListArgs>): RunRows {
  // A run with a reward sorts before one without in either order, so null never ranks.
  const sorted = sort === 'reward' ? rows.orderBy('hasReward', 'desc').orderBy('bestReward', order)
    : rows.orderBy(sort === 'status' ? 'statusRank' : 'submittedAt', order);
  const page = sorted.orderBy('jobId', 'desc').limit(RUN_WINDOW);
  return start ? page.start(start) : page;
}
// Review finding (a scope key's count times runs the viewer cannot read) left as is: a dataset has no owner or audience column (`datasets`), and REST
// filters runs by the same `dataset:` key with no access check (`run_list_reads._conditions`); for a benchmark, `cb:<id>` is counted only for a viewer
// whose list opens it or an operator, else `cb:open:<id>`, which only a published one's runs hold, so a count's duration gives at most a coarse run
// total for a scope the viewer can already open, never who ran which run or what it holds.
/** The keys a runs list checks one at a time (not in an `IN` list), any of which could start its read: its scope's (none when a column or several keys hold the scope),
 *  its submitter's `user:` key, which the API writes exactly when a run's `submitted_by` names them, and its agent's. */
function runDriverKeys(args: z.output<typeof runListArgs>, ctx: SyncContext): {scope?: string; user?: string; agent?: string} {
  const {datasetId, customBenchmarkId} = args.scope;
  let scope: string | undefined;
  if (datasetId) scope = datasetKey(datasetId);
  else if (customBenchmarkId && ctx.keys) {
    const benchmark = benchmarkKeys(customBenchmarkId, ctx.keys);
    if (benchmark.length === 1) scope = benchmark[0];
  }
  return {scope, user: args.submittedBy && `user:${args.submittedBy}`, agent: args.agent && `agent:${args.agent}`};
}
/** A runs list read in window order, kept when the runs hold a key of each filter set and one of the viewer's keys,
 *  match *grouped* when it is set and, unless purged runs are asked for, are not purged. */
export type RunWalk = {sets: string[][]; order: 'asc' | 'desc'; since?: number; start?: {submittedAt: number; jobId: string}; grouped?: boolean;
  includePurged: boolean};
/** One walk bounded by the count of its smallest candidate key. */
type BoundedRunWalk = {walk: RunWalk; within: number};
/** The stored rows that choose what starts a runs list: each key's run count, and whether a list's walk keeps a whole window (`RUN_WINDOW`)
 *  among its first *within* runs, answered in walk order (`permissions.ts` reads both in Postgres). */
export type RunCountReader = {keys: (keys: string[]) => Promise<Record<string, number>>;
  fills: (walks: BoundedRunWalk[], viewerKeys: string[]) => Promise<boolean[]>};
/** The keys that could start a runs list, and its walk. A list no single key could start, one filtered or sorted by a column the walk does not read (status, graded,
 *  task, status rank or reward), or one naming a submitter or agent key the viewer does not hold, whose count's duration reveals runs it cannot read, gets none. */
function runPlan(args: z.output<typeof runListArgs>, ctx: SyncContext & {keys: string[]}): {drivers: string[]; walk: RunWalk} | undefined {
  const driving = runDriverKeys(args, ctx), drivers = Object.values(driving).filter(key => key !== undefined);
  const {datasetId, customBenchmarkId, taskId, grouped} = args.scope;
  if (!drivers.length || args.statuses || args.gradedOnly || taskId || args.sort !== 'submittedAt') return undefined;
  const {keys} = ctx;
  if ([driving.user, driving.agent].some(key => key !== undefined && !keys.includes(key))) return undefined;
  const scope: string[][] = [];
  if (datasetId) scope.push([datasetKey(datasetId)]);
  else if (customBenchmarkId) scope.push(benchmarkKeys(customBenchmarkId, ctx.keys));
  const {order, since, start, includePurged} = args;
  return {drivers, walk: {sets: [...scope, ...[driving.user, driving.agent].flatMap(key => key ? [[key]] : [])], order, since,
    start: start && {submittedAt: start.submittedAt, jobId: start.jobId}, grouped, includePurged}};
}
/** What starts each runs list in *lists* that one key could start, keyed by its parsed arguments' JSON: the key holding fewest runs, or the runs
 *  (null) when that key holds over a window and the walk keeps a whole window within its count, a bound a replica keeps once it holds the counted runs. */
export async function runDrivers(reader: RunCountReader, lists: unknown[], ctx: SyncContext): Promise<Record<string, string | null> | undefined> {
  const {keys} = ctx;
  if (!keys) return undefined;
  const context = {...ctx, keys};
  const plans = lists.map(list => runListArgs.parse(list)).flatMap(/** A list one key could start, by its id, or none. */ args => {
    const plan = runPlan(args, context);
    return plan ? [{id: JSON.stringify(args), ...plan}] : [];
  });
  if (!plans.length) return undefined;
  const held = await reader.keys([...new Set(plans.flatMap(plan => plan.drivers))]);
  const walks: BoundedRunWalk[] = [], indices = new Map<string, number>();
  const choices = plans.map(/** One list's least-held key and the index of its walk when it needs one. */ ({id, drivers, walk}) => {
    const runs = drivers.map(key => held[key] ?? 0), within = Math.min(...runs), driver = drivers[runs.indexOf(within)];
    if (within <= RUN_WINDOW) return {id, driver};
    const walkId = JSON.stringify([walk, within]);
    const index = indices.get(walkId) ?? walks.length;
    if (index === walks.length) {
      indices.set(walkId, index);
      walks.push({walk, within});
    }
    return {id, driver, index};
  });
  const fills = walks.length ? await reader.fills(walks, keys) : [];
  return Object.fromEntries(choices.map(/** Use a filled walk ahead of the key that bounded it. */ ({id, driver, index}) =>
    [id, index !== undefined && fills[index] ? null : driver]));
}
/** How each key check of a runs list joins: the key chosen to start it gets `flip: true` and every other check `flip: false` (all of them when
 *  the runs start it), and with no choice made the planner picks. */
function keyJoins(driver: string | null | undefined): (key?: string) => KeyJoin {
  return /** The join of one key check, or none to leave the planner to pick. */ key => driver === undefined ? undefined
    : {flip: key !== undefined && key === driver};
}
type BoardParts = typeof zql.analyzeBoardParts;
/** A board's document parts: never its page evidence, nor the values parts that repeat its cells (ADR-0089). */
const documentParts = (parts: BoardParts) => parts
  .where('part', 'NOT LIKE', `["${PAGE_EVIDENCE}"%`).where('part', 'NOT LIKE', `["${TASK_VALUES}"%`);
/** The parts a page opens from, by name. */
const firstViewParts = (parts: BoardParts) => parts.where('part', 'IN', FIRST_VIEW);
/** Every part a page loads after its first view: all but those, the cells the values repeat and the evidence, so a new section comes too. */
const laterParts = (parts: BoardParts) => parts
  .where('part', 'NOT IN', FIRST_VIEW).where('part', 'NOT LIKE', '["cells"%').where('part', 'NOT LIKE', `["${PAGE_EVIDENCE}"%`);
/** The key rows of one board the viewer holds; a client has no keys and keeps what the server synced. */
const boardKeyRows = ({boardId}: z.infer<typeof boardArgs>, {keys}: SyncContext) => {
  const rows = zql.analyzeBoardKeys.where('boardId', boardId);
  return keys ? rows.where('key', 'IN', keys) : rows;
};
/** Whose keys, job's markers and purge state open each seat-score part, and which writes hide it (`trial_seat_scores.py`). */
const SEAT_SCORE_PARTS = [
  {part: 'activity', scope: 'activity', sides: ['root']},
  {part: 'counted', scope: 'counted', sides: ['root', 'grade']},
  {part: 'root_link', scope: 'activity', sides: ['subject', 'root']},
] as const;
/** A trial's seat-score parts the viewer may read: every trial a part names holds one of *keys*, waits on no write and, for all
 *  but an operator, is unpurged, as `job_evidence_allowed` rules (`visibility.py`). A client keeps what the server synced. */
const seatScoreRows = (trialId: string, {keys}: SyncContext) => {
  const rows = zql.trialSeatScoreParts.where('subjectTrialId', trialId);
  if (!keys) return rows;
  const operator = keys.includes('audience:evidence');
  return rows.where(/** One branch for each part, whose trials are checked one by one. */ ({or, and, cmp, not, exists}) =>
    or(...SEAT_SCORE_PARTS.map(({part, scope, sides}) => and(cmp('part', part), ...sides.flatMap(side => [
      exists(`${side}Keys`, /** A key of this trial the viewer holds. */ held => held.where('key', 'IN', keys)),
      not(exists(`${side}Pending`, /** A write to this trial's job the worker has not answered. */ marker => marker.where('scope', scope))),
      ...(operator ? [] : [cmp(`${side}Purged`, false)]),
    ])))));
};
/** A public selection's grant row, under one of the viewer's keys. */
const grantRows = (args: z.infer<typeof publicBoardArgs>, {keys}: SyncContext) => {
  let chosen = zql.publicAnalyzeBoards.where('benchmarkId', args.benchmarkId);
  chosen = 'settingsId' in args ? chosen.where('settingsId', args.settingsId)
    : chosen.where('groupId', args.groupId).where(/** The named partition, or the group's default when none is named. */ ({cmp}) => args.partitionId ? cmp('partitionId', args.partitionId) : cmp('isDefault', true));
  return keys ? chosen.where('key', 'IN', keys) : chosen;
};
/** Keys a viewer may match on authorized Analyze, leaderboard or Run scores rows: owners never fall through to sharee or org-member rows. */
export function authorizedGrantKeys(args: Pick<z.output<typeof grantBoardArgs>, 'ownerKind' | 'ownerId'>, keys: readonly string[] | undefined): string[] | undefined {
  if (!keys) return undefined;
  if (args.ownerKind !== 'benchmark' || !keys.includes(`bench_owner:${args.ownerId}`)) return [...keys];
  const shareKey = `bench:${args.ownerId}`;
  return keys.filter(/** Drop benchmark share and org-member keys for the benchmark's owner. */ key => key !== shareKey && !key.startsWith(MEMBER_KEY));
}
/** Limit ordinary-reader grants to current direct sharees outside the benchmark's shared organization. */
function readerGrant(benchmarkId: string, {keys, userId, permissionsGeneration}: SyncContext) {
  const shareKey = `bench:${benchmarkId}`;
  const held = authorizedGrantKeys({ownerKind: 'benchmark', ownerId: benchmarkId}, keys);
  /** A client joins the synced grant. The server also checks the share and permissions generation. */
  return (grants: Query<'readerPageGrants', Schema>) => {
    const rows = grants.where('benchmarkId', benchmarkId);
    if (!keys) return rows.where('key', shareKey);
    if (!userId || permissionsGeneration === undefined || keys.includes('audience:evidence') || !held?.includes(shareKey)) {
      return rows.where('key', 'IN', []);
    }
    return rows.where('key', 'IN', [shareKey])
      .whereExists('viewerShare', /** A revocation or a new membership retires the old transform. */ share => share.where('userId', userId)
        .whereExists('viewer', /** The viewer's current permissions. */ viewer => viewer.where('permissionsGeneration', permissionsGeneration)))
      .whereExists('benchmark', /** Exclude the owner, live public pages and shared organization members. */ benchmark => benchmark
        .where('ownerId', '!=', userId).where('archivedAt', 'IS', null).where('deletionStartedAt', 'IS', null).where('visibility', '!=', 'public')
        .where(({not, exists}) => not(exists('keys', /** Matching membership keys. */ key => key.where('key', 'IN', memberKeys(keys))))));
  };
}
/** An authorized selection's grant rows in deterministic priority order (ADR-0125). */
const authorizedGrantRows = (args: z.output<typeof grantBoardArgs>, {keys}: SyncContext) => {
  let chosen = zql.analyzeBoardGrants.where('ownerKind', args.ownerKind).where('ownerId', args.ownerId);
  chosen = 'settingsId' in args ? chosen.where('settingsId', args.settingsId)
    : chosen.where('groupId', args.groupId).where(/** The named partition, or the group's default when none is named. */ ({cmp}) => args.partitionId ? cmp('partitionId', args.partitionId) : cmp('isDefault', true));
  const allowed = authorizedGrantKeys(args, keys);
  return (allowed ? chosen.where('key', 'IN', allowed) : chosen).orderBy('priority', 'asc').orderBy('key', 'asc');
};
/** An authorized selection's non-grant outcome rows in deterministic priority order (ADR-0125). */
const authorizedStateRows = (args: z.output<typeof grantBoardArgs>, {keys}: SyncContext) => {
  let chosen = zql.analyzeBoardStates.where('ownerKind', args.ownerKind).where('ownerId', args.ownerId);
  chosen = 'settingsId' in args ? chosen.where('settingsId', args.settingsId)
    : chosen.where('groupId', args.groupId).where(/** The named partition, or the group's default when none is named. */ ({cmp}) => args.partitionId ? cmp('partitionId', args.partitionId) : cmp('isDefault', true));
  const allowed = authorizedGrantKeys(args, keys);
  return (allowed ? chosen.where('key', 'IN', allowed) : chosen).orderBy('priority', 'asc').orderBy('key', 'asc');
};
/** A benchmark's audience answers the viewer may read, highest first; a share or member key also needs its live row (ADR-0126). */
function authorizedRoundRows(benchmarkId: string, {keys, userId}: SyncContext) {
  const rows = zql.authorizedBenchmarkRounds.where('benchmarkId', benchmarkId).orderBy('priority', 'asc').orderBy('key', 'asc');
  if (!keys) return rows;
  if (!userId) return rows.where(/** No viewer, no grant. */ ({or}) => or());
  const held = authorizedGrantKeys({ownerKind: 'benchmark', ownerId: benchmarkId}, keys)!;
  const audience = roundKeys(userId, benchmarkId);
  const own = held.filter(/** The viewer's own page, or the operators'. */ key => audience.own.includes(key));
  // An operator holds no `bench_owner:` key, so this also keeps one who owns the benchmark off the member page.
  if (held.includes('audience:evidence')) return rows.where('key', 'IN', own);
  const share = held.filter(/** This benchmark's share key. */ key => key === audience.share);
  const member = memberKeys(held);
  return rows.where(/** The viewer's own page, a live share's or a live membership's. */ ({or, and, cmp, exists}) => or(
    cmp('key', 'IN', own),
    ...(share.length ? [and(cmp('key', 'IN', share), exists('viewerShare', shares => shares.where('userId', userId)))] : []),
    ...(member.length ? [and(cmp('key', 'IN', member), exists('viewerMembership', members => members.where('userId', userId)))] : [])));
}
// Every root ends in a match on `ctx.keys`, or on the token's own `ctx.userId` (`viewer.generation`), bar `people.names`, `datasetPipelines` and
// `datasets.rounds`, open to any signed-in account. The People directory matches `ownerKey` when the server has keys. A tab's fresh token asks again when its stored list changes.
export const coreQueryDefinitions = {
  datasetPipelines: {
    definitions: defineQuery(pipelineDefinitionsArgs, /** Active catalog rows, available to every signed-in account as REST is. */ ({args}) => {
      const rows = zql.datasetPipelineDefinitions.where('active', true).orderBy('catalogDatasetId', 'asc')
        .orderBy('manifestPath', 'asc').orderBy('definitionId', 'asc').limit(args.limit);
      return args.start ? rows.start(args.start) : rows;
    }),
    definitionCount: defineQuery(viewerArgs, /** Count active definitions without replicating all their rows. */ () =>
      zql.datasetPipelineDefinitions.where('active', true).count()),
    runs: defineQuery(pipelineRunsArgs, /** Publication runs, available to every signed-in account as REST is. */ ({args}) => {
      const rows = zql.datasetPipelineRuns.orderBy('createdAt', 'desc').orderBy('runId', 'asc').limit(args.limit);
      return args.start ? rows.start(args.start) : rows;
    }),
    runCount: defineQuery(viewerArgs, /** Count every publication run without replicating its fields. */ () => zql.datasetPipelineRuns.count()),
  },
  analyzeBoards: {
    // Every part of one stored Analyze board, which the page assembles into the document.
    // A board is read through its stored keys (`board_keys.py`); a client has no keys and keeps what the server synced.
    // Review finding (a revoked task share or a role change leaves the owner's key) stands answered: the revoke marks
    // the board and its rebuild rewrites the keys, and `set_role` asks the rule again in its commit (its test was deleted in STA-107).
    // The parts hang off one held key row: tested part by part, 6,172 parts came back as 12,344 rows (03:23Z 2026-12-09).
    // A refresh writes only the key rows that change; a dropped key row moves the read to the viewer's next key in that commit.
    parts: defineQuery(boardArgs, /** One of the viewer's keys on the board, with the board's parts. */ ({args, ctx}) =>
      boardKeyRows(args, ctx).related('parts', documentParts).one()),
    // `view` and `values` are that read in two: what a page opens from, then the rest with compact values for cells (ADR-0089).
    view: defineQuery(boardArgs, /** One of the viewer's keys on the board, with the parts a page opens from. */ ({args, ctx}) =>
      boardKeyRows(args, ctx).related('parts', firstViewParts).one()),
    values: defineQuery(boardArgs, /** One of the viewer's keys on the board, with the parts loaded after the first view. */ ({args, ctx}) =>
      boardKeyRows(args, ctx).related('parts', laterParts).one()),
    // A public benchmark's shared answer (ADR-0061): the stored status with its main and judge parts under one row,
    // so the page never draws a status with another answer's parts; the selection, never a board id, names it.
    publicSelection: defineQuery(publicBoardArgs, /** The selection's shared answer and both boards' parts, under one of the viewer's keys. */ ({args, ctx}) =>
      grantRows(args, ctx).related('parts', documentParts).related('judgeParts', documentParts).one()),
    publicView: defineQuery(publicBoardArgs, /** The shared answer with the parts a page opens from and the whole judge pairing. */ ({args, ctx}) =>
      grantRows(args, ctx).related('parts', firstViewParts).related('judgeParts', documentParts).one()),
    publicValues: defineQuery(publicBoardArgs, /** The shared answer with its main board's parts loaded after the first view. */ ({args, ctx}) =>
      grantRows(args, ctx).related('parts', laterParts).one()),
    // A public selection with no shared answer: `waiting` while its partition is built; it carries no parts.
    publicState: defineQuery(publicBoardArgs, /** The selection's stored non-grant outcome, under one of the viewer's keys. */ ({args, ctx}) => {
      const keys = ctx.keys;
      let chosen = zql.publicAnalyzeStates.where('benchmarkId', args.benchmarkId);
      chosen = 'settingsId' in args ? chosen.where('settingsId', args.settingsId)
        : chosen.where('groupId', args.groupId).where(/** The named partition, or the group's default when none is named. */ ({cmp}) => args.partitionId ? cmp('partitionId', args.partitionId) : cmp('isDefault', true));
      return (keys ? chosen.where('key', 'IN', keys) : chosen).one();
    }),
    // Authorized per-audience grants for non-public and proof-failed benchmarks (ADR-0125).
    grantSelection: defineQuery(grantBoardArgs, /** The authorized selection's highest-priority grant and both boards' parts. */ ({args, ctx}) =>
      authorizedGrantRows(args, ctx).related('parts', documentParts).related('judgeParts', documentParts).one()),
    grantView: defineQuery(grantBoardArgs, /** The authorized grant with first-view parts and the whole judge pairing. */ ({args, ctx}) =>
      authorizedGrantRows(args, ctx).related('parts', firstViewParts).related('judgeParts', documentParts).one()),
    grantValues: defineQuery(grantBoardArgs, /** The authorized grant with its main board's later parts. */ ({args, ctx}) =>
      authorizedGrantRows(args, ctx).related('parts', laterParts).one()),
    grantState: defineQuery(grantBoardArgs, /** The authorized selection's highest-priority non-grant outcome, with no parts. */ ({args, ctx}) =>
      authorizedStateRows(args, ctx).one()),
  },
  campaigns: {
    // A campaign and its tiles are read through its stored key (`campaign_keys.py`), which it holds while `campaign_readable`
    // serves it; a client has no keys and keeps what the server synced.
    // Review finding shown invalid (2026-11-30): no shared helper for the key test. Every keyed query in this file states
    // it inline on its own row type, and a helper for these three alone would leave the other fifteen as they are.
    get: defineQuery(campaignArgs, /** One campaign and this viewer's row, when it holds one of the viewer's keys. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const rows = zql.campaigns.where('campaignId', args.campaignId);
      const keyed = keys ? rows.whereExists('keys', /** One of the viewer's keys. */ held => held.where('key', 'IN', keys)) : rows;
      return keyed
        .related('dataset', /** The dataset's name and org for the board. */ dataset => dataset)
        .related('benchmark', /** A custom benchmark's name for the board. */ benchmark => benchmark)
        .related('viewers', /** Only this viewer's row; the campaign's key already gates it. */ viewer => viewer.where('userId', ctx.userId))
        .one();
    }),
    viewport: defineQuery(campaignViewportArgs, /** The listed campaigns that hold one of the viewer's keys. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const rows = zql.campaigns.where('campaignId', 'IN', args.campaignIds);
      return (keys ? rows.whereExists('keys', /** One of the viewer's keys. */ held => held.where('key', 'IN', keys)) : rows).limit(100);
    }),
    // Every campaign the viewer's keys open, newest first; the page sections and pages the rows locally.
    list: defineQuery(viewerArgs, /** The readable campaigns, with the dataset or custom benchmark their card names. */ ({ctx}) => {
      const keys = ctx.keys;
      const rows = zql.campaigns;
      return (keys ? rows.whereExists('keys', /** One of the viewer's keys. */ held => held.where('key', 'IN', keys)) : rows)
        .related('dataset', /** The dataset's name and org for the card. */ dataset => dataset)
        .related('benchmark', /** A published custom benchmark's name for the card. */ benchmark => benchmark)
        .orderBy('createdAt', 'desc').orderBy('campaignId', 'asc');
    }),
    comparison: defineQuery(campaignArgs, /** Shared standings for a campaign the viewer can read. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const rows = zql.campaignComparisons.where('campaignId', args.campaignId);
      return keys ? rows.whereExists('keys', /** One of the viewer's keys. */ held => held.where('key', 'IN', keys)) : rows;
    }),
    // Every cell of one campaign, up to its benchmark's size, in benchmark order.
    tasks: defineQuery(campaignArgs, /** One campaign's tiles, when it holds one of the viewer's keys. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const rows = zql.campaignTasks.where('campaignId', args.campaignId);
      return (keys ? rows.whereExists('keys', /** One of the viewer's keys. */ held => held.where('key', 'IN', keys)) : rows).orderBy('ordinal', 'asc');
    }),
  },
  leaderboards: {
    readerPage: defineQuery(leaderboardPageArgs, /** A sharee's Standard partition and its owner's build time. */ ({args, ctx}) => {
      const benchmarkId = args.benchmarkId.toLowerCase();
      const allowed = readerGrant(benchmarkId, ctx);
      return zql.readerPages.where('benchmarkId', benchmarkId)
        .where(({cmp}) => args.groupId === null ? cmp('groupPosition', 0) : cmp('groupId', args.groupId.toLowerCase()))
        .where(({cmp}) => args.partitionId === null ? cmp('isDefault', true) : cmp('partitionId', args.partitionId))
        .whereExists('grants', allowed).related('grants', allowed)
        .related('ownerComputedAt', /** Return just the timestamp of the matching stored partition. */ owner =>
          owner.where('pageId', 'IS NOT', null).max('computedAt')).one();
    }),
    readerModelPage: defineQuery(modelPageArgs.extend({benchmarkId: z.uuid()}), /** A sharee's Model setup. */ ({args, ctx}) => {
      const benchmarkId = args.benchmarkId.toLowerCase();
      const allowed = readerGrant(benchmarkId, ctx);
      return zql.readerModelPages.where('benchmarkId', benchmarkId).where('settingsId', args.settingsId.toLowerCase())
        .whereExists('grants', allowed).related('grants', allowed).one();
    }),
    // The server checks the selected page version's reader grant or stored page keys.
    // The client keeps the parts that the server synced.
    evidence: defineQuery(evidenceArgs, /** One expanded row. */ ({args, ctx}) =>
      evidenceRows(args, ctx).where('part', args.part)),
    evidenceParts: defineQuery(evidencePartsArgs, /** The rows requested together by Analyze. */ ({args, ctx}) =>
      evidenceRows(args, ctx).where('part', 'IN', [...new Set(args.parts)])),
    // A benchmark's and a dataset's model setup page; one query each, as each reads its own table. A viewer's order and offset apply in the client.
    modelPage: defineQuery(modelPageArgs, /** A benchmark setup's stored page, when it holds one of the viewer's keys. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const page = zql.modelLeaderboardPages.where('settingsId', args.settingsId);
      return (keys ? page.whereExists('keys', /** One of the viewer's keys. */ held => held.where('key', 'IN', keys)) : page).one();
    }),
    datasetModelPage: defineQuery(modelPageArgs, /** A dataset setup's stored page, when it holds one of the viewer's keys. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const page = zql.datasetModelLeaderboardPages.where('settingsId', args.settingsId);
      return (keys ? page.whereExists('keys', /** One of the viewer's keys. */ held => held.where('key', 'IN', keys)) : page).one();
    }),
    // A dataset group's stored page, one partition per group; null names the group's only one.
    datasetPage: defineQuery(datasetPageArgs, /** A dataset group's stored page, when it holds one of the viewer's keys. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const group = zql.datasetLeaderboardPages.where('datasetId', args.datasetId).where('groupId', args.groupId);
      const page = args.partitionId === null ? group : group.where('partitionId', args.partitionId);
      return (keys ? page.whereExists('keys', /** One of the viewer's keys. */ held => held.where('key', 'IN', keys)) : page).one();
    }),
    page: defineQuery(leaderboardPageArgs, /** A benchmark group's stored page, when it holds one of the viewer's keys. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const page = zql.leaderboardPages.where('benchmarkId', args.benchmarkId)
        .where(({cmp}) => args.groupId === null ? cmp('groupPosition', 0) : cmp('groupId', args.groupId))
        .where(({cmp}) => args.partitionId === null ? cmp('isDefault', true) : cmp('partitionId', args.partitionId));
      return (keys ? page.whereExists('keys', /** One of the viewer's keys. */ held => held.where('key', 'IN', keys)) : page).one();
    }),
  },
  canonicalBenchmarks: {
    // The count adds `part` to the page argument schema and does not apply its limit.
    tasks: defineQuery(canonicalTaskArgs, /** One member page with visible counts, readiness and fork facts. */ ({args, ctx}) => {
      const countKeys = viewerCountKeys(ctx);
      return canonicalTaskRows(args, ctx.keys).related('viewerCounts', /** Limit viewer count overrides to this viewer's keys. */ counts =>
        countKeys ? counts.where('key', 'IN', countKeys) : counts)
        .related('forkFacts', facts => readyForkFacts(facts, ctx)).orderBy('ordinal', 'asc').limit(args.limit + 1);
    }),
    membersByOrdinals: defineQuery(memberOrdinalArgs, /** The members at these ordinals that the viewer holds a key to, by ordinal. */ ({args, ctx}) =>
      canonicalTaskRows({datasetId: args.datasetId}, ctx.keys).where('ordinal', 'IN', args.ordinals).orderBy('ordinal', 'asc')),
    // `visibility` is NOT NULL, so every member is in exactly one part.
    taskCount: defineQuery(canonicalTaskCountArgs, /** The filtered member total, or one part of it, without the cursor. */ ({args, ctx}) => {
      const filter = {...args, after: undefined};
      if (args.part === 'open') return openMemberRows(filter, ctx.keys).count();
      const rows = canonicalTaskRows(filter, ctx.keys);
      return (args.part === 'keyed' ? rows.where('visibility', '!=', 'benchmark') : rows).count();
    }),
    // Review finding (an empty complete group list should fall back to REST) stands invalid:
    // openMemberRows already filters datasetId, and an empty list is the count when no
    // benchmark-visible member is open to the viewer. Treating empty as pending would send
    // that benchmark to GET /tasks/facets on every visit.
    taskFacets: defineQuery(taskFacetArgs, /** Benchmark-visible domain or category counts for tasks the viewer can open. */ ({args, ctx}) =>
      openMemberRows({datasetId: args.datasetId, domain: args.domain, category: args.category}, ctx.keys).groupBy(args.field).count()),
  },
  search: {
    word: defineQuery(rankedWordArgs, /** One packed word across current publications. */ ({args, ctx}) => {
      const rows = zql.benchmarkSearchWords.where('word', 'IN', signedInValues([args.word], ctx));
      return ctx.keys ? rows.whereExists('publication', currentPublication) : rows;
    }),
    facets: defineQuery(rankedFacetArgs, /** The requested axes across current publications. */ ({args, ctx}) => {
      const rows = zql.benchmarkSearchFacets.where('axis', 'IN', signedInValues(args.axes, ctx));
      return ctx.keys ? rows.whereExists('publication', currentPublication) : rows;
    }),
    keyedTasks: defineQuery(viewerArgs, /** Standalone task evidence for the viewer's read keys. */ ({ctx}) => {
      const rows = zql.taskSearchKeyed;
      const keys = ctx.keys;
      return keys ? rows.whereExists('keys', /** The viewer must hold a task grant. */ held =>
        held.where('key', 'IN', signedInValues(keys, ctx))) : rows;
    }),
    members: defineQuery(rankedMemberArgs, /** A ranked page of readable canonical members. */ ({args, ctx}) => rankedMembers(args.members, ctx)),
    benchmarks: defineQuery(searchArgs, /** A ranked page's current publications and signed-in summaries. */ ({args, ctx}) =>
      zql.canonicalDatasetPublications.where('datasetId', 'IN', signedInValues(args.ids, ctx)).where('isCurrent', true)
        .related('metrics', /** Keep publications without measurements. */ rows => rows.where('audience', 'signed_in'))),
    tasks: defineQuery(searchArgs, /** Compact visible task versions and their signed-in summaries. */ ({args, ctx}) => {
      const {keys} = ctx;
      const rows = zql.searchTasks.where('taskId', 'IN', signedInValues(args.ids, ctx));
      const visible = keys ? rows.whereExists('keys', /** A read key the viewer holds. */ held => held.where('key', 'IN', keys)) : rows;
      return visible.related('mcps')
        .related('metrics', /** Keep tasks without measurements. */ metrics => metrics.where('audience', 'signed_in'));
    }),
  },
  tasks: {
    // A task is read through its stored keys (`task_keys.py`); a client has no keys and keeps what the server synced.
    // Review finding (an ended task share closes when the key row's delete replicates, with no check on the primary) stands
    // as approved (STA-69 plan, "What changes for a viewer" 2), as for run rows: the share's own transaction deletes the
    // key row, where the endpoint's answer was re-read every five seconds, and REST task reads keep the live rule.
    display: defineQuery(taskId, /** A task's ready document, when the task holds one of the viewer's keys. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const rows = zql.taskDisplay.where('state', 'ready').where('projectorVersion', 1).where('taskId', args.taskId);
      return (keys ? rows.whereExists('keys', held => held.where('key', 'IN', keys)) : rows).one();
    }),
  },
  trials: {
    // A trial is read through its stored keys (`trial_keys.py`); a client has no keys and keeps what the server synced.
    // Review finding (a trial made private stays readable while the worker is stopped or rolled back) stands as approved
    // (STA-69 plan, "What changes for a viewer" 2), as for run rows and groups: the pass that answers the write narrows
    // the keys, a worker's start rewrites every trial's, and a rollback takes Zero back too (`infra/zero/README.md`).
    display: defineQuery(trialDisplayArgs, /** A trial's ready document, when the trial holds one of the viewer's keys. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const rows = zql.trialDisplay.where('state', 'ready').where('projectorVersion', 2).where('scrubVersion', 3).where('trialId', args.trialId).where('artifactPath', args.artifactPath);
      return (keys ? rows.whereExists('keys', /** The trial's key rows the viewer holds. */ held => held.where('key', 'IN', keys)) : rows).one();
    }),
    // A purge or an unanswered write hides a part through its own columns and markers, in the commit that made it.
    seatScores: defineQuery(z.object({trialId: lowerUuid}), /** A team trial's per-agent score parts, or a regrade's link to the trial that has them. */
      ({args, ctx}) => seatScoreRows(args.trialId, ctx)),
  },
  jobs: {
    // A job is read through its run's stored keys, as the runs list reads it; a client has no keys and keeps what the server synced.
    viewport: defineQuery(jobViewportArgs, ({args, ctx}) => {
      const keys = ctx.keys;
      const rows = zql.jobs.where('jobId', 'IN', args.jobIds);
      return (keys ? rows.whereExists('keys', held => held.where('key', 'IN', keys)) : rows).limit(100);
    }),
  },
  runGroups: {
    // A group is read through its stored keys (`run_group_keys.py`); a client has no keys and keeps what the server synced.
    reviewEvents: defineQuery(groupArgs, ({args, ctx}) => {
      const keys = ctx.keys;
      const rows = zql.runGroupReviewEvents.where('groupId', args.groupId);
      return (keys ? rows.whereExists('keys', held => held.where('key', 'IN', keys)) : rows).one();
    }),
    // A source's stored group rows in the REST list's order; the viewer pages them in the client.
    // Review finding (PR 1567, whole source per page): production's largest source holds 84 groups
    // at about 1.75 KB a summary (detail stays behind REST), about 150 KB, so a cursor buys nothing yet.
    // Reviewed 2026-11-28 (PR 2934): `sourceRows` filters `datasetId`/`customBenchmarkId`
    // case-sensitively against lowercase replica UUIDs, so mixed-case args return zero
    // rows rather than an incomplete list; completeness is checked against `idsForSource`.
    // The handler always sets the keys (pinned in handler.test.ts), so only a client lacks them.
    // An unpublish closes a group when the pass rewrites its keys, not in its own commit (STA-69 plan, item 2), as for run rows:
    // the write's event wakes the pass, which keys the asked groups in a commit ahead of their summaries, and REST keeps the live rule.
    forSource: defineQuery(groupListArgs, ({args, ctx}) => sourceRows(args, ctx.keys)),
    // Every listed group id of a source so the browser knows when a summary row is missing.
    idsForSource: defineQuery(groupListArgs, ({args, ctx}) => sourceIds(args, ctx.keys)),
    // The same ids, each with its submitter and active flag; a group whose row is not stored yet stays listed without one.
    activityForSource: defineQuery(groupActivityArgs, ({args, ctx}) => sourceIds(args, ctx.keys).related('activity')),
    // The viewer's own groups of a source alone, so a page reading its own rows syncs no other person's.
    // Review finding shown invalid (client result wider than the grant): a client has no `ctx.keys`,
    // so rows `forSource` synced for another page can appear here, but nothing more syncs. The one reader,
    // `useStoredNewerVersions`, keeps only the campaign's `viewerGroupIds`; the campaign board test that
    // syncs another person's row of the benchmark holds it.
    ownForSource: defineQuery(groupListArgs, /** Only the submitter's key of the viewer's stored list opens a row here. */
      ({args, ctx}) => sourceRows(args, ctx.keys?.filter(key => key === `user:${ctx.userId}`))),
  },
  runs: {
    // A window of the runs list in REST's order; a client with no keys keeps what the server synced.
    list: defineQuery(runListArgs, ({args, ctx}) => {
      const driving = runDriverKeys(args, ctx), join = keyJoins(ctx.runDrivers?.[JSON.stringify(args)]);
      let rows = scopedRuns(zql.runList, args.scope, ctx, join(driving.scope));
      if (args.statuses) rows = rows.where('status', 'IN', args.statuses);
      if (args.since !== undefined) rows = rows.where('submittedAt', '>=', args.since);
      if (args.submittedBy) rows = rows.where('submittedBy', args.submittedBy);
      // The submitter's key repeats the filter above, so it is checked only when it starts the read.
      if (driving.user && join(driving.user)?.flip) rows = keyed(rows, driving.user, {flip: true});
      if (driving.agent) rows = keyed(rows, driving.agent, join(driving.agent));
      if (args.gradedOnly) rows = rows.where('graded', true);
      // Review finding (a purged rewardless run stays listed until its pass) does not hold as an access leak: the viewer still reads
      // that run (`include_purged` lists it) and its row shows nothing the purge hides, so the lag is that of every stored column.
      if (!args.includePurged) rows = rows.where('purged', false);
      return withRunPreferences(pagedRuns(visibleRuns(rows, ctx, join()), args), ctx);
    }),
    // Every run in flight, newest first: the in-progress strip's whole content and its count.
    // Review (#2004), shown invalid: a bound here would be a cap, since the strip has no next page, and Code rule 12 admits none
    // without a measured or experienced incident; none is recorded, so every visible run in flight is read (`handler.test.ts`).
    active: defineQuery(runActiveArgs, ({args, ctx}) => {
      // SQLite can't size Zero's status list and the replica keeps no stat4, so only a two-ended rank range keeps it off a full scan.
      // `statusRank` is the status's place in the Postgres `run_status` enum (`_facts`, `run_list_rows.py`): a status added before `running` hides runs.
      const inFlight = zql.runList.where('status', 'IN', ['pending', 'running']).where('statusRank', '>=', 1).where('statusRank', '<=', 2)
        .where('purged', false);
      // The few runs in flight drive every key check, each an index lookup, rather than one key driving through every run it holds.
      const join = {flip: false};
      const rows = scopedRuns(inFlight, args.scope, ctx, join);
      return withRunPreferences(visibleRuns(args.submittedBy ? rows.where('submittedBy', args.submittedBy) : rows, ctx, join).orderBy('submittedAt', 'desc').orderBy('jobId', 'desc'), ctx);
    }),
    // The rows a REST search named, kept live: REST already applied its filters, so only visibility narrows them.
    byIds: defineQuery(runByIdsArgs, ({args, ctx}) => withRunPreferences(visibleRuns(zql.runList.where('jobId', 'IN', args.jobIds), ctx), ctx)),
    // Every unpurged run of one task family, newest first, with the outcomes a task's graded history totals; the browser lists the
    // graded ones and folds every one, failed included. A family's whole history syncs (2026-11-30: at most 64 unpurged runs), so no window.
    byFamily: defineQuery(runFamilyArgs, ({args, ctx}) => {
      const rows = visibleRuns(keyed(zql.runList.where('purged', false), `family:${args.family}`), ctx);
      return withRunOutcomes(withRunPreferences(rows.orderBy('submittedAt', 'desc').orderBy('jobId', 'desc'), ctx), ctx);
    }),
  },
  datasets: {
    // Current publications only; client `comparePublications` owns Library card ordering.
    list: defineQuery(viewerArgs, /** Current canonical publications with their legacy dataset fields. */ () =>
      zql.canonicalDatasetPublications.where('isCurrent', true)
        .related('dataset', /** Legacy org, task_count, and description for each card. */ dataset => dataset)),
    // Direct detail lookup admits any publication UUID (current or historical) matching `get_publication`.
    get: defineQuery(datasetArgs, /** One canonical publication and its legacy dataset row by id. */ ({args}) =>
      zql.canonicalDatasetPublications.where('datasetId', args.datasetId)
        .related('dataset', /** Legacy org, task_count, and description for the header. */ dataset => dataset)
        .one()),
    // Atomic per-publication snapshot of current datasets, stored facet pairs, single-select counts, and stale marks (retained for older open bundles).
    facets: defineQuery(viewerArgs, /** Current publications with their legacy metadata, stored facet pairs, counts, and stale marks. */ () =>
      zql.canonicalDatasetPublications.where('isCurrent', true)
        .related('dataset', /** Legacy org, task_count, and description for metadata narrowing. */ dataset => dataset)
        .related('facetPairs', /** Stored domain and capability facet pairs for each publication. */ pairs => pairs)
        .related('facetCounts', /** Stored single-domain, single-capability, and pair task counts for each publication. */ counts => counts)
        .related('staleMarks', /** Pending stale marks awaiting facet pair rebuild for each publication. */ marks => marks)
        .related('countStaleMarks', /** Pending stale marks awaiting facet count rebuild for each publication. */ marks => marks)
        .related('viewerOnlyStaleMarks', /** Pending stale marks awaiting viewer-only facet count rebuild for each publication. */ marks => marks)),
    // Compact one-row-per-publication facet pairs summary for Library filter dropdowns (no raw pairs or single-select counts).
    facetSummaries: defineQuery(viewerArgs, /** Current publications with legacy metadata, one compact facet summary row, and stale marks. */ () =>
      zql.canonicalDatasetPublications.where('isCurrent', true)
        .related('dataset', /** Legacy org, task_count, and description for metadata narrowing. */ dataset => dataset)
        .related('facetSummary', /** Compact per-publication JSONB array of distinct facet pairs. */ summary => summary)
        .related('staleMarks', /** Pending stale marks awaiting facet pair rebuild for each publication. */ marks => marks)
        .related('summaryStaleMarks', /** Pending stale marks awaiting facet summary rebuild for each publication. */ marks => marks)
        .related('viewerOnlyStaleMarks', /** Pending stale marks awaiting viewer-only facet count rebuild for each publication. */ marks => marks)),
    // Narrowed single-select task counts for one active (domain, capability) filter (at most one row per matching publication).
    facetCounts: defineQuery(datasetFacetCountsArgs, /** Current publications with stored task counts narrowed to one single-select taxonomy filter. */ ({args}) =>
      zql.canonicalDatasetPublications.where('isCurrent', true)
        .related('dataset', /** Legacy org, task_count, and description for metadata narrowing. */ dataset => dataset)
        .related('facetCounts', /** Only stored task counts matching the selected domain and capability keys. */ counts => {
          const byDomain = args.domainKey === null ? counts.where('domainKey', 'IS', null) : counts.where('domainKey', args.domainKey);
          return args.capabilityKey === null ? byDomain.where('capabilityKey', 'IS', null) : byDomain.where('capabilityKey', args.capabilityKey);
        })
        .related('staleMarks', /** Pending stale marks awaiting facet pair rebuild for each publication. */ marks => marks)
        .related('countStaleMarks', /** Pending stale marks awaiting facet count rebuild for each publication. */ marks => marks)
        .related('viewerOnlyStaleMarks', /** Pending stale marks awaiting viewer-only facet count rebuild for each publication. */ marks => marks)),
    // The stored Standard board REST serves every reader, sent only while published and built with public rows (ADR-0053); otherwise REST answers.
    // Review finding (no row window, and `hasPublicGap` stored where REST checks gaps live) stands invalid: REST's limit=1000 has no dated
    // incident (Code 12, STA-1019 ruling 1), and hiding a gap task unpublishes the header in that commit (ADR-0053 §2), so this sends none.
    rounds: defineQuery(datasetArgs, /** The header with its complete rows and the incomplete ones REST pages, each in REST's order. */ ({args}) =>
      zql.storedDatasetRounds.where('datasetId', args.datasetId).where('published', true).where('publicRows', true)
        .related('completedRows', /** Best score first, then latest, then REST's digest order as `tieRank`. */ rows => rows.where('complete', true)
          .related('completedRound', /** Its latest shared analysis. */ round => round)
          .orderBy('score', 'desc').orderBy('completedAt', 'desc').orderBy('tieRank', 'asc'))
        .related('incompleteRows', /** Rounds lacking a public task, most covered first, as `incomplete_round_order`. */ rows => rows.where('complete', false)
          .where('hasPublicGap', true)
          .orderBy('coveredTasks', 'desc').orderBy('roundNumber', 'asc').orderBy('completedAt', 'desc').orderBy('tieRank', 'asc'))
        .one()),
    // Single-row taxonomy and readiness stamps confirming stored facet tables are built for the bundled taxonomy version.
    facetState: defineQuery(viewerArgs, /** Stored facet taxonomy and readiness stamps from `site_counts`. */ () =>
      zql.siteCounts.one()),
    // Count stored viewer-only facet count rows matching the viewer's keys (0 in production; >0 falls back to REST).
    viewerOnlyFacetMemberCount: defineQuery(viewerArgs, /** Count stored viewer-only facet count rows matching the viewer's keys. */ ({ctx}) => {
      const rows = zql.benchmarkFacetViewerOnlyCounts;
      return (ctx.keys ? rows.where('key', 'IN', ctx.keys) : rows).count();
    }),
    // Review finding (rate-limit batched searchWord scans) does not hold: a per-account work limit is a cap and a new refusal,
    // which Code rules 12 and 14 admit only with a dated incident or the principal's ask, and none exists; one transform batches
    // every existing Zero query the same way, canonicalTaskRows' LIKE included, so this query adds no new exposure.
    // One search word: each current publication drives one indexed chunk read (`flip: false`), so a match syncs at most 3 chunks.
    searchWord: defineQuery(searchWordArgs, /** Current publications whose stored word set holds *word* inside one of its tokens. */ ({args}) =>
      zql.canonicalDatasetPublications.where('isCurrent', true)
        .whereExists('searchChunks', /** A stored lowercase search chunk holding the word. */ chunks =>
          chunks.where('words', 'LIKE', containing(pinnedLower(args.word))), {flip: false})),
  },
  customBenchmarks: {
    rounds: defineQuery(benchmarkArgs, /** One whole Run scores answer under a key the viewer holds. */ ({args, ctx}) => {
      const row = zql.publicBenchmarkRounds.where('benchmarkId', args.benchmarkId);
      return (ctx.keys ? row.where('key', 'IN', ctx.keys) : row).one();
    }),
    authorizedRounds: defineQuery(benchmarkArgs, /** The viewer's highest audience answer, for a benchmark with no public one. */ ({args, ctx}) =>
      authorizedRoundRows(args.benchmarkId, ctx).one()),
    /** Published, live benchmarks with only the viewer's access metadata. */
    community: defineQuery(viewerArgs, /** Filter the list and related rows by the viewer's keys. */ ({ctx}) =>
      visibleCustomBenchmarks(zql.customBenchmarks.where('visibility', 'public')
        .where('archivedAt', 'IS', null).where('deletionStartedAt', 'IS', null)
        .orderBy('publishedAt', 'desc').orderBy('benchmarkId', 'asc'), ctx)),
    own: defineQuery(viewerArgs, /** List the verified viewer's own benchmarks. */ ({ctx}) =>
      customBenchmarkList(zql.customBenchmarks.where('ownerId', ctx.userId), ctx)),
    shared: defineQuery(viewerArgs, /** List other owners' benchmarks explicitly shared with the verified viewer. */ ({ctx}) =>
      customBenchmarkList(zql.customBenchmarks.where('ownerId', '!=', ctx.userId)
        .whereExists('viewerShare', /** Require a direct share even for operators and public benchmarks. */ share =>
          share.where('userId', ctx.userId)), ctx)),
    // Read through `custom_benchmark_keys`; viewer share, behind-forks flag, and admin listing timestamps stay scoped per viewer.
    get: defineQuery(benchmarkArgs, /** One custom benchmark with viewer-scoped share, owner behind-forks flag, and admin listing timestamps. */ ({args, ctx}) => {
      const keys = ctx?.keys;
      const userId = ctx?.userId;
      let row = visibleCustomBenchmarks(zql.customBenchmarks.where('benchmarkId', args.benchmarkId), ctx);
      if (!keys || userId) row = row.related('behindForks', /** Only the benchmark owner's behind-forks row. */ behind => userId ? behind.where('ownerId', userId) : behind);
      return row.one();
    }),
    // Keyset member pages, exact visible total, visible-page fork facts, and legacy documents, each gated by both benchmark and task keys.
    members: defineQuery(customMemberPageArgs, /** One keyset member page with the viewer's run keys, count overrides and optional fork facts. */ ({args, ctx}) => {
      const keys = ctx.keys;
      const countKeys = viewerCountKeys(ctx);
      const rows = customMemberRows(args, keys)
        .related('runKeys', /** The run keys the viewer holds: any one is `runnable_to`'s yes. */ held => keys ? held.where('key', 'IN', keys) : held)
        .related('viewerCounts', /** Limit viewer count overrides to this viewer's keys. */ counts => countKeys ? counts.where('key', 'IN', countKeys) : counts);
      return (args.forkFacts ? rows.related('forkFacts', facts => readyForkFacts(facts, ctx)) : rows)
        .orderBy('ordinal', 'asc').limit(args.limit + 1);
    }),
    memberCount: defineQuery(customMemberArgs, /** The visible member total, without the cursor. */ ({args, ctx}) =>
      customMemberRows({...args, after: undefined}, ctx.keys).count()),
    // Review finding (cap taskIds on memberForkFacts), shown invalid: Code rules 12 and 14 forbid unmeasured caps/refusals,
    // matching `customMemberDocumentsArgs`, `personNamesArgs` and `runByIdsArgs`; dual key gates and zero-cache body bounds apply.
    memberForkFacts: defineQuery(customMemberDocumentsArgs, /** Visible-page member rows with their ready viewer-scoped fork facts. */ ({args, ctx}) =>
      accessibleCustomMemberRows(args.benchmarkId, ctx.keys)
        .where('taskId', 'IN', args.taskIds)
        .related('forkFacts', facts => readyForkFacts(facts, ctx))
        .orderBy('ordinal', 'asc')),
    memberDocuments: defineQuery(customMemberDocumentsArgs, /** Visible-page member rows with their ready v1 task documents. */ ({args, ctx}) =>
      accessibleCustomMemberRows(args.benchmarkId, ctx.keys)
        .where('taskId', 'IN', args.taskIds)
        .related('document', /** Only ready v1 task display projections. */ doc => doc.where('state', 'ready').where('projectorVersion', 1))
        .orderBy('ordinal', 'asc')),
  },
  viewer: {
    // The viewer's own counter row: `permissionsGeneration` moves when their stored list does, and the tab then asks for a fresh token.
    generation: defineQuery(viewerArgs, ({ctx}) => zql.scrubOwners.where('userId', ctx.userId).one()),
    // The viewer's own profile row and call-record switch; the account is the token's, never one a client names.
    profile: defineQuery(viewerArgs, ({ctx}) => zql.accountProfile.where('userId', ctx.userId).one()),
  },
  gatewayCallDeletions: {
    // The token account's request; an empty list means that owner never asked.
    own: defineQuery(viewerArgs, ({ctx}) => zql.gatewayCallDeletions.where('userId', ctx.userId)),
  },
  apiKeys: {
    // The viewer's own keys, newest first as REST lists them; the hash and salt are in no published column.
    own: defineQuery(viewerArgs, ({ctx}) => zql.apiKeys.where('userId', ctx.userId)
      .orderBy('createdAt', 'desc').orderBy('prefix', 'asc')),
    // Review (#4023), shown invalid: 30-day retention bounds run summaries (3,939 across all keys on 2026-12-06;
    // Code rule 12 forbids unmeasured caps), and gateway_call_deletions omits cutoff from Zero (ADR-0032), so
    // gateway_key_runs updates atomically in the worker's delete transaction (ADR-0051) instead of hiding post-cutoff runs.
    runs: defineQuery(apiKeyRunsArgs, /** Read only the token owner's selected key summaries while that key still belongs to them. */ ({ctx, args}) =>
      zql.apiKeys.where('userId', ctx.userId).where('prefix', args.prefix).where('revokedAt', 'IS', null)
        .related('runs', /** Keep recorded runs newest first with a deterministic tie break. */ runs => runs
          .orderBy('startedAt', 'desc').orderBy('runId', 'desc')).one()),
  },
  agentVerdicts: {
    list: defineQuery(agentVerdictArgs, /** Read the viewer's marker and one ordered verdict context together. */ ({ctx, args}) =>
      zql.agentVerdictViewers.where('userId', ctx.userId).related('verdicts', /** Select one context in roster order. */ rows => rows
        .where('context', args.plugin ? 'plugin' : 'trial').orderBy('position', 'asc').orderBy('harness', 'asc'))),
  },
  agentPickCards: {
    // A query of its own: joined to `agentVerdicts.list`, the cards would reach an open page whose schema lacks them.
    // Review (hide cards while `cards_version` is set too), shown invalid: that mark is a changed pick, list or release, never
    // a revoked key, so the card from before it shows until the rebuild, and hiding it would send a GET for each one.
    own: defineQuery(viewerArgs, /** Read the viewer's cards while their marker is clean; revoking a key dirties it in the same commit. */ ({ctx}) =>
      zql.agentVerdictViewers.where('userId', ctx.userId).where('dirtyVersion', 'IS', null).related('cards')),
  },
  judgeSources: {
    // Both marks: a changed list sets only `cards_version`, and one rebuild clears each mark with the judge rows it wrote.
    own: defineQuery(viewerArgs, /** Read the viewer's judge sources while both marks are clear, with the trial verdicts asking for an endpoint re-probe. */ ({ctx}) =>
      zql.agentVerdictViewers.where('userId', ctx.userId).where('dirtyVersion', 'IS', null).where('cardsVersion', 'IS', null)
        .related('judgeSources', /** Provider order, each source with the shared list it names. */ sources => sources
          .orderBy('credentialKey', 'asc').orderBy('position', 'asc').related('sharedModels'))
        .related('verdicts', /** Only what the REST read would re-probe. */ rows => rows.where('context', 'trial').where('reprobeDue', true))),
  },
  vault: {
    endpoints: defineQuery(viewerArgs, /** Read the verified owner's live endpoints in REST order. */ ({ctx}) => zql.vaultEndpoints.where('userId', ctx.userId).where('revokedAt', 'IS', null)
      .orderBy('createdAt', 'asc').orderBy('endpointId', 'asc')),
    credentials: defineQuery(viewerArgs, /** Read the token owner's live credentials and saved usage. */ ({ctx}) => zql.userCredentials.where('userId', ctx.userId).where('revokedAt', 'IS', null)
      .orderBy('createdAt', 'desc').orderBy('credentialId', 'asc')),
    options: defineQuery(viewerArgs, /** Read deployment options after the handler authenticates the viewer. */ () => zql.credentialVaultOptions.where('id', 'deployment').one()),
  },
  harnesses: {
    catalog: defineQuery(viewerArgs, /** Every catalog entry in REST order, for any signed-in viewer as REST answers. */ () =>
      zql.harnessCatalog.orderBy('position', 'asc')),
  },
  plugins: {
    sources: defineQuery(pluginSourcesArgs, /** One plugin's saved source display, for admins alone. */ ({args, ctx}) => {
      const rows = zql.pluginSourceDisplays.where('plugin', args.plugin);
      return (mayReadAdminRows(ctx) === false ? rows.where(/** No row: an empty OR. */ ({or}) => or()) : rows).one();
    }),
    // `harbor-checks` is `PICK_PLUGIN` in `services/api/src/ge_api/services/harbor_checks.py`: its card shows at any switch.
    // Review finding (store a visible-to-all column instead), kept: the id is the saved row's key, a literal in the web too.
    cards: defineQuery(viewerArgs, /** Every card for an admin; else those open to everyone and Harbor checks'. */ ({ctx}) => mayReadAdminRows(ctx) === false
      ? zql.pluginCards.where(/** Open to everyone, or Harbor checks' card. */ ({or, cmp}) => or(cmp('launch', 'everyone'), cmp('plugin', 'harbor-checks')))
      : zql.pluginCards),
    picks: defineQuery(viewerArgs, /** The viewer's own picks. */ ({ctx}) => zql.userPluginPicks.where('userId', ctx.userId)),
    serviceCredentials: defineQuery(viewerArgs, /** The viewer's own service credential choices. */ ({ctx}) =>
      zql.userPluginCredentials.where('userId', ctx.userId)),
    settings: defineQuery(viewerArgs, /** The shared picks, for admins alone. */ ({ctx}) => mayReadAdminRows(ctx) === false
      ? zql.pluginSettings.where(/** No row: an empty OR. */ ({or}) => or()) : zql.pluginSettings),
    roleSettings: defineQuery(viewerArgs, /** The shared role picks, for admins alone. */ ({ctx}) => mayReadAdminRows(ctx) === false
      ? zql.pluginRoleSettings.where(/** No row: an empty OR. */ ({or}) => or()) : zql.pluginRoleSettings),
    runs: defineQuery(pluginHistoryArgs, /** Run summaries for admins: shared runs (`ownerId` NULL) plus the viewer's own owner-only runs. */ ({args, ctx}) => {
      let rows = zql.pluginHistoryRuns.where('plugin', args.plugin)
        .where(/** Keep shared runs and runs owned by the signed-in viewer. */ ({cmp, or}) =>
          or(cmp('ownerId', 'IS', null), cmp('ownerId', '=', ctx.userId)))
        .orderBy('createdAt', 'desc').orderBy('analysisId', 'desc').limit(PLUGIN_HISTORY_WINDOW);
      if (mayReadAdminRows(ctx) === false) rows = rows.where(/** Deny every non-admin stored role. */ ({or}) => or());
      return args.after ? rows.start({createdAt: args.after.createdAt, analysisId: args.after.id}, {inclusive: false}) : rows;
    }),
    conversations: defineQuery(pluginHistoryArgs, /** Conversation summaries for admins, in the REST list's exact order. */ ({args, ctx}) => {
      let rows = zql.pluginHistoryConversations.where('plugin', args.plugin).orderBy('createdAt', 'desc').orderBy('sessionId', 'desc').limit(PLUGIN_HISTORY_WINDOW);
      if (mayReadAdminRows(ctx) === false) rows = rows.where(/** Deny every non-admin stored role. */ ({or}) => or());
      return args.after ? rows.start({createdAt: args.after.createdAt, sessionId: args.after.id}, {inclusive: false}) : rows;
    }),
  },
  repoSources: {
    // The viewer's connected repositories, newest first, each with its eval-set links; no limit, since the
    // REST list's 200 had no recorded incident (Code rule 12).
    own: defineQuery(viewerArgs, ({ctx}) => zql.repoSources.where('ownerId', ctx.userId)
      .orderBy('createdAt', 'desc').orderBy('sourceId', 'desc')
      .related('benchmarks', /** A repository's live eval-set links by manifest path. */ links => links
        .whereExists('benchmark', /** The linked benchmark is not archived; an archived one frees its set. */
          benchmark => benchmark.where('archivedAt', 'IS', null))
        .orderBy('manifestPath', 'asc'))),
    // One repository's newest imports with their folders; owners read their own and admins/devs read any, matching REST.
    imports: defineQuery(repoImportsArgs, /** Imports for *sourceId*, gated to the source's owner for non-admin roles. */ ({args, ctx}) => {
      let rows = zql.repoImports.where('sourceId', args.sourceId);
      if (args.manifestPath !== null) rows = rows.where('manifestPath', args.manifestPath);
      if (mayReadAdminRows(ctx) === false) {
        rows = rows.whereExists('source', /** The repository row this non-admin viewer owns. */ source => source.where('ownerId', ctx.userId));
      }
      return rows.orderBy('createdAt', 'desc').orderBy('importId', 'desc').limit(args.limit)
        .related('tasks', /** Every imported folder of this import, by path. */ tasks => tasks.orderBy('path', 'asc'));
    }),
  },
  organizations: {
    // Orgs the viewer is a named member of, with every member and the fresh GitHub members of each.
    named: defineQuery(viewerArgs, /** Orgs with a named membership row for the viewer. */ ({ctx}) => mayReadOrganizations(ctx) === false
      ? zql.orgs.where('name', '=', '')
      : withOrgMembers(zql.orgs
        .whereExists('members', /** The one named row that makes the viewer a member. */ member => member.where('userId', ctx.userId)))
        .orderBy('name', 'asc')),
    // Orgs linked to a fresh Organization grant the viewer holds (membership through GitHub alone).
    github: defineQuery(viewerArgs, /** Orgs linked to a fresh Organization grant the viewer holds. */ ({ctx}) => mayReadOrganizations(ctx) === false
      ? zql.orgs.where('name', '=', '')
      : withOrgMembers(zql.orgs
        .whereExists('githubGrants', /** The viewer's own fresh Organization grant on this org's installation. */ grant => grant
          .where('userId', ctx.userId).where('accountType', 'Organization')
          .where('verifiedAt', '>', Date.now() - GITHUB_MEMBERSHIP_MS)))
        .orderBy('name', 'asc')),
  },
  githubOrganizations: {
    // The Organization logins the viewer's fresh grants name, for the Create org buttons.
    own: defineQuery(viewerArgs, /** The viewer's own fresh Organization grants. */ ({ctx}) => mayReadOrganizations(ctx) === false
      ? zql.githubInstallationGrants.where('userId', '=', '')
      : zql.githubInstallationGrants
        .where('userId', ctx.userId).where('accountType', 'Organization')
        .where('verifiedAt', '>', Date.now() - GITHUB_MEMBERSHIP_MS)
        .orderBy('accountLogin', 'asc')),
  },
  billingOrganizations: {
    // The organizations the viewer may use, with their own member row. The internal one goes by role, since its member
    // rows outlive a demotion; a client has no role and keeps what the server synced.
    // Review finding (a demoted admin's tab keeps it for 300 s) shown invalid: a role change moves the account's list
    // generation, so the tab asks for a new token and Zero runs its queries again.
    usable: defineQuery(viewerArgs, /** The viewer's organizations, oldest first. */ ({ctx}) => zql.billingOrganizations
      .where(/** A membership, or the role the internal one asks for. */ ({or, and, cmp, exists}) => or(
        and(cmp('kind', '!=', 'internal'), exists('members', /** The viewer's own row. */ member => member.where('userId', ctx.userId))),
        ...(ctx.role === undefined || isAdminRole(ctx.role) ? [cmp('kind', 'internal')] : [])))
      .related('members', /** The viewer's own row only. */ member => member.where('userId', ctx.userId))
      .orderBy('createdAt', 'asc').orderBy('organizationId', 'asc')),
    // One organization the viewer is in, with every member; the internal one's rows are not kept current.
    detail: defineQuery(billingOrganizationArgs, /** The organization, for its members alone. */ ({args, ctx}) => zql.billingOrganizations
      .where('organizationId', args.organizationId).where('kind', '!=', 'internal')
      .whereExists('members', /** The viewer's own row. */ member => member.where('userId', ctx.userId))
      .related('members', /** Every member by name, in the order they joined. */ members =>
        members.related('user').orderBy('createdAt', 'asc').orderBy('userId', 'asc'))
      .one()),
  },
  people: {
    // Review finding (rename `scrubOwners` to `users` for this read), left as is: the name predates it (`viewer.generation` reads a
    // viewer's own row through the same table), and renaming a schema table is a refactor this read does not need.
    // Any signed-in member may read any account's name and role, as `GET /identity/names` answers (2026-10-07); an unknown id has no row.
    names: defineQuery(personNamesArgs, ({args}) => zql.scrubOwners.where('userId', 'IN', args.userIds)),
  },
  activity: {
    // Owner-only in-flight work counts, unfolded deltas, and 30d 1ms launch buckets.
    inFlight: defineQuery(viewerArgs, /** Owner-only folded in-flight work counts. */ ({ctx}) => {
      const keys = ctx.keys;
      const rows = zql.activityInFlightCounts;
      return keys ? rows.where('ownerKey', 'IN', keys) : rows;
    }),
    inFlightDeltas: defineQuery(viewerArgs, /** Owner-only unfolded in-flight work deltas. */ ({ctx}) => {
      const keys = ctx.keys;
      const rows = zql.activityInFlightDeltas;
      return keys ? rows.where('ownerKey', 'IN', keys) : rows;
    }),
    launches: defineQuery(viewerArgs, /** Owner-only 30-day 1-ms plugin launch buckets. */ ({ctx}) => {
      const keys = ctx.keys;
      // Review note (STA-220): mirrors `organizations.github` to bound initial sync;
      // `maintain_activity_counts` prunes >30d rows in Postgres (replicated as deletes to open tabs)
      // and `activityFromZero` + the one-shot expiry timer exclude expired buckets without polling.
      const rows = zql.activityLaunchBuckets.where('bucketAt', '>=', Date.now() - ACTIVITY_WINDOW_MS);
      return keys ? rows.where('ownerKey', 'IN', keys) : rows;
    }),
  },
};
export const coreQueries = defineQueries(coreQueryDefinitions);

/** The handler checks the same Zod instances Zero uses when it runs each query. */
export const CORE_KEYED_QUERIES: Record<string, z.ZodType> = {};
for (const [namespace, definitions] of Object.entries(coreQueryDefinitions)) {
  for (const [name, definition] of Object.entries(definitions)) {
    CORE_KEYED_QUERIES[`${namespace}.${name}`] = definition.validator as z.ZodType;
  }
}

const scopedQuery = Symbol('viewer-scoped query');

/** A Zero query definition paired with its required Zod validator and bound schema type. */
export type ValidatedQueryDefinition<
  TDef extends AnyQueryDefinition = AnyQueryDefinition,
  TSchema extends ZeroSchema = ZeroSchema,
> = TDef & {
  readonly validator: z.ZodType;
  readonly [scopedQuery]: true;
  readonly $schema?: (schema: TSchema) => TSchema;
};

/** Two-level namespace map of validated extension query definitions (`namespace.query`) for one schema. */
export type ValidatedQueryNamespaces<TSchema extends ZeroSchema = Schema> = {
  readonly [namespace: string]: {
    readonly [query: string]: ValidatedQueryDefinition<AnyQueryDefinition, TSchema>;
  };
};

type CoreQueryTree = typeof coreQueries;

/** Extension namespaces whose `namespace.query` keys match one schema and cannot collide with `coreQueries`. */
export type ExtraQueryNamespaces<
  T extends ValidatedQueryNamespaces<TSchema>,
  TSchema extends ZeroSchema = Schema,
> = {
  readonly [NS in keyof T]: NS extends keyof CoreQueryTree
    ? {readonly [K in keyof T[NS]]: K extends keyof CoreQueryTree[NS] ? never : T[NS][K]}
    : {readonly [K in keyof T[NS]]: T[NS][K]};
};

/** Define one Zero query with its Zod argument validator and schema type bound on the returned definition. */
export function defineValidatedQuery<
  TInput extends ReadonlyJSONValue | undefined,
  TOutput extends ReadonlyJSONValue | undefined,
  TTable extends string,
  TSchema extends ZeroSchema,
  TReturn,
>(
  args: z.ZodType<TOutput, TInput>,
  fn: (options: {args: TOutput; ctx: SyncContext}) => Query<TTable, TSchema, TReturn>,
  authorize: (rows: Query<TTable, TSchema, TReturn>, ctx: SyncContext) => Query<TTable, TSchema, TReturn>,
): QueryDefinition<TTable, TInput, TOutput, TReturn, SyncContext> & {
  readonly validator: z.ZodType<TOutput, TInput>;
  readonly [scopedQuery]: true;
  readonly $schema?: (schema: TSchema) => TSchema;
} {
  /** Apply the extension's viewer policy on every transform, including after revocation. */
  const scoped = (options: {args: TOutput; ctx: SyncContext}) => authorize(fn(options), options.ctx);
  const definition = defineQuery(args, scoped as never) as QueryDefinition<TTable, TInput, TOutput, TReturn, SyncContext>;
  return {...definition, validator: args, [scopedQuery]: true};
}

/** Shared core query builders and predicates supplied to private query extensions. */
const coreQueryHelpers = {
  /** Read the active query builder lazily so test mocks of `schema.ts` without `zql` stay loadable. */
  get zql() { return zql; },
  defineValidatedQuery,
  viewerArgs,
  lowerUuid,
  billingOrganizationArgs,
};
export type CoreQueryHelpers = typeof coreQueryHelpers;

/** Derive both the Zero query tree and argument validator map from core queries and paired extensions. */
export function composeQueries<
  TSchema extends CoreSchema = Schema,
  const Extra extends ValidatedQueryNamespaces<TSchema> = ValidatedQueryNamespaces<TSchema>,
>(
  extra: Extra & ExtraQueryNamespaces<Extra, TSchema>,
) {
  const extraKeyed: Record<string, z.ZodType> = {};
  for (const [namespace, entries] of Object.entries(extra)) {
    for (const [name, definition] of Object.entries(entries)) {
      const key = `${namespace}.${name}`;
      if (Object.hasOwn(CORE_KEYED_QUERIES, key)) {
        throw new Error(`Duplicate Zero query name: ${key}`);
      }
      extraKeyed[key] = definition.validator;
    }
  }
  return {
    queries: defineQueries(coreQueries, extra),
    keyedQueries: {...CORE_KEYED_QUERIES, ...extraKeyed} as Readonly<Record<string, z.ZodType>>,
  };
}

const extraQueries = createExtraQueries(coreQueryHelpers);
const composedQueries = composeQueries<Schema, typeof extraQueries>(extraQueries);
/** Active query argument validators for every authenticated query in this build. */
export const KEYED_QUERIES: Readonly<Record<string, z.ZodType>> = composedQueries.keyedQueries;
/** Active Zero query registry, composed from core queries and build-time private extensions. */
export const queries = composedQueries.queries;
