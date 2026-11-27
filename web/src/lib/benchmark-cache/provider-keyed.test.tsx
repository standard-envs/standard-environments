import { QueryClient, QueryClientProvider, hashKey } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { IdentityProvider } from "@/lib/identity";
import { LiveEventsProvider, useLiveSubjects } from "@/lib/live-events";
import { FakeSource, installFakeEventSource } from "@/lib/live-events.test-support";
import { BenchmarkCacheProvider, useBenchmarkQuery } from "./provider";
import type { CacheEntry } from "./protocol";

/** Three cacheable reads of one page; DETAIL is a prefix of LEADERBOARD, DATASET is separate. */
const DETAIL = ["custom-benchmarks", "owner", "apex"] as const;
const LEADERBOARD = ["custom-benchmarks", "owner", "apex", "leaderboard", "snapshot"] as const;
const DATASET = ["datasets", "owner", "apex", "leaderboard", "snapshot"] as const;
/** A fourth cacheable read the pages below never mount, so only the store can answer for it. */
const UNMOUNTED = ["custom-benchmarks", "owner", "list"] as const;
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
  /** How many passes skip the hold, so a witness chooses which pass it suspends. */
  letThrough: 0,
  /** Posts made on a channel that was already closed, which a real BroadcastChannel rejects. */
  postsAfterClose: 0,
  /** Passes currently awaiting a hold, so a witness can tell queued work from work that escaped. */
  suspended: 0,
  /** Whole announcements posted while a pass of this tab was still suspended. */
  wholeWhileSuspended: 0,
  /** The mocked port itself, so a witness can open a cache the way a fresh tab does. */
  Cache: null as unknown,
}));

vi.mock("./client", () => {
  /** The cache port over the fixtures above: the operations the worker answers for a tab. */
  class FakeCache {
    epoch = fake.epoch;
    /** Bind the fake cache to its verified identity scope. */
    constructor(readonly scope: string) {}
    /** Open at the shared generation. */
    async open() {
      this.epoch = fake.epoch;
      return false;
    }
    /** Wait when a witness holds this pass; the hold is consumed once, after any pass-through. */
    async hold() {
      if (fake.letThrough > 0) {
        fake.letThrough -= 1;
        return;
      }
      const held = fake.waiter;
      fake.waiter = null;
      if (!held) return;
      fake.suspended += 1;
      try { await held; } finally { fake.suspended -= 1; }
    }
    /** Adopt the other tab's generation, waiting when a witness holds the pass. */
    async synchronize() {
      await this.hold();
      this.epoch = fake.epoch;
    }
    /** Serve only an entry of the live generation, as the worker does before answering a read. */
    async get(key: string) {
      const entry = fake.entries.get(key);
      return entry?.epoch === this.epoch ? entry : undefined;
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
  }
  fake.Cache = FakeCache;
  return { setBenchmarkCache: vi.fn(), BenchmarkCache: FakeCache };
});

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

/** The two sections of one dataset leaderboard, under the key one live subscription covers. */
const BOARD = ["datasets", "owner", "apex", "leaderboard"] as const;
const SECTIONS = ["snapshot", "progress"] as const;

/** One counted section read; its first run fails when `failing` names it. */
function Section({ name, tab, failing }: { name: string; tab: string; failing: Set<string> }) {
  const result = useBenchmarkQuery({
    queryKey: [...BOARD, name],
    queryFn: async () => {
      byTab.set(`${tab}:${name}`, (byTab.get(`${tab}:${name}`) ?? 0) + 1);
      if (failing.delete(name)) throw Object.assign(new Error("down"), { status: 503 });
      return `data-${name}`;
    },
  });
  return <p>{`${tab}:${name}:${result.data ?? "loading"}`}</p>;
}

/** Both sections, subscribed once on their shared key as the leaderboard hook does. */
function Board({ tab, failing }: { tab: string; failing: Set<string> }) {
  useLiveSubjects(["leaderboard:apex"], BOARD);
  return <>{SECTIONS.map((name) => <Section key={name} name={name} tab={tab} failing={failing} />)}</>;
}

/** Two tabs sharing one BroadcastChannel, as the browser pairs them. */
class Tabs {
  static open: Tabs[] = [];
  onmessage: ((event: { data: Record<string, unknown> }) => void) | null = null;
  /** Register this tab so a post reaches the others. */
  constructor() {
    Tabs.open.push(this);
  }
  /** Deliver to every other tab, or record a post a closed channel would have thrown on. */
  postMessage(data: Record<string, unknown>) {
    if (fake.suspended > 0 && !data.identity && data.key === undefined) fake.wholeWhileSuspended += 1;
    if (!Tabs.open.includes(this)) {
      fake.postsAfterClose += 1;
      return;
    }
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

/** Mount the provider over a client of its own, around the page of every read unless told otherwise. */
function mount(page: (tab: string) => ReactNode = (tab) => <Page tab={tab} />) {
  const tab = `tab${++mounts}`;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const rendered = render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}>
        <BenchmarkCacheProvider>{page(tab)}</BenchmarkCacheProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );
  return { client, tab, ...rendered };
}

/** What a tab's cache port answers, reduced to the two operations a witness needs. */
type FreshPort = { open(): Promise<boolean>; get(key: string): Promise<CacheEntry | undefined> };

/** The port a newly loaded tab opens, over the same fixtures and identity scope. */
async function openedPort(): Promise<FreshPort> {
  const port = new (fake.Cache as new (scope: string) => FreshPort)(JSON.stringify(["owner", "contributor", false]));
  await port.open();
  return port;
}

/** Mount the provider over the one read a fresh tab asks the store for. */
function mountOne(queryKey: readonly unknown[], name: string) {
  const tab = `tab${++mounts}`;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}>
        <BenchmarkCacheProvider><Read queryKey={queryKey} name={name} tab={tab} /></BenchmarkCacheProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );
  return tab;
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
  fake.letThrough = 0;
  fake.postsAfterClose = 0;
  fake.suspended = 0;
  fake.wholeWhileSuspended = 0;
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

it("a local scope queued behind a remote whole pass does not re-read its key in the sending tab", async () => {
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

  // The whole pass already re-read every cacheable read here, so the key it must announce to the
  // other tabs is not read a second time in this one.
  expect(ranIn(tabA.tab, "leaderboard"), "RED-WITNESS whole replay read: the sending tab read the key once").toBe(1);
  expect(ranIn(tabA.tab, "detail"), "RED-WITNESS whole replay read: the sending tab read detail once").toBe(1);
  expect(ranIn(tabB.tab, "leaderboard"), "the receiving tab still reads the key twice").toBe(2);
});

it("a pre-write payload for the queued key is not served after the drain", async () => {
  const tabA = mount();
  await settled(tabA.tab);
  const tabB = mount();
  await settled(tabB.tab);
  calls.clear();

  let release = () => {};
  fake.waiter = new Promise<void>((done) => { release = done; });
  // Tab B's clear lets through, and the pass it broadcasts reaches tab A as a remote adopt, which
  // clears nothing — a suspended local pass would wipe the payload on release and hide the difference.
  fake.letThrough = 1;
  const opening = tabB.client.invalidateQueries({ queryKey: DETAIL, exact: true });
  // The broadcast crosses one microtask after the call returns, so wait for tab A to take the hold.
  await waitFor(() => expect(fake.waiter, "tab A adopted tab B's pass and is suspended in it").toBeNull());
  // The local write lands after that clear and names a key this tab does not hold.
  const localKey = tabA.client.invalidateQueries({ queryKey: UNMOUNTED, exact: true });
  // Tab B's whole pass reaches tab A as a queued remote whole request, behind the suspended pass.
  const whole = tabB.client.invalidateQueries({ predicate: (query) => query.queryKey[0] === "custom-benchmarks" });
  await act(async () => { await whole; });
  // A response from before that write, stored in the generation the suspended pass adopted.
  const key = hashKey(UNMOUNTED);
  fake.entries.set(key, { key, value: "pre-write", updatedAt: Date.now(), epoch: fake.epoch });

  await act(async () => { release(); await Promise.allSettled([opening, localKey, whole]); });

  // The port first: what a tab opening after the drain is served. The mount below cannot answer
  // this, because its own fetch stores the key and would then look like a servable payload.
  const fresh = await openedPort();
  expect(await fresh.get(key), "RED-WITNESS stale store: the pre-write payload is not servable at the live generation").toBeUndefined();

  // And the consequence a reader sees: a tab that opens after the drain still resolves its read.
  let tab = "";
  await act(async () => { tab = mountOne(UNMOUNTED, "exclusive"); });
  /** Which value the fresh tab shows for that key, or "none" while it has not resolved. */
  const shown = () => screen.queryByText(`${tab}:exclusive:pre-write`) ? "pre-write"
    : screen.queryByText(`${tab}:exclusive:data-exclusive`) ? "post-write" : "none";
  await waitFor(() => expect(shown(), "RED-WITNESS stale store: the fresh tab shows the post-write value").toBe("post-write"), { timeout: 3000 });
});

it("a tab that unmounts mid-pass posts nothing on its closed channel", async () => {
  const tabA = mount();
  await settled(tabA.tab);
  const tabB = mount();
  await settled(tabB.tab);
  calls.clear();

  let releaseAdopt = () => {};
  fake.waiter = new Promise<void>((done) => { releaseAdopt = done; });
  fake.letThrough = 1;
  const opening = tabB.client.invalidateQueries({ queryKey: DETAIL, exact: true });
  await waitFor(() => expect(fake.waiter).toBeNull());
  const localKey = tabA.client.invalidateQueries({ queryKey: UNMOUNTED, exact: true });
  const whole = tabB.client.invalidateQueries({ predicate: (query) => query.queryKey[0] === "custom-benchmarks" });
  await act(async () => { await whole; });

  // Hold the drain's own whole pass, take the tab away while it is in flight, then let it finish.
  let releaseDrain = () => {};
  fake.waiter = new Promise<void>((done) => { releaseDrain = done; });
  await act(async () => { releaseAdopt(); });
  await waitFor(() => expect(fake.waiter, "the drain's whole pass is held").toBeNull());
  tabA.unmount();
  await act(async () => { releaseDrain(); await Promise.allSettled([opening, localKey, whole]); });

  expect(fake.postsAfterClose, "RED-WITNESS closed channel: no post went out after the tab closed").toBe(0);
});

it("a remote whole pass with no local key queued keeps stored reads", async () => {
  const tabA = mount();
  await settled(tabA.tab);
  const tabB = mount();
  await settled(tabB.tab);
  calls.clear();

  let releaseAdopt = () => {};
  fake.waiter = new Promise<void>((done) => { releaseAdopt = done; });
  fake.letThrough = 1;
  const opening = tabB.client.invalidateQueries({ queryKey: DETAIL, exact: true });
  await waitFor(() => expect(fake.waiter).toBeNull());
  // No local scope this time: tab B's whole pass reaches tab A as a remote whole request alone, so
  // the drain has nothing of its own to announce and must adopt the sending tab's generation.
  const whole = tabB.client.invalidateQueries({ predicate: (query) => query.queryKey[0] === "custom-benchmarks" });
  await act(async () => { await whole; });
  const key = hashKey(UNMOUNTED);
  fake.entries.set(key, { key, value: "kept", updatedAt: Date.now(), epoch: fake.epoch });

  await act(async () => { releaseAdopt(); await Promise.allSettled([opening, whole]); });

  const fresh = await openedPort();
  expect(ranIn(tabA.tab, "dataset"), "RED-WITNESS adopt path: the queued whole pass re-read this tab").toBe(1);
  expect((await fresh.get(key))?.value, "RED-WITNESS adopt path: a stored read the drain did not name survived it").toBe("kept");
});

it("a whole local invalidation queued during a held pass clears and announces", /** A whole request parked behind a pass clears the store and reaches the peers. */ async () => {
  const tabA = mount();
  await settled(tabA.tab);
  const tabB = mount();
  await settled(tabB.tab);
  calls.clear();

  let releaseAdopt = () => {};
  fake.waiter = new Promise<void>(/** Resolve when the test releases the held pass. */ (done) => { releaseAdopt = done; });
  // Tab B's keyed pass lets its clear through, then reaches tab A as a remote adopt that clears
  // nothing — a held local pass would wipe the fixture and hide whether the drain cleared.
  fake.letThrough = 1;
  const opening = tabB.client.invalidateQueries({ queryKey: DETAIL, exact: true });
  await waitFor(/** Wait until tab A has taken the hold. */ () => expect(fake.waiter, "tab A adopted tab B's pass and is suspended in it").toBeNull());
  // Predicate-only, so the held pass parks a whole request that the drain then runs.
  const queued = tabA.client.invalidateQueries({ predicate: /** A predicate-only request names no key, so it parks a whole pass. */ (query) => query.queryKey[0] === "custom-benchmarks" });
  // A read this tab never mounts, stored in the generation the suspended pass adopted.
  const key = hashKey(UNMOUNTED);
  fake.entries.set(key, { key, value: "kept", updatedAt: Date.now(), epoch: fake.epoch });

  // A request that escaped the queue would do all its work here, while the pass is still held; a
  // parked one does nothing until the release below. The macrotask keeps the two phases disjoint.
  await act(/** Give a request that escaped the queue its window before the release. */ async () => { await new Promise(/** Wait one timer turn, so queued microtasks run first. */ (done) => setTimeout(done, 0)); });
  await act(/** Release the held pass and let the queue drain. */ async () => { releaseAdopt(); await Promise.allSettled([opening, queued]); });

  // `queued` resolves as soon as the request is parked, so the drain needs its own wait: the peer's
  // read is what shows the drain ran at all, and only then does the store say whether it cleared.
  await waitFor(/** Wait for the drain's whole announcement to reach the peer. */ () => expect(ranIn(tabB.tab, "dataset"), "RED-WITNESS whole local: the queued pass announced the whole invalidation").toBe(1));
  const fresh = await openedPort();
  expect(fake.wholeWhileSuspended, "RED-WITNESS whole local: the held pass parked the whole request").toBe(0);
  expect(await fresh.get(key), "RED-WITNESS whole local: the queued pass cleared the stored generation").toBeUndefined();
});

it("a heartbeat's retry of two failed sections keeps both results saved and tells no other tab", async () => {
  installFakeEventSource();
  /** Mount a tab showing the board, failing the first run of each named section. */
  const board = (...names: string[]) => {
    const failing = new Set(names);
    return mount((tab) => <LiveEventsProvider><Board tab={tab} failing={failing} /></LiveEventsProvider>);
  };
  const other = board();
  for (const name of SECTIONS) await screen.findByText(`${other.tab}:${name}:data-${name}`);
  fake.entries.clear();
  const failed = board(...SECTIONS);
  await waitFor(() => expect(failed.client.getQueryCache().findAll({ queryKey: BOARD }).map((query) => query.state.status))
    .toEqual(["error", "error"]));
  byTab.clear();

  await act(async () => { FakeSource.instances.filter((source) => !source.closed).at(-1)!.emit("heartbeat"); });
  for (const name of SECTIONS) await screen.findByText(`${failed.tab}:${name}:data-${name}`);
  await waitFor(() => expect(failed.client.isFetching()).toBe(0));

  expect({
    saved: [...fake.entries.keys()].sort(),
    otherTabReads: SECTIONS.map((name) => ranIn(other.tab, name)),
  }, "RED-WITNESS a retry keeps both recovered results saved and tells no other tab").toEqual({
    saved: SECTIONS.map((name) => hashKey([...BOARD, name])).sort(),
    otherTabReads: [0, 0],
  });
});
