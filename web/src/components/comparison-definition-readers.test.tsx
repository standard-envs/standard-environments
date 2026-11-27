import { focusManager, hashKey, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { BenchmarkAnalyze } from "./benchmark-analyze";
import { CustomBenchmarkLeaderboard } from "./custom-benchmark-leaderboard";
import { useLeaderboardComparison } from "./leaderboard-group-bar";
import { ModelGroupsLeaderboard } from "./leaderboard-model-groups";
import { API_BASE_URL } from "@/lib/api-base";
import { BenchmarkCacheProvider, useBenchmarkQuery } from "@/lib/benchmark-cache/provider";
import type { CacheEntry } from "@/lib/benchmark-cache/protocol";
import { IdentityProvider } from "@/lib/identity";
import { LiveEventsProvider } from "@/lib/live-events";
import { FakeSource, installFakeEventSource, streamSubjects } from "@/lib/live-events.test-support";
import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";
import standardPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import standardGroups from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { modelGroupKey } from "@/data/leaderboard-model-groups";
import { ID, page, row, saved, settings } from "./leaderboard-model-groups.test-support";

const ports = vi.hoisted(() => ({
  replica: undefined as unknown,
  restore: undefined as ((key: string) => Promise<CacheEntry | undefined>) | undefined,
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

/** Keep the real cache provider ready while its browser persistence port stays in memory. */
vi.mock("@/lib/benchmark-cache/client", () => ({
  benchmarkFetch: /** Send production data requests through the test's HTTP boundary. */ (input: RequestInfo | URL, init?: RequestInit) => globalThis.fetch(input, init),
  setBenchmarkCache: /** Leave cache ownership with the real provider. */ () => {},
  /** Stand in for browser persistence while the actual query provider subscribes. */
  BenchmarkCache: class {
    epoch = 1;
    /** Bind the fake cache to the provider's verified identity. */
    constructor(readonly scope: string) {}
    /** Open the cache without reporting an identity change. */
    async open() { return false; }
    /** Restore the saved entry only when a scene supplies one. */
    async get(key: string) { return ports.restore?.(key); }
    /** Accept cache writes without retaining page data in the test port. */
    async put() {}
    /** Advance the cache generation when the provider invalidates it. */
    async clear() { this.epoch += 1; }
    /** Adopt the shared generation after a remote invalidation. */
    async synchronize() {}
    /** Close the fake browser port. */
    close() {}
  },
}));

const VIEWER = "viewer-account";
const OTHER_VIEWER = "other-account";
const OTHER_OWNER = "99999999-9999-4999-8999-999999999999";
const PRIVATE_SUBJECT = `comparison_definition:${ID}:${VIEWER}`;
const PUBLIC_SUBJECT = `comparison_definition:${ID}`;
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
    <BenchmarkCacheProvider><LiveEventsProvider>{readers}</LiveEventsProvider></BenchmarkCacheProvider>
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
  localStorage.setItem(`ge.leaderboard-grouping:${viewer}:${ownerKind}:${ID}`, "models");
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
  ports.restore = undefined;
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

it("refreshes the Standard selector when a stored page arrives before cache restore", /** A recently cached group list cannot mask a newer stored page. */ async () => {
  const [savedGroup] = standardGroups.groups;
  const name = "Current Standard comparison";
  const summaryKey = hashKey([...customBenchmarkKeys.leaderboard(VIEWER, ID), "groups-summary"]);
  const cached = Promise.withResolvers<CacheEntry>();
  const calculation = Math.floor(Date.now() / 1000);
  ports.restore = /** Hold only the summary snapshot while Zero supplies the page. */ async (key) =>
    key === summaryKey ? cached.promise : undefined;
  ports.replica = pageReplica(/** The newer Standard page is already in the replica on entry. */ (args) => pageRow(args, {
    calculation,
    items: standardPage.items.map(/** Make the stored result distinguishable from any REST fallback. */ (item) => ({ ...item, mean_score: 0.73 })),
  }));
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  const summary = vi.fn(/** Answer the current saved comparison. */ () =>
    jsonResponse({ ...standardGroups, groups: [{ ...savedGroup, name }] }));
  vi.stubGlobal("fetch", /** Serve the summary at the HTTP boundary. */ async (input: RequestInfo | URL) =>
    new URL(String(input), "http://localhost").pathname.endsWith("/leaderboard/groups/summary")
      ? summary() : jsonResponse(standardPage));
  localStorage.setItem(`ge.leaderboard-grouping:${VIEWER}:custom:${ID}`, "standard");
  mountCacheReaders(<CustomBenchmarkLeaderboard benchmarkId={ID} devUserId={VIEWER} />);
  try {
    expect(await screen.findByRole("table", { name: "Ranked configurations" })).toHaveTextContent("0.7300");
    expect(summary).not.toHaveBeenCalled();
  } finally {
    await act(async () => {
      cached.resolve({ key: summaryKey, value: standardGroups, updatedAt: Date.now() - 2_000, epoch: 1 });
    });
  }

  await waitFor(() => {
    const select = screen.queryByRole<HTMLSelectElement>("combobox", { name: "Leaderboard group" });
    expect(select?.selectedOptions[0]?.textContent, "RESTORED_STANDARD_SELECTOR").toBe(name);
  });
  expect(summary).toHaveBeenCalledTimes(1);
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

/** Mount Standard Analyze and count the comparison's metadata and score reads. */
function mountStandardAnalyze(kind: OwnerKind, readSummary: (attempt: number) => Response | Promise<Response>, scores = standardPage) {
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
      return jsonResponse(scores);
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
  await screen.findByRole("table", { name: "Ranked configurations" });
  const summaries = modelReads(harness, "summary");

  await settleChange([PUBLIC_SUBJECT]);
  await waitFor(() => expect(modelReads(harness, "summary")).toBe(summaries + 1));
});

it("evicts a revoked recipient's rendered and cached model-group page", /** A private read refused after revocation removes the last rendered page. */ async () => {
  const harness = mountReaders({ viewer: VIEWER });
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
