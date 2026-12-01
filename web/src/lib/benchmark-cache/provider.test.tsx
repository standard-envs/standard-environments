import { QueryClient, QueryClientProvider, hashKey } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { IdentityProvider } from "@/lib/identity";
import { BenchmarkCacheProvider, useBenchmarkQuery } from "./provider";
import { BenchmarkFreshness } from "@/components/benchmark-freshness";
import type { CacheEntry } from "./protocol";
import type { ReactNode } from "react";
import * as leaderboard from "@/data/custom-benchmark-leaderboard";
import * as qa from "@/data/task-qa-client";
import { GroupPicker } from "@/components/task-qa/group-picker";
import type { EvidenceChoices } from "@/components/task-qa/evidence-selection";
import { ApiRequestError } from "@/data/client";
import { useLiveSubjects } from "@/lib/live-events";
import { FakeSource, installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";

const fake = vi.hoisted(() => ({ entries: new Map<string, CacheEntry>(), epoch: 1, changed: false, open: vi.fn(), clear: vi.fn(), get: vi.fn(), puts: vi.fn(), deletes: vi.fn() }));
vi.mock("./client", () => ({
  setBenchmarkCache: vi.fn(),
  BenchmarkCache: class {
    epoch = fake.epoch;
    /** Bind the fake cache to its verified identity scope. */
    constructor(readonly scope: string) {}
    /** Return the shared fake generation and consume its identity-change flag. */
    async open() { await fake.open(); this.epoch = fake.epoch; const changed = fake.changed; fake.changed = false; return changed; }
    /** Adopt the generation already advanced by the originating tab. */
    async synchronize() { this.epoch = fake.epoch; }
    /** Read a persisted fixture and record the lookup. */
    async get(key: string) { await fake.get(key); return fake.entries.get(key); }
    /** Persist a fixture only while its generation remains current. */
    async put(entry: CacheEntry) { await fake.puts(entry); if (entry.epoch === fake.epoch) fake.entries.set(entry.key, entry); }
    /** Remove one persisted fixture only while its generation remains current. */
    async delete(key: string, epoch = this.epoch) { await fake.deletes(key, epoch); if (epoch === fake.epoch) fake.entries.delete(key); }
    /** Drop saved fixtures and advance their generation. */
    async clear() { await fake.clear(); fake.entries.clear(); this.epoch = ++fake.epoch; }
    /** Mirror the production port cleanup boundary. */
    close() {}
  },
}));
const key = ["datasets", "owner", "apex", "leaderboard", "snapshot"];
const query = vi.fn<() => Promise<string>>();

/** Render persisted state and a real query refresh lifecycle. */
function Result() {
  const result = useBenchmarkQuery({ queryKey: key, queryFn: query });
  return <><p>{result.data ?? "No scores"}</p><BenchmarkFreshness query={result} /></>;
}

/** Supply the same authenticated layout boundary used by the app. */
function mount(children?: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const rendered = render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}><BenchmarkCacheProvider><Result />{children}</BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  return { client, ...rendered };
}

beforeEach(() => {
  fake.entries.clear(); fake.epoch = 1; fake.changed = false; vi.resetAllMocks();
  vi.stubGlobal("Worker", class {});
  vi.stubGlobal("BroadcastChannel", undefined);
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
  query.mockReset().mockResolvedValue("New scores");
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); Object.defineProperty(navigator, "locks", { configurable: true, value: undefined }); });

it("restores fresh scores after a remount without another API request", async () => {
  const first = mount();
  expect(await screen.findByText("New scores")).toBeInTheDocument();
  await waitFor(() => expect(fake.puts).toHaveBeenCalledTimes(1));
  first.unmount();
  mount();
  expect(await screen.findByText("New scores")).toBeInTheDocument();
  expect(query).toHaveBeenCalledTimes(1);
  expect(fake.get).toHaveBeenCalledTimes(2);
});

it("renders stale scores while refreshing and preserves them on network failure", async () => {
  fake.entries.set(hashKey(key), { key: hashKey(key), value: "Saved scores", epoch: 1, updatedAt: Date.now() - 31_000 });
  let reject!: (error: Error) => void;
  query.mockImplementation(() => new Promise((_, fail) => { reject = fail; }));
  mount();
  expect(await screen.findByText("Saved scores")).toBeInTheDocument();
  await waitFor(() => expect(query).toHaveBeenCalledTimes(1));
  await act(async () => reject(new Error("offline")));
  expect(await screen.findByRole("alert")).toHaveTextContent("offline Showing saved results.");
  expect(screen.getByText("Saved scores")).toBeInTheDocument();
  query.mockResolvedValue("Recovered scores");
  fireEvent.click(screen.getByRole("button", { name: "Refresh now" }));
  expect(await screen.findByText("Recovered scores")).toBeInTheDocument();
});

it("evicts private data on authorization failure without an automatic retry loop", async () => {
  fake.entries.set(hashKey(key), { key: hashKey(key), value: "Private scores", epoch: 1, updatedAt: Date.now() - 31_000 });
  query.mockRejectedValue(Object.assign(new Error("Forbidden"), { status: 403 }));
  mount();
  await waitFor(() => expect(fake.clear).toHaveBeenCalledTimes(1));
  expect(screen.queryByText("Private scores")).not.toBeInTheDocument();
  expect(fake.entries.size).toBe(0);
  expect(query).toHaveBeenCalledTimes(1);
});

it("invalidates persisted results and refetches in the new generation", async () => {
  const { client } = mount();
  await screen.findByText("New scores");
  query.mockResolvedValue("After regrade");
  await act(async () => { await client.invalidateQueries({ queryKey: key }); });
  expect(await screen.findByText("After regrade")).toBeInTheDocument();
  await waitFor(() => expect(fake.entries.get(hashKey(key))?.value).toBe("After regrade"));
  expect(fake.entries.get(hashKey(key))?.epoch).toBe(fake.epoch);
});

it("repeats invalidation when another mutation finishes during refresh", async () => {
  const { client } = mount();
  await screen.findByText("New scores");
  let finish!: (value: string) => void;
  query.mockImplementationOnce(() => new Promise<string>((resolve) => { finish = resolve; }));
  /** Finish a benchmark mutation and invalidate its dependent scores. */
  const mutation = () => client.getMutationCache().build(client, { mutationFn: async () => "saved", onSuccess: () => { void client.invalidateQueries({ queryKey: key }); } }).execute(undefined);
  await act(async () => { await mutation(); });
  await waitFor(() => expect(query).toHaveBeenCalledTimes(2));
  await act(async () => { await mutation(); });
  query.mockResolvedValue("Second mutation scores");
  await act(async () => { finish("First mutation scores"); });
  expect(await screen.findByText("Second mutation scores")).toBeInTheDocument();
  await waitFor(() => expect(fake.entries.get(hashKey(key))?.value).toBe("Second mutation scores"));
  expect(fake.clear).toHaveBeenCalledTimes(2);
});

/** Deliver broadcasts between separate query clients as browser tabs would. */
class TestChannel {
  static all: TestChannel[] = [];
  static sent = 0;
  onmessage?: (event: { data: unknown }) => void;
  /** Register this simulated tab in the shared broadcast bus. */
  constructor() { TestChannel.all.push(this); }
  /** Deliver a message asynchronously to the other simulated tabs. */
  postMessage(data: unknown) {
    TestChannel.sent += 1;
    for (const channel of TestChannel.all) if (channel !== this) setTimeout(() => channel.onmessage?.({ data }), 0);
  }
  /** Disconnect this simulated tab from future broadcasts. */
  close() { TestChannel.all = TestChannel.all.filter((channel) => channel !== this); }
}

// Separate QueryClients model tabs; their providers coordinate through the shared broadcast bus.
it("does not rebroadcast remote invalidations when two tabs invalidate together", async () => {
  TestChannel.all = []; TestChannel.sent = 0;
  vi.stubGlobal("BroadcastChannel", TestChannel);
  const first = mount(), second = mount();
  await screen.findAllByText("New scores");
  query.mockImplementation(async () => { await new Promise((resolve) => setTimeout(resolve, 10)); return "Updated scores"; });
  await act(async () => {
    await Promise.all([first.client.invalidateQueries({ queryKey: key }), second.client.invalidateQueries({ queryKey: key })]);
    await new Promise((resolve) => setTimeout(resolve, 100));
  });
  expect(TestChannel.sent).toBe(2);
  expect(fake.clear).toHaveBeenCalledTimes(2);
  expect(first.client.isFetching()).toBe(0);
  expect(second.client.isFetching()).toBe(0);
});

it("gives purged successful queries an error state and allows explicit recovery", async () => {
  TestChannel.all = []; TestChannel.sent = 0;
  vi.stubGlobal("BroadcastChannel", TestChannel);
  const { client } = mount();
  await screen.findByText("New scores");
  await act(async () => { TestChannel.all[0].onmessage?.({ data: { scope: JSON.stringify(["owner", "contributor", false]), purge: true } }); });
  await waitFor(() => expect(client.getQueryState(key)?.data).toBeUndefined());
  expect(client.getQueryState(key)?.status).toBe("error");
  expect(screen.getByRole("alert")).toHaveTextContent("access changed");
  fireEvent.click(screen.getByRole("button", { name: "Refresh now" }));
  expect(await screen.findByText("New scores")).toBeInTheDocument();
});


it("announces identity changes and blocks an older tab until its identity is reloaded", async () => {
  TestChannel.all = []; TestChannel.sent = 0;
  vi.stubGlobal("BroadcastChannel", TestChannel);
  fake.changed = true;
  const { client } = mount();
  await screen.findByText("New scores");
  expect(TestChannel.sent).toBe(1);
  await act(async () => { TestChannel.all[0].onmessage?.({ data: { scope: "another account", identity: true } }); });
  expect(await screen.findByRole("button", { name: "Reload" })).toBeInTheDocument();
  expect(screen.queryByText("New scores")).not.toBeInTheDocument();
  expect(client.getQueryData(key)).toBeUndefined();
  expect(query).toHaveBeenCalledTimes(1);
});

it("preserves benchmark snapshots when an unrelated mutation succeeds", async () => {
  const { client } = mount();
  await screen.findByText("New scores");
  await waitFor(() => expect(fake.entries.has(hashKey(key))).toBe(true));
  const mutation = client.getMutationCache().build(client, {
    mutationFn: async () => "saved chat",
    onSuccess: () => client.invalidateQueries({ queryKey: ["task-qa", "history"] }),
  });
  await act(async () => { await mutation.execute(undefined); });
  expect(fake.clear).not.toHaveBeenCalled();
  expect(fake.entries.has(hashKey(key))).toBe(true);
  expect(query).toHaveBeenCalledTimes(1);
});

it("invalidates persisted benchmark results even when their queries are absent from memory", async () => {
  const { client } = mount();
  await screen.findByText("New scores");
  const absentKey = ["custom-benchmarks", "owner", "private", "leaderboard"];
  fake.entries.set(hashKey(absentKey), { key: hashKey(absentKey), value: "Old private scores", epoch: fake.epoch, updatedAt: Date.now() });
  expect(client.getQueryState(absentKey)).toBeUndefined();
  await act(async () => { await client.invalidateQueries({ queryKey: absentKey }); });
  await waitFor(() => expect(fake.entries.has(hashKey(absentKey))).toBe(false));
  expect(fake.clear).toHaveBeenCalledTimes(1);
});


it("restores the query client's invalidation method when the provider unmounts", async () => {
  const { client, unmount } = mount();
  await screen.findByText("New scores");
  expect(client.invalidateQueries).not.toBe(QueryClient.prototype.invalidateQueries);
  unmount();
  expect(client.invalidateQueries).toBe(QueryClient.prototype.invalidateQueries);
});


it("purges only a missing comparison result while preserving group recovery data across tabs", async () => {
  TestChannel.all = []; TestChannel.sent = 0;
  vi.stubGlobal("BroadcastChannel", TestChannel);
  const first = mount(), second = mount();
  await screen.findAllByText("New scores");
  const summaryKey = ["custom-benchmarks", "owner", "private", "leaderboard", "groups-summary"];
  const unrelatedKey = ["datasets", "owner", "other", "leaderboard", "snapshot"];
  for (const client of [first.client, second.client]) {
    client.setQueryData(summaryKey, { groups: [{ group_id: "available", name: "Available group" }] });
    client.setQueryData(unrelatedKey, "Unrelated scores");
  }
  query.mockRejectedValueOnce(Object.assign(new Error("Comparison partition not found"), { status: 404 }));
  await act(async () => { await first.client.refetchQueries({ queryKey: key }); });
  await waitFor(() => expect(second.client.getQueryData(key)).toBeUndefined());
  for (const client of [first.client, second.client]) {
    expect(client.getQueryData(key)).toBeUndefined();
    expect(client.getQueryState(key)?.status).toBe("error");
    expect(client.getQueryData(summaryKey)).toEqual({ groups: [{ group_id: "available", name: "Available group" }] });
    expect(client.getQueryData(unrelatedKey)).toBe("Unrelated scores");
  }
  await act(async () => { await first.client.refetchQueries({ queryKey: key }); });
  expect(first.client.getQueryData(key)).toBe("New scores");
});


it("refreshes benchmark queries when its retained cache client has already closed", async () => {
  const warning = vi.spyOn(console, "warn").mockImplementation(() => {});
  const { client } = mount();
  await screen.findByText("New scores");
  fake.clear.mockRejectedValue(new Error("Browser cache closed: private payload"));
  query.mockResolvedValue("Scores after cache failure");
  await act(async () => { await client.invalidateQueries({ queryKey: key }); });
  expect(await screen.findByText("Scores after cache failure")).toBeInTheDocument();
  expect(warning).toHaveBeenCalledWith("Benchmark browser cache unavailable; using memory cache.");
  query.mockResolvedValue("Scores after another refresh");
  await act(async () => { await client.invalidateQueries({ queryKey: key }); });
  expect(await screen.findByText("Scores after another refresh")).toBeInTheDocument();
  expect(fake.clear).toHaveBeenCalledTimes(1);
});

it("purges displayed private data when storage becomes unavailable", async () => {
  vi.spyOn(console, "warn").mockImplementation(() => {});
  const { client } = mount();
  await screen.findByText("New scores");
  const otherKey = ["custom-benchmarks", "owner", "private"];
  client.setQueryData(otherKey, "Private benchmark");
  fake.clear.mockRejectedValue(new Error("Browser cache closed"));
  query.mockRejectedValue(Object.assign(new Error("Forbidden"), { status: 403 }));
  await act(async () => { await client.refetchQueries({ queryKey: key }); });
  await waitFor(() => expect(client.getQueryData(otherKey)).toBeUndefined());
  expect(client.getQueryData(key)).toBeUndefined();
  client.setQueryData(otherKey, "Another private benchmark");
  await act(async () => { await client.refetchQueries({ queryKey: key }); });
  await waitFor(() => expect(client.getQueryData(otherKey)).toBeUndefined());
});

it("logs safe constant diagnostics for failed snapshot restores and writes", async () => {
  const warning = vi.spyOn(console, "warn").mockImplementation(() => {});
  fake.get.mockRejectedValue(new Error("private snapshot contents"));
  fake.puts.mockRejectedValue(new Error("private snapshot contents"));
  mount();
  expect(await screen.findByText("New scores")).toBeInTheDocument();
  await waitFor(() => expect(warning).toHaveBeenCalledWith("Benchmark browser cache write failed."));
  expect(warning).toHaveBeenCalledWith("Benchmark browser cache restore failed.");
  expect(JSON.stringify(warning.mock.calls)).not.toContain("private snapshot contents");
});

it.each([401, 403, 404])("purges saved benchmark data after an uncached members request returns %s", async (status) => {
  TestChannel.all = []; TestChannel.sent = 0;
  vi.stubGlobal("BroadcastChannel", TestChannel);
  const first = mount(), second = mount();
  await screen.findAllByText("New scores");
  const detail = ["custom-benchmarks", "owner", "private"];
  const scores = [...detail, "leaderboard", "group", "partition", 1, 0];
  const unrelated = ["custom-benchmarks", "owner", "other"];
  for (const client of [first.client, second.client]) {
    client.setQueryData(detail, "Private detail");
    client.setQueryData(scores, "Private scores");
    client.setQueryData(unrelated, "Other detail");
  }
  fake.entries.set(hashKey(detail), { key: hashKey(detail), value: "Private detail", epoch: fake.epoch, updatedAt: Date.now() });
  await act(async () => {
    await expect(first.client.fetchQuery({
      queryKey: [...detail, "members"],
      queryFn: async () => { throw Object.assign(new Error("Access denied"), { status }); },
    })).rejects.toThrow("Access denied");
  });
  await waitFor(() => expect(second.client.getQueryData(detail)).toBeUndefined());
  for (const client of [first.client, second.client]) {
    expect(client.getQueryData(detail)).toBeUndefined();
    expect(client.getQueryData(scores)).toBeUndefined();
    if (status === 404) expect(client.getQueryData(unrelated)).toBe("Other detail");
  }
  expect(fake.entries.size).toBe(0);
});

it("purges the whole benchmark in every tab after its own detail read returns 404", async () => {
  TestChannel.all = []; TestChannel.sent = 0;
  vi.stubGlobal("BroadcastChannel", TestChannel);
  const first = mount(), second = mount();
  await screen.findAllByText("New scores");
  const detail = ["custom-benchmarks", "owner", "private"];
  const members = [...detail, "members"];
  const scores = [...detail, "leaderboard", "group", "partition", 1, 0];
  const unrelated = ["custom-benchmarks", "owner", "other"];
  for (const client of [first.client, second.client]) {
    client.setQueryData(members, "Private members");
    client.setQueryData(scores, "Private scores");
    client.setQueryData(unrelated, "Other detail");
  }
  await act(async () => {
    await expect(first.client.fetchQuery({
      queryKey: detail,
      queryFn: async () => { throw Object.assign(new Error("Not found"), { status: 404 }); },
    })).rejects.toThrow("Not found");
  });
  await waitFor(() => expect(second.client.getQueryData(members)).toBeUndefined());
  for (const client of [first.client, second.client]) {
    expect(client.getQueryData(members)).toBeUndefined();
    expect(client.getQueryData(scores)).toBeUndefined();
    expect(client.getQueryData(unrelated)).toBe("Other detail");
  }
});

it.each(["available", "no-worker", "no-locks", "open-failure"])("clears all in-memory benchmark data after access loss with %s storage", async (storage) => {
  vi.spyOn(console, "warn").mockImplementation(() => {});
  if (storage === "no-worker") vi.stubGlobal("Worker", undefined);
  if (storage === "no-locks") Object.defineProperty(navigator, "locks", { configurable: true, value: undefined });
  if (storage === "open-failure") fake.open.mockRejectedValue(new Error("Storage unavailable"));
  const { client } = mount();
  await screen.findByText("New scores");
  const detail = ["custom-benchmarks", "owner", "private"];
  const privateKeys = [detail, [...detail, "members"], [...detail, "rounds"], [...detail, "leaderboard", "settings"]];
  for (const status of [401, 403]) {
    for (const privateKey of privateKeys) client.setQueryData(privateKey, "Revoked private data");
    client.setQueryData(["unrelated", "query"], "Unrelated data");
    query.mockRejectedValue(Object.assign(new Error("Access denied"), { status }));
    await act(async () => { await client.refetchQueries({ queryKey: key }); });
    await waitFor(() => {
      for (const privateKey of privateKeys) expect(client.getQueryData(privateKey)).toBeUndefined();
    });
    expect(client.getQueryData(["unrelated", "query"])).toBe("Unrelated data");
  }
});


it("refreshes private QA inventory after another tab edits the active group without replacing retained evidence", async () => {
  TestChannel.all = []; TestChannel.sent = 0;
  vi.stubGlobal("BroadcastChannel", TestChannel);
  localStorage.clear(); window.history.replaceState(null, "", "/");
  const groupId = "11111111-1111-4111-8111-111111111111";
  const group: leaderboard.ComparisonGroup = { group_id: groupId, name: "Shared", legacy: false, unavailable: false, task_ids: ["task"], run_group_ids: null, task_version_from: 1, task_version_to: 1, harness_versions: {}, task_versions: "combine", harnesses: "combine", harness_version_mode: "combine" };
  const summary = vi.spyOn(leaderboard, "fetchLeaderboardGroupsSummary").mockResolvedValue({ archived: false, groups: [group] });
  const execution = { run_id: "run", job_id: "job", task_id: "task", task_name: "Task", trial_id: "trial", model: "model", harness: "codex", version: "1", status: "succeeded", created_at: "2026-10-17T00:00:00Z" };
  const choices: EvidenceChoices = { groups: [{ id: groupId, name: "Shared", unavailable: false, choices: [0] }], executions: [execution] };
  const inventory = vi.spyOn(qa, "qaRequest").mockResolvedValue(choices);
  const draft: qa.QaContext = { group_ids: ["run"], task_ids: ["task"], job_ids: [], selected_jobs: { run: ["job"] }, trial_ids: ["trial"], analysis_ids: [], editable_paths: [], evidence_filter: { comparison_id: groupId, model: "", harness: "", version: "", run_id: "" } };
  const onChange = vi.fn();
  const first = mount();
  mount(<GroupPicker benchmarkId="private" draft={draft} onChange={onChange} />);
  await screen.findByLabelText("Evidence group");
  expect(inventory).toHaveBeenCalledTimes(1);
  summary.mockResolvedValue({ archived: false, groups: [{ ...group, run_group_ids: ["replacement"] }] });
  inventory.mockResolvedValue({ ...choices, executions: [{ ...execution, run_id: "replacement", trial_id: "replacement-trial" }] });
  await act(async () => { await first.client.invalidateQueries({ queryKey: ["custom-benchmarks", "owner", "private", "leaderboard"] }); });
  await waitFor(() => expect(inventory).toHaveBeenCalledTimes(2));
  expect(await screen.findByRole("option", { name: "Shared (retained evidence)" })).toBeInTheDocument();
  expect(onChange).not.toHaveBeenCalled();
  expect([...fake.entries.keys()].some((entry) => entry.includes("task-qa-evidence-choices"))).toBe(false);
});

it("refreshes only model-group owner reads without clearing or refetching Standard snapshots", /** Preserve Standard cache entries during model-group refreshes. */ async () => {
  const modelKey = ["custom-benchmarks", "owner", "benchmark", "leaderboard", "model-groups", "custom"];
  const readModels = vi.fn().mockResolvedValue("Model scores");
  /** Read the dedicated aggregate inside the same browser cache provider as Standard. */
  function ModelResult() {
    const result = useBenchmarkQuery({ queryKey: [...modelKey, "page"], queryFn: readModels });
    return <p>{result.data ?? "No model scores"}</p>;
  }
  const { client } = mount(<ModelResult />);
  await screen.findByText("Model scores"); await screen.findByText("New scores");
  await waitFor(/** Wait for the Standard snapshot to persist. */ () => expect(fake.entries.has(hashKey(key))).toBe(true));
  readModels.mockResolvedValue("Updated model scores");
  await act(/** Deliver invalidation to the mounted model-group query. */ async () => { await client.invalidateQueries({ queryKey: modelKey }); });
  expect(await screen.findByText("Updated model scores")).toBeInTheDocument();
  expect(readModels).toHaveBeenCalledTimes(2); expect(query).toHaveBeenCalledOnce();
  expect(fake.clear).not.toHaveBeenCalled(); expect(fake.entries.get(hashKey(key))?.value).toBe("New scores");
  expect(fake.entries.has(hashKey([...modelKey, "page"]))).toBe(false);
});

/** A refused read and an answered one that one live subject re-reads, showing the answered one. */
function Siblings({ refused, answered }: { refused: () => Promise<string>; answered: () => Promise<string> }) {
  useLiveSubjects(["leaderboard:apex"], ["datasets", "owner", "apex"]);
  useBenchmarkQuery({ queryKey: ["datasets", "owner", "apex", "refused"], queryFn: refused });
  const result = useBenchmarkQuery({ queryKey: ["datasets", "owner", "apex", "sibling"], queryFn: answered });
  return <p>{result.data ?? result.error?.message ?? "Loading"}</p>;
}

it("asks a read the purge cleared again on a heartbeat, and never the read the API refused", async () => {
  installFakeEventSource();
  let refuse!: (error: Error) => void;
  const refused = vi.fn(() => new Promise<string>((_, reject) => { refuse = reject; }));
  const answered = vi.fn(async () => "Sibling scores");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<LiveQueryProvider client={client}><IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}><BenchmarkCacheProvider><Siblings refused={refused} answered={answered} /></BenchmarkCacheProvider></IdentityProvider></LiveQueryProvider>);
  expect(await screen.findByText("Sibling scores")).toBeInTheDocument();
  await waitFor(() => expect(refused).toHaveBeenCalledTimes(1));
  await act(async () => refuse(new ApiRequestError("forbidden", 403)));
  expect(await screen.findByText("Benchmark access changed. Refresh to check access.")).toBeInTheDocument();

  await act(async () => { FakeSource.instances.at(-1)!.emit("heartbeat"); });

  await waitFor(() => expect(answered, "RED-WITNESS a purged read is asked again").toHaveBeenCalledTimes(2));
  expect(await screen.findByText("Sibling scores")).toBeInTheDocument();
  expect(refused, "RED-WITNESS the refused read is left alone").toHaveBeenCalledTimes(1);
});

it("does not persist a Building leaderboard response in the browser cache", async () => {
  const buildingQuery = vi.fn(async () => ({ items: [], total: 0, building: true }));
  /** Render a cacheable leaderboard snapshot query that answers Building. */
  function BuildingSnapshot() {
    const result = useBenchmarkQuery({ queryKey: key, queryFn: buildingQuery });
    return <p>{result.data?.building ? "Building" : "Ready"}</p>;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}><BenchmarkCacheProvider><BuildingSnapshot /></BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  expect(await screen.findByText("Building")).toBeInTheDocument();
  expect(fake.entries.has(hashKey(key))).toBe(false);
});

it("evicts a previously persisted snapshot when a Building response arrives so remount does not restore stale rows", async () => {
  const otherKey = ["datasets", "owner", "other", "leaderboard", "snapshot"];
  fake.entries.set(hashKey(key), { key: hashKey(key), value: { items: ["old"], total: 1, building: false }, epoch: 1, updatedAt: Date.now() - 31_000 });
  fake.entries.set(hashKey(otherKey), { key: hashKey(otherKey), value: { items: ["keep"], total: 1, building: false }, epoch: 1, updatedAt: Date.now() });
  const buildingQuery = vi.fn(async () => ({ items: [], total: 0, building: true }));
  /** Render a cacheable snapshot that transitions from a cached board to Building. */
  function BuildingSnapshot() {
    const result = useBenchmarkQuery({ queryKey: key, queryFn: buildingQuery });
    if (!result.data) return <p>Loading</p>;
    return <p>{result.data.building ? "Building" : `Rows:${result.data.total}`}</p>;
  }
  const firstClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const first = render(<QueryClientProvider client={firstClient}><IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}><BenchmarkCacheProvider><BuildingSnapshot /></BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  expect(await screen.findByText("Building")).toBeInTheDocument();
  await waitFor(() => expect(fake.entries.has(hashKey(key))).toBe(false));
  expect(fake.deletes).toHaveBeenCalledWith(hashKey(key), 1);
  expect(fake.clear).not.toHaveBeenCalled();
  expect(fake.entries.has(hashKey(otherKey))).toBe(true);
  first.unmount();

  const secondClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={secondClient}><IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}><BenchmarkCacheProvider><BuildingSnapshot /></BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  expect(await screen.findByText("Building")).toBeInTheDocument();
  expect(screen.queryByText("Rows:1")).not.toBeInTheDocument();
  expect(buildingQuery).toHaveBeenCalledTimes(2);
});

it("evicts the paired completed snapshot when a dataset progress read answers Building", async () => {
  const progressKey = ["datasets", "owner", "apex", "leaderboard", "progress", 0, 20, 0, null];
  const otherKey = ["datasets", "owner", "other", "leaderboard", "snapshot"];
  fake.entries.set(hashKey(key), { key: hashKey(key), value: { items: ["old"], total: 1, building: false }, epoch: 1, updatedAt: Date.now() });
  fake.entries.set(hashKey(progressKey), { key: hashKey(progressKey), value: { items: [], total: 0, building: false }, epoch: 1, updatedAt: Date.now() - 31_000 });
  fake.entries.set(hashKey(otherKey), { key: hashKey(otherKey), value: { items: ["keep"], total: 1, building: false }, epoch: 1, updatedAt: Date.now() });
  const progressQuery = vi.fn(async () => ({ items: [], total: 0, building: true }));
  /** Render a dataset progress query whose refresh transitions to Building. */
  function BuildingProgress() {
    const result = useBenchmarkQuery({ queryKey: progressKey, queryFn: progressQuery });
    return <p>{result.data?.building ? "Building" : "Ready"}</p>;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}><BenchmarkCacheProvider><BuildingProgress /></BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  expect(await screen.findByText("Building")).toBeInTheDocument();
  await waitFor(() => expect(fake.entries.has(hashKey(key))).toBe(false));
  expect(fake.entries.has(hashKey(progressKey))).toBe(false);
  expect(fake.entries.has(hashKey(otherKey))).toBe(true);
  expect(fake.clear).not.toHaveBeenCalled();
});

it("disables browser cache restoration when evicting a stale entry after Building fails", async () => {
  const warning = vi.spyOn(console, "warn").mockImplementation(() => {});
  fake.entries.set(hashKey(key), { key: hashKey(key), value: { items: ["old"], total: 1, building: false }, epoch: 1, updatedAt: Date.now() - 31_000 });
  fake.deletes.mockRejectedValue(new Error("Delete transaction aborted"));
  const buildingQuery = vi.fn(async () => ({ items: [], total: 0, building: true }));
  /** Render a cacheable snapshot query whose eviction fails when Building arrives. */
  function BuildingSnapshot({ show }: { show: boolean }) {
    return show ? <InnerBuildingSnapshot /> : <p>Hidden</p>;
  }
  /** Mount the snapshot query inside the persistent provider so remount uses the disabled cache. */
  function InnerBuildingSnapshot() {
    const result = useBenchmarkQuery({ queryKey: key, queryFn: buildingQuery });
    if (!result.data) return <p>Loading</p>;
    return <p>{result.data.building ? "Building" : `Rows:${result.data.total}`}</p>;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}><BenchmarkCacheProvider><BuildingSnapshot show /></BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  expect(await screen.findByText("Building")).toBeInTheDocument();
  await waitFor(() => expect(warning).toHaveBeenCalledWith("Benchmark browser cache unavailable; using memory cache."));
  // Even though the old entry survived in IndexedDB, remounting within the layout does not restore it.
  client.removeQueries({ queryKey: key });
  view.rerender(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}><BenchmarkCacheProvider><BuildingSnapshot show={false} /></BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  fake.get.mockClear();
  view.rerender(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "owner", role: "contributor", displayName: "Owner", canReview: false }}><BenchmarkCacheProvider><BuildingSnapshot show /></BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  expect(await screen.findByText("Building")).toBeInTheDocument();
  expect(fake.get).not.toHaveBeenCalled();
});
