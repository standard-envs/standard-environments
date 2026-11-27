import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { IdentityProvider } from "@/lib/identity";
import { BenchmarkCacheProvider, useBenchmarkQuery } from "./provider";
import type { CacheEntry } from "./protocol";

/** Three cacheable reads of one page, none a prefix of another. */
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
    /** Adopt the other tab's generation, waiting when a witness holds the pass. */
    async synchronize() {
      const held = fake.waiter;
      if (held) await held;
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
      fake.entries.clear();
      this.epoch = ++fake.epoch;
    }
    /** Mirror the production port cleanup boundary. */
    close() {}
  },
}));

const calls = new Map<string, number>();

/** One counted cacheable read. */
function Read({ queryKey, name }: { queryKey: readonly unknown[]; name: string }) {
  const result = useBenchmarkQuery({
    queryKey,
    queryFn: async () => {
      calls.set(name, (calls.get(name) ?? 0) + 1);
      return `data-${name}`;
    },
  });
  return <p>{`${name}:${result.data ?? "loading"}`}</p>;
}

/** The page: every read above. */
function Page() {
  return <>{READS.map((read) => <Read key={read.name} queryKey={read.key} name={read.name} />)}</>;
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
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const rendered = render(
    <QueryClientProvider client={client}>
      <IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}>
        <BenchmarkCacheProvider><Page /></BenchmarkCacheProvider>
      </IdentityProvider>
    </QueryClientProvider>,
  );
  return { client, ...rendered };
}

/** Wait for every read to land once, then forget those calls. */
async function settled(): Promise<void> {
  await screen.findByText("dataset:data-dataset");
  calls.clear();
}

/** How many times one read ran. */
function ran(name: string): number {
  return calls.get(name) ?? 0;
}

beforeEach(() => {
  fake.entries.clear();
  fake.epoch = 1;
  fake.waiter = null;
  calls.clear();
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
  const { client } = mount();
  await settled();

  await act(async () => { await client.invalidateQueries({ queryKey: LEADERBOARD, exact: true }); });

  expect(ran("leaderboard"), "RED-WITNESS keyed invalidation: the named read refetched once").toBe(1);
  expect(ran("detail"), "RED-WITNESS keyed invalidation: the detail read stayed put").toBe(0);
  expect(ran("dataset"), "RED-WITNESS keyed invalidation: the dataset read stayed put").toBe(0);
});

it("two scoped events during one pass refetch both reads and nothing else", async () => {
  const { client } = mount();
  await settled();
  let release = () => {};
  fake.waiter = new Promise<void>((done) => { release = done; });

  const first = client.invalidateQueries({ queryKey: DETAIL, exact: true });
  const second = client.invalidateQueries({ queryKey: DATASET, exact: true });
  await act(async () => { release(); await Promise.allSettled([first, second]); });

  expect(ran("detail"), "RED-WITNESS queued scopes: the first scope refetched").toBe(1);
  expect(ran("dataset"), "RED-WITNESS queued scopes: the second scope refetched").toBe(1);
  expect(ran("leaderboard"), "RED-WITNESS queued scopes: the unnamed read stayed put").toBe(0);
});

it("a scoped local invalidation makes the other tab refetch only that read", async () => {
  // Tab A holds every read; tab B mounts the same page, and a keyed local pass reaches it.
  const tabA = mount();
  await settled();
  mount();
  await settled();
  calls.clear();

  await act(async () => { await tabA.client.invalidateQueries({ queryKey: DATASET, exact: true }); });
  await waitFor(() => expect(ran("dataset")).toBeGreaterThanOrEqual(1));

  expect(ran("detail")).toBe(0);
  expect(ran("leaderboard")).toBe(0);
});

it("a tab holding no matching read still broadcasts the key the other tab holds", async () => {
  // Tab A is another page: it holds none of the three reads this test counts.
  const tabA = mountEmpty();
  await screen.findByText("empty");
  mount();
  await settled();
  calls.clear();

  await act(async () => { await tabA.client.invalidateQueries({ queryKey: LEADERBOARD, exact: true }); });

  await waitFor(() => expect(ran("leaderboard"), "RED-WITNESS cross-tab key: the other tab refetched the keyed read").toBe(1));
  expect(ran("detail"), "RED-WITNESS cross-tab key: the detail read stayed put").toBe(0);
  expect(ran("dataset"), "RED-WITNESS cross-tab key: the dataset read stayed put").toBe(0);
});

it("a predicate invalidation still refetches every cacheable read", async () => {
  const { client } = mount();
  await settled();

  await act(async () => {
    await client.invalidateQueries({ predicate: (query) => query.queryKey[0] === "custom-benchmarks" });
  });

  expect(ran("detail")).toBe(1);
  expect(ran("leaderboard")).toBe(1);
  expect(ran("dataset")).toBe(1);
});
