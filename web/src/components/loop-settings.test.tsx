import { readFileSync } from "node:fs";

import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { chooseModel, key, login, offerModels } from "@/components/loop-model-combobox.test-support";
import { repoImportKeys } from "@/components/repo-imports";
import { agentSettingOf, parseRefinementSettings, refinementKeys } from "@/data/refinement-client";
import * as repoSourcesApi from "@/data/repo-sources-client";
import type { TraceFolderDetail } from "@/data/traces-client";
import { IdentityProvider } from "@/lib/identity";
import * as identityStore from "@/lib/identity-store";
import { LiveEventsProvider } from "@/lib/live-events";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { ViewerQueryClient } from "@/lib/viewer-cache";
import { keyRefusal } from "@/lib/zero-revocation-gate";

import { LoopSettingsCard } from "./loop-settings";
import { StagedLeftNotice } from "./workflow-setting-field";
import { CREDIT_REFUSAL, expectUsageLink } from "@/components/credit-refusal.test-support";

// A build with the Usage section, as the hosted one has.
vi.mock("@/app/(app)/settings/settings-extensions", () => ({
  EXTRA_SETTINGS_SECTIONS: [{ id: "usage", label: "Usage", audience: "all" }],
}));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const SAVE = `/refinement/workflows/${WF}/settings`;
const DEFAULT_BRIEF = "Synthetic default brief for unit tests.";

interface RawSetting {
  workflow: string;
  lane: string | null;
  name: string;
  type: string;
  label: string;
  help: string;
  placeholder: string | null;
  cleared_value?: number;
  choices: { value: string; label: string; models?: { value: string; efforts: string[]; added?: boolean }[] }[] | null;
  value: unknown;
  instead?: string | null;
  set: boolean;
  inherited_from: string;
  withheld: { code?: string; summary: string } | null;
}

interface RawSettingsDoc {
  format: number;
  settings: RawSetting[];
  setting_texts: { workflow: string; lane: string | null; field: string; value: string }[];
  setting_defaults?: { field: string; value: string }[];
}

/** The words of one checked-in guide's paragraph, links included. */
function guideText(slug: string, id: string): string {
  type Inline = { text?: string; content?: Inline[] };
  const words = (runs: Inline[]): string => runs.map((run) => run.text ?? words(run.content ?? [])).join("");
  const guide = JSON.parse(readFileSync(`../services/api/src/ge_api/docs_seed/${slug}.json`, "utf8")) as {
    blocks: { id: string; content: Inline[] }[];
  };
  return words(guide.blocks.find((block) => block.id === id)!.content);
}

/** One workflow folder with refinement enabled. */
function folder(over: Partial<TraceFolderDetail> = {}): TraceFolderDetail {
  return {
    folder_id: WF,
    owner_id: USER,
    name: "Rex lanes",
    created_at: "2026-12-25T10:00:00Z",
    groups: [],
    refinement: { repository: null },
    ...over,
  };
}

/** One setting record in current service records-v1 shape. */
function rec(name: string, type: string, over: Partial<RawSetting> = {}): RawSetting {
  return {
    workflow: WF,
    lane: null,
    name,
    type,
    label: name,
    help: `Help for ${name}.`,
    placeholder: null,
    choices: null,
    value: null,
    set: false,
    inherited_from: "default",
    withheld: null,
    ...over,
  };
}

const CLI_CHOICES = [
  {
    value: "claude",
    label: "Claude Code",
    models: [
      { value: "claude-opus-5-5", efforts: ["low", "medium", "high", "max"] },
      { value: "claude-sonnet-5-5", efforts: ["low", "high"], added: true },
    ],
  },
  {
    value: "codex",
    label: "Codex",
    models: [
      { value: "gpt-6.2-sol", efforts: ["medium", "high", "xhigh"] },
      { value: "gpt-6.2-mini", efforts: ["low", "medium"] },
    ],
  },
  {
    value: "agy",
    label: "Antigravity (agy)",
    models: [{ value: "gemini-4-neon", efforts: [] }],
  },
];

const STOPS = [
  { value: "plan", label: "The plan, for you to review" },
  { value: "pr", label: "A pull request, built and opened (never merged)" },
];

const GROUPS = [
  { value: "on", label: "Group" },
  { value: "review", label: "Group after review" },
  { value: "off", label: "Separate" },
];

/** Build a current records-v1 settings document in the refinement service's setting order. */
function serviceDoc(opts: {
  lane?: string;
  owner?: boolean;
  extraWorkflow?: RawSetting[];
  extraLane?: RawSetting[];
  extraStops?: { value: string; label: string }[];
  wfOverrides?: Partial<Record<string, Partial<RawSetting>>>;
  laneOverrides?: Partial<Record<string, Partial<RawSetting>>>;
  texts?: { lane: string | null; field: string; value: string }[];
} = {}): RawSettingsDoc {
  const { lane, owner = true, extraWorkflow = [], extraLane = [], extraStops = [], wfOverrides = {}, laneOverrides = {}, texts = [] } = opts;
  const cliChoices = owner ? CLI_CHOICES : CLI_CHOICES.map(({ value, label }) => ({ value, label }));
  const stops = [...STOPS, ...extraStops];
  const wfBase: RawSetting[] = [
    rec("target", "label", { label: "Target", value: "not set" }),
    rec("linear", "text", { label: "Linear", placeholder: "STA-123, or a project or issue link" }),
    rec("stop_at", "choice", { label: "Stop at", choices: stops, value: "plan", set: true }),
    rec("group", "choice", { label: "New lanes", choices: GROUPS, value: "off", set: true }),
    rec("master_start", "choice", {
      label: "Master starts",
      choices: [
        { value: "auto", label: "On its own, once every lane in the group is in" },
        { value: "button", label: "When you press Plan the master now" },
      ],
      value: "auto",
      set: true,
    }),
    rec("master_stop_at", "choice", { label: "Master stops at", choices: STOPS, value: "plan", set: true }),
    rec("master_planners", "number", { label: "Master planner helpers", placeholder: "0", value: 0, set: true }),
    rec("master_builders", "number", { label: "Master helper builders", placeholder: "0", value: 0, set: true }),
    rec("cli", "choice", { label: "Agent CLI", choices: cliChoices, value: "claude", set: true }),
    rec("model", "model", { label: "Model", value: "claude-opus-5-5", set: true }),
    rec("effort", "effort", { label: "Effort", value: "", set: false }),
    rec("compact_at", "number", { label: "Compact at", placeholder: "80", value: 80, set: true }),
    rec("planners", "number", { label: "Planner helpers", placeholder: "1", value: 1, set: true }),
    rec("builders", "number", { label: "Helper builders", placeholder: "0", value: 0, set: true }),
    rec("brief", "long_text", { label: "Brief", placeholder: "Cleared, the brief goes back to the default.", set: true }),
    rec("wrong", "long_text", { label: "What went wrong", placeholder: "Optional: points to fix every round" }),
    rec("notes", "long_text", { label: "Notes", placeholder: "Optional" }),
    rec("rules", "long_text", { label: "Rules for this repo", placeholder: "Optional: rules only this target has" }),
    rec("extras", "folders", { label: "Skills and plugins to bundle", placeholder: "Optional: one folder a line" }),
    rec("hide_off", "choice", { label: "Hide the lanes that are off", choices: [{ value: "on", label: "Hidden" }, { value: "off", label: "Shown" }], value: "off", set: true }),
    ...extraWorkflow,
  ].map((item) => ({ ...item, ...(wfOverrides[item.name] ?? {}) }));

  const wfOnly = new Set(["master_start", "master_stop_at", "master_planners", "master_builders", "hide_off"]);
  const laneBase: RawSetting[] = lane
    ? [
        ...wfBase
          .filter((item) => !wfOnly.has(item.name))
          .map((item) => ({
            ...item,
            lane,
            label: item.name === "group" ? "Grouping" : item.label,
            placeholder: null,
            ...(laneOverrides[item.name] ?? {}),
          })),
        ...extraLane.map((item) => ({ ...item, lane })),
      ]
    : [];

  return {
    format: 1,
    settings: [...wfBase, ...laneBase],
    setting_texts: texts.map((t) => ({ workflow: WF, ...t })),
    ...(owner ? { setting_defaults: [{ field: "brief", value: DEFAULT_BRIEF }] } : {}),
  };
}

/** Stub fetch for settings, credentials and database calls. */
function stubService(doc: RawSettingsDoc, opts: { owner?: boolean; credentials?: object } = {}) {
  const { owner = true, credentials = { clis: [], choices: [], picks: [] } } = opts;
  const made = {
    doc,
    saves: [] as { path: string; body: unknown }[],
    credSaves: [] as { path: string; body: unknown }[],
    credReads: 0,
    refusals: {} as Record<string, { status: number; detail: string }>,
    down: false,
    refresh: null as Promise<Response> | null,
    held: null as Promise<void> | null,
    credentials,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) {
        return new Response(JSON.stringify({ is_set: false, connections: owner ? [] : null }));
      }
      if (path.includes("/staged-settings")) {
        return new Response(JSON.stringify({ settings: [] }));
      }
      if (path.includes("/credentials")) {
        if (init?.method === "PUT") {
          made.credSaves.push({ path, body: JSON.parse(String(init.body)) });
          const refusal = made.refusals[path.split("/").at(-1)!];
          if (refusal) {
            const detail = refusal.status === 409 ? { code: "choice_not_offered", message: refusal.detail } : refusal.detail;
            return Response.json({ detail }, { status: refusal.status });
          }
          return new Response(JSON.stringify({ ok: true }));
        }
        made.credReads += 1;
        return new Response(JSON.stringify(made.credentials));
      }
      if (path.startsWith(`${SAVE}/`) && init?.method === "POST") {
        const field = path.slice(`${SAVE}/`.length);
        const body = JSON.parse(String(init.body)) as { value: unknown; lane?: string };
        made.saves.push({ path, body });
        await made.held;
        if (made.refusals[field]) {
          return new Response(JSON.stringify({ detail: made.refusals[field].detail }), { status: made.refusals[field].status });
        }
        const targetLane = body.lane ?? null;
        const item = made.doc.settings.find((each) => each.name === field && each.lane === targetLane);
        if (item && typeof body.value === "string") {
          if (body.value === "") {
            item.value = "";
            item.inherited_from = targetLane ? "workflow" : "default";
          } else {
            item.value = item.type === "number" ? Number(body.value) : body.value;
            item.inherited_from = targetLane ? "lane" : "workflow";
          }
        }
        return new Response(JSON.stringify(made.doc));
      }
      if (path.startsWith(SAVE)) {
        if (made.refresh) return made.refresh;
        if (made.down) return new Response("{}", { status: 503 });
        return new Response(JSON.stringify(made.doc));
      }
      throw new Error(`unexpected fetch ${String(input)}`);
    }),
  );
  return made;
}

/** Render LoopSettingsCard inside the tab's live stream wrapper. */
function renderCard(over: Partial<TraceFolderDetail> = {}, lane?: string, userId = USER) {
  const { Wrapper, client } = liveWrapper();
  return { ...render(<LoopSettingsCard folder={folder(over)} userId={userId} lane={lane} />, { wrapper: Wrapper }), client };
}

/** Toggle the disclosure in one named card, without leaving the current scope. */
function toggle(name = "Loop settings") {
  const region = screen.getByRole("region", { name });
  const summary = region.querySelector("summary");
  expect(summary).toBeVisible();
  fireEvent.click(summary!);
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

it("parses placeholder, setting_defaults, models[].added, and adapts separate cli/model/effort for eval-form", () => {
  const parsed = parseRefinementSettings(serviceDoc({ lane: "control-plane" }), "control-plane");
  const cli = parsed.workflow.find((s) => s.name === "cli")!;
  const brief = parsed.workflow.find((s) => s.name === "brief")!;
  const linear = parsed.workflow.find((s) => s.name === "linear")!;

  expect(linear.placeholder).toBe("STA-123, or a project or issue link");
  expect(brief.defaultText).toBe(DEFAULT_BRIEF);
  expect(cli.choices[0].models?.[1]).toEqual({ value: "claude-sonnet-5-5", efforts: ["low", "high"], added: true });

  const adapted = agentSettingOf(parsed.workflow);
  expect(adapted).toMatchObject({
    name: "agent",
    type: "agent",
    value: { cli: "claude", model: "claude-opus-5-5", effort: "" },
    inheritedFrom: "default",
  });
  expect(adapted?.choices[0].models).toHaveLength(2);
});

it("renders new settings and new choices from service records in service order, and degrades unknown types safely", async () => {
  const user = userEvent.setup();
  const doc = serviceDoc({
    extraWorkflow: [
      rec("max_rounds", "number", { label: "Max rounds", placeholder: "5", value: 5, set: true }),
      rec("cadence", "schedule", { label: "Cadence", value: "nightly", set: true }),
    ],
    extraStops: [{ value: "branch", label: "A branch only, no pull request" }],
  });
  const made = stubService(doc);
  renderCard();

  const stopAt = await screen.findByRole("combobox", { name: "Stop at" });
  expect(within(stopAt).getByRole("option", { name: "A branch only, no pull request" })).toBeInTheDocument();
  await user.selectOptions(stopAt, "branch");
  await waitFor(() => expect(made.saves).toContainEqual({ path: `${SAVE}/stop_at`, body: { value: "branch" } }));

  const maxRounds = screen.getByRole("textbox", { name: "Max rounds" });
  expect(maxRounds).toHaveValue("5");
  const cadence = screen.getByRole("group", { name: "Cadence" });
  expect(within(cadence).getByText("nightly")).toBeInTheDocument();
  expect(within(cadence).queryByRole("textbox")).toBeNull();

  vi.useFakeTimers();
  fireEvent.change(maxRounds, { target: { value: "9" } });
  expect(made.saves.filter((s) => s.path.endsWith("/max_rounds"))).toEqual([]);
  await act(async () => {
    vi.advanceTimersByTime(600);
  });
  vi.useRealTimers();
  await waitFor(() => expect(made.saves).toContainEqual({ path: `${SAVE}/max_rounds`, body: { value: "9" } }));
});

it("cascades CLI -> Model -> Effort in order, clears incompatible effort, and clears lane overrides cleanly", async () => {
  const user = userEvent.setup();
  const made = stubService(serviceDoc({ lane: "control-plane" }));
  renderCard({}, "control-plane");

  const cli = await screen.findByRole("combobox", { name: "Agent CLI" });
  await user.selectOptions(cli, "codex");

  await waitFor(() =>
    expect(made.saves).toEqual([
      { path: `${SAVE}/cli`, body: { value: "codex", lane: "control-plane" } },
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol", lane: "control-plane" } },
      { path: `${SAVE}/effort`, body: { value: "", lane: "control-plane" } },
    ]),
  );

  await user.selectOptions(screen.getByRole("combobox", { name: "Effort" }), "xhigh");
  await waitFor(() =>
    expect(made.saves.at(-1)).toEqual({ path: `${SAVE}/effort`, body: { value: "xhigh", lane: "control-plane" } }),
  );

  // Switching to a model that does not take xhigh clears effort in order.
  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "gpt-6.2-mini");
  await waitFor(() =>
    expect(made.saves.slice(-2)).toEqual([
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-mini", lane: "control-plane" } },
      { path: `${SAVE}/effort`, body: { value: "", lane: "control-plane" } },
    ]),
  );

  // Clearing lane CLI back to "Same as Rex lanes" clears cli, model and effort.
  await user.selectOptions(screen.getByRole("combobox", { name: "Agent CLI" }), "");
  await waitFor(() =>
    expect(made.saves.slice(-3)).toEqual([
      { path: `${SAVE}/cli`, body: { value: "", lane: "control-plane" } },
      { path: `${SAVE}/model`, body: { value: "", lane: "control-plane" } },
      { path: `${SAVE}/effort`, body: { value: "", lane: "control-plane" } },
    ]),
  );
});

it("shows true effective number default on Codex lanes instead of stale workflow value", async () => {
  stubService(
    serviceDoc({
      lane: "control-plane",
      wfOverrides: {
        cli: { value: "codex", inherited_from: "workflow" },
        planners: { value: 0, placeholder: "1", inherited_from: "default" },
      },
      laneOverrides: {
        cli: { value: "claude", inherited_from: "lane" },
        planners: { value: 1, placeholder: null, inherited_from: "default" },
      },
    }),
  );
  renderCard({}, "control-plane");

  const planners = await screen.findByRole("textbox", { name: "Planner helpers" });
  expect(planners).toHaveValue("");
  expect(planners).toHaveAttribute("placeholder", "1 (default)");
});

it("shows the inherited count while clearing a saved lane zero and after refusal", async () => {
  const made = stubService(serviceDoc({
    lane: "web",
    wfOverrides: { builders: { value: 2, inherited_from: "workflow", cleared_value: 0 } },
    laneOverrides: { builders: { value: 0, inherited_from: "lane", cleared_value: 2 } },
  }));
  const post = Promise.withResolvers<void>();
  made.held = post.promise;
  made.refusals.builders = { status: 422, detail: "Change refused." };
  renderCard({}, "web");
  const box = await screen.findByRole("textbox", { name: "Helper builders" });
  expect(box).toHaveValue("0");

  vi.useFakeTimers();
  fireEvent.change(box, { target: { value: "" } });
  expect(box).toHaveValue("");
  expect(box).toHaveAttribute("placeholder", "Same as Rex lanes: 2");
  await act(async () => { vi.advanceTimersByTime(600); });
  vi.useRealTimers();
  expect(made.saves).toEqual([{ path: `${SAVE}/builders`, body: { value: "", lane: "web" } }]);
  expect(screen.getByText("Saving…")).toBeVisible();
  expect(box).toHaveValue("");
  expect(box).toHaveAttribute("placeholder", "Same as Rex lanes: 2");
  post.resolve();
  expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: Change refused.");
  expect(box).toHaveValue("");
  expect(box).toHaveAttribute("placeholder", "Same as Rex lanes: 2");
  expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith(`${SAVE}?lane=web`))).toHaveLength(1);
});

it("shows the workflow cleared count of zero through the reread, then fills the saved default", async () => {
  const made = stubService(serviceDoc({
    wfOverrides: {
      cli: { value: "codex", inherited_from: "workflow" },
      model: { value: "gpt-6.2-sol", inherited_from: "workflow" },
      planners: { value: 2, inherited_from: "workflow", placeholder: "1", cleared_value: 0 },
    },
  }));
  renderCard();
  const box = await screen.findByRole("textbox", { name: "Planner helpers" });
  expect(box).toHaveValue("2");
  const refresh = Promise.withResolvers<Response>();
  made.refresh = refresh.promise;
  vi.useFakeTimers();
  fireEvent.change(box, { target: { value: "" } });
  await act(async () => { vi.advanceTimersByTime(600); });
  vi.useRealTimers();
  expect(made.saves).toEqual([{ path: `${SAVE}/planners`, body: { value: "" } }]);
  expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith(SAVE))).toHaveLength(2);
  expect(box).toHaveValue("");
  expect(box).toHaveAttribute("placeholder", "0");
  expect(screen.getByText("Saving…")).toBeVisible();
  const reread = serviceDoc({
    wfOverrides: {
      cli: { value: "codex", inherited_from: "workflow" },
      model: { value: "gpt-6.2-sol", inherited_from: "workflow" },
      planners: { value: 0, inherited_from: "default", placeholder: "1", cleared_value: 0 },
    },
  });
  refresh.resolve(Response.json(reread));
  expect(await screen.findByText("Saved.")).toBeVisible();
  expect(box).toHaveValue("0");
});

it("refreshes the clear hint in both CLI directions even when lane and workflow counts stay equal", async () => {
  const made = stubService(serviceDoc({
    lane: "web",
    laneOverrides: { planners: { value: 1, inherited_from: "lane", cleared_value: 1 } },
  }));
  renderCard({}, "web");
  const cli = await screen.findByRole("combobox", { name: "Agent CLI" });
  const box = screen.getByRole("textbox", { name: "Planner helpers" });
  for (const [next, model, count, hint] of [
    ["codex", "gpt-6.2-sol", 0, "0 (default)"],
    ["claude", "claude-opus-5-5", 1, "Same as Rex lanes: 1"],
  ] as const) {
    made.refresh = Promise.resolve(Response.json(serviceDoc({
      lane: "web",
      laneOverrides: {
        cli: { value: next, inherited_from: "lane" },
        model: { value: model, inherited_from: "lane" },
        planners: { value: 1, inherited_from: "lane", cleared_value: count },
      },
    })));
    fireEvent.change(cli, { target: { value: next } });
    await waitFor(() => expect(box).toHaveAttribute("placeholder", hint));
    expect(box).toHaveValue("1");
    expect(cli).toHaveValue(next);
  }
});

it("leaves legacy lane override clears blank even with matching counts or unknown provenance", async () => {
  stubService(serviceDoc({
    lane: "web",
    laneOverrides: {
      planners: { value: 1, inherited_from: "lane" },
      builders: { value: 0, inherited_from: "unknown" },
    },
  }));
  renderCard({}, "web");
  const box = await screen.findByRole("textbox", { name: "Planner helpers" });
  vi.useFakeTimers();
  fireEvent.change(box, { target: { value: "" } });
  expect(box).toHaveValue("");
  expect(box).toHaveAttribute("placeholder", "");
  const uncertain = screen.getByRole("textbox", { name: "Helper builders" });
  expect(uncertain).toHaveValue("");
  expect(uncertain).toHaveAttribute("placeholder", "");
});

it("debounces text saves, enforces FIFO ordering per field, and keeps refused fields on the status line until fixed", async () => {
  const made = stubService(serviceDoc());
  let releaseFirst = () => {};
  made.held = new Promise<void>((resolve) => {
    releaseFirst = resolve;
  });
  renderCard();

  const compact = await screen.findByRole("textbox", { name: "Compact at" });
  const linear = screen.getByRole("textbox", { name: "Linear" });

  vi.useFakeTimers();
  fireEvent.change(compact, { target: { value: "70" } });
  await act(async () => {
    vi.advanceTimersByTime(600);
  });
  expect(made.saves).toEqual([{ path: `${SAVE}/compact_at`, body: { value: "70" } }]);
  expect(screen.getByRole("status")).toHaveTextContent("Saving…");

  // Second edit while first is still in flight queues behind it.
  fireEvent.change(compact, { target: { value: "999" } });
  made.refusals.compact_at = { status: 422, detail: "Compact at is a percent of the context window, 1 to 100." };
  await act(async () => {
    vi.advanceTimersByTime(600);
  });
  expect(made.saves).toHaveLength(1);

  made.held = null;
  await act(async () => {
    releaseFirst();
  });
  vi.useRealTimers();

  await waitFor(() =>
    expect(made.saves).toEqual([
      { path: `${SAVE}/compact_at`, body: { value: "70" } },
      { path: `${SAVE}/compact_at`, body: { value: "999" } },
    ]),
  );
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Not saved: Compact at is a percent of the context window, 1 to 100.",
  );
  expect(compact).toHaveValue("999");

  // Saving another field cleanly keeps the refused field reported.
  vi.useFakeTimers();
  fireEvent.change(linear, { target: { value: "STA-1610" } });
  await act(async () => {
    vi.advanceTimersByTime(600);
  });
  vi.useRealTimers();
  await waitFor(() => expect(made.saves.at(-1)).toEqual({ path: `${SAVE}/linear`, body: { value: "STA-1610" } }));
  expect(screen.getByRole("alert")).toHaveTextContent("Compact at is a percent of the context window, 1 to 100.");

  // Fixing compact_at clears the alert and reports Saved.
  delete made.refusals.compact_at;
  vi.useFakeTimers();
  fireEvent.change(compact, { target: { value: "80" } });
  await act(async () => {
    vi.advanceTimersByTime(600);
  });
  vi.useRealTimers();
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(screen.queryByRole("alert")).toBeNull();
});

it("enforces owner vs shared-reader boundaries and keeps Target + Retry usable when service returns 503", async () => {
  const user = userEvent.setup();
  const shared = stubService(serviceDoc({ owner: false }), { owner: false });
  const view = renderCard({ owner_id: "someone-else" });
  toggle();

  expect(await screen.findByText("Claude Code")).toBeInTheDocument();
  expect(screen.queryAllByRole("textbox")).toEqual([]);
  expect(screen.queryAllByRole("combobox")).toEqual([]);
  expect(screen.queryByRole("group", { name: "Sign-in or key" })).toBeNull();
  expect(screen.queryByRole("link", { name: "Settings, Plugins, Workflow refinement" })).toBeNull();
  toggle();
  expect(screen.getByText("Claude Code")).not.toBeVisible();
  toggle();
  expect(screen.getByText("Claude Code")).toBeVisible();
  expect(screen.getByText("Lanes inherit these settings unless overridden.")).toBeVisible();
  expect(screen.queryByText(/You can override them/)).toBeNull();
  expect(screen.queryAllByRole("combobox")).toEqual([]);
  expect(shared.credReads).toBe(0);
  expect(shared.saves).toEqual([]);
  view.unmount();

  const owner = stubService(serviceDoc());
  owner.down = true;
  renderCard();
  expect(await screen.findByRole("alert")).toHaveTextContent("Refinement is unavailable. Try again later.");
  expect(screen.getByRole("group", { name: "Target" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Link a repository" })).toBeInTheDocument();

  owner.down = false;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("combobox", { name: "Stop at" })).toHaveValue("plan");
});

it("updates from live refinement notices without clobbering active typing", async () => {
  const made = stubService(serviceDoc());
  renderCard();

  const linear = await screen.findByRole("textbox", { name: "Linear" });
  fireEvent.change(linear, { target: { value: "STA-999" } });

  made.doc = serviceDoc({ wfOverrides: { stop_at: { value: "pr", inherited_from: "workflow" } } });
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));

  await waitFor(() => expect(screen.getByRole("combobox", { name: "Stop at" })).toHaveValue("pr"));
  expect(linear).toHaveValue("STA-999");
});

it("preserves an explicit cross-provider model and effort on opening without a service substitution", async () => {
  const made = stubService(serviceDoc({
    wfOverrides: {
      cli: { value: "codex", inherited_from: "workflow" },
      model: { value: "claude-opus-5-5", inherited_from: "workflow" },
      effort: { value: "max", set: true, inherited_from: "workflow" },
    },
  }));
  renderCard();
  const effort = await screen.findByRole("combobox", { name: "Effort" });
  expect(made.saves).toEqual([]);
  expect(effort).toHaveValue("max");
  expect(screen.getByRole("group", { name: "Model" })).toHaveTextContent("claude-opus-5-5");
});

it("opens the workflow custom model form from the picker with only this CLI's efforts", async () => {
  stubService(serviceDoc({ wfOverrides: {
    cli: { value: "codex", inherited_from: "workflow" },
    model: { value: "gpt-6.2-sol", inherited_from: "workflow" },
  } }));
  renderCard();
  toggle();
  const button = await screen.findByRole("button", { name: /^Model:/ });
  const disclosure = screen.getByRole("group", { name: "Custom models" });
  expect(disclosure).not.toHaveAttribute("open");
  fireEvent.click(button);
  fireEvent.click(screen.getByRole("button", { name: /Add custom model/ }));
  expect(disclosure).toHaveAttribute("open");
  expect(screen.getByRole("textbox", { name: "Custom model name" })).toHaveFocus();
  expect(within(disclosure).getByRole("checkbox", { name: "xhigh" })).toBeVisible();
  expect(within(disclosure).queryByRole("checkbox", { name: "max" })).toBeNull();
  expect(screen.queryByText(/Antigravity runs at high/)).toBeNull();
});

it.each([
  { status: 401, lane: undefined, detail: "no valid identity on request" },
  { status: 403, lane: "web", detail: "Add your first and last name in Settings → Profile to contribute." },
  { status: 404, lane: "web", detail: "Workflow not found" },
  { status: 409, lane: undefined, detail: "Key removed." },
])("distinguishes a manual role save refusal from lost settings access ($status)", async ({ status, lane, detail }) => {
  const made = stubService(serviceDoc({ lane, wfOverrides: {
    cli: { value: "codex", inherited_from: "workflow" },
    model: { value: "gpt-6.2-sol", inherited_from: "workflow" },
  } }), { credentials: { clis: [offerModels()], choices: [] } });
  made.refusals.planner = { status, detail };
  renderCard({}, lane);
  const planner = await screen.findByRole("combobox", { name: "Planner" });
  vi.useFakeTimers();
  fireEvent.change(screen.getByRole("textbox", { name: "Notes" }), { target: { value: "pending" } });
  fireEvent.change(planner, { target: { value: key.credential_id } });
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  vi.useRealTimers();
  const alert = await screen.findByRole("alert");
  if (status === 409) {
    expect(alert).toHaveTextContent("Key removed.");
    expect(planner).toBeEnabled();
    expect(made.saves).toEqual([{ path: `${SAVE}/notes`, body: { value: "pending" } }]);
    return;
  }
  expect(screen.queryByRole("textbox", { name: "Notes" })).toBeNull();
  expect(screen.queryByRole("combobox", { name: "Planner" })).toBeNull();
  expect(alert).toHaveTextContent(status === 404 ? "Loop settings were not found." : "You don't have access to these settings.");
  expect(made.saves).toEqual([]);
});

it("skips Builder on Planner refusal and keeps the error until Planner saves", async () => {
  const clis = [offerModels()];
  const made = stubService(serviceDoc({ wfOverrides: {
    cli: { value: "codex", inherited_from: "workflow" },
    model: { value: "gpt-6.2-sol", inherited_from: "workflow" },
  } }), { credentials: { clis, choices: [] } });
  made.refusals.planner = { status: 409, detail: "Key removed." };
  renderCard();
  toggle();
  fireEvent.click(await screen.findByRole("button", { name: /^Model:/ }));
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "deepseek" } });
  fireEvent.click(await screen.findByRole("option", { name: "deepseek-v4-pro" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Planner: Key removed.");
  expect(screen.getByRole("button", { name: "Model: deepseek-v4-pro" })).toBeVisible();
  expect(made.credSaves).toEqual([{
    path: `/refinement/workflows/${WF}/credentials/planner`,
    body: { lane: "", cli: "codex", credential_id: key.credential_id },
  }]);

  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "gpt-6.2-mini");
  expect(await screen.findByRole("alert")).toHaveTextContent("Planner: Key removed.");
  expect(made.saves.at(-1)).toEqual({ path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } });

  delete made.refusals.planner;
  made.credentials = { clis, choices: [{ lane: "", role: "planner", cli: "codex", credential: login, problem: null }] };
  const roles = within(screen.getByRole("group", { name: "Sign-in or key" }));
  fireEvent.change(roles.getByRole("combobox", { name: "Planner" }), { target: { value: login.credential_id } });
  expect(await roles.findByText("Saved.")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});

it.each(["planner", "builder"])("keeps a saved %s key when the other role uses a different default", async (role) => {
  const made = stubService(serviceDoc({ wfOverrides: {
    cli: { value: "codex", inherited_from: "workflow" },
    model: { value: "gpt-6.2-sol", inherited_from: "workflow" },
  } }), { credentials: {
    clis: [offerModels()], choices: [{ lane: "", role, cli: "codex", credential: key, problem: null }],
  } });
  renderCard();
  toggle();
  fireEvent.click(await screen.findByRole("button", { name: /^Model:/ }));
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "deepseek" } });
  fireEvent.click(await screen.findByRole("option", { name: "deepseek-v4-pro" }));
  await screen.findByText("Saved.");
  expect(made.credSaves).toEqual([]);
  const other = role === "planner" ? "Builder" : "Planner";
  expect(screen.getByText(new RegExp(other + ".*doesn.t list deepseek-v4-pro"))).toBeVisible();
});

it.each(["removed", "unusable", "ambiguous"])("distinguishes a missing Planner credential from a missing model (%s)", async (problem) => {
  const offered = offerModels();
  const builder = { lane: "", role: "builder", cli: "codex", credential: key, problem: null };
  const planner = { ...builder, role: "planner", credential: problem === "removed" ? null : { ...login, credential_id: WF },
    problem: "choice_" + problem };
  const ambiguous = problem === "ambiguous";
  stubService(serviceDoc({ wfOverrides: {
    cli: { value: "codex", inherited_from: "workflow" },
    model: { value: "deepseek-v4-pro", inherited_from: "workflow" },
  } }), { credentials: {
    clis: [ambiguous ? { ...offered, default_id: null, default_problem: "credential_ambiguous" } : offered],
    choices: ambiguous ? [builder] : [planner, builder],
  } });
  renderCard();
  toggle();
  await screen.findByRole("button", { name: "Model: deepseek-v4-pro" });
  expect(screen.queryByText(/Planner.*doesn.t list/)).toBeNull();
  const warning = screen.getByText(/Planner needs a sign-in or key/);
  expect(within(warning).getByRole("link", { name: "Edit credentials" })).toBeVisible();
});

it("replaces the previous Planner's effort options with CLI levels when the roles stay split", async () => {
  const other = { ...login, label: "Work", credential_id: "ab532e32-8b5e-4b57-89c9-a469b0538991" };
  const offered = offerModels();
  offered.credentials.push(other);
  const planner = { lane: "", role: "planner", cli: "codex", credential: key, problem: null };
  const builder = { ...planner, role: "builder", credential: login };
  const made = stubService(serviceDoc({ wfOverrides: {
    cli: { value: "codex", inherited_from: "workflow" },
    model: { value: "gpt-6.2-sol", inherited_from: "workflow" },
  } }), { credentials: { clis: [offered], choices: [planner, builder] } });
  renderCard();
  toggle();
  fireEvent.click(await screen.findByRole("button", { name: /^Model:/ }));
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "deepseek" } });
  fireEvent.click(await screen.findByRole("option", { name: "deepseek-v4-pro" }));
  await screen.findByText("Saved.");
  const effort = screen.getByRole("combobox", { name: "Effort" });
  /** Read the effort values in menu order, including the default. */
  const levels = () => within(effort).getAllByRole("option").map((option) => option.getAttribute("value"));
  expect(within(effort).getByRole("option", { name: "low" })).toBeVisible();
  expect(levels()).toEqual(["", "low"]);
  made.credentials = { clis: [offered], choices: [{ ...planner, credential: other }, builder] };
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Planner" })).toHaveValue(other.credential_id));
  expect(screen.getByRole("button", { name: "Model: deepseek-v4-pro" })).toBeVisible();
  expect(levels()).toEqual(["", "none", "minimal", "medium", "high", "xhigh", "low"]);
});

it.each([false, true])("saves a gateway model in the lane and respects split role overrides (%s)", async (split) => {
  const lane = "web";
  const credentials = {
    clis: [offerModels()],
    choices: split ? [
      { lane, role: "planner", cli: "codex", credential: login, problem: null },
      { lane: "", role: "builder", cli: "codex", credential: key, problem: null },
    ] : [],
  };
  const made = stubService(serviceDoc({ lane, laneOverrides: {
    cli: { value: "codex", inherited_from: "lane" },
    model: { value: "gpt-6.2-sol", inherited_from: "lane" },
    effort: { value: "high", set: true, inherited_from: "lane" },
  } }), { credentials });
  renderCard({}, lane);
  toggle(`Loop settings for ${lane}`);
  await screen.findByRole("group", { name: "Model" });
  const button = screen.queryByRole("button", { name: /^Model:/ });
  expect(button).toBeVisible();
  fireEvent.click(button!);
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "deepseek" } });
  const row = await screen.findByRole("option", { name: "deepseek-v4-pro" });
  expect(row.closest('[role="group"]')).toHaveAccessibleName(/Lab.*DeepSeek.*API key/i);
  fireEvent.click(row);
  await waitFor(() => expect(made.saves).toEqual([
    { path: SAVE + "/model", body: { value: "deepseek-v4-pro", lane } },
    { path: SAVE + "/effort", body: { value: "", lane } },
  ]));
  await screen.findByText("Saved.");
  if (split) {
    expect(made.credSaves).toEqual([]);
    expect(screen.getByText(/Planner.*doesn.t list deepseek-v4-pro/i)).toBeVisible();
  } else {
    expect(made.credSaves).toEqual(["planner", "builder"].map((role) => ({
      path: `/refinement/workflows/${WF}/credentials/${role}`,
      body: { lane, cli: "codex", credential_id: key.credential_id },
    })));
  }
});

it("auto-repairs a saved model that belongs to another CLI on mount", async () => {
  const made = stubService(
    serviceDoc({
      wfOverrides: {
        cli: { value: "codex", inherited_from: "workflow" },
        model: { value: "claude-opus-5-5", instead: "gpt-6.2-sol", inherited_from: "workflow" },
        effort: { value: "max", inherited_from: "workflow" },
      },
    }),
  );
  renderCard();

  await waitFor(() =>
    expect(made.saves).toEqual([
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol" } },
      { path: `${SAVE}/effort`, body: { value: "" } },
    ]),
  );
});

it("uses the service's effective default placeholder on Codex workflow planners instead of stale placeholder", async () => {
  stubService(
    serviceDoc({
      wfOverrides: {
        cli: { value: "codex", inherited_from: "workflow" },
        planners: { value: 0, placeholder: "1", inherited_from: "default" },
      },
    }),
  );
  renderCard();

  const planners = await screen.findByRole("textbox", { name: "Planner helpers" });
  expect(planners).toHaveValue("0");
  expect(planners).toHaveAttribute("placeholder", "0");
});

it.each([undefined, "control-plane"])("starts unlinked inline settings closed for scope %s", async (lane) => {
  stubService(serviceDoc({ lane }));
  renderCard({}, lane);
  const name = lane ? `Loop settings for ${lane}` : "Loop settings";
  const card = screen.getByRole("region", { name });
  const details = card.querySelector("details")!;
  expect(details).not.toHaveAttribute("open");
  await waitFor(() => expect(details.querySelector("summary")).toHaveTextContent(/No target: runs wait.*stops at/));
  toggle(name);
  expect(await within(card).findByRole("group", { name: "Target" })).toBeVisible();
});

it("shows the inherited repository and offers a lane override without Unlink", async () => {
  stubService(
    serviceDoc({
      lane: "control-plane",
      wfOverrides: { target: { value: "acme/toolkit", set: true, inherited_from: "workflow" } },
      laneOverrides: { target: { value: "acme/toolkit", set: true, inherited_from: "workflow" } },
    }),
  );
  renderCard(
    {
      refinement: {
        repository: { source_id: "src-1", full_name: "acme/toolkit", folder: "skills", linked_at: "2026-12-25T10:00:00Z" },
      },
    },
    "control-plane",
  );
  toggle("Loop settings for control-plane");

  const target = await screen.findByRole("group", { name: "Target" });
  expect(within(target).getByText("acme/toolkit · skills")).toBeVisible();
  expect(within(target).getByText("Inherited from workflow")).toBeVisible();
  expect(within(target).getByRole("button", { name: "Override" })).toBeVisible();
  expect(within(target).queryByRole("button", { name: "Unlink" })).toBeNull();
  expect(screen.getByText("Empty fields inherit from Rex lanes.")).toBeVisible();
  expect(screen.getByText(/Target acme\/toolkit \/ skills/)).toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Loop settings for control-plane" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Loop settings for control-plane" }).querySelector("details")).toHaveAttribute("open");
  toggle("Loop settings for control-plane");
  expect(screen.getByRole("heading", { level: 2 })).toHaveAccessibleName(
    "Loop settings for control-plane Target acme/toolkit / skills · stops at The plan, for you to review",
  );
});

it("keeps the expanded workflow card and header summary updated when a repository is linked mid-edit", async () => {
  stubService(serviceDoc());
  const { Wrapper } = liveWrapper();
  const { rerender } = render(
    <LoopSettingsCard folder={folder({ refinement: { repository: null } })} userId={USER} />,
    { wrapper: Wrapper },
  );
  toggle();
  await screen.findByRole("combobox", { name: "Stop at" });
  expect(screen.getByRole("region", { name: "Loop settings" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Loop settings" }).querySelector("details")).toHaveAttribute("open");
  expect(screen.getByText(/No target: runs wait/)).toBeInTheDocument();

  rerender(
    <LoopSettingsCard
      folder={folder({
        refinement: {
          repository: { source_id: "src-1", full_name: "acme/toolkit", folder: "skills", linked_at: "2026-12-25T10:00:00Z" },
        },
      })}
      userId={USER}
    />,
  );
  expect(screen.getByRole("region", { name: "Loop settings" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Loop settings" }).querySelector("details")).toHaveAttribute("open");
  expect(screen.getByText(/Target acme\/toolkit \/ skills/)).toBeInTheDocument();
});

it("flushes a pending debounced edit when unmounting within 600 ms", async () => {
  const made = stubService(serviceDoc());
  const view = renderCard();
  const linear = await screen.findByRole("textbox", { name: "Linear" });

  vi.useFakeTimers();
  fireEvent.change(linear, { target: { value: "STA-888" } });
  expect(made.saves).toEqual([]);
  view.unmount();
  vi.useRealTimers();

  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/linear`, body: { value: "STA-888" } }]));
});

it("stops a sequential CLI save at the first refused step instead of posting mismatched model/effort", async () => {
  const user = userEvent.setup();
  const made = stubService(serviceDoc());
  made.refusals.cli = { status: 422, detail: "CLI change refused." };
  renderCard();

  const cli = await screen.findByRole("combobox", { name: "Agent CLI" });
  await user.selectOptions(cli, "codex");

  expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: CLI change refused.");
  expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]);
});

it("serializes related CLI, Model and Effort saves as whole user changes so later picks win after a held CLI write", async () => {
  const user = userEvent.setup();
  const made = stubService(serviceDoc());
  let releaseCli = () => {};
  let heldOnce = false;
  const origFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === `${SAVE}/cli` && init?.method === "POST" && !heldOnce) {
        heldOnce = true;
        made.held = new Promise<void>((resolve) => {
          releaseCli = resolve;
        });
      } else {
        made.held = null;
      }
      return origFetch(input, init);
    }),
  );
  renderCard();

  const cli = await screen.findByRole("combobox", { name: "Agent CLI" });
  const model = screen.getByRole("button", { name: /^Model:/ });
  const effort = screen.getByRole("combobox", { name: "Effort" });

  await user.selectOptions(cli, "codex");
  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]));

  // Pick a different model and effort while the CLI request is still held.
  chooseModel(model, "gpt-6.2-mini");
  await user.selectOptions(effort, "low");
  expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]);

  act(() => releaseCli());

  await waitFor(() => expect(made.saves).toHaveLength(5));
  expect(made.saves).toEqual([
    { path: `${SAVE}/cli`, body: { value: "codex" } },
    { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol" } },
    { path: `${SAVE}/effort`, body: { value: "" } },
    { path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } },
    { path: `${SAVE}/effort`, body: { value: "low" } },
  ]);
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(cli).toHaveValue("codex");
  expect(model).toHaveTextContent("gpt-6.2-mini");
  expect(effort).toHaveValue("low");
});

it("ignores stale historical service target records when no app repository is linked at workflow or lane scope", async () => {
  stubService(
    serviceDoc({
      lane: "control-plane",
      wfOverrides: { target: { value: "stale/wf-local-repo", set: true, inherited_from: "workflow" } },
      laneOverrides: { target: { value: "stale/lane-local-repo", set: true, inherited_from: "lane" } },
    }),
  );
  const wfView = renderCard({ refinement: { repository: null } });
  toggle();
  await screen.findByRole("combobox", { name: "Stop at" });
  const wfTarget = screen.getByRole("group", { name: "Target" });
  expect(within(wfTarget).getByText("None linked.")).toBeInTheDocument();
  expect(within(wfTarget).queryByText(/stale\/wf-local-repo/)).toBeNull();
  expect(screen.getByText(/No target: runs wait/)).toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Loop settings" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Loop settings" }).querySelector("details")).toHaveAttribute("open");
  expect(screen.getByText("Lanes inherit these settings unless overridden.")).toBeVisible();
  wfView.unmount();

  renderCard(
    {
      refinement: {
        repository: null,
      },
    },
    "control-plane",
  );
  toggle("Loop settings for control-plane");
  await screen.findByRole("combobox", { name: "Stop at" });
  const laneTarget = screen.getByRole("group", { name: "Target" });
  expect(within(laneTarget).getByText("None linked for this lane.")).toBeInTheDocument();
  expect(within(laneTarget).queryByText(/stale\/lane-local-repo/)).toBeNull();
  expect(within(laneTarget).queryByText(/acme\/toolkit/)).toBeNull();
  expect(screen.getByText(/No target: runs wait/)).toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Loop settings for control-plane" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Loop settings for control-plane" }).querySelector("details")).toHaveAttribute("open");
  expect(screen.getByText("Empty fields inherit from Rex lanes.")).toBeInTheDocument();
});

it("keeps a later effort refusal visible without stranding local picks after earlier serialized agent saves succeed", async () => {
  const user = userEvent.setup();
  const made = stubService(serviceDoc());
  let releaseCli = () => {};
  let heldOnce = false;
  const origFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === `${SAVE}/cli` && init?.method === "POST" && !heldOnce) {
        heldOnce = true;
        made.held = new Promise<void>((resolve) => {
          releaseCli = resolve;
        });
      } else {
        made.held = null;
      }
      return origFetch(input, init);
    }),
  );
  renderCard();

  const cli = await screen.findByRole("combobox", { name: "Agent CLI" });
  const model = screen.getByRole("button", { name: /^Model:/ });
  const effort = screen.getByRole("combobox", { name: "Effort" });

  await user.selectOptions(cli, "codex");
  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]));
  chooseModel(model, "gpt-6.2-mini");
  made.refusals.effort = { status: 422, detail: "Effort refused." };
  await user.selectOptions(effort, "low");

  act(() => releaseCli());

  expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: Effort refused.");
  await waitFor(() => expect(model).toHaveTextContent("gpt-6.2-mini"));
  expect(cli).toHaveValue("codex");
  expect(effort).toHaveValue("");
});

it("drops queued dependent model/effort writes when a held CLI save is refused, keeps independent fields working, and allows fresh recovery", async () => {
  const user = userEvent.setup();
  const made = stubService(serviceDoc());
  let releaseCli = () => {};
  let heldOnce = false;
  const origFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === `${SAVE}/cli` && init?.method === "POST" && !heldOnce) {
        heldOnce = true;
        made.held = new Promise<void>((resolve) => {
          releaseCli = resolve;
        });
      } else {
        made.held = null;
      }
      return origFetch(input, init);
    }),
  );
  renderCard();

  const cli = await screen.findByRole("combobox", { name: "Agent CLI" });
  const model = screen.getByRole("button", { name: /^Model:/ });
  const effort = screen.getByRole("combobox", { name: "Effort" });
  const stopAt = screen.getByRole("combobox", { name: "Stop at" });

  await user.selectOptions(cli, "codex");
  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]));

  chooseModel(model, "gpt-6.2-mini");
  await user.selectOptions(effort, "low");
  expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]);

  made.refusals.cli = { status: 422, detail: "CLI change refused." };
  act(() => releaseCli());

  expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: CLI change refused.");
  expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]);
  expect(cli).toHaveValue("claude");
  expect(model).toHaveTextContent("claude-opus-5-5");
  expect(effort).toHaveValue("");

  // Independent field still saves while refusal stays visible.
  await user.selectOptions(stopAt, "pr");
  await waitFor(() => expect(made.saves).toContainEqual({ path: `${SAVE}/stop_at`, body: { value: "pr" } }));
  expect(screen.getByRole("alert")).toHaveTextContent("Not saved: CLI change refused.");

  // Fresh selection after refusal recovers cleanly.
  delete made.refusals.cli;
  await user.selectOptions(cli, "codex");
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(cli).toHaveValue("codex");
  expect(model).toHaveTextContent("gpt-6.2-sol");
  expect(effort).toHaveValue("");
});

it("drops a queued dependent effort write when a held model save is refused, then allows fresh model recovery", async () => {
  const user = userEvent.setup();
  const made = stubService(
    serviceDoc({
      wfOverrides: {
        cli: { value: "codex", inherited_from: "workflow" },
        model: { value: "gpt-6.2-sol", inherited_from: "workflow" },
        effort: { value: "high", inherited_from: "workflow" },
      },
    }),
  );
  let releaseModel = () => {};
  let heldOnce = false;
  const origFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === `${SAVE}/model` && init?.method === "POST" && !heldOnce) {
        heldOnce = true;
        made.held = new Promise<void>((resolve) => {
          releaseModel = resolve;
        });
      } else {
        made.held = null;
      }
      return origFetch(input, init);
    }),
  );
  renderCard();

  const model = await screen.findByRole("button", { name: /^Model:/ });
  const effort = screen.getByRole("combobox", { name: "Effort" });

  chooseModel(model, "gpt-6.2-mini");
  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } }]));

  await user.selectOptions(effort, "low");
  expect(made.saves).toEqual([{ path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } }]);

  made.refusals.model = { status: 422, detail: "Model change refused." };
  act(() => releaseModel());

  expect(await screen.findByRole("alert")).toHaveTextContent("Not saved: Model change refused.");
  expect(made.saves).toEqual([{ path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } }]);
  expect(model).toHaveTextContent("gpt-6.2-sol");
  expect(effort).toHaveValue("high");

  // Fresh selection after refusal recovers cleanly.
  delete made.refusals.model;
  chooseModel(model, "gpt-6.2-mini");
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(model).toHaveTextContent("gpt-6.2-mini");
  expect(effort).toHaveValue("");
});

it("preserves agent save order across card remounts and recovers after a rejected unmounted batch", async () => {
  const user = userEvent.setup();
  const made = stubService(serviceDoc());
  let releaseFirst = () => {};
  let holdNextCli = true;
  let refuseValue: string | null = null;
  const origFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === `${SAVE}/cli` && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        if (holdNextCli) {
          holdNextCli = false;
          made.held = new Promise<void>((resolve) => {
            releaseFirst = resolve;
          });
        } else {
          made.held = null;
        }
        if (refuseValue && body.value === refuseValue) {
          made.refusals.cli = { status: 422, detail: "Stale refusal." };
        } else {
          delete made.refusals.cli;
        }
        return origFetch(input, init);
      }
      made.held = null;
      return origFetch(input, init);
    }),
  );
  const { Wrapper } = liveWrapper();
  const view = render(<LoopSettingsCard folder={folder()} userId={USER} />, { wrapper: Wrapper });

  const cli1 = await screen.findByRole("combobox", { name: "Agent CLI" });
  const model1 = screen.getByRole("button", { name: /^Model:/ });
  await user.selectOptions(cli1, "codex");
  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]));
  chooseModel(model1, "gpt-6.2-mini");

  // Unmount and remount the same scope while the first batch is still in flight.
  view.unmount();
  const view2 = render(<LoopSettingsCard folder={folder()} userId={USER} />, { wrapper: Wrapper });
  const cli2 = await screen.findByRole("combobox", { name: "Agent CLI" });
  await user.selectOptions(cli2, "agy");
  expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]);

  act(() => releaseFirst());
  await waitFor(() =>
    expect(made.saves).toEqual([
      { path: `${SAVE}/cli`, body: { value: "codex" } },
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol" } },
      { path: `${SAVE}/effort`, body: { value: "" } },
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } },
      { path: `${SAVE}/cli`, body: { value: "agy" } },
      { path: `${SAVE}/model`, body: { value: "gemini-4-neon" } },
      { path: `${SAVE}/effort`, body: { value: "" } },
    ]),
  );

  // Now fail the unmounted first batch and verify the remounted card's fresh batch still runs afterwards.
  made.saves.length = 0;
  holdNextCli = true;
  refuseValue = "codex";
  await user.selectOptions(cli2, "codex");
  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]));

  view2.unmount();
  render(<LoopSettingsCard folder={folder()} userId={USER} />, { wrapper: Wrapper });
  const cli3 = await screen.findByRole("combobox", { name: "Agent CLI" });
  await user.selectOptions(cli3, "agy");
  expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]);

  act(() => releaseFirst());
  await waitFor(() =>
    expect(made.saves).toEqual([
      { path: `${SAVE}/cli`, body: { value: "codex" } },
      { path: `${SAVE}/cli`, body: { value: "agy" } },
      { path: `${SAVE}/model`, body: { value: "gemini-4-neon" } },
      { path: `${SAVE}/effort`, body: { value: "" } },
    ]),
  );
});

it("isolates shared save queues across viewers, workflows, lanes, and field groups", async () => {
  const user = userEvent.setup();
  const WF2 = "f0000000-0000-4000-8000-000000000002";
  const OTHER_USER = "other-owner";
  const made = stubService(serviceDoc({ lane: "lane-a" }));
  let releaseLaneA = () => {};
  const origFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/settings?lane=lane-b")) {
        return new Response(JSON.stringify(serviceDoc({ lane: "lane-b" })));
      }
      if (path === `/refinement/workflows/${WF2}/settings?lane=lane-a` && (init?.method ?? "GET") === "GET") {
        return new Response(JSON.stringify(serviceDoc({ lane: "lane-a" })));
      }
      if (path.startsWith(`/refinement/workflows/${WF2}/settings/`) && init?.method === "POST") {
        made.saves.push({ path, body: JSON.parse(String(init.body)) });
        return new Response(JSON.stringify(serviceDoc({ lane: "lane-a" })));
      }
      if (path === `${SAVE}/cli` && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { lane?: string };
        if (body.lane === "lane-a" && made.saves.length === 0) {
          made.held = new Promise<void>((resolve) => {
            releaseLaneA = resolve;
          });
          return origFetch(input, init);
        }
      }
      made.held = null;
      return origFetch(input, init);
    }),
  );
  const { Wrapper } = liveWrapper();
  render(
    <>
      <LoopSettingsCard folder={folder()} userId={USER} lane="lane-a" />
      <LoopSettingsCard folder={folder()} userId={USER} lane="lane-b" />
      <LoopSettingsCard folder={folder({ folder_id: WF2, name: "Other wf" })} userId={USER} lane="lane-a" />
      <LoopSettingsCard folder={folder({ owner_id: OTHER_USER, name: "Other viewer" })} userId={OTHER_USER} lane="lane-a" />
    </>,
    { wrapper: Wrapper },
  );

  const cards = await screen.findAllByRole("region", { name: /^Loop settings for / });
  const [cardA, cardB, cardWf2, cardViewer2] = cards;
  for (const card of cards) await within(card).findByRole("combobox", { name: "Agent CLI" });

  await user.selectOptions(within(cardA).getByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() =>
    expect(made.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex", lane: "lane-a" } }]),
  );

  // While lane-a's agent queue is held, another lane, workflow, viewer, and field group proceed immediately.
  await user.selectOptions(within(cardB).getByRole("combobox", { name: "Agent CLI" }), "agy");
  await user.selectOptions(within(cardWf2).getByRole("combobox", { name: "Agent CLI" }), "agy");
  await user.selectOptions(within(cardViewer2).getByRole("combobox", { name: "Agent CLI" }), "agy");
  await user.selectOptions(within(cardA).getByRole("combobox", { name: "Stop at" }), "pr");
  await waitFor(() => {
    expect(made.saves).toContainEqual({ path: `${SAVE}/cli`, body: { value: "agy", lane: "lane-b" } });
    expect(made.saves).toContainEqual({ path: `/refinement/workflows/${WF2}/settings/cli`, body: { value: "agy", lane: "lane-a" } });
    expect(made.saves).toContainEqual({ path: `${SAVE}/cli`, body: { value: "agy", lane: "lane-a" } });
    expect(made.saves).toContainEqual({ path: `${SAVE}/stop_at`, body: { value: "pr", lane: "lane-a" } });
  });
  expect(made.saves).not.toContainEqual({ path: `${SAVE}/model`, body: { value: "gpt-6.2-sol", lane: "lane-a" } });

  act(() => releaseLaneA());
  await waitFor(() =>
    expect(made.saves).toContainEqual({ path: `${SAVE}/model`, body: { value: "gpt-6.2-sol", lane: "lane-a" } }),
  );
});

it("keeps a reset button for legacy combined type=agent overrides at workflow and lane scopes", async () => {
  const user = userEvent.setup();
  const wfAgent = rec("agent", "agent", {
    label: "Agent",
    value: { cli: "claude", model: "claude-opus-5-5", effort: "high" },
    set: true,
    inherited_from: "workflow",
    choices: CLI_CHOICES,
  });
  const laneAgent = rec("agent", "agent", {
    lane: "mac",
    label: "Agent",
    value: { cli: "codex", model: "gpt-6.2-sol", effort: "high" },
    set: true,
    inherited_from: "lane",
    choices: CLI_CHOICES,
  });
  const made = stubService({ format: 1, settings: [wfAgent, laneAgent], setting_texts: [] });

  const view = renderCard();
  const wfReset = await screen.findByRole("button", { name: "Use the default" });
  await user.click(wfReset);
  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/agent`, body: { value: "" } }]));
  view.unmount();

  made.saves.length = 0;
  renderCard({}, "mac");
  const laneReset = await screen.findByRole("button", { name: "Use the workflow's" });
  await user.click(laneReset);
  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/agent`, body: { value: "", lane: "mac" } }]));
});

it("materializes the Settings, Plugins agent on first Effort-only or Model-only edit", async () => {
  const user = userEvent.setup();
  const pluginsCreds = {
    clis: [],
    choices: [],
    picks: [
      {
        plugin: "workflow-refinement",
        role: "builder",
        agent: { cli: "codex", model: "gpt-6.2-sol", effort: "xhigh" },
        credential: null,
        problem: null,
      },
    ],
  };

  // Case 1: Effort-only edit materializes cli, model, and effort together so readback stays on Codex.
  const doc1 = serviceDoc();
  const made1 = stubService(doc1, { credentials: pluginsCreds });
  const origFetch1 = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await origFetch1(input, init);
      if (init?.method === "POST") {
        const field = String(input).split("/").at(-1);
        const { value } = JSON.parse(String(init.body)) as { value: string };
        const row = made1.doc.settings.find((each) => each.lane === null && each.name === field);
        if (row) {
          row.value = value;
          row.inherited_from = "workflow";
        }
      }
      return res;
    }),
  );
  const view1 = renderCard();
  const cli1 = await screen.findByRole("combobox", { name: "Agent CLI" });
  const model1 = screen.getByRole("button", { name: /^Model:/ });
  const effort1 = screen.getByRole("combobox", { name: "Effort" });
  expect(cli1).toHaveValue("codex");
  expect(model1).toHaveTextContent("gpt-6.2-sol");
  expect(effort1).toHaveValue("xhigh");

  await user.selectOptions(effort1, "high");
  await waitFor(() =>
    expect(made1.saves).toEqual([
      { path: `${SAVE}/cli`, body: { value: "codex" } },
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol" } },
      { path: `${SAVE}/effort`, body: { value: "high" } },
    ]),
  );
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(cli1).toHaveValue("codex");
  expect(model1).toHaveTextContent("gpt-6.2-sol");
  expect(effort1).toHaveValue("high");
  view1.unmount();

  // Case 2: Model-only edit materializes cli, model, and cleared incompatible effort with no Claude snapback.
  const doc2 = serviceDoc();
  const made2 = stubService(doc2, { credentials: pluginsCreds });
  const origFetch2 = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await origFetch2(input, init);
      if (init?.method === "POST") {
        const field = String(input).split("/").at(-1);
        const { value } = JSON.parse(String(init.body)) as { value: string };
        const row = made2.doc.settings.find((each) => each.lane === null && each.name === field);
        if (row) {
          row.value = value;
          row.inherited_from = value ? "workflow" : "default";
        }
      }
      return res;
    }),
  );
  renderCard();
  const cli2 = await screen.findByRole("combobox", { name: "Agent CLI" });
  const model2 = screen.getByRole("button", { name: /^Model:/ });
  const effort2 = screen.getByRole("combobox", { name: "Effort" });
  chooseModel(model2, "gpt-6.2-mini");
  await waitFor(() =>
    expect(made2.saves).toEqual([
      { path: `${SAVE}/cli`, body: { value: "codex" } },
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } },
      { path: `${SAVE}/effort`, body: { value: "" } },
    ]),
  );
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(cli2).toHaveValue("codex");
  expect(model2).toHaveTextContent("gpt-6.2-mini");
  expect(effort2).toHaveValue("");

  // Case 3: Lane scope with Plugins defaults materializes cli, model, and effort at lane scope.
  cleanup();
  const doc3 = serviceDoc({ lane: "mac" });
  const made3 = stubService(doc3, { credentials: pluginsCreds });
  const origFetch3 = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await origFetch3(input, init);
      if (init?.method === "POST") {
        const field = String(input).split("/").at(-1);
        const { value, lane } = JSON.parse(String(init.body)) as { value: string; lane?: string };
        const row = made3.doc.settings.find((each) => each.lane === (lane ?? null) && each.name === field);
        if (row) {
          row.value = value;
          row.inherited_from = lane ? "lane" : "workflow";
        }
      }
      return res;
    }),
  );
  renderCard({}, "mac");
  const cli3 = await screen.findByRole("combobox", { name: "Agent CLI" });
  const model3 = screen.getByRole("button", { name: /^Model:/ });
  const effort3 = screen.getByRole("combobox", { name: "Effort" });
  await user.selectOptions(effort3, "high");
  await waitFor(() =>
    expect(made3.saves).toEqual([
      { path: `${SAVE}/cli`, body: { value: "codex", lane: "mac" } },
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol", lane: "mac" } },
      { path: `${SAVE}/effort`, body: { value: "high", lane: "mac" } },
    ]),
  );
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(cli3).toHaveValue("codex");
  expect(model3).toHaveTextContent("gpt-6.2-sol");
  expect(effort3).toHaveValue("high");
});

it("skips follow-up effort and suppresses auto-repair across live refetch, stale inCurrent refresh, unrelated save, and manual retry", async () => {
  const user = userEvent.setup();
  const pluginsCreds = {
    clis: [],
    choices: [],
    picks: [
      {
        plugin: "workflow-refinement",
        role: "builder",
        agent: { cli: "codex", model: "gpt-6.2-sol", effort: "xhigh" },
        credential: null,
        problem: null,
      },
    ],
  };

  let releaseModel!: () => void;
  let modelRefuse = true;
  let settingsReads = 0;
  const doc = serviceDoc();
  const made = stubService(doc, { credentials: pluginsCreds });
  const baseFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === SAVE && (!init?.method || init.method === "GET")) {
        settingsReads += 1;
      }
      if (path === `${SAVE}/model` && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        made.saves.push({ path, body });
        if (modelRefuse) {
          await new Promise<void>((resolve) => {
            releaseModel = resolve;
          });
          return new Response(JSON.stringify({ detail: "Model refused." }), { status: 422 });
        }
        const row = made.doc.settings.find((each) => each.lane === null && each.name === "model");
        if (row) {
          row.value = body.value;
          row.inherited_from = "workflow";
        }
        return new Response(JSON.stringify(made.doc));
      }
      return baseFetch(input, init);
    }),
  );

  renderCard();
  await screen.findByRole("combobox", { name: "Agent CLI" });
  const modelSelect = screen.getByRole("button", { name: /^Model:/ });
  const effortSelect = screen.getByRole("combobox", { name: "Effort" });
  expect(effortSelect).toHaveValue("xhigh");
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));

  // 1. First effort edit from Plugins materializes cli (accepted) then model (held).
  await user.selectOptions(effortSelect, "high");
  await waitFor(() =>
    expect(made.saves).toEqual([
      { path: `${SAVE}/cli`, body: { value: "codex" } },
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol" } },
    ]),
  );

  // 2. Live settings notice arrives while model is held, flipping allDefault=false (cli=codex, model still claude-opus-5-5).
  const readsBeforeNotice = settingsReads;
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(settingsReads).toBeGreaterThan(readsBeforeNotice));

  // 3. User edits Effort again while model is held; then held model is refused 422.
  await user.selectOptions(effortSelect, "medium");
  act(() => releaseModel());

  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Model refused."));
  // Neither follow-up effort=medium nor an auto-repair retry of model may be posted.
  expect(made.saves).toEqual([
    { path: `${SAVE}/cli`, body: { value: "codex" } },
    { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol" } },
  ]);

  // 4. Stale inCurrent refresh (claude/claude-opus-5-5) followed by mismatched refresh (codex/claude-opus-5-5)
  // must neither clear the refusal nor trigger repeat auto-repair writes.
  const cliRow = made.doc.settings.find((s) => s.lane === null && s.name === "cli")!;
  cliRow.value = "claude";
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("claude"));
  cliRow.value = "codex";
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex"));
  expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Model refused.");
  expect(made.saves).toHaveLength(2);

  // 5. Unrelated control (Stop at) saves independently without erasing refusal or retrying model.
  await user.selectOptions(screen.getByRole("combobox", { name: "Stop at" }), "pr");
  await waitFor(() => expect(made.saves).toContainEqual({ path: `${SAVE}/stop_at`, body: { value: "pr" } }));
  expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Model refused.");
  expect(made.saves.filter((s) => s.path === `${SAVE}/model`)).toHaveLength(1);

  // 6. Owner explicitly retries the exact refused model (now accepted) and recovers cleanly.
  modelRefuse = false;
  chooseModel(modelSelect, "gpt-6.2-sol");
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(made.saves.filter((s) => s.path === `${SAVE}/model`)).toHaveLength(2);
  expect(modelSelect).toHaveTextContent("gpt-6.2-sol");
});

it("lets a fresh CLI supersede an older pending model parent so a later effort saves under the new CLI", async () => {
  const user = userEvent.setup();
  let releaseOldModel!: () => void;
  const doc = serviceDoc({
    wfOverrides: {
      cli: { value: "codex", inherited_from: "workflow" },
      model: { value: "gpt-6.2-sol", inherited_from: "workflow" },
      effort: { value: "high", inherited_from: "workflow" },
    },
  });
  const made = stubService(doc);
  const baseFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === `${SAVE}/model` && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        if (body.value === "gpt-6.2-mini") {
          made.saves.push({ path, body });
          await new Promise<void>((resolve) => {
            releaseOldModel = resolve;
          });
          return new Response(JSON.stringify({ detail: "Old model refused." }), { status: 422 });
        }
      }
      return baseFetch(input, init);
    }),
  );

  renderCard();
  const cli = await screen.findByRole("combobox", { name: "Agent CLI" });
  const model = screen.getByRole("button", { name: /^Model:/ });
  const effort = screen.getByRole("combobox", { name: "Effort" });

  // Start a held model save that will fail, then switch CLI and pick an effort on the fresh CLI.
  chooseModel(model, "gpt-6.2-mini");
  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } }]));
  await user.selectOptions(cli, "claude");
  await user.selectOptions(effort, "max");

  act(() => releaseOldModel());
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(made.saves).toEqual([
    { path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } },
    { path: `${SAVE}/cli`, body: { value: "claude" } },
    { path: `${SAVE}/model`, body: { value: "claude-opus-5-5" } },
    { path: `${SAVE}/effort`, body: { value: "" } },
    { path: `${SAVE}/effort`, body: { value: "max" } },
  ]);
});

it("preserves parent model dependency, refusal visibility, and explicit retry across card remounts", async () => {
  const user = userEvent.setup();
  let releaseModel!: () => void;
  let refuseFirstModel = true;
  const doc = serviceDoc();
  const made = stubService(doc);
  const baseFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === `${SAVE}/cli` && init?.method === "POST") {
        const res = await baseFetch(input, init);
        const modelRow = made.doc.settings.find((each) => each.lane === null && each.name === "model");
        if (modelRow) modelRow.instead = "gpt-6.2-sol";
        return res;
      }
      if (path === `${SAVE}/model` && init?.method === "POST" && refuseFirstModel) {
        const body = JSON.parse(String(init.body)) as { value: string };
        made.saves.push({ path, body });
        await new Promise<void>((resolve) => {
          releaseModel = resolve;
        });
        refuseFirstModel = false;
        return new Response(JSON.stringify({ detail: "Model refused across remount." }), { status: 422 });
      }
      return baseFetch(input, init);
    }),
  );

  const { Wrapper } = liveWrapper();
  const first = render(<LoopSettingsCard folder={folder()} userId={USER} />, { wrapper: Wrapper });
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() =>
    expect(made.saves).toEqual([
      { path: `${SAVE}/cli`, body: { value: "codex" } },
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol" } },
    ]),
  );

  // Remount while Card A's model save is still held; Card B picks Effort.
  first.unmount();
  render(<LoopSettingsCard folder={folder()} userId={USER} />, { wrapper: Wrapper });
  const remountedEffort = await screen.findByRole("combobox", { name: "Effort" });
  const remountedModel = screen.getByRole("button", { name: /^Model:/ });
  await user.selectOptions(remountedEffort, "medium");

  act(() => releaseModel());
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Model refused across remount."));
  expect(made.saves).toEqual([
    { path: `${SAVE}/cli`, body: { value: "codex" } },
    { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol" } },
  ]);

  // Explicit retry on the remounted card succeeds cleanly.
  chooseModel(remountedModel, "gpt-6.2-mini");
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(made.saves).toContainEqual({ path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } });
});

it("preserves raw alias model with service instead without auto-repair, and uses instead for listed cross-CLI repair and shared display", async () => {
  // Case 1: Alias (not listed under any CLI) with service instead -> owner keeps raw value, no write, efforts follow instead.
  const aliasDoc = serviceDoc({
    wfOverrides: {
      cli: { value: "codex", inherited_from: "workflow" },
      model: { value: "opus", instead: "gpt-6.2-mini", inherited_from: "workflow" },
      effort: { value: "", inherited_from: "default" },
    },
  });
  const aliasMade = stubService(aliasDoc);
  const v1 = renderCard();
  const aliasModel = await screen.findByRole("button", { name: /^Model:/ });
  const aliasEffort = screen.getByRole("combobox", { name: "Effort" });
  expect(aliasModel).toHaveTextContent("opus");
  expect([...aliasEffort.querySelectorAll("option")].map((o) => o.getAttribute("value"))).toEqual(["", "low", "medium"]);
  expect(aliasMade.saves).toEqual([]);
  v1.unmount();

  // Shared reader sees effective model (instead) and makes zero writes.
  const sharedAliasDoc = serviceDoc({
    owner: false,
    wfOverrides: {
      cli: { value: "codex", inherited_from: "workflow" },
      model: { value: "opus", instead: "gpt-6.2-mini", inherited_from: "workflow" },
      effort: { value: "", inherited_from: "default" },
    },
  });
  const sharedAliasMade = stubService(sharedAliasDoc, { owner: false });
  const v2 = renderCard({ owner_id: "other-owner" });
  const modelGroup = await screen.findByRole("group", { name: "Model" });
  expect(within(modelGroup).getByText("gpt-6.2-mini")).toBeInTheDocument();
  expect(sharedAliasMade.saves).toEqual([]);
  v2.unmount();

  // Case 2: Listed cross-CLI model (claude-opus-5-5 under codex) with service instead (gpt-6.2-mini != first gpt-6.2-sol)
  // -> owner auto-repair prefers service instead; shared reader shows instead with zero writes.
  const listedDoc = serviceDoc({
    wfOverrides: {
      cli: { value: "codex", inherited_from: "workflow" },
      model: { value: "claude-opus-5-5", instead: "gpt-6.2-mini", inherited_from: "workflow" },
      effort: { value: "xhigh", inherited_from: "workflow" },
    },
  });
  const listedMade = stubService(listedDoc);
  const v3 = renderCard();
  await waitFor(() =>
    expect(listedMade.saves).toEqual([
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-mini" } },
      { path: `${SAVE}/effort`, body: { value: "" } },
    ]),
  );
  v3.unmount();

  const sharedListedDoc = serviceDoc({
    owner: false,
    wfOverrides: {
      cli: { value: "codex", inherited_from: "workflow" },
      model: { value: "claude-opus-5-5", instead: "gpt-6.2-mini", inherited_from: "workflow" },
      effort: { value: "", inherited_from: "default" },
    },
  });
  const sharedListedMade = stubService(sharedListedDoc, { owner: false });
  renderCard({ owner_id: "other-owner" });
  const sharedListedModel = await screen.findByRole("group", { name: "Model" });
  expect(within(sharedListedModel).getByText("gpt-6.2-mini")).toBeInTheDocument();
  expect(sharedListedMade.saves).toEqual([]);
});

it("handles Skills and plugins to bundle (extras folders) across workflow, lane, withheld, refusal, reset and independent target", async () => {
  // Workflow scope: multiline save, 422 refusal preserving draft, reset to empty, Target unlinked and independent.
  const wfDoc = serviceDoc({
    wfOverrides: { extras: { set: true, inherited_from: "workflow" } },
    texts: [{ lane: null, field: "extras", value: "skills/core\nplugins/review" }],
  });
  const wfMade = stubService(wfDoc);
  const v1 = renderCard({ refinement: { repository: null } });
  const wfExtras = (await screen.findByRole("textbox", { name: "Skills and plugins to bundle" })) as HTMLTextAreaElement;
  expect(wfExtras.value).toBe("skills/core\nplugins/review");
  expect(screen.getByText(/No target: runs wait/)).toBeInTheDocument();

  wfMade.refusals.extras = { status: 422, detail: "give a folder inside the linked repository" };
  vi.useFakeTimers();
  fireEvent.change(wfExtras, { target: { value: "../outside\nskills/core" } });
  await act(async () => {
    vi.advanceTimersByTime(600);
  });
  vi.useRealTimers();
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not saved: give a folder inside the linked repository"));
  expect(wfExtras.value).toBe("../outside\nskills/core");

  delete wfMade.refusals.extras;
  vi.useFakeTimers();
  fireEvent.change(wfExtras, { target: { value: "" } });
  await act(async () => {
    vi.advanceTimersByTime(600);
  });
  vi.useRealTimers();
  await waitFor(() => expect(wfMade.saves).toContainEqual({ path: `${SAVE}/extras`, body: { value: "" } }));
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  v1.unmount();

  // Lane scope: inherits workflow multiline placeholder, saves lane multiline override, and handles withheld outside path.
  const laneDoc = serviceDoc({
    lane: "mac",
    wfOverrides: { extras: { set: true, inherited_from: "workflow" } },
    laneOverrides: {
      extras: {
        set: true,
        inherited_from: "lane",
        withheld: { code: "outside_folder", summary: "Folder points outside the repository." },
      },
    },
    texts: [{ lane: null, field: "extras", value: "skills/core\nplugins/review" }],
  });
  const laneMade = stubService(laneDoc);
  const user = userEvent.setup();
  renderCard(
    { refinement: { repository: { source_id: "s1", full_name: "org/repo", folder: "sub", linked_at: "2026-12-26T00:00:00Z" } } },
    "mac",
  );
  const group = await screen.findByRole("group", { name: "Skills and plugins to bundle" });
  expect(within(group).getByText("Set")).toBeInTheDocument();
  expect(within(group).getByText("Folder points outside the repository.")).toBeInTheDocument();
  await user.click(within(group).getByRole("button", { name: "Replace" }));

  const laneExtras = within(group).getByRole("textbox", { name: "Skills and plugins to bundle" }) as HTMLTextAreaElement;
  expect(laneExtras.placeholder).toContain("Same as Rex lanes: skills/core");
  vi.useFakeTimers();
  fireEvent.change(laneExtras, { target: { value: "plugins/mac\nskills/lane" } });
  await act(async () => {
    vi.advanceTimersByTime(600);
  });
  vi.useRealTimers();
  await waitFor(() =>
    expect(laneMade.saves).toContainEqual({ path: `${SAVE}/extras`, body: { value: "plugins/mac\nskills/lane", lane: "mac" } }),
  );
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
});

it("waits for a legacy agent save before changing its Planner credential", async () => {
  const agent = rec("agent", "agent", {
    label: "Agent", value: { cli: "codex", model: "gpt-6.2-sol", effort: "high" },
    set: true, inherited_from: "workflow", choices: CLI_CHOICES,
  });
  const made = stubService({ format: 1, settings: [agent], setting_texts: [] }, {
    credentials: { clis: [offerModels()], choices: [] },
  });
  const post = Promise.withResolvers<void>();
  made.held = post.promise;
  renderCard();
  toggle();
  const planner = await screen.findByRole("combobox", { name: "Planner" });
  fireEvent.change(screen.getByRole("combobox", { name: "Effort" }), { target: { value: "medium" } });
  await waitFor(() => expect(made.saves).toHaveLength(1));
  try {
    await act(async () => { fireEvent.change(planner, { target: { value: key.credential_id } }); });
    expect(made.credSaves).toEqual([]);
  } finally {
    post.resolve();
  }
  const roles = within(screen.getByRole("group", { name: "Sign-in or key" }));
  expect(await roles.findByText("Saved.")).toBeVisible();
  expect(made.credSaves).toEqual([{
    path: `/refinement/workflows/${WF}/credentials/planner`,
    body: { lane: "", cli: "codex", credential_id: key.credential_id },
  }]);
});

it("lets an owner re-select and retry a refused legacy combined type=agent pick", async () => {
  const user = userEvent.setup();
  const wfAgent = rec("agent", "agent", {
    label: "Agent",
    value: { cli: "claude", model: "claude-opus-5-5", effort: "high" },
    set: true,
    inherited_from: "workflow",
    choices: CLI_CHOICES,
  });
  const made = stubService({ format: 1, settings: [wfAgent], setting_texts: [] });
  made.refusals.agent = { status: 422, detail: "Agent pick refused." };

  renderCard();
  await screen.findByRole("button", { name: /claude-opus-5-5/i });
  await user.click(screen.getByRole("button", { name: /claude-opus-5-5/i }));
  await user.click(screen.getByRole("option", { name: "claude-sonnet-5-5" }));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Agent pick refused."));
  expect(screen.getByRole("button", { name: /claude-opus-5-5/i })).toBeInTheDocument();

  // Because local draft cleared on refusal, picking the exact same model again fires onPick and saves.
  delete made.refusals.agent;
  await user.click(screen.getByRole("option", { name: "claude-sonnet-5-5" }));
  await waitFor(() => expect(screen.getByText("Saved.")).toBeInTheDocument());
  expect(made.saves).toEqual([
    { path: `${SAVE}/agent`, body: { value: { cli: "claude", model: "claude-sonnet-5-5", effort: "high" } } },
    { path: `${SAVE}/agent`, body: { value: { cli: "claude", model: "claude-sonnet-5-5", effort: "high" } } },
  ]);
});

it("keeps open Target picker and typed Database form intact across 503 retry and delayed GET without duplicate reads", async () => {
  const user = userEvent.setup();
  const repoSource = {
    source_id: "src-1",
    installation_id: 1,
    github_repo_id: 101,
    full_name: "acme/toolkit",
    default_branch: "main",
    manifest_path: "se.toml",
    created_at: "2026-12-25T10:00:00Z",
    snapshot: null,
    snapshot_stale_at: null,
    benchmarks: [],
  };
  const fetchSourcesSpy = vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([repoSource]);
  const fetchTreeSpy = vi.spyOn(repoSourcesApi, "fetchRepoTree").mockResolvedValue({
    commit: "abc123",
    truncated: false,
    paths: ["skills/a.md"],
    sizes: { "skills/a.md": 12 },
  });

  // Case A: 503 -> Retry -> loaded with target and linear.
  let dbReads = 0;
  const made = stubService(serviceDoc());
  made.down = true;
  const baseFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/settings/tailnets")) return new Response(JSON.stringify([]));
      if (url.includes("/database") && (!init?.method || init.method === "GET")) dbReads += 1;
      return baseFetch(input, init);
    }),
  );

  const viewA = renderCard();
  toggle();
  expect(await screen.findByText(/Refinement is unavailable/)).toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Link a repository" }));
  const repoSelect = await screen.findByLabelText("Connected repository");
  await user.selectOptions(repoSelect, "src-1");
  expect(repoSelect).toHaveValue("src-1");

  await user.click(await screen.findByRole("button", { name: "Connect a database" }));
  await user.click(screen.getByRole("button", { name: "Enter fields separately" }));
  fireEvent.change(screen.getByLabelText("Server name"), { target: { value: "db.example.com" } });
  fireEvent.change(screen.getByLabelText("Database name"), { target: { value: "boards" } });
  fireEvent.change(screen.getByLabelText("Login"), { target: { value: "board_reader" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "synthetic-pass" } });

  const reads = vi.mocked(globalThis.fetch).mock.calls.length;
  toggle();
  expect(repoSelect).not.toBeVisible();
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  toggle();
  expect(repoSelect).toBeVisible();
  expect(screen.getByLabelText("Password")).toHaveValue("synthetic-pass");
  expect(globalThis.fetch).toHaveBeenCalledTimes(reads);
  made.down = false;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByRole("combobox", { name: "Agent CLI" });

  expect(screen.getByLabelText("Connected repository")).toHaveValue("src-1");
  expect(screen.getByLabelText("Server name")).toHaveValue("db.example.com");
  expect(screen.getByLabelText("Database name")).toHaveValue("boards");
  expect(screen.getByLabelText("Login")).toHaveValue("board_reader");
  expect(screen.getByLabelText("Password")).toHaveValue("synthetic-pass");
  expect(dbReads).toBe(1);
  expect(fetchSourcesSpy).toHaveBeenCalledTimes(1);
  expect(fetchTreeSpy).toHaveBeenCalledTimes(1);
  viewA.unmount();

  // Case B: Delayed initial settings GET resolves after opening picker and typing into Database form.
  let releaseGet!: () => void;
  const delayedDoc = serviceDoc();
  const delayedMade = stubService(delayedDoc);
  const delayedBaseFetch = globalThis.fetch;
  let firstGetHeld = true;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/settings/tailnets")) return new Response(JSON.stringify([]));
      if (url.includes(SAVE) && (!init?.method || init.method === "GET") && firstGetHeld) {
        firstGetHeld = false;
        await new Promise<void>((resolve) => {
          releaseGet = resolve;
        });
      }
      return delayedBaseFetch(input, init);
    }),
  );

  renderCard();
  expect(await screen.findByText("Loading settings…")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Link a repository" }));
  await screen.findByLabelText("Connected repository");
  await user.click(await screen.findByRole("button", { name: "Connect a database" }));
  await user.click(screen.getByRole("button", { name: "Enter fields separately" }));
  fireEvent.change(screen.getByLabelText("Server name"), { target: { value: "delayed.example.com" } });

  act(() => releaseGet());
  await screen.findByRole("combobox", { name: "Agent CLI" });
  expect(screen.getByLabelText("Connected repository")).toBeInTheDocument();
  expect(screen.getByLabelText("Server name")).toHaveValue("delayed.example.com");
  expect(delayedMade.saves).toEqual([]);
});

it("resets local drafts, status and pending timers on viewer switch without replaying edits as the next viewer", async () => {
  const user = userEvent.setup();
  const OTHER_USER = "user-next-viewer";
  const made = stubService(serviceDoc());
  made.refusals.stop_at = { status: 422, detail: "Stop refused." };

  const { Wrapper } = liveWrapper();
  const view = render(<LoopSettingsCard folder={folder()} userId={USER} />, { wrapper: Wrapper });
  const stopAt = await screen.findByRole("combobox", { name: "Stop at" });
  const linear = screen.getByRole("textbox", { name: "Linear" });

  await user.selectOptions(stopAt, "pr");
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Stop refused."));

  vi.useFakeTimers();
  fireEvent.change(linear, { target: { value: "owner-secret-draft" } });
  expect(linear).toHaveValue("owner-secret-draft");

  // Switch viewer inside the same wrapper before the 600 ms debounce fires.
  view.rerender(<LoopSettingsCard folder={folder({ owner_id: OTHER_USER })} userId={OTHER_USER} />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1000);
  });
  vi.useRealTimers();

  const nextLinear = await screen.findByRole("textbox", { name: "Linear" });
  expect(nextLinear).toHaveValue("");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(made.saves.filter((s) => s.path === `${SAVE}/linear`)).toEqual([]);
});

it("aborts unsent model/effort continuations on viewer switch while keeping same-viewer lane-switch continuations intact", async () => {
  const user = userEvent.setup();
  const OTHER_USER = "user-next-viewer";

  // Case A: Viewer switches in the same wrapper while CLI write is held -> model/effort continuations must not fire.
  let releaseCli!: () => void;
  const docA = serviceDoc();
  const madeA = stubService(docA);
  const baseFetchA = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === `${SAVE}/cli` && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        madeA.saves.push({ path, body });
        await new Promise<void>((resolve) => {
          releaseCli = resolve;
        });
        return new Response(JSON.stringify(madeA.doc));
      }
      return baseFetchA(input, init);
    }),
  );

  const { Wrapper: WrapperA } = liveWrapper();
  // The interrupted save survives unmount until this owner recovers it.
  const interruptedOwner = "interrupted-owner";
  const viewA = render(<LoopSettingsCard folder={folder({ owner_id: interruptedOwner })} userId={interruptedOwner} />, { wrapper: WrapperA });
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(madeA.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]));

  viewA.rerender(<LoopSettingsCard folder={folder({ owner_id: OTHER_USER })} userId={OTHER_USER} />);
  await screen.findByRole("combobox", { name: "Agent CLI" });

  act(() => releaseCli());
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(madeA.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]);
  viewA.unmount();

  // Case B: Same viewer switches from lane-a to lane-b while lane-a's CLI write is held -> continuations still finish.
  let releaseLaneCli!: () => void;
  const docB = serviceDoc({ lane: "lane-a" });
  const madeB = stubService(docB);
  const baseFetchB = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === `${SAVE}/cli` && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string; lane?: string };
        madeB.saves.push({ path, body });
        await new Promise<void>((resolve) => {
          releaseLaneCli = resolve;
        });
        return new Response(JSON.stringify(madeB.doc));
      }
      return baseFetchB(input, init);
    }),
  );

  const { Wrapper: WrapperB } = liveWrapper();
  const viewB = render(<LoopSettingsCard folder={folder()} userId={USER} lane="lane-a" />, { wrapper: WrapperB });
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() =>
    expect(madeB.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex", lane: "lane-a" } }]),
  );

  viewB.rerender(<LoopSettingsCard folder={folder()} userId={USER} lane="lane-b" />);
  act(() => releaseLaneCli());
  await waitFor(() =>
    expect(madeB.saves).toEqual([
      { path: `${SAVE}/cli`, body: { value: "codex", lane: "lane-a" } },
      { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol", lane: "lane-a" } },
      { path: `${SAVE}/effort`, body: { value: "", lane: "lane-a" } },
    ]),
  );
});

it("stops writes on real ViewerQueryClient account transition and rereads + surfaces partial batch on owner return", async () => {
  const WF_REAL = "f0000000-0000-4000-8000-000000000091";
  const SAVE_REAL = `/refinement/workflows/${WF_REAL}/settings`;
  const ownerId = { userId: USER, displayName: "Owner", role: "contributor" as const, canReview: false };
  const otherId = { userId: "user-other-account", displayName: "Other", role: "contributor" as const, canReview: false };

  let releaseCli!: () => void;
  let activeAccount = USER;
  let serverCli = "claude";
  let serverModel = "claude-opus-5-5";
  const reads: { account: string; path: string }[] = [];
  const saves: { account: string; path: string; body: unknown }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) {
        return new Response(JSON.stringify({ is_set: false, connections: [] }));
      }
      if (path.includes("/credentials")) {
        return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      }
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        saves.push({ account: activeAccount, path, body });
        if (path === `${SAVE_REAL}/cli`) {
          await new Promise<void>((resolve) => {
            releaseCli = resolve;
          });
          serverCli = body.value;
        } else if (path === `${SAVE_REAL}/model`) {
          serverModel = body.value;
        }
        return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }));
      }
      reads.push({ account: activeAccount, path });
      const doc = serviceDoc({
        wfOverrides: {
          cli: { workflow: WF_REAL, value: serverCli, set: serverCli !== "claude", inherited_from: serverCli === "claude" ? "default" : "workflow" },
          model: { workflow: WF_REAL, value: serverModel, set: serverModel !== "claude-opus-5-5", inherited_from: serverModel === "claude-opus-5-5" ? "default" : "workflow" },
        },
      });
      return new Response(JSON.stringify(doc));
    }),
  );

  const wfFolder = (owner: string) => folder({ folder_id: WF_REAL, owner_id: owner });
  const tree = (identity: typeof ownerId) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={wfFolder(identity.userId)} userId={identity.userId} />
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const view = render(tree(ownerId));
  await screen.findByRole("combobox", { name: "Agent CLI" });

  // Pending debounced draft + in-flight CLI batch when switching to another account via ViewerQueryClient.
  vi.useFakeTimers();
  fireEvent.change(screen.getByRole("textbox", { name: "Linear" }), { target: { value: "STA-secret" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Agent CLI" }), { target: { value: "codex" } });
  await act(async () => {
    await Promise.resolve();
  });
  expect(saves).toEqual([{ account: USER, path: `${SAVE_REAL}/cli`, body: { value: "codex" } }]);

  activeAccount = otherId.userId;
  view.rerender(tree(otherId));
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1000);
  });
  vi.useRealTimers();

  // Other account sees clean state, no alert, and owner's debounced Linear draft was never sent.
  expect(await screen.findByRole("textbox", { name: "Linear" })).toHaveValue("");
  expect(screen.queryByRole("alert")).toBeNull();

  // In-flight CLI write now commits on server; dependent model/effort writes must NOT fire under other account.
  act(() => releaseCli());
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(saves).toEqual([{ account: USER, path: `${SAVE_REAL}/cli`, body: { value: "codex" } }]);
  expect(screen.queryByRole("alert")).toBeNull();

  // Owner returns under ViewerQueryClient -> fresh GET rereads partial server state and surfaces interruption.
  activeAccount = ownerId.userId;
  view.rerender(tree(ownerId));
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex"));
  expect(screen.getByRole("button", { name: /^Model:/ })).toHaveTextContent("claude-opus-5-5");
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Not saved: Account changed during a save; review the current settings and choose again.",
  );
  // Auto-repair stayed suppressed so the owner sees and explicitly recovers the partial configuration.
  expect(saves).toEqual([{ account: USER, path: `${SAVE_REAL}/cli`, body: { value: "codex" } }]);
  expect(reads.filter((r) => r.account === USER && r.path === SAVE_REAL)).toHaveLength(2);

  // Owner recovers by selecting a compatible model -> notice clears and Saved shows.
  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "gpt-6.2-sol");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(saves).toEqual([
    { account: USER, path: `${SAVE_REAL}/cli`, body: { value: "codex" } },
    { account: USER, path: `${SAVE_REAL}/model`, body: { value: "gpt-6.2-sol" } },
  ]);
});

it("marks shared-client settings stale without fetching under the new viewer and rereads partial save on owner return", async () => {
  const user = userEvent.setup();
  const WF_SHARED = "f0000000-0000-4000-8000-000000000092";
  const SAVE_SHARED = `/refinement/workflows/${WF_SHARED}/settings`;
  const OTHER_USER = "user-shared-client-other";

  let releaseCli!: () => void;
  let serverCli = "claude";
  let serverModel = "claude-opus-5-5";
  const reads: string[] = [];
  const saves: { path: string; body: unknown }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) {
        return new Response(JSON.stringify({ is_set: false, connections: [] }));
      }
      if (path.includes("/credentials")) {
        return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      }
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        saves.push({ path, body });
        if (path === `${SAVE_SHARED}/cli`) {
          await new Promise<void>((resolve) => {
            releaseCli = resolve;
          });
          serverCli = body.value;
        } else if (path === `${SAVE_SHARED}/model`) {
          serverModel = body.value;
        }
        return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }));
      }
      reads.push(path);
      return new Response(
        JSON.stringify(
          serviceDoc({
            wfOverrides: {
              cli: { workflow: WF_SHARED, value: serverCli, set: serverCli !== "claude", inherited_from: serverCli === "claude" ? "default" : "workflow" },
              model: { workflow: WF_SHARED, value: serverModel, set: serverModel !== "claude-opus-5-5", inherited_from: serverModel === "claude-opus-5-5" ? "default" : "workflow" },
            },
          }),
        ),
      );
    }),
  );

  const sharedClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 60_000 } } });
  const { Wrapper } = liveWrapper(sharedClient);
  const view = render(<LoopSettingsCard folder={folder({ folder_id: WF_SHARED })} userId={USER} />, { wrapper: Wrapper });
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(saves).toEqual([{ path: `${SAVE_SHARED}/cli`, body: { value: "codex" } }]));

  view.rerender(<LoopSettingsCard folder={folder({ folder_id: WF_SHARED, owner_id: OTHER_USER })} userId={OTHER_USER} />);
  await screen.findByRole("combobox", { name: "Agent CLI" });
  const readsWhileOther = reads.length;

  act(() => releaseCli());
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
  // No write and no background reread while the other viewer is active.
  expect(saves).toEqual([{ path: `${SAVE_SHARED}/cli`, body: { value: "codex" } }]);
  expect(reads.length).toBe(readsWhileOther);
  expect(screen.queryByRole("alert")).toBeNull();

  // Owner returns on the same QueryClient -> stale invalidation triggers fresh GET of partial state + alert.
  view.rerender(<LoopSettingsCard folder={folder({ folder_id: WF_SHARED })} userId={USER} />);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex"));
  expect(screen.getByRole("button", { name: /^Model:/ })).toHaveTextContent("claude-opus-5-5");
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Not saved: Account changed during a save; review the current settings and choose again.",
  );

  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "gpt-6.2-sol");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
});

it("rereads and surfaces a late partial CLI commit when A returns under keyed ViewerQueryClient before the original POST resolves", async () => {
  const user = userEvent.setup();
  const WF_LATE = "f0000000-0000-4000-8000-000000000093";
  const SAVE_LATE = `/refinement/workflows/${WF_LATE}/settings`;
  const ownerId = { userId: USER, displayName: "Owner", role: "contributor" as const, canReview: false };
  const otherId = { userId: "user-other-late", displayName: "Other", role: "contributor" as const, canReview: false };

  let releaseCli!: () => void;
  let serverCli = "claude";
  let serverModel = "claude-opus-5-5";
  const saves: { path: string; body: unknown }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) {
        return new Response(JSON.stringify({ is_set: false, connections: [] }));
      }
      if (path.includes("/credentials")) {
        return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      }
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        saves.push({ path, body });
        if (path === `${SAVE_LATE}/cli`) {
          await new Promise<void>((resolve) => {
            releaseCli = resolve;
          });
          serverCli = body.value;
        } else if (path === `${SAVE_LATE}/model`) {
          serverModel = body.value;
        }
        return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }));
      }
      return new Response(
        JSON.stringify(
          serviceDoc({
            wfOverrides: {
              cli: { workflow: WF_LATE, value: serverCli, set: serverCli !== "claude", inherited_from: serverCli === "claude" ? "default" : "workflow" },
              model: { workflow: WF_LATE, value: serverModel, set: serverModel !== "claude-opus-5-5", inherited_from: serverModel === "claude-opus-5-5" ? "default" : "workflow" },
            },
          }),
        ),
      );
    }),
  );

  const wfFolder = (owner: string) => folder({ folder_id: WF_LATE, owner_id: owner });
  const tree = (identity: typeof ownerId) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={wfFolder(identity.userId)} userId={identity.userId} />
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const view = render(tree(ownerId));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(saves).toEqual([{ path: `${SAVE_LATE}/cli`, body: { value: "codex" } }]));

  // Switch A -> B -> A while the original CLI POST is STILL held in flight.
  view.rerender(tree(otherId));
  await screen.findByRole("combobox", { name: "Agent CLI" });
  view.rerender(tree(ownerId));
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("claude"));

  // Now the original CLI POST commits on the server -> fresh A mount must reread partial state and show alert,
  // with zero model/effort continuation and zero automatic repair.
  act(() => releaseCli());
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex"));
  expect(screen.getByRole("button", { name: /^Model:/ })).toHaveTextContent("claude-opus-5-5");
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Not saved: Account changed during a save; review the current settings and choose again.",
  );
  expect(saves).toEqual([{ path: `${SAVE_LATE}/cli`, body: { value: "codex" } }]);

  // Owner explicitly recovers -> alert clears and Saved appears.
  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "gpt-6.2-sol");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(saves).toEqual([
    { path: `${SAVE_LATE}/cli`, body: { value: "codex" } },
    { path: `${SAVE_LATE}/model`, body: { value: "gpt-6.2-sol" } },
  ]);
});

it("keeps linked-workflow interruption alert visible on return and prevents auto-repair when server commits before POST response", async () => {
  const user = userEvent.setup();
  const WF_LINKED = "f0000000-0000-4000-8000-000000000094";
  const SAVE_LINKED = `/refinement/workflows/${WF_LINKED}/settings`;
  const ownerId = { userId: USER, displayName: "Owner", role: "contributor" as const, canReview: false };
  const otherId = { userId: "user-other-linked", displayName: "Other", role: "contributor" as const, canReview: false };
  const linkedRepo = { source_id: "s1", full_name: "org/repo", folder: "", linked_at: "2026-12-25T10:00:00Z" };

  let releaseCli!: () => void;
  let serverCli = "claude";
  let serverModel = "claude-opus-5-5";
  const saves: { path: string; body: unknown }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
      if (path.includes("/credentials")) return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        saves.push({ path, body });
        if (path === `${SAVE_LINKED}/cli`) {
          await new Promise<void>((resolve) => {
            releaseCli = resolve;
          });
          serverCli = body.value;
        } else if (path === `${SAVE_LINKED}/model`) {
          serverModel = body.value;
        }
        return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }));
      }
      return new Response(
        JSON.stringify(
          serviceDoc({
            wfOverrides: {
              cli: { workflow: WF_LINKED, value: serverCli, set: serverCli !== "claude", inherited_from: serverCli === "claude" ? "default" : "workflow" },
              model: { workflow: WF_LINKED, value: serverModel, set: serverModel !== "claude-opus-5-5", inherited_from: serverModel === "claude-opus-5-5" ? "default" : "workflow" },
            },
          }),
        ),
      );
    }),
  );

  const wfFolder = (owner: string) => folder({ folder_id: WF_LINKED, owner_id: owner, refinement: { repository: linkedRepo } });
  const tree = (identity: typeof ownerId) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={wfFolder(identity.userId)} userId={identity.userId} />
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  // Case 1: Linked workflow -> owner starts CLI save, switches A -> B -> CLI commits -> returns to A.
  const view = render(tree(ownerId));
  toggle();
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(saves).toEqual([{ path: `${SAVE_LINKED}/cli`, body: { value: "codex" } }]));

  view.rerender(tree(otherId));
  await screen.findByText("Loop settings");
  act(() => releaseCli());
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
  expect(saves).toEqual([{ path: `${SAVE_LINKED}/cli`, body: { value: "codex" } }]);
  expect(screen.queryByRole("alert")).toBeNull();

  // Owner returns to a closed card with the interruption alert visible.
  view.rerender(tree(ownerId));
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex"));
  expect(screen.getByRole("button", { name: /^Model:/ })).toHaveTextContent("claude-opus-5-5");
  expect(screen.getByRole("alert")).toBeVisible();
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Not saved: Account changed during a save; review the current settings and choose again.",
  );

  expect(screen.getByRole("button", { name: /^Model:/ })).not.toBeVisible();
  await user.click(screen.getByText("Loop settings"));
  expect(screen.getByRole("button", { name: /^Model:/ })).toBeVisible();
  await user.click(screen.getByText("Loop settings"));
  expect(screen.getByRole("button", { name: /^Model:/ })).not.toBeVisible();
  expect(screen.getByRole("alert")).toBeVisible();
  await user.click(screen.getByText("Loop settings"));
  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "gpt-6.2-sol");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
  view.unmount();

  // Case 2: Server commits CLI before POST response arrives, while A returns under keyed ViewerQueryClient -> no rogue auto-repair.
  serverCli = "claude";
  serverModel = "claude-opus-5-5";
  saves.length = 0;
  const view2 = render(tree(ownerId));
  toggle();
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(saves).toEqual([{ path: `${SAVE_LINKED}/cli`, body: { value: "codex" } }]));

  view2.rerender(tree(otherId));
  await screen.findByText("Loop settings");
  serverCli = "codex";
  view2.rerender(tree(ownerId));
  toggle();
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex"));
  await act(async () => {
    await Promise.resolve();
  });
  expect(saves.map((s) => s.path)).toEqual([`${SAVE_LINKED}/cli`]);

  await user.click(screen.getByText("Loop settings"));
  expect(screen.getByRole("button", { name: /^Model:/ })).not.toBeVisible();
  act(() => releaseCli());
  await waitFor(() => expect(screen.getByRole("alert")).toBeVisible());
  expect(screen.getByRole("button", { name: /^Model:/ })).toHaveTextContent("claude-opus-5-5");
  expect(saves.map((s) => s.path)).toEqual([`${SAVE_LINKED}/cli`]);

  expect(screen.getByRole("button", { name: /^Model:/ })).toBeVisible();
  await user.click(screen.getByText("Loop settings"));
  expect(screen.getByRole("button", { name: /^Model:/ })).not.toBeVisible();
  expect(screen.getByRole("alert")).toBeVisible();
  await user.click(screen.getByText("Loop settings"));
  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "gpt-6.2-sol");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
});

it("cancels an in-flight pre-commit GET when a late interrupted CLI save settles after A returns", async () => {
  const user = userEvent.setup();
  const WF_GET = "f0000000-0000-4000-8000-000000000095";
  const SAVE_GET = `/refinement/workflows/${WF_GET}/settings`;
  const ownerId = { userId: USER, displayName: "Owner", role: "contributor" as const, canReview: false };
  const otherId = { userId: "user-other-get", displayName: "Other", role: "contributor" as const, canReview: false };

  let releaseCli!: () => void;
  let releaseStaleGet!: () => void;
  let holdNextOwnerGet = false;
  let serverCli = "claude";
  const saves: { path: string; body: unknown }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
      if (path.includes("/credentials")) return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        saves.push({ path, body });
        if (path === `${SAVE_GET}/cli`) {
          await new Promise<void>((resolve) => {
            releaseCli = resolve;
          });
          serverCli = body.value;
        }
        return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }));
      }
      if (holdNextOwnerGet) {
        holdNextOwnerGet = false;
        const snapshotCli = serverCli;
        await new Promise<void>((resolve) => {
          releaseStaleGet = resolve;
        });
        return new Response(
          JSON.stringify(
            serviceDoc({
              wfOverrides: {
                cli: { workflow: WF_GET, value: snapshotCli, set: snapshotCli !== "claude", inherited_from: snapshotCli === "claude" ? "default" : "workflow" },
              },
            }),
          ),
        );
      }
      return new Response(
        JSON.stringify(
          serviceDoc({
            wfOverrides: {
              cli: { workflow: WF_GET, value: serverCli, set: serverCli !== "claude", inherited_from: serverCli === "claude" ? "default" : "workflow" },
            },
          }),
        ),
      );
    }),
  );

  const tree = (identity: typeof ownerId) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={folder({ folder_id: WF_GET, owner_id: identity.userId })} userId={identity.userId} />
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const view = render(tree(ownerId));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(saves).toEqual([{ path: `${SAVE_GET}/cli`, body: { value: "codex" } }]));

  // Switch A -> B -> A while CLI POST is still held; hold A's pre-commit GET too.
  view.rerender(tree(otherId));
  await screen.findByRole("combobox", { name: "Agent CLI" });
  holdNextOwnerGet = true;
  view.rerender(tree(ownerId));
  await screen.findByText("Loading settings…");

  // CLI commits and triggers cancelRefetch=true fresh GET; then the older pre-commit GET resolves late with "claude".
  act(() => releaseCli());
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex"));
  act(() => releaseStaleGet());
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });

  // Stale pre-commit GET must NOT overwrite committed "codex", and interruption alert stays visible.
  expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex");
  expect(screen.getByRole("alert")).toBeVisible();
  expect(saves).toEqual([{ path: `${SAVE_GET}/cli`, body: { value: "codex" } }]);
});

it("pre-fills owner workflow defaults for number and Brief while keeping inherited lane defaults in placeholders", async () => {
  stubService(serviceDoc());
  const wfView = renderCard();

  const wfBrief = await screen.findByRole("textbox", { name: "Brief" });
  expect(wfBrief).toHaveValue(DEFAULT_BRIEF);
  expect(wfBrief).toHaveAttribute("placeholder", "Cleared, the brief goes back to the default.");
  expect(screen.getByRole("textbox", { name: "Compact at" })).toHaveValue("80");
  expect(screen.getByRole("textbox", { name: "Linear" })).toHaveValue("");
  wfView.unmount();

  stubService(serviceDoc({ lane: "mac" }));
  renderCard({}, "mac");

  const laneBrief = await screen.findByRole("textbox", { name: "Brief" });
  expect(laneBrief).toHaveValue("");
  expect(laneBrief).toHaveAttribute("placeholder", DEFAULT_BRIEF);
  const laneCompact = screen.getByRole("textbox", { name: "Compact at" });
  expect(laneCompact).toHaveValue("");
  expect(laneCompact).toHaveAttribute("placeholder", "Same as Rex lanes: 80");
});

it("keeps same-owner debounced Compact at and in-flight CLI refusals visible while folded and supports explicit retry", async () => {
  const user = userEvent.setup();
  const OWNER_EXPANDED = "user-expanded-owner";

  // Case 1: Same owner types an invalid debounced Compact at edit -> refusal stays visible with rejected draft preserved -> explicit retry clears it.
  const made1 = stubService(serviceDoc());
  made1.refusals["compact_at"] = { status: 422, detail: "Compact at is a percent of the context window, 1 to 100." };
  const view1 = renderCard({ owner_id: OWNER_EXPANDED }, undefined, OWNER_EXPANDED);
  toggle();
  const compact = await screen.findByRole("textbox", { name: "Compact at" });
  expect(screen.getByRole("region", { name: "Loop settings" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Loop settings" }).querySelector("details")).toHaveAttribute("open");

  vi.useFakeTimers();
  fireEvent.change(compact, { target: { value: "999" } });
  toggle();
  expect(compact).not.toBeVisible();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(700);
  });
  vi.useRealTimers();

  await waitFor(() =>
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Not saved: Compact at is a percent of the context window, 1 to 100.",
    ),
  );
  expect(screen.getByRole("alert")).toBeVisible();
  expect(compact).not.toBeVisible();
  toggle();
  expect(screen.getByRole("alert")).toBeVisible();
  expect(screen.getByRole("textbox", { name: "Compact at" })).toHaveValue("999");
  toggle();
  expect(screen.getByRole("alert")).toBeVisible();
  toggle();

  delete made1.refusals["compact_at"];
  vi.useFakeTimers();
  fireEvent.change(screen.getByRole("textbox", { name: "Compact at" }), { target: { value: "75" } });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(700);
  });
  vi.useRealTimers();

  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(made1.saves).toEqual([
    { path: `${SAVE}/compact_at`, body: { value: "999" } },
    { path: `${SAVE}/compact_at`, body: { value: "75" } },
  ]);
  view1.unmount();

  // Case 2: Same owner triggers an in-flight CLI save -> 422 refusal stays visible -> explicit retry recovers.
  let releaseCli!: () => void;
  let refuseFirstCli = true;
  const made2 = stubService(serviceDoc());
  const baseFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path === `${SAVE}/cli` && init?.method === "POST" && refuseFirstCli) {
        const body = JSON.parse(String(init.body)) as { value: string };
        made2.saves.push({ path, body });
        await new Promise<void>((resolve) => {
          releaseCli = resolve;
        });
        refuseFirstCli = false;
        return new Response(JSON.stringify({ detail: "CLI change refused." }), { status: 422 });
      }
      return baseFetch(input, init);
    }),
  );

  renderCard({ owner_id: OWNER_EXPANDED }, undefined, OWNER_EXPANDED);
  toggle();
  const cliSelect = await screen.findByRole("combobox", { name: "Agent CLI" });
  await user.selectOptions(cliSelect, "codex");
  await waitFor(() => expect(made2.saves).toEqual([{ path: `${SAVE}/cli`, body: { value: "codex" } }]));

  toggle();
  act(() => releaseCli());
  await waitFor(() =>
    expect(screen.getByRole("alert")).toHaveTextContent("Not saved: CLI change refused."),
  );
  expect(screen.getByRole("alert")).toBeVisible();

  expect(cliSelect).not.toBeVisible();
  toggle();
  expect(screen.getByRole("alert")).toBeVisible();
  await user.selectOptions(screen.getByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(made2.saves).toEqual([
    { path: `${SAVE}/cli`, body: { value: "codex" } },
    { path: `${SAVE}/cli`, body: { value: "codex" } },
    { path: `${SAVE}/model`, body: { value: "gpt-6.2-sol" } },
    { path: `${SAVE}/effort`, body: { value: "" } },
  ]);
});

it("keeps linked workflow 503 and Retry visible while folded on first load and refresh", async () => {
  const user = userEvent.setup();
  const linkedRepo = { source_id: "src-linked", full_name: "acme/toolkit", folder: "pkg", linked_at: "2026-12-25T10:00:00Z" };
  const made = stubService(serviceDoc());
  made.down = true;
  const { container } = renderCard({ owner_id: "user-linked-503", refinement: { repository: linkedRepo } }, undefined, "user-linked-503");

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Refinement is unavailable. Try again later.");
  expect(alert).toBeVisible();
  const retry = screen.getByRole("button", { name: "Retry" });
  expect(retry).toBeVisible();
  expect(screen.getByRole("group", { name: "Target" })).not.toBeVisible();
  const details = container.querySelector("details")!;
  expect(details).toHaveProperty("open", false);
  const summary = details.querySelector("summary")!;
  expect(screen.getByRole("region", { name: "Loop settings" })).toContainElement(retry);
  expect(summary).toHaveTextContent("Target acme/toolkit / pkg");

  made.down = false;
  await user.click(retry);
  await waitFor(() => expect(summary).toHaveTextContent(/stops at/));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(details.open).toBe(false);
  expect(screen.getByRole("heading", { level: 2 })).toHaveAccessibleName(
    "Loop settings Target acme/toolkit / pkg · stops at The plan, for you to review · new lanes: Separate",
  );
  await user.click(summary);
  expect(await screen.findByRole("combobox", { name: "Agent CLI" })).toBeVisible();

  const fetch = vi.mocked(globalThis.fetch);
  const before = fetch.mock.calls.length;
  let release!: (response: Response) => void;
  made.refresh = new Promise<Response>((resolve) => { release = resolve; });
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(fetch.mock.calls.slice(before).some(([url]) => String(url).endsWith(SAVE))).toBe(true));
  await user.click(summary);
  made.refresh = null;
  release(new Response("{}", { status: 503 }));
  expect(await screen.findByRole("alert")).toBeVisible();
  expect(details.open).toBe(false);
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  await user.click(summary);
  expect(screen.getByRole("alert")).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  await user.click(summary);
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  expect(details.open).toBe(false);
  expect(fetch.mock.calls.filter(([url]) => String(url).endsWith(SAVE))).toHaveLength(4);
  expect(made.saves).toEqual([]);
});

it("serializes same-owner saves across ViewerQueryClient A->B->A replacement without cross-account writes", async () => {
  const user = userEvent.setup();
  const WF_CHAIN = "f0000000-0000-4000-8000-000000000097";
  const SAVE_CHAIN = `/refinement/workflows/${WF_CHAIN}/settings`;
  const ownerId = { userId: "user-chain-owner", displayName: "Owner", role: "contributor" as const, canReview: false };
  const otherId = { userId: "user-chain-other", displayName: "Other", role: "contributor" as const, canReview: false };

  let activeAccount = ownerId.userId;
  let releaseFirst!: () => void;
  let firstHeld = true;
  let serverStopAt = "plan";
  const saves: { account: string; path: string; body: { value: string } }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
      if (path.includes("/credentials")) return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        saves.push({ account: activeAccount, path, body });
        if (path === `${SAVE_CHAIN}/stop_at` && firstHeld) {
          firstHeld = false;
          await new Promise<void>((resolve) => {
            releaseFirst = resolve;
          });
        }
        serverStopAt = body.value;
        return new Response(JSON.stringify(serviceDoc({ wfOverrides: { stop_at: { workflow: WF_CHAIN, value: serverStopAt, set: true, inherited_from: "workflow" } } })));
      }
      return new Response(JSON.stringify(serviceDoc({ wfOverrides: { stop_at: { workflow: WF_CHAIN, value: serverStopAt, set: true, inherited_from: "workflow" } } })));
    }),
  );

  const tree = (identity: typeof ownerId) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={folder({ folder_id: WF_CHAIN, owner_id: identity.userId })} userId={identity.userId} />
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const view = render(tree(ownerId));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Stop at" }), "pr");
  await waitFor(() => expect(saves).toEqual([{ account: ownerId.userId, path: `${SAVE_CHAIN}/stop_at`, body: { value: "pr" } }]));

  // Switch A -> B -> A under ViewerQueryClient while first POST is still in flight; B makes zero writes.
  activeAccount = otherId.userId;
  view.rerender(tree(otherId));
  await screen.findByRole("combobox", { name: "Stop at" });
  expect(saves).toHaveLength(1);

  activeAccount = ownerId.userId;
  view.rerender(tree(ownerId));
  const returnedStopAt = await screen.findByRole("combobox", { name: "Stop at" });

  // Returning owner picks a newer choice before the retired client's POST settles; it must wait in chain.
  await user.selectOptions(returnedStopAt, "plan");
  await act(async () => {
    await Promise.resolve();
  });
  expect(saves).toEqual([{ account: ownerId.userId, path: `${SAVE_CHAIN}/stop_at`, body: { value: "pr" } }]);

  // Once the older POST settles, the newer choice dispatches strictly after it and wins on the server.
  act(() => releaseFirst());
  await waitFor(() =>
    expect(saves).toEqual([
      { account: ownerId.userId, path: `${SAVE_CHAIN}/stop_at`, body: { value: "pr" } },
      { account: ownerId.userId, path: `${SAVE_CHAIN}/stop_at`, body: { value: "plan" } },
    ]),
  );
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(serverStopAt).toBe("plan");
});

it("clears legacy agent dirty marker on card unmount and field unmount alone without disturbing other mounted drafts or timers", async () => {
  const user = userEvent.setup();
  const LEGACY_USER = "user-legacy-dirty";
  const legacyDoc = () =>
    serviceDoc({
      extraWorkflow: [
        rec("legacy_agent", "agent", {
          label: "Legacy agent",
          choices: CLI_CHOICES,
          value: { cli: "claude", model: "claude-opus-5-5", effort: "" },
          set: true,
          inherited_from: "workflow",
        }),
      ],
    });

  // Case A: Abandon legacy Harness draft (no model picked) -> unmount card -> remount on same QueryClient -> later save shows Saved.
  stubService(legacyDoc());
  const { Wrapper, client } = liveWrapper();
  const view1 = render(<LoopSettingsCard folder={folder({ owner_id: LEGACY_USER })} userId={LEGACY_USER} />, { wrapper: Wrapper });
  const harness1 = await screen.findByLabelText("Harness");
  await user.selectOptions(harness1, "codex");
  view1.unmount();

  render(<LoopSettingsCard folder={folder({ owner_id: LEGACY_USER })} userId={LEGACY_USER} />, { wrapper: Wrapper });
  await user.selectOptions(await screen.findByRole("combobox", { name: "Stop at" }), "pr");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  cleanup();

  // Case B: Field unmount alone (legacy row removed on live refetch while card stays mounted + another field has active debounce timer).
  const docB = legacyDoc();
  const madeB = stubService(docB);
  const { Wrapper: WrapperB } = liveWrapper(client);
  render(<LoopSettingsCard folder={folder({ owner_id: LEGACY_USER })} userId={LEGACY_USER} />, { wrapper: WrapperB });
  const harnessB = await screen.findByLabelText("Harness");
  const linearB = screen.getByRole("textbox", { name: "Linear" });

  vi.useFakeTimers();
  fireEvent.change(harnessB, { target: { value: "codex" } });
  fireEvent.change(linearB, { target: { value: "STA-keep-timer" } });

  // Remove ONLY legacy_agent from the server doc and trigger a live refresh so only that SettingRow unmounts.
  madeB.doc = serviceDoc();
  act(() => {
    emitChange([`refinement:${WF}`]);
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(700);
  });
  vi.useRealTimers();
  await waitFor(() => expect(screen.queryByLabelText("Harness")).toBeNull());

  // Linear's pending debounced save must still fire and finish with Saved. (legacy_agent dirty marker cleared without touching Linear).
  await waitFor(() =>
    expect(madeB.saves).toContainEqual({ path: `${SAVE}/linear`, body: { value: "STA-keep-timer" } }),
  );
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
});

it("surfaces interruption notice when an in-flight model POST fails after account switch following an accepted CLI step", async () => {
  const user = userEvent.setup();
  const WF_FAIL_SWITCH = "f0000000-0000-4000-8000-000000000098";
  const SAVE_FS = `/refinement/workflows/${WF_FAIL_SWITCH}/settings`;
  const ownerId = { userId: "user-fs-owner", displayName: "Owner", role: "contributor" as const, canReview: false };
  const otherId = { userId: "user-fs-other", displayName: "Other", role: "contributor" as const, canReview: false };

  let releaseModel!: () => void;
  let failModelOnce = true;
  let serverCli = "claude";
  let serverModel = "claude-opus-5-5";
  const saves: { path: string; body: { value: string } }[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
      if (path.includes("/credentials")) return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        saves.push({ path, body });
        if (path === `${SAVE_FS}/cli`) {
          serverCli = body.value;
          return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }));
        }
        if (path === `${SAVE_FS}/model` && failModelOnce) {
          failModelOnce = false;
          await new Promise<void>((resolve) => {
            releaseModel = resolve;
          });
          return new Response(JSON.stringify({ detail: "Model refused during switch." }), { status: 422 });
        }
        if (path === `${SAVE_FS}/model`) serverModel = body.value;
        return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }));
      }
      return new Response(
        JSON.stringify(
          serviceDoc({
            wfOverrides: {
              cli: { workflow: WF_FAIL_SWITCH, value: serverCli, set: serverCli !== "claude", inherited_from: serverCli === "claude" ? "default" : "workflow" },
              model: { workflow: WF_FAIL_SWITCH, value: serverModel, set: serverModel !== "claude-opus-5-5", inherited_from: serverModel === "claude-opus-5-5" ? "default" : "workflow" },
            },
          }),
        ),
      );
    }),
  );

  const tree = (identity: typeof ownerId) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={folder({ folder_id: WF_FAIL_SWITCH, owner_id: ownerId.userId })} userId={identity.userId} />
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const view = render(tree(ownerId));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() =>
    expect(saves).toEqual([
      { path: `${SAVE_FS}/cli`, body: { value: "codex" } },
      { path: `${SAVE_FS}/model`, body: { value: "gpt-6.2-sol" } },
    ]),
  );

  // Account switches while model POST is in flight; model POST then fails with 422.
  view.rerender(tree(otherId));
  await screen.findByText("Loop settings");
  act(() => releaseModel());
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(screen.queryByRole("alert")).toBeNull();

  // Returning owner must see interruption alert and zero rogue auto-repair, then recover cleanly.
  view.rerender(tree(ownerId));
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex"));
  expect(screen.getByRole("button", { name: /^Model:/ })).toHaveTextContent("claude-opus-5-5");
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Not saved: Account changed during a save; review the current settings and choose again.",
  );
  expect(saves).toHaveLength(2);

  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "gpt-6.2-sol");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
});

it("carries pending CLI refusal, retirement before first POST, partial retirement, chained model/effort and recovery across ViewerQueryClient replacements", async () => {
  const user = userEvent.setup();
  const WF_X = "f0000000-0000-4000-8000-000000000099";
  const SAVE_X = `/refinement/workflows/${WF_X}/settings`;
  const ownerBase = { userId: "user-xclient-dep", displayName: "Owner", role: "contributor" as const, canReview: false };
  const ownerPromoted = { userId: "user-xclient-dep", displayName: "Owner", role: "admin" as const, canReview: true };
  const ownerAgain = { userId: "user-xclient-dep", displayName: "Owner", role: "contributor" as const, canReview: false };

  let serverCli = "claude";
  let serverModel = "claude-opus-5-5";
  let serverEffort = "";
  let releaseCli!: () => void;
  let cliMode: "refuse" | "succeed" = "refuse";
  let holdCli = true;
  let releaseModel!: () => void;
  let holdModel = false;
  const saves: { path: string; body: { value: string } }[] = [];

  const currentDoc = () =>
    serviceDoc({
      wfOverrides: {
        cli: { workflow: WF_X, value: serverCli, set: true, inherited_from: "workflow" },
        model: { workflow: WF_X, value: serverModel, set: true, inherited_from: "workflow" },
        effort: { workflow: WF_X, value: serverEffort, set: Boolean(serverEffort), inherited_from: serverEffort ? "workflow" : "default" },
      },
    });

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
      if (path.includes("/credentials")) return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        saves.push({ path, body });
        if (path === `${SAVE_X}/cli`) {
          if (holdCli) {
            holdCli = false;
            await new Promise<void>((resolve) => {
              releaseCli = resolve;
            });
          }
          if (cliMode === "refuse") {
            return new Response(JSON.stringify({ detail: "CLI refused on old client." }), { status: 422 });
          }
          serverCli = body.value;
          return new Response(JSON.stringify(currentDoc()));
        }
        if (path === `${SAVE_X}/model`) {
          if (holdModel) {
            holdModel = false;
            await new Promise<void>((resolve) => {
              releaseModel = resolve;
            });
          }
          serverModel = body.value;
          return new Response(JSON.stringify(currentDoc()));
        }
        if (path === `${SAVE_X}/effort`) {
          serverEffort = body.value;
          return new Response(JSON.stringify(currentDoc()));
        }
      }
      return new Response(JSON.stringify(currentDoc()));
    }),
  );

  const tree = (identity: typeof ownerBase | typeof ownerPromoted) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={folder({ folder_id: WF_X, owner_id: ownerBase.userId })} userId={identity.userId} />
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  // Case 1: Old client CLI batch refuses after ViewerQueryClient role/canReview replacement;
  // chained model -> effort queued on the replacement client both skip with a non-sensitive notice (never Saving/Saved).
  const view = render(tree(ownerBase));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(saves).toEqual([{ path: `${SAVE_X}/cli`, body: { value: "codex" } }]));

  view.rerender(tree(ownerPromoted));
  chooseModel(await screen.findByRole("button", { name: /^Model:/ }), "claude-sonnet-5-5");
  await user.selectOptions(screen.getByRole("combobox", { name: "Effort" }), "high");

  act(() => releaseCli());
  await waitFor(() =>
    expect(screen.getByRole("alert")).toHaveTextContent("Not saved: CLI refused on old client."),
  );
  expect(screen.queryByRole("status")).toBeNull();
  expect(saves).toEqual([{ path: `${SAVE_X}/cli`, body: { value: "codex" } }]);

  // Independent recovery on the replacement client succeeds and clears the dependency notice.
  cliMode = "succeed";
  await user.selectOptions(screen.getByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(serverCli).toBe("codex");
  expect(serverModel).toBe("gpt-6.2-sol");

  // Case 2: Old client CLI batch retires before its first POST (queued behind a held model POST);
  // a dependent effort queued on the next client skips with the notice rather than running against stale state.
  saves.length = 0;
  holdModel = true;
  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "gpt-6.2-mini");
  await waitFor(() => expect(saves).toEqual([{ path: `${SAVE_X}/model`, body: { value: "gpt-6.2-mini" } }]));
  // Queue a CLI batch behind the held model POST; it has not made its first POST when client retires.
  await user.selectOptions(screen.getByRole("combobox", { name: "Agent CLI" }), "claude");

  view.rerender(tree(ownerAgain));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Effort" }), "medium");

  act(() => releaseModel());
  await waitFor(() =>
    expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Earlier agent change did not save; choose again."),
  );
  expect(screen.queryByRole("status")).toBeNull();
  // Neither the retired CLI batch nor the dependent effort batch posted.
  expect(saves).toEqual([{ path: `${SAVE_X}/model`, body: { value: "gpt-6.2-mini" } }]);

  // Case 3: Partial CLI retirement (CLI POST succeeds before model/effort run); chained model -> effort on the
  // replacement client both skip with interruption banner, zero stale POSTs/repair, and independent recovery works.
  saves.length = 0;
  holdCli = true;
  await user.selectOptions(screen.getByRole("combobox", { name: "Agent CLI" }), "claude");
  await waitFor(() => expect(saves).toEqual([{ path: `${SAVE_X}/cli`, body: { value: "claude" } }]));

  view.rerender(tree(ownerPromoted));
  chooseModel(await screen.findByRole("button", { name: /^Model:/ }), "gpt-6.2-sol");
  await user.selectOptions(screen.getByRole("combobox", { name: "Effort" }), "high");

  act(() => releaseCli());
  await waitFor(() =>
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Not saved: Account changed during a save; review the current settings and choose again.",
    ),
  );
  expect(screen.queryByRole("status")).toBeNull();
  expect(saves).toEqual([{ path: `${SAVE_X}/cli`, body: { value: "claude" } }]);

  // Independent model recovery clears the interruption notice cleanly (and enables subsequent same-client edits).
  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "claude-opus-5-5");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(serverCli).toBe("claude");
  expect(serverModel).toBe("claude-opus-5-5");

  // Case 4: Partial model+effort retirement (model POST succeeds on retiring client before incompatible-effort clear runs);
  // dependent effort queued on the replacement client skips, interruption banner surfaces, and independent recovery succeeds.
  saves.length = 0;
  // First set an effort ("max") that claude-sonnet-5-5 does not support (only ["low", "high"]), so switching to
  // claude-sonnet-5-5 queues a 2-step batch [["model", "claude-sonnet-5-5"], ["effort", ""]].
  await user.selectOptions(screen.getByRole("combobox", { name: "Effort" }), "max");
  await waitFor(() => expect(serverEffort).toBe("max"));
  saves.length = 0;
  holdModel = true;
  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "claude-sonnet-5-5");
  await waitFor(() => expect(saves).toEqual([{ path: `${SAVE_X}/model`, body: { value: "claude-sonnet-5-5" } }]));

  view.rerender(tree(ownerAgain));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Effort" }), "low");

  act(() => releaseModel());
  await waitFor(() =>
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Not saved: Account changed during a save; review the current settings and choose again.",
    ),
  );
  expect(screen.queryByRole("status")).toBeNull();
  expect(saves).toEqual([{ path: `${SAVE_X}/model`, body: { value: "claude-sonnet-5-5" } }]);

  // Independent effort recovery clears the interruption notice cleanly.
  await user.selectOptions(screen.getByRole("combobox", { name: "Effort" }), "high");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(serverEffort).toBe("high");
});

it("keeps Sign-in or key credentials enabled for resolved lane CLI during pending clear, all-default Plugins, and disables for shared readers and unknown lane CLIs", async () => {
  const user = userEvent.setup();
  let releaseCli!: () => void;
  let holdCli = true;
  const creds = {
    clis: [
      { cli: "codex", credentials: [{ credential_id: "c1", label: "Codex key", kind: "api_key" }], default_id: "c1", default_problem: null },
      { cli: "antigravity-cli", credentials: [{ credential_id: "c2", label: "Agy login", kind: "sign_in" }], default_id: "c2", default_problem: null },
    ],
    choices: [],
    picks: [],
  };

  // Case A: Owner on a lane overriding CLI clears back to workflow ("") -> local.cli === "" while POST is in flight;
  // Sign-in or key stays visible and switches to the workflow's resolved CLI ("codex").
  const laneDoc = serviceDoc({
    lane: "mac",
    wfOverrides: {
      cli: { value: "codex", set: true, inherited_from: "workflow" },
      model: { value: "gpt-6.2-sol", set: true, inherited_from: "workflow" },
    },
    laneOverrides: {
      cli: { value: "agy", set: true, inherited_from: "lane" },
      model: { value: "gemini-4-neon", set: true, inherited_from: "lane" },
    },
  });
  let credReads = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
      if (path.includes("/credentials")) {
        credReads += 1;
        return new Response(JSON.stringify(creds));
      }
      if (init?.method === "POST") {
        if (path.endsWith("/settings/cli") && holdCli) {
          holdCli = false;
          await new Promise<void>((resolve) => {
            releaseCli = resolve;
          });
        }
        return new Response(JSON.stringify(laneDoc));
      }
      return new Response(JSON.stringify(laneDoc));
    }),
  );

  const { Wrapper } = liveWrapper();
  render(<LoopSettingsCard folder={folder()} userId={USER} lane="mac" />, { wrapper: Wrapper });
  toggle("Loop settings for mac");
  expect(await screen.findByRole("group", { name: "Sign-in or key" })).toBeVisible();
  expect(credReads).toBeGreaterThan(0);

  await user.selectOptions(screen.getByRole("combobox", { name: "Agent CLI" }), "");
  const credGroup = screen.getByRole("group", { name: "Sign-in or key" });
  expect(credGroup).toBeVisible();
  expect(within(credGroup).getAllByRole("option", { name: /Codex key/ })).toHaveLength(4);
  act(() => releaseCli());
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  cleanup();

  // Case B: Shared viewer never queries credentials or renders Sign-in or key.
  const sharedMade = stubService(laneDoc, { owner: false, credentials: creds });
  renderCard({ owner_id: "someone-else" }, "mac", USER);
  toggle("Loop settings for mac");
  expect(await screen.findByText("Antigravity (agy)")).toBeVisible();
  expect(screen.queryByRole("group", { name: "Sign-in or key" })).toBeNull();
  expect(sharedMade.credReads).toBe(0);
  cleanup();

  // Case C: Lane overriding with an unsupported/unknown CLI disables credentials even when workflow CLI is supported.
  const unknownLaneDoc = serviceDoc({
    lane: "mac",
    wfOverrides: { cli: { value: "codex", set: true, inherited_from: "workflow" } },
    laneOverrides: { cli: { value: "custom-cli", set: true, inherited_from: "lane" } },
  });
  const unknownMade = stubService(unknownLaneDoc, { credentials: creds });
  renderCard({}, "mac", USER);
  expect(await screen.findByRole("combobox", { name: "Agent CLI" })).toHaveValue("custom-cli");
  expect(screen.queryByRole("group", { name: "Sign-in or key" })).toBeNull();
  expect(unknownMade.credReads).toBe(0);
  cleanup();

  // Case D: All-default lane keeps credentials enabled so the Plugins pick loads.
  const defaultDoc = serviceDoc({ lane: "mac" });
  const defaultMade = stubService(defaultDoc, {
    credentials: {
      ...creds,
      picks: [{ plugin: "workflow-refinement", role: "builder", agent: { cli: "codex", model: "gpt-6.2-sol", effort: "high" }, credential: { credential_id: "c1", label: "Codex key", kind: "api_key" }, problem: null }],
    },
  });
  renderCard({}, "mac", USER);
  toggle("Loop settings for mac");
  expect(await screen.findByRole("group", { name: "Sign-in or key" })).toBeVisible();
  expect(defaultMade.credReads).toBeGreaterThan(0);
});

it("resets own withheld typed settings, cancels pending typed saves, surfaces refusal, and hides reset on inherited or shared views", async () => {
  const OWNER_W = "owner-withheld";
  const withheld = { code: "outside_folder", summary: "It holds a line that does not read as a folder inside the repository." };

  // Workflow own withheld extras: refusal surfaces alert, retry clears via Use the default.
  const wfDoc = serviceDoc({ wfOverrides: { extras: { set: true, inherited_from: "workflow", withheld } } });
  const wfMade = stubService(wfDoc);
  wfMade.refusals.extras = { status: 422, detail: "Refinement service refused clear." };
  const user = userEvent.setup();
  renderCard({ owner_id: OWNER_W }, undefined, OWNER_W);
  toggle();
  const wfGroup = await screen.findByRole("group", { name: "Skills and plugins to bundle" });
  expect(within(wfGroup).getByRole("button", { name: "Replace" })).toBeVisible();
  const wfReset = within(wfGroup).getByRole("button", { name: "Use the default" });
  await user.click(wfReset);
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Refinement service refused clear."));
  expect(wfMade.saves).toEqual([{ path: `${SAVE}/extras`, body: { value: "" } }]);

  delete wfMade.refusals.extras;
  await user.click(within(wfGroup).getByRole("button", { name: "Use the default" }));
  await waitFor(() => expect(wfMade.saves).toHaveLength(2));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  cleanup();

  // Lane own withheld extras: Replace -> type pending draft -> Use the workflow's cancels pending timer and posts "".
  const laneDoc = serviceDoc({
    lane: "mac",
    wfOverrides: { extras: { set: true, inherited_from: "workflow" } },
    laneOverrides: { extras: { set: true, inherited_from: "lane", withheld } },
    texts: [{ lane: null, field: "extras", value: "skills/core" }],
  });
  const laneMade = stubService(laneDoc);
  laneMade.refusals.extras = { status: 422, detail: "Could not clear lane override." };
  renderCard({ owner_id: OWNER_W }, "mac", OWNER_W);
  toggle("Loop settings for mac");
  const laneGroup = await screen.findByRole("group", { name: "Skills and plugins to bundle" });
  await user.click(within(laneGroup).getByRole("button", { name: "Replace" }));
  const box = within(laneGroup).getByRole("textbox", { name: "Skills and plugins to bundle" });
  vi.useFakeTimers();
  fireEvent.change(box, { target: { value: "skills/pending" } });
  fireEvent.click(within(laneGroup).getByRole("button", { name: "Use the workflow's" }));
  await act(async () => {
    vi.advanceTimersByTime(700);
  });
  vi.useRealTimers();
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Could not clear lane override."));
  expect(laneMade.saves).toEqual([{ path: `${SAVE}/extras`, body: { value: "", lane: "mac" } }]);

  delete laneMade.refusals.extras;
  await user.click(within(laneGroup).getByRole("button", { name: "Use the workflow's" }));
  await waitFor(() => expect(laneMade.saves).toHaveLength(2));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  cleanup();

  // Lane inheriting workflow's withheld extras: Replace stays, Use the workflow's is absent.
  const inheritedDoc = serviceDoc({
    lane: "mac",
    wfOverrides: { extras: { set: true, inherited_from: "workflow", withheld } },
    laneOverrides: { extras: { set: true, inherited_from: "workflow", withheld } },
  });
  stubService(inheritedDoc);
  renderCard({ owner_id: OWNER_W }, "mac", OWNER_W);
  toggle("Loop settings for mac");
  const inheritedGroup = await screen.findByRole("group", { name: "Skills and plugins to bundle" });
  expect(within(inheritedGroup).getByRole("button", { name: "Replace" })).toBeVisible();
  expect(within(inheritedGroup).queryByRole("button", { name: "Use the workflow's" })).toBeNull();
  cleanup();

  // Shared viewer sees Set with no Replace or reset controls.
  stubService(wfDoc, { owner: false });
  renderCard({ owner_id: "someone-else" }, undefined, OWNER_W);
  toggle();
  const sharedGroup = await screen.findByRole("group", { name: "Skills and plugins to bundle" });
  expect(within(sharedGroup).getByText("Set")).toBeVisible();
  expect(within(sharedGroup).queryByRole("button")).toBeNull();
});

it("keeps refused automatic repair suppressed across ViewerQueryClient replacement and role change during refusal until explicit correction", async () => {
  const WF_R = "f0000000-0000-4000-8000-000000000095";
  const SAVE_R = `/refinement/workflows/${WF_R}/settings`;
  const ownerBase = { userId: "user-repair-xclient", displayName: "Owner", role: "contributor" as const, canReview: false };
  const ownerPromoted = { userId: "user-repair-xclient", displayName: "Owner", role: "admin" as const, canReview: true };
  const ownerAgain = { userId: "user-repair-xclient", displayName: "Owner", role: "contributor" as const, canReview: false };

  let serverCli = "codex";
  let serverModel = "claude-opus-5-5";
  let refuseModel = true;
  let holdModel = false;
  let releaseModel!: () => void;
  const posts: { path: string; body: { value: string } }[] = [];
  const docNow = () =>
    serviceDoc({
      wfOverrides: {
        cli: { workflow: WF_R, value: serverCli, set: true, inherited_from: "workflow" },
        model: { workflow: WF_R, value: serverModel, set: true, instead: serverModel === "claude-opus-5-5" ? "gpt-6.2-sol" : null, inherited_from: "workflow" },
      },
    });

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
      if (path.includes("/credentials")) return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        posts.push({ path, body });
        if (path === `${SAVE_R}/model`) {
          if (holdModel) {
            holdModel = false;
            await new Promise<void>((r) => { releaseModel = r; });
          }
          if (refuseModel) return new Response(JSON.stringify({ detail: "Model refused." }), { status: 422 });
          serverModel = body.value;
        }
        if (path === `${SAVE_R}/cli`) serverCli = body.value;
        return new Response(JSON.stringify(docNow()));
      }
      return new Response(JSON.stringify(docNow()));
    }),
  );

  const tree = (identity: typeof ownerBase | typeof ownerPromoted) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={folder({ folder_id: WF_R, owner_id: ownerBase.userId })} userId={identity.userId} />
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  // Case A: Refused auto-repair stays suppressed after ViewerQueryClient role replacement.
  const view = render(tree(ownerBase));
  await waitFor(() => expect(posts).toEqual([{ path: `${SAVE_R}/model`, body: { value: "gpt-6.2-sol" } }]));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Model refused."));
  view.rerender(tree(ownerPromoted));
  await screen.findByRole("button", { name: /^Model:/ });
  await act(async () => { await Promise.resolve(); });
  expect(posts).toHaveLength(1);

  // Explicit owner model save succeeds and clears suppression cleanly.
  refuseModel = false;
  chooseModel(screen.getByRole("button", { name: /^Model:/ }), "gpt-6.2-mini");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(serverModel).toBe("gpt-6.2-mini");
  view.unmount();

  // Case B: Role change occurs while auto-repair POST is in flight, then the POST refuses after retirement.
  const WF_R2 = "f0000000-0000-4000-8000-000000000094";
  const SAVE_R2 = `/refinement/workflows/${WF_R2}/settings`;
  posts.length = 0;
  serverModel = "claude-opus-5-5";
  refuseModel = true;
  holdModel = true;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
      if (path.includes("/credentials")) return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        posts.push({ path, body });
        if (path === `${SAVE_R2}/model`) {
          if (holdModel) {
            holdModel = false;
            await new Promise<void>((r) => { releaseModel = r; });
          }
          if (refuseModel) return new Response(JSON.stringify({ detail: "Retired repair refused." }), { status: 422 });
          serverModel = body.value;
        }
        return new Response(JSON.stringify(serviceDoc({ wfOverrides: { cli: { workflow: WF_R2, value: "codex", set: true, inherited_from: "workflow" }, model: { workflow: WF_R2, value: serverModel, set: true, instead: serverModel === "claude-opus-5-5" ? "gpt-6.2-sol" : null, inherited_from: "workflow" } } })));
      }
      return new Response(JSON.stringify(serviceDoc({ wfOverrides: { cli: { workflow: WF_R2, value: "codex", set: true, inherited_from: "workflow" }, model: { workflow: WF_R2, value: serverModel, set: true, instead: serverModel === "claude-opus-5-5" ? "gpt-6.2-sol" : null, inherited_from: "workflow" } } })));
    }),
  );

  const tree2 = (identity: { userId: string; displayName: string; role: "contributor" | "admin"; canReview: boolean }, withLane = false) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={folder({ folder_id: WF_R2, owner_id: ownerBase.userId })} userId={identity.userId} />
          {withLane ? <LoopSettingsCard folder={folder({ folder_id: WF_R2, owner_id: ownerBase.userId })} userId={identity.userId} lane="mac" /> : null}
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const view2 = render(tree2(ownerBase));
  await waitFor(() => expect(posts).toEqual([{ path: `${SAVE_R2}/model`, body: { value: "gpt-6.2-sol" } }]));
  view2.rerender(tree2(ownerPromoted, true));
  const wfSection2 = await screen.findByRole("region", { name: "Loop settings" });
  const laneSection2 = await screen.findByRole("region", { name: "Loop settings for mac" });
  await within(wfSection2).findByRole("button", { name: /^Model:/ });
  act(() => releaseModel());
  // Active replacement workflow scope surfaces the refusal; sibling lane scope stays isolated.
  await waitFor(() => expect(within(wfSection2).getByRole("alert")).toHaveTextContent("Not saved: Retired repair refused."));
  expect(within(laneSection2).queryByRole("alert")).toBeNull();
  // A subsequent successful explicit selection on the replacement view clears the carried refusal.
  refuseModel = false;
  chooseModel(within(wfSection2).getByRole("button", { name: /^Model:/ }), "gpt-6.2-mini");
  await waitFor(() => expect(within(wfSection2).getByRole("status")).toHaveTextContent("Saved."));
  expect(within(wfSection2).queryByRole("alert")).toBeNull();
  expect(serverModel).toBe("gpt-6.2-mini");
  // A subsequent client replacement must not re-fire auto-repair.
  view2.rerender(tree2(ownerAgain));
  await screen.findByRole("button", { name: /^Model:/ });
  await act(async () => { await Promise.resolve(); });
  expect(posts).toHaveLength(2);
  view2.unmount();

  // Case C: Account switch to a different viewer during a refused save never delivers the refusal across accounts.
  const otherUser = { userId: "user-other-acct", displayName: "Other", role: "contributor" as const, canReview: false };
  posts.length = 0;
  serverModel = "claude-opus-5-5";
  refuseModel = true;
  holdModel = true;
  const view3 = render(tree2(ownerBase));
  await waitFor(() => expect(posts).toEqual([{ path: `${SAVE_R2}/model`, body: { value: "gpt-6.2-sol" } }]));
  view3.rerender(tree2(otherUser));
  await screen.findByRole("region", { name: "Loop settings" });
  act(() => releaseModel());
  await act(async () => { await Promise.resolve(); });
  expect(screen.queryByRole("alert")).toBeNull();
});

it("preserves scoped pending agent across remounts and repeated edits without extra credential reads, isolates scopes, and skips stale effort on same-CLI model change", async () => {
  const user = userEvent.setup();
  const WF_P = "f0000000-0000-4000-8000-000000000093";
  const ownerBase = { userId: "user-pending-scope", displayName: "Owner", role: "contributor" as const, canReview: false };
  const ownerPromoted = { userId: "user-pending-scope", displayName: "Owner", role: "admin" as const, canReview: true };

  let serverCli = "claude";
  let serverModel = "claude-opus-5-5";
  let serverEffort = "";
  let holdCli = true;
  let releaseCli!: () => void;
  let holdModel = false;
  let releaseModel!: () => void;
  let credReads = 0;
  const posts: { field: string; value: string; lane?: string }[] = [];

  const docNow = (lane?: string) =>
    serviceDoc({
      lane,
      wfOverrides: {
        cli: { workflow: WF_P, value: serverCli, set: true, inherited_from: "workflow" },
        model: { workflow: WF_P, value: serverModel, set: true, inherited_from: "workflow" },
        effort: { workflow: WF_P, value: serverEffort, set: Boolean(serverEffort), inherited_from: serverEffort ? "workflow" : "default" },
      },
      ...(lane
        ? {
            laneOverrides: {
              cli: { workflow: WF_P, lane, value: serverCli, set: true, inherited_from: "workflow" },
              model: { workflow: WF_P, lane, value: serverModel, set: true, inherited_from: "workflow" },
              effort: { workflow: WF_P, lane, value: serverEffort, set: Boolean(serverEffort), inherited_from: serverEffort ? "workflow" : "default" },
            },
          }
        : {}),
    });

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
      if (path.includes("/credentials")) {
        credReads += 1;
        return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      }
      if (init?.method === "POST") {
        const field = path.split("/").at(-1)!;
        const body = JSON.parse(String(init.body)) as { value: string; lane?: string };
        posts.push({ field, value: body.value, ...(body.lane ? { lane: body.lane } : {}) });
        if (field === "cli" && holdCli) {
          holdCli = false;
          await new Promise<void>((r) => { releaseCli = r; });
        }
        if (field === "model" && holdModel) {
          holdModel = false;
          await new Promise<void>((r) => { releaseModel = r; });
        }
        if (field === "cli") serverCli = body.value;
        if (field === "model") serverModel = body.value;
        if (field === "effort") serverEffort = body.value;
        return new Response(JSON.stringify(docNow(body.lane)));
      }
      const lane = new URL(`http://x${path}`).searchParams.get("lane") ?? undefined;
      return new Response(JSON.stringify(docNow(lane)));
    }),
  );

  // Case A: Repeated changes while Saving update immediately, remount preserves pending Codex models with 0 new cred reads, and lane scope stays isolated.
  const { Wrapper } = liveWrapper();
  const view = render(
    <>
      <LoopSettingsCard folder={folder({ folder_id: WF_P, owner_id: ownerBase.userId })} userId={ownerBase.userId} />
      <LoopSettingsCard folder={folder({ folder_id: WF_P, owner_id: ownerBase.userId })} userId={ownerBase.userId} lane="mac" />
    </>,
    { wrapper: Wrapper },
  );
  const wfSection = await screen.findByRole("region", { name: "Loop settings" });
  const laneSection = await screen.findByRole("region", { name: "Loop settings for mac" });
  const wfCli = await within(wfSection).findByRole("combobox", { name: "Agent CLI" });
  await within(laneSection).findByRole("combobox", { name: "Agent CLI" });
  const initialCredReads = credReads;

  await user.selectOptions(wfCli, "codex");
  await waitFor(() => expect(posts).toEqual([{ field: "cli", value: "codex" }]));
  expect(within(wfSection).getByRole("status")).toHaveTextContent("Saving…");
  // Sibling lane scope remains isolated while workflow CLI is pending.
  expect(within(laneSection).getByRole("combobox", { name: "Agent CLI" })).toHaveValue("");
  expect(within(laneSection).queryByRole("status")).toBeNull();

  // Repeated changes while status remains "Saving…" update optimistic selects immediately with zero new credential reads.
  chooseModel(within(wfSection).getByRole("button", { name: /^Model:/ }), "gpt-6.2-mini");
  expect(within(wfSection).getByRole("button", { name: /^Model:/ })).toHaveTextContent("gpt-6.2-mini");
  await user.selectOptions(within(wfSection).getByRole("combobox", { name: "Effort" }), "medium");
  expect(within(wfSection).getByRole("combobox", { name: "Effort" })).toHaveValue("medium");
  expect(credReads).toBe(initialCredReads);

  // Remount workflow card while CLI is still held: shows Codex + gpt-6.2-mini + medium.
  view.unmount();
  render(<LoopSettingsCard folder={folder({ folder_id: WF_P, owner_id: ownerBase.userId })} userId={ownerBase.userId} />, { wrapper: Wrapper });
  expect(await screen.findByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex");
  const remountedModel = screen.getByRole("button", { name: /^Model:/ });
  expect(remountedModel).toHaveTextContent("gpt-6.2-mini");
  fireEvent.click(remountedModel);
  expect(screen.queryByRole("option", { name: "claude-sonnet-5-5" })).toBeNull();
  fireEvent.click(remountedModel);
  expect(screen.getByRole("combobox", { name: "Effort" })).toHaveValue("medium");

  act(() => releaseCli());
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(posts).toEqual([
    { field: "cli", value: "codex" },
    { field: "model", value: "gpt-6.2-sol" },
    { field: "effort", value: "" },
    { field: "model", value: "gpt-6.2-mini" },
    { field: "effort", value: "medium" },
  ]);
  cleanup();

  // Case B: Same-CLI 1-step model change across ViewerQueryClient replacement skips stale effort made for the old model.
  posts.length = 0;
  serverCli = "codex";
  serverModel = "gpt-6.2-sol";
  serverEffort = "";
  holdModel = true;

  const tree = (identity: typeof ownerBase | typeof ownerPromoted) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={folder({ folder_id: WF_P, owner_id: ownerBase.userId })} userId={identity.userId} />
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  const viewB = render(tree(ownerBase));
  chooseModel(await screen.findByRole("button", { name: /^Model:/ }), "gpt-6.2-mini");
  await waitFor(() => expect(posts).toEqual([{ field: "model", value: "gpt-6.2-mini" }]));

  viewB.rerender(tree(ownerPromoted));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Effort" }), "high");

  act(() => releaseModel());
  await waitFor(() =>
    expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Earlier agent change did not save; choose again."),
  );
  // Only the model POST ran; the stale effort picked against cached gpt-6.2-sol was skipped.
  expect(posts).toEqual([{ field: "model", value: "gpt-6.2-mini" }]);
  expect(serverEffort).toBe("");

  // Fresh effort selection after settings reread succeeds and clears the dependency alert.
  await waitFor(() => expect(screen.getByRole("button", { name: /^Model:/ })).toHaveTextContent("gpt-6.2-mini"));
  await user.selectOptions(screen.getByRole("combobox", { name: "Effort" }), "low");
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Saved."));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(serverEffort).toBe("low");
});

it("delivers one unified late-batch outcome across ViewerQueryClient replacement for ordinary 422 and mixed CLI 200 + model 422", async () => {
  const user = userEvent.setup();
  const WF_L = "f0000000-0000-4000-8000-000000000092";
  const SAVE_L = `/refinement/workflows/${WF_L}/settings`;
  const ownerBase = { userId: "user-late-outcome", displayName: "Owner", role: "contributor" as const, canReview: false };
  const ownerPromoted = { userId: "user-late-outcome", displayName: "Owner", role: "admin" as const, canReview: true };
  const otherUser = { userId: "user-late-other", displayName: "Other", role: "contributor" as const, canReview: false };

  let serverCli = "claude";
  let serverModel = "claude-opus-5-5";
  let serverCompact = 80;
  let holdCompact = true;
  let releaseCompact!: () => void;
  let refuseCompact = true;
  let holdModel = false;
  let releaseModel!: () => void;
  let refuseModel = false;
  let wfSettingsGets = 0;

  const docNow = (lane?: string) =>
    serviceDoc({
      lane,
      wfOverrides: {
        cli: { workflow: WF_L, value: serverCli, set: true, inherited_from: "workflow" },
        model: { workflow: WF_L, value: serverModel, set: true, inherited_from: "workflow" },
        compact_at: { workflow: WF_L, value: serverCompact, set: serverCompact !== 80, inherited_from: serverCompact !== 80 ? "workflow" : "default" },
      },
      ...(lane
        ? {
            laneOverrides: {
              cli: { workflow: WF_L, lane, value: "claude", set: true, inherited_from: "lane" },
              model: { workflow: WF_L, lane, value: "claude-opus-5-5", set: true, inherited_from: "lane" },
            },
          }
        : {}),
    });

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (path.endsWith("/database")) return new Response(JSON.stringify({ is_set: false, connections: [] }));
      if (path.includes("/credentials")) return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { value: string };
        if (path === `${SAVE_L}/compact_at`) {
          if (holdCompact) {
            holdCompact = false;
            await new Promise<void>((r) => { releaseCompact = r; });
          }
          if (refuseCompact) return new Response(JSON.stringify({ detail: "Compact at must be 1 to 100." }), { status: 422 });
          serverCompact = Number(body.value);
          return new Response(JSON.stringify(docNow()));
        }
        if (path === `${SAVE_L}/cli`) {
          serverCli = body.value;
          return new Response(JSON.stringify(docNow()));
        }
        if (path === `${SAVE_L}/model`) {
          if (holdModel) {
            holdModel = false;
            await new Promise<void>((r) => { releaseModel = r; });
          }
          if (refuseModel) return new Response(JSON.stringify({ detail: "Model refused after switch." }), { status: 422 });
          serverModel = body.value;
          return new Response(JSON.stringify(docNow()));
        }
        return new Response(JSON.stringify(docNow()));
      }
      const lane = new URL(`http://x${path}`).searchParams.get("lane") ?? undefined;
      if (!lane) wfSettingsGets += 1;
      return new Response(JSON.stringify(docNow(lane)));
    }),
  );

  const tree = (identity: { userId: string; displayName: string; role: "contributor" | "admin"; canReview: boolean }, withLane = false) => (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <LiveEventsProvider>
          <LoopSettingsCard folder={folder({ folder_id: WF_L, owner_id: ownerBase.userId })} userId={identity.userId} />
          {withLane ? <LoopSettingsCard folder={folder({ folder_id: WF_L, owner_id: ownerBase.userId })} userId={identity.userId} lane="mac" /> : null}
        </LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );

  // Case 1: Ordinary field late 422 on 1st step after client replacement surfaces refusal with 0 extra rereads and clears on valid save.
  const view = render(tree(ownerBase));
  const compact1 = await screen.findByRole("textbox", { name: "Compact at" });
  vi.useFakeTimers();
  fireEvent.change(compact1, { target: { value: "999" } });
  await act(async () => { vi.advanceTimersByTime(600); });
  vi.useRealTimers();

  view.rerender(tree(ownerPromoted, true));
  const wf1 = await screen.findByRole("region", { name: "Loop settings" });
  const lane1 = await screen.findByRole("region", { name: "Loop settings for mac" });
  await within(wf1).findByRole("textbox", { name: "Compact at" });
  const getsBeforeCompactRefusal = wfSettingsGets;
  act(() => releaseCompact());
  await waitFor(() => expect(within(wf1).getByRole("alert")).toHaveTextContent("Not saved: Compact at must be 1 to 100."));
  expect(within(lane1).queryByRole("alert")).toBeNull();
  expect(wfSettingsGets).toBe(getsBeforeCompactRefusal);

  refuseCompact = false;
  vi.useFakeTimers();
  fireEvent.change(within(wf1).getByRole("textbox", { name: "Compact at" }), { target: { value: "70" } });
  await act(async () => { vi.advanceTimersByTime(600); });
  vi.useRealTimers();
  await waitFor(() => expect(within(wf1).getByRole("status")).toHaveTextContent("Saved."));
  expect(within(wf1).queryByRole("alert")).toBeNull();
  view.unmount();

  // Case 2: Mixed CLI 200 + model 422 after client replacement triggers ONE reread, preserves committed CLI, surfaces both alerts, and recovers cleanly.
  holdModel = true;
  refuseModel = true;
  const view2 = render(tree(ownerBase));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(serverCli).toBe("codex"));

  view2.rerender(tree(ownerPromoted, true));
  const wf2 = await screen.findByRole("region", { name: "Loop settings" });
  const lane2 = await screen.findByRole("region", { name: "Loop settings for mac" });
  await within(wf2).findByRole("combobox", { name: "Agent CLI" });
  const getsBeforeMixed = wfSettingsGets;

  act(() => releaseModel());
  await waitFor(() => expect(within(wf2).getAllByRole("alert")).toHaveLength(2));
  const alerts = within(wf2).getAllByRole("alert").map((el) => el.textContent);
  expect(alerts).toContain("Not saved: Model refused after switch.");
  expect(alerts).toContain("Not saved: Account changed during a save; review the current settings and choose again.");
  expect(within(lane2).queryByRole("alert")).toBeNull();
  // Exactly one reread on the active workflow scope (committed CLI=codex preserved).
  await waitFor(() => expect(within(wf2).getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex"));
  expect(wfSettingsGets).toBe(getsBeforeMixed + 1);

  refuseModel = false;
  chooseModel(within(wf2).getByRole("button", { name: /^Model:/ }), "gpt-6.2-mini");
  await waitFor(() => expect(within(wf2).getByRole("status")).toHaveTextContent("Saved."));
  expect(within(wf2).queryByRole("alert")).toBeNull();
  expect(serverModel).toBe("gpt-6.2-mini");
  view2.unmount();

  // Case 3: Different account never receives mixed outcome alerts.
  serverCli = "claude";
  serverModel = "claude-opus-5-5";
  holdModel = true;
  refuseModel = true;
  const view3 = render(tree(ownerBase));
  await user.selectOptions(await screen.findByRole("combobox", { name: "Agent CLI" }), "codex");
  await waitFor(() => expect(serverCli).toBe("codex"));
  view3.rerender(tree(otherUser));
  await screen.findByRole("region", { name: "Loop settings" });
  act(() => releaseModel());
  await act(async () => { await Promise.resolve(); });
  expect(screen.queryByRole("alert")).toBeNull();
});

it("keeps an explicit override removable when it matches the workflow target", async () => {
  stubService(serviceDoc({ lane: "mac" }));
  const repo = { source_id: "src-wf", full_name: "acme/workflow", folder: "tools", linked_at: "2026-12-26T00:00:00Z" };
  renderCard({ refinement: { repository: repo, lane_repositories: new Map([["mac", repo]]) } }, "mac");
  toggle("Loop settings for mac");
  const group = await screen.findByRole("group", { name: "Target" });
  expect(group).toHaveTextContent("Lane override");
  const target = within(group);
  expect(target.getByRole("button", { name: "Unlink" })).toBeEnabled();
  expect(target.getByText("Unlink restores the workflow target if set. Otherwise this lane has no target.")).toBeVisible();
});

it("uses explicit lane_repositories for lane summary and owner Target controls while keeping shared readers read-only and isolating the picker across scopes", async () => {
  const user = userEvent.setup();
  const wfRepo = { source_id: "src-wf", full_name: "acme/workflow-repo", folder: "wf", linked_at: "2026-12-26T00:00:00Z" };
  const laneRepo = { source_id: "src-lane", full_name: "acme/lane-repo", folder: "skills", linked_at: "2026-12-26T00:00:00Z" };
  const sharedLaneRepo = { source_id: null, full_name: "acme/lane-repo", folder: "", linked_at: "2026-12-26T00:00:00Z" };

  // Owner opens workflow repository picker, then navigates to an explicitly linked lane: picker never crosses scopes.
  stubService(serviceDoc({ lane: "mac" }));
  const { Wrapper } = liveWrapper();
  const linkedFolder = folder({
    refinement: { repository: wfRepo, lane_repositories: new Map([["mac", laneRepo]]) },
  });
  const view = render(<LoopSettingsCard folder={linkedFolder} userId={USER} />, { wrapper: Wrapper });
  expect(screen.queryByRole("alert")).toBeNull();
  expect(view.container.querySelector("details")).not.toHaveAttribute("open");
  toggle();
  const wfTarget = await screen.findByRole("group", { name: "Target" });
  await user.click(within(wfTarget).getByRole("button", { name: "Change" }));
  expect(within(wfTarget).getByRole("button", { name: "Cancel" })).toBeVisible();

  view.rerender(<LoopSettingsCard folder={linkedFolder} userId={USER} lane="mac" />);
  const laneSection = await screen.findByRole("region", { name: "Loop settings for mac" });
  expect(within(laneSection).getByText(/Target acme\/lane-repo \/ skills/)).toBeVisible();
  expect(within(laneSection).queryByText(/acme\/workflow-repo/)).toBeNull();
  expect(laneSection.querySelector("details")).not.toHaveAttribute("open");
  toggle("Loop settings for mac");
  const laneTarget = within(laneSection).getByRole("group", { name: "Target" });
  expect(within(laneTarget).getByText("acme/lane-repo · skills")).toBeVisible();
  expect(within(laneTarget).queryByLabelText("Connected repository")).toBeNull();
  expect(within(laneTarget).getByRole("button", { name: "Change" })).toBeVisible();
  expect(within(laneTarget).getByRole("button", { name: "Unlink" })).toBeVisible();
  view.unmount();

  // Shared viewer with source_id: null sees the lane's explicit whole-repository link read-only.
  stubService(serviceDoc({ lane: "mac" }), { owner: false });
  renderCard(
    { owner_id: "someone-else", refinement: { repository: null, lane_repositories: new Map([["mac", sharedLaneRepo]]) } },
    "mac",
    USER,
  );
  const sharedSection = await screen.findByRole("region", { name: "Loop settings for mac" });
  expect(await within(sharedSection).findByText(/Target acme\/lane-repo · stops at/)).toBeVisible();
  expect(sharedSection.querySelector("details")).not.toHaveAttribute("open");
  toggle("Loop settings for mac");
  const sharedTarget = within(sharedSection).getByRole("group", { name: "Target" });
  expect(within(sharedTarget).getByText("acme/lane-repo · whole repository")).toBeVisible();
  expect(within(sharedTarget).queryByRole("button")).toBeNull();
  cleanup();

  // The sibling inherits the workflow target, even with an override on mac.
  stubService(serviceDoc({ lane: "linux" }));
  renderCard({ refinement: { repository: wfRepo, lane_repositories: new Map([["mac", laneRepo]]) } }, "linux");
  const sibling = await screen.findByRole("region", { name: "Loop settings for linux" });
  expect(sibling.querySelector("details")).not.toHaveAttribute("open");
  expect(within(sibling).getByText(/Target acme\/workflow-repo \/ wf/)).toBeVisible();
  toggle("Loop settings for linux");
  expect(within(sibling).getByText("acme/workflow-repo · wf")).toBeVisible();
  expect(within(sibling).queryByText(/acme\/lane-repo/)).toBeNull();
});

it.each(["initial", "empty refresh"])("retries a folded Target source failure on %s without another write", async (stage) => {
  const made = stubService(serviceDoc());
  const sources = vi.spyOn(repoSourcesApi, "fetchRepoSources").mockRejectedValue(new Error("Unavailable"));
  if (stage === "empty refresh") sources.mockResolvedValueOnce([]);
  const owner = "source-owner";
  identityStore.setIdentity({ ...identityStore.PRESETS.contributor, userId: owner });
  const { client } = renderCard({ owner_id: owner }, undefined, owner);
  toggle();
  fireEvent.click(screen.getByRole("button", { name: "Link a repository" }));
  if (stage === "empty refresh") {
    await screen.findByText("Connect one in Settings");
    await act(() => client.invalidateQueries({ queryKey: repoImportKeys.sources(owner) }));
    expect(screen.getByText("Connect one in Settings")).toBeVisible();
  }
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your repositories.");
  toggle();
  await waitFor(() => expect(screen.getByRole("alert")).toBeVisible());
  sources.mockResolvedValue([]);
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  toggle();
  expect(await screen.findByText("Connect one in Settings")).toBeVisible();
  expect(sources).toHaveBeenCalledTimes(stage === "initial" ? 2 : 3);
  expect(made.saves).toEqual([]);
});

it("keeps tree Retry and Target refusals in their folded workflow, away from the other lane and viewer", async () => {
  const owner = "picker-owner";
  identityStore.setIdentity({ ...identityStore.PRESETS.contributor, userId: owner });
  const made = stubService(serviceDoc({ lane: "mac" }));
  const fallback = globalThis.fetch;
  const writes: string[] = [];
  let refuse!: () => void;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith(`/workflows/${WF}/repository`)) {
      writes.push(init!.method!);
      await new Promise<void>((resolve) => { refuse = resolve; });
      return Response.json({ detail: "Link refused" }, { status: 409 });
    }
    return fallback(input, init);
  }));
  const repository = { source_id: "src-1", full_name: "acme/toolkit", folder: "pkg", linked_at: "2026-12-25T10:00:00Z" };
  const sources = vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([{
    source_id: repository.source_id, full_name: repository.full_name, installation_id: 1, github_repo_id: 101, default_branch: "main", manifest_path: "se.toml",
    created_at: repository.linked_at, snapshot: null, snapshot_stale_at: null, benchmarks: [],
  }]);
  const tree = vi.spyOn(repoSourcesApi, "fetchRepoTree").mockRejectedValueOnce(new Error("Tree failed"))
    .mockResolvedValue({ commit: "a".repeat(40), truncated: false, paths: ["pkg/a"], sizes: { "pkg/a": 1 } });
  const { Wrapper, client } = liveWrapper();
  const view = render(<>
    <LoopSettingsCard folder={folder({ owner_id: owner, refinement: { repository } })} userId={owner} />
    <LoopSettingsCard folder={folder({ owner_id: owner })} lane="mac" userId={owner} />
  </>, { wrapper: Wrapper });
  const workflow = within(screen.getByRole("region", { name: "Loop settings" }));
  const lane = within(screen.getByRole("region", { name: "Loop settings for mac" }));
  toggle();
  fireEvent.click(workflow.getByRole("button", { name: "Change" }));
  expect(await workflow.findByRole("alert")).toHaveTextContent("Tree failed");
  sources.mockRejectedValueOnce(new Error("Refresh failed"));
  await act(() => client.invalidateQueries({ queryKey: repoImportKeys.sources(owner) }));
  toggle();
  await waitFor(() => {
    const alerts = workflow.getAllByRole("alert");
    expect(alerts).toHaveLength(2);
    for (const alert of alerts) expect(alert).toBeVisible();
  });
  const listError = workflow.getAllByRole("alert").find((alert) => alert.textContent?.includes("Could not load your repositories."));
  fireEvent.click(within(listError!).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(workflow.getByRole("alert")).toHaveTextContent("Tree failed"));
  expect(sources).toHaveBeenCalledTimes(3);
  expect(tree).toHaveBeenCalledTimes(1);
  fireEvent.click(workflow.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(workflow.queryByRole("alert")).toBeNull());
  toggle();
  expect(workflow.getByLabelText("Connected repository")).toHaveValue("src-1");
  expect(tree).toHaveBeenCalledTimes(2);
  for (const action of ["Use the whole repository", "Unlink"]) {
    fireEvent.click(workflow.getByRole("button", { name: action }));
    await waitFor(() => expect(writes.at(-1)).toBe(action === "Unlink" ? "DELETE" : "PUT"));
    toggle();
    refuse();
    await waitFor(() => expect(workflow.getByRole("alert")).toBeVisible());
    expect(workflow.getByRole("alert")).toHaveTextContent("Link refused");
    expect(lane.queryByRole("alert")).toBeNull();
    if (action !== "Unlink") {
      toggle();
      await waitFor(() => expect(within(workflow.getByRole("group", { name: "Target" })).getByRole("alert")).toBeVisible());
      fireEvent.click(workflow.getByRole("button", { name: "Cancel" }));
    }
  }
  view.rerender(<>
    <LoopSettingsCard folder={folder({ owner_id: owner, refinement: { repository } })} userId="shared" />
    <LoopSettingsCard folder={folder({ owner_id: owner })} lane="mac" userId={owner} />
  </>);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(writes).toEqual(["PUT", "DELETE"]);
  expect(made.saves).toEqual([]);
});

it("keeps a linked tree failure visible while the repository list fails and then returns empty", async () => {
  const owner = "linked-picker-owner";
  identityStore.setIdentity({ ...identityStore.PRESETS.contributor, userId: owner });
  const made = stubService(serviceDoc());
  const repository = { source_id: "src-1", full_name: "acme/toolkit", folder: "", linked_at: "2026-12-25T10:00:00Z" };
  const sources = vi.spyOn(repoSourcesApi, "fetchRepoSources").mockRejectedValueOnce(new Error("Unavailable")).mockResolvedValue([]);
  const tree = vi.spyOn(repoSourcesApi, "fetchRepoTree").mockRejectedValueOnce(new Error("Tree failed"))
    .mockResolvedValue({ commit: "a".repeat(40), truncated: false, paths: [], sizes: {} });
  renderCard({ owner_id: owner, refinement: { repository } }, undefined, owner);
  toggle();
  fireEvent.click(screen.getByRole("button", { name: "Change" }));
  const list = (await screen.findByText("Could not load your repositories.")).closest<HTMLElement>("[role=alert]")!;
  expect(tree).toHaveBeenCalledTimes(1);
  expect(await screen.findByText("Tree failed")).toBeVisible();
  expect(screen.getAllByRole("alert")).toHaveLength(2);
  fireEvent.click(within(list).getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Connect one in Settings")).toBeVisible();
  expect(screen.getByRole("alert")).toHaveTextContent("Tree failed");
  toggle();
  await waitFor(() => expect(screen.getByRole("alert")).toBeVisible());
  expect(tree).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  expect(tree).toHaveBeenCalledTimes(2);
  expect(sources).toHaveBeenCalledTimes(2);
  expect(made.saves).toEqual([]);
});

it("stages owner edits across workflow and lane while off and keeps shared readers read-only", async () => {
  let shared = false;
  const staged = new Map<string, { lane: string; name: string; value: string; saved_at: string }>();
  const puts: { path: string; body: unknown }[] = [];
  const reads: string[] = [];
  const fetchSpy = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = String(input);
    if (raw.endsWith(`/refinement/workflows/${WF}/database`)) {
      return Response.json({ is_set: false, connections: shared ? null : [] });
    }
    if (raw.includes(`/refinement/workflows/${WF}/credentials`)) {
      reads.push(raw);
      return Response.json({ clis: [], choices: [], picks: [] });
    }
    if (raw.includes(`/refinement/workflows/${WF}/staged-settings`)) {
      const method = init?.method ?? "GET";
      if (method === "PUT") {
        const name = raw.slice(raw.lastIndexOf("/") + 1);
        const body = JSON.parse(String(init?.body ?? "{}")) as { value: string | null; lane?: string | null };
        puts.push({ path: raw, body });
        const lane = body.lane ?? "";
        const key = `${lane}\0${name}`;
        if (!body.value || !String(body.value).trim()) staged.delete(key);
        else staged.set(key, { lane, name, value: String(body.value), saved_at: "2026-12-28T12:00:00Z" });
        return Response.json({ settings: Array.from(staged.values()).filter((row) => row.lane === "" || row.lane === lane) });
      }
      reads.push(raw);
      const url = new URL(raw, "http://localhost");
      const allLanes = url.searchParams.get("all_lanes") === "true";
      const lane = url.searchParams.get("lane") ?? "";
      const rows = Array.from(staged.values()).filter((row) => allLanes || row.lane === "" || row.lane === lane);
      return Response.json({ settings: rows });
    }
    throw new Error(`unexpected off-mode fetch: ${raw}`);
  });
  vi.stubGlobal("fetch", fetchSpy);

  const repository = { source_id: "src-1", full_name: "acme/toolkit", folder: "agents", linked_at: "2026-12-28T10:00:00Z" };
  const offFolder = folder({
    refinement: null,
    repository_links: { repository, lane_repositories: new Map() },
  });

  // 1. Owner workflow off-mode: editable Linear, Brief, Agent CLI (all 3 enabled), Model combobox, Effort, and Target.
  const firstMount = liveWrapper();
  const ownerView = render(<LoopSettingsCard folder={offFolder} userId={USER} credentialMode="summary" />, {
    wrapper: firstMount.Wrapper,
  });
  const card = await screen.findByRole("region", { name: "Loop settings" });
  const details = card.querySelector("details")!;
  const summary = card.querySelector("summary")!;
  expect(details).not.toHaveAttribute("open");
  expect(within(summary).getByRole("status")).toHaveTextContent(
    "Refinement is not switched on yet. Edits are saved and apply automatically when it is.",
  );
  fireEvent.click(summary);
  expect(details).toHaveAttribute("open");
  expect(within(within(card).getByRole("group", { name: "Target" })).getByText(/acme\/toolkit/)).toBeInTheDocument();
  const offered = (await within(within(card).getByRole("group", { name: "Database" })).findByRole("button", { name: "Connect a database" })).closest("[role=group]")!;
  expect(guideText("workflow-setup", "workflow-setup-from-p")).toContain(
    `under ${offered.getAttribute("aria-label")} in ${card.getAttribute("aria-label")}`,
  );

  const linear = within(await within(card).findByRole("group", { name: "Linear" })).getByRole("textbox");
  expect(linear).not.toHaveAttribute("readonly");
  fireEvent.change(linear, { target: { value: "STA-1777" } });

  const brief = within(within(card).getByRole("group", { name: "Brief" })).getByRole("textbox");
  expect(brief).not.toHaveAttribute("readonly");
  expect(brief).toHaveAttribute("placeholder", "Default");
  fireEvent.change(brief, { target: { value: "Focus on staged settings." } });

  const cliSelect = await within(within(card).getByRole("group", { name: "Agent CLI" })).findByRole("combobox");
  const cliOptions = within(cliSelect).getAllByRole("option") as HTMLOptionElement[];
  expect(cliOptions.every((option) => !option.disabled)).toBe(true);
  fireEvent.change(cliSelect, { target: { value: "codex" } });

  // Model combobox is enabled while Your models stays hidden until serviceOn.
  expect(within(card).getByRole("button", { name: /^Model:/ })).toBeInTheDocument();
  expect(within(card).queryByRole("textbox", { name: "Custom model name" })).toBeNull();

  await waitFor(() => {
    expect(puts.some((p) => p.path.endsWith("/staged-settings/linear"))).toBe(true);
    expect(puts.some((p) => p.path.endsWith("/staged-settings/brief"))).toBe(true);
    expect(puts.some((p) => p.path.endsWith("/staged-settings/cli"))).toBe(true);
  });
  // Workflow staged writes omit lane (Pydantic Lane rejects "").
  expect(puts.find((p) => p.path.endsWith("/staged-settings/linear"))?.body).toEqual({ value: "STA-1777" });
  expect(puts.find((p) => p.path.endsWith("/staged-settings/cli"))?.body).toEqual({ value: "codex" });
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  ownerView.unmount();

  // 2. Reload workflow card: staged Linear, Brief and Codex CLI load back from GET /staged-settings.
  const reloadMount = liveWrapper();
  const reloaded = render(<LoopSettingsCard folder={offFolder} userId={USER} credentialMode="summary" />, {
    wrapper: reloadMount.Wrapper,
  });
  const reloadedCard = await screen.findByRole("region", { name: "Loop settings" });
  fireEvent.click(reloadedCard.querySelector("summary")!);
  await waitFor(() => {
    expect(within(within(reloadedCard).getByRole("group", { name: "Linear" })).getByRole("textbox")).toHaveValue("STA-1777");
    expect(within(within(reloadedCard).getByRole("group", { name: "Brief" })).getByRole("textbox")).toHaveValue("Focus on staged settings.");
    expect(within(within(reloadedCard).getByRole("group", { name: "Agent CLI" })).getByRole("combobox")).toHaveValue("codex");
  });
  reloaded.unmount();

  // 3. Lane scope off-mode: inherits workflow staged values, saves lane override with explicit lane, and reloads.
  const laneMount = liveWrapper();
  const laneOwner = render(<LoopSettingsCard folder={offFolder} userId={USER} lane="mac" credentialMode="summary" />, {
    wrapper: laneMount.Wrapper,
  });
  const laneOwnerCard = await screen.findByRole("region", { name: "Loop settings for mac" });
  fireEvent.click(laneOwnerCard.querySelector("summary")!);
  expect(within(laneOwnerCard).getByText("acme/toolkit · agents")).toBeVisible();
  expect(within(laneOwnerCard).getByText("Inherited from workflow")).toBeVisible();
  const laneBrief = within(await within(laneOwnerCard).findByRole("group", { name: "Brief" })).getByRole("textbox");
  await waitFor(() => expect(laneBrief).toHaveAttribute("placeholder", "Focus on staged settings."));
  fireEvent.change(laneBrief, { target: { value: "Mac lane brief." } });
  await waitFor(() => expect(puts.some((p) => p.path.endsWith("/staged-settings/brief") && (p.body as { lane?: string }).lane === "mac")).toBe(true));
  laneOwner.unmount();

  // 4. Shared reader lane off-mode: strictly read-only, zero /staged-settings or /credentials requests.
  shared = true;
  reads.length = 0;
  const sharedLinks = { repository: { ...repository, source_id: null }, lane_repositories: new Map() };
  render(<LoopSettingsCard folder={folder({ owner_id: "owner-other", refinement: null, repository_links: sharedLinks })} userId={USER} lane="mac" credentialMode="summary" />, {
    wrapper: liveWrapper().Wrapper,
  });
  const laneCard = await screen.findByRole("region", { name: "Loop settings for mac" });
  expect(laneCard.querySelector("details")!).not.toHaveAttribute("open");
  expect(within(laneCard.querySelector("summary")!).getByRole("status")).toHaveTextContent("Refinement is not switched on yet.");
  fireEvent.click(laneCard.querySelector("summary")!);
  const sharedTarget = within(within(laneCard).getByRole("group", { name: "Target" }));
  expect(sharedTarget.getByText("Inherited from workflow")).toBeVisible();
  expect(sharedTarget.getByText("acme/toolkit · agents")).toBeVisible();
  expect(sharedTarget.queryByRole("button")).toBeNull();
  expect(within(within(laneCard).getByRole("group", { name: "Brief" })).getByText("Default")).toBeInTheDocument();
  expect(within(laneCard).queryAllByRole("combobox")).toEqual([]);
  expect(within(laneCard).queryAllByRole("textbox")).toEqual([]);
  expect(laneCard.textContent).not.toContain("gpt-6.2-sol");
  expect(laneCard.textContent).not.toContain("gemini-4-neon");
  expect(await within(within(laneCard).getByRole("group", { name: "Database" })).findByText("This workflow has no database connection.")).toBeInTheDocument();
  expect(reads).toEqual([]);
});

it("displays staged_left notices with Clear and runs staged handoff only on explicit Send saved settings click", async () => {
  let stagedLeft: { lane: string; name: string; value: string; reason: string | null }[] = [
    { lane: "", name: "linear", value: "BAD-1", reason: "Invalid Linear issue." },
    { lane: "", name: "notes", value: "Wait note", reason: null },
    { lane: "", name: "database_env", value: "DSN", reason: "The service has no such setting." },
  ];
  let handoffCalls = 0;
  let handoffStatus = 409;
  const cleared: { path: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = String(input);
    if (raw.endsWith(`/refinement/workflows/${WF}/database`)) {
      return Response.json({ is_set: false, connections: [] });
    }
    if (raw.includes(`/refinement/workflows/${WF}/credentials`)) {
      return Response.json({ clis: [], choices: [], picks: [] });
    }
    if (raw.endsWith(`/refinement/workflows/${WF}/staged-settings/handoff`) && init?.method === "POST") {
      handoffCalls += 1;
      if (handoffStatus === 409) {
        return Response.json({ detail: "Saved settings are being sent to Refinement. Try again in a moment." }, { status: 409 });
      }
      stagedLeft = stagedLeft.filter((item) => item.reason !== null);
      return Response.json({ staged_left: stagedLeft });
    }
    if (raw.includes(`/refinement/workflows/${WF}/staged-settings/`) && init?.method === "PUT") {
      const name = raw.slice(raw.lastIndexOf("/") + 1);
      const body = JSON.parse(String(init.body ?? "{}")) as { value: string; lane?: string };
      cleared.push({ path: raw, body });
      stagedLeft = stagedLeft.filter((item) => !(item.name === name && item.lane === (body.lane ?? "")));
      return Response.json({ settings: [] });
    }
    if (raw.includes(`/refinement/workflows/${WF}/settings`)) {
      return Response.json({ ...serviceDoc(), staged_left: stagedLeft });
    }
    throw new Error(`unexpected fetch: ${raw}`);
  }));

  const { Wrapper } = liveWrapper();
  render(<LoopSettingsCard folder={folder()} userId={USER} defaultOpen />, { wrapper: Wrapper });

  // Refused row beside its field + unrecognized row in an alert, each with a Clear action.
  const linearGroup = await screen.findByRole("group", { name: "Linear" });
  expect(within(linearGroup).getByRole("alert")).toHaveTextContent("Invalid Linear issue.");
  expect(screen.getByText(/database_env/)).toBeInTheDocument();
  expect(screen.getByText(/The service has no such setting\./)).toBeInTheDocument();

  // Opening the page and live-event refetches MUST NOT auto-POST handoff; user must click Send saved settings.
  const sendBtn = await screen.findByRole("button", { name: "Send saved settings" });
  expect(screen.getByText(/Saved settings are waiting to be sent to Refinement\./i)).toBeInTheDocument();
  expect(handoffCalls).toBe(0);
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(screen.getByRole("button", { name: "Send saved settings" })).toBeInTheDocument());
  expect(handoffCalls).toBe(0);

  // First explicit click gets 409 -> calm in-progress status, keeping Send saved settings available.
  fireEvent.click(sendBtn);
  await waitFor(() => expect(handoffCalls).toBe(1));
  expect(await screen.findByText(/Saved settings are being sent to Refinement/i)).toBeInTheDocument();
  const resend = screen.getByRole("button", { name: "Send saved settings" });

  // Second explicit click retries handoff once and clears the waiting notice on 200.
  handoffStatus = 200;
  fireEvent.click(resend);
  await waitFor(() => expect(handoffCalls).toBe(2));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Send saved settings" })).toBeNull());

  // Clicking Clear on the refused Linear row sends PUT /staged-settings/linear with { value: "" } (no lane).
  fireEvent.click(within(linearGroup).getByRole("button", { name: "Clear" }));
  await waitFor(() => expect(cleared).toEqual([{ path: expect.stringContaining(`/refinement/workflows/${WF}/staged-settings/linear`), body: { value: "" } }]));
  await waitFor(() => expect(within(linearGroup).queryByText(/Invalid Linear issue\./)).toBeNull());
});

it("keeps a literal 'all' lane staged-settings cache entry isolated from workflow all-lanes cache", async () => {
  const allRows = [
    { lane: "", name: "group", value: "off", saved_at: "2026-12-28T12:00:00Z" },
    { lane: "mac", name: "group", value: "on", saved_at: "2026-12-28T12:00:00Z" },
    { lane: "all", name: "brief", value: "All-lane brief", saved_at: "2026-12-28T12:00:00Z" },
  ];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const raw = String(input);
    if (raw.endsWith(`/refinement/workflows/${WF}/database`)) return Response.json({ is_set: false, connections: [] });
    if (raw.includes(`/refinement/workflows/${WF}/credentials`)) return Response.json({ clis: [], choices: [], picks: [] });
    if (raw.includes(`/refinement/workflows/${WF}/staged-settings`)) {
      const url = new URL(raw, "http://localhost");
      if (url.searchParams.get("all_lanes") === "true") return Response.json({ settings: allRows });
      const lane = url.searchParams.get("lane") ?? "";
      return Response.json({ settings: allRows.filter((row) => row.lane === "" || row.lane === lane) });
    }
    throw new Error(`unexpected fetch: ${raw}`);
  }));

  const { Wrapper, client } = liveWrapper();
  const offFolder = folder({ refinement: null });
  const wfView = render(<LoopSettingsCard folder={offFolder} userId={USER} />, { wrapper: Wrapper });
  await waitFor(() => expect(client.getQueryData(refinementKeys.stagedSettingsAll(USER, WF))).toHaveLength(3));
  wfView.unmount();

  const laneView = render(<LoopSettingsCard folder={offFolder} userId={USER} lane="all" defaultOpen />, { wrapper: Wrapper });
  const laneCard = await screen.findByRole("region", { name: "Loop settings for all" });
  await waitFor(() => expect(within(within(laneCard).getByRole("group", { name: "Brief" })).getByRole("textbox")).toHaveValue("All-lane brief"));
  expect(client.getQueryData(refinementKeys.stagedSettingsAll(USER, WF))).toHaveLength(3);
  expect(client.getQueryData(refinementKeys.stagedSettingsLane(USER, WF, "all"))).toHaveLength(2);
  laneView.unmount();
});

it("summarizes only actual saved credential overrides inline across workflow, lane, mixed and legacy agent rows and keeps errors visible when folded", async () => {
  // 1. No saved override (Plugins pick only) -> inline summary hidden (header owns Plugins pick/link).
  const docNoOverride = serviceDoc();
  const madeNoOverride = stubService(docNoOverride);
  madeNoOverride.credentials = {
    clis: [{ cli: "claude-code", credentials: [{ credential_id: "c1", label: "Work Claude", kind: "api_key" }], default_id: "c1", default_problem: null }],
    choices: [],
    picks: [{ plugin: "workflow-refinement", role: "builder", agent: { cli: "claude-code", model: "claude-opus-5-5", effort: "high" }, credential: { credential_id: "c1", label: "Work Claude", kind: "api_key" }, problem: null }],
  };
  const view1 = render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, { wrapper: liveWrapper().Wrapper });
  await screen.findByRole("combobox", { name: "Agent CLI" });
  expect(screen.queryByRole("group", { name: "Sign-in or key" })).toBeNull();
  expect(screen.queryByRole("link", { name: /Settings, Plugins/ })).toBeNull();
  view1.unmount();

  // 2. Mixed scopes on a lane: Planner has lane-own removed override, Builder inherits workflow override -> BOTH links.
  const docMixed = serviceDoc({ lane: "a%20b" });
  const madeMixed = stubService(docMixed);
  madeMixed.credentials = {
    clis: [{ cli: "claude-code", credentials: [{ credential_id: "c1", label: "Work Claude", kind: "api_key" }], default_id: "c1", default_problem: null }],
    choices: [
      { lane: "a%20b", role: "planner", cli: "claude-code", credential: { credential_id: "c-old", label: "Old Key", kind: "api_key" }, problem: "choice_removed" },
      { lane: "", role: "builder", cli: "claude-code", credential: { credential_id: "c1", label: "Work Claude", kind: "api_key" }, problem: null },
    ],
    picks: [],
  };
  const view2 = render(<LoopSettingsCard folder={folder()} userId={USER} lane="a%20b" credentialMode="summary" />, {
    wrapper: liveWrapper().Wrapper,
  });
  const signIn = await screen.findByRole("group", { name: "Sign-in or key" });
  expect(signIn).toHaveTextContent("Planner Old Key (removed)");
  expect(signIn).toHaveTextContent("This one was removed. The next refinement won't start until you choose another.");
  expect(signIn).toHaveTextContent("Builder Same as Rex lanes: Work Claude");
  expect(within(signIn).getByRole("link", { name: "Edit or clear in lane settings" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/settings?lane=a%2520b`,
  );
  expect(within(signIn).getByRole("link", { name: "Edit or clear in workflow settings" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/settings`,
  );
  expect(within(signIn).queryAllByRole("combobox")).toEqual([]);
  view2.unmount();

  // 3. Legacy combined type="agent" row with workflow override uses summary inline too.
  const legacyDoc: RawSettingsDoc = {
    format: 1,
    settings: [
      rec("agent", "agent", {
        label: "Agent",
        value: { cli: "claude", model: "claude-opus-5-5", effort: "high" },
        set: true,
        inherited_from: "workflow",
        choices: CLI_CHOICES,
      }),
    ],
    setting_texts: [],
    setting_defaults: [],
  };
  const madeLegacy = stubService(legacyDoc);
  madeLegacy.credentials = {
    clis: [{ cli: "claude-code", credentials: [{ credential_id: "c1", label: "Work Claude", kind: "api_key" }], default_id: "c1", default_problem: null }],
    choices: [{ lane: "", role: "planner", cli: "claude-code", credential: { credential_id: "c1", label: "Work Claude", kind: "api_key" }, problem: null }],
    picks: [],
  };
  const view3 = render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, { wrapper: liveWrapper().Wrapper });
  const legacySignIn = await screen.findByRole("group", { name: "Sign-in or key" });
  expect(legacySignIn).toHaveTextContent("Planner Work Claude");
  expect(within(legacySignIn).getByRole("link", { name: "Edit or clear in Settings" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/settings`,
  );
  view3.unmount();

  // 4. Credential summary read outage stays visible with Retry when the card is folded.
  const docErr = serviceDoc();
  stubService(docErr);
  const baseFetch = globalThis.fetch;
  let credStatus = 503;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes("/credentials") && credStatus !== 200) {
        return new Response(JSON.stringify({ detail: "Unavailable" }), { status: credStatus });
      }
      return baseFetch(input, init);
    }),
  );
  render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, { wrapper: liveWrapper().Wrapper });
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your sign-ins and keys.");
  const summary = screen.getByRole("region", { name: "Loop settings" }).querySelector("summary")!;
  fireEvent.click(summary);
  await waitFor(() => expect(screen.getByRole("alert")).toBeVisible());
  credStatus = 200;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
});

it("hides cached private rows and drops delayed writes on 403/404 access loss, switch-off, and distinguishes 200-empty", async () => {
  // 1. 200 empty scope does not fall back to DEFAULT_LOOP_SETTINGS.
  stubService({ format: 1, settings: [], setting_texts: [], setting_defaults: [] });
  const emptyView = render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, {
    wrapper: liveWrapper().Wrapper,
  });
  expect(await screen.findByText("No settings returned for this scope.")).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Brief" })).toBeNull();
  emptyView.unmount();

  // 2. Live 403 access loss hides previously cached private rows, stays visible when folded, and cancels pending debounced writes.
  let settingsStatus = 200;
  const docLive = serviceDoc({
    wfOverrides: { notes: { set: true, inherited_from: "workflow" } },
    texts: [{ lane: null, field: "notes", value: "Private owner note" }],
  });
  const made = stubService(docLive);
  const baseFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes(SAVE) && (!init?.method || init.method === "GET") && settingsStatus !== 200) {
        return new Response(JSON.stringify({ detail: "Forbidden" }), { status: settingsStatus });
      }
      return baseFetch(input, init);
    }),
  );

  const { Wrapper } = liveWrapper();
  const view = render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, { wrapper: Wrapper });
  const notes = await screen.findByRole("textbox", { name: "Notes" });
  expect(notes).toHaveValue("Private owner note");

  vi.useFakeTimers();
  fireEvent.change(notes, { target: { value: "unsent-after-revoke" } });
  settingsStatus = 403;
  act(() => emitChange([`refinement:${WF}`]));
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1000);
  });
  vi.useRealTimers();

  expect(await screen.findByRole("alert")).toHaveTextContent("You don't have access to these settings.");
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByDisplayValue("Private owner note")).toBeNull();
  expect(screen.queryByRole("group", { name: "Target" })).toBeNull();
  // Still visible after folding.
  fireEvent.click(screen.getByRole("region", { name: "Loop settings" }).querySelector("summary")!);
  expect(screen.getByRole("alert")).toBeVisible();
  expect(made.saves).toEqual([]);
  view.unmount();

  // 3. Switch-off while a debounced timer is pending drops the write and shows off-mode defaults.
  settingsStatus = 200;
  const madeOff = stubService(serviceDoc());
  const offView = render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, {
    wrapper: liveWrapper().Wrapper,
  });
  const linear = await screen.findByRole("textbox", { name: "Linear" });
  vi.useFakeTimers();
  fireEvent.change(linear, { target: { value: "unsent-after-off" } });
  offView.rerender(<LoopSettingsCard folder={folder({ refinement: null })} userId={USER} credentialMode="summary" />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1000);
  });
  vi.useRealTimers();
  expect(
    await screen.findByText("Refinement is not switched on yet. Edits are saved and apply automatically when it is."),
  ).toBeInTheDocument();
  expect(madeOff.saves).toEqual([]);
  offView.unmount();

  // 4. Live 401 refetch hides cached settings, credential summaries and database rows and stops pending writes.
  let authStatus = 200;
  const doc401 = serviceDoc({
    wfOverrides: { notes: { set: true, inherited_from: "workflow" } },
    texts: [{ lane: null, field: "notes", value: "Private 401 note" }],
  });
  const made401 = stubService(doc401);
  made401.credentials = {
    clis: [{ cli: "claude-code", credentials: [{ credential_id: "c1", label: "Work Claude", kind: "api_key" }], default_id: "c1", default_problem: null }],
    choices: [{ lane: "", role: "planner", cli: "claude-code", credential: { credential_id: "c1", label: "Work Claude", kind: "api_key" }, problem: null }],
    picks: [],
  };
  const base401Fetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (authStatus !== 200 && (!init?.method || init.method === "GET") && (url.includes(SAVE) || url.includes("/credentials"))) {
        return new Response(JSON.stringify({ detail: "Unauthorized" }), { status: authStatus });
      }
      return base401Fetch(input, init);
    }),
  );
  const view401 = render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, {
    wrapper: liveWrapper().Wrapper,
  });
  const notes401 = await screen.findByRole("textbox", { name: "Notes" });
  expect(notes401).toHaveValue("Private 401 note");
  expect(await screen.findByRole("group", { name: "Sign-in or key" })).toHaveTextContent("Planner Work Claude");

  vi.useFakeTimers();
  fireEvent.change(notes401, { target: { value: "unsent-after-401" } });
  authStatus = 401;
  act(() => emitChange([`refinement:${WF}`]));
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1000);
  });
  vi.useRealTimers();

  expect(await screen.findByRole("alert")).toHaveTextContent("You don't have access to these settings.");
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByDisplayValue("Private 401 note")).toBeNull();
  expect(screen.queryByText(/Work Claude/)).toBeNull();
  expect(made401.saves).toEqual([]);
  view401.unmount();

  // 5. Credentials-only 401 refetch hides cached inline credential summary without Retry.
  let cred401Status = 200;
  const madeCred401 = stubService(serviceDoc());
  madeCred401.credentials = {
    clis: [{ cli: "claude-code", credentials: [{ credential_id: "c1", label: "Work Claude", kind: "api_key" }], default_id: "c1", default_problem: null }],
    choices: [{ lane: "", role: "planner", cli: "claude-code", credential: { credential_id: "c1", label: "Work Claude", kind: "api_key" }, problem: null }],
    picks: [],
  };
  const baseCredFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (cred401Status !== 200 && String(input).includes("/credentials")) {
        return new Response(JSON.stringify({ detail: "Unauthorized" }), { status: cred401Status });
      }
      return baseCredFetch(input, init);
    }),
  );
  render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, {
    wrapper: liveWrapper().Wrapper,
  });
  expect(await screen.findByRole("group", { name: "Sign-in or key" })).toHaveTextContent("Planner Work Claude");
  cred401Status = 401;
  act(() => emitChange([`credentials:${USER}`]));
  expect(await screen.findByRole("alert")).toHaveTextContent("You don't have access to sign-in or key overrides.");
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByText(/Work Claude/)).toBeNull();
});

/** The workflow choice used to drive a single settings POST. */
function stopSettings() {
  const doc = serviceDoc();
  return { ...doc, settings: doc.settings.filter((field) => field.name === "stop_at") };
}

it("cancels a read started before a settings write refusal and requires a fresh read of that key", async () => {
  const made = stubService(stopSettings());
  const { client } = renderCard();
  const stop = await screen.findByLabelText("Stop at", { selector: "select" });
  const key = [...refinementKeys.settings(USER, WF), ""];
  let release!: (response: Response) => void;
  made.refresh = new Promise((resolve) => { release = resolve; });
  const reading = client.refetchQueries({ queryKey: key, exact: true });
  expect(client.getQueryState(key)?.fetchStatus).toBe("fetching");
  made.refusals.stop_at = { status: 401, detail: "Denied" };
  fireEvent.change(stop, { target: { value: "pr" } });
  await screen.findByText("You don't have access to these settings.");
  await act(async () => {
    release(Response.json(made.doc));
    await reading;
  });
  expect(client.getQueryState(key)).toMatchObject({ data: undefined, dataUpdatedAt: 0, status: "error", error: { status: 401 } });
  expect(keyRefusal(client, key)).toMatchObject({ status: 401 });
  const sibling = [...refinementKeys.settings(USER, WF), "mac"];
  await client.fetchQuery({ queryKey: sibling, queryFn: () => parseRefinementSettings(serviceDoc({ lane: "mac" }), "mac") });
  expect(keyRefusal(client, key)).toMatchObject({ status: 401 });
  made.refresh = null;
  delete made.refusals.stop_at;
  await act(async () => { await client.refetchQueries({ queryKey: key, exact: true }); });
  fireEvent.change(await screen.findByLabelText("Stop at", { selector: "select" }), { target: { value: "pr" } });
  await screen.findByText("Saved.");
  expect(made.saves).toHaveLength(2);
});

it.each(["away", "back"])("records a late settings write refusal while the owner is %s", async (where) => {
  const made = stubService(stopSettings());
  const view = renderCard();
  const key = [...refinementKeys.settings(USER, WF), ""];
  let release!: () => void;
  made.held = new Promise((resolve) => { release = resolve; });
  made.refusals.stop_at = { status: 404, detail: "Missing" };
  fireEvent.change(await screen.findByLabelText("Stop at", { selector: "select" }), { target: { value: "pr" } });
  await waitFor(() => expect(made.saves).toHaveLength(1));
  view.rerender(<div />);
  const card = <LoopSettingsCard folder={folder()} userId={USER} />;
  if (where === "back") {
    view.rerender(card);
    const next = await screen.findByLabelText("Stop at", { selector: "select" });
    await waitFor(() => expect(view.client.getQueryState(key)?.fetchStatus).toBe("idle"));
    fireEvent.change(next, { target: { value: "pr" } });
  }
  await act(async () => { release(); });
  expect(keyRefusal(view.client, key)).toMatchObject({ status: 404 });
  if (where === "away") {
    made.down = true;
    view.rerender(card);
    await waitFor(() => expect(view.client.getQueryState(key)?.error).toMatchObject({ status: 503 }));
  }
  await screen.findByText("Loop settings were not found.");
  expect(made.saves).toHaveLength(1);
  expect(screen.queryByLabelText("Stop at", { selector: "select" })).toBeNull();
});

it("delivers a retired client's settings write refusal to the same owner on a replacement client", async () => {
  const made = stubService(stopSettings());
  let release!: () => void;
  made.held = new Promise((resolve) => { release = resolve; });
  made.refusals.stop_at = { status: 403, detail: "Denied" };
  /** Replace the query client by changing this viewer's role. */
  const tree = (role: "admin" | "contributor") => (
    <IdentityProvider initialIdentity={{ userId: USER, displayName: "Owner", role, canReview: role === "admin" }}>
      <ViewerQueryClient>
        <LiveEventsProvider><LoopSettingsCard folder={folder()} userId={USER} /></LiveEventsProvider>
      </ViewerQueryClient>
    </IdentityProvider>
  );
  const view = render(tree("contributor"));
  const first = await screen.findByLabelText("Stop at", { selector: "select" });
  fireEvent.change(first, { target: { value: "pr" } });
  await waitFor(() => expect(made.saves).toHaveLength(1));
  view.rerender(tree("admin"));
  expect(await screen.findByLabelText("Stop at", { selector: "select" })).not.toBe(first);
  await act(async () => { release(); });
  expect(await screen.findByRole("alert")).toHaveTextContent("You don't have access to these settings.");
  expect(screen.queryByLabelText("Stop at", { selector: "select" })).toBeNull();
});

it.each([401, 403, 404] as const)("hides stale fields and drops pending edits when a save returns %i while GET stays cached", async (writeStatus) => {
  const docLive = serviceDoc({
    wfOverrides: { notes: { set: true, inherited_from: "workflow" } },
    texts: [{ lane: null, field: "notes", value: "Cached owner note" }],
  });
  const made = stubService(docLive);
  const baseFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method === "POST" && url.includes(SAVE)) {
        made.saves.push({ path: url.replace(/^.*?(\/refinement\/)/, "$1"), body: JSON.parse(String(init.body)) });
        return new Response(JSON.stringify({ detail: writeStatus === 404 ? "Not found" : "Denied" }), { status: writeStatus });
      }
      return baseFetch(input, init);
    }),
  );

  render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, { wrapper: liveWrapper().Wrapper });
  const notes = await screen.findByRole("textbox", { name: "Notes" });
  const stopAt = screen.getByRole("combobox", { name: "Stop at" });
  expect(notes).toHaveValue("Cached owner note");

  vi.useFakeTimers();
  fireEvent.change(notes, { target: { value: "pending-before-save-denied" } });
  fireEvent.change(stopAt, { target: { value: "pr" } });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1000);
  });
  vi.useRealTimers();

  const expectedText = writeStatus === 404 ? "Loop settings were not found." : "You don't have access to these settings.";
  expect(await screen.findByRole("alert")).toHaveTextContent(expectedText);
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByRole("textbox", { name: "Notes" })).toBeNull();
  expect(screen.queryByRole("combobox", { name: "Stop at" })).toBeNull();
  expect(screen.queryByDisplayValue("Cached owner note")).toBeNull();
  expect(made.saves).toEqual([{ path: `${SAVE}/stop_at`, body: { value: "pr" } }]);
});

it.each([401, 403, 404] as const)("drops stale Plugins-derived agent selection after credentials %i refetch on split and legacy rows while keeping 503 retryable", async (credErrStatus) => {
  const pluginsCredentials = {
    clis: [
      { cli: "claude-code", credentials: [{ credential_id: "c1", label: "Work Claude", kind: "api_key" }], default_id: "c1", default_problem: null },
      { cli: "codex", credentials: [{ credential_id: "c2", label: "Work Codex", kind: "api_key" }], default_id: "c2", default_problem: null },
    ],
    choices: [],
    picks: [{ plugin: "workflow-refinement", role: "builder", agent: { cli: "codex", model: "gpt-6.2-sol", effort: "high" }, credential: { credential_id: "c2", label: "Work Codex", kind: "api_key" }, problem: null }],
  };

  // 1. Split AgentSettingsRows: all-default starts on Plugins codex, drops back to default claude after 401/403/404.
  let status = 200;
  const madeSplit = stubService(serviceDoc());
  madeSplit.credentials = pluginsCredentials;
  const baseSplit = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (status !== 200 && String(input).includes("/credentials")) {
        return new Response(JSON.stringify({ detail: "Refused" }), { status });
      }
      return baseSplit(input, init);
    }),
  );
  const splitView = render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, { wrapper: liveWrapper().Wrapper });
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("codex"));
  expect(screen.getByRole("button", { name: /^Model:/ })).toHaveTextContent("gpt-6.2-sol");

  status = credErrStatus;
  act(() => emitChange([`credentials:${USER}`]));
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Agent CLI" })).toHaveValue("claude"));
  expect(screen.getByRole("button", { name: /^Model:/ })).toHaveTextContent("claude-opus-5-5");
  if (credErrStatus === 404) {
    expect(screen.queryByRole("group", { name: "Sign-in or key" })).toBeNull();
  } else {
    expect(screen.getByRole("alert")).toHaveTextContent("You don't have access to sign-in or key overrides.");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  }
  splitView.unmount();

  // 2. Legacy WorkflowAgentRows: default starts on Plugins codex, drops back to claude after 401/403/404; 503 stays retryable.
  status = 200;
  const legacyDoc: RawSettingsDoc = {
    format: 1,
    settings: [
      rec("agent", "agent", {
        label: "Agent",
        value: { cli: "claude", model: "claude-opus-5-5", effort: "high" },
        set: true,
        inherited_from: "default",
        choices: CLI_CHOICES,
      }),
    ],
    setting_texts: [],
    setting_defaults: [],
  };
  const madeLegacy = stubService(legacyDoc);
  madeLegacy.credentials = pluginsCredentials;
  const baseLegacy = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (status !== 200 && String(input).includes("/credentials")) {
        return new Response(JSON.stringify({ detail: "Refused" }), { status });
      }
      return baseLegacy(input, init);
    }),
  );
  const legacyView = render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, { wrapper: liveWrapper().Wrapper });
  await waitFor(() => expect(screen.getByLabelText("Harness")).toHaveValue("codex"));

  status = 503;
  act(() => emitChange([`credentials:${USER}`]));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your sign-ins and keys.");
  expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();

  status = credErrStatus;
  act(() => emitChange([`credentials:${USER}`]));
  await waitFor(() => expect(screen.getByLabelText("Harness")).toHaveValue("claude"));
  if (credErrStatus === 404) {
    expect(screen.queryByRole("group", { name: "Sign-in or key" })).toBeNull();
  } else {
    expect(screen.getByRole("alert")).toHaveTextContent("You don't have access to sign-in or key overrides.");
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  }
  legacyView.unmount();
});

it("keeps 403 access refusals latched across a later 503 refetch until a 200 read succeeds", async () => {
  let settingsStatus = 200;
  let credStatus = 200;
  let dbStatus = 200;
  let settings503 = 0;
  let cred503 = 0;
  let db503 = 0;
  const made = stubService(
    serviceDoc({
      wfOverrides: { notes: { set: true, inherited_from: "workflow" } },
      texts: [{ lane: null, field: "notes", value: "Latched private note" }],
    }),
  );
  made.credentials = {
    clis: [{ cli: "claude-code", credentials: [{ credential_id: "c1", label: "Work Claude", kind: "api_key" }], default_id: "c1", default_problem: null }],
    choices: [{ lane: "", role: "planner", cli: "claude-code", credential: { credential_id: "c1", label: "Work Claude", kind: "api_key" }, problem: null }],
    picks: [],
  };
  const baseFetch = globalThis.fetch;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes(SAVE) && (!init?.method || init.method === "GET") && settingsStatus !== 200) {
        if (settingsStatus === 503) settings503 += 1;
        return new Response(JSON.stringify({ detail: "Err" }), { status: settingsStatus });
      }
      if (url.includes("/credentials") && credStatus !== 200) {
        if (credStatus === 503) cred503 += 1;
        return new Response(JSON.stringify({ detail: "Err" }), { status: credStatus });
      }
      if (url.endsWith("/database") && dbStatus !== 200) {
        if (dbStatus === 503) db503 += 1;
        return new Response(JSON.stringify({ detail: "Err" }), { status: dbStatus });
      }
      if (url.endsWith("/database")) {
        return new Response(
          JSON.stringify({
            is_set: true,
            connections: [{ lane: "", host: "secret.db.internal", port: 5432, database: "board", login: "reader", tailnet_id: null, ca_certificate: null, saved_at: "2026-12-26T00:00:00Z" }],
          }),
          { status: 200 },
        );
      }
      return baseFetch(input, init);
    }),
  );

  const { Wrapper, client } = liveWrapper();
  render(<LoopSettingsCard folder={folder()} userId={USER} credentialMode="summary" />, { wrapper: Wrapper });
  expect(await screen.findByDisplayValue("Latched private note")).toBeInTheDocument();
  expect(await screen.findByText(/Work Claude/)).toBeInTheDocument();
  expect(await screen.findByText(/secret\.db\.internal/)).toBeInTheDocument();

  // 1. Credentials & Database hit 403, then wait for later 503 refetches to settle before asserting rows stay masked.
  credStatus = 403;
  dbStatus = 403;
  act(() => emitChange([`credentials:${USER}`, `trace_folder:${WF}`]));
  await waitFor(() => expect(screen.queryByText(/Work Claude/)).toBeNull());
  await waitFor(() => expect(screen.queryByText(/secret\.db\.internal/)).toBeNull());

  credStatus = 503;
  dbStatus = 503;
  act(() => emitChange([`credentials:${USER}`, `trace_folder:${WF}`]));
  await waitFor(() => expect(cred503).toBe(1));
  await waitFor(() => expect(db503).toBe(1));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.getByText("You don't have access to sign-in or key overrides.")).toBeInTheDocument();
  expect(screen.getByText("You don't have access to this database.")).toBeInTheDocument();
  expect(screen.queryByText(/Work Claude/)).toBeNull();
  expect(screen.queryByText(/secret\.db\.internal/)).toBeNull();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();

  // 2. Settings hits 403, then wait for a later 503 refetch to settle before asserting cached note stays hidden.
  settingsStatus = 403;
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(screen.queryByDisplayValue("Latched private note")).toBeNull());

  settingsStatus = 503;
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(settings503).toBe(1));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(screen.getByRole("alert")).toHaveTextContent("You don't have access to these settings.");
  expect(screen.queryByDisplayValue("Latched private note")).toBeNull();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();

  // 3. A real 200 read lifts the latched refusals cleanly.
  settingsStatus = 200;
  credStatus = 200;
  dbStatus = 200;
  act(() => emitChange([`refinement:${WF}`, `credentials:${USER}`, `trace_folder:${WF}`]));
  expect(await screen.findByDisplayValue("Latched private note")).toBeInTheDocument();
  expect(await screen.findByText(/Work Claude/)).toBeInTheDocument();
  expect(await screen.findByText(/secret\.db\.internal/)).toBeInTheDocument();
});

it("links a setting refused for spent credit, saved or handed over, to the balance", async () => {
  const made = stubService(serviceDoc({ wfOverrides: { master_start: { value: "button" } } }));
  made.refusals.master_start = { status: 402, detail: CREDIT_REFUSAL };
  renderCard();
  await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Master starts" }), "auto");
  const saved = await screen.findByRole("alert");
  expect(saved).toHaveTextContent(/^Not saved: /);
  expectUsageLink(saved);
  cleanup();
  render(<StagedLeftNotice item={{ lane: "", name: "master_start", value: "auto", reason: CREDIT_REFUSAL }} clearing={false} onClear={() => {}} />);
  expectUsageLink(screen.getByRole("alert"));
});
