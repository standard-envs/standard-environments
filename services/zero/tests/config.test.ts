import assert from 'node:assert/strict';
import test from 'node:test';
// Tied to pinned @rocicorp/zero 1.12.0 layout; package exports omit internal options helpers.
import {parseOptions} from '../node_modules/@rocicorp/zero/out/shared/src/options.js';
import {ZERO_ENV_VAR_PREFIX, zeroOptions} from '../node_modules/@rocicorp/zero/out/zero-cache/src/config/zero-config.js';
import {epochEnvironment, queryServerPort, replicaDirectory, swapEnvironment, zeroEnvironment} from '../src/config.ts';

test('query listener avoids the real cache and change-streamer port collision', () => {
  assert.equal(queryServerPort({}), 4870);
  assert.throws(() => queryServerPort({GE_ZERO_QUERY_PORT: '4849'}), /distinct/);
  assert.throws(() => queryServerPort({GE_ZERO_QUERY_PORT: '4848'}), /distinct/);
  assert.equal(queryServerPort({GE_ZERO_QUERY_PORT: '4890'}), 4890);
  assert.throws(() => queryServerPort({ZERO_PORT: '4870'}), /distinct/);
});

/** A changed permission list reaches an open view by event, so the launcher shortens neither of zero-cache's auth intervals. */
test('the launcher sets neither auth interval', () => {
  const environment = zeroEnvironment({ZERO_UPSTREAM_DB: 'postgresql://localhost/ge_test'}, '/data/operators', 4870);
  assert.deepEqual(Object.keys(environment).filter(name => name.startsWith('ZERO_AUTH_')), []);
});

/** An interval left in the operator's environment would bring the timer back, so neither name passes through; the secret does. */
test('the launcher drops an auth interval the operator environment carries', () => {
  const environment = zeroEnvironment({ZERO_AUTH_SECRET: 'kept', ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: '5',
    ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS: '5'}, '/data/operators', 4870);
  assert.deepEqual(Object.keys(environment).filter(name => name.startsWith('ZERO_AUTH_')), ['ZERO_AUTH_SECRET']);
});

test('operator storage requires a configured writable replica directory', () => {
  assert.throws(() => replicaDirectory({}), /ZERO_REPLICA_FILE/);
  assert.equal(replicaDirectory({ZERO_REPLICA_FILE: '/data/replica.db'}), '/data');
});

test('zeroEnvironment sets fast single-container swap defaults parsed by Zero', /** Verify env names and parsed defaults against Zero options. */ () => {
  const env = zeroEnvironment({ZERO_UPSTREAM_DB: 'postgresql://localhost/ge_test'}, '/data/operators', 4912);
  assert.equal(env.ZERO_REPLICATION_LAG_REPORT_INTERVAL_MS, undefined);
  const parsed = parseOptions(zeroOptions, {envNamePrefix: ZERO_ENV_VAR_PREFIX, emitDeprecationWarnings: false, env, argv: []});
  assert.equal(parsed.upstream.pgResumeOrphanedSlotGracePeriodMs, 0);
  assert.equal(parsed.replicationLag.initialReadinessThresholdMs, 5000);
  assert.equal(parsed.replicationLag.reportIntervalMs, 10_000);
  assert.equal(parsed.changeStreamer.startupDelayMs, 600_000);
});

test("Zero's replication epoch is the generation of the publication state the launcher read", /** Verify the env name and value against Zero options. */ () => {
  const env = {...zeroEnvironment({ZERO_UPSTREAM_DB: 'postgresql://localhost/ge_test', ZERO_UPSTREAM_PG_REPLICATION_EPOCH: '3'},
    '/data/operators', 4912), ...epochEnvironment(`${'ab'.repeat(32)}:41`)};
  const parsed = parseOptions(zeroOptions, {envNamePrefix: ZERO_ENV_VAR_PREFIX, emitDeprecationWarnings: false, env, argv: []});
  assert.equal(parsed.upstream.pgReplicationEpoch, 41);
});

test('operator swap timing values override zeroEnvironment defaults', /** Verify each swap env var yields to an operator setting. */ () => {
  const env = swapEnvironment({
    ZERO_UPSTREAM_PG_RESUME_ORPHANED_SLOT_GRACE_PERIOD_MS: '2500',
    ZERO_REPLICATION_LAG_INITIAL_READINESS_THRESHOLD_MS: '1000',
    ZERO_CHANGE_STREAMER_STARTUP_DELAY_MS: '20000',
  });
  const parsedHelper = parseOptions(zeroOptions, {
    envNamePrefix: ZERO_ENV_VAR_PREFIX,
    emitDeprecationWarnings: false,
    env: {...env, ZERO_UPSTREAM_DB: 'postgresql://localhost/ge_test'},
    argv: [],
  });
  assert.equal(parsedHelper.upstream.pgResumeOrphanedSlotGracePeriodMs, 2500);
  assert.equal(parsedHelper.replicationLag.initialReadinessThresholdMs, 1000);
  assert.equal(parsedHelper.changeStreamer.startupDelayMs, 20_000);
  const full = zeroEnvironment({
    ZERO_UPSTREAM_DB: 'postgresql://localhost/ge_test',
    ZERO_UPSTREAM_PG_RESUME_ORPHANED_SLOT_GRACE_PERIOD_MS: '2500',
    ZERO_REPLICATION_LAG_INITIAL_READINESS_THRESHOLD_MS: '1000',
    ZERO_CHANGE_STREAMER_STARTUP_DELAY_MS: '20000',
  }, '/data/operators', 4912);
  const parsed = parseOptions(zeroOptions, {envNamePrefix: ZERO_ENV_VAR_PREFIX, emitDeprecationWarnings: false, env: full, argv: []});
  assert.equal(parsed.upstream.pgResumeOrphanedSlotGracePeriodMs, 2500);
  assert.equal(parsed.replicationLag.initialReadinessThresholdMs, 1000);
  assert.equal(parsed.changeStreamer.startupDelayMs, 20_000);
});

test('empty swap timing overrides fall back to Zero defaults', /** Verify blank operator values pass through to Zero defaults. */ () => {
  const empty = zeroEnvironment({
    ZERO_UPSTREAM_DB: 'postgresql://localhost/ge_test',
    ZERO_UPSTREAM_PG_RESUME_ORPHANED_SLOT_GRACE_PERIOD_MS: '',
    ZERO_REPLICATION_LAG_INITIAL_READINESS_THRESHOLD_MS: '',
    ZERO_CHANGE_STREAMER_STARTUP_DELAY_MS: '',
  }, '/data/operators', 4912);
  const parsed = parseOptions(zeroOptions, {envNamePrefix: ZERO_ENV_VAR_PREFIX, emitDeprecationWarnings: false, env: empty, argv: []});
  assert.equal(parsed.upstream.pgResumeOrphanedSlotGracePeriodMs, 20_000);
  assert.equal(parsed.replicationLag.initialReadinessThresholdMs, 1000);
  assert.equal(parsed.changeStreamer.startupDelayMs, 15_000);
});

/** Parse one `zero.env` sync worker count through the launcher's environment into Zero's options. */
function syncWorkers(value?: string): number | undefined {
  const env = zeroEnvironment({ZERO_UPSTREAM_DB: 'postgresql://localhost/ge_test',
    ...(value === undefined ? {} : {ZERO_NUM_SYNC_WORKERS: value})}, '/data/operators', 4912);
  return parseOptions(zeroOptions, {envNamePrefix: ZERO_ENV_VAR_PREFIX, emitDeprecationWarnings: false, env, argv: []}).numSyncWorkers;
}

test('the launcher runs one sync worker when the operator sets no count', /** Pin today's single worker as the default. */ () => {
  assert.equal(syncWorkers(), 1);
});

test('the operator sync worker count reaches zero-cache', /** Verify a count in `zero.env` survives the launcher's environment. */ () => {
  assert.equal(syncWorkers('2'), 2);
});

test('an empty sync worker count falls back to Zero default parallelism', /** Verify a blank operator value yields Zero's own `availableParallelism() - 1`. */ () => {
  assert.equal(syncWorkers(''), undefined);
});
