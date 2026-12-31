import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(/** The callable the proxy stands in for. */ function () {}, {
  get: /** `withContext` gives this context again; every other log method drops its line. */ (_target, name) =>
    (name === 'withContext' ? /** This same context. */ () => silent : /** Drop the line. */ () => undefined),
  apply: /** A direct call logs nothing. */ () => undefined,
});
/** A team trial, the regrade whose grade counts for it, and the job of each. */
const ROOT = 'abcdef00-0000-4000-8000-000000000031';
const GRADE = 'abcdef00-0000-4000-8000-000000000032';
const ROOT_JOB = 'abcdef00-0000-4000-8000-000000000041';
const GRADE_JOB = 'abcdef00-0000-4000-8000-000000000042';
/** One reader holds a different key on each trial; the operator holds the evidence key both trials have. */
const READER = ['audience:signed_in', 'user:viewer', 'bench:shared'];
const OPERATOR = ['audience:signed_in', 'audience:evidence', 'user:operator'];
const BOTH = ['activity', 'counted'];

type Change = (db: Database) => void;
/** Remove one trial's key. */
const unkey = (trial: string, key: string): Change => db => {db.prepare('DELETE FROM "trialKeys" WHERE "trialId" = ? AND "key" = ?').run(trial, key);};
/** Leave one job's write unanswered in one scope. */
const mark = (job: string, scope: string): Change => db => {db.prepare('INSERT INTO "trialSeatScorePending" VALUES (?, ?, 1)').run(job, scope);};
/** Record that one side's job was purged, on every part that names it. */
const purge = (side: 'subject' | 'root' | 'grade'): Change => db => {db.prepare(`UPDATE "trialSeatScoreParts" SET "${side}Purged" = 1 WHERE "${side}Purged" IS NOT NULL`).run();};

/** An in-memory replica of the root's two parts and the regrade's link, as the writer stores them, after *changes*. */
function replica(...changes: Change[]): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "trialSeatScoreParts" ("subjectTrialId" TEXT, "part" TEXT, "subjectJobId" TEXT, "subjectPurged" INTEGER, "rootTrialId" TEXT, "rootJobId" TEXT, "rootPurged" INTEGER, "gradeTrialId" TEXT, "gradeJobId" TEXT, "gradePurged" INTEGER, "payload" TEXT, PRIMARY KEY ("subjectTrialId", "part"))');
  db.exec('CREATE TABLE "trialSeatScorePending" ("jobId" TEXT, "scope" TEXT, "askId" REAL, PRIMARY KEY ("jobId", "scope", "askId"))');
  db.exec('CREATE TABLE "trialKeys" ("trialId" TEXT, "key" TEXT, PRIMARY KEY ("trialId", "key"))');
  const part = db.prepare('INSERT INTO "trialSeatScoreParts" VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)');
  part.run(ROOT, 'activity', null, null, ROOT, ROOT_JOB, null, null, null, '{"version":1,"seats":[{"seat":"lead","status":"ungraded"}]}');
  part.run(ROOT, 'counted', null, null, ROOT, ROOT_JOB, GRADE, GRADE_JOB, 0, '{"version":1,"seats":[{"seat":"lead","score":0.5}]}');
  part.run(GRADE, 'root_link', GRADE_JOB, 0, ROOT, ROOT_JOB, null, null, null, null);
  const key = db.prepare('INSERT INTO "trialKeys" VALUES (?, ?)');
  for (const held of ['audience:evidence', 'user:viewer', 'user:rooted']) key.run(ROOT, held);
  for (const held of ['audience:evidence', 'bench:shared', 'user:grader']) key.run(GRADE, held);
  for (const change of changes) change(db);
  // zero-cache builds each server query with this flag (`pipeline-driver.js`); a bare delegate refuses a negated exists.
  return {db, delegate: Object.assign(new QueryDelegate(silent, db, schema), {enableNotExists: true})};
}

/** The parts of *trialId* a viewer holding *keys* is sent; no keys is a client's own evaluation. */
async function sent(delegate: QueryDelegate, keys?: string[], trialId = ROOT): Promise<string[]> {
  const rows = await delegate.run(mustGetQuery(queries, 'trials.seatScores').fn({args: {trialId} as any, ctx: {userId: 'viewer', ...(keys ? {keys} : {})} as any}) as any);
  return (rows as any[]).map(row => row.part).sort();
}

test('a reader holding a different key on each trial is sent the activity, the score and the link', async () => {
  const {delegate} = replica();
  assert.deepEqual(await sent(delegate, READER), BOTH);
  assert.deepEqual(await sent(delegate, READER, GRADE), ['root_link']);
  assert.deepEqual(await sent(delegate, READER, ROOT.toUpperCase()), BOTH);
});

test('a reader of the root alone is not sent the score, and a reader of the grade alone is sent nothing', async () => {
  const {delegate} = replica();
  assert.deepEqual(await sent(delegate, ['user:rooted']), ['activity']);
  assert.deepEqual(await sent(delegate, ['user:grader']), []);
  for (const keys of [['user:rooted'], ['user:grader'], ['user:stranger'], []]) assert.deepEqual(await sent(delegate, keys, GRADE), []);
});

/** Each unanswered write hides the parts it may change and no other. */
for (const [name, job, scope, root, link] of [
  ['the root\'s seats', ROOT_JOB, 'activity', ['counted'], []],
  ['the root\'s grade', ROOT_JOB, 'counted', ['activity'], ['root_link']],
  ['the regrade\'s grade', GRADE_JOB, 'counted', ['activity'], ['root_link']],
  ['the regrade\'s place', GRADE_JOB, 'activity', BOTH, []],
] as const) {
  test(`a write to ${name} hides its parts from a reader and an operator until it is answered`, async () => {
    const {db, delegate} = replica(mark(job, scope));
    for (const keys of [READER, OPERATOR]) {
      assert.deepEqual(await sent(delegate, keys), root);
      assert.deepEqual(await sent(delegate, keys, GRADE), link);
    }
    db.exec('DELETE FROM "trialSeatScorePending"');
    assert.deepEqual(await sent(delegate, READER), BOTH);
    assert.deepEqual(await sent(delegate, READER, GRADE), ['root_link']);
  });
}

/** A purge closes what it touches for a reader, the submitter included, and never for an operator. */
for (const [side, root, link] of [
  ['root', [], []],
  ['grade', ['activity'], ['root_link']],
  ['subject', BOTH, []],
] as const) {
  test(`a purge of the ${side}'s run closes its parts for its readers and leaves an operator's`, async () => {
    const {delegate} = replica(purge(side));
    assert.deepEqual(await sent(delegate, READER), root);
    assert.deepEqual(await sent(delegate, READER, GRADE), link);
    assert.deepEqual(await sent(delegate, OPERATOR), BOTH);
    assert.deepEqual(await sent(delegate, OPERATOR, GRADE), ['root_link']);
  });
}

test('an operator is not sent another account\'s owner-only grade, or anything of its owner-only root', async () => {
  const {delegate} = replica(unkey(GRADE, 'audience:evidence'));
  assert.deepEqual(await sent(delegate, OPERATOR), ['activity']);
  assert.deepEqual(await sent(delegate, OPERATOR, GRADE), []);
  assert.deepEqual(await sent(replica(unkey(ROOT, 'audience:evidence')).delegate, OPERATOR), []);
});

test('a revoked key withdraws the score at once, and then the activity', async () => {
  const {db, delegate} = replica();
  unkey(GRADE, 'bench:shared')(db);
  assert.deepEqual(await sent(delegate, READER), ['activity']);
  assert.deepEqual(await sent(delegate, READER, GRADE), []);
  unkey(ROOT, 'user:viewer')(db);
  assert.deepEqual(await sent(delegate, READER), []);
});

test('a client evaluating the query without keys keeps every part the server synced', async () => {
  const {delegate} = replica(mark(ROOT_JOB, 'activity'), purge('root'));
  assert.deepEqual(await sent(delegate), BOTH);
});
