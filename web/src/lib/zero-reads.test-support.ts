import { vi } from "vitest";

import { ZERO_QUERY_TTL } from "./zero-connection";
import type { useZeroRows } from "./zero-reads";

/** What the fake replica and the fake identity report, and what a test reads back from them. */
export const sync = { userId: "alice", identityReads: 0, options: [] as Record<string, unknown>[], close: vi.fn(), connect: vi.fn(), listeners: [] as ((...args: unknown[]) => void)[], queries: [] as unknown[], views: [] as { query: unknown; listeners: ((...args: unknown[]) => void)[] }[], unsubscribe: vi.fn(), destroy: vi.fn(), connection: "connected", reason: undefined as string | undefined, connectionListeners: new Set<(state: { name: string; reason?: string }) => void>() };

// Review (viewer-key follow-up), shown invalid: both test files that import this reset the counter in `afterEach(resetSync)`, and the one test that reads it takes deltas inside one render.
/** The mocked `@/lib/identity`: the viewer is whoever `sync.userId` names, with a mixed-case email, and each call adds to `sync.identityReads`. */
export const identityModule = { useIdentity: () => { sync.identityReads += 1; return { identity: { userId: sync.userId, email: `${sync.userId}@Example.test` } }; } };
/** A sync token in the API's JWT shape naming *sub* (the current viewer by default), with *label* as its signature. */
export const syncJwt = (label: string, sub: string = sync.userId) => [{ alg: "HS256", typ: "JWT" }, { sub, aud: "ge-zero", iss: "ge-api" }]
  .map((part) => Buffer.from(JSON.stringify(part)).toString("base64url")).concat(label).join(".");
/** The mocked Zero schema module. */
export const schemaModule = { schema: {} };
/** The mocked Zero queries module: each query builder returns its arguments. */
export const queriesModule = { MAX_MEMBER_PAGE_SIZE: 500, REPO_IMPORTS_WINDOW: 20, queries: { datasets: { rounds: vi.fn(/** Name a stored dataset board. */ (args) => ({ rounds: args })), list: vi.fn(/** Name the Library list query. */ (args) => ({ datasetsList: args })), facets: vi.fn(/** Name the atomic Library facets snapshot query. */ (args) => ({ facets: args })), facetSummaries: vi.fn(/** Name the compact Library facet summary query. */ (args) => ({ facetSummaries: args })), facetCounts: vi.fn(/** Name the narrowed single-select facet counts query. */ (args) => ({ facetCounts: args })), facetState: vi.fn(/** Name the Library facet version query. */ (args) => ({ facetState: args })), viewerOnlyFacetMemberCount: vi.fn(/** Name the viewer-only canonical member count query. */ (args) => ({ viewerOnlyFacetMemberCount: args })), searchWord: vi.fn(/** Name one Library search word query. */ (args) => ({ searchWord: args })) }, customBenchmarks: { community: /** Name the Community query. */ vi.fn((args) => ({ community: args })), members: vi.fn(/** Name the custom member keyset query. */ (args) => ({ customMembers: args })), memberCount: vi.fn(/** Name the custom member count query. */ (args) => ({ customMemberCount: args })), memberForkFacts: vi.fn(/** Name the visible member fork facts query. */ (args) => ({ customMemberForkFacts: args })), memberDocuments: vi.fn(/** Name the visible member documents query. */ (args) => ({ customMemberDocuments: args })) }, canonicalBenchmarks: { membersByOrdinals: vi.fn(/** Name a missing-task window. */ (args) => ({ membersByOrdinals: args })), tasks: vi.fn((args) => args), taskCount: vi.fn((args) => args), taskFacets: vi.fn((args) => ({ taskFacets: args })) }, campaigns: { get: vi.fn((args) => args), tasks: vi.fn((args) => args), viewport: vi.fn((args) => args) }, analyzeBoards: { parts: vi.fn((args) => args), view: vi.fn(/** Name a board's first view query. */ (args) => ({ view: args })), values: vi.fn(/** Name a board's later parts query. */ (args) => ({ values: args })), publicView: vi.fn(/** Name a public selection's first view query. */ (args) => ({ publicView: args })), publicValues: vi.fn(/** Name a public selection's later parts query. */ (args) => ({ publicValues: args })), publicSelection: vi.fn(/** Name a public selection's grant query. */ (args) => args), publicState: vi.fn(/** Name a public selection's outcome query. */ (args) => args), grantView: vi.fn(/** Name an authorized selection's first view query. */ (args) => ({ grantView: args })), grantValues: vi.fn(/** Name an authorized selection's later parts query. */ (args) => ({ grantValues: args })), grantSelection: vi.fn(/** Name an authorized selection's grant query. */ (args) => ({ grantSelection: args })), grantState: vi.fn(/** Name an authorized selection's outcome query. */ (args) => ({ grantState: args })) }, tasks: { display: vi.fn((args) => args) }, trials: { display: vi.fn((args) => args), seatScores: vi.fn(/** Name one trial's seat-score query. */ (args) => ({ seatScores: args })) }, runs: { list: vi.fn((args) => args), active: vi.fn((args) => args), byIds: vi.fn((args) => args), byFamily: vi.fn((args) => args) }, viewer: { generation: vi.fn((args) => ({ viewer: args })), profile: /** The viewer's own profile query. */ vi.fn((args) => ({ profile: args })) }, apiKeys: { own: /** The viewer's own keys query. */ vi.fn((args) => args) }, repoSources: { own: /** The viewer's own repositories query. */ vi.fn((args) => args), imports: /** The eval set's imports query. */ vi.fn((args) => ({ repoImports: args })) }, people: { names: vi.fn(/** The arguments the query was built with. */ (args) => args) } } };
/** How many times the package import has been evaluated, and the promises that hold each one. */
export const heldZeroImport = { asked: 0, gates: [] as Promise<void>[] };

/** The mocked `@rocicorp/zero`: a client that records its options and hands out views a test can feed. */
export const zeroModule = {
  Zero: class {
    connection = { connect: sync.connect, state: { get current() { return { name: sync.connection, reason: sync.reason }; },
      /** Report each connection-state change until unsubscribed. */
      subscribe: (listener: (state: { name: string }) => void) => { sync.connectionListeners.add(listener); return () => { sync.connectionListeners.delete(listener); }; } } };
    /** Record credentials and storage selected by the actual provider. */
    constructor(options: Record<string, unknown>) { sync.options.push(options); }
    /** Register real hook listeners without a network cache. */
    materialize(query: unknown) {
      sync.queries.push(query);
      const view = { query, listeners: [] as ((...args: unknown[]) => void)[] };
      sync.views.push(view);
      return { addListener: (listener: (...args: unknown[]) => void) => { sync.listeners.push(listener); view.listeners.push(listener); return sync.unsubscribe; }, destroy: sync.destroy };
    }
    /** Release the old user's in-memory replica. */
    close() { sync.close(); return Promise.resolve(); }
  },
};

/** Put the fake replica, the viewer and the stubs back to their start after a test. */
export function resetSync() {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  sync.options.length = 0;
  sync.listeners.length = 0;
  sync.queries.length = 0;
  sync.views.length = 0;
  sync.close.mockClear();
  sync.connect.mockClear();
  sync.unsubscribe.mockClear();
  sync.destroy.mockClear();
  sync.userId = "alice";
  sync.identityReads = 0;
  sync.connection = "connected";
  sync.reason = undefined;
  sync.connectionListeners.clear();
  heldZeroImport.asked = 0;
  heldZeroImport.gates.length = 0;
}

/** The listener the newest view of *query* attached, so a test feeds one read among the several a page opens. */
export function listenerOf(query: unknown): (...args: unknown[]) => void {
  const listener = sync.views.findLast((view) => JSON.stringify(view.query) === JSON.stringify(query))?.listeners.at(-1);
  if (!listener) throw new Error(`No view of ${JSON.stringify(query)} has a listener.`);
  return listener;
}

/** Move the fake replica to a connection state and tell every subscriber. */
export const connectTo = (name: string, reason?: string) => { sync.connection = name; sync.reason = reason; for (const listener of [...sync.connectionListeners]) listener({ name, reason }); };

/** The opener a list read takes, so a module-level one keeps the hook's effect from restarting. */
export type OpenRows = Parameters<typeof useZeroRows<{ jobId: string }>>[1];
/** Open one id's view on the fake replica. */
export const openRows: OpenRows = (zero, id) => zero.materialize({ id } as never, { ttl: ZERO_QUERY_TTL }) as ReturnType<OpenRows>;
/** A row as it is. */
export const pickRow = <Row,>(row: Row): Row => row;
/** A stored run row with only the columns a cursor reads. */
export const runRow = (jobId: string) => ({ jobId, row: {}, submittedAt: 1, statusRank: 0, hasReward: false, bestReward: undefined, graded: true });
