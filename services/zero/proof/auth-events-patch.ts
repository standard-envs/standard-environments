import {createHash} from 'node:crypto';
import {readFile, realpath, writeFile} from 'node:fs/promises';
import {join} from 'node:path';

export const AUTH_EVENTS_PROOF_ZERO_VERSION = '1.12.0';

type Edit = readonly [before: string, after: string];
type Patch = {path: string; hash: string; edits: Edit[]};

const patches: Patch[] = [
  {path: 'zero-protocol/src/query-server.js', hash: 'e813b0448d1a6621a5ef95f343f9d3c9628d89bd2a00d8a2f2e8d13e9abc7a42', edits: [
    ['\tqueries: queryResponseBodySchema', '\tauthorizationExpiresAt: valita_exports.number().optional(),\n\tqueries: queryResponseBodySchema'],
  ]},
  {path: 'zero-cache/src/custom-queries/transform-query.js', hash: '34b073070331d3dbde8f81a055570f6490258fbb63490dbd0ce8056aa16efea8', edits: [
    ['\tasync validate(ctx) {', `\t/** Evict literal authorization filters before committed policy changes are applied. */
\tinvalidateAuthorization() {
\t\tthis.#cache.destroy();
\t\tthis.#cache = new TimedCache(5e3);
\t}
\tasync validate(ctx) {`],
    ['validatedUserID: transformResponse.userID', 'validatedUserID: transformResponse.userID,\n\t\t\t\t\tauthorizationExpiresAt: transformResponse.authorizationExpiresAt'],
  ]},
  {path: 'zero-cache/src/services/view-syncer/connection-context-manager.js', hash: '2ef4b381a2c18b6431a043e345fb7d2dc481015c04f47898584b754c84ac87cc', edits: [
    ['\t\tthis.#revalidateIntervalMs = revalidateIntervalSeconds === void 0', '\t\tif (process.env.GE_ZERO_EVENT_PROOF === "1") revalidateIntervalSeconds = retransformIntervalSeconds = void 0;\n\t\tthis.#revalidateIntervalMs = revalidateIntervalSeconds === void 0'],
    ['\t\tconst validatedConnection = this.#storeConnection({', `\t\tconst authorizationExpiresAt = validation.kind === "server-validated" ? validation.authorizationExpiresAt : void 0;
\t\tif (process.env.GE_ZERO_EVENT_PROOF === "1" && (!Number.isSafeInteger(authorizationExpiresAt) || authorizationExpiresAt <= this.#now())) throw new ProtocolErrorWithLevel({
\t\t\tkind: Unauthorized, message: "A verified future authorization deadline is required.", origin: ZeroCache
\t\t}, "warn");
\t\tconst validatedConnection = this.#storeConnection({`],
    ['\t\t\trevalidateAt: this.#nextRevalidateAt()', '\t\t\tauthorizationExpiresAt,\n\t\t\trevalidateAt: this.#nextRevalidateAt(authorizationExpiresAt)'],
    ['\tgetBackgroundConnectionContext() {', `\t/** Return live sockets for server-side revocation and expiry maintenance. */
\tgetLiveConnections() {
\t\treturn [...this.#connections.values()];
\t}
\tgetBackgroundConnectionContext() {`],
    ['\t#nextRevalidateAt() {\n\t\treturn this.#revalidateIntervalMs === void 0 ? void 0 : this.#now() + this.#revalidateIntervalMs;\n\t}', `\t/** Return the earlier of token expiry and the maintenance deadline. */
\t#nextRevalidateAt(authorizationExpiresAt) {
\t\treturn minDefined(authorizationExpiresAt, this.#revalidateIntervalMs === void 0 ? void 0 : this.#now() + this.#revalidateIntervalMs);
\t}`],
  ]},
  {path: 'zero-cache/src/services/view-syncer/snapshotter.js', hash: 'ed77ba5e88aea6af7668cfd894b8eaecb20670463cc1361598fb6ecef5736301', edits: [
    ['\t\tthis.curr = curr;', `\t\tthis.curr = curr;
\t\t// Check committed policy before observed-table filtering or any row changes.
\t\tif (process.env.GE_ZERO_EVENT_PROOF === "1") {
\t\t\tconst previous = prev.db.get('SELECT revision FROM "proof_revision" WHERE id = 1');
\t\t\tconst current = curr.db.get('SELECT revision FROM "proof_revision" WHERE id = 1');
\t\t\tif (!previous || !current) throw new Error("Missing authorization proof revision");
\t\t\tif (previous.revision !== current.revision) throw new ResetPipelinesSignal("Committed authorization changed", "ge-authorization-change");
\t\t}`],
  ]},
  {path: 'zero-cache/src/services/view-syncer/client-handler.js', hash: '2df664c46ec91df114e045b1adf0b27e95953962524236b491d27aeb28eb00fc', edits: [
    ['\t#everPoked = false;', '\t#everPoked = false;\n\t#authorizationAllowed;'],
    ['baseCookie, downstream) {', 'baseCookie, downstream, authorizationAllowed = /** Permit sends when no proof fence is provided. */ () => true) {'],
    ['\t\tthis.#downstream = downstream;', '\t\tthis.#downstream = downstream;\n\t\tthis.#authorizationAllowed = authorizationAllowed;'],
    ['\tasync #push(msg, serialized) {', `\tasync #push(msg, serialized) {
\t\t// The loopback fixture pauses a real locked send before checking its deadline.
\t\tif (process.env.GE_ZERO_EVENT_PROOF === "1" && process.env.GE_ZERO_PROOF_SEND_BARRIER && msg[0] === "pokeStart") {
\t\t\tconst response = await fetch(process.env.GE_ZERO_PROOF_SEND_BARRIER);
\t\t\tif (!response.ok) throw new Error("Authorization proof send barrier failed");
\t\t}
\t\tif (!this.#authorizationAllowed()) return;`],
  ]},
  {path: 'zero-cache/src/services/view-syncer/view-syncer.js', hash: 'e5c4ebf18d9aa5f7ca67e8dfaed365b6974a7578463b893ed904536b48701a9a', edits: [
    ['import { Internal, InvalidConnectionRequest,', 'import { Internal, Unauthorized, InvalidConnectionRequest,'],
    ['\t#authMaintenanceTimer = 0;', '\t#authMaintenanceTimer = 0;\n\t#geAuthorizationPending = false;\n\t#geAuthorizationRetry = 0;'],
    ['\t\t\tif (await this.#checkForShutdownConditionsInLock()) {', '\t\t\tthis.#expireAuthorization();\n\t\t\tif (await this.#checkForShutdownConditionsInLock()) {'],
    ['\t\t\t\tif (reloaded && this.#resetPipelinesForReloadedCVR(lc, this.#cvr)) {', '\t\t\t\tif (this.#geAuthorizationPending && !await this.#resumeAuthorization(lc)) return;\n\t\t\t\tif (reloaded && this.#resetPipelinesForReloadedCVR(lc, this.#cvr)) {'],
    ['\t\t\t\t\t\t\tcase "permissions-change": break;', '\t\t\t\t\t\t\tcase "ge-authorization-change": this.#geAuthorizationPending = true; break;\n\t\t\t\t\t\t\tcase "permissions-change": break;'],
    ['\t\t\t\t\tconst backgroundConnCtx = this.connContextManager.getBackgroundConnectionContext();', '\t\t\t\t\tif (this.#geAuthorizationPending) {await this.#resumeAuthorization(lc); return;}\n\t\t\t\t\tconst backgroundConnCtx = this.connContextManager.getBackgroundConnectionContext();'],
    ['connCtx.baseCookie, downstream);', `connCtx.baseCookie, downstream, /** Check the live socket deadline before a send. */ () => {
\t\t\t\tconst live = this.connContextManager.getConnectionContext(connCtx);
\t\t\t\tif (!live) return false;
\t\t\t\tif (live.authorizationExpiresAt !== void 0 && live.authorizationExpiresAt <= Date.now()) {
\t\t\t\t\tthis.#expireAuthorization();
\t\t\t\t\treturn false;
\t\t\t\t}
\t\t\t\treturn true;
\t\t\t});`],
    ['\tasync #runBackgroundRetransform(lc) {', `\t/** Fail expired sockets before any operation can send another data patch. */
\t#expireAuthorization() {
\t\tfor (const connection of this.connContextManager.getLiveConnections()) if (connection.authorizationExpiresAt !== void 0 && connection.authorizationExpiresAt <= Date.now()) this.#failMaintenanceConnection(connection, new ProtocolErrorWithLevel({
\t\t\tkind: Unauthorized, message: "Replicated read token expired.", origin: ZeroCache
\t\t}, "warn"));
\t}
\t// Only failed authorization work arms retries; quiet or successful views arm none.
\t// WAL stays fenced until authorization succeeds.
\t/** Retry failed authorization without scheduling reads for quiet views. */
\t#retryAuthorization() {
\t\tif (this.#geAuthorizationRetry) return;
\t\tthis.#geAuthorizationRetry = this.#setTimeout(/** Retry pending authorization after a failure. */ () => {
\t\t\tthis.#geAuthorizationRetry = 0;
\t\t\tthis.#runInLockWithCVR(/** Resume the fenced snapshot under the view lock. */ async lc => {
\t\t\t\tif (!this.#geAuthorizationPending) return;
\t\t\t\tawait this.#resumeAuthorization(lc);
\t\t\t}).catch(/** Fail the view if the locked retry fails. */ error => this.#stateChanges.fail(error));
\t\t}, 500);
\t}
\t/** Reuse connection validation and full transforms before resuming a fenced snapshot. */
\tasync #resumeAuthorization(lc) {
\t\ttry {
\t\t\tthis.#pipelines.reset(must(this.#cvr.clientSchema));
\t\t\tthis.#pipelines.advanceWithoutDiff();
\t\t\tthis.#customQueryTransformer?.invalidateAuthorization();
\t\t\tfor (const connection of this.connContextManager.getLiveConnections()) await this.#validateConnection(connection);
\t\t\tif (!this.connContextManager.getBackgroundConnectionContext()) return false;
\t\t\tif (!await this.#runBackgroundRetransform(lc)) {
\t\t\t\tthis.#retryAuthorization();
\t\t\t\treturn false;
\t\t\t}
\t\t\tthis.#geAuthorizationPending = false;
\t\t\tthis.#pipelinesHydrated = true;
\t\t\tthis.connContextManager.setSharedRetransformReady(true);
\t\t\treturn true;
\t\t} catch (error) {
\t\t\tif (!isProtocolError(error) || !isTransformFailedError(error)) throw error;
\t\t\tthis.#retryAuthorization();
\t\t\treturn false;
\t\t}
\t}
\tasync #runBackgroundRetransform(lc) {`],
    ['\t\t\t\tawait attemptRetransform(backgroundConnCtx);\n\t\t\t\treturn;', '\t\t\t\tawait attemptRetransform(backgroundConnCtx);\n\t\t\t\treturn true;'],
    ['\tasync #validateConnection(connCtx) {\n\t\ttry {', `\tasync #validateConnection(connCtx) {
\t\tif (connCtx.authorizationExpiresAt !== void 0 && connCtx.authorizationExpiresAt <= Date.now()) {
\t\t\tthis.#expireAuthorization();
\t\t\treturn false;
\t\t}
\t\ttry {`],
    ['\t\tthis.#stopShutdownTimer();\n\t\tthis.#customQueryTransformer?.destroy();', '\t\tthis.#stopShutdownTimer();\n\t\tclearTimeout(this.#geAuthorizationRetry);\n\t\tthis.#customQueryTransformer?.destroy();'],
  ]},
];

/** Hash the exact installed source rather than trusting a package version alone. */
function digest(source: string): string {
  return createHash('sha256').update(source).digest('hex');
}

/** Apply the toy proof patch only in an isolated worktree, rejecting changed upstream files. */
export async function applyAuthEventsProofPatch(serviceRoot: string): Promise<void> {
  const root = await realpath(serviceRoot);
  if (!root.includes('/.worktrees/')) throw new Error('Authorization proof patch requires an isolated worktree');
  const packageRoot = await realpath(join(root, 'node_modules/@rocicorp/zero'));
  if (!packageRoot.startsWith(root + '/')) throw new Error('Authorization proof refuses shared dependencies');
  const metadata = JSON.parse(await readFile(join(packageRoot, 'package.json'), 'utf8')) as {version: string};
  if (metadata.version !== AUTH_EVENTS_PROOF_ZERO_VERSION) throw new Error(`Authorization proof requires Zero ${AUTH_EVENTS_PROOF_ZERO_VERSION}`);
  const changes: {path: string; source: string}[] = [];
  for (const patch of patches) {
    const path = await realpath(join(packageRoot, 'out', patch.path));
    if (!path.startsWith(packageRoot + '/')) throw new Error('Authorization proof refuses shared source files');
    const installed = await readFile(path, 'utf8');
    const marker = '//# ge-auth-events-proof:1\n';
    let original = installed;
    if (installed.startsWith(marker)) {
      original = installed.slice(marker.length);
      for (const [before, after] of [...patch.edits].reverse()) {
        if (original.split(after).length !== 2) throw new Error(`Unexpected installed proof patch: ${patch.path}`);
        original = original.replace(after, before);
      }
    }
    if (digest(original) !== patch.hash) throw new Error(`Unexpected pinned source: ${patch.path}`);
    let source = original;
    for (const [before, after] of patch.edits) {
      if (source.split(before).length !== 2) throw new Error(`Authorization proof patch anchor mismatch: ${patch.path}`);
      source = source.replace(before, after);
    }
    const result = marker + source;
    if (installed !== original && installed !== result) throw new Error(`Unexpected installed proof patch: ${patch.path}`);
    changes.push({path, source: result});
  }
  for (const change of changes) await writeFile(change.path, change.source);
}
