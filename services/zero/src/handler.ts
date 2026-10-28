import {mustGetQuery} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {z} from 'zod';
import {queries} from './queries.ts';
import {schema} from './schema.ts';
import {readRequestBody} from './body.ts';
import {comparisonArgs, comparisonRequestKey} from './comparison.ts';

const queryNames = z.enum(['analyses.files', 'analyzeBoards.parts', 'comparisons.page', 'tasks.get', 'tasks.display', 'tasks.viewport', 'trials.get', 'trials.display', 'trials.viewport', 'jobs.get', 'jobs.viewport', 'runGroups.get', 'runGroups.viewport']);
const wireRequest = z.tuple([z.literal('transform'), z.array(z.object({
  id: z.string().max(128), name: queryNames, args: z.tuple([z.unknown()]),
})).max(100)]);
const authorization = z.object({user_id: z.string().min(1), epoch: z.number().int().nonnegative(),
  comparisons: z.array(z.object({request_key: z.string(), snapshot_id: z.uuid()})).max(8).default([]),
  allowed: z.array(z.object({kind: z.enum(['task', 'trial', 'job', 'run_group', 'analysis', 'analysis_evidence', 'analyze_board']), id: z.uuid()})).max(200)});
const resourceArgs = z.object({analysisId: z.uuid().optional(), after: z.string().optional(), boardId: z.uuid().optional(), jobId: z.uuid().optional(), groupId: z.uuid().optional(),
  jobIds: z.array(z.uuid()).max(100).optional(), groupIds: z.array(z.uuid()).max(100).optional(), taskId: z.uuid().optional(), trialId: z.uuid().optional(),
  taskIds: z.array(z.uuid()).max(100).optional(), trialIds: z.array(z.uuid()).max(100).optional()});
type ResourceArgs = z.output<typeof resourceArgs>;
/** Per query family: the grant kind Python authorizes and the resource IDs its arguments name. */
const resourceFamilies = {
  analyses: {kind: 'analysis', ids: (a: ResourceArgs) => a.analysisId ? [a.analysisId] : []},
  analyzeBoards: {kind: 'analyze_board', ids: (a: ResourceArgs) => a.boardId ? [a.boardId] : []},
  tasks: {kind: 'task', ids: (a: ResourceArgs) => [...(a.taskIds ?? []), ...(a.taskId ? [a.taskId] : [])]},
  trials: {kind: 'trial', ids: (a: ResourceArgs) => [...(a.trialIds ?? []), ...(a.trialId ? [a.trialId] : [])]},
  jobs: {kind: 'job', ids: (a: ResourceArgs) => [...(a.jobIds ?? []), ...(a.jobId ? [a.jobId] : [])]},
  runGroups: {kind: 'run_group', ids: (a: ResourceArgs) => [...(a.groupIds ?? []), ...(a.groupId ? [a.groupId] : [])]},
} as const;
type ResourceKind = (typeof resourceFamilies)[keyof typeof resourceFamilies]['kind'];

/** Resolve bounded named queries through Python's existing visibility predicates. */
export async function handleRequest(request: Request, authorizationURL: string, fetcher: typeof fetch = fetch): Promise<Response> {
  if (request.method !== 'POST') return new Response(null, {status: 405});
  const bearer = request.headers.get('authorization');
  if (!bearer?.startsWith('Bearer ')) return Response.json({error: 'Unauthorized'}, {status: 401});
  const text = await readRequestBody(request);
  if (text === null) return Response.json({error: 'Request too large'}, {status: 413});
  let json: unknown;
  try {json = JSON.parse(text);} catch {return Response.json({error: 'Invalid JSON'}, {status: 400});}
  const body = wireRequest.safeParse(json);
  if (!body.success) return Response.json({error: 'Invalid query request'}, {status: 400});
  const comparisons = new Map<string, z.output<typeof comparisonArgs>>();
  const resources = new Map<string, {kind: ResourceKind; id: string}>();
  for (const query of body.data[1]) {
    if (query.name === 'comparisons.page') {
      const selection = comparisonArgs.safeParse(query.args[0]);
      if (!selection.success) return Response.json({error: 'Invalid comparison arguments'}, {status: 400});
      comparisons.set(comparisonRequestKey(selection.data), selection.data);
      continue;
    }
    const parsedArgs = resourceArgs.safeParse(query.args[0]);
    if (!parsedArgs.success) return Response.json({error: 'Invalid query arguments'}, {status: 400});
    const {kind, ids} = resourceFamilies[query.name.split('.')[0] as keyof typeof resourceFamilies];
    for (const id of ids(parsedArgs.data)) resources.set(`${kind}:${id}`, {kind, id});
  }
  if (resources.size > 100 || comparisons.size > 8) return Response.json({error: 'Too many resources'}, {status: 400});
  const auth = await fetcher(new URL(authorizationURL), {method: 'POST',
    headers: {'Content-Type': 'application/json', Authorization: bearer},
    body: JSON.stringify({resources: [...resources.values()], ...(comparisons.size ? {comparisons: [...comparisons.values()]} : {})}), signal: AbortSignal.timeout(10000)}).catch(() => null);
  if (!auth) return Response.json({error: 'Authorization unavailable'}, {status: 503});
  if (!auth.ok) return Response.json({error: auth.status === 401 || auth.status === 403 ? 'Unauthorized' : 'Authorization unavailable'},
    {status: auth.status === 401 || auth.status === 403 ? auth.status : 503});
  const result = authorization.parse(await auth.json());
  const allowedComparisons = result.comparisons.map(r => r.request_key).filter(key => comparisons.has(key));
  const allowedTasks = result.allowed.filter(r => r.kind === 'task').map(r => r.id);
  const allowedTrials = result.allowed.filter(r => r.kind === 'trial').map(r => r.id);
  const allowedJobs = result.allowed.filter(r => r.kind === 'job').map(r => r.id);
  const allowedGroups = result.allowed.filter(r => r.kind === 'run_group').map(r => r.id);
  const allowedAnalyses = result.allowed.filter(r => r.kind === 'analysis').map(r => r.id);
  const evidenceAnalyses = result.allowed.filter(r => r.kind === 'analysis_evidence').map(r => r.id);
  const allowedBoards = result.allowed.filter(r => r.kind === 'analyze_board').map(r => r.id);
  const response = await handleQueryRequest({schema, userID: result.user_id,
    body: JSON.parse(text), query: new URL(request.url).searchParams,
    handler: (name, args) => mustGetQuery(queries, name).fn({args, ctx: {userId: result.user_id, allowedTasks, allowedTrials, allowedJobs, allowedGroups, allowedComparisons, allowedAnalyses, evidenceAnalyses, allowedBoards}})});
  return Response.json(response, {headers: {'Cache-Control': 'no-store'}});
}
