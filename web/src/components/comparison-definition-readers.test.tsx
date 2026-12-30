import { focusManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { BenchmarkAnalyze } from "./benchmark-analyze";
import { CustomBenchmarkLeaderboard } from "./custom-benchmark-leaderboard";
import { useLeaderboardComparison } from "./leaderboard-group-bar";
import { ModelGroupsLeaderboard } from "./leaderboard-model-groups";
import { API_BASE_URL } from "@/lib/api-base";
import { useBenchmarkQuery } from "@/lib/benchmark-query";
import { IdentityProvider } from "@/lib/identity";
import { LiveEventsProvider, useLiveSubjects } from "@/lib/live-events";
import { FakeSource, installFakeEventSource, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";
import standardPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import standardGroups from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { modelGroupKey } from "@/data/leaderboard-model-groups";
import { ID, page, row, saved, settings } from "./leaderboard-model-groups.test-support";

const ports = vi.hoisted(() => ({
  replica: undefined as unknown,
}));

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(window.location.search),
  useRouter: () => ({ replace: (url: string) => window.history.replaceState(null, "", url) }),
}));

/** Drive stored Standard pages through the same Zero subscription boundary as production. */
vi.mock("@/lib/zero-reads", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/lib/zero-reads")>();
  return {
    ...original,
    useZeroReadClient: /** Deliver the test's connected replica when the scene needs one. */ () => ports.replica,
    zeroReadQueries: {
      ...original.zeroReadQueries,
      leaderboards: {
        ...original.zeroReadQueries.leaderboards,
        page: /** Hand the page selection directly to the replica test port. */ (args: unknown) => args,
      },
    },
  };
});

const VIEWER = "viewer-account";
const OTHER_VIEWER = "other-account";
const OTHER_OWNER = "99999999-9999-4999-8999-999999999999";
const PRIVATE_SUBJECT = `comparison_definition:${ID}:${VIEWER}`;
const PUBLIC_SUBJECT = `comparison_definition:${ID}`;
const GROUPS_SUBJECT = `benchmark_groups:${ID}`;
const LEADERBOARD_SUBJECT = `leaderboard:${ID}`;
const UNRELATED_PATH = `/datasets/${OTHER_OWNER}/leaderboard/snapshot`;
const EMPTY_SETTINGS = settings({ settings_id: null, groups: [], task_ids: [], task_count: 0, version: "empty" });
const BOARD_STATUS = {
  board_id: "11111111-1111-4111-8111-111111111111", judge_board_id: null,
  computed_at: "2026-11-27T12:00:00+00:00", scores_updating: false, scores_stale: false,
  regrades: { regraded: 0, graded: 0 }, replicated: false, building: true,
};

type RequestRecord = { path: string; method: string };
type OwnerKind = "custom" | "dataset";

/** Return a JSON response with the requested HTTP status. */
function jsonResponse(value: unknown, status = 200): Response {
  return new Response(JSON.stringify(value), { status, headers: { "content-type": "application/json" } });
}

/** Project a settings fixture to the fields the summary endpoint stores. */
function summaryOf(value: ReturnType<typeof settings>) {
  const { settings_id, version, task_ids, groups, archived, editable, unavailable, task_count } = value;
  return { settings_id, version, task_ids, groups, archived, editable, unavailable, task_count };
}

/** Mount readers with the authenticated cache and the real live-event provider. */
function mountCacheReaders(readers: ReactNode, viewer = VIEWER) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const identity = { userId: viewer, role: "contributor" as const, displayName: "Viewer", canReview: false };
  installFakeEventSource();
  return { client, ...render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={identity}>
    <LiveEventsProvider>{readers}</LiveEventsProvider>
  </IdentityProvider></QueryClientProvider>) };
}

/** Keep a Standard summary and an unrelated cacheable read mounted together. */
function StandardCacheReaders() {
  useLeaderboardComparison({ benchmarkId: ID, ownerKind: "custom", devUserId: VIEWER });
  useBenchmarkQuery({
    queryKey: ["datasets", VIEWER, OTHER_OWNER, "leaderboard", "snapshot"],
    queryFn: /** Read a separate dataset's snapshot through the cache wrapper. */ async ({ signal }) =>
      (await fetch(UNRELATED_PATH, { signal })).text(),
  });
  return null;
}

/** Mount the real readers with a query client, authenticated cache provider and controllable HTTP state. */
function mountReaders({
  initialSettings = settings(), viewer = VIEWER, ownerKind = "custom" as OwnerKind,
  audience = "custom" as "custom" | "public", includeAnalyze = false, pageBuilding = false, initialPageReady, holdSettingsRead,
}: {
  initialSettings?: ReturnType<typeof settings>;
  viewer?: string;
  ownerKind?: OwnerKind;
  audience?: "custom" | "public";
  includeAnalyze?: boolean;
  pageBuilding?: boolean;
  initialPageReady?: Promise<void>;
  holdSettingsRead?: (kind: "summary" | "settings") => Promise<void> | undefined;
} = {}) {
  let currentSettings = initialSettings;
  let currentPage: Record<string, unknown> = pageBuilding ? { ...page(), building: true } : page();
  let revoked = false;
  const requests: RequestRecord[] = [];
  /** Answer API reads using production-shaped comparison fixtures. */
  const fetcher = async (input: RequestInfo | URL, init?: RequestInit) => {
    const target = typeof input === "string" ? new URL(input, "http://localhost")
      : input instanceof URL ? input : new URL(input.url);
    const path = target.pathname;
    const method = init?.method ?? "GET";
    requests.push({ path, method });
    if (path.endsWith("/leaderboard/model-groups/default")) {
      const settingsIds = currentSettings.settings_id ? { [audience]: currentSettings.settings_id } : {};
      return jsonResponse({ audience: currentSettings.settings_id ? audience : null, settings_ids: settingsIds });
    }
    if (path.endsWith("/leaderboard/model-groups/summary")) {
      const answer = revoked ? jsonResponse({ detail: "Access revoked" }, 404) : jsonResponse(summaryOf(currentSettings));
      if (holdSettingsRead) await holdSettingsRead("summary");
      return answer;
    }
    if (path.endsWith("/leaderboard/model-groups/settings")) {
      const answer = revoked ? jsonResponse({ detail: "Access revoked" }, 403) : jsonResponse(currentSettings);
      if (holdSettingsRead) await holdSettingsRead("settings");
      return answer;
    }
    if (path.endsWith("/leaderboard/model-groups")) {
      if (initialPageReady) await initialPageReady;
      return revoked ? jsonResponse({ detail: "Access revoked" }, 403) : jsonResponse(currentPage);
    }
    if (path.endsWith("/leaderboard/groups/summary")) return jsonResponse({ archived: false, groups: [] });
    if (path.endsWith("/leaderboard/groups")) {
      return jsonResponse({ version: "v1", archived: false, groups: [], tasks: [], run_groups: [], task_versions: [], harness_versions: {} });
    }
    if (path.endsWith("/analyze/status")) return jsonResponse(BOARD_STATUS);
    if (path.endsWith("/leaderboard")) return jsonResponse(page());
    return jsonResponse({});
  };
  vi.stubGlobal("fetch", fetcher);
  const openingAudience = initialSettings.settings_id ? audience : null;
  localStorage.setItem(`ge.leaderboard-grouping:${viewer}:${ownerKind}:${ID}`, JSON.stringify({ mode: "models", opening: JSON.stringify([openingAudience, initialSettings.settings_id ?? null]) }));
  if (audience === "public") window.history.replaceState(null, "", "/?leaderboard_models_audience=public");
  const readers = <>
    <ModelGroupsLeaderboard benchmarkId={ID} devUserId={viewer} ownerKind={ownerKind} openingAudience={audience} />
    {includeAnalyze ? <BenchmarkAnalyze source={{ kind: ownerKind, id: ID }} /> : null}
  </>;
  return {
    ...mountCacheReaders(readers, viewer), requests,
    /** Change the server's next summary and settings answers. */ setSettings(value: ReturnType<typeof settings>) { currentSettings = value; },
    /** Change the server's next aggregate page answer. */ setPage(value: Record<string, unknown>) { currentPage = value; },
    /** Refuse following reads as a revoked recipient. */ revoke() { revoked = true; },
  };
}

/** Count GETs to one model-group endpoint on the current owner. */
function modelReads(harness: ReturnType<typeof mountReaders>, suffix: "summary" | "settings" | "page"): number {
  const endpoint = suffix === "page" ? "/leaderboard/model-groups" : `/leaderboard/model-groups/${suffix}`;
  return harness.requests.filter(({ path, method }) => method === "GET" && path.endsWith(endpoint)).length;
}

/** Let a live change and its query invalidation settle before taking a request-count snapshot. */
async function settleChange(subjects: string[]): Promise<void> {
  await act(async () => {
    const stream = FakeSource.instances.filter((source) => !source.closed).at(-1);
    stream?.changed(subjects);
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
}

/** Mark the stream ready once it asks for the definition subject, which the first comparison read waits on. */
async function readyDefinitions(subject = PRIVATE_SUBJECT): Promise<void> {
  await waitFor(() => expect(streamSubjects()).toContain(subject));
  await act(async () => { markReady(); });
}

/** Open the actual model-group editor for the first saved group. */
async function openEditor(): Promise<void> {
  fireEvent.click(await screen.findByRole("button", { name: /Manage model groups/ }));
  fireEvent.click(await screen.findByRole("button", { name: `Edit ${saved.name}` }));
  await screen.findByRole("region", { name: "Model group editor" });
}

beforeEach(/** Install the browser storage and worker stubs for each reader. */ () => {
  localStorage.clear();
  vi.stubGlobal("Worker", class {});
  vi.stubGlobal("BroadcastChannel", undefined);
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
  Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
});

afterEach(/** Restore browser state and discard the test replica and cache. */ () => {
  cleanup();
  focusManager.setFocused(undefined);
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  ports.replica = undefined;
  localStorage.clear();
  window.history.replaceState(null, "", "/");
  Object.defineProperty(navigator, "locks", { configurable: true, value: undefined });
});

it("re-reads only the matching Standard summary on a cache-ready definition wake", /** A keyed wake leaves another mounted cacheable query idle. */ async () => {
  const path = `${API_BASE_URL}/custom-benchmarks/${ID}/leaderboard/groups/summary`;
  const [group] = standardGroups.groups;
  let name = group.name;
  const reads: string[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const target = new URL(String(input), "http://localhost").pathname;
    reads.push(target);
    if (target === path) return jsonResponse({ ...standardGroups, groups: [{ ...group, name }] });
    if (target === UNRELATED_PATH) return new Response("Unrelated dataset");
    return jsonResponse(standardPage);
  });
  const { client } = mountCacheReaders(<StandardCacheReaders />);
  await readyDefinitions();
  const summaryKey = [...customBenchmarkKeys.leaderboard(VIEWER, ID), "groups-summary"];
  await waitFor(() => {
    expect(reads).toContain(path);
    expect(reads).toContain(UNRELATED_PATH);
    expect(client.getQueryData(summaryKey)).toMatchObject({ groups: [{ name }] });
    expect(client.isFetching()).toBe(0);
    expect(streamSubjects()).toContain(PRIVATE_SUBJECT);
  });
  reads.length = 0;

  name = "Renamed Standard comparison";
  await settleChange([PRIVATE_SUBJECT]);

  await waitFor(() => {
    expect(reads).toContain(path);
    expect(client.getQueryData(summaryKey)).toMatchObject({ groups: [{ name }] });
    expect(client.isFetching()).toBe(0);
  });
  expect(reads.filter((read) => read === UNRELATED_PATH), "UNRELATED_CACHEABLE_GETS").toHaveLength(0);
  expect(reads.filter((read) => read === path), "STANDARD_SUMMARY_GETS").toHaveLength(1);
});

it("reads the Standard summary once when the stored row arrives after it", /** A cold replica delivers the row only after the summary has answered. */ async () => {
  const path = `${API_BASE_URL}/custom-benchmarks/${ID}/leaderboard/groups/summary`;
  const reads: string[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const target = new URL(String(input), "http://localhost").pathname;
    reads.push(target);
    return jsonResponse(target === path ? standardGroups : standardPage);
  });
  const replica = pageReplica(/** Hold the row back until the test publishes it. */ () => null);
  ports.replica = replica;
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  const { client } = mountCacheReaders(<StandardCacheReaders />);
  await readyDefinitions();
  await waitFor(() => expect(reads.filter((read) => read === path)).toHaveLength(1));

  await act(async () => { replica.publish(pageRow); });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(reads.filter((read) => read === path), "ARRIVAL_ADDS_NO_READ").toHaveLength(1);

  await act(async () => { replica.publish((args) => pageRow(args, { calculation: 2 })); });
  await waitFor(() => expect(reads.filter((read) => read === path), "LATER_CHANGE_READS_ONCE").toHaveLength(2));
});

it("reads the Standard summary once when the stored row is already there", /** A warm replica holds the row before the summary reads. */ async () => {
  const path = `${API_BASE_URL}/custom-benchmarks/${ID}/leaderboard/groups/summary`;
  const reads: string[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const target = new URL(String(input), "http://localhost").pathname;
    reads.push(target);
    return jsonResponse(target === path ? standardGroups : standardPage);
  });
  ports.replica = pageReplica(pageRow);
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  const { client } = mountCacheReaders(<StandardCacheReaders />);
  await readyDefinitions();
  await waitFor(() => {
    expect(reads.filter((read) => read === path), "WARM_READS_ONCE").toHaveLength(1);
    expect(client.isFetching()).toBe(0);
  });
});

it("hides a retained Standard page after the recipient's summary is refused", /** A denied summary hides the page before Zero removes its row. */ async () => {
  const path = `${API_BASE_URL}/custom-benchmarks/${ID}/leaderboard/groups/summary`;
  const summaryKey = [...customBenchmarkKeys.leaderboard(VIEWER, ID), "groups-summary"];
  let denied = false;
  ports.replica = pageReplica(/** Keep the stored row present throughout share revocation. */ (args) => pageRow(args, {
    items: standardPage.items.map(/** Distinguish the stored scores from the REST answer. */ (item) => ({ ...item, mean_score: 0.73 })),
  }));
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  vi.stubGlobal("fetch", /** Refuse the next summary GET while leaving the stored page alone. */ async (input: RequestInfo | URL) =>
    new URL(String(input), "http://localhost").pathname === path
      ? denied ? jsonResponse({ detail: "Access revoked" }, 404) : jsonResponse(standardGroups)
      : jsonResponse(standardPage));
  localStorage.setItem(`ge.leaderboard-grouping:${VIEWER}:custom:${ID}`, "standard");
  window.history.replaceState(null, "", `/?leaderboard_group=${standardGroups.groups[0].group_id}`);
  const { client } = mountCacheReaders(<CustomBenchmarkLeaderboard benchmarkId={ID} devUserId={VIEWER} />);
  await readyDefinitions();
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.7300");
  await waitFor(() => {
    expect(client.getQueryState(summaryKey)?.status).toBe("success");
    expect(client.isFetching()).toBe(0);
    expect(streamSubjects()).toContain(PRIVATE_SUBJECT);
  });

  denied = true;
  await settleChange([PRIVATE_SUBJECT]);

  await waitFor(() => expect(client.getQueryState(summaryKey)?.error).toMatchObject({ status: 404 }));
  expect(screen.queryByRole("table", { name: "Ranked configurations" }), "STANDARD_REVOKED_STORED_TABLE").toBeNull();
});

it.each(["before", "after"])("ignores a pre-Zero REST read that finishes %s the stored sort disappears", { timeout: 2000 }, async (when) => {
  const url = "/?view=leaderboard&min_score=0.5&leaderboard_sort=pass@6:desc";
  window.history.replaceState(null, "", url);
  localStorage.setItem(`ge.leaderboard-grouping:${VIEWER}:custom:${ID}`, "standard");
  /** The minimum round count adds pass@6 at six rounds and drops it at seven. */
  function stored(args: Parameters<typeof pageRow>[0], rounds: number) {
    const item = { ...standardPage.items[0], completed_rounds: rounds, competitor_kind: "single", mean_score: 0.8,
      step_scores: rounds === 5 ? { review: 0.625 } : {}, pass_at_k: { ...standardPage.items[0].pass_at_k, ...(rounds > 5 && { [rounds]: 0 }) } };
    const row = pageRow(args, { calculation: rounds, items: [item], total: 1 });
    return { ...row, pageOrders: { ...row.pageOrders, [`pass@${rounds}:desc`]: [0], [`pass@${rounds}:asc`]: [0] },
      page: { ...row.page, incomplete: [], workflow_enriched: true, computed_at: new Date(row.computedAt).toISOString(),
        workflows: { modes: ["single", "multi_step"], steps: rounds === 5 ? ["review"] : [], counts: { single: 1 }, roles: [], label_keys: [] } } };
  }
  const replica = pageReplica((args) => stored(args, 5));
  ports.replica = replica;
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  const first = Promise.withResolvers<Response>(), fresh = Promise.withResolvers<Response>();
  const reads: URLSearchParams[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const target = new URL(String(input), "http://localhost");
    if (target.pathname.endsWith("/groups/summary")) return jsonResponse(standardGroups);
    if (!target.pathname.endsWith("/leaderboard")) return jsonResponse({});
    reads.push(target.searchParams);
    return reads.length === 1 ? first.promise : fresh.promise;
  });
  const { client } = mountCacheReaders(<CustomBenchmarkLeaderboard benchmarkId={ID} devUserId={VIEWER} />);
  await readyDefinitions();
  await waitFor(() => expect(reads).toHaveLength(1));
  expect(reads[0].get("sort")).toBe("pass@6:desc");
  await act(async () => { replica.publish((args) => stored(args, 6)); });
  expect(await screen.findByText("0.8000")).toBeVisible();
  window.history.replaceState(null, "", url + "&step=review");
  fireEvent.popState(window);
  expect(screen.getByLabelText("Step")).toHaveValue("");
  const args = replica.requests[0];
  if (when === "after") await act(async () => { replica.publish((args) => stored(args, 7)); });
  await act(async () => { first.resolve(jsonResponse(stored(args, 5).page)); });
  if (when === "before") {
    await waitFor(() => expect(client.isFetching()).toBe(0));
    await act(async () => { replica.publish((args) => stored(args, 7)); });
  }
  await waitFor(() => expect(reads.length).toBeGreaterThan(1));
  expect(screen.getByLabelText("Step")).toHaveValue("");
  expect(reads.every((query) => !query.has("step") && query.get("min_score") === "0.5")).toBe(true);
  await act(async () => { fresh.resolve(jsonResponse(stored(args, 7).page)); });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.getByLabelText("Step")).toHaveValue("");
  expect(window.location.search).toContain("step=review");
});

it.each(["first group", "default partition", "same timestamp"])("updates a linked step after a Zero change to the %s", async (change) => {
  const [alpha, beta] = standardGroups.groups;
  const workflows = { modes: ["single", "multi_step"], steps: [], roles: [], label_keys: [], counts: { single: 1 } };
  /** A replacement group or partition can have an older build than the one it displaces. */
  function stored(args: Parameters<typeof pageRow>[0], replaced: boolean) {
    const groupId = replaced && change === "first group" ? beta.group_id : alpha.group_id;
    const partitionId = replaced && change === "default partition" ? `sha256:${"b".repeat(64)}` : standardPage.partition_id;
    const item = { ...standardPage.items[0], competitor_kind: "single", mean_score: 0.8, step_scores: replaced ? { review: 0.625 } : {} };
    const row = pageRow({ ...args, groupId, partitionId }, { calculation: replaced ? 2 : 1, items: [item], total: 1 });
    return { ...row, computedAt: replaced && change !== "same timestamp" ? 1000 : 2000,
      page: { ...row.page, benchmark_id: args.benchmarkId, group_id: groupId, partition_id: partitionId, incomplete: [],
        workflow_enriched: true, workflows: { ...workflows, steps: replaced ? ["review"] : [] } } };
  }
  const replica = pageReplica((args) => stored(args, false));
  ports.replica = replica;
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  let groups = [alpha, beta];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => jsonResponse(String(input).endsWith("/groups/summary")
    ? { ...standardGroups, groups, workflows } : standardPage));
  localStorage.setItem(`ge.leaderboard-grouping:${VIEWER}:custom:${ID}`, "standard");
  window.history.replaceState(null, "", "/?view=leaderboard&step=review&min_score=0.5");
  mountCacheReaders(<CustomBenchmarkLeaderboard benchmarkId={ID} devUserId={VIEWER} />);
  await readyDefinitions();
  expect(await screen.findByText("0.8000")).toBeVisible();
  expect(screen.getByLabelText("Step")).toHaveValue("");
  if (change === "first group") groups = [beta, alpha];
  act(() => replica.publish((args) => stored(args, true)));
  expect(screen.getByLabelText("Step")).toHaveValue("review");
  expect(screen.getByText("0.6250")).toBeVisible();
});

// No notice arrives in this scene, so the stored row's delivery is the only signal (STA-970).
it.each([
  { stamp: 1, label: "IMPLICIT_FIRST_GROUP_TIE", follows: true },
  { stamp: 0, label: "IMPLICIT_FIRST_GROUP_ZERO", follows: false },
])("re-reads the Standard list when the implicit first group changes at stamp $stamp", /** A new first group at an equal stamp reaches the selector through one summary read. */ async ({ stamp, label, follows }) => {
  const [alpha, beta] = standardGroups.groups;
  const path = `${API_BASE_URL}/custom-benchmarks/${ID}/leaderboard/groups/summary`;
  let groups = [alpha, beta];
  let summaries = 0;
  /** Store one group's page as production does: the page names its benchmark and group, and its evidence is split into parts. */
  const stored = (args: Parameters<typeof pageRow>[0], groupId: string, board: string, items = standardPage.items) => {
    const row = pageRow({ ...args, groupId }, { calculation: stamp, items });
    /** Replace each row's inline evidence with its stored part reference. */
    const split = <T extends { evidence: unknown[] }>(rows: T[]) => rows.map(({ evidence, ...item }) => ({ ...item, evidence_count: evidence.length, evidence_part: "part" }));
    return { ...row, page: { ...row.page, benchmark_id: args.benchmarkId, group_id: groupId, evidence_board_id: board, items: split(row.page.items), incomplete: split(row.page.incomplete) } };
  };
  const replica = pageReplica(/** Alpha's stored page is first. */ (args) => stored(args, alpha.group_id, "00000000-0000-4000-8000-0000000000b1"));
  ports.replica = replica;
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  vi.stubGlobal("fetch", /** Answer the summary in the server's current order. */ async (input: RequestInfo | URL) => {
    if (new URL(String(input), "http://localhost").pathname !== path) return jsonResponse(standardPage);
    summaries += 1;
    return jsonResponse({ ...standardGroups, groups });
  });
  localStorage.setItem(`ge.leaderboard-grouping:${VIEWER}:custom:${ID}`, "standard");
  const { client } = mountCacheReaders(<CustomBenchmarkLeaderboard benchmarkId={ID} devUserId={VIEWER} />);
  await readyDefinitions();
  const selector = await screen.findByRole<HTMLSelectElement>("combobox", { name: "Leaderboard group" });
  await waitFor(() => {
    expect(selector).toHaveValue(alpha.group_id);
    expect(client.isFetching()).toBe(0);
  });
  const before = summaries;

  groups = [beta, alpha];
  act(() => replica.publish(/** Beta's stored page becomes first at the same stamp. */ (args) => ({
    ...stored(args, beta.group_id, "00000000-0000-4000-8000-0000000000b2",
      standardPage.items.map(/** Distinguish Beta's stored scores. */ (item) => ({ ...item, mean_score: 0.73 }))),
    pageId: "00000000-0000-4000-8000-0000000000be",
  })));
  await waitFor(() => {
    expect(screen.getByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.7300");
    expect(client.isFetching()).toBe(0);
  });

  if (follows) await waitFor(() => expect(selector, label).toHaveValue(beta.group_id));
  else expect(selector, label).toHaveValue(alpha.group_id);
  expect(summaries - before, `${label}_SUMMARY_GETS`).toBe(follows ? 1 : 0);
});

/** Mount Standard Analyze and count the comparison's metadata and score reads. */
function mountStandardAnalyze(kind: OwnerKind, readSummary: (attempt: number) => Response | Promise<Response>, scores = standardPage, answerPage: (page: typeof scores) => Response = jsonResponse) {
  const ownerPath = `${API_BASE_URL}/${kind === "custom" ? "custom-benchmarks" : "datasets"}/${ID}`;
  const summaryPath = `${ownerPath}/leaderboard/groups${kind === "custom" ? "/summary" : ""}`;
  const requests = { summary: 0, page: 0 };
  const pageUrls: URL[] = [];
  vi.stubGlobal("fetch", /** Count only the affected comparison reads. */ async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname;
    if (path === summaryPath) {
      requests.summary += 1;
      return readSummary(requests.summary);
    }
    if (path.startsWith(`${ownerPath}/leaderboard`) && path.endsWith("/leaderboard")) {
      requests.page += 1;
      pageUrls.push(url);
      return answerPage(scores);
    }
    if (path.endsWith("/analyze/status")) return jsonResponse(BOARD_STATUS);
    return jsonResponse({});
  });
  localStorage.setItem(`ge.leaderboard-grouping:${VIEWER}:${kind}:${ID}`, "standard");
  window.history.replaceState(null, "", "/?view=analyze");
  mountCacheReaders(<BenchmarkAnalyze source={{ kind, id: ID }} />);
  return { requests, pageUrls };
}

it.each(["custom", "dataset"] as const)("retries the refused Standard summary from Analyze Refresh for %s", /** Refresh repeats the refused read instead of requesting disabled scores. */ async (kind) => {
  const { requests } = mountStandardAnalyze(kind, /** Continue to refuse access. */ () => jsonResponse({ detail: "Comparison access refused" }, 403));
  await readyDefinitions();
  expect(await screen.findByRole("button", { name: "Retry groups" })).toBeInTheDocument();
  expect(requests).toEqual({ summary: 1, page: 0 });

  fireEvent.click(screen.getByRole("button", { name: /^Refresh$/ }));

  await waitFor(() => expect(requests, "ANALYZE_STANDARD_REFUSAL_RETRY").toEqual({ summary: 2, page: 0 }));
});

it.each(["custom", "dataset"] as const)("restores the Standard comparison after Analyze Refresh for %s", /** Scores resume once, after the retried summary grants access. */ async (kind) => {
  const group = standardGroups.groups[1];
  const metadata = kind === "custom" ? { archived: false, groups: [group] } : {
    version: "v1", archived: false, groups: [{ ...group, kind: "public", version: "v1", editable: false }],
    tasks: group.task_ids.map(/** Return the dataset's visible task choices. */ (task_id, index) => ({ task_id, task_name: `task-${index + 1}`, org: "ge", versions: [1] })),
    run_groups: [], task_versions: [1], harness_versions: group.harness_versions,
  };
  const retry = Promise.withResolvers<Response>();
  const { requests, pageUrls } = mountStandardAnalyze(kind, /** Hold the successful response until scores are proven idle. */ (attempt) =>
    attempt === 1 ? jsonResponse({ detail: "Comparison access refused" }, 403) : retry.promise,
  { ...standardPage, group_id: group.group_id });
  await readyDefinitions();
  expect(await screen.findByRole("button", { name: "Retry groups" })).toBeInTheDocument();
  expect(requests).toEqual({ summary: 1, page: 0 });

  try {
    fireEvent.click(screen.getByRole("button", { name: /^Refresh$/ }));
    await waitFor(() => expect(requests.summary).toBe(2));
    expect(requests.page).toBe(0);
  } finally {
    await act(async () => { retry.resolve(jsonResponse(metadata)); });
  }

  await waitFor(() => expect(requests, "ANALYZE_STANDARD_RECOVERY_PAGE").toEqual({ summary: 2, page: 1 }));
  expect(await screen.findByLabelText("Leaderboard group")).toHaveValue(group.group_id);
  expect(await screen.findByText("Tasks: 10/10 · Contributing runs: 6")).toBeInTheDocument();
  expect(requests).toEqual({ summary: 2, page: 1 });
  const requestedGroups = pageUrls.map(/** Custom names its group in the query; dataset scores name it in the path. */ (url) =>
    kind === "custom" ? url.searchParams.get("group_id") : url.pathname.split("/").at(-2));
  expect(requestedGroups, "ANALYZE_STANDARD_RECOVERY_GROUP").toEqual([group.group_id]);
});

it("keeps aged model-group reads idle on focus and still honors Refresh now", /** Focus does no background reads, while the user's explicit refresh still reads the page. */ async () => {
  const harness = mountReaders();
  await screen.findByRole("table", { name: "Ranked configurations" });
  const now = Date.now.bind(Date);
  vi.spyOn(Date, "now").mockImplementation(() => now() + 60_000);
  const summaries = modelReads(harness, "summary"), pages = modelReads(harness, "page");

  await act(async () => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
  expect(modelReads(harness, "summary")).toBe(summaries);
  expect(modelReads(harness, "page")).toBe(pages);

  fireEvent.click(screen.getByRole("button", { name: "Refresh now" }));
  await waitFor(() => expect(modelReads(harness, "page")).toBe(pages + 1));
});

it("shares one first-save summary read between Leaderboard and Analyze before a page exists", /** Both actual readers share the private definition query and follow its first save. */ async () => {
  const harness = mountReaders({ initialSettings: EMPTY_SETTINGS, includeAnalyze: true, pageBuilding: true });
  await readyDefinitions();
  expect(await screen.findByText(/No model groups yet/)).toBeInTheDocument();
  expect(modelReads(harness, "summary")).toBe(1);
  expect(modelReads(harness, "page")).toBe(0);

  harness.setSettings(settings());
  await settleChange([PRIVATE_SUBJECT]);
  await waitFor(() => expect(modelReads(harness, "summary")).toBe(2));
  expect(modelReads(harness, "summary")).toBe(2);
  expect(modelReads(harness, "settings")).toBe(0);
  expect(await screen.findByText(BUILDING_PAGE)).toBeInTheDocument();
  const pagesAtBuild = modelReads(harness, "page");

  harness.setPage(page());
  await settleChange([LEADERBOARD_SUBJECT]);
  await waitFor(() => expect(modelReads(harness, "page")).toBe(pagesAtBuild + 2));
});

it("enables group creation after the first member wakes an open empty setup", /** A membership wake can refresh the Create gate without a saved page. */ async () => {
  const harness = mountReaders({ initialSettings: EMPTY_SETTINGS });
  await readyDefinitions();
  const create = await screen.findByRole("button", { name: "Create model group" });
  expect(create).toBeDisabled();
  const summaries = modelReads(harness, "summary");
  expect(modelReads(harness, "page")).toBe(0);

  harness.setSettings(settings({ settings_id: null, groups: [], task_ids: [], task_count: 1 }));
  await settleChange([PRIVATE_SUBJECT]);

  await waitFor(() => expect(create, "FIRST_MEMBER_CREATE_ENABLED").toBeEnabled());
  expect(modelReads(harness, "summary")).toBe(summaries + 1);
  expect(modelReads(harness, "page")).toBe(0);
});

it.each(["rename", "remove"] as const)("re-reads editor settings once when another tab saves a %s", /** An open editor follows the same private definition event as its summary. */ async (change) => {
  const harness = mountReaders();
  await readyDefinitions();
  await screen.findByRole("table", { name: "Ranked configurations" });
  await openEditor();
  const settingsBefore = modelReads(harness, "settings");
  harness.setSettings(change === "rename" ? settings({ version: "v2", groups: [{ ...saved, name: "Renamed model" }] })
    : settings({ version: "v2", groups: [], task_ids: [] }));

  await settleChange([PRIVATE_SUBJECT]);
  await waitFor(() => expect(modelReads(harness, "settings")).toBe(settingsBefore + 1));
  expect(modelReads(harness, "settings")).toBe(settingsBefore + 1);
});

it("does not read editor settings when the editor is closed", /** Closed editors do not subscribe to choice changes. */ async () => {
  const harness = mountReaders();
  await screen.findByRole("table", { name: "Ranked configurations" });
  const settingsBefore = modelReads(harness, "settings");
  harness.setSettings(settings({ version: "v2", groups: [{ ...saved, name: "Renamed model" }] }));

  await settleChange([PRIVATE_SUBJECT]);
  expect(modelReads(harness, "settings")).toBe(settingsBefore);
});

it("refreshes the summary and open editor after consecutive page-only rebuilds", /** Each completed page can carry a change with no definition notice. */ async () => {
  const initialPage = Promise.withResolvers<void>();
  const harness = mountReaders({ initialPageReady: initialPage.promise });
  await readyDefinitions();
  await openEditor();
  initialPage.resolve();
  await screen.findByRole("table", { name: "Ranked configurations" });
  const summaries = modelReads(harness, "summary"), choices = modelReads(harness, "settings");
  const ownerKey = modelGroupKey("custom", VIEWER, ID, "custom");
  const now = Date.now.bind(Date);
  let elapsed = 0;
  vi.spyOn(Date, "now").mockImplementation(() => now() + elapsed);

  for (const step of [1, 2]) {
    elapsed = step * 1_000;
    const name = `Rebuilt model ${step}`;
    const version = `rebuild-${step}`;
    harness.setSettings(settings({ version, groups: [{ ...saved, name }] }));
    harness.setPage(page({ items: [row({ model_group_name: name })] }));
    await settleChange([LEADERBOARD_SUBJECT]);

    await waitFor(() => {
      expect(harness.client.getQueryData([...ownerKey, "summary"]), "PAGE_ONLY_SUMMARY_VERSION").toMatchObject({ version });
      expect(harness.client.getQueryData([...ownerKey, "settings"]), "PAGE_ONLY_SETTINGS_VERSION").toMatchObject({ version });
    });
    expect(modelReads(harness, "summary")).toBe(summaries + step);
    expect(modelReads(harness, "settings")).toBe(choices + step);
  }
});

// Review finding (test utility callbacks need docstrings) shown invalid: inline act, waitFor
// and clock callbacks follow this suite's idiom. Named helpers and the test contract are documented.
it("shows fresh Standard metadata after a page wake crosses an older read", /** A completed page must refresh the selector even with a cached summary read in flight. */ async () => {
  const [group] = standardGroups.groups;
  const freshName = "Rebuilt Standard comparison";
  const release = Promise.withResolvers<void>();
  let name = group.name;
  let pageAnswer = standardPage;
  let held = false;
  let hold = false;
  vi.stubGlobal("fetch", /** Capture the read's definition before waiting on its response. */ async (input: RequestInfo | URL) => {
    const path = new URL(String(input), "http://localhost").pathname;
    if (!path.endsWith("/leaderboard/groups/summary")) return jsonResponse(pageAnswer);
    const answer = jsonResponse({ ...standardGroups, groups: [{ ...group, name }] });
    if (hold) {
      held = true;
      await release.promise;
    }
    return answer;
  });
  localStorage.setItem(`ge.leaderboard-grouping:${VIEWER}:custom:${ID}`, "standard");
  const { client } = mountCacheReaders(<CustomBenchmarkLeaderboard benchmarkId={ID} devUserId={VIEWER} />);
  await readyDefinitions();
  const summaryKey = [...customBenchmarkKeys.leaderboard(VIEWER, ID), "groups-summary"];
  await screen.findByRole("option", { name });
  await screen.findByRole("table", { name: "Ranked configurations" });
  await waitFor(() => {
    expect(client.isFetching()).toBe(0);
    expect(streamSubjects()).toContain(LEADERBOARD_SUBJECT);
  });

  hold = true;
  const olderRead = client.refetchQueries({ queryKey: summaryKey, exact: true });
  try {
    await waitFor(() => expect(held).toBe(true));
    hold = false;
    name = freshName;
    const now = Date.now.bind(Date);
    vi.spyOn(Date, "now").mockImplementation(() => now() + 1_000);
    pageAnswer = { ...standardPage, items: standardPage.items.map(/** Advance the visible scored page. */ (item) => ({ ...item, mean_score: 0.73 })) };
    await settleChange([LEADERBOARD_SUBJECT]);
    await waitFor(() => expect(screen.getByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.7300"));
  } finally {
    await act(async () => { release.resolve(); await olderRead; });
  }

  await waitFor(() => {
    const selector = screen.getByRole<HTMLSelectElement>("combobox", { name: "Leaderboard group" });
    expect(selector.selectedOptions[0]?.textContent, "IN_FLIGHT_STANDARD_SUMMARY").toBe(freshName);
  });
});

it("shows fresh Model metadata after a page wake crosses older reads", /** A completed page refreshes the group list and the open editor's live choices. */ async () => {
  const release = Promise.withResolvers<void>();
  const held = new Set<string>();
  let hold = false;
  const harness = mountReaders({ holdSettingsRead: /** Hold both metadata reads until the new page is visible. */ (kind) => {
    if (!hold) return undefined;
    held.add(kind);
    return release.promise;
  } });
  await readyDefinitions();
  await screen.findByRole("table", { name: "Ranked configurations" });
  await openEditor();
  const editor = within(screen.getByRole("region", { name: "Model group editor" }));
  expect(editor.getByRole("checkbox", { name: "Task A" })).toBeInTheDocument();
  await waitFor(() => {
    expect(harness.client.isFetching()).toBe(0);
    expect(streamSubjects()).toContain(LEADERBOARD_SUBJECT);
  });

  hold = true;
  const ownerKey = modelGroupKey("custom", VIEWER, ID, "custom");
  const olderReads = Promise.all([
    harness.client.refetchQueries({ queryKey: [...ownerKey, "summary"], exact: true }),
    harness.client.refetchQueries({ queryKey: [...ownerKey, "settings"], exact: true }),
  ]);
  const freshName = "Rebuilt Model group";
  const freshTask = "Updated task title";
  try {
    await waitFor(() => expect(held).toEqual(new Set(["summary", "settings"])));
    hold = false;
    const initial = settings();
    harness.setSettings(settings({ version: "rebuilt", groups: [{ ...saved, name: freshName }], tasks: [
      { ...initial.tasks[0], task_name: freshTask }, initial.tasks[1],
    ] }));
    harness.setPage(page({ items: [row({ mean_score: 0.73 })] }));
    const now = Date.now.bind(Date);
    vi.spyOn(Date, "now").mockImplementation(() => now() + 1_000);
    await settleChange([LEADERBOARD_SUBJECT]);
    await waitFor(() => expect(screen.getByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.7300"));
  } finally {
    await act(async () => { release.resolve(); await olderReads; });
  }

  await waitFor(() => expect({
    summary: !!screen.queryByRole("button", { name: `Edit ${freshName}` }),
    editorChoices: !!editor.queryByRole("checkbox", { name: freshTask }),
  }, "IN_FLIGHT_MODEL_METADATA").toEqual({ summary: true, editorChoices: true }));
});

it.each([
  ["another owner", `comparison_definition:${OTHER_OWNER}:${VIEWER}`],
  ["another recipient", `comparison_definition:${ID}:${OTHER_VIEWER}`],
])("does not read a definition for %s", /** Owner and recipient matching keep unrelated notices out of this page. */ async (_label, subject) => {
  const harness = mountReaders();
  await screen.findByRole("table", { name: "Ranked configurations" });
  const summaries = modelReads(harness, "summary"), settingsReads = modelReads(harness, "settings"), pages = modelReads(harness, "page");

  await settleChange([subject]);
  expect(modelReads(harness, "summary")).toBe(summaries);
  expect(modelReads(harness, "settings")).toBe(settingsReads);
  expect(modelReads(harness, "page")).toBe(pages);
});

it("uses an owner-only definition subject for public dataset groups", /** Public setup events address the dataset without a recipient account suffix. */ async () => {
  const harness = mountReaders({ ownerKind: "dataset", audience: "public" });
  await readyDefinitions(PUBLIC_SUBJECT);
  await screen.findByRole("table", { name: "Ranked configurations" });
  const summaries = modelReads(harness, "summary");

  await settleChange([PUBLIC_SUBJECT]);
  await waitFor(() => expect(modelReads(harness, "summary")).toBe(summaries + 1));
});

it("evicts a revoked recipient's rendered and cached model-group page", /** A private read refused after revocation removes the last rendered page. */ async () => {
  const harness = mountReaders({ viewer: VIEWER });
  await readyDefinitions();
  await screen.findByRole("table", { name: "Ranked configurations" });
  /** Find the Model group page queries in this reader's cache. */
  const pageQueries = () => harness.client.getQueryCache().findAll({ predicate: (query) => query.queryKey.includes("model-groups") && query.queryKey.includes("page") });
  expect(pageQueries().some((query) => query.state.data !== undefined)).toBe(true);
  const summaries = modelReads(harness, "summary");

  harness.revoke();
  await settleChange([PRIVATE_SUBJECT]);
  await waitFor(() => expect(modelReads(harness, "summary")).toBe(summaries + 1));
  expect(modelReads(harness, "summary")).toBe(summaries + 1);
  await waitFor(() => expect(pageQueries().every((query) => query.state.data === undefined)).toBe(true));
  expect(screen.queryByRole("table", { name: "Ranked configurations" })).not.toBeInTheDocument();
});

type Page = "Leaderboard" | "Analyze";

/** Mount one Standard page over a stored row that never changes, as a reader who owns nothing and has no share. */
async function mountStoredStandard(shown: Page, before?: () => Promise<void>) {
  const path = `${API_BASE_URL}/custom-benchmarks/${ID}/leaderboard/groups/summary`;
  const scene = { groups: standardGroups.groups.slice(0, 2), summaries: 0, pages: 0 };
  ports.replica = pageReplica(pageRow);
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  vi.stubGlobal("fetch", /** Answer the group list as saved now, counting it and the score page. */ async (input: RequestInfo | URL) => {
    const target = new URL(String(input), "http://localhost").pathname;
    if (target === path) { scene.summaries += 1; return jsonResponse({ ...standardGroups, groups: scene.groups }); }
    if (target.endsWith("/analyze/status")) return jsonResponse(BOARD_STATUS);
    if (!target.endsWith("/leaderboard")) return jsonResponse({});
    scene.pages += 1;
    return jsonResponse(standardPage);
  });
  localStorage.setItem(`ge.leaderboard-grouping:${VIEWER}:custom:${ID}`, "standard");
  const board = shown === "Leaderboard" ? <CustomBenchmarkLeaderboard benchmarkId={ID} devUserId={VIEWER} canEdit={false} />
    : <BenchmarkAnalyze source={{ kind: "custom", id: ID }} canEdit={false} />;
  const { client } = mountCacheReaders(before ? <AfterDetail board={board} /> : board);
  if (before) await before();
  await readyDefinitions(before ? GROUPS_SUBJECT : undefined);
  const selector = await screen.findByRole<HTMLSelectElement>("combobox", { name: "Leaderboard group" });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  return { scene, client, /** The group names now offered. */ names: () => [...selector.options].map((option) => option.text) };
}

/** Listen as the benchmark's detail page does before its tab mounts, then show the tab. */
function AfterDetail({ board }: { board: ReactNode }) {
  const [open, setOpen] = useState(false);
  useLiveSubjects([PRIVATE_SUBJECT], ["detail"]);
  return <><button onClick={/** Open the tab over the listening stream. */ () => setOpen(true)}>Open tab</button>{open && board}</>;
}

const [ALPHA, BETA] = standardGroups.groups;
const ADDED = { ...BETA, group_id: "77777777-7777-4777-8777-777777777777", name: "Added elsewhere" };
const EDITS = [
  ["added", [ALPHA, BETA, ADDED]],
  ["renamed", [ALPHA, { ...BETA, name: "Renamed elsewhere" }]],
  ["deleted", [ALPHA]],
] as const;

describe.each(["Leaderboard", "Analyze"] as const)("a reader with no share on %s", (shown) => {
  it.each(EDITS)("sees a Standard group %s elsewhere, with one list read", /** The page on screen never changes, so the benchmark's notice is the only signal. */ async (_edit, groups) => {
    const { scene, client, names } = await mountStoredStandard(shown);
    expect(names()).toEqual([ALPHA.name, BETA.name]);
    const { summaries, pages } = scene;
    scene.groups = [...groups];
    await settleChange([GROUPS_SUBJECT]);
    await waitFor(() => expect(names()).toEqual(groups.map((group) => group.name)));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(scene.summaries - summaries).toBe(1);
    expect(scene.pages).toBe(pages);
  });

  it("reads the list once for a frame that also names the viewer", /** An owner or share is sent both notices of one save together. */ async () => {
    const { scene, client } = await mountStoredStandard(shown);
    const before = scene.summaries;
    await settleChange([GROUPS_SUBJECT, PRIVATE_SUBJECT]);
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(scene.summaries - before).toBe(1);
  });

  it("reads the list once on Refresh over a stored page", /** The stored row keeps its stamp, so the page read alone never asks for the list. */ async () => {
    const { scene, client, names } = await mountStoredStandard(shown);
    const before = scene.summaries;
    scene.groups = [ALPHA, BETA, ADDED];
    fireEvent.click(screen.getByRole("button", { name: /^Refresh( now)?$/ }));
    await waitFor(() => expect(names()).toContain(ADDED.name));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(scene.summaries - before).toBe(1);
  });

  it("reads the list once when the detail page was already listening", /** The tab's first read waits for the stream that hears the benchmark, not the detail's. */ async () => {
    const { scene, client } = await mountStoredStandard(shown, /** Settle the detail's stream, then open the tab. */ async () => {
      await readyDefinitions();
      fireEvent.click(screen.getByRole("button", { name: "Open tab" }));
    });
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(scene.summaries).toBe(1);
  });
});

it("reads the list once on Refresh with no stored page", /** The REST page answers again, which already asks for the list. */ async () => {
  const { requests } = mountStandardAnalyze("custom", () => jsonResponse(standardGroups));
  await readyDefinitions();
  await screen.findByLabelText("Leaderboard group");
  await settleChange([]);
  await readyDefinitions();
  const before = { ...requests };
  fireEvent.click(screen.getByRole("button", { name: /^Refresh$/ }));
  await waitFor(() => expect(requests.page).toBe(before.page + 1));
  await settleChange([]);
  expect(requests.summary - before.summary).toBe(1);
});

it.each([
  ["fails after an answer", false, true],
  ["answers for the first time", true, false],
] as const)("reads the list once on Refresh when a page never stored %s", /** Neither marks a change to the page, so nothing else asks for the list. */ async (_read, failsFirst, failsNext) => {
  let failing: boolean = failsFirst;
  const { requests } = mountStandardAnalyze("custom", () => jsonResponse(standardGroups), standardPage,
    /** Refuse the page once the scene says so. */ (page) => failing ? jsonResponse({ detail: "Scores unavailable" }, 400) : jsonResponse(page));
  await readyDefinitions();
  await screen.findByLabelText("Leaderboard group");
  await settleChange([]);
  await readyDefinitions();
  failing = failsNext;
  const before = { ...requests };
  fireEvent.click(screen.getByRole("button", { name: /^Refresh$/ }));
  await waitFor(() => expect(requests.page).toBe(before.page + 1));
  await settleChange([]);
  expect(requests.summary - before.summary).toBe(1);
});

it("tells a reader with no share of a saved Model setup, and refreshes the rows on its rebuild", /** The rows stay off the benchmark's notice; the rebuild's own wake reads them. */ async () => {
  const harness = mountReaders({ includeAnalyze: true });
  await readyDefinitions();
  await screen.findByRole("table", { name: "Ranked configurations" });
  await settleChange([]);
  const summaries = modelReads(harness, "summary"), pages = modelReads(harness, "page");
  harness.setSettings(settings({ version: "next", groups: [{ ...saved, name: "Renamed elsewhere" }] }));
  await settleChange([GROUPS_SUBJECT]);
  await waitFor(() => expect(modelReads(harness, "summary")).toBe(summaries + 1));
  fireEvent.click(screen.getAllByRole("button", { name: /Manage model groups/ })[0]);
  expect((await screen.findAllByRole("button", { name: "Edit Renamed elsewhere" })).length).toBeGreaterThan(0);
  expect(modelReads(harness, "page")).toBe(pages);

  await settleChange([LEADERBOARD_SUBJECT]);
  await waitFor(() => expect(modelReads(harness, "page")).toBeGreaterThan(pages));
});

it("re-reads an open Model editor for an operator with no share", /** An operator may edit without a share, so the editor hears the benchmark too. */ async () => {
  const harness = mountReaders();
  await readyDefinitions();
  await openEditor();
  await waitFor(() => expect(streamSubjects()).toContain(GROUPS_SUBJECT));
  await act(async () => { markReady(); });
  await settleChange([]);
  const before = modelReads(harness, "settings");
  await settleChange([GROUPS_SUBJECT]);
  await waitFor(() => expect(modelReads(harness, "settings")).toBe(before + 1));
});

it("reads a dataset's group list once on Analyze Refresh", /** A dataset's Refresh reads its runs, not the group's page, so nothing else asks for the list. */ async () => {
  const group = standardGroups.groups[0];
  const { requests } = mountStandardAnalyze("dataset", () => jsonResponse({
    version: "v1", archived: false, groups: [{ ...group, kind: "public", version: "v1", editable: false }],
    tasks: [], run_groups: [], task_versions: [1], harness_versions: group.harness_versions,
  }));
  await readyDefinitions();
  await screen.findByLabelText("Leaderboard group");
  await settleChange([]);
  await readyDefinitions();
  await settleChange([]);
  const before = requests.summary;
  fireEvent.click(screen.getByRole("button", { name: /^Refresh$/ }));
  await waitFor(() => expect(requests.summary).toBe(before + 1));
  await settleChange([]);
  expect(requests.summary).toBe(before + 1);
});
