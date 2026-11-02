import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { roundWire } from "@/data/custom-benchmark-rounds.test-support";
import { modelGroupKey } from "@/data/leaderboard-model-groups";
import { LeaderboardGrouping } from "./leaderboard-model-groups";

/** Open the management panel when it is closed, then find a control inside it. */
async function findManaged(name: string) {
  const toggle = await screen.findByRole("button", { name: /Manage model groups/ });
  if (toggle.getAttribute("aria-expanded") === "false") fireEvent.click(toggle);
  return screen.findByRole("button", { name });
}

const replica = vi.hoisted(/** Share the observable metadata callback with the replica mock. */ () => ({ listener: undefined as undefined | ((row: unknown) => void) }));
vi.mock("@/lib/zero-reads", /** Supply owner metadata while keeping the real freshness hook and REST reads. */ () => ({
  useZeroReadClient: /** Return a connected metadata replica. */ () => zero,
  zeroReadQueries: { modelGroupSettings: { get: /** Retain the subscribed settings identifier. */ (args: unknown) => args } },
}));
const zero = {
  connection: { state: { current: { name: "connected" }, subscribe: /** Keep this fixture connected for its mounted lifetime. */ () => vi.fn() } },
  materialize: /** Capture the real freshness hook's metadata subscription. */ () => ({
    addListener: /** Expose metadata delivery to each test. */ (listener: (row: unknown) => void) => { replica.listener = listener; return vi.fn(); }, destroy: vi.fn(),
  }),
};
const ID = "11111111-0000-4000-8000-0000000000aa";
const GROUP = "11111111-0000-4000-8000-0000000000bb";
const AUTHORIZED = "11111111-0000-4000-8000-0000000000cc";
const model = { model_provider: "openai", model_name: "gpt-test", reasoning_effort: "high" };
const group = { group_id: GROUP, name: "Reliable model", ...model, task_version_from: 2, task_version_to: 3, harness_versions: { codex: ["1"] } };
const settings = { settings_id: GROUP, version: "v1", groups: [group], task_ids: [ID], archived: false, editable: true, unavailable: false,
  tasks: [{ task_id: ID, task_name: "Task A", org: "ge", versions: [2, 3] }], task_versions: [2, 3], harness_versions: { codex: ["1"] }, models: [model] };

/** Match production aggregate rows while varying only authorized trial evidence and scores. */
function page(trialId = ID, score = 0.42) {
  return { items: [{ configuration_id: "sha256:projected", model_group_id: GROUP, model_group_name: group.name, configuration: roundWire().configuration,
    rank: 1, mean_score: score, completed_rounds: 1, covered_tasks: 1, task_count: 1, next_round_covered_tasks: 0, pass_at_k: {},
    evidence: [{ task_id: ID, task_name: "Task A", trial_id: trialId, job_id: ID, group_id: GROUP, round_number: 1, score, included: true, task_version: 2 }] }],
    total: 1, limit: 50, offset: 0, revision: "sha256:tasks", revisions: [], incomplete: [], unresolved_group_ids: [] };
}

afterEach(/** Release mounted owner subscriptions and fixture globals. */ () => { cleanup(); vi.unstubAllGlobals(); localStorage.clear(); replica.listener = undefined; window.history.replaceState(null, "", "/"); });

it.each([
  ["custom", "custom", false, true], ["custom", "custom", true, true], ["custom", "custom", true, false],
  ["dataset", "custom", false, true], ["dataset", "custom", true, true], ["dataset", "custom", true, false],
  ["dataset", "public", false, true], ["dataset", "public", true, true], ["dataset", "public", true, false],
] as const)("refreshes %s/%s preview evidence with unchanged tasks and settings, pending=%s, changed saved evidence=%s", /** Discard private preview evidence after metadata refresh while preserving the editable draft. */ async (ownerKind, audience, pendingPreview, changedSavedEvidence) => {
  localStorage.setItem(`ge.leaderboard-grouping:owner:${ownerKind}:${ID}`, "models");
  window.history.replaceState(null, "", `/?leaderboard_models_audience=${audience}`);
  let revoked = false; let previewCalls = 0; let pageReads = 0; let release!: (value: object) => void;
  const pending = new Promise<object>(/** Hold the response authorized before evidence was revoked. */ (resolve) => { release = resolve; });
  const fetch = vi.fn(/** Serve unchanged settings and independently refreshed trial evidence. */ async (url: string, init?: RequestInit) => {
    let result: object;
    if (url.includes("/settings")) result = settings;
    else if (url.includes("/preview") && init?.method === "POST") {
      previewCalls += 1;
      result = pendingPreview && previewCalls === 2 ? await pending : revoked ? page(AUTHORIZED, 0.88) : page();
    } else { pageReads += 1; result = revoked || !changedSavedEvidence ? page(AUTHORIZED, 0.81) : page(); }
    return new Response(JSON.stringify(result));
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ownerKey = modelGroupKey(ownerKind, "owner", ID, audience);
  const standardKey = ["custom-benchmarks", "owner", ID, "leaderboard", "standard"];
  const standard = { evidence: "independent Standard snapshot" };
  client.setQueryData(standardKey, standard);
  render(<QueryClientProvider client={client}><LeaderboardGrouping benchmarkId={ID} devUserId="owner" ownerKind={ownerKind} isAdmin standard={<p>Original Standard leaderboard</p>} /></QueryClientProvider>);
  await waitFor(/** Wait for the settings subscription before delivering its initial row. */ () => expect(replica.listener).toBeDefined());
  await act(/** Establish initial metadata and complete its owner refresh. */ async () => { replica.listener!({ id: GROUP, dirty: false, updatedAt: 1, computedAt: 1 }); });
  await waitFor(/** Finish initial owner reads before opening the draft. */ () => expect(client.isFetching()).toBe(0));
  fireEvent.click(await findManaged("Edit Reliable model"));
  const editor = screen.getByRole("region", { name: "Model group editor" });
  fireEvent.change(within(editor).getByLabelText("Group name"), { target: { value: "Unsaved model" } });
  fireEvent.click(within(editor).getByRole("button", { name: "Preview" }));
  await within(editor).findByRole("heading", { name: "Preview" });
  fireEvent.click(within(editor).getByText("Details", { selector: "summary" }));
  expect(within(editor).getByRole("link", { name: "Trial" })).toHaveAttribute("href", `/trials/${ID}`);
  if (pendingPreview) {
    fireEvent.click(within(editor).getByRole("button", { name: "Preview" }));
    await waitFor(/** Confirm the second preview is pending before revoking evidence. */ () => expect(previewCalls).toBe(2));
  }
  const readsBeforeRevocation = pageReads;
  revoked = true;
  await act(/** Reconcile revoked trial visibility through the actual owner metadata hook. */ async () => { replica.listener!({ id: GROUP, dirty: true, updatedAt: 2, computedAt: 1 }); });
  await screen.findAllByText("0.8100");
  await waitFor(/** Complete the successful evidence refresh with the same settings and visible tasks. */ () => expect(client.isFetching()).toBe(0));
  expect(pageReads).toBe(readsBeforeRevocation + 1);
  expect(client.getQueryData([...ownerKey, "settings"])).toEqual(settings);
  expect(within(editor).queryByRole("heading", { name: "Preview" })).not.toBeInTheDocument();
  expect(within(editor).queryByRole("link", { name: "Trial" })).not.toBeInTheDocument();
  if (pendingPreview) {
    await act(/** Deliver the stale response after the authorized page has refreshed. */ async () => { release(page()); });
    await waitFor(/** Wait for the stale request to release the editor controls. */ () => expect(within(editor).getByRole("button", { name: "Preview" })).toBeEnabled());
    expect(within(editor).queryByRole("heading", { name: "Preview" })).not.toBeInTheDocument();
  }
  expect(within(editor).getByLabelText("Group name")).toHaveValue("Unsaved model");
  expect(within(editor).getByLabelText("Task A")).toBeChecked();
  fireEvent.click(within(editor).getByRole("button", { name: "Preview" }));
  expect(await within(editor).findAllByText("0.8800")).toHaveLength(2);
  fireEvent.click(within(editor).getByText("Details", { selector: "summary" }));
  expect(within(editor).getByRole("link", { name: "Trial" })).toHaveAttribute("href", `/trials/${AUTHORIZED}`);
  await act(/** Retain the authorized preview when identical metadata is delivered again. */ async () => { replica.listener!({ id: GROUP, dirty: true, updatedAt: 2, computedAt: 1 }); });
  expect(within(editor).getByRole("heading", { name: "Preview" })).toBeInTheDocument();
  const preview = fetch.mock.calls.filter(/** Read the final authorized preview write. */ ([url]) => url.includes("/preview")).at(-1)!;
  expect(JSON.parse(preview[1]!.body as string)).toEqual({ version: "v1", task_ids: [ID], groups: [{ ...group, name: "Unsaved model" }] });
  expect(fetch.mock.calls.every(/** Keep all requests within dedicated model-group routes. */ ([url]) => url.includes("/model-groups"))).toBe(true);
  expect(client.getQueryData(standardKey)).toEqual(standard);
  expect(client.getQueryState(standardKey)?.isInvalidated).toBe(false);
});
