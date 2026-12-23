import assert from 'node:assert/strict';
import test from 'node:test';
import {createBuilder, createSchema, defineQueryWithType, relationships, string, table} from '@rocicorp/zero';
import {z} from 'zod';
import {zeroEnvironment} from '../src/config.ts';
import {createQueryRegistry, handleRequest, type QueryRegistry} from '../src/handler.ts';
import {PUBLICATION_NAME, SERVER_READS, ZERO_SERVER_DB_LOGIN, publicationDocument} from '../src/publication.ts';
import {CORE_KEYED_QUERIES, KEYED_QUERIES, coreQueries, coreQueryDefinitions, composeQueries, defineValidatedQuery, queries} from '../src/queries.ts';
import {composeSchema, coreRelationships, coreSchemaTables, coreTables, schema, type SyncContext} from '../src/schema.ts';
import {KEYS, SECRET, TOKEN, access, signedToken} from './access.ts';

const orgId = '00000000-0000-4000-8000-000000000010';
const probeArgs = z.strictObject({organizationId: z.uuid()});

/** Build a Zero transform request targeting one query name and argument object. */
function transformRequest(name: string, args: unknown, token = TOKEN): Request {
  return new Request('http://localhost/query', {
    method: 'POST',
    headers: {Authorization: `Bearer ${token}`},
    body: JSON.stringify(['transform', [{id: 'q1', name, args: [args]}]]),
  });
}

/** Every dotted `namespace.query` name a `defineQueries` tree holds, sorted. */
function treeNames(tree: object): string[] {
  return Object.entries(tree)
    .filter(/** Drop Zero's internal marker. */ ([key]) => key !== '~')
    .flatMap(/** Expand namespace entries to dotted names. */ ([ns, entries]) =>
      Object.keys(entries as Record<string, unknown>)
        .filter(/** Drop Zero's internal marker. */ key => key !== '~')
        .map(/** Join namespace and query name. */ key => `${ns}.${key}`),
    )
    .sort();
}

test('core schema tables, relationships and keyed queries have unique names and 1:1 parity', /** Assert core uniqueness and keyed-query parity without throwing at import time. */ () => {
  const tableNames = coreTables.map(/** Read one client table name. */ entry => entry.schema.name);
  assert.equal(new Set(tableNames).size, tableNames.length);
  const relNames = coreRelationships.map(/** Read one relationship source table name. */ entry => entry.name);
  assert.equal(new Set(relNames).size, relNames.length);

  assert.deepEqual(Object.keys(CORE_KEYED_QUERIES).sort(), treeNames(coreQueries));
  assert.deepEqual(Object.keys(KEYED_QUERIES).sort(), treeNames(queries));
  for (const [namespace, definitions] of Object.entries(coreQueryDefinitions)) {
    for (const [name, definition] of Object.entries(definitions)) {
      const key = `${namespace}.${name}`;
      assert.ok(definition.validator instanceof z.ZodType, key);
      assert.equal(KEYED_QUERIES[key], definition.validator, key);
    }
  }
});

/** What `schema-extensions.ts` and `queries-extensions.ts` declare in a public build, so a build that replaces those files replaces all of it. */
const EXTENSION_TABLES = ['billingOrganizationInvitations', 'computeChargeTotals', 'computeCharges', 'computeUsageAttemptViews',
  'computeUsageMarkupViews', 'computeUsageMonthAsks', 'computeUsageMonthViews', 'computeUsageViewAsks', 'computeUsageViewState',
  'organizationBilling', 'peopleDirectory', 'peopleDirectoryState', 'peopleInvitations'];
const EXTENSION_QUERIES = ['billingOrganizations.invitations', 'billingOrganizations.received',
  'charges.balance', 'charges.mine', 'charges.organization', 'charges.runs',
  'computeUsage.attempts', 'computeUsage.index', 'computeUsage.markups', 'computeUsage.month', 'computeUsage.pendingMonths', 'computeUsage.pendingViews',
  'people.accounts', 'people.invitations', 'people.state'];

test('core builds without the People, charges, compute usage and invitation tables and queries, and the public build adds them', /** Both halves are named, so a table or query left in core, or lost from the build, fails. */ () => {
  const core = composeSchema();
  const added = /** The names the build has and core does not. */ (all: object, own: object) => Object.keys(all).filter(name => !Object.hasOwn(own, name)).sort();
  assert.deepEqual(added(schema.tables, core.tables), EXTENSION_TABLES);
  assert.deepEqual(added(KEYED_QUERIES, CORE_KEYED_QUERIES), EXTENSION_QUERIES);
  assert.deepEqual(Object.keys(core.relationships.billingOrganizations), ['members']);
});

test('composes a private table, relationship, query, handler registry and publication without changing public defaults', /** Exercise end-to-end Zero composition including authorization, denial, revocation and publication output. */ async () => {
  const privateProbe = table('privateProbe').from('private_probe_rows').columns({
    probeId: string().from('probe_id'),
    organizationId: string().from('organization_id'),
    ownerKey: string().from('owner_key'),
    label: string(),
  }).primaryKey('probeId');
  const privateProbeRelations = relationships(privateProbe, /** Link each probe row to a core billing organization. */ ({one}) => ({
    organization: one({
      sourceField: ['organizationId'],
      destField: ['organizationId'],
      destSchema: coreSchemaTables.billingOrganizations,
    }),
  }));

  const composedSchema = composeSchema([privateProbe] as const, [privateProbeRelations] as const);
  assert.equal('privateProbe' in schema.tables, false);
  assert.equal('privateProbe' in composedSchema.tables, true);
  assert.equal('organization' in composedSchema.relationships.privateProbe, true);

  const composedZql = createBuilder(composedSchema);
  const buildExtra = /** Build validated private probe queries bound to a schema builder. */ (zql: typeof composedZql) => ({
    privateFeature: {
      probe: defineValidatedQuery(
        probeArgs,
        /** Select rows for the requested organization. */
        ({args}) => zql.privateProbe.where('organizationId', args.organizationId).related('organization'),
        /** Restrict the server query to keys held by the authenticated viewer. */
        (rows, ctx) => ctx.keys ? rows.where('ownerKey', 'IN', ctx.keys) : rows,
      ),
    },
  });
  const extraQueries = buildExtra(composedZql);
  const composed = composeQueries<typeof composedSchema, typeof extraQueries>(extraQueries);
  assert.equal(composed.keyedQueries['privateFeature.probe'], probeArgs);
  const probeCall = composed.queries.privateFeature.probe({organizationId: orgId});
  assert.deepEqual(probeCall.args, {organizationId: orgId});
  const registry = createQueryRegistry(composedSchema, buildExtra);

  assert.throws(
    /** Verify composeQueries rejects a runtime collision with a core query name. */ () =>
      composeQueries({apiKeys: {own: extraQueries.privateFeature.probe}} as never),
    /Duplicate Zero query name: apiKeys\.own/,
  );

  // Compile-time checks: non-core schemas, schema mismatches, unvalidated queries, core-name collisions, and unbranded registries fail tsc.
  const _typeChecks = /** Keep negative type assertions out of runtime execution while checked by tsc. */ () => {
    const standaloneSchema = createSchema({
      enableLegacyQueries: false,
      enableLegacyMutators: false,
      tables: [privateProbe] as const,
      relationships: [] as const,
    });
    const defineComposed = defineQueryWithType<typeof composedSchema, SyncContext>();
    const unvalidated = defineComposed(/** Query with no Zod validator. */ () => composedZql.privateProbe);
    // @ts-expect-error extension queries must specify how the viewer constrains the result
    defineValidatedQuery(probeArgs, () => composedZql.privateProbe);
    // @ts-expect-error createQueryRegistry requires a schema extending core Schema
    createQueryRegistry(standaloneSchema, () => ({}));
    // @ts-expect-error extension query built for composedSchema cannot register against core schema
    createQueryRegistry(schema, () => extraQueries);
    // @ts-expect-error extension query without a Zod validator cannot compose
    composeQueries<typeof composedSchema, {privateFeature: {unvalidated: typeof unvalidated}}>({privateFeature: {unvalidated}});
    // @ts-expect-error extension cannot reuse an existing core query name
    composeQueries<typeof composedSchema, {apiKeys: {own: typeof extraQueries.privateFeature.probe}}>({apiKeys: {own: extraQueries.privateFeature.probe}});
    // @ts-expect-error extension query call requires its typed argument object
    composed.queries.privateFeature.probe();
    // @ts-expect-error extension query call rejects an argument of the wrong type
    composed.queries.privateFeature.probe({organizationId: 123});
    // @ts-expect-error QueryRegistry cannot be assembled from independent maps
    const badRegistry: QueryRegistry = {schema: composedSchema, queries: composed.queries, keyedQueries: {}};
    return badRegistry;
  };
  void _typeChecks;

  // Public default handler refuses the private query.
  const publicRefusal = await handleRequest(transformRequest('privateFeature.probe', {organizationId: orgId}), access(KEYS));
  assert.equal(publicRefusal.status, 400);

  // Invalid args fail validation before permission lookup.
  const badArgs = await handleRequest(transformRequest('privateFeature.probe', {organizationId: 'not-a-uuid'}), access(KEYS), registry);
  assert.equal(badArgs.status, 400);

  // Authorized viewer receives AST constrained to their held keys.
  const ownerKeys = [...KEYS, 'audience:owner'];
  const allowed = await handleRequest(transformRequest('privateFeature.probe', {organizationId: orgId}), access(ownerKeys, 'admin'), registry);
  assert.equal(allowed.status, 200);
  const allowedBody = await allowed.json();
  assert.equal(allowedBody.queries[0].ast.table, 'private_probe_rows');
  const allowedWhere = JSON.stringify(allowedBody.queries[0].ast.where);
  assert.ok(allowedWhere.includes('audience:owner'));

  // Other user without owner key only receives AST constrained to their own non-owner keys; deactivated user gets 401.
  const other = await handleRequest(transformRequest('privateFeature.probe', {organizationId: orgId}, signedToken({sub: 'other-user'})),
    {secret: SECRET, held: /** Return non-owner keys for another account. */ async () => ({keys: ['audience:signed_in', 'user:other-user'], role: 'lab'})}, registry);
  assert.equal(other.status, 200);
  const otherWhere = JSON.stringify((await other.json()).queries[0].ast.where);
  assert.equal(otherWhere.includes('audience:owner'), false);

  // Revocation on a subsequent transform drops the owner key immediately.
  let currentKeys = [...ownerKeys];
  const revokingAccess = {secret: SECRET, held: /** Return mutable keys to simulate revocation. */ async () => ({keys: currentKeys, role: 'admin'})};
  const beforeRevoke = await handleRequest(transformRequest('privateFeature.probe', {organizationId: orgId}), revokingAccess, registry);
  assert.equal(beforeRevoke.status, 200);
  assert.ok(JSON.stringify((await beforeRevoke.json()).queries[0].ast.where).includes('audience:owner'));
  currentKeys = [];
  const afterRevoke = await handleRequest(transformRequest('privateFeature.probe', {organizationId: orgId}), revokingAccess, registry);
  assert.equal(afterRevoke.status, 401);

  // Publication generated last reflects the composed table, custom login, and extra server reads while defaults stay unchanged.
  const publicDoc = publicationDocument();
  assert.equal(publicDoc.publication, PUBLICATION_NAME);
  assert.equal(zeroEnvironment({}, '/tmp/op', 4870).ZERO_APP_PUBLICATIONS, publicDoc.publication);
  assert.equal(publicDoc.zero_server_db_login, ZERO_SERVER_DB_LOGIN);
  assert.deepEqual(publicDoc.server_reads, SERVER_READS);
  assert.equal(publicDoc.tables.some(/** Match private probe table. */ entry => entry.table === 'private_probe_rows'), false);

  const hostedDoc = publicationDocument(composedSchema.tables, {
    zeroServerDbLogin: 'ge-hosted-zero@hosted-project.iam',
    serverReads: [{table: 'private_grants', columns: ['user_id', 'grant_key']}],
  });
  assert.equal(hostedDoc.zero_server_db_login, 'ge-hosted-zero@hosted-project.iam');
  assert.deepEqual(hostedDoc.server_reads, [...SERVER_READS, {table: 'private_grants', columns: ['user_id', 'grant_key']}]);
  assert.deepEqual(publicationDocument(undefined, {serverReads: SERVER_READS}).server_reads, SERVER_READS);
  assert.deepEqual(
    hostedDoc.tables.find(/** Locate private probe table. */ entry => entry.table === 'private_probe_rows')?.columns,
    ['label', 'organization_id', 'owner_key', 'probe_id'],
  );
});

test('extension grants keep the server columns needed to authenticate viewers', /** Check overlapping grants. */ () => {
  const extra = {table: 'users', columns: ['email', 'grant_key']};
  const document = publicationDocument(undefined, {serverReads: [extra]});
  assert.deepEqual(document.server_reads, [{table: 'users', columns: ['user_id', 'permissions', 'role', 'email', 'grant_key']}]);
});
