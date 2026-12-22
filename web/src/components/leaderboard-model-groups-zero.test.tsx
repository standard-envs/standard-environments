import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { roundWire } from "@/data/custom-benchmark-rounds.test-support";
import { emitChange, installFakeEventSource, LiveQueryProvider, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { pageReplica } from "@/lib/zero-leaderboard-page.test-support";
import { loads, visitFresh } from "@/test/beacons";
import { LeaderboardGrouping } from "./leaderboard-model-groups";

const synced = vi.hoisted(() => ({ zero: undefined as unknown }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "owner" } }) }));
vi.mock("@/lib/zero-reads", () => ({ useZeroReadClient: () => synced.zero, zeroReadQueries: { leaderboards: {
  page: (args: unknown) => args,
  modelPage: /** Name the benchmark model table the query reads. */ (args: object) => ({ ...args, table: "analyze_model_stats" }),
  datasetModelPage: /** Name the dataset model table the query reads. */ (args: object) => ({ ...args, table: "analyze_dataset_model_stats" }),
} } }));

const ID = "11111111-0000-4000-8000-0000000000aa";
const GROUP = "11111111-0000-4000-8000-0000000000bb";
const SETUP = "22222222-0000-4000-8000-0000000000aa";
const PUBLIC_SETUP = "22222222-0000-4000-8000-0000000000bb";
const model = { model_provider: "openai", model_name: "gpt-test", reasoning_effort: "high" };
const group = { group_id: GROUP, name: "Reliable model", ...model, task_version_from: 2, task_version_to: 3, harness_versions: { codex: ["1"] } };
const summary = { settings_id: SETUP, version: "v1", groups: [group], task_ids: [ID], archived: false, editable: true, unavailable: false, task_count: 1 };
const noSetup = { ...summary, settings_id: null, groups: [], task_ids: [] };
const choices = { tasks: [{ task_id: ID, task_name: "Task A", org: "ge", versions: [2, 3] }], task_versions: [2, 3], harness_versions: { codex: ["1"] }, models: [model] };
const row = { configuration_id: "sha256:projected", model_group_id: GROUP, model_group_name: group.name, configuration: roundWire().configuration,
  rank: 1, mean_score: 0.42, completed_rounds: 2, covered_tasks: 2, task_count: 2, next_round_covered_tasks: 1, pass_at_k: { "2": 0.6 }, evidence: [] };
const page = { items: [row], total: 1, limit: 50, offset: 0, revision: "sha256:tasks", revisions: [], incomplete: [], unresolved_group_ids: [] };
/** A stored page row for *settingsId*, as the replica answers it. */
const stored = (settingsId: string) => ({ settingsId, page, pageId: SETUP, pageOrders: {}, scoresUpdating: false, scoresStale: false, computedAt: 1000 });

/** Mount a leaderboard whose reads answer as the API does, remembering Model groups for this viewer. */
function mount({ replica = pageReplica(() => stored(SETUP)), opening = { audience: "custom", settings_ids: { custom: SETUP } } as object, saved = summary as object, ownerKind = "custom" as "custom" | "dataset", answer = page as object, live = false } = {}) {
  synced.zero = replica;
  const initialOpening = opening as { audience: "custom" | "public" | null; settings_ids: { custom?: string; public?: string } };
  const audience = initialOpening.audience;
  localStorage.setItem(`ge.leaderboard-grouping:owner:${ownerKind}:${ID}`, JSON.stringify({ mode: "models", opening: JSON.stringify([audience, audience ? initialOpening.settings_ids[audience] ?? null : null]) }));
  const answers = { saved, choicesStatus: 200, page: answer };
  const fetch = vi.fn(async (url: string) => {
    const path = String(url);
    const body = path.endsWith("/default") ? opening : path.includes("/summary") ? answers.saved
      : path.includes("/settings") ? { ...summary, ...choices } : answers.page;
    return new Response(JSON.stringify(body), { status: path.includes("/settings") ? answers.choicesStatus : 200 });
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const grouping = <LeaderboardGrouping benchmarkId={ID} devUserId="owner" ownerKind={ownerKind} canEdit standard={<p>Standard</p>} />;
  if (live) installFakeEventSource();
  render(live ? <LiveQueryProvider client={client}>{grouping}</LiveQueryProvider> : <QueryClientProvider client={client}>{grouping}</QueryClientProvider>);
  /** The calls so far to a path ending, or a page read when none is named. */
  const reads = (suffix?: string) => fetch.mock.calls.map(([url]) => String(url)).filter((url) => {
    const path = url.split("?")[0];
    return suffix ? path.endsWith(suffix) : path.endsWith("/model-groups");
  });
  return { reads, replica, client, answers };
}

beforeEach(() => { vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test"); });
afterEach(() => { cleanup(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); localStorage.clear(); window.history.replaceState(null, "", "/"); synced.zero = undefined; });

it("opens from the stored row with no REST page read and no settings read", async () => {
  const { reads } = mount();
  await screen.findByRole("table", { name: "Ranked configurations" });
  await screen.findByRole("button", { name: /Manage model groups/ });
  expect(reads()).toHaveLength(0);
  expect(reads("/settings")).toHaveLength(0);
  expect(reads("/summary")).toHaveLength(1);
  expect(reads("/default")).toHaveLength(1);
});

it("reads the setup once on Refresh now, which the stored row's unchanged stamp would not ask for", async () => {
  const { reads } = mount();
  await screen.findByRole("table", { name: "Ranked configurations" });
  await waitFor(() => expect(reads("/summary")).toHaveLength(1));
  fireEvent.click(screen.getByRole("button", { name: "Refresh now" }));
  await waitFor(() => expect(reads("/summary")).toHaveLength(2));
  await waitFor(() => expect(reads()).toHaveLength(1));
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  expect(reads("/summary")).toHaveLength(2);
});

it("reads the editor's choices once, when the editor opens", async () => {
  const { reads } = mount();
  fireEvent.click(await screen.findByRole("button", { name: /Manage model groups/ }));
  fireEvent.click(await screen.findByRole("button", { name: "Create model group" }));
  expect(screen.getByRole("status")).toHaveTextContent("Loading model group choices");
  expect(await screen.findByRole("heading", { name: /model group/i })).toBeInTheDocument();
  expect(reads("/settings")).toHaveLength(1);
});

it("leaves the editor from a choices read that is still running or failed, which the disabled panel toggle cannot", async () => {
  const { answers } = mount();
  answers.choicesStatus = 500;
  fireEvent.click(await screen.findByRole("button", { name: /Manage model groups/ }));
  fireEvent.click(await screen.findByRole("button", { name: "Create model group" }));
  fireEvent.click(screen.getByRole("button", { name: "Close editor" }));
  expect(screen.queryByText("Loading model group choices…")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Manage model groups/ })).toBeEnabled();

  fireEvent.click(await screen.findByRole("button", { name: "Create model group" }));
  await screen.findByText(/Could not load model group choices/);
  fireEvent.click(screen.getByRole("button", { name: "Close editor" }));
  expect(screen.queryByText(/Could not load model group choices/)).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Manage model groups/ })).toBeEnabled();
});

it("makes neither a page read nor a subscription when no setup is saved, until a first save names one", async () => {
  const { reads, replica, client, answers } = mount({ opening: { audience: null, settings_ids: {} }, saved: noSetup });
  expect(await screen.findByText(/No model groups yet/)).toBeInTheDocument();
  await screen.findByRole("button", { name: /Manage model groups/ });
  expect(reads()).toHaveLength(0);
  expect(replica.requests).toHaveLength(0);

  answers.saved = summary;
  await act(async () => { await client.invalidateQueries(); });
  await waitFor(() => expect(replica.requests).toHaveLength(1));
});

it("reads no page when the saved setup holds no groups, past the fallback boundary too", async () => {
  const { reads } = mount({ replica: pageReplica(() => undefined), saved: { ...summary, groups: [] } });
  expect(await screen.findByText(/No model groups yet/)).toBeInTheDocument();
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 1000)); });
  expect(reads()).toHaveLength(0);
});

it("times the view once a setup holding no groups answers, though no page is read", async () => {
  visitFresh("/benchmarks/custom/b?view=leaderboard");
  mount({ replica: pageReplica(() => undefined), saved: { ...summary, groups: [] } });
  expect(await screen.findByText(/No model groups yet/)).toBeInTheDocument();
  await waitFor(() => expect(loads()).toHaveLength(1));
});

it("reads the setup again when a first row arrives for a setup holding no groups, which keeps none (store_model_setup)", async () => {
  const replica = pageReplica(() => undefined);
  const { reads, answers } = mount({ replica, saved: { ...summary, groups: [] } });
  expect(await screen.findByText(/No model groups yet/)).toBeInTheDocument();
  expect(reads("/summary")).toHaveLength(1);

  answers.saved = summary;
  await act(async () => { replica.publish(() => stored(SETUP)); });
  await screen.findByRole("table", { name: "Ranked configurations" });
  expect(reads("/summary")).toHaveLength(2);
  expect(reads()).toHaveLength(0);
});

it("falls back to one REST read past the boundary, and a row arriving later reads nothing more", async () => {
  const replica = pageReplica(() => undefined);
  const { reads } = mount({ replica });
  await screen.findByRole("table", { name: "Ranked configurations" }, { timeout: 2000 });
  expect(reads()).toHaveLength(1);

  await act(async () => { replica.publish(() => stored(SETUP)); });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  expect(reads()).toHaveLength(1);
  expect(reads("/summary")).toHaveLength(1);
});

it("shows Building for a setup with no stored page, and reads its page again once the build's subject fires", async () => {
  const { reads, answers } = mount({ replica: pageReplica(() => undefined), answer: { ...page, items: [], total: 0, building: true }, live: true });
  await waitFor(() => expect(streamSubjects()).toContain(`leaderboard:${ID}`));
  await act(async () => { markReady(); });
  await screen.findByText(BUILDING_PAGE);
  expect(screen.queryByRole("table", { name: "Ranked configurations" })).toBeNull();
  answers.page = page;
  await act(async () => { emitChange([`leaderboard:${ID}`]); });
  await screen.findByRole("table", { name: "Ranked configurations" });
  expect(reads()).toHaveLength(2);
});

it("reads the setup again when the row arriving later was computed after the setup was read", async () => {
  const replica = pageReplica(() => undefined);
  const { reads } = mount({ replica });
  await screen.findByRole("table", { name: "Ranked configurations" }, { timeout: 2000 });
  expect(reads("/summary")).toHaveLength(1);

  await act(async () => { replica.publish(() => ({ ...stored(SETUP), computedAt: Date.now() + 60_000 })); });
  await waitFor(() => expect(reads("/summary")).toHaveLength(2));
});

it("reads each dataset audience's own stored row", async () => {
  const replica = pageReplica((args) => stored((args as unknown as { settingsId: string }).settingsId));
  const { reads } = mount({ replica, ownerKind: "dataset", opening: { audience: "public", settings_ids: { custom: SETUP, public: PUBLIC_SETUP } }, saved: { ...summary, settings_id: PUBLIC_SETUP } });
  await screen.findByRole("table", { name: "Ranked configurations" });
  expect(replica.requests[0]).toMatchObject({ settingsId: PUBLIC_SETUP, table: "analyze_dataset_model_stats" });
  expect(reads()).toHaveLength(0);
});
