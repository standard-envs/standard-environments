import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { IdentityProvider } from "@/lib/identity";
import { BenchmarkCacheProvider, useBenchmarkQuery } from "./provider";
import type { CacheEntry } from "./protocol";

/** Three cacheable reads of one page; DETAIL is a prefix of LEADERBOARD, DATASET is separate. */
const DETAIL = ["custom-benchmarks", "owner", "apex"] as const;
const LEADERBOARD = ["custom-benchmarks", "owner", "apex", "leaderboard", "snapshot"] as const;
const DATASET = ["datasets", "owner", "apex", "leaderboard", "snapshot"] as const;
const READS = [
  { key: DETAIL, name: "detail" },
  { key: LEADERBOARD, name: "leaderboard" },
  { key: DATASET, name: "dataset" },
] as const;

const fake = vi.hoisted(() => ({
  entries: new Map<string, CacheEntry>(),
  epoch: 1,
  /** Set to a promise to hold the next pass inside synchronize(). */
  waiter: null as Promise<void> | null,
}));

vi.mock("./client", () => ({
  setBenchmarkCache: vi.fn(),
  BenchmarkCache: class {
    epoch = fake.epoch;
    /** Bind the fake cache to its verified identity scope. */
    constructor(readonly scope: string) {}
    /** Open at the shared generation. */
    async open() {
      this.epoch = fake.epoch;
      return false;
    }
    /** Wait when a witness holds this pass; the hold is consumed once. */
    async hold() {
      const held = fake.waiter;
      fake.waiter = null;
      if (held) await held;
    }
    /** Adopt the other tab's generation, waiting when a witness holds the pass. */
    async synchronize() {
      await this.hold();
      this.epoch = fake.epoch;
    }
    /** Read a persisted fixture. */
    async get(key: string) {
      return fake.entries.get(key);
    }
    /** Persist a fixture while its generation is current. */
    async put(entry: CacheEntry) {
      if (entry.epoch === fake.epoch) fake.entries.set(entry.key, entry);
    }
    /** Drop stored fixtures and advance the generation. */
    async clear() {
      await this.hold();
      fake.entries.clear();
      this.epoch = ++fake.epoch;
    }
    /** Mirror the production port cleanup boundary. */
    close() {}
  },
}));

const calls = new Map<string, number>();
/** Per tab, so a witness can count the tab that sent an event. */
const byTab = new Map<string, number>();
let mounts = 0;

/** One counted cacheable read, counted for its tab as well as in total. */
function Read({ queryKey, name, tab }: { queryKey: readonly unknown[]; name: string; tab: string }) {
  const result = useBenchmarkQuery({
    queryKey,
    queryFn: async () => {
      calls.set(name, (calls.get(name) ?? 0) + 1);
      byTab.set(`${tab}:${name}`, (byTab.get(`${tab}:${name}`) ?? 0) + 1);
      return `data-${name}`;
    },
  });
  return <p>{`${tab}:${name}:${result.data ?? "loading"}`}</p>;
}

/** The page: every read above. */
function Page({ tab }: { tab: string }) {
  return <>{READS.map((read) => <Read key={read.name} queryKey={read.key} name={read.name} tab={tab} />)}</>;
}

/** Two tabs sharing one BroadcastChannel, as the browser pairs them. */
class Tabs {
  static open: Tabs[] = [];
  onmessage: ((event: { data: Record<string, unknown> }) => void) | null = null;
  /** Register this tab so a post reaches the others. */
  constructor() {
    Tabs.open.push(this);
  }
  /** Deliver to every other tab. */
  postMessage(data: Record<string, unknown>) {
    for (const tab of Tabs.open) if (tab !== this) tab.onmessage?.({ data });
  }
  /** Leave the pair. */
  close() {
    Tabs.open = Tabs.open.filter((tab) => tab !== this);
  }
}

/** Mount the provider with no page reads: a tab that holds nothing under a key. */
function mountEmpty() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const rendered = render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}>
        <BenchmarkCacheProvider><p>empty</p></BenchmarkCacheProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );
  return { client, ...rendered };
}

/** Mount the provider over a client of its own. */
function mount() {
  const tab = `tab${++mounts}`;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const rendered = render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}>
        <BenchmarkCacheProvider><Page tab={tab} /></BenchmarkCacheProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );
  return { client, tab, ...rendered };
}

/** Wait for one tab's page to show every read — restored or fetched — then forget the counts. */
async function settled(tab: string): Promise<void> {
  for (const read of READS) await screen.findByText(`${tab}:${read.name}:data-${read.name}`);
  calls.clear();
  byTab.clear();
}

/** How many times one read ran, in every tab. */
function ran(name: string): number {
  return calls.get(name) ?? 0;
}

/** How many times one read ran in one tab. */
function ranIn(tab: string, name: string): number {
  return byTab.get(`${tab}:${name}`) ?? 0;
}

beforeEach(() => {
  fake.entries.clear();
  fake.epoch = 1;
  fake.waiter = null;
  calls.clear();
  byTab.clear();
  mounts = 0;
  Tabs.open = [];
  vi.stubGlobal("Worker", class {});
  vi.stubGlobal("BroadcastChannel", Tabs);
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Object.defineProperty(navigator, "locks", { configurable: true, value: undefined });
});

it("a live event naming one read refetches only that read", async () => {
  const tab = mount();
  const { client } = tab;
  await settled(tab.tab);

  await act(async () => { await client.invalidateQueries({ queryKey: LEADERBOARD, exact: true }); });

  expect(ran("leaderboard"), "RED-WITNESS keyed invalidation: the named read refetched once").toBe(1);
  expect(ran("detail"), "RED-WITNESS keyed invalidation: the detail read stayed put").toBe(0);
  expect(ran("dataset"), "RED-WITNESS keyed invalidation: the dataset read stayed put").toBe(0);
});

it("three scoped events during one pass refetch all three reads and nothing else", async () => {
  const tab = mount();
  const { client } = tab;
  await settled(tab.tab);
  let release = () => {};
  fake.waiter = new Promise<void>((done) => { release = done; });

  const first = client.invalidateQueries({ queryKey: DETAIL, exact: true });
  const second = client.invalidateQueries({ queryKey: DATASET, exact: true });
  const third = client.invalidateQueries({ queryKey: LEADERBOARD, exact: true });
  await act(async () => { release(); await Promise.allSettled([first, second, third]); });

  expect(ran("detail"), "RED-WITNESS queued scopes: the running pass refetched its own read").toBe(1);
  expect(ran("dataset"), "RED-WITNESS queued scopes: the second queued key refetched").toBe(1);
  expect(ran("leaderboard"), "RED-WITNESS queued scopes: the third queued key refetched").toBe(1);
});

it("a scoped local invalidation makes the other tab refetch only that read", async () => {
  // Tab A holds every read; tab B mounts the same page, and a keyed local pass reaches it.
  const tabA = mount();
  await settled(tabA.tab);
  const tabB = mount();
  await settled(tabB.tab);
  calls.clear();

  await act(async () => { await tabA.client.invalidateQueries({ queryKey: DATASET, exact: true }); });
  await waitFor(() => expect(ranIn(tabB.tab, "dataset")).toBeGreaterThanOrEqual(1));

  expect(ranIn(tabB.tab, "detail"), "the receiving tab left the detail read alone").toBe(0);
  expect(ranIn(tabB.tab, "leaderboard"), "the receiving tab left the leaderboard read alone").toBe(0);
});

it("a tab holding no matching read still broadcasts the key the other tab holds", async () => {
  // Tab A is another page: it holds none of the three reads this test counts.
  const tabA = mountEmpty();
  await screen.findByText("empty");
  const tabB = mount();
  await settled(tabB.tab);
  calls.clear();

  await act(async () => { await tabA.client.invalidateQueries({ queryKey: LEADERBOARD, exact: true }); });

  await waitFor(() => expect(ran("leaderboard"), "RED-WITNESS cross-tab key: the other tab refetched the keyed read").toBe(1));
  expect(ran("detail"), "RED-WITNESS cross-tab key: the detail read stayed put").toBe(0);
  expect(ran("dataset"), "RED-WITNESS cross-tab key: the dataset read stayed put").toBe(0);
});

it("a predicate invalidation still refetches every cacheable read", async () => {
  const tab = mount();
  const { client } = tab;
  await settled(tab.tab);

  await act(async () => {
    await client.invalidateQueries({ predicate: (query) => query.queryKey[0] === "custom-benchmarks" });
  });

  expect(ran("detail")).toBe(1);
  expect(ran("leaderboard")).toBe(1);
  expect(ran("dataset")).toBe(1);
});

it("a remote key queued behind a local one leaves the sender at one refetch", async () => {
  const tabA = mount();
  await settled(tabA.tab);
  const tabB = mount();
  await settled(tabB.tab);
  calls.clear();

  let release = () => {};
  fake.waiter = new Promise<void>((done) => { release = done; });
  // Tab A holds a pass and queues its own local scope behind it; tab B's local key then reaches
  // tab A as a remote entry, so the queue holds a local and a remote one.
  const held = tabA.client.invalidateQueries({ queryKey: DETAIL, exact: true });
  const localScope = tabA.client.invalidateQueries({ queryKey: DATASET, exact: true });
  const sender = tabB.client.invalidateQueries({ queryKey: LEADERBOARD, exact: true });
  await act(async () => { release(); await Promise.allSettled([held, localScope, sender]); });
  await waitFor(() => expect(ranIn(tabB.tab, "leaderboard")).toBeGreaterThanOrEqual(1));

  // Tab B ran its own pass once; the queued remote entry must stay remote, so no second refetch.
  expect(ranIn(tabB.tab, "leaderboard"), "RED-WITNESS queued remote key: the sender ran its read once").toBe(1);
});

it("a remote whole request after a local key still broadcasts that key", async () => {
  const tabA = mount();
  await settled(tabA.tab);
  const tabB = mount();
  await settled(tabB.tab);
  calls.clear();

  let release = () => {};
  fake.waiter = new Promise<void>((done) => { release = done; });
  // Tab A holds a pass, so its own local LEADERBOARD request queues behind it.
  const held = tabA.client.invalidateQueries({ queryKey: DETAIL, exact: true });
  const localKey = tabA.client.invalidateQueries({ queryKey: LEADERBOARD, exact: true });
  // Tab B's whole pass reaches tab A as a remote whole request, which lands last.
  const whole = tabB.client.invalidateQueries({ predicate: (query) => query.queryKey[0] === "custom-benchmarks" });
  await act(async () => { release(); await Promise.allSettled([held, localKey, whole]); });
  await waitFor(() => expect(ranIn(tabB.tab, "leaderboard")).toBeGreaterThanOrEqual(1));

  // Tab B ran its own whole pass once; the queued local key in tab A must broadcast, so tab B
  // refetches that key a second time. Without the broadcast it stays at one and keeps a stale read.
  expect(ranIn(tabB.tab, "leaderboard"), "RED-WITNESS queued local key behind whole: the keyed read refetched again").toBe(2);
});

it("a cacheable scope keeps react-query's prefix matching", async () => {
  const tab = mount();
  const { client } = tab;
  await settled(tab.tab);

  // DETAIL is a prefix of LEADERBOARD, so an inexact scope must refresh both and nothing else.
  await act(async () => { await client.invalidateQueries({ queryKey: DETAIL }); });

  expect(ran("detail"), "RED-WITNESS prefix scope: the named read refetched").toBe(1);
  expect(ran("leaderboard"), "RED-WITNESS prefix scope: the descendant read refetched").toBe(1);
  expect(ran("dataset"), "RED-WITNESS prefix scope: the unrelated read stayed put").toBe(0);
});

it("a caller who asks for no refetch gets no refetch", async () => {
  const tab = mount();
  await settled(tab.tab);

  // refetchType is the caller's own filter and must survive the cacheable scope.
  await act(async () => {
    await tab.client.invalidateQueries({ queryKey: LEADERBOARD, exact: true, refetchType: "none" });
  });

  expect(ran("leaderboard"), "RED-WITNESS no-refetch request: the named read stayed put").toBe(0);
  expect(ran("detail"), "RED-WITNESS no-refetch request: the other reads stayed put").toBe(0);
});

it("one key named twice during a pass refetches once", async () => {
  const tab = mount();
  await settled(tab.tab);
  let release = () => {};
  fake.waiter = new Promise<void>((done) => { release = done; });

  // The same key arrives twice behind a held pass, once with `exact` omitted and once as false:
  // react-query reads both as the same prefix match, so they must coalesce.
  const held = tab.client.invalidateQueries({ queryKey: DETAIL, exact: true });
  const omitted = tab.client.invalidateQueries({ queryKey: LEADERBOARD });
  const explicit = tab.client.invalidateQueries({ queryKey: LEADERBOARD, exact: false });
  await act(async () => { release(); await Promise.allSettled([held, omitted, explicit]); });

  expect(ran("leaderboard"), "RED-WITNESS same key twice: the read refetched once").toBe(1);
});


it("a remote prefix never re-reads the reads it covers in another tab", async () => {
  const tabA = mount();
  await settled(tabA.tab);
  const tabB = mount();
  await settled(tabB.tab);
  calls.clear();

  let release = () => {};
  fake.waiter = new Promise<void>((done) => { release = done; });
  // Tab A holds a pass and queues its own local LEADERBOARD; tab B's remote DETAIL prefix covers it.
  const held = tabA.client.invalidateQueries({ queryKey: DATASET, exact: true });
  const localChild = tabA.client.invalidateQueries({ queryKey: LEADERBOARD, exact: true });
  await act(async () => { await tabB.client.invalidateQueries({ queryKey: DETAIL }); });
  await act(async () => { release(); await Promise.allSettled([held, localChild]); });
  await waitFor(() => expect(ranIn(tabB.tab, "leaderboard")).toBeGreaterThanOrEqual(2));

  expect(ranIn(tabB.tab, "detail"), "RED-WITNESS prefix echo: the other tab read detail once").toBe(1);
  expect(ranIn(tabB.tab, "leaderboard"), "RED-WITNESS prefix echo: the other tab read the key twice").toBe(2);
});

it("a remote whole pass never re-reads the reads it covers in another tab", async () => {
  const tabA = mount();
  await settled(tabA.tab);
  const tabB = mount();
  await settled(tabB.tab);
  calls.clear();

  let release = () => {};
  fake.waiter = new Promise<void>((done) => { release = done; });
  const held = tabA.client.invalidateQueries({ queryKey: DATASET, exact: true });
  const localChild = tabA.client.invalidateQueries({ queryKey: LEADERBOARD, exact: true });
  await act(async () => {
    await tabB.client.invalidateQueries({ predicate: (query) => query.queryKey[0] === "custom-benchmarks" });
  });
  await act(async () => { release(); await Promise.allSettled([held, localChild]); });
  await waitFor(() => expect(ranIn(tabB.tab, "leaderboard")).toBeGreaterThanOrEqual(2));

  expect(ranIn(tabB.tab, "detail"), "RED-WITNESS whole echo: the other tab read detail once").toBe(1);
  expect(ranIn(tabB.tab, "leaderboard"), "RED-WITNESS whole echo: the other tab read the key twice").toBe(2);
});
