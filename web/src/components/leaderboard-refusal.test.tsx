import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import standardPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import standardGroups from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";
import { BenchmarkSession } from "@/lib/benchmark-session";
import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";
import { useLeaderboardComparison } from "./leaderboard-group-bar";
import { CustomBenchmarkLeaderboard } from "./custom-benchmark-leaderboard";
import { ModelGroupsLeaderboard } from "./leaderboard-model-groups";
import { ID, page as modelPage, settings, SETUP } from "./leaderboard-model-groups.test-support";

const synced = vi.hoisted(() => ({ zero: undefined as unknown }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "owner", role: "contributor", canReview: false } }) }));
vi.mock("@/lib/zero-reads", () => ({ useZeroRows: () => undefined, useZeroReadClient: () => synced.zero, zeroReadQueries: { leaderboards: {
  page: (args: unknown) => args, datasetPage: (args: unknown) => args, modelPage: (args: unknown) => args, datasetModelPage: (args: unknown) => args,
} } }));

type Kind = "Standard custom" | "Standard dataset" | "Model";
type Args = Parameters<typeof pageRow>[0] & { datasetId?: string; settingsId?: string };
const KINDS: Kind[] = ["Standard custom", "Standard dataset", "Model"];
const [group] = standardGroups.groups;
/** Match the group list a dataset's one group route returns. */
const datasetGroups = { version: "v1", archived: false, groups: [{ ...group, kind: "public", version: "v1", editable: false }],
  tasks: [], run_groups: [], task_versions: [1], harness_versions: {} };

/** A JSON answer with *status*. */
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
/** The refusal a reader without access gets. */
const refusal = () => json({ detail: "Access refused" }, 403);
/** The row Zero replicates for any board's page, at page version *version*. */
const stored = (version = 1) => (args: Args) => args.settingsId
  ? { settingsId: args.settingsId, page: modelPage(), pageId: `version-${version}`, pageOrders: {}, scoresUpdating: false, scoresStale: false, computedAt: version * 1000 }
  : { ...pageRow(args, { calculation: version }), datasetId: args.datasetId };

/** A Standard comparison drawn as its pages draw it: rows, or Try again when the read failed. */
function Standard({ id, kind, enabled }: { id: string; kind: "custom" | "dataset"; enabled?: boolean }) {
  const { query, retry } = useLeaderboardComparison({ benchmarkId: id, ownerKind: kind, devUserId: "owner", enabled });
  if (query.isPending) return null;
  if (query.isError) return <button onClick={() => void retry()}>Try again</button>;
  return <table aria-label="Ranked configurations"><tbody><tr><td>{query.data.items.length}</td></tr></tbody></table>;
}

/** One board in a region named by its id. */
function Board({ kind, id = ID }: { kind: Kind; id?: string }) {
  return <section aria-label={id}>{kind === "Model" ? <ModelGroupsLeaderboard benchmarkId={id} devUserId="owner" />
    : <Standard id={id} kind={kind === "Standard dataset" ? "dataset" : "custom"} />}</section>;
}

/** Which of a board's reads *path* is, as the API routes them. */
function readOf(path: string): "page" | "summary" | "other" {
  if (/\/(model-groups|custom-benchmarks\/[^/]+\/leaderboard|groups\/[^/]+\/leaderboard)$/.test(path)) return "page";
  return /\/(groups|summary)$/.test(path) ? "summary" : "other";
}

/** Serve every board's reads, counting them by board and read; *answer* overrides one. */
function serve(answer: (read: { id: string; read: "page" | "summary" }) => Response | Promise<Response> | undefined) {
  const reads: string[] = [];
  vi.stubGlobal("fetch", async (input: string) => {
    const path = new URL(String(input), "http://localhost").pathname;
    const id = /(?:custom-benchmarks|datasets)\/([^/]+)/.exec(path)![1], read = readOf(path), model = path.includes("/model-groups");
    if (read === "other") return json({ audience: "custom", settings_ids: { custom: SETUP } });
    reads.push(`${id} ${read}`);
    const given = answer({ id, read });
    if (given) return given;
    if (read === "page") return json(model ? modelPage() : standardPage);
    return json(model ? settings() : path.includes("/datasets/") ? datasetGroups : standardGroups);
  });
  return { /** How often a board's read was made. */ count: (read: "page" | "summary", id = ID) => reads.filter((made) => made === `${id} ${read}`).length, reads };
}

/** Mount boards on one client, as a tab does. */
function mount(boards: React.ReactNode, session = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>{session ? <BenchmarkSession>{boards}</BenchmarkSession> : boards}</QueryClientProvider>);
  return client;
}

/** The table a board shows, if any. */
const table = (id = ID) => screen.getByRole("region", { name: id }).querySelector("table");
/** Let every read and render already started finish. */
const settle = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 30)); });

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  vi.stubGlobal("BroadcastChannel", undefined);
  window.history.replaceState(null, "", `/?leaderboard_group=${group.group_id}`);
});
afterEach(() => { cleanup(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); localStorage.clear(); window.history.replaceState(null, "", "/"); synced.zero = undefined; });

it.each(KINDS)("shows a refused %s page again only once REST answers the one read its Zero row caused", async (kind) => {
  const replica = pageReplica(() => undefined);
  synced.zero = replica;
  let answer: () => Response | Promise<Response> = refusal;
  const { count } = serve(({ read }) => read === "page" ? answer() : undefined);
  mount(<Board kind={kind} />);
  await waitFor(() => expect(count("page")).toBe(1));
  await settle();

  const granted = Promise.withResolvers<Response>();
  answer = () => granted.promise;
  await act(async () => { replica.publish(stored() as never); });
  await settle();
  expect(table()).toBeNull();
  expect(count("page")).toBe(2);

  await act(async () => { granted.resolve(json(kind === "Model" ? modelPage() : standardPage)); });
  await waitFor(() => expect(table()).not.toBeNull());
  expect(count("page")).toBe(2);
});

it.each(KINDS)("asks for a refused %s page again at each new row version, not when the same row repeats", async (kind) => {
  const replica = pageReplica(() => undefined);
  synced.zero = replica;
  let status = 403;
  const { count } = serve(({ read }) => read === "page" ? json({ detail: "No answer" }, status) : undefined);
  mount(<Board kind={kind} />);
  await waitFor(() => expect(count("page")).toBe(1));

  /** The page reads made once Zero has delivered the row at *version*. */
  const readsAfter = async (version: number) => {
    await act(async () => { replica.publish(stored(version) as never); });
    await settle();
    expect(table()).toBeNull();
    return count("page");
  };
  expect(await readsAfter(1)).toBe(2);
  expect(await readsAfter(1)).toBe(2);
  // A read that fails without an answer leaves the refusal standing.
  status = 503;
  expect(await readsAfter(2)).toBe(3);
  expect(await readsAfter(2)).toBe(3);
});

it.each(KINDS)("shows a %s board whose list was refused again once REST answers the one read its Zero row caused", async (kind) => {
  const replica = pageReplica(() => undefined);
  synced.zero = replica;
  let answer: () => Response | Promise<Response> = refusal;
  const { count } = serve(({ read }) => read === "summary" ? answer() : undefined);
  mount(<Board kind={kind} />);
  await waitFor(() => expect(count("summary")).toBe(1));
  await settle();

  const granted = Promise.withResolvers<Response>();
  answer = () => granted.promise;
  await act(async () => { replica.publish(stored() as never); });
  await settle();
  expect(table()).toBeNull();
  expect(count("summary")).toBe(2);

  await act(async () => { granted.resolve(json(kind === "Model" ? settings() : kind === "Standard dataset" ? datasetGroups : standardGroups)); });
  await waitFor(() => expect(table()).not.toBeNull());
  expect(count("summary")).toBe(2);
});

const REFUSED = "11111111-0000-4000-8000-0000000000d1", LISTED = "11111111-0000-4000-8000-0000000000d2";

// A 403 purges every benchmark read in the tab, so each board hides and asks again; a page refused while its
// list is allowed (LISTED) must not be asked again by the list coming back.
it.each([
  ["Standard custom", { summary: 1, page: 0 }, 1],
  ["Model", { summary: 2, page: 2 }, 2],
] as const)("shows an allowed %s board again after two others are refused, then reads nothing more", async (kind, refused, listed) => {
  window.history.replaceState(null, "", "/");
  synced.zero = pageReplica(((args: Args) => args.benchmarkId === ID || args.settingsId === SETUP ? stored()(args) : undefined) as never);
  const { count, reads } = serve(({ id, read }) => id === REFUSED || (id === LISTED && read === "page") ? refusal() : undefined);
  mount([ID, REFUSED, LISTED].map((id) => <Board key={id} kind={kind} id={id} />), true);
  await settle(); await settle();

  expect([ID, REFUSED, LISTED].map((id) => table(id) !== null)).toEqual([true, false, false]);
  expect({ summary: count("summary", REFUSED), page: count("page", REFUSED) }).toEqual(refused);
  expect(count("page", LISTED)).toBe(listed);
  const made = reads.length;
  await settle(); await settle();
  expect(reads).toHaveLength(made);
});

/** Have the server refuse one more read of *queryKey*. */
const refuse = (client: QueryClient, queryKey: readonly unknown[]) => client.fetchQuery({ queryKey, queryFn: /** Refuse. */ () => {
  throw Object.assign(new Error("Access refused"), { status: 403 });
} }).catch(/** The refusal is the answer. */ () => undefined);

it.each(KINDS)("asks once more for a %s page already read when another page of it is refused", async (kind) => {
  synced.zero = pageReplica(() => undefined);
  const { count } = serve(() => undefined);
  const client = mount(<Board kind={kind} />);
  await waitFor(() => expect(table()).not.toBeNull());
  expect(count("page")).toBe(1);

  const { queryKey } = client.getQueryCache().getAll().find((query) => (query.queryKey.at(-1) as { offset?: number }).offset === 0)!;
  await act(() => refuse(client, [...queryKey.slice(0, -1), { ...(queryKey.at(-1) as object), offset: 50 }]));
  await waitFor(() => expect(table()).not.toBeNull());
  expect(count("page")).toBe(2);
});

it.each(["Standard custom", "Model"] as const)("asks for an allowed %s board again when a second purge cancels the read the first one caused", async (kind) => {
  synced.zero = pageReplica(((args: Args) => stored()(args)) as never);
  let onRead = () => {};
  serve(() => { onRead(); return undefined; });
  const client = mount(<Board kind={kind} />, true);
  await waitFor(() => expect(table()).not.toBeNull());
  await settle();

  // The second refusal lands before React has drawn the read it cancels.
  onRead = () => { onRead = () => {}; void refuse(client, ["custom-benchmarks", "owner", "second"]); };
  await act(() => refuse(client, ["custom-benchmarks", "owner", "first"]));
  await settle(); await settle();
  expect(table()).not.toBeNull();
});

it.each([
  ["Standard custom", "Try again"], ["Standard dataset", "Try again"], ["Model", "Retry model group settings"], ["Model", "Retry model group leaderboard"],
] as const)("shows a %s board again on one %s after its list and page were both refused", async (kind, button) => {
  synced.zero = pageReplica(() => undefined);
  let allowed = false;
  const { reads } = serve(() => allowed ? undefined : refusal());
  mount(<Board kind={kind} />, true);
  await screen.findByRole("button", { name: button });
  await settle();

  allowed = true;
  const made = reads.length;
  fireEvent.click(screen.getByRole("button", { name: button }));
  await settle();
  // Model groups read their setup again at every page change, this one included.
  expect(reads.slice(made)).toEqual([`${ID} summary`, `${ID} page`, ...(kind === "Model" ? [`${ID} summary`] : [])]);
  expect(table()).not.toBeNull();
});

it("reads nothing for a disabled board when a refusal elsewhere purges its cached list", async () => {
  synced.zero = pageReplica(() => undefined);
  const { reads } = serve(() => undefined);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** One Standard board in the tab, read or not. */
  const tab = (enabled: boolean) => <QueryClientProvider client={client}><BenchmarkSession><Standard id={ID} kind="custom" enabled={enabled} /></BenchmarkSession></QueryClientProvider>;
  const { rerender } = render(tab(true));
  await screen.findByRole("table");
  rerender(tab(false));
  await settle();

  const made = reads.length;
  await act(() => refuse(client, ["custom-benchmarks", "owner", "another"]));
  await settle();
  expect(reads.slice(made)).toEqual([]);
  const list = client.getQueryCache().getAll().find((query) => query.queryKey.includes("groups-summary"))!;
  expect(list.state.error).toMatchObject({ status: 401, purged: true });
});

it.each(["Standard custom", "Model custom", "Model dataset"] as const)(
  "keeps %s workflow choices when Zero disconnects during a REST fallback",
  async (kind) => {
    const replica = pageReplica(() => undefined);
    synced.zero = replica;
    const pendingPage = Promise.withResolvers<void>();
    const workflows = { modes: ["team"], roles: ["builder"], label_keys: [], steps: [], counts: { team: 1 } };
    const model = kind !== "Standard custom";
    if (!model) localStorage.setItem(`ge.leaderboard-grouping:owner:custom:${ID}`,
      JSON.stringify({ mode: "standard", opening: JSON.stringify(["custom", SETUP]) }));
    const address = `?leaderboard_group=${group.group_id}&group_by=role&min_score=0.2`;
    const ownerKind = kind === "Model dataset" ? "dataset" : "custom";
    const route = ownerKind === "dataset" ? "/benchmarks/" : "/benchmarks/custom/";
    window.history.replaceState(null, "", route + ID + address);
    const page = model ? modelPage() : standardPage;
    const summary = model ? settings() : standardGroups;
    const { count } = serve(({ read }) => read === "page"
      ? pendingPage.promise.then(() => json({ ...page, workflows }))
      : json({ ...summary, workflows }));
    mount(model ? <ModelGroupsLeaderboard benchmarkId={ID} devUserId="owner" ownerKind={ownerKind} />
      : <CustomBenchmarkLeaderboard benchmarkId={ID} devUserId="owner" />);

    await waitFor(() => expect(count("page")).toBeGreaterThan(0));
    await waitFor(() => expect(screen.getByRole("button", { name: "Clear filters" })).toBeVisible());
    const before = count("page");
    await act(async () => replica.disconnect());
    await waitFor(() => expect(count("page")).toBeGreaterThan(before));
    expect(window.location.search).toBe(address);
    expect(screen.getByRole("button", { name: "Clear filters" })).toBeVisible();
    expect(screen.queryByRole("table", { name: "Ranked configurations" })).not.toBeInTheDocument();
    await act(async () => pendingPage.resolve());
    expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeVisible();
    expect(screen.getByRole("combobox", { name: "Group by" })).toHaveValue("role");
  },
);

it.each(["Standard custom", "Model custom", "Model dataset"] as const)(
  "keeps new %s filters after a withdrawn replica recovers through REST",
  async (kind) => {
    const replica = pageReplica(stored() as never);
    synced.zero = replica;
    const workflows = { modes: ["team"], roles: ["builder"], label_keys: [], steps: [], counts: { team: 1 } };
    const model = kind !== "Standard custom";
    if (!model) localStorage.setItem(`ge.leaderboard-grouping:owner:custom:${ID}`,
      JSON.stringify({ mode: "standard", opening: JSON.stringify(["custom", SETUP]) }));
    window.history.replaceState(null, "", `/benchmarks/custom/${ID}?leaderboard_group=${group.group_id}&group_by=role`);
    const { count } = serve(({ read }) => {
      if (read === "page") return json({ ...(model ? modelPage() : standardPage), workflows });
      if (read === "summary") return json({ ...(model ? settings() : standardGroups), workflows });
      return undefined;
    });
    const ownerKind = kind === "Model dataset" ? "dataset" : "custom";
    mount(<section aria-label={ID}>{model ? <ModelGroupsLeaderboard benchmarkId={ID} devUserId="owner"
      ownerKind={ownerKind} /> : <CustomBenchmarkLeaderboard benchmarkId={ID} devUserId="owner" />}</section>);
    await screen.findByRole("table", { name: "Ranked configurations" });
    const before = count("page");
    await act(async () => { replica.publish(() => undefined); });
    await waitFor(() => expect(new URLSearchParams(window.location.search).has("group_by")).toBe(false));
    await waitFor(() => expect(count("page")).toBeGreaterThan(before));
    await screen.findByRole("table", { name: "Ranked configurations" });
    fireEvent.change(await screen.findByLabelText("Minimum score"), { target: { value: "0.2" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply filters" }));
    expect(new URLSearchParams(window.location.search).get("min_score")).toBe("0.2");
    expect(await screen.findByRole("button", { name: "Clear filters" })).toBeVisible();
  },
);
