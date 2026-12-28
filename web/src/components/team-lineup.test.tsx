import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { model, openRouterAgent } from "./agent-selector.test-support";
import { emitChange, installFakeEventSource, LiveQueryProvider, markReady, streamSubjects } from "@/lib/live-events.test-support";
import type { ReactElement } from "react";
import { teamLane, type Lineup, type LineupTask } from "./team-lineup";
import { LineupHost } from "./team-lineup.test-support";
import * as client from "@/data/client";
import type { AgentRosterEntry } from "@/contracts";

const key = "c44d6bba-372d-4645-be3d-1867299e9067";

const vault = vi.hoisted(() => ({
  credentials: [] as { id: string; label: string; usable: boolean; provider: string; kind: string }[],
  endpoints: [{ id: "one", label: "studio box", serverKind: "unsloth_studio", models: [{ gatewayAlias: "sh-1a2b3c4d-qwen3-8b-gguf", modelId: "unsloth/Qwen3-8B-GGUF" }] }],
}));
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
const task = { id: "first", title: "Alpha", tags: ["team-harness"] };
const start = vi.fn();
/** Submit what the section holds and return its run groups. */
function launch() {
  fireEvent.click(screen.getByRole("button", { name: "Run" }));
  return start.mock.lastCall?.[0];
}
const second = { ...task, id: "second", title: "Beta" };

/** The section on other tasks, and what it was first rendered into, for a selection that changes. */
let host: (tasks: LineupTask[]) => ReactElement;
let view: ReturnType<typeof render>;
/** Capture every request, including any accidental job submission. */
function setup(tasks = [task], live?: QueryClient, team: readonly object[] = members,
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
  const queries = live ?? new QueryClient();
  host = (shown) => <Provider client={queries}>
    <LineupHost tasks={shown} user="owner" start={start}>Ordinary form</LineupHost>
  </Provider>;
  view = render(host(tasks));
  return fetch;
}

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); picker.rows = new Map(); rosterReads.clear(); });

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

it("shows why Run setup refuses a seat's pick on its row, and still submits", async () => {
  picker.rows = new Map([["other", keyed(["vendor/other"])]]);
  setup();
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  expect(screen.getByLabelText("Configure lead")).toHaveAccessibleDescription(expect.stringContaining(lacks));
  expect(screen.getByLabelText("Configure worker")).not.toHaveTextContent("does not offer");
  expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
});

it("hands a seat's picker the viewer's own servers", async () => {
  setup();
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  expect(screen.getByText("Server studio box")).toBeVisible();
});

it("names a self-hosted seat's own model and its server on its row", async () => {
  setup();
  const row = await screen.findByLabelText("Configure lead");
  fireEvent.click(row);
  browse();
  fireEvent.click(screen.getByText("Pick self-hosted"));
  expect(within(row).getByText("other · Qwen3-8B-GGUF · default effort")).toBeVisible();
  expect(row).toHaveAccessibleDescription(expect.stringContaining("Unsloth Studio · studio box"));
  expect(launch()[0].seats.lead).toMatchObject({ providerModelId: "sh-1a2b3c4d-qwen3-8b-gguf" });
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
  setup([task], client);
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

it.each(["credentials:owner", "listings:owner"])("reads the teams again on a %s change", async (subject) => {
  installFakeEventSource();
  const client = new QueryClient();
  const fetch = setup([task], client);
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

it("sends one lookup for six seats on one pick, and keeps its answer through their edits", async () => {
  const answers: ((none: Awaited<ReturnType<typeof client.fetchOpenRouterModelSearch>>) => void)[] = [];
  const search = vi.spyOn(client, "fetchOpenRouterModelSearch").mockImplementation(
    () => new Promise((resolve) => answers.push(resolve)),
  );
  picker.rows = new Map([["other", openRouterAgent("other", [model("vendor/other")], key)]]);
  const seats = Array.from({ length: 6 }, (_, n) => ({ ...member, name: `seat-${n}` }));
  setup([task], undefined, seats);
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

it("keeps a custom CLI and its credential until reset even while browsing replacements", async () => {
  setup();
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
  expect(launch()).toEqual([{ taskIds: ["first"], seats: {} }]);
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
  setup();
  fireEvent.click(await screen.findByLabelText("Configure worker"));
  expect(screen.queryByText("Pick alternate")).toBeNull();
  const credential = screen.getByRole("combobox", { name: "Credential" });
  expect(credential).toHaveValue("");
  fireEvent.change(credential, { target: { value: key } });
  fireEvent.click(screen.getByLabelText("Configure worker"));
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("Lab key");
  expect(screen.getByLabelText("Configure lead")).not.toHaveTextContent("Lab key");
  expect(launch()).toEqual([{ taskIds: ["first"], seats: { worker: { credentialId: key } } }]);
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("cli-one · two · high");
});

it("says a member with no level runs at the default effort, in the editor and on its row", async () => {
  setup([task], undefined, [{ ...members[0], reasoning: null }, members[2]]);
  expect(await screen.findByLabelText("Configure lead")).toHaveTextContent("cli-one · one · default effort");
  expect(screen.getByLabelText("fixed")).not.toHaveTextContent("default effort");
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

it("names no default effort for a pick Run setup asks a level of, in the editor and on its row", async () => {
  picker.rows = new Map([["other", tiered()]]);
  setup([task], undefined, unlevelled);
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick unlevelled"));
  const lead = screen.getByLabelText("Configure lead");
  expect(lead).toHaveTextContent(needsLevel);
  expect(lead).toHaveTextContent("other · vendor/model");
  expect(lead).not.toHaveTextContent("default effort");
  expect(screen.getByText(/^Task default · /)).toHaveTextContent("cli-one · one · default effort");
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("cli-one · two · default effort");
});

it("keeps default effort on a pick refused for another reason", async () => {
  picker.rows = new Map([["other", keyed(["vendor/other"])]]);
  setup([task], undefined, unlevelled);
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick unlevelled"));
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent(lacks);
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("other · vendor/model · default effort");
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


const home = { id: "9d0f7a0e-1c55-4a43-9a2f-0f2a9a4b7c61", label: "home", provider: "anthropic", effort: "high", refusal: null };
const needsKey = "a model seat needs a saved credential, and none was picked or could be chosen for it";

it("names the saved key each untouched seat will use, on its row", async () => {
  setup([task], undefined, members, { lead: home });
  const lead = await screen.findByLabelText("Configure lead");
  expect(lead).toHaveTextContent("home · Anthropic ›");
  expect(lead).not.toHaveTextContent("Task default");
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("Task default ›");
  // Another seat's pick changes nothing of what this one runs on.
  fireEvent.click(screen.getByLabelText("Configure worker"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  expect(lead).toHaveTextContent("home · Anthropic ›");
  fireEvent.click(lead);
  expect(screen.getByLabelText("Credential")).toHaveValue(home.id);
  expect(screen.getByRole("option", { name: "Credential unavailable" })).toBeDisabled();
});

/** A seat as the API sends agent9's: its command takes a model and no effort, so the one written is left out. */
const levelInModel = { ...members[1], model: "two-high", reasoning: null };

it("shows the effort the launch finds in a model's name, on the row and in the editor", async () => {
  setup([task], undefined, [members[0], levelInModel], { worker: home });
  const worker = await screen.findByLabelText("Configure worker");
  expect(worker).toHaveTextContent("cli-one · two-high · high");
  fireEvent.click(worker);
  expect(screen.getByText("Task default · cli-one · two-high · high")).toBeVisible();
  // A harness pick's key says nothing of the command it replaced.
  browse();
  fireEvent.click(screen.getByText("Pick unkeyed"));
  expect(worker).toHaveTextContent("other · vendor/model · medium");
  expect(worker).toHaveTextContent("Harness default ›");
  expect(worker).not.toHaveTextContent("home · Anthropic");
});

it("claims no effort for a seat whose command takes none until the launch's check has read it", async () => {
  setup([task], undefined, [members[0], levelInModel]);
  expect((await screen.findByText("cli-one · two-high")).textContent).toBe("cli-one · two-high");
});

it("says a level the harness cannot take runs at the default effort", async () => {
  setup([task], undefined, members, { lead: { ...home, effort: null } });
  expect(await screen.findByLabelText("Configure lead")).toHaveTextContent("cli-one · one · default effort");
  fireEvent.click(screen.getByLabelText("Configure lead"));
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("default effort");
});

it("shows the launch's reason for a seat it would refuse, and still submits", async () => {
  setup([task], undefined, members,
    { lead: { id: null, label: null, provider: null, effort: null, refusal: needsKey } });
  const lead = await screen.findByLabelText("Configure lead");
  expect(lead).toHaveAccessibleDescription(expect.stringContaining(needsKey));
  expect(within(lead).getByText(needsKey)).toHaveClass("text-warn");
  expect(lead).toHaveTextContent("Task default ›");
  expect(screen.getByRole("button", { name: "Run" })).toBeEnabled();
});

it("names a picked seat's saved key, and the harness's default for a pick that names none", async () => {
  setup([task], undefined, members, { worker: home });
  fireEvent.click(await screen.findByLabelText("Configure lead"));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  fireEvent.click(screen.getByLabelText("Configure worker"));
  browse();
  fireEvent.click(screen.getByText("Pick unkeyed"));
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("Lab key · OpenAI ›");
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("Harness default ›");
});

/** Pick the alternate harness for one seat of the lineup shown. */
async function pickAlternate(name: string) {
  fireEvent.click(await screen.findByLabelText(`Configure ${name}`));
  browse();
  fireEvent.click(screen.getByText("Pick alternate"));
  fireEvent.click(screen.getByLabelText(`Configure ${name}`));
}
/** Show one task's lineup, or the shared one. */
const showLineup = (id: string) => fireEvent.change(screen.getByLabelText("Lineup for"), { target: { value: id } });
const picked = { harness: "other", providerModelId: "vendor/model", credentialId: key, gateway: "litellm", options: { reasoning_effort: "medium" } };

it("opens on the roster task.toml names and leaves an ordinary task its own form", async () => {
  const fetch = setup([{ ...task, tags: [] }]);
  expect(screen.getByText("Ordinary form")).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
});

it("sends one lineup to every selected team, as one run group while their rosters match", async () => {
  setup([task, second]);
  await pickAlternate("lead");
  expect(launch()).toEqual([{ taskIds: ["first", "second"], seats: { lead: picked } }]);
});

it("gives one task a lineup of its own, and takes it back", async () => {
  setup([task, second]);
  await pickAlternate("lead");
  showLineup("second");
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("other · vendor/model");
  await pickAlternate("worker");
  expect(launch()).toEqual([
    { taskIds: ["first"], seats: { lead: picked } }, { taskIds: ["second"], seats: { lead: picked, worker: picked } },
  ]);
  fireEvent.click(screen.getByRole("button", { name: "Use the shared lineup" }));
  expect(launch()).toEqual([{ taskIds: ["first", "second"], seats: { lead: picked } }]);
});

it("keeps a task's own lineup when it is the only team left, and still takes it back", async () => {
  setup([task, second]);
  await pickAlternate("lead");
  showLineup("second");
  await pickAlternate("worker");
  view.rerender(host([second]));
  expect(screen.queryByLabelText("Lineup for")).toBeNull();
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("other · vendor/model");
  expect(launch()).toEqual([{ taskIds: ["second"], seats: { lead: picked, worker: picked } }]);
  fireEvent.click(screen.getByRole("button", { name: "Use the shared lineup" }));
  expect(launch()).toEqual([{ taskIds: ["second"], seats: { lead: picked } }]);
});

/** Answer with a different roster for each task. */
function rosters(byTask: Record<string, readonly object[]>) {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ trials: "2",
    tasks: Object.fromEntries(Object.entries(byTask).map(([id, team]) => [id, { members: team, lineups: "1", trials: "1", experiment: "" }])) })));
  render(<QueryClientProvider client={new QueryClient()}>
    <LineupHost tasks={[task, second]} user="owner" start={start} />
  </QueryClientProvider>);
}

it("shares picks by seat name between different rosters, each its own run group", async () => {
  vault.credentials = [{ id: key, label: "Lab key", usable: true, provider: "openai", kind: "api_key" }];
  rosters({ first: [member, members[1]!], second: [{ ...member, model: "three" }] });
  // Each task keeps its own model for a seat nobody changed, and the row stays one line however many there are.
  const lead = await screen.findByLabelText("Configure lead");
  expect(lead).toHaveTextContent("Set by each task");
  for (const words of ["one", "three", "Alpha", "Beta"]) expect(lead).not.toHaveTextContent(words);
  expect(screen.getByLabelText("Configure worker")).toHaveTextContent("Set by each task");
  fireEvent.change(screen.getByLabelText("Lineup for"), { target: { value: "second" } });
  expect(await screen.findByLabelText("Configure lead")).toHaveTextContent("cli-one · three · high");
  fireEvent.change(screen.getByLabelText("Lineup for"), { target: { value: "" } });
  fireEvent.click(screen.getByLabelText("Configure lead"));
  fireEvent.change(screen.getByLabelText("Credential"), { target: { value: key } });
  expect(launch().map(({ seats }: { seats: object }) => seats)).toEqual([{ lead: { credentialId: key } }, { lead: { credentialId: key } }]);
  expect(screen.getByLabelText("Configure lead")).toHaveTextContent("Set by each task");
  fireEvent.click(screen.getByText("Use task default"));
  fireEvent.click(screen.getByLabelText("Configure lead"));
  await pickAlternate("worker");
  expect(launch()).toEqual([{ taskIds: ["first"], seats: { worker: picked } }, { taskIds: ["second"], seats: {} }]);
  await pickAlternate("lead");
  expect(launch()[1]).toEqual({ taskIds: ["second"], seats: { lead: picked } });
});

it("holds the launch until the teams that could not be read are", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(new Response(null, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ tasks: { first: null }, trials: "0" }));
  vi.stubGlobal("fetch", fetch);
  render(<QueryClientProvider client={new QueryClient()}>
    <LineupHost tasks={[task]} user="owner" start={start}>Ordinary form</LineupHost>
  </QueryClientProvider>);
  const retry = await screen.findByRole("button", { name: "Retry" });
  expect(screen.queryByText("Ordinary form")).toBeNull();
  expect(screen.getByRole("button", { name: "Run" })).toBeDisabled();
  fireEvent.click(retry);
  expect(await screen.findByText("Ordinary form")).toBeVisible();
});

it.each([
  ["a lane the team can use stays picked", "batch", "batch"],
  ["one it cannot use gives way to the first that is ready", "docker", "batch"],
  ["with nothing picked it opens on that lane too", null, "batch"],
  ["one it can use stays picked while it is down, so its reason shows", "down", "down"],
])("%s", (_what, current, expected) => {
  const lineup = { teams: [{}], fitsLane: (lane: { supportsStartSh?: boolean }) => Boolean(lane.supportsStartSh) } as unknown as Lineup;
  const lanes = [{ provider: "docker", ready: true }, { provider: "down", ready: false, supportsStartSh: true }, { provider: "batch", ready: true, supportsStartSh: true }];
  expect(teamLane(lineup, lanes, current)).toBe(expected);
  expect(teamLane({ ...lineup, teams: [] }, lanes, current)).toBe(current);
});
