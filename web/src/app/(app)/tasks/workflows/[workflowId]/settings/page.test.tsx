import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import WorkflowSettingsPage from "./page";

const OWNER = identityStore.PRESETS.contributor.userId;
const READER = "someone-else";
const WF = "f0000000-0000-4000-8000-000000000001";
const SAVE = `/refinement/workflows/${WF}/settings`;
const CREDS = `/refinement/workflows/${WF}/credentials`;
const PYTHON_EDGE_WS = /^[\p{White_Space}\u001c-\u001f]+|[\p{White_Space}\u001c-\u001f]+$/gu;
const CONTROL = /[\u0000-\u001f\u007f\ufeff]/;
const AGENT_CHOICES = [
  {
    value: "claude",
    label: "Claude Code",
    models: [{ value: "claude-opus-5-5", efforts: ["low", "medium", "high"] }],
  },
];

/** Build one synthetic setting record matching the service wire shape. */
function setting(name: string, type: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF,
    lane: null,
    name,
    type,
    label: `Label ${name}`,
    help: `Help ${name}.`,
    choices: null,
    value: null,
    set: false,
    inherited_from: "default",
    withheld: null,
    ...over,
  };
}

/** Mirror `clean_lane` normalization and ASCII/BOM checks for synthetic API responses. */
function cleanLane(raw: string): string | null {
  const lane = raw.replace(PYTHON_EDGE_WS, "");
  if (!lane || CONTROL.test(lane)) return null;
  if (lane === "." || lane === ".." || lane.includes("/") || lane.includes("\\")) return null;
  if (new TextEncoder().encode(lane).length > 255) return null;
  return lane;
}

/** Build the synthetic workflow settings rows for one scope. */
function workflowRows(withAgent = false) {
  const base = [
    setting("hide_off", "choice", {
      value: "off",
      set: true,
      inherited_from: "workflow",
      choices: [{ value: "off", label: "Shown" }],
    }),
    setting("helpers", "number", { value: 2, set: true, inherited_from: "workflow" }),
    setting("notes", "long_text", { set: true, inherited_from: "workflow" }),
    setting("brief", "long_text", { set: true, inherited_from: "default" }),
  ];
  if (!withAgent) return base;
  return [
    setting("cli", "choice", {
      label: "Agent CLI",
      choices: AGENT_CHOICES,
      value: "claude",
      set: true,
      inherited_from: "workflow",
    }),
    setting("model", "model", {
      label: "Model",
      value: "claude-opus-5-5",
      set: true,
      inherited_from: "workflow",
    }),
    setting("effort", "effort", {
      label: "Effort",
      value: "medium",
      set: true,
      inherited_from: "workflow",
    }),
    ...base,
  ];
}

/** Build the synthetic lane settings rows for canonical *lane*. */
function laneRows(lane: string, helpers = 2, helpersFrom = "workflow", withAgent = false) {
  const base = [
    setting("helpers", "number", { lane, value: helpers, set: true, inherited_from: helpersFrom }),
    setting("notes", "long_text", { lane, set: true, inherited_from: "workflow" }),
    setting("brief", "long_text", { lane, set: true, inherited_from: "default" }),
  ];
  if (!withAgent) return base;
  return [
    setting("cli", "choice", {
      lane,
      label: "Agent CLI",
      choices: AGENT_CHOICES,
      value: "claude",
      set: false,
      inherited_from: "workflow",
    }),
    setting("model", "model", {
      lane,
      label: "Model",
      value: "claude-opus-5-5",
      set: false,
      inherited_from: "workflow",
    }),
    setting("effort", "effort", {
      lane,
      label: "Effort",
      value: "medium",
      set: false,
      inherited_from: "workflow",
    }),
    ...base,
  ];
}

/** Stub `/refinement/` fetches with synthetic settings and recorded reads/saves. */
function installService({ owned = true, withAgent = false } = {}) {
  const made = {
    reads: [] as string[],
    credReads: [] as string[],
    saves: [] as { path: string; body: unknown }[],
    laneHelpers: 2,
    laneHelpersFrom: "workflow",
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = String(input);
    const marker = raw.indexOf("/refinement/");
    if (marker === -1) throw new Error(`unexpected fetch ${raw}`);
    const path = raw.slice(marker);
    if (path.endsWith("/database")) {
      return Response.json({ is_set: false, connections: owned ? [] : null });
    }
    if (path === CREDS || path.startsWith(`${CREDS}?`)) {
      made.credReads.push(path);
      return Response.json({ clis: [], choices: [], picks: [] });
    }
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body)) as { value: string; lane?: string | null };
      made.saves.push({ path, body });
      if (path.endsWith("/helpers") && body.lane) {
        made.laneHelpers = Number(body.value);
        made.laneHelpersFrom = "lane";
      }
      return Response.json({ format: 1, settings: [], setting_texts: [], setting_defaults: [] });
    }
    made.reads.push(path);
    const query = path.includes("?") ? path.slice(path.indexOf("?") + 1) : "";
    const params = new URLSearchParams(query);
    const lanes = params.getAll("lane");
    if (lanes.length > 1) return Response.json({ detail: "repeated lane" }, { status: 422 });
    const rawLane = lanes[0] ?? "";
    const defaults = owned ? [{ workflow: WF, field: "brief", value: "Synthetic default brief." }] : [];
    if (!rawLane) {
      return Response.json({
        format: 1,
        settings: workflowRows(withAgent),
        setting_texts: [{ workflow: WF, lane: null, field: "notes", value: "Synthetic workflow note." }],
        setting_defaults: defaults,
      });
    }
    const lane = cleanLane(rawLane);
    if (!lane) return Response.json({ detail: "must be printable text and not empty" }, { status: 422 });
    return Response.json({
      format: 1,
      settings: [...workflowRows(withAgent), ...laneRows(lane, made.laneHelpers, made.laneHelpersFrom, withAgent)],
      setting_texts: [
        { workflow: WF, lane: null, field: "notes", value: "Synthetic workflow note." },
        { workflow: WF, lane, field: "notes", value: "Synthetic lane note." },
      ],
      setting_defaults: defaults,
    });
  }));
  return made;
}

/** Stub the workflow folder read with *owner* and optional *refinement* links. */
function installFolder(
  owner = OWNER,
  refinement: tracesApi.TraceFolderDetail["refinement"] = { repository: null },
) {
  return vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF,
    owner_id: owner,
    name: "Refactors",
    created_at: "2026-12-04T10:00:00Z",
    groups: [],
    refinement,
  });
}

/** Render the standalone async page component inside the live stream wrapper. */
async function renderRoute(searchParams: { lane?: string | string[] }, workflowId = WF) {
  const { client, Wrapper } = liveWrapper();
  const element = await WorkflowSettingsPage({
    params: Promise.resolve({ workflowId }),
    searchParams: Promise.resolve(searchParams),
  });
  return { ...render(element, { wrapper: Wrapper }), client };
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

it.each([
  ["omitted", {}],
  ["empty", { lane: "" }],
])("keeps %s lane on workflow scope without a lane query", async (_label, searchParams) => {
  installFolder();
  const made = installService();
  await renderRoute(searchParams);

  const helpers = within(await screen.findByRole("group", { name: "Label helpers" }));
  expect(helpers.getByRole("textbox")).toHaveValue("2");
  expect(screen.getByRole("region", { name: "Loop settings" })).toBeInTheDocument();
  expect(screen.queryByText("None linked for this lane.")).toBeNull();
  expect(screen.queryByRole("link", { name: "Workflow's settings" })).toBeNull();
  expect(screen.queryByRole("group", { name: "Label hide_off" })).toBeNull();
  expect(made.reads).toEqual([SAVE]);
  expect(made.saves).toEqual([]);
});

it("loads and saves the canonical lane for a single padded valid name", async () => {
  installFolder();
  const made = installService();
  await renderRoute({ lane: "  control plane  " });

  const helpers = within(await screen.findByRole("group", { name: "Label helpers" }));
  const box = helpers.getByRole("textbox");
  expect(screen.getByRole("region", { name: "Loop settings for control plane" })).toBeInTheDocument();
  expect(screen.getByText("None linked for this lane.")).toBeInTheDocument();
  expect(box).toHaveAttribute("placeholder", "Same as Refactors: 2");
  expect(within(screen.getByRole("group", { name: "Label notes" })).getByRole("textbox")).toHaveAttribute(
    "placeholder",
    "Same as Refactors: Synthetic workflow note.",
  );
  expect(within(screen.getByRole("group", { name: "Label brief" })).getByRole("textbox")).toHaveAttribute(
    "placeholder",
    "Synthetic default brief.",
  );
  expect(made.reads).toEqual([`${SAVE}?lane=control%20plane`]);

  vi.useFakeTimers();
  fireEvent.change(box, { target: { value: "4" } });
  await act(async () => {
    vi.advanceTimersByTime(600);
  });
  vi.useRealTimers();

  await waitFor(() =>
    expect(made.saves).toEqual([{ path: `${SAVE}/helpers`, body: { value: "4", lane: "control plane" } }]),
  );
  await waitFor(() => expect(box).toHaveValue("4"));
  expect(await screen.findByRole("status")).toHaveTextContent("Saved.");
});

it("updates the shared settings page at an uppercase workflow link after ready", async () => {
  const readFolder = installFolder(READER);
  const made = installService({ owned: false });
  const lane = "Ops%2FMac";
  const subject = "trace_folder:" + WF;
  const { client } = await renderRoute({ lane }, WF.toUpperCase());
  const card = await screen.findByRole("region", { name: "Loop settings for " + lane });
  expect(await within(card).findByText("Synthetic workflow note.")).toBeInTheDocument();
  await act(async () => markReady([subject, "refinement:" + WF]));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  const before = readFolder.mock.calls.length;
  await act(async () => emitChange(["trace_folder:f0000000-0000-4000-8000-000000000099"]));
  expect(readFolder).toHaveBeenCalledTimes(before);
  await act(async () => emitChange([subject]));
  expect(readFolder).toHaveBeenCalledTimes(before + 1);
  expect(readFolder).toHaveBeenLastCalledWith(WF, expect.any(AbortSignal));
  expect(made.reads).toContain(SAVE + "?lane=Ops%252FMac");
  expect(within(card).queryByRole("textbox")).toBeNull();
});

it("keeps a shared reader read-only on a padded valid lane", async () => {
  installFolder(READER);
  const made = installService({ owned: false });
  await renderRoute({ lane: "  control plane  " });

  expect(within(await screen.findByRole("group", { name: "Label helpers" })).getByText("2")).toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Loop settings for control plane" })).toBeInTheDocument();
  expect(screen.getByText("None linked for this lane.")).toBeInTheDocument();
  expect(
    within(screen.getByRole("group", { name: "Label notes" })).getByText("Synthetic workflow note."),
  ).toBeInTheDocument();
  expect(within(screen.getByRole("group", { name: "Label brief" })).getByText("Default")).toBeInTheDocument();
  expect(screen.queryByText("Synthetic default brief.")).toBeNull();
  expect([screen.queryAllByRole("textbox"), screen.queryAllByRole("combobox")]).toEqual([[], []]);
  expect(screen.queryAllByRole("button")).toEqual([]);
  expect(streamSubjects()).not.toContain(`refinement_models:${READER}`);
  expect(streamSubjects()).not.toContain(`refinement_models:${OWNER}`);
  expect(made.reads).toEqual([`${SAVE}?lane=control%20plane`]);
  expect(made.saves).toEqual([]);
});

it.each([
  ["repeated different", ["alpha", "beta"]],
  ["repeated same", ["alpha", "alpha"]],
  ["repeated empty and named", ["", "alpha"]],
  ["ascii spaces", "   "],
  ["tabs and newlines", "\t\r\n"],
  ["nbsp", "\u00a0"],
  ["next line", "\u0085"],
  ["file separator", "\u001c"],
  ["unit separator", "\u001f"],
])("renders the invalid page without opening the editor for %s", async (_label, lane) => {
  const folder = installFolder();
  const made = installService();
  await renderRoute({ lane });

  expect(screen.getByRole("alert")).toHaveTextContent("This page was not found.");
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(screen.queryByRole("region", { name: /Loop settings/ })).toBeNull();
  expect(folder).not.toHaveBeenCalled();
  expect(made.reads).toEqual([]);
  expect(made.saves).toEqual([]);
});

it.each([
  ["internal spaces", "control plane", "control plane", "control%20plane"],
  ["literal percent sequence", "a%2Fb", "a%2Fb", "a%252Fb"],
  ["plus sign", "a+b", "a+b", "a%2Bb"],
  ["unicode", "café", "café", "caf%C3%A9"],
  ["python next-line padding", "\u0085mac\u0085", "mac", "mac"],
  ["python separator padding", "\u001cmac\u001c", "mac", "mac"],
])("preserves %s as canonical lane %s without a second decode", async (_label, raw, canonical, encoded) => {
  installFolder();
  const made = installService();
  await renderRoute({ lane: raw });

  expect(await screen.findByRole("group", { name: "Label helpers" })).toBeInTheDocument();
  expect(screen.getByRole("region", { name: `Loop settings for ${canonical}` })).toBeInTheDocument();
  expect(screen.getByText("None linked for this lane.")).toBeInTheDocument();
  expect(screen.getByRole("group", { name: "Label notes" })).toBeInTheDocument();
  expect(screen.getByRole("group", { name: "Label brief" })).toBeInTheDocument();
  expect(made.reads).toEqual([`${SAVE}?lane=${encoded}`]);
});

it.each([
  ["solo BOM", "\ufeff", "%EF%BB%BF"],
  ["BOM-padded name", "\ufeffmac\ufeff", "%EF%BB%BFmac%EF%BB%BF"],
])("leaves %s on lane scope for the API to refuse instead of stripping it", async (_label, raw, encoded) => {
  installFolder();
  const made = installService();
  await renderRoute({ lane: raw });

  expect(await screen.findByRole("alert")).toHaveTextContent("Refinement is unavailable. Try again later.");
  expect(screen.getByRole("region")).toHaveAttribute("aria-label", `Loop settings for ${raw}`);
  expect(screen.getByText("None linked for this lane.")).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Label helpers" })).toBeNull();
  expect(made.reads).toEqual([`${SAVE}?lane=${encoded}`]);
  expect(made.saves).toEqual([]);
});

it("uses the trimmed lane override or inherits the workflow repository", async () => {
  const refinement: tracesApi.TraceFolderDetail["refinement"] = {
    repository: {
      full_name: "org/wf-repo",
      folder: "wf",
      linked_at: "2026-12-26T00:00:00Z",
      source_id: "src-wf",
    },
    lane_repositories: new Map([
      [
        "control plane",
        {
          full_name: "org/lane-repo",
          folder: "skills",
          linked_at: "2026-12-26T00:00:00Z",
          source_id: "src-lane",
        },
      ],
    ]),
  };
  installFolder(OWNER, refinement);
  const made = installService();
  await renderRoute({ lane: "  control plane  " });

  expect(await screen.findByRole("region", { name: "Loop settings for control plane" })).toBeInTheDocument();
  expect(screen.getByText("org/lane-repo · skills")).toBeInTheDocument();
  expect(screen.queryByText("None linked for this lane.")).toBeNull();
  expect(screen.queryByText(/org\/wf-repo/)).toBeNull();
  expect(screen.getByRole("button", { name: "Change" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Unlink" })).toBeInTheDocument();
  expect(made.reads).toEqual([`${SAVE}?lane=control%20plane`]);

  cleanup();
  installFolder(OWNER, refinement);
  const unlinked = installService();
  await renderRoute({ lane: "  other lane  " });

  expect(await screen.findByRole("region", { name: "Loop settings for other lane" })).toBeInTheDocument();
  expect(screen.getByText("org/wf-repo · wf")).toBeInTheDocument();
  expect(screen.getByText("Inherited from workflow")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Unlink" })).toBeNull();
  expect(screen.queryByText(/org\/lane-repo/)).toBeNull();
  expect(unlinked.reads).toEqual([`${SAVE}?lane=other%20lane`]);
});

it("keeps inherited CLI settings and credentials reads on the canonical trimmed lane", async () => {
  installFolder();
  const made = installService({ withAgent: true });
  await renderRoute({ lane: "  control plane  " });

  const cli = await screen.findByRole("combobox", { name: "Agent CLI" });
  expect(screen.getByRole("region", { name: "Loop settings for control plane" })).toBeInTheDocument();
  expect(cli).toHaveValue("");
  expect(within(cli).getByRole("option", { name: "Same as Refactors: Claude Code" })).toBeInTheDocument();
  const model = screen.getByRole("button", { name: "Model: Same as Refactors: claude-opus-5-5" });
  fireEvent.click(model);
  expect(screen.getByRole("option", { name: "Same as Refactors: claude-opus-5-5" })).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Effort" })).toHaveValue("");
  expect(within(screen.getByRole("combobox", { name: "Effort" })).getByRole("option", { name: "Same as Refactors: medium" })).toBeInTheDocument();
  await waitFor(() => expect(made.credReads).toEqual([`${CREDS}?lane=control%20plane`]));
  expect(made.reads).toEqual([`${SAVE}?lane=control%20plane`]);
  expect(made.saves).toEqual([]);
});

it("loads standalone workflow and lane settings cleanly when refinement is off, saving owner edits and keeping shared readers read-only", async () => {
  const staged = new Map<string, { lane: string; name: string; value: string; saved_at: string }>();
  const puts: { path: string; body: unknown }[] = [];
  const reads: string[] = [];
  let shared = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = String(input);
    const path = raw.slice(raw.indexOf("/refinement/"));
    if (path.endsWith("/database")) return Response.json({ is_set: false, connections: shared ? null : [] });
    if (path.includes("/credentials")) {
      reads.push(path);
      return Response.json({ clis: [], choices: [], picks: [] });
    }
    if (path.includes("/staged-settings/") && init?.method === "PUT") {
      const name = path.slice(path.lastIndexOf("/") + 1);
      const body = JSON.parse(String(init.body ?? "{}")) as { value: string | null; lane?: string | null };
      puts.push({ path, body });
      const lane = body.lane ?? "";
      staged.set(`${lane}\0${name}`, { lane, name, value: String(body.value ?? ""), saved_at: "2026-12-28T12:00:00Z" });
      return Response.json({ settings: Array.from(staged.values()) });
    }
    if (path.includes("/staged-settings")) {
      reads.push(path);
      return Response.json({ settings: Array.from(staged.values()) });
    }
    throw new Error(`unexpected off-mode fetch ${path}`);
  }));

  // 1. Owner workflow standalone /settings starts open and saves Linear without 404.
  installFolder(OWNER, null);
  await renderRoute({});
  const card = await screen.findByRole("region", { name: "Loop settings" });
  expect(card.querySelector("details")).toHaveAttribute("open");
  expect(screen.queryByText("This page was not found.")).toBeNull();
  const linear = within(within(card).getByRole("group", { name: "Linear" })).getByRole("textbox");
  fireEvent.change(linear, { target: { value: "STA-1777" } });
  await waitFor(() => expect(puts).toContainEqual({ path: `/refinement/workflows/${WF}/staged-settings/linear`, body: { value: "STA-1777" } }));

  // 2. Owner lane standalone /settings?lane=mac opens and inherits workflow staged Linear.
  cleanup();
  installFolder(OWNER, null);
  await renderRoute({ lane: "mac" });
  const laneCard = await screen.findByRole("region", { name: "Loop settings for mac" });
  expect(laneCard.querySelector("details")).toHaveAttribute("open");
  await waitFor(() =>
    expect(within(within(laneCard).getByRole("group", { name: "Linear" })).getByRole("textbox")).toHaveAttribute(
      "placeholder",
      "Same as Refactors: STA-1777",
    ),
  );

  // 3. Shared reader standalone /settings?lane=mac stays read-only with zero /staged-settings or /credentials calls.
  cleanup();
  shared = true;
  reads.length = 0;
  installFolder(READER, null);
  await renderRoute({ lane: "mac" });
  const sharedCard = await screen.findByRole("region", { name: "Loop settings for mac" });
  expect(sharedCard.querySelector("details")).toHaveAttribute("open");
  expect(within(sharedCard).queryAllByRole("textbox")).toEqual([]);
  expect(within(sharedCard).queryAllByRole("combobox")).toEqual([]);
  expect(reads).toEqual([]);
});
