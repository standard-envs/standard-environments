import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { model, openRouterAgent } from "./agent-selector.test-support";
import { emitChange, installFakeEventSource, LiveQueryProvider, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { TeamSetup } from "./team-planner";
import * as client from "@/data/client";
import * as runGroups from "@/data/run-groups-client";
import { SelectionRun } from "@/app/(app)/tasks/selection-run";
import { ownTask } from "@/app/(app)/tasks/page.test-support";
import * as customBenchmarks from "@/data/custom-benchmarks-client";
import { customBenchmark } from "@/data/custom-benchmarks.test-support";
import type { AgentRosterEntry } from "@/contracts";

const key = "c44d6bba-372d-4645-be3d-1867299e9067";
const wire = { harness: "other", provider_model_id: "vendor/model", options: { reasoning_effort: "medium" }, credential_id: key, gateway: "litellm" };

const vault = vi.hoisted(() => ({
  credentials: [] as { id: string; label: string; usable: boolean; provider: string; kind: string }[],
  endpoints: [{ id: "one", label: "studio box", serverKind: "unsloth_studio", models: [{ gatewayAlias: "sh-1a2b3c4d-qwen3-8b-gguf", modelId: "unsloth/Qwen3-8B-GGUF" }] }],
}));
/** `state` is GCP Batch's: the API reports `can_prepare` for no other lane. */
const lanes = vi.hoisted(() => ({ supported: false, state: { ready: true } as { ready: boolean; canPrepare?: boolean; reason?: string } }));
const picker = vi.hoisted(() => ({
  rows: new Map<string, unknown>(), rowErrors: new Map<string, Error>(),
}));
/** Each call of the two hooks that start the roster and catalog reads. */
const reads = vi.hoisted(() => ({ roster: vi.fn(), catalog: vi.fn() }));
/** Each mounted instance of Run setup's roster hook, so a test can count them. */
const rosterReads = vi.hoisted(() => new Set<string>());
vi.mock("./run-setup", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./run-setup")>();
  const { useId } = await import("react");
  return { ...actual, useTargetPick: (...args: Parameters<typeof actual.useTargetPick>) => {
    rosterReads.add(useId());
    return actual.useTargetPick(...args);
  } };
});
vi.mock("@/data/run-groups-hooks", () => ({
  useExecutionLanes: () => ({ data: { lanes: [
    { provider: "docker", label: "Docker", ready: true, supportsTeamHarness: lanes.supported },
    { provider: "gcpbatch", label: "GCP Batch", ...lanes.state, supportsTeamHarness: lanes.supported, takesProvisioningModel: true },
  ] }, isPending: false, error: null }),
}));
vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({
  MAX_SUBSET_TASKS: 500,
  BenchmarkRunLauncher: () => <button>Ordinary comparison</button>,
}));
vi.mock("@/data/hooks", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/data/hooks")>()),
  useJudgeCatalog: () => ({ data: [{
    id: "codex", label: "Codex", state: "live", credentialProvider: "openai", credentialKinds: ["api_key"],
    credentialRequired: true, effortSelector: "CODEX_MODEL_EFFORT", effortValues: ["medium", "high"],
    defaultEffort: "medium", models: [{ slug: "gpt-5.4", efforts: ["medium", "high"] }],
  }] }),
  useVault: () => ({ resources: vault }),
  usePickerRoster: () => {
    reads.roster();
    return { verdicts: [], unreadable: [], isPending: false, rows: picker.rows, rowErrors: picker.rowErrors };
  },
}));
vi.mock("@/data/agent-catalog-hooks", () => ({ useAgentCatalog: () => { reads.catalog(); return {}; } }));
vi.mock("./agent-selector", () => ({
  AgentSelector: ({ endpoints, onTargetsChange }: { endpoints?: { label: string }[]; onTargetsChange: (value: object[]) => void }) => <>
    {endpoints?.map(({ label }) => <span key={label}>Server {label}</span>)}
    <button onClick={() => onTargetsChange([{ harness: "other", providerModelId: "vendor/model", credentialId: key, gateway: "litellm", options: { reasoning_effort: "medium" } }])}>Pick alternate</button>
    <button onClick={() => onTargetsChange([{ harness: "other", providerModelId: "vendor/other", credentialId: key, gateway: "litellm", options: { reasoning_effort: "medium" } }])}>Pick listed</button>
    <button onClick={() => onTargetsChange([{ harness: "other", providerModelId: "vendor/model", credentialId: key }])}>Pick native</button>
    <button onClick={() => onTargetsChange([{ harness: "other", providerModelId: "vendor/model", options: { reasoning_effort: "medium" } }])}>Pick unkeyed</button>
    <button onClick={() => onTargetsChange([{ harness: "other", providerModelId: "vendor/model", credentialId: key, gateway: "litellm" }])}>Pick unlevelled</button>
    <button onClick={() => onTargetsChange([{ harness: "other", providerModelId: "vendor/model" }])}>Pick unlevelled unkeyed</button>
    <button onClick={() => onTargetsChange([{ harness: "other", providerModelId: "sh-1a2b3c4d-qwen3-8b-gguf", gateway: "litellm" }])}>Pick self-hosted</button>
  </>,
}));

const member = { name: "lead", cli: "cli-one", model: "one", start: "now", role: "lead", reasoning: "high", model_in_command: true, reasoning_in_command: true };
const members = [member, { ...member, name: "worker", model: "two", reasoning_in_command: false }, { ...member, name: "fixed", cli: "script", model: null }];
const task = { id: "first", title: "Alpha", version: 2, tags: ["team-harness"] };
const second = { ...task, id: "second", title: "Beta" };

/** Capture every request, including any accidental job submission. */
function setup(tasks = [task], source?: { kind: "custom"; id: string }, live?: QueryClient, team: readonly object[] = members,
  seatKeys: Record<string, object> = {}) {
  vault.credentials = [{ id: key, label: "Lab key", usable: true, provider: "openai", kind: "api_key" }];
  const fetch = vi.fn<(path: string, opts: RequestInit) => Promise<Response>>(async () => {
    const entry = { members: team, lineups: "1", trials: "1", experiment: "authored = true",
      compute: { machine_type: "e2-standard-16", vcpus: 16, memory_mib: 65536, peak_vms: 2, peak_vcpus: 32, peak_memory_mib: 131072 },
      pricing: { priced_seats: 1, unpriced_seats: 2, seats: [
        { name: "lead", model: "gpt", input_usd_per_million: "2", output_usd_per_million: "8" },
        { name: "worker", model: "unknown", input_usd_per_million: null, output_usd_per_million: null },
        { name: "fixed", model: null, input_usd_per_million: null, output_usd_per_million: null },
      ], judge: null }, seat_keys: seatKeys,
    };
    const planned = Object.fromEntries([...tasks, task, second].map(({ id }) => [id, entry]));
    return Response.json({ tasks: planned, trials: String(tasks.length) });
  });
  vi.stubGlobal("fetch", fetch);
  const Provider = live ? LiveQueryProvider : QueryClientProvider;
  render(<Provider client={live ?? new QueryClient()}>
    <TeamSetup tasks={tasks} devUserId="owner" source={source}><button>Run ordinary task</button></TeamSetup>
  </Provider>);
  return fetch;
}

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); picker.rows = new Map(); rosterReads.clear(); lanes.state = { ready: true }; });

/** Browse replacement runtimes without committing a pick. */
function browse() {
  fireEvent.click(screen.getByRole("button", { name: "Change harness or model" }));
}

const lacks = "Lab key does not offer vendor/model; pick a model it lists or another key.";

/** A harness on a saved key as `GET /agents` sends it: the key's route lists bare ids, no model objects. */
function keyed(choices: string[], truncated = false): AgentRosterEntry {
  return {
    ...openRouterAgent("other", []), credentialProvider: undefined, satisfyingCredentialId: undefined,
    satisfyingCredentialSource: undefined,
    modelCatalog: { state: "gateway_proven", choices: [], freshness: "fresh", models: [] },
    modelRoutes: [{ provider: "openrouter", credentialId: key, credentialLabel: "Lab key", gateway: "litellm",
      catalog: { state: "gateway_proven", choices, freshness: "fresh", truncated, observedAt: "2026-12-23T12:00:00Z" } }],
  };
}

it("shows why Run setup refuses a seat's pick on its row and in the preview, and still submits", async () => {
  lanes.supported = true;
  picker.rows = new Map([["other", keyed(["vendor/other"])]]);
  setup([task], { kind: "custom", id: "benchmark" });
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  expect(screen.getByLabelText("Configure lead")).toHaveAccessibleDescription(expect.stringContaining(lacks));
  expect(screen.getByLabelText("Configure worker")).not.toHaveTextContent("does not offer");
  fireEvent.click(screen.getByText("Show details"));
  const preview = await screen.findByRole("region", { name: "Run details" });
  expect(within(preview).getByText(lacks)).toBeVisible();
  expect(screen.getByRole("button", { name: "Launch" })).toBeEnabled();
});

it("hands a seat's picker the viewer's own servers", async () => {
  setup();
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  expect(screen.getByText("Server studio box")).toBeVisible();
});

it("names a self-hosted seat's own model and its server on its row and in the preview", async () => {
  const fetch = setup();
  const row = await screen.findByLabelText("Configure lead");
  fireEvent.click(row);
  browse();
  fireEvent.click(screen.getByText("Pick self-hosted"));
  expect(within(row).getByText("other · Qwen3-8B-GGUF · default effort")).toBeVisible();
  expect(row).toHaveAccessibleDescription(expect.stringContaining("Unsloth Studio · studio box"));
  fireEvent.click(screen.getByText("Show details"));
  const preview = await screen.findByRole("region", { name: "Run details" });
  expect(within(preview).getByText("other · Qwen3-8B-GGUF · default effort · Unsloth Studio · studio box")).toBeVisible();
  expect(fetch.mock.lastCall?.[1].body).toContain('"provider_model_id":"sh-1a2b3c4d-qwen3-8b-gguf"');
});

it("says nothing about a model a cut roster page does not show", async () => {
  picker.rows = new Map([["other", keyed(["vendor/other"], true)]]);
  setup();
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent("does not offer");
});

it("re-reads the seats' rows on a listings change with no picker open", async () => {
  installFakeEventSource();
  const client = new QueryClient();
  setup([task], undefined, client);
  const row = await screen.findByLabelText("Configure lead");
  fireEvent.click(row);
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  fireEvent.click(row);
  await waitFor(() => expect(streamSubjects()).toContain("listings:owner"));
  act(() => markReady());
  const seatRow = ["agents", "owner", "models", "other"];
  client.setQueryData(seatRow, {});
  act(() => emitChange(["listings:owner"]));
  await waitFor(() => expect(client.getQueryState(seatRow)?.isInvalidated).toBe(true));
});

it.each(["credentials:owner", "listings:owner"])("reads the preview again on a %s change", async (subject) => {
  installFakeEventSource();
  const client = new QueryClient();
  const fetch = setup([task], undefined, client);
  await screen.findByLabelText("Configure lead");
  await waitFor(() => expect(streamSubjects()).toContain(subject));
  act(() => markReady());
  // The newly ready stream's own catch-up settles first, so the change's read is counted alone.
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const before = fetch.mock.calls.length;
  act(() => emitChange([subject]));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(before + 1));
  expect(fetch.mock.calls.at(-1)?.[0]).toContain("/team-plans");
});

it("points each seat row's description only at elements on the page", async () => {
  setup();
  const described = (await screen.findByLabelText("Configure lead")).getAttribute("aria-describedby")!.split(" ");
  expect(described.filter((id) => !document.getElementById(id))).toEqual([]);
});

it("starts no roster or catalog read until a seat has a pick, and keeps the open picker", async () => {
  picker.rows = new Map([["other", keyed(["vendor/other"])]]);
  reads.roster.mockClear();
  reads.catalog.mockClear();
  setup();
  const row = await screen.findByLabelText("Configure lead");
  expect([reads.roster.mock.calls.length, reads.catalog.mock.calls.length, rosterReads.size]).toEqual([0, 0, 0]);
  fireEvent.click(row);
  browse();
  const choose = screen.getByText("Pick alternate");
  expect(rosterReads.size).toBe(0);
  fireEvent.click(choose);
  expect(rosterReads.size).toBe(1);
  expect(row).toHaveTextContent(lacks);
  expect(screen.getByText("Pick alternate")).toBe(choose);
  const reset = screen.getByRole("button", { name: "Use task default" });
  fireEvent.click(reset);
  expect(row).not.toHaveTextContent("does not offer");
  expect(screen.getByText("Use task default")).toBe(reset);
  expect(screen.getByLabelText("Credential")).toHaveValue("");
  expect(screen.queryByText("Pick alternate")).toBeNull();
});

it("reads the roster once for every picked seat of every version", async () => {
  picker.rows = new Map([["other", keyed(["vendor/other"])]]);
  setup(Array.from({ length: 6 }, (_, n) => ({ ...task, id: `v${n}`, title: `Team ${n}` })));
  for (const seat of ["lead", "worker"]) {
    fireEvent.click(await screen.findByLabelText(`Configure ${seat}`));
    browse();
    fireEvent.click(screen.getByText("Pick alternate"));
  }
  fireEvent.click(screen.getByRole("button", { name: "Apply to 6 matching teams" }));
  fireEvent.click(screen.getByText("Show details"));
  const preview = await screen.findByRole("region", { name: "Run details" });
  expect(within(preview).getAllByText(lacks)).toHaveLength(12);
  expect(rosterReads.size).toBe(1);
});

it("sends one lookup for six seats on one pick, and keeps its answer through their edits", async () => {
  const answers: ((none: Awaited<ReturnType<typeof client.fetchOpenRouterModelSearch>>) => void)[] = [];
  const search = vi.spyOn(client, "fetchOpenRouterModelSearch").mockImplementation(
    () => new Promise((resolve) => answers.push(resolve)),
  );
  picker.rows = new Map([["other", openRouterAgent("other", [model("vendor/other")], key)]]);
  const seats = Array.from({ length: 6 }, (_, n) => ({ ...member, name: `seat-${n}` }));
  setup([task], undefined, undefined, seats);
  for (const { name } of seats) {
    fireEvent.click(await screen.findByLabelText(`Configure ${name}`));
    vault.credentials = [{ id: key, label: "Lab key", usable: true, provider: "openrouter", kind: "api_key" }];
    browse();
    fireEvent.click(screen.getByText("Pick native"));
  }
  expect(search).toHaveBeenCalledTimes(1);
  await act(async () => answers.forEach((answer) =>
    answer({ items: [], total: 0, limit: 1, offset: 0, providerTotal: 0, freshness: "fresh" })));
  for (const { name } of seats) {
    expect(screen.getByLabelText(`Configure ${name}`)).toHaveTextContent("no longer offered");
  }
  expect(search).toHaveBeenCalledTimes(1);
});

it("gives each seat its own refusal from the shared roster", async () => {
  picker.rows = new Map([["other", keyed(["vendor/other"])]]);
  setup();
  for (const [seat, choice] of [["lead", "Pick alternate"], ["worker", "Pick listed"]]) {
    fireEvent.click(await screen.findByLabelText(`Configure ${seat}`));
    browse();
    fireEvent.click(screen.getByText(choice));
  }
  const effort = "other cannot set reasoning effort on this route.";
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent(lacks);
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent(effort);
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent(effort);
  expect(screen.getByLabelText("Configure worker")).not.toHaveTextContent("does not offer");
});

it("shows a cut page's other refusals", async () => {
  picker.rows = new Map([["other", keyed(["vendor/model"], true)]]);
  setup();
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("other cannot set reasoning effort on this route.");
});

it("keeps a team prompt comparison preview-only in a selection run", async () => {
  lanes.supported = true;
  const teamTask = ownTask({ title: "Alpha", tags: ["team-harness"] });
  vi.spyOn(customBenchmarks, "findExactBenchmark").mockResolvedValue(customBenchmark());
  const submit = vi.spyOn(runGroups, "submitRunGroup");
  const onLaunched = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    tasks: { [teamTask.id]: { members, lineups: "1", trials: "1", experiment: "" } }, trials: "1",
  })));
  render(<QueryClientProvider client={new QueryClient()}>
    <SelectionRun devUserId="owner" tasks={[teamTask]} onClear={() => {}} canCreate locked={false}
      promptArms={{ committedOverlayId: "baseline", editedOverlayId: "edited", taskDrafts: {} }}
      onLaunched={onLaunched} />
  </QueryClientProvider>);
  fireEvent.click(screen.getByRole("button", { name: /configure run/i }));
  expect(await screen.findByText("Preview only")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Launch" })).toBeNull();
  expect(submit).not.toHaveBeenCalled();
  expect(onLaunched).not.toHaveBeenCalled();
});

it("still launches a normal team selection on a supported lane", async () => {
  lanes.supported = true;
  const teamTask = ownTask({ title: "Alpha", tags: ["team-harness"] });
  vi.spyOn(customBenchmarks, "findExactBenchmark").mockResolvedValue(customBenchmark());
  const submit = vi.spyOn(runGroups, "submitRunGroup").mockResolvedValue({ groupId: "team-group" } as runGroups.RunGroup);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({
    tasks: { [teamTask.id]: { members, lineups: "1", trials: "1", experiment: "" } }, trials: "1",
  })));
  render(<QueryClientProvider client={new QueryClient()}>
    <SelectionRun devUserId="owner" tasks={[teamTask]} onClear={() => {}} canCreate locked={false} />
  </QueryClientProvider>);
  fireEvent.click(screen.getByRole("button", { name: /configure run/i }));
  await screen.findByText("1 trial");
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  expect(await screen.findByRole("link", { name: "team-group" })).toBeVisible();
  expect(submit.mock.calls[0][0].selection).toEqual({ mode: "subset", taskIds: [teamTask.id] });
});

it("blocks a team launch when the selected lane lacks team support", async () => {
  lanes.supported = false;
  const submit = vi.spyOn(runGroups, "submitRunGroup");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ tasks: { first: { members, lineups: "1", trials: "1", experiment: "" } }, trials: "1" })));
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamSetup tasks={[task]} devUserId="owner" source={{ kind: "custom", id: "benchmark" }}>Ordinary</TeamSetup>
  </QueryClientProvider>);
  expect(await screen.findByText(/does not support team/i)).toBeVisible();
  expect(screen.getByRole("button", { name: "Launch" })).toBeDisabled();
  expect(submit).not.toHaveBeenCalled();
  submit.mockRestore();
});

it("submits a team on a lane whose runner image only needs preparing", async () => {
  lanes.supported = true;
  lanes.state = { ready: false, canPrepare: true, reason: "runner_image_behind_contract: old" };
  const submit = vi.spyOn(runGroups, "submitRunGroup").mockResolvedValue({ groupId: "team-group" } as runGroups.RunGroup);
  setup([task], { kind: "custom", id: "benchmark" });
  await screen.findByText("1 trial");
  fireEvent.change(screen.getByRole("combobox", { name: "Execution lane" }), { target: { value: "gcpbatch" } });
  expect(screen.getByRole("button", { name: "Launch" })).toBeEnabled();
  expect(screen.getByText("GCP Batch prepares automatically")).toBeVisible();
  expect(screen.queryByText(/runner_image_behind_contract/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  expect(await screen.findByRole("link", { name: "team-group" })).toBeVisible();
  expect(submit.mock.calls.map(([body]) => body.run.sandbox)).toEqual(["gcpbatch"]);
});

it.each([
  ["cannot prepare", true, { ready: false, canPrepare: false, reason: "missing bucket" }, "missing bucket"],
  ["runs no teams", false, { ready: false, canPrepare: true, reason: "runner_image_behind_contract: old" }, /does not support team/i],
])("keeps submit off on an unready lane that %s", async (_name, supported, state, notice) => {
  lanes.supported = supported;
  lanes.state = state;
  setup([task], { kind: "custom", id: "benchmark" });
  await screen.findByText("1 trial");
  fireEvent.change(screen.getByRole("combobox", { name: "Execution lane" }), { target: { value: "gcpbatch" } });
  expect(screen.getByText(notice)).toBeVisible();
  expect(screen.queryByText(/prepares automatically/)).toBeNull();
  expect(screen.getByRole("button", { name: "Launch" })).toBeDisabled();
});

it("submits each team's frozen choices and retries only failed tasks", async () => {
  lanes.supported = true;
  const submit = vi.spyOn(runGroups, "submitRunGroup")
    .mockResolvedValueOnce({ groupId: "first-group" } as runGroups.RunGroup)
    .mockRejectedValueOnce(new Error("lane refused"))
    .mockResolvedValueOnce({ groupId: "second-group" } as runGroups.RunGroup);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ tasks: {
    first: { members, lineups: "1", trials: "1", experiment: "" },
    second: { members, lineups: "1", trials: "1", experiment: "" },
  }, trials: "2" })));
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamSetup tasks={[task, second]} devUserId="owner" source={{ kind: "custom", id: "benchmark" }}>Ordinary</TeamSetup>
  </QueryClientProvider>);
  await screen.findByText("2 trials");
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  expect(await screen.findByText(/lane refused/)).toBeVisible();
  expect(screen.getByRole("link", { name: /first-group/i })).toBeVisible();
  expect(submit).toHaveBeenCalledTimes(2);
  expect(submit.mock.calls[0][0].selection).toEqual({ mode: "subset", taskIds: ["first"] });
  expect(submit.mock.calls[1][0].selection).toEqual({ mode: "subset", taskIds: ["second"] });
  expect(submit.mock.calls[0][0].run.teamLineup).toEqual({ seats: {} });
  const failedKey = submit.mock.calls[1][0].idempotencyKey;
  fireEvent.click(screen.getByRole("button", { name: /retry/i }));
  expect(await screen.findByRole("link", { name: /second-group/i })).toBeVisible();
  expect(submit).toHaveBeenCalledTimes(3);
  expect(submit.mock.calls[2][0].idempotencyKey).toBe(failedKey);
  submit.mockRestore();
});

it("launches the edited seat, judge, rounds and concurrency directly", async () => {
  lanes.supported = true;
  vault.credentials = [{ id: key, label: "Lab key", usable: true, provider: "openai", kind: "api_key" }];
  const submit = vi.spyOn(runGroups, "submitRunGroup").mockResolvedValue({ groupId: "first-group" } as runGroups.RunGroup);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ tasks: {
    first: { members, lineups: "1", trials: "3", experiment: "" },
  }, trials: "3" })));
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamSetup tasks={[task]} devUserId="owner" source={{ kind: "custom", id: "benchmark" }}>Ordinary</TeamSetup>
  </QueryClientProvider>);
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  fireEvent.change(screen.getByLabelText("Rounds"), { target: { value: "3" } });
  fireEvent.change(screen.getByLabelText("Max concurrent trials"), { target: { value: "2" } });
  fireEvent.change(screen.getByRole("combobox", { name: "judge" }), { target: { value: "codex" } });
  fireEvent.change(screen.getByLabelText(/^judge model/), { target: { value: "gpt-5.4" } });
  fireEvent.change(screen.getByLabelText(/^judge effort/), { target: { value: "high" } });
  expect(screen.queryByText("Preview trials")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Launch" }));
  await screen.findByRole("link", { name: /first-group/i });
  expect(submit.mock.calls[0][0].run).toEqual(expect.objectContaining({
    teamLineup: { seats: { lead: wire } }, nAttempts: 3, maxConcurrency: 2,
    env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.4", CODEX_MODEL_EFFORT: "high" },
    judgeCredentialId: key,
  }));
});

it("sends the picked VM provisioning only on a lane that takes one", async () => {
  lanes.supported = true;
  const submit = vi.spyOn(runGroups, "submitRunGroup").mockResolvedValue({ groupId: "first-group" } as runGroups.RunGroup);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ tasks: {
    first: { members, lineups: "1", trials: "1", experiment: "" },
  }, trials: "1" })));
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamSetup tasks={[task]} devUserId="owner" source={{ kind: "custom", id: "benchmark" }}>Ordinary</TeamSetup>
  </QueryClientProvider>);
  await screen.findByText("1 trial");
  /** Choose one option of a named select. */
  const pick = (name: string, value: string) =>
    fireEvent.change(screen.getByRole("combobox", { name }), { target: { value } });
  /** Submit once and return the run body of that launch. */
  const launch = async (calls: number) => {
    fireEvent.click(await screen.findByRole("button", { name: "Launch" }));
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(calls));
    return submit.mock.calls[calls - 1][0].run;
  };

  expect(screen.queryByRole("combobox", { name: "VM provisioning" })).toBeNull();
  pick("Execution lane", "gcpbatch");
  expect(screen.getByRole("combobox", { name: "VM provisioning" })).toHaveDisplayValue("Default");
  expect(await launch(1)).not.toHaveProperty("sandboxProvisioningModel");
  pick("VM provisioning", "SPOT");
  expect(await launch(2)).toMatchObject({ sandbox: "gcpbatch", sandboxProvisioningModel: "SPOT" });
  pick("VM provisioning", "STANDARD");
  expect(await launch(3)).toMatchObject({ sandbox: "gcpbatch", sandboxProvisioningModel: "STANDARD" });
  pick("Execution lane", "docker");
  const elsewhere = await launch(4);
  expect(elsewhere).toMatchObject({ sandbox: "docker" });
  expect(elsewhere).not.toHaveProperty("sandboxProvisioningModel");
});

it("leaves ordinary tasks alone", () => {
  const fetch = setup([{ ...task, tags: [] }]);
  expect(screen.getByText("Run ordinary task")).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
});

it("opens the exact authored roster and changes one seat without expanding the lineup", async () => {
  const fetch = setup([task, second]);
  expect(await screen.findByText("2 trials")).toBeVisible();
  expect(screen.queryByText("Run ordinary task")).toBeNull();
  expect(screen.getAllByText("Download TOML")).toHaveLength(2);
  for (const mode of ["Authored", "Uniform", "Mixed", "Grid"]) expect(screen.queryByText(mode)).toBeNull();
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("cli-one · one · high");
  expect(screen.queryByLabelText("Configure fixed")).toBeNull();
  fireEvent.click(screen.getByLabelText("Configure worker"));
  expect(screen.getAllByText("Download TOML")).toHaveLength(2);
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  expect(screen.queryByText("Download TOML")).toBeNull();
  fireEvent.change(screen.getByLabelText("Rounds"), { target: { value: "3" } });
  fireEvent.click(screen.getByText("Show details"));
  await screen.findByText("2 trials");
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(["/api/ge/tasks/team-plans", "/api/ge/tasks/team-plans"]);
  expect(JSON.parse(fetch.mock.calls[1][1].body as string)).toEqual({
    rounds: 3, concurrency: 1, tasks: { first: { seats: { worker: wire } }, second: {} },
  });
});

it("copies to matching teams and resets one seat independently", async () => {
  const fetch = setup([task, second]);
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  fireEvent.click(screen.getByText("Apply to 2 matching teams"));
  fireEvent.click(screen.getByText("Use task default"));
  fireEvent.click(screen.getByText("Show details"));
  await screen.findByText("2 trials");
  expect(JSON.parse(fetch.mock.calls[1][1].body as string).tasks).toEqual({ first: {}, second: { seats: { lead: wire } } });
});

it("keeps a task's edited plan when benchmark rows move", async () => {
  const client = new QueryClient();
  vi.stubGlobal("fetch", vi.fn(async () => {
    const entry = { members, lineups: "1", trials: "1", experiment: "rounds = 1" };
    return Response.json({ tasks: { first: entry, second: entry }, trials: "2" });
  }));
  const view = (tasks: typeof task[]) => (
    <QueryClientProvider client={client}>
      <TeamSetup tasks={tasks} devUserId="owner">Ordinary</TeamSetup>
    </QueryClientProvider>
  );
  const { rerender } = render(view([task, second]));
  fireEvent.click(await screen.findByLabelText("Configure worker"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  fireEvent.change(screen.getByLabelText("Rounds"), { target: { value: "3" } });
  rerender(view([second, task]));
  expect(screen.getByLabelText("Rounds")).toHaveValue(3);
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("other · vendor/model · medium");
  expect(screen.getByText("Alpha · v2")).toHaveAttribute("aria-pressed", "true");
});

it("keeps a custom CLI and its credential until reset even while browsing replacements", async () => {
  const fetch = setup();
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  expect(screen.getByLabelText("CLI")).toHaveValue("cli-one");
  expect(screen.queryByLabelText("Harness")).toBeNull();
  fireEvent.change(screen.getByLabelText("Credential"), { target: { value: key } });
  browse();
  expect(screen.getByText("Pick alternate")).toBeVisible();
  expect(screen.queryByLabelText("Credential")).toBeNull();
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("Lab key");
  fireEvent.click(screen.getByText("Use task default"));
  expect(screen.getByLabelText("Credential")).toHaveValue("");
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent("Lab key");
  fireEvent.change(screen.getByLabelText("Rounds"), { target: { value: "2" } });
  fireEvent.click(screen.getByText("Show details"));
  await screen.findByText("1 trial");
  expect(JSON.parse(fetch.mock.calls[1][1].body as string).tasks).toEqual({ first: {} });
});

it("keeps the authored harness open when restoring its default credential", async () => {
  setup();
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  fireEvent.change(screen.getByLabelText("Credential"), { target: { value: key } });
  fireEvent.change(screen.getByLabelText("Credential"), { target: { value: "" } });
  expect(screen.getByLabelText("Credential")).toHaveValue("");
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent("Lab key");
  browse();
  expect(screen.getByText("Pick alternate")).toBeVisible();
});

it("keeps the authored harness when only the credential changes", async () => {
  const fetch = setup();
  fireEvent.click(await screen.findByLabelText("Configure worker"));
  expect(screen.queryByText("Pick alternate")).toBeNull();
  const credential = screen.getByRole("combobox", { name: "Credential" });
  expect(credential).toHaveValue("");
  fireEvent.change(credential, { target: { value: key } });
  fireEvent.click(screen.getByLabelText("Configure worker"));
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("Lab key");
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent("Lab key");
  fireEvent.click(screen.getByText("Show details"));
  await screen.findByText("1 trial");
  expect(JSON.parse(fetch.mock.calls[1][1].body as string).tasks).toEqual({ first: { seats: { worker: { credential_id: key } } } });
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("cli-one · two · high");
});

it("says a member with no level runs at the default effort, in the editor and the preview", async () => {
  setup([task], undefined, undefined, [{ ...members[0], reasoning: null }, members[2]]);
  expect(await screen.findByLabelText("Configure lead")).toHaveTextContent("cli-one · one · default effort");
  expect(screen.getByLabelText("fixed")).not.toHaveTextContent("default effort");
  fireEvent.click(screen.getByText("Show details"));
  expect(await screen.findByRole("region", { name: "Run details" })).toHaveTextContent("cli-one · one · default effort");
});

const needsLevel = "vendor/model needs a reasoning effort; pick one of its tiers.";
/** Seats whose task names no level where its command takes one, so each reads default effort until a line asks it for one. */
const unlevelled = members.slice(0, 2).map((seat) => ({ ...seat, reasoning: null, reasoning_in_command: true }));

/** `keyed` with a model that lists levels, on a harness that must be told one. */
function tiered(): AgentRosterEntry {
  const row = keyed(["vendor/model"]);
  const [route] = row.modelRoutes!;
  const models = [{ ...model("vendor/model"), efforts: ["high", "low"] }];
  return {
    ...row,
    launchOptions: [{ name: "reasoning_effort", kind: "enum", choices: ["high", "low"], source: "cli_flag", required: true, gatewayProviders: ["openrouter"] }],
    modelCatalog: { ...row.modelCatalog, models },
    modelRoutes: [{ ...route, catalog: { ...route.catalog, models } }],
  };
}

it("names no default effort for a pick Run setup asks a level of, in the editor and the preview", async () => {
  picker.rows = new Map([["other", tiered()]]);
  setup([task], undefined, undefined, unlevelled);
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick unlevelled"));
  const lead = screen.getByLabelText("Configure lead");
  expect(lead).toHaveTextContent(needsLevel);
  expect(lead).toHaveTextContent("other · vendor/model");
  expect(lead).not.toHaveTextContent("default effort");
  expect(screen.getByText(/^Task default · /)).toHaveTextContent("cli-one · one · default effort");
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("cli-one · two · default effort");
  fireEvent.click(screen.getByText("Show details"));
  const preview = await screen.findByRole("region", { name: "Run details" });
  expect(within(preview).getByText(needsLevel).closest("dd")).not.toHaveTextContent("default effort");
  expect(preview).toHaveTextContent("cli-one · two · default effort");
});

it("keeps default effort on a pick refused for another reason", async () => {
  picker.rows = new Map([["other", keyed(["vendor/other"])]]);
  setup([task], undefined, undefined, unlevelled);
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick unlevelled"));
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent(lacks);
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("other · vendor/model · default effort");
});

it("keeps default effort where the launch's reason takes the line from Run setup's", async () => {
  picker.rows = new Map([["other", tiered()]]);
  const refusal = "a model seat needs a saved credential, and none was picked or could be chosen for it";
  setup([task], undefined, undefined, unlevelled, { lead: { refusal } });
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick unlevelled unkeyed"));
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent(needsLevel);
  fireEvent.click(screen.getByText("Show details"));
  const preview = await screen.findByRole("region", { name: "Run details" });
  expect(within(preview).getByText(refusal).closest("dd")).toHaveTextContent("other · vendor/model · default effort");
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("other · vendor/model · default effort");
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent(needsLevel);
});

it("names the replacement credential when closed and removes it on reset", async () => {
  setup();
  const lead = await screen.findByLabelText("Configure lead");
  fireEvent.click(lead);
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  fireEvent.click(lead);
  expect(lead).toHaveTextContent("Lab key");
  expect(lead).not.toHaveTextContent(key);
  expect(lead).toHaveAccessibleDescription(/Credential.*Lab key/);
  fireEvent.click(lead);
  fireEvent.click(screen.getByRole("button", { name: "Use task default" }));
  expect(lead).not.toHaveTextContent("Lab key");
  expect(lead).toHaveTextContent("cli-one · one · high");
});

it("links to credential settings when the vault has no usable key", async () => {
  setup();
  vault.credentials = [];
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  expect(screen.getByRole("link", { name: "Add a credential" })).toHaveAttribute("href", "/settings");
  expect(screen.getByRole("button", { name: "fixed" })).toBeDisabled();
});

it("warns when a selected credential stops being usable", async () => {
  setup();
  const lead = await screen.findByLabelText("Configure lead");
  fireEvent.click(lead);
  fireEvent.change(screen.getByLabelText("Credential"), { target: { value: key } });
  vault.credentials[0].usable = false;
  fireEvent.click(lead);
  expect(lead).toHaveTextContent(/Lab key.*unavailable/i);
});

it("keeps the ordinary launcher out of mixed previews", async () => {
  const fetch = setup([task, { ...second, tags: [] }]);
  expect(screen.queryByText("Run ordinary task")).toBeNull();
  expect(await screen.findByText(/Select ordinary tasks separately/)).toBeVisible();
  expect(screen.queryByText("Run ordinary task")).toBeNull();
  expect(JSON.parse(fetch.mock.calls[0][1].body as string).tasks).toEqual({ first: {} });
});

it("retries unavailable team files without handing the selection to ordinary submission", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(new Response(null, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ tasks: { first: null }, trials: "0" }));
  vi.stubGlobal("fetch", fetch);
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamSetup tasks={[task]} devUserId="owner"><button>Ordinary submit</button></TeamSetup>
  </QueryClientProvider>);
  const retry = await screen.findByText("Retry team setup");
  expect(screen.queryByText("Ordinary submit")).toBeNull();
  fireEvent.click(retry);
  expect(await screen.findByText("Ordinary submit")).toBeVisible();
});

it("previews a full benchmark in disjoint pages and preserves exact totals", async () => {
  const { preview } = await import("@/data/team-plans-client");
  const tasks = Object.fromEntries(Array.from({ length: 501 }, (_, i) => [String(i), {}]));
  const pages: string[][] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, options: RequestInit) => {
    const body = JSON.parse(options.body as string);
    pages.push(Object.keys(body.tasks));
    expect(body.rounds).toBe(2);
    return Response.json({ tasks: body.tasks, trials: pages.length === 1 ? "9007199254740992" : "1" });
  }));
  const result = await preview({ tasks, rounds: 2, concurrency: 1 }, new AbortController().signal);
  expect(pages.map((page) => page.length)).toEqual([500, 1]);
  expect(pages.flat()).toEqual(Object.keys(tasks));
  expect(Object.keys(result.tasks)).toEqual(Object.keys(tasks));
  expect(result.trials).toBe("9007199254740993");
});

it("resumes after a short roster page without duplicating the first task", async () => {
  const { preview } = await import("@/data/team-plans-client");
  const pages: string[][] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, options: RequestInit) => {
    const ids = Object.keys(JSON.parse(options.body as string).tasks);
    pages.push(ids);
    return Response.json({ tasks: { [ids[0]]: null }, trials: "3", next_offset: ids.length > 1 ? 1 : null });
  }));
  const result = await preview({ tasks: { a: {}, b: {}, c: {} }, rounds: 3, concurrency: 1 }, new AbortController().signal);
  expect(pages).toEqual([["a", "b", "c"], ["b"], ["c"]]);
  expect(Object.keys(result.tasks)).toEqual(["a", "b", "c"]);
  expect(result.trials).toBe("9");
});

it("splits oversized override requests at task boundaries and stops at one task", async () => {
  const { preview } = await import("@/data/team-plans-client");
  const pages: unknown[] = [];
  const fetch = vi.fn(async (_url: string, options: RequestInit) => {
    const { tasks } = JSON.parse(options.body as string);
    pages.push(tasks);
    if (Object.keys(tasks).length > 1 || tasks.c) return new Response(null, { status: 413 });
    return Response.json({ tasks: { [Object.keys(tasks)[0]]: null }, trials: "2" });
  });
  vi.stubGlobal("fetch", fetch);
  const a = { seats: { lead: { credentialId: key } } };
  const run = { rounds: 2, concurrency: 1 };
  const signal = new AbortController().signal;
  const result = await preview({ ...run, tasks: { a, b: {} } }, signal);
  expect(result.trials).toEqual("4");
  expect(pages.slice(1)).toEqual([{ a: { seats: { lead: { credential_id: key } } } }, { b: {} }]);
  await expect(preview({ ...run, tasks: { c: a } }, signal)).rejects.toThrow(/too large/i);
  expect(fetch).toHaveBeenCalledTimes(4);
});

it("reviews the unchanged plan on the first click without launching", async () => {
  const fetch = setup();
  fireEvent.click(await screen.findByText("Show details"));
  const review = await screen.findByRole("region", { name: "Run details" });
  expect(review).toHaveTextContent("Alpha");
  expect(review).toHaveTextContent("cli-one · one · high");
  expect(review).toHaveTextContent("No judge");
  expect(fetch.mock.calls.every(([url]) => url === "/api/ge/tasks/team-plans")).toBe(true);
});

it("keeps one judge across tasks independently from seat changes", async () => {
  const fetch = setup([task, second]);
  fireEvent.change(await screen.findByRole("combobox", {name: "judge"}), { target: { value: "codex" } });
  expect(screen.queryByText("Download TOML")).toBeNull();
  expect(screen.getByText("Show details")).toBeDisabled();
  fireEvent.change(screen.getByLabelText(/^judge model/), { target: { value: "gpt-5.4" } });
  fireEvent.change(screen.getByLabelText(/^judge effort/), { target: { value: "high" } });
  fireEvent.click(screen.getByText("Beta · v2"));
  fireEvent.click(screen.getByText("Show details"));
  const review = await screen.findByRole("region", {name:"Run details"});
  expect(review).toHaveTextContent("gpt-5.4");
  expect(review).toHaveTextContent("Beta");
  expect(JSON.parse(fetch.mock.calls[1][1].body as string)).toEqual({
    tasks: { first: {}, second: {} }, rounds: 1, concurrency: 1,
    judge: { credential_id: key, env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.4", CODEX_MODEL_EFFORT: "high" } },
  });
  fireEvent.change(screen.getByRole("combobox", {name:"judge"}), { target: {value: ""} });
  expect(screen.queryByRole("region", {name:"Run details"})).toBeNull();
});


it("shows the team machine, peak footprint, and unpriced seats in trial preview", async () => {
  setup();
  await screen.findByText("1 trial");
  fireEvent.click(screen.getByRole("button", { name: "Show details" }));
  const panel = within(await screen.findByRole("region", { name: "Run details" }));
  expect(panel.getByText(/e2-standard-16.*16 vCPUs.*64 GiB/)).toBeVisible();
  expect(panel.getByText(/2 VMs.*32 vCPUs.*128 GiB/)).toBeVisible();
  expect(panel.getByText(/1 priced.*2 unpriced/)).toBeVisible();
  expect(panel.getByText(/lead.*\$2.*\$8/)).toBeVisible();
});

const home = { id: "9d0f7a0e-1c55-4a43-9a2f-0f2a9a4b7c61", label: "home", provider: "anthropic", effort: "high", refusal: null };
const needsKey = "a model seat needs a saved credential, and none was picked or could be chosen for it";

it("opens the resolved member without a pick and sends only the changed credential after browsing replacements", async () => {
  lanes.supported = true;
  const submit = vi.spyOn(runGroups, "submitRunGroup").mockResolvedValue({ groupId: "group" } as runGroups.RunGroup);
  const lead = { ...member, cli: "claude", harnesses: ["claude-code"], own_command: true, model: "sonnet", reasoning: "medium" };
  const fetch = setup([task], { kind: "custom", id: "benchmark" }, undefined, [lead], { lead: home });
  vault.credentials = [
    { id: home.id, label: "home", usable: true, provider: "anthropic", kind: "api_key" },
    { id: key, label: "Work", usable: true, provider: "anthropic", kind: "api_key" },
  ];
  const row = await screen.findByLabelText("Configure lead");
  fireEvent.click(row);
  const credential = screen.getByRole("combobox", { name: "Credential" });
  expect(credential).toHaveValue(home.id);
  expect(screen.getByLabelText("Harness")).toHaveValue("claude-code");
  expect(screen.getByLabelText("Model")).toHaveValue("sonnet");
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("high");
  expect(screen.getByText("Use task default")).toBeDisabled();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(submit).not.toHaveBeenCalled();
  fireEvent.change(credential, { target: { value: key } });
  fireEvent.click(screen.getByRole("button", { name: "Change harness or model" }));
  expect(screen.getByText("Pick alternate")).toBeVisible();
  fireEvent.click(screen.getByText("Keep task harness"));
  expect(screen.getByLabelText("Credential")).toHaveValue(key);
  fireEvent.click(row);
  fireEvent.click(row);
  expect(screen.getByLabelText("Credential")).toHaveValue(key);
  fireEvent.click(screen.getByText("Launch"));
  await screen.findByRole("link", { name: "group" });
  expect(submit.mock.calls[0][0].run.teamLineup).toEqual({ seats: { lead: { credential_id: key } } });
  fireEvent.click(screen.getByText("Use task default"));
  expect(screen.getByLabelText("Credential")).toHaveValue(home.id);
  expect(screen.getByText("Use task default")).toBeDisabled();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(submit).toHaveBeenCalledTimes(1);
});

it("uses each task's initial key for the same member name after a sibling edit", async () => {
  const plan = { members, lineups: "1", trials: "1", experiment: "", compute: null, pricing: null };
  const work = { ...home, id: key, label: "Work", effort: "low" };
  vault.credentials = [home, work].map(({ id, label, provider }) => ({ id, label, provider, kind: "api_key", usable: true }));
  const fetch = vi.fn(async () => Response.json({ trials: "2", tasks: {
    first: { ...plan, seat_keys: { lead: home } },
    second: { ...plan, seat_keys: { lead: work } },
  } }));
  vi.stubGlobal("fetch", fetch);
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamSetup tasks={[task, second]} devUserId="owner">Ordinary</TeamSetup>
  </QueryClientProvider>);
  fireEvent.click(await screen.findByLabelText("Configure worker"));
  fireEvent.change(screen.getByLabelText("Credential"), { target: { value: key } });
  for (const [title, expected] of [["Beta · v2", work], ["Alpha · v2", home]] as const) {
    fireEvent.click(screen.getByText(title));
    fireEvent.click(screen.getByLabelText("Configure lead"));
    expect(screen.getByLabelText("Credential")).toHaveValue(expected.id);
    expect(screen.getByLabelText("Reasoning effort")).toHaveValue(expected.effort);
    expect(screen.getByText("Use task default")).toBeDisabled();
  }
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("names the saved key each untouched seat will use, on its row and in the preview", async () => {
  setup([task], undefined, undefined, members, { lead: home });
  const lead = await screen.findByLabelText("Configure lead");
  expect(lead).toHaveTextContent("home · Anthropic ›");
  expect(lead).not.toHaveTextContent("Task default");
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("Task default ›");
  fireEvent.click(screen.getByText("Show details"));
  const preview = await screen.findByRole("region", { name: "Run details" });
  expect(within(preview).getByText("cli-one · one · high · home · Anthropic")).toBeVisible();
  expect(within(preview).getByText("cli-one · two · high")).toBeVisible();
  // The row hides the stale preview while the editor retains the initial named key.
  fireEvent.click(screen.getByLabelText("Configure worker"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  expect(lead).toHaveTextContent("Task default ›");
  fireEvent.click(lead);
  expect(screen.getByLabelText("Credential")).toHaveValue(home.id);
  expect(screen.getByRole("option", { name: "Credential unavailable" })).toBeDisabled();
});

/** A seat as the preview sends agent9's: its command takes a model and no effort, so the one written is left out. */
const levelInModel = { ...members[1], model: "two-high", reasoning: null };

it("shows the effort the launch finds in a model's name, on the row, in the editor and in the preview", async () => {
  setup([task], undefined, undefined, [members[0], levelInModel], { worker: home });
  const worker = await screen.findByLabelText("Configure worker");
  expect(worker).toHaveTextContent("cli-one · two-high · high");
  fireEvent.click(worker);
  expect(screen.getByText("Task default · cli-one · two-high · high")).toBeVisible();
  fireEvent.click(screen.getByText("Show details"));
  const preview = await screen.findByRole("region", { name: "Run details" });
  expect(within(preview).getByText("cli-one · two-high · high · home · Anthropic")).toBeVisible();
  // A harness pick's key says nothing of the command it replaced.
  browse();
  fireEvent.click(screen.getByText("Pick unkeyed"));
  fireEvent.click(screen.getByText("Show details"));
  await waitFor(() => expect(worker).toHaveTextContent("home · Anthropic ›"));
  expect(worker).toHaveTextContent("other · vendor/model · medium");
  expect(screen.getByText("Task default · cli-one · two-high")).toBeVisible();
});

it("keeps the task default effort separate from a changed credential's effort", async () => {
  const fetch = setup([task], undefined, undefined, [levelInModel], { worker: home });
  vault.credentials.push({ id: home.id, label: home.label, provider: home.provider, kind: "api_key", usable: true });
  fireEvent.click(await screen.findByLabelText("Configure worker"));
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("high");
  fireEvent.change(screen.getByLabelText("Credential"), { target: { value: key } });
  expect(screen.getByText(/^Task default · /)).toHaveTextContent("cli-one · two-high · high");
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("—");
  expect(fetch).toHaveBeenCalledTimes(1);

  fetch.mockResolvedValueOnce(Response.json({ trials: "1", tasks: { first: {
    members: [levelInModel], lineups: "1", trials: "1", experiment: "", compute: null, pricing: null,
    seat_keys: { worker: { id: key, label: "Lab key", provider: "openai", effort: null, refusal: null } },
  } } }));
  fireEvent.click(screen.getByText("Show details"));
  await waitFor(() => expect(screen.getByLabelText("Reasoning effort")).toHaveValue("default effort"));
  expect(screen.getByText(/^Task default · /)).toHaveTextContent("cli-one · two-high · high");
  expect(screen.getByLabelText("Credential")).toHaveValue(key);
  fireEvent.click(screen.getByText("Use task default"));
  expect(screen.getByLabelText("Credential")).toHaveValue(home.id);
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("high");
});

it("claims no effort for a seat whose command takes none until the launch's check has read it", async () => {
  setup([task], undefined, undefined, [members[0], levelInModel]);
  expect((await screen.findByText("cli-one · two-high")).textContent).toBe("cli-one · two-high");
});

it("says a level the harness cannot take runs at the default effort", async () => {
  setup([task], undefined, undefined, members, { lead: { ...home, effort: null } });
  expect(await screen.findByLabelText("Configure lead")).toHaveTextContent("cli-one · one · default effort");
  fireEvent.click(screen.getByLabelText("Configure lead"));
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("default effort");
});

it("shows the launch's reason for a seat it would refuse, and still submits", async () => {
  lanes.supported = true;
  setup([task], { kind: "custom", id: "benchmark" }, undefined, members,
    { lead: { id: null, label: null, provider: null, effort: null, refusal: needsKey } });
  const lead = await screen.findByLabelText("Configure lead");
  expect(lead).toHaveAccessibleDescription(expect.stringContaining(needsKey));
  expect(within(lead).getByText(needsKey)).toHaveClass("text-warn");
  expect(lead).toHaveTextContent("Task default ›");
  fireEvent.click(screen.getByText("Show details"));
  const preview = await screen.findByRole("region", { name: "Run details" });
  expect(within(preview).getByText(needsKey)).toBeVisible();
  expect(screen.getByRole("button", { name: "Launch" })).toBeEnabled();
});

it("names a picked seat's saved key, and the launch's choice for a pick that names none", async () => {
  setup([task], undefined, undefined, members, { worker: home });
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  fireEvent.click(screen.getByLabelText("Configure worker"));
  browse();
  fireEvent.click(screen.getByText("Pick unkeyed"));
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("Harness default ›");
  fireEvent.click(screen.getByText("Show details"));
  const preview = await screen.findByRole("region", { name: "Run details" });
  expect(within(preview).getByText("other · vendor/model · medium · Lab key · OpenAI")).toBeVisible();
  expect(within(preview).getByText("other · vendor/model · medium · home · Anthropic")).toBeVisible();
  const worker = screen.getByLabelText("Configure worker");
  expect(worker).toHaveTextContent("home · Anthropic ›");
  expect(worker).not.toHaveTextContent("Harness default");
});
