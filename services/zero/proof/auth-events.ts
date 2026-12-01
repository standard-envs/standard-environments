import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {createServer} from 'node:http';
import {mkdir, open, readFile} from 'node:fs/promises';
import {join, resolve} from 'node:path';
import {homedir} from 'node:os';
import {once} from 'node:events';
import {randomUUID} from 'node:crypto';
import {createBuilder, createSchema, defineQueriesWithType, defineQueryWithType, mustGetQuery, string, table, Zero} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import postgres from 'postgres';
import {z} from 'zod';
import {LogContext} from '@rocicorp/logger';
import {PokeHandler} from '../node_modules/@rocicorp/zero/out/zero-client/src/client/zero-poke-handler.js';
import {MutationTracker} from '../node_modules/@rocicorp/zero/out/zero-client/src/client/mutation-tracker.js';
import type {Downstream} from '../node_modules/@rocicorp/zero/out/zero-protocol/src/down.js';
import type {PatchOperationInternal} from '../node_modules/@rocicorp/zero/out/replicache/src/patch-operation.js';
import {MUTATE_PATH, QUERY_PATH} from '../src/config.ts';
import {stopChildren} from '../src/processes.ts';
import {applyAuthEventsProofPatch, AUTH_EVENTS_PROOF_ZERO_VERSION} from './auth-events-patch.ts';
import {assertBeforeDeadline, assertExpiryCloseTiming, assertExpiryWithheldAfter, assertOpenBeforeDeadline, assertWindow, assertWithheldAfter, assertWithheldAfterBoth, decodeDownstream, windowCount} from './auth-events-checks.ts';
import {cleanup} from './auth-events-cleanup.ts';

const rows = table('rows').from('proof_rows').columns({id: string(), value: string()}).primaryKey('id');
const schema = createSchema({enableLegacyQueries: false, enableLegacyMutators: false, tables: [rows]});
const zql = createBuilder(schema);
type ProofContext = {allowed?: string[]};
const defineProofQuery = defineQueryWithType<typeof schema, ProofContext>();
const queries = defineQueriesWithType<typeof schema>()({proof: {rows: defineProofQuery(z.object({}), /** Filter to the rows permitted by the validated context. */ ({ctx}) =>
  zql.rows.where('id', 'IN', ctx?.allowed ?? ['one']))}});
type Call = {at: number; user: string; queries: number; status: number};
type ClientState = {rows: {id: string; value: string}[]; connection: string; updates: {at: number; rows: unknown[]}[]};
type Signals = Set<() => void> & {failure?: Error};

/** Wait for a measurement boundary without rereading application state. */
function deadline(ms: number): Promise<void> {
  return new Promise(/** Resolve when the measurement deadline expires. */ done => setTimeout(done, ms));
}

/** Await a client event that satisfies the assertion, bounded by one deadline. */
function changed(signals: Signals, predicate: () => boolean, message: string, ms = 10_000): Promise<void> {
  return new Promise(/** Register the event listener and its deadline. */ (done, fail) => {
    const timer = setTimeout(/** Remove the listener and reject at the deadline. */ () => {signals.delete(notify); fail(new Error(message));}, ms);
    /** Resolve from state notifications without repeatedly reading it. */
    function notify(): void {
      if (signals.failure) {
        signals.delete(notify);
        clearTimeout(timer);
        fail(signals.failure);
        return;
      }
      if (!predicate()) return;
      signals.delete(notify);
      clearTimeout(timer);
      done();
    }
    signals.add(notify);
    notify();
  });
}

// Scenario order and cleanup share one fixture owner in this standalone probe.
// Splitting resource contexts would separate the existing try/finally ownership.
/** Run real clients against the pinned cache and count actual authorization calls. */
async function main(): Promise<void> {
  const databaseURL = new URL(process.env.GE_ZERO_PROOF_DB ?? 'postgresql://ge:ge@127.0.0.1:5432/ge_test_zero_events');
  const eventDriven = process.env.GE_ZERO_EVENT_PROOF === '1';
  const count = windowCount(eventDriven, process.env.GE_ZERO_PROOF_FOCUS, process.env.GE_ZERO_PROOF_WINDOWS);
  const zeroPackage = JSON.parse(await readFile(new URL('../node_modules/@rocicorp/zero/package.json', import.meta.url), 'utf8')) as {version: string};
  assert.equal(zeroPackage.version, AUTH_EVENTS_PROOF_ZERO_VERSION);
  if (!eventDriven) assert.ok(!(await readFile(new URL('../node_modules/@rocicorp/zero/out/zero-cache/src/services/view-syncer/view-syncer.js', import.meta.url), 'utf8')).startsWith('//# ge-auth-events-proof:'), 'restore the original package with npm ci before recording a baseline');
  assert.ok(['127.0.0.1', 'localhost', '[::1]'].includes(databaseURL.hostname));
  assert.equal(databaseURL.pathname, '/ge_test_zero_events');
  const directory = resolve(process.env.GE_ZERO_PROOF_DIR ?? '.notes/evidence/zero-auth-events/baseline');
  const replicaDirectory = resolve(process.env.GE_ZERO_PROOF_REPLICA_DIR ?? join(homedir(), '.cache/ge-zero-events-proof', eventDriven ? 'candidate' : 'baseline'));
  await mkdir(directory, {recursive: true});
  await mkdir(replicaDirectory, {recursive: true});
  const sql = postgres(databaseURL.href, {onnotice: /** Ignore fixture database notices. */ () => {}});
  const clients: {close(): Promise<void>}[] = [];
  const calls: Call[] = [];
  const states: ClientState[] = [];
  const children: ReturnType<typeof spawn>[] = [];
  const rawSockets: WebSocket[] = [];
  const cacheLog = await open(join(directory, 'cache.log'), 'a');
  /** Read a monotonic timestamp for the isolated probe. */
  const now = (): number => performance.now();
  const started = now();
  const tokens = new Map(['a', 'b'].map(/** Create each fixed fixture token. */ user => [`fixed-${user}`, {user, expiresAt: Date.now() + 300_000}]));
  const invalidExpiries = new Map<string, number | undefined>();
  const signals: Signals = new Set<() => void>();
  let unavailable = false;
  let wrongIdentity = false;
  let sendBarrierArmed = false;
  let sendBarrierEntries = 0;
  const sendBarrierWaiters = new Set<() => void>();
  /** Validate fixed fixture credentials and transform only their allowed rows. */
  const server = createServer(async (request, response) => {
    try {
      if (request.url === '/send-barrier') {
        if (sendBarrierArmed) {
          sendBarrierEntries++;
          for (const signal of signals) signal();
          await new Promise<void>(/** Hold the send until the barrier is released. */ done => sendBarrierWaiters.add(done));
        }
        response.writeHead(204).end();
        return;
      }
      const chunks: Buffer[] = [];
      for await (const chunk of request) chunks.push(chunk);
      const body = JSON.parse(Buffer.concat(chunks).toString()) as ['transform', {id: string; name: string; args: [Record<string, never>]}[]];
      const bearer = (request.headers.authorization ?? '').replace('Bearer ', '');
      const token = tokens.get(bearer);
      const user = token?.user;
      const [access] = user ? await sql`SELECT active, allowed FROM proof_access WHERE user_id = ${user}` : [];
      const status = unavailable ? 503 : access?.active && Date.now() < token!.expiresAt ? 200 : 401;
      calls.push({at: now() - started, user: user ?? 'unknown', queries: body[1].length, status});
      if (status !== 200) {response.writeHead(status).end('{}'); return;}
      const result = await handleQueryRequest({schema, userID: wrongIdentity ? 'wrong-verified-user' : user!, body, query: new URL(request.url!, 'http://localhost').searchParams,
        /** Apply the fixture's current row authorization to the requested query. */
        handler: (name, args) => mustGetQuery(queries, name).fn({args, ctx: {allowed: access.allowed ? ['one'] : []}})});
      const authorizationExpiresAt = invalidExpiries.has(bearer) ? invalidExpiries.get(bearer) : token!.expiresAt;
      response.writeHead(200, {'content-type': 'application/json'}).end(JSON.stringify(eventDriven ? {...result, authorizationExpiresAt} : result));
    } catch (error) {
      console.error(error);
      response.writeHead(500).end('{}');
    }
  });
  let proofFailed = false;
  let proofError: unknown;
  try {
    const [{wal_level: walLevel}] = await sql`SHOW wal_level`;
    assert.equal(walLevel, 'logical');
    await sql`CREATE TABLE IF NOT EXISTS proof_rows (id text PRIMARY KEY, value text NOT NULL)`;
    await sql`CREATE TABLE IF NOT EXISTS proof_access (user_id text PRIMARY KEY, active boolean NOT NULL, allowed boolean NOT NULL)`;
    await sql`INSERT INTO proof_rows VALUES ('one', 'initial') ON CONFLICT (id) DO UPDATE SET value = excluded.value`;
    await sql`INSERT INTO proof_access VALUES ('a', true, true), ('b', true, true) ON CONFLICT (user_id) DO UPDATE SET active = true, allowed = true`;
    if (!(await sql`SELECT 1 FROM pg_publication WHERE pubname = 'ge_zero_proof'`).length) {
      await sql`CREATE PUBLICATION ge_zero_proof FOR TABLE proof_rows`;
    }
    const root = resolve(import.meta.dirname, '..');
    if (eventDriven) {
      await applyAuthEventsProofPatch(root);
      await sql`CREATE TABLE IF NOT EXISTS proof_revision (id integer PRIMARY KEY, revision bigint NOT NULL)`;
      await sql`INSERT INTO proof_revision VALUES (1, 0) ON CONFLICT (id) DO NOTHING`;
      await sql.unsafe(`CREATE OR REPLACE FUNCTION proof_access_revision() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN UPDATE proof_revision SET revision = revision + 1 WHERE id = 1; RETURN NULL; END $$`);
      await sql`DROP TRIGGER IF EXISTS proof_access_changed ON proof_access`;
      await sql`CREATE TRIGGER proof_access_changed AFTER INSERT OR UPDATE OR DELETE ON proof_access FOR EACH STATEMENT EXECUTE FUNCTION proof_access_revision()`;
      await sql`ALTER PUBLICATION ge_zero_proof SET TABLE proof_rows, proof_revision`;
    }
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const queryPort = address.port;
    const port = Number(process.env.GE_ZERO_PROOF_PORT ?? 4980);
    // Both five-second intervals below are this fixture's own: the baseline counts the requests they make, the
    // patched run shows none, and the launcher (`zeroEnvironment`) sets neither.
    /** Start the same pinned process for initial attachment and reconnect catch-up. */
    function startCache(): void {
      children.push(spawn(process.execPath, [join(root, 'node_modules/@rocicorp/zero/out/zero/src/cli.js')], {
      env: {...process.env, ZERO_APP_ID: eventDriven ? 'ge_zero_events_candidate' : 'ge_zero_events_proof', ZERO_APP_PUBLICATIONS: 'ge_zero_proof', ZERO_UPSTREAM_DB: databaseURL.href,
        ZERO_CVR_DB: databaseURL.href, ZERO_CHANGE_DB: databaseURL.href, ZERO_REPLICA_FILE: join(replicaDirectory, 'replica.db'),
        ZERO_STORAGE_DB_TMP_DIR: replicaDirectory, SQLITE_TMPDIR: replicaDirectory, TMPDIR: replicaDirectory,
        ZERO_PORT: String(port), ZERO_CHANGE_STREAMER_PORT: String(port + 1), ZERO_NUM_SYNC_WORKERS: '1',
        ZERO_ENABLE_TELEMETRY: 'false', ZERO_ENABLE_CRUD_MUTATIONS: 'false', ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: '5',
        ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS: '5', ZERO_QUERY_URL: `http://127.0.0.1:${queryPort}${QUERY_PATH}`,
        ZERO_MUTATE_URL: `http://127.0.0.1:${queryPort}${MUTATE_PATH}`,
        GE_ZERO_PROOF_SEND_BARRIER: eventDriven ? `http://127.0.0.1:${queryPort}/send-barrier` : '', ZERO_ADMIN_PASSWORD: 'isolated-proof-only', ZERO_LOG_LEVEL: 'error'},
      stdio: ['ignore', cacheLog.fd, cacheLog.fd],
      }));
    }
    startCache();
    /** Attach a fixed-token client; neither client ever updates or refreshes auth. */
    async function attach(user: string, token: string): Promise<ClientState> {
      const client = new Zero<typeof schema, undefined, ProofContext>({schema, userID: user, auth: token, cacheURL: `http://127.0.0.1:${port}`,
        kvStore: 'mem', storageKey: `proof-${token}-${Date.now()}`, context: {}});
      clients.push(client);
      const state: ClientState = {rows: [], connection: 'initializing', updates: []};
      states.push(state);
      client.connection.state.subscribe(/** Record connection changes and wake assertions. */ connection => {state.connection = connection.name; for (const signal of signals) signal();});
      client.materialize(queries.proof.rows({})).addListener(/** Record each materialized row update and wake assertions. */ found => {
        state.rows = JSON.parse(JSON.stringify(found));
        state.updates.push({at: now() - started, rows: state.rows});
        for (const signal of signals) signal();
      });
      await changed(signals, /** Check whether the client has its first row. */ () => !!state.rows.length, `client ${user} did not receive its first row`, 40_000);
      return state;
    }
    for (const user of ['a', 'b']) {
      await attach(user, `fixed-${user}`);
    }
    const windows = [];
    for (let repetition = 0; repetition < count; repetition++) {
      const first = calls.length;
      const began = now();
      await deadline(16_000);
      const measured = calls.slice(first);
      assert.deepEqual(states.map(/** Read each client’s current rows. */ state => state.rows), [[{id: 'one', value: 'initial'}], [{id: 'one', value: 'initial'}]]);
      const result = {repetition, durationMs: now() - began, authorizeCalls: measured.length,
        validations: measured.filter(/** Select validation calls. */ call => !call.queries).length, transforms: measured.filter(/** Select transform calls. */ call => call.queries).length, calls: measured};
      windows.push(result);
      assertWindow(measured, eventDriven);
      console.log(JSON.stringify({kind: eventDriven ? 'candidate-window' : 'baseline-window', ...result}));
    }
    if (eventDriven) {
      const [a, b] = states;
      const unchangedCalls = calls.length;
      await sql`UPDATE proof_rows SET value = 'ordinary' WHERE id = 'one'`;
      await changed(signals, /** Check that both clients received the ordinary write. */ () => a.rows[0]?.value === 'ordinary' && b.rows[0]?.value === 'ordinary', 'ordinary WAL update missing');
      assert.equal(calls.length, unchangedCalls, 'ordinary data writes must not reauthorize');
      await sql.begin(/** Commit grant removal with a forbidden row update. */ async transaction => {
        await transaction`UPDATE proof_access SET allowed = false WHERE user_id = 'b'`;
        await transaction`UPDATE proof_rows SET value = 'grant-forbidden' WHERE id = 'one'`;
      });
      await changed(signals, /** Check the revoked rows and allowed client’s write. */ () => !b.rows.length && a.rows[0]?.value === 'grant-forbidden', 'committed grant removal not enforced');
      assert.ok(!b.updates.some(/** Find a forbidden grant-removal update. */ update => JSON.stringify(update.rows).includes('grant-forbidden')));
      const callsAfterRevocation = calls.length;
      await sql`UPDATE proof_rows SET value = 'grant-later-forbidden' WHERE id = 'one'`;
      await changed(signals, /** Check that the allowed client received the later write. */ () => a.rows[0]?.value === 'grant-later-forbidden', 'later WAL write did not reach the allowed viewer');
      assert.deepEqual(b.rows, []);
      assert.ok(!b.updates.some(/** Find a forbidden later grant update. */ update => JSON.stringify(update.rows).includes('grant-later-forbidden')));
      assert.equal(calls.length, callsAfterRevocation, 'later ordinary data should retain the denied filter');
      console.log(JSON.stringify({kind: 'grant-revoked', a: a.rows, b: b.rows}));
      await sql`UPDATE proof_access SET allowed = true WHERE user_id = 'b'`;
      await changed(signals, /** Check that the restored grant delivered the row. */ () => b.rows[0]?.value === 'grant-later-forbidden', 'grant restoration not delivered');
      await sql.begin(/** Commit identity disablement with a forbidden row update. */ async transaction => {
        await transaction`UPDATE proof_access SET active = false WHERE user_id = 'b'`;
        await transaction`UPDATE proof_rows SET value = 'disabled-forbidden' WHERE id = 'one'`;
      });
      await changed(signals, /** Check that the disabled client disconnected and the peer received the write. */ () => b.connection === 'needs-auth' && a.rows[0]?.value === 'disabled-forbidden', 'disabled identity remained connected');
      assert.ok(!b.updates.some(/** Find a forbidden disabled-user update. */ update => JSON.stringify(update.rows).includes('disabled-forbidden')));
      await sql`UPDATE proof_rows SET value = 'disabled-later-forbidden' WHERE id = 'one'`;
      await changed(signals, /** Check that the allowed peer received the later write. */ () => a.rows[0]?.value === 'disabled-later-forbidden', 'later WAL write missing after user disable');
      assert.ok(!b.updates.some(/** Find a forbidden later disabled-user update. */ update => JSON.stringify(update.rows).includes('disabled-later-forbidden')));
      console.log(JSON.stringify({kind: 'user-disabled', state: b.connection, cached: b.rows}));
      unavailable = true;
      const cached = structuredClone(a.rows);
      await sql.begin(/** Commit grant removal while the authorization endpoint is down. */ async transaction => {
        await transaction`UPDATE proof_access SET allowed = false WHERE user_id = 'a'`;
        await transaction`UPDATE proof_rows SET value = 'outage-forbidden' WHERE id = 'one'`;
      });
      await deadline(1500);
      assert.deepEqual(a.rows, cached, 'transient outage must preserve cached data');
      unavailable = false;
      await changed(signals, /** Check that outage recovery removed the denied rows. */ () => !a.rows.length, 'authorization failure retry did not remove denied rows');
      assert.ok(!a.updates.some(/** Find a forbidden outage update. */ update => JSON.stringify(update.rows).includes('outage-forbidden')));
      console.log(JSON.stringify({kind: 'outage-recovered', failedCalls: calls.filter(/** Count authorization endpoint failures. */ call => call.status === 503).length, rows: a.rows}));
      wrongIdentity = true;
      await sql`UPDATE proof_access SET allowed = true WHERE user_id = 'a'`;
      await changed(signals, /** Check that the principal mismatch requires authentication. */ () => a.connection === 'needs-auth', 'verified principal mismatch was accepted');
      wrongIdentity = false;
      await Promise.all(clients.map(/** Close each materialized client. */ client => client.close()));
      await sql.begin(/** Restore fixture access and set the raw clients' initial row. */ async transaction => {
        await transaction`UPDATE proof_access SET active = true, allowed = true`;
        await transaction`UPDATE proof_rows SET value = 'raw-ready' WHERE id = 'one'`;
      });
      const group = randomUUID();
      /** Open a raw socket for the given user and group without an auth refresh. */
      function rawClient(token: string, expiresAt: number, user = 'a', clientGroup = group): {messages: {at: number; body: Downstream}[]; decoded: PatchOperationInternal[][]; wireChunks: Uint8Array[]; wireTexts: string[]; closed: boolean; closedAt: number | null} {
        tokens.set(token, {user, expiresAt});
        const clientID = randomUUID();
        const url = new URL(`ws://127.0.0.1:${port}/sync/v53/connect`);
        for (const [key, value] of Object.entries({clientID, clientGroupID: clientGroup, userID: user, baseCookie: '',
          ts: String(Math.floor(performance.now())), lmid: '0', wsid: randomUUID(), profileID: 'independent-raw-proof'})) url.searchParams.set(key, value);
        const protocol = encodeURIComponent(Buffer.from(JSON.stringify({authToken: token, initConnectionMessage: ['initConnection', {
          desiredQueriesPatch: [{op: 'put', hash: 'raw-shared-query', name: 'proof.rows', args: [{}]}],
          clientSchema: {tables: {proof_rows: {columns: {id: {type: 'string'}, value: {type: 'string'}}, primaryKey: ['id']}}},
        }]})).toString('base64'));
        const socket = new WebSocket(url, protocol);
        socket.binaryType = 'arraybuffer';
        rawSockets.push(socket);
        const state = {messages: [] as {at: number; body: Downstream}[], decoded: [] as PatchOperationInternal[][],
          wireChunks: [] as Uint8Array[], wireTexts: [] as string[], closed: false, closedAt: null as number | null};
        /** Reject the active proof wait so its finally block still closes every process. */
        function failed(error: unknown): void {
          signals.failure = error instanceof Error ? error : new Error(String(error));
          for (const signal of signals) signal();
        }
        const pokeHandler = new PokeHandler(/** Record decoded row patches or reject the proof wait. */ async poke => {
          if ('error' in poke.pullResponse) {failed(poke.pullResponse.error); return;}
          const patches = poke.pullResponse.patch.filter(/** Select decoded row patches. */ patch => 'key' in patch && patch.key.startsWith('e/rows/'));
          state.decoded.push(patches);
          for (const signal of signals) signal();
        }, failed, clientID, schema, new LogContext('error'),
        new MutationTracker(new LogContext('error'), /** Ignore mutation-tracker notifications. */ () => {}, failed));
        socket.addEventListener('message', /** Record wire data and dispatch validated protocol messages. */ event => {
          try {
            if (event.data instanceof ArrayBuffer) {
              const bytes = new Uint8Array(event.data);
              assert.equal(bytes[0], 0);
              state.wireChunks.push(bytes.subarray(1));
              pokeHandler.handlePokeChunk(bytes.subarray(1));
              return;
            }
            assert.equal(typeof event.data, 'string');
            state.wireTexts.push(event.data);
            const message = decodeDownstream(event.data);
            state.messages.push({at: Date.now(), body: message});
            if (message[0] === 'pokeStart') pokeHandler.handlePokeStart(message[1]);
            if (message[0] === 'pokePart') pokeHandler.handlePokePart(message[1]);
            if (message[0] === 'pokeEnd') pokeHandler.handlePokeEnd(message[1]);
            for (const signal of signals) signal();
          } catch (error) {failed(error);}
        });
        socket.addEventListener('close', /** Record disconnect and wake pending assertions. */ () => {state.closedAt = Date.now(); pokeHandler.handleDisconnect(); state.closed = true; for (const signal of signals) signal();});
        socket.addEventListener('error', /** Fail pending assertions on socket error. */ () => failed(new Error('Raw proof WebSocket failed')));
        return state;
      }
      /** Include raw bytes because disconnect can discard already-delivered PokeHandler buffers. */
      function received(state: ReturnType<typeof rawClient>, value: string): boolean {
        return Buffer.concat(state.wireChunks).includes(Buffer.from(JSON.stringify(value))) ||
          state.wireTexts.some(/** Find the value in a text frame. */ text => text.includes(JSON.stringify(value))) ||
          state.decoded.some(/** Search decoded patch groups for the value. */ patches => patches.some(/** Match a decoded row with the requested value. */ row => row.op === 'put' && row.value !== null &&
            typeof row.value === 'object' && 'value' in row.value && row.value.value === value));
      }
      for (const [label, invalid] of [['missing', undefined], ['unsafe', Number.MAX_SAFE_INTEGER + 1], ['past', Date.now() - 1000]] as const) {
        const token = `invalid-expiry-${label}`;
        invalidExpiries.set(token, invalid);
        const before = calls.length;
        const rejected = rawClient(token, Date.now() + 30_000, 'a', randomUUID());
        await changed(signals, /** Check whether the invalid-expiry socket closed. */ () => rejected.closed, `${label} expiry connection stayed open`);
        assert.ok(calls.slice(before).some(/** Find a successful validation for the fixture user. */ call => call.user === 'a' && call.status === 200), `${label} did not reach server validation`);
        assert.ok(rejected.messages.some(/** Find the deadline guard rejection. */ message => JSON.stringify(message.body).includes('A verified future authorization deadline is required.')),
          `${label} expiry was not rejected by the deadline guard`);
        assert.equal(received(rejected, 'raw-ready'), false, `${label} expiry received a row`);
        console.log(JSON.stringify({kind: 'invalid-expiry-rejected', label, closed: rejected.closed}));
      }
      // Warm loopback setup must finish before this fixed token expires.
      // The barrier assertion rejects late setup rather than weakening expiry.
      const shortExpiresAt = Date.now() + 6000;
      const short = rawClient('raw-short', shortExpiresAt);
      await changed(signals, /** Check that the short-lived socket received the initial row. */ () => received(short, 'raw-ready'), 'first same-group socket did not receive its row');
      const longExpiresAt = Date.now() + 120_000;
      const long = rawClient('raw-long', longExpiresAt);
      await changed(signals, /** Check that the long-lived socket received the initial row. */ () => received(long, 'raw-ready'), 'second same-group socket did not receive its row');
      sendBarrierArmed = true;
      const callsBeforeBusyExpiry = calls.length;
      await sql`UPDATE proof_rows SET value = 'group-busy-first' WHERE id = 'one'`;
      await changed(signals, /** Check that both sends entered the barrier. */ () => sendBarrierEntries === 2, 'both real send paths did not reach the locked barrier');
      assert.ok(Date.now() < shortExpiresAt, 'send barrier must hold the operation before expiry');
      await sql`UPDATE proof_rows SET value = 'group-busy-queued' WHERE id = 'one'`;
      await deadline(shortExpiresAt - Date.now() + 100);
      assert.equal(short.closed, false, 'busy lock must prevent deadline maintenance before releasing the send');
      assert.equal(long.closed, false);
      sendBarrierArmed = false;
      for (const release of sendBarrierWaiters) release();
      sendBarrierWaiters.clear();
      await assertWithheldAfterBoth(
        changed(signals, /** Check that the valid peer decoded the queued write. */ () => long.decoded.some(/** Search decoded patch groups for the queued write. */ patches => patches.some(/** Match the queued row update. */ row => row.op === 'put' && row.value !== null &&
          typeof row.value === 'object' && 'value' in row.value && row.value.value === 'group-busy-queued')),
          'valid peer did not decode the queued WAL update after lock release'),
        changed(signals, /** Check that the expired socket closed. */ () => short.closed, 'expired background socket stayed open'),
        /** Check both values on the expired socket. */ () => received(short, 'group-busy-first') || received(short, 'group-busy-queued'),
        'expired socket received a held or queued write');
      const validWire = Buffer.concat(long.wireChunks);
      assert.ok(validWire.includes(Buffer.from('"group-busy-first"')), 'positive control missed the held value on the valid wire');
      assert.ok(validWire.includes(Buffer.from('"group-busy-queued"')), 'positive control missed the queued value on the valid wire');
      assert.equal(received(long, 'group-busy-first'), true, 'valid peer missed the held row after lock release');
      assert.equal(received(short, 'group-busy-first'), false, 'expired socket received the held row: outgoing send fence missing');
      assert.equal(received(short, 'group-busy-queued'), false, 'expired socket received the queued row');
      assert.equal(calls.length, callsBeforeBusyExpiry, 'busy expiry must not read authorization again');
      console.log(JSON.stringify({kind: 'busy-lock-expiry', barrierEntries: sendBarrierEntries,
        expiredReceivedHeldRow: received(short, 'group-busy-first'), expiredReceivedQueuedRow: received(short, 'group-busy-queued'),
        validReceivedHeldRow: received(long, 'group-busy-first'), validReceivedQueuedRow: received(long, 'group-busy-queued')}));
      assert.ok(short.messages.some(/** Find an error frame. */ message => message.body[0] === 'error'));
      assert.notEqual(short.closedAt, null, 'expired socket must record its close event');
      const shortExpiryLateMs = assertExpiryCloseTiming(shortExpiresAt, short.closedAt!);
      assert.equal(long.closed, false, 'a valid peer must survive another socket expiry');
      const callsAfterShortExpiry = calls.length;
      await sql`UPDATE proof_rows SET value = 'group-after-short-expiry' WHERE id = 'one'`;
      await changed(signals, /** Check that the valid peer received the post-expiry write. */ () => received(long, 'group-after-short-expiry'), 'replacement background socket stopped receiving data');
      assert.equal(received(short, 'group-after-short-expiry'), false);
      assert.equal(calls.length, callsAfterShortExpiry, 'valid background replacement must not restart polling');
      const control = rawClient('raw-control', Date.now() + 30_000, 'b', randomUUID());
      await changed(signals, /** Check that the allowed control received its initial row. */ () => received(control, 'group-after-short-expiry'), 'allowed control did not receive its initial row');
      await sql.begin(/** Revoke the shared group's grant with a forbidden write. */ async transaction => {
        await transaction`UPDATE proof_access SET allowed = false WHERE user_id = 'a'`;
        await transaction`UPDATE proof_rows SET value = 'group-grant-forbidden' WHERE id = 'one'`;
      });
      await changed(signals, /** Check that the revoked row was deleted. */ () => long.decoded.some(/** Search decoded patch groups for a deletion. */ patches => patches.some(/** Match a row deletion. */ row => row.op === 'del')), 'shared-group denied row was not removed');
      await sql`UPDATE proof_rows SET value = 'group-denied-later' WHERE id = 'one'`;
      await assertWithheldAfter(
        changed(signals, /** Check that the control received the post-revocation write. */ () => received(control, 'group-denied-later'), 'allowed control missed the later WAL write'),
        /** Check whether the revoked socket received the write. */ () => received(long, 'group-denied-later'), 'revoked socket received the later write');
      assert.equal(received(long, 'group-grant-forbidden'), false);
      assertOpenBeforeDeadline(long.closed, longExpiresAt, Date.now());
      await sql`UPDATE proof_access SET active = false WHERE user_id = 'a'`;
      await changed(signals, /** Check that the disabled socket closed. */ () => long.closed, 'disabled shared-group principal stayed connected');
      assertBeforeDeadline(longExpiresAt, Date.now());
      await sql`UPDATE proof_rows SET value = 'group-disabled-later' WHERE id = 'one'`;
      await assertWithheldAfter(
        changed(signals, /** Check that the control received the post-disable write. */ () => received(control, 'group-disabled-later'), 'allowed control missed the post-disable write'),
        /** Check whether the disabled socket received the write. */ () => received(long, 'group-disabled-later'), 'disabled socket received the later write');
      console.log(JSON.stringify({kind: 'same-group-enforced', shortClosed: short.closed, longClosed: long.closed,
        shortExpiryLateMs,
        expiredSocketReceivedLaterData: received(short, 'group-after-short-expiry'),
        revokedSocketReceivedLaterData: received(long, 'group-denied-later')}));
      if (process.env.GE_ZERO_PROOF_FOCUS === 'groups') {
        console.log(JSON.stringify({kind: 'group-proof-complete', node: process.version, zero: zeroPackage.version, calls}));
        return;
      }
      await sql`UPDATE proof_access SET active = true, allowed = true`;
      const expiresAt = Date.now() + 45_000;
      for (const user of ['a', 'b']) tokens.set(`expiry-${user}`, {user, expiresAt});
      const expiryA = await attach('a', 'expiry-a');
      const expiryB = await attach('b', 'expiry-b');
      await stopChildren(children);
      await sql.begin(/** Change the grant and row while the cache is stopped. */ async transaction => {
        await transaction`UPDATE proof_access SET allowed = false WHERE user_id = 'b'`;
        await transaction`UPDATE proof_rows SET value = 'reconnect-forbidden' WHERE id = 'one'`;
      });
      startCache();
      await changed(signals, /** Check that reconnect restored the current grants. */ () => !expiryB.rows.length && expiryA.rows[0]?.value === 'reconnect-forbidden', 'reconnect did not resync current grants', 35_000);
      assert.ok(!expiryB.updates.some(/** Find a forbidden reconnect update. */ update => JSON.stringify(update.rows).includes('reconnect-forbidden')));
      console.log(JSON.stringify({kind: 'reconnect-resynced', a: expiryA.rows, b: expiryB.rows}));
      const expiryControl = rawClient('expiry-control', Date.now() + 120_000, 'a', randomUUID());
      await changed(signals, /** Check that the expiry control received its initial row. */ () => received(expiryControl, 'reconnect-forbidden'), 'expiry control did not receive its initial row');
      const callsBeforeExpiry = calls.length;
      unavailable = true;
      await changed(signals, /** Check that both expired clients require authentication. */ () => expiryA.connection === 'needs-auth' && expiryB.connection === 'needs-auth', 'quiet token expiry required client cooperation', 50_000);
      const expiredAt = Date.now();
      assert.ok(expiredAt >= expiresAt);
      assert.ok(expiredAt - expiresAt < 1000, `expiry arrived ${expiredAt - expiresAt}ms late`);
      assert.equal(calls.length, callsBeforeExpiry, 'verified expiry must need no further endpoint reads');
      await sql`UPDATE proof_rows SET value = 'expired-forbidden' WHERE id = 'one'`;
      await assertExpiryWithheldAfter(
        changed(signals, /** Check that the control received the post-expiry write. */ () => received(expiryControl, 'expired-forbidden'), 'expiry control missed the later WAL write'),
        [expiryA, expiryB].map(/** Create a retained-update check for each expired client. */ state => /** Check retained updates for the forbidden write. */ () => state.updates.some(/** Find a forbidden post-expiry update. */ update => JSON.stringify(update.rows).includes('expired-forbidden'))));
      console.log(JSON.stringify({kind: 'quiet-expiry', lateMs: expiredAt - expiresAt, a: expiryA.connection, b: expiryB.connection}));
    }
    console.log(JSON.stringify({kind: eventDriven ? 'candidate-complete' : 'baseline-complete', node: process.version, zero: zeroPackage.version, database: databaseURL.pathname,
      clients: states, windows, calls}));
  } catch (error) {
    proofFailed = true;
    proofError = error;
    throw error;
  } finally {
    try {await cleanup([
      ...Array.from(sendBarrierWaiters, /** Wrap each barrier release for cleanup. */ release => /** Release the held send. */ () => release()),
      ...rawSockets.map(/** Wrap each raw socket close for cleanup. */ socket => /** Close the raw socket. */ () => socket.close()),
      ...clients.map(/** Wrap each client close for cleanup. */ client => /** Close the client. */ () => client.close()),
      /** Stop all owned cache children. */ () => stopChildren(children),
      /** Close active fixture server connections. */ () => server.closeAllConnections(),
      /** Wait for the fixture server to close. */ () => new Promise<void>(/** Resolve when the fixture server closes. */ done => server.close(/** Complete the server-close wait. */ () => done())),
      /** Close the fixture database connections. */ () => sql.end({timeout: 5}),
      /** Close the cache log. */ () => cacheLog.close(),
    ]);} catch (error) {
      if (proofFailed) throw new AggregateError([proofError, error], 'Proof and cleanup failed');
      throw error;
    }
  }
}

main().catch(/** Report a failed proof to the calling process. */ error => {console.error(error); process.exitCode = 1;});
