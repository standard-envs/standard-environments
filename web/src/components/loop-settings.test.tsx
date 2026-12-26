import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import defaultsJson from "@/data/loop-settings-defaults.json";
import { agentSettingOf, parseRefinementSettings } from "@/data/refinement-client";
import type { TraceFolderDetail } from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { LoopSettingsCard } from "./loop-settings";

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const SAVE = `/refinement/workflows/${WF}/settings`;
const MODELS = `/refinement/workflows/${WF}/models`;

/** A workflow folder, with refinement off by default. */
function folder(over: Partial<TraceFolderDetail> = {}): TraceFolderDetail {
  return {
    folder_id: WF,
    owner_id: USER,
    name: "Rex lanes",
    created_at: "2026-12-25T10:00:00Z",
    groups: [],
    refinement: null,
    ...over,
  };
}

/** Clone the printed STA-1614 defaults document for one workflow and optional lane. */
function defaultsDoc(lane?: string, over?: (doc: typeof defaultsJson & { setting_defaults?: { field: string; value: string }[] }) => void) {
  const copy = JSON.parse(JSON.stringify(defaultsJson)) as typeof defaultsJson & {
    setting_defaults?: { field: string; value: string }[];
  };
  for (const item of copy.settings) {
    item.workflow = WF;
    if (item.lane === "new") item.lane = lane ?? "mac";
  }
  if (!lane) copy.settings = copy.settings.filter((item) => item.lane === null);
  over?.(copy);
  return copy;
}

/** Stub fetch for live service tests of LoopSettingsCard. */
function stubService(doc: ReturnType<typeof defaultsDoc>) {
  const made = {
    doc,
    saves: [] as { path: string; body: unknown }[],
    modelCalls: [] as unknown[],
    refusals: {} as Record<string, string>,
    modelRefusal: null as string | null,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
    if (path.includes("/credentials")) return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
    if (path === MODELS && init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      made.modelCalls.push(body);
      if (made.modelRefusal) return new Response(JSON.stringify({ detail: made.modelRefusal }), { status: 422 });
      return new Response(JSON.stringify(made.doc));
    }
    if (path.startsWith(`${SAVE}/`) && init?.method === "POST") {
      const field = path.slice(`${SAVE}/`.length);
      const body = JSON.parse(String(init.body)) as { value: string; lane?: string };
      made.saves.push({ path, body });
      if (made.refusals[field]) return new Response(JSON.stringify({ detail: made.refusals[field] }), { status: 422 });
      const targetLane = body.lane ?? null;
      const item = made.doc.settings.find((each) => each.name === field && each.lane === targetLane);
      if (item) {
        item.value = item.type === "number" && body.value ? Number(body.value) : body.value;
        item.inherited_from = targetLane ? "lane" : "workflow";
      }
      return new Response(JSON.stringify(made.doc));
    }
    if (path.startsWith(SAVE)) return new Response(JSON.stringify(made.doc));
    throw new Error(`unexpected fetch ${String(input)}`);
  }));
  return made;
}

/** Render the Loop settings card inside the tab's live stream wrapper. */
function renderCard(over: Partial<TraceFolderDetail> = {}, lane?: string) {
  const { Wrapper, client } = liveWrapper();
  return { ...render(<LoopSettingsCard folder={folder(over)} userId={USER} lane={lane} />, { wrapper: Wrapper }), client };
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("with no service, opens by default, lists all workflow settings in dev's order with openable lists, and sends nothing", async () => {
  const user = userEvent.setup();
  const asked = vi.fn(() => {
    throw new Error("should not fetch when refinement is off");
  });
  vi.stubGlobal("fetch", asked);

  const { container } = renderCard();
  const details = container.querySelector("details")!;
  expect(details).toHaveAttribute("open");
  expect(screen.getByText("Refinement is not switched on yet.")).toBeInTheDocument();
  expect(screen.getByText("No target: runs wait · stops at The plan, for you to review · new lanes: Separate")).toBeInTheDocument();

  const groups = within(details).getAllByRole("group");
  expect(groups.map((group) => group.getAttribute("aria-label"))).toEqual([
    "Target",
    "Linear",
    "Database",
    "Stop at",
    "New lanes",
    "Master starts",
    "Master stops at",
    "Master planner helpers",
    "Master helper builders",
    "Agent CLI",
    "Model",
    "Effort",
    "Your models",
    "Compact at",
    "Planner helpers",
    "Helper builders",
    "Brief",
    "What went wrong",
    "Notes",
    "Rules for this repo",
    "Skills and plugins to bundle",
  ]);

  const selects = screen.getAllByRole("combobox") as HTMLSelectElement[];
  expect(selects.length).toBeGreaterThanOrEqual(7);
  for (const select of selects) {
    expect(select).toBeEnabled();
    for (const option of [...select.options]) {
      if (option.value === select.value) expect(option.disabled).toBe(false);
      else expect(option.disabled).toBe(true);
    }
  }

  for (const box of screen.getAllByRole("textbox")) {
    expect(box).toHaveAttribute("readonly");
  }
  expect(screen.getByRole("textbox", { name: "Brief" })).toHaveAttribute("placeholder", "Default");
  expect(screen.getByRole("button", { name: "Add to Claude Code" })).toBeDisabled();

  await user.selectOptions(screen.getByRole("combobox", { name: "Stop at" }), "pr").catch(() => {});
  expect(asked).not.toHaveBeenCalled();
});

it("with no service on a lane, lists all 15 lane settings in dev's order and omits the 6 workflow-only items", () => {
  const asked = vi.fn(() => {
    throw new Error("should not fetch when refinement is off");
  });
  vi.stubGlobal("fetch", asked);

  const { container } = renderCard({}, "efficient-reads");
  const details = container.querySelector("details")!;
  expect(details).toHaveAttribute("open");
  expect(screen.getByText("Loop settings for efficient-reads")).toBeInTheDocument();
  expect(screen.getByText("No target: runs wait · stops at The plan, for you to review")).toBeInTheDocument();
  expect(screen.getByText("Empty fields use Rex lanes's settings.")).toBeInTheDocument();

  const groups = within(details).getAllByRole("group");
  expect(groups.map((group) => group.getAttribute("aria-label"))).toEqual([
    "Target",
    "Linear",
    "Database",
    "Stop at",
    "Agent CLI",
    "Model",
    "Effort",
    "Compact at",
    "Planner helpers",
    "Helper builders",
    "Brief",
    "What went wrong",
    "Notes",
    "Rules for this repo",
    "Skills and plugins to bundle",
  ]);
  expect(screen.getByRole("textbox", { name: "Compact at" })).toHaveAttribute("placeholder", "Same as Rex lanes: 80");
  expect(screen.getByRole("textbox", { name: "Brief" })).toHaveAttribute("placeholder", "Default");
  expect(asked).not.toHaveBeenCalled();
});

it("folds the card when a repository is linked and shows its name in the summary", async () => {
  stubService(defaultsDoc());
  const { container } = renderCard({
    refinement: { repository: { source_id: "s1", full_name: "acme/skills", folder: "plugin", linked_at: "2026-12-25T10:00:00Z" } },
  });
  await screen.findByRole("combobox", { name: "Stop at" });
  expect(container.querySelector("details")).not.toHaveAttribute("open");
  expect(screen.getByText("Target acme/skills / plugin · stops at The plan, for you to review · new lanes: Separate")).toBeInTheDocument();
});

it("debounces text saves by 600 ms and keeps failed fields reported until fixed", async () => {
  const made = stubService(defaultsDoc());
  made.refusals.compact_at = "compact at is a percent of the context window, 1 to 100";
  renderCard({ refinement: { repository: null } });

  const compact = await screen.findByRole("textbox", { name: "Compact at" });
  vi.useFakeTimers();
  fireEvent.change(compact, { target: { value: "999" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(599); });
  expect(made.saves).toHaveLength(0);

  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(made.saves).toEqual([{ path: `${SAVE}/compact_at`, body: { value: "999" } }]);
  expect(screen.getByRole("alert")).toHaveTextContent("Not saved: compact at is a percent of the context window, 1 to 100");

  // Saving another field cleanly keeps compact_at's failure reported.
  fireEvent.change(screen.getByRole("combobox", { name: "Stop at" }), { target: { value: "pr" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(screen.getByRole("alert")).toHaveTextContent("Not saved: compact at is a percent of the context window, 1 to 100");

  // Fixing compact_at clears the error and reports Saved.
  delete made.refusals.compact_at;
  fireEvent.change(compact, { target: { value: "75" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });
  expect(screen.getByRole("status")).toHaveTextContent("Saved.");
});

it("changing Agent CLI saves cli, first model, and empty effort in dev's order, and updates Your models", async () => {
  const user = userEvent.setup();
  const made = stubService(defaultsDoc(undefined, (doc) => {
    doc.settings.find((s) => s.name === "cli")!.inherited_from = "workflow";
  }));
  renderCard({ refinement: { repository: null } });

  const cli = await screen.findByRole("combobox", { name: "Agent CLI" });
  await user.selectOptions(cli, "codex");

  await waitFor(() => expect(made.saves).toEqual([
    { path: `${SAVE}/cli`, body: { value: "codex" } },
    { path: `${SAVE}/model`, body: { value: "gpt-6.3-astra" } },
    { path: `${SAVE}/effort`, body: { value: "" } },
  ]));
  expect(screen.getByRole("button", { name: "Add to Codex" })).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Model" })).toHaveValue("gpt-6.3-astra");

  // Switching to Antigravity allows empty effort without refusal on the client.
  await user.selectOptions(cli, "agy");
  await waitFor(() => expect(made.saves.slice(-3)).toEqual([
    { path: `${SAVE}/cli`, body: { value: "agy" } },
    { path: `${SAVE}/model`, body: { value: "gemini-4-neon" } },
    { path: `${SAVE}/effort`, body: { value: "" } },
  ]));
});

it("auto-corrects a saved model that belongs to another CLI in the record's own choices, for the owner only", async () => {
  const made = stubService(defaultsDoc(undefined, (doc) => {
    const cli = doc.settings.find((s) => s.name === "cli")!;
    const model = doc.settings.find((s) => s.name === "model")!;
    const effort = doc.settings.find((s) => s.name === "effort")!;
    cli.value = "codex";
    cli.inherited_from = "workflow";
    model.value = "claude-opus-5-5";
    model.inherited_from = "workflow";
    effort.value = "high";
    effort.inherited_from = "workflow";
  }));
  renderCard({ refinement: { repository: null } });

  await waitFor(() => expect(made.saves).toEqual([
    { path: `${SAVE}/model`, body: { value: "gpt-6.3-astra" } },
  ]));
});

it("keeps an unlisted model not in any CLI's list prepended without auto-saving", async () => {
  const made = stubService(defaultsDoc(undefined, (doc) => {
    const cli = doc.settings.find((s) => s.name === "cli")!;
    const model = doc.settings.find((s) => s.name === "model")!;
    cli.value = "codex";
    cli.inherited_from = "workflow";
    model.value = "my-custom-codex";
    model.inherited_from = "workflow";
  }));
  renderCard({ refinement: { repository: null } });

  const select = (await screen.findByRole("combobox", { name: "Model" })) as HTMLSelectElement;
  expect(select.value).toBe("my-custom-codex");
  expect(select.options[0].value).toBe("my-custom-codex");
  expect(made.saves).toEqual([]);
});

it("manages Your models via POST /models: shows added chips, adds with efforts, removes, and reports refusals", async () => {
  const user = userEvent.setup();
  const made = stubService(defaultsDoc(undefined, (doc) => {
    const cli = doc.settings.find((s) => s.name === "cli")!;
    cli.inherited_from = "workflow";
    const claude = cli.choices!.find((c) => c.value === "claude") as {
      value: string;
      label: string;
      models: { value: string; efforts: string[]; added?: boolean }[];
    };
    claude.models.push({
      value: "claude-custom-1",
      efforts: ["high"],
      added: true,
    });
  }));
  renderCard({ refinement: { repository: null } });

  const yours = within(await screen.findByRole("group", { name: "Your models" }));
  expect(yours.getByText("claude-custom-1 (high)")).toBeInTheDocument();

  await user.type(yours.getByRole("textbox", { name: "Custom model name" }), "claude-next");
  await user.click(yours.getByRole("checkbox", { name: "high" }));
  await user.click(yours.getByRole("checkbox", { name: "xhigh" }));
  await user.click(yours.getByRole("button", { name: "Add to Claude Code" }));

  await waitFor(() => expect(made.modelCalls).toEqual([
    { cli: "claude", model: "claude-next", efforts: ["high", "xhigh"] },
  ]));

  await user.click(yours.getByRole("button", { name: "×" }));
  await waitFor(() => expect(made.modelCalls[1]).toEqual({ cli: "claude", model: "claude-custom-1", remove: true }));

  made.modelRefusal = "name the model as its CLI takes it";
  await user.click(yours.getByRole("button", { name: "Add to Claude Code" }));
  expect(await yours.findByRole("alert")).toHaveTextContent("Could not change the model list: name the model as its CLI takes it");
});

it("pre-fills Brief from setting_defaults on workflow and uses workflow brief directly as placeholder on lane", async () => {
  const briefText = "Refine this workflow from the run below.";
  stubService(defaultsDoc("mac", (doc) => {
    doc.setting_defaults = [{ field: "brief", value: briefText }];
  }));

  const wfView = renderCard({ refinement: { repository: null } });
  expect(await screen.findByRole("textbox", { name: "Brief" })).toHaveValue(briefText);
  wfView.unmount();

  renderCard({ refinement: { repository: null } }, "mac");
  const laneBrief = await screen.findByRole("textbox", { name: "Brief" });
  expect(laneBrief).toHaveValue("");
  expect(laneBrief).toHaveAttribute("placeholder", briefText);
});

it("agentSettingOf adapts both separate cli/model/effort records and legacy agent records for eval-form", () => {
  const parsed = parseRefinementSettings(defaultsJson, "new");
  const synthesized = agentSettingOf(parsed.workflow);
  expect(synthesized).toMatchObject({
    name: "agent",
    type: "agent",
    inheritedFrom: "default",
    value: { cli: "claude", model: "claude-opus-5-5", effort: "" },
  });
  expect(synthesized?.choices.find((c) => c.value === "claude")?.models?.length).toBeGreaterThan(0);

  const legacy = {
    name: "agent",
    type: "agent",
    label: "Agent",
    help: "",
    placeholder: null,
    choices: [],
    value: { cli: "codex", model: "gpt-6.3-astra", effort: "high" },
    set: true,
    inheritedFrom: "workflow",
    withheld: null,
    text: null,
    defaultText: null,
  };
  expect(agentSettingOf([legacy])).toBe(legacy);
});
