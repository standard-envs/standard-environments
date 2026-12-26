import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowSettingsView } from "./workflow-settings";

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const SAVE = `/refinement/workflows/${WF}/settings`;

/** A setting's record with every field the record format requires; the words are made up. */
function setting(name: string, type: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, lane: null, name, type, label: `Label ${name}`, help: `Help ${name}.`, placeholder: null,
    choices: null, value: null, set: false, inherited_from: "default", withheld: null, ...over,
  };
}

/** A choice setting between "now" and "later", saved by the workflow as *value*. */
function when(value: string, over: Record<string, unknown> = {}) {
  return setting("when", "choice", {
    value, set: true, inherited_from: "workflow",
    choices: [{ value: "now", label: "Now" }, { value: "later", label: "Later" }], ...over,
  });
}

/** Three separate agent records (cli, model, effort) matching STA-1614. */
function agentTrio(over: { cli?: string; model?: string; effort?: string; lane?: string | null; level?: string } = {}) {
  const lane = over.lane ?? null;
  const level = over.level ?? "workflow";
  return [
    setting("cli", "choice", {
      lane,
      label: "Agent CLI",
      value: over.cli ?? "cli-a",
      set: true,
      inherited_from: level,
      choices: [
        {
          value: "cli-a", label: "CLI A",
          models: [{ value: "model-a1", efforts: ["low", "high"] }, { value: "model-a2", efforts: ["low"] }],
        },
        { value: "cli-b", label: "CLI B", models: [{ value: "model-b1", efforts: ["low"] }] },
      ],
    }),
    setting("model", "model", { lane, label: "Model", value: over.model ?? "model-a1", set: true, inherited_from: level }),
    setting("effort", "effort", { lane, label: "Effort", value: over.effort ?? "high", set: Boolean(over.effort ?? "high"), inherited_from: level }),
  ];
}

/** Stand in for the app's settings routes: what a read answers and each save sent. */
function service(settings: ReturnType<typeof setting>[], texts: unknown[] = []) {
  const made = {
    settings,
    texts,
    reads: [] as string[],
    saves: [] as { path: string; body: unknown }[],
    refusal: null as { status: number; detail: string } | null,
    down: false,
    held: null as Promise<void> | null,
    database: { is_set: false, connections: [] as never[] | null },
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (!path.startsWith("/refinement/")) throw new Error(`unexpected fetch ${String(input)}`);
    if (path.endsWith("/database")) return new Response(JSON.stringify(made.database));
    if (path.includes("/credentials")) return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
    if (init?.method === "POST") {
      made.saves.push({ path, body: JSON.parse(String(init.body)) });
      await made.held;
      const { refusal } = made;
      if (refusal) return new Response(JSON.stringify({ detail: refusal.detail }), { status: refusal.status });
    } else {
      made.reads.push(path);
    }
    if (made.down) return new Response("{}", { status: 503 });
    return new Response(JSON.stringify({ format: 1, settings: made.settings, setting_texts: made.texts }));
  }));
  return made;
}

/** The app's own read of the workflow. */
function app({ owner = USER, setUp = true } = {}) {
  return vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: owner, name: "Refactors", created_at: "2026-12-04T10:00:00Z", groups: [],
    refinement: setUp ? { repository: null } : null,
  });
}

/** Mount the page inside the tab's live stream. */
function renderPage(lane?: string) {
  const { Wrapper } = liveWrapper();
  return render(<WorkflowSettingsView workflowId={WF} lane={lane} />, { wrapper: Wrapper });
}

/** One setting's row, by its label. */
async function field(name: string) {
  return within(await screen.findByRole("group", { name: `Label ${name}` }));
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

it("scrolls in itself, as the app shell clips what overflows", async () => {
  app();
  service([setting("example_limit", "number")]);
  const { container } = renderPage();
  await field("example_limit");
  expect(container.firstElementChild).toHaveClass("h-full", "overflow-y-auto");
});

it("draws a number setting it has never heard of, and auto-saves it after 600 ms", async () => {
  app();
  const made = service([setting("example_limit", "number", { value: 3, set: true, inherited_from: "workflow" })]);
  renderPage();

  const box = (await field("example_limit")).getByRole("textbox");
  expect(box).toHaveValue("3");

  vi.useFakeTimers();
  fireEvent.change(box, { target: { value: "12" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });

  expect(made.saves).toEqual([{ path: `${SAVE}/example_limit`, body: { value: "12" } }]);
  expect(made.reads[0]).toBe(SAVE);
});

it("shows what a lane inherits, saves its own, and clears back to the workflow's by emptying the box", async () => {
  app();
  const inherited = [
    when("later"),
    setting("helpers", "number", { value: 2, set: true, inherited_from: "workflow" }),
    setting("notes", "long_text", { set: true, inherited_from: "workflow" }),
  ];
  const onLane = (helpers: number, level: string) => [
    ...inherited,
    when("later", { lane: "a&b" }),
    setting("helpers", "number", { lane: "a&b", value: helpers, set: true, inherited_from: level }),
    setting("notes", "long_text", { lane: "a&b", set: true, inherited_from: "workflow" }),
  ];
  const made = service(onLane(2, "workflow"), [{ workflow: WF, lane: null, field: "notes", value: "Mind the retry." }]);
  renderPage("a&b");

  const helpers = await field("helpers");
  const box = helpers.getByRole("textbox");
  expect([box.getAttribute("placeholder"), (box as HTMLInputElement).value]).toEqual(["Same as Refactors: 2", ""]);
  const choice = (await field("when")).getByRole("combobox") as HTMLSelectElement;
  expect([choice.value, choice.options[0].textContent]).toEqual(["", "Same as Refactors: Later"]);
  expect((await field("notes")).getByRole("textbox")).toHaveAttribute(
    "placeholder",
    "Same as Refactors: Mind the retry.",
  );
  expect(made.reads).toEqual([`${SAVE}?lane=a%26b`]);

  vi.useFakeTimers();
  made.settings = onLane(4, "lane");
  fireEvent.change(box, { target: { value: "4" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });

  made.settings = onLane(2, "workflow");
  fireEvent.change(box, { target: { value: "" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });

  expect(made.saves).toEqual([
    { path: `${SAVE}/helpers`, body: { value: "4", lane: "a&b" } },
    { path: `${SAVE}/helpers`, body: { value: "", lane: "a&b" } },
  ]);
});

it("sends the older of two changes first, and the newer only once it is answered", async () => {
  app();
  const made = service([setting("helpers", "number", { value: 1, set: true, inherited_from: "workflow" })]);
  let answer = () => {};
  made.held = new Promise<void>((resolve) => { answer = resolve; });
  renderPage();

  const box = (await field("helpers")).getByRole("textbox");
  vi.useFakeTimers();

  fireEvent.change(box, { target: { value: "4" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });
  expect(made.saves).toHaveLength(1);

  fireEvent.change(box, { target: { value: "5" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });
  expect(made.saves).toHaveLength(1);

  made.held = null;
  await act(async () => {
    answer();
    await vi.advanceTimersByTimeAsync(0);
  });

  expect(made.saves.map((save) => save.body)).toEqual([{ value: "4" }, { value: "5" }]);
});

it("shows the service's sentence for a refused value and keeps what was typed", async () => {
  app();
  const made = service([setting("helpers", "number", { value: 1, set: true, inherited_from: "workflow" })]);
  made.refusal = { status: 422, detail: "Give a whole number." };
  renderPage();

  const box = (await field("helpers")).getByRole("textbox");
  vi.useFakeTimers();

  fireEvent.change(box, { target: { value: "lots" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });

  expect(screen.getByRole("alert")).toHaveTextContent("Not saved: Give a whole number.");
  expect(box).toHaveValue("lots");
  expect(screen.queryByText("Saved.")).toBeNull();
});

it("keeps what is being typed when a notice brings a change from elsewhere", async () => {
  const user = userEvent.setup();
  app();
  const made = service([setting("helpers", "number", { value: 1, set: true, inherited_from: "workflow" }), when("now")]);
  renderPage();
  const box = (await field("helpers")).getByRole("textbox");
  await user.clear(box);
  await user.type(box, "7");

  made.settings = [setting("helpers", "number", { value: 9, set: true, inherited_from: "workflow" }), when("later")];
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));

  const choice = (await field("when")).getByRole("combobox");
  await waitFor(() => expect(choice).toHaveValue("later"));
  expect(box).toHaveValue("7");
});

it("shows a text that is not sent as set, and Replace opens an editable box that auto-saves", async () => {
  app();
  const made = service([
    setting("brief", "long_text", {
      set: true, inherited_from: "workflow", withheld: { code: "made_up", summary: "This text is not shown here." },
    }),
  ]);
  renderPage();

  const brief = await field("brief");
  expect(brief.getByText("This text is not shown here.")).toBeInTheDocument();
  expect(brief.queryByRole("textbox")).toBeNull();

  vi.useFakeTimers();
  fireEvent.click(brief.getByRole("button", { name: "Replace" }));
  const box = brief.getByRole("textbox");
  expect(box).toHaveValue("");
  expect(made.saves).toEqual([]);

  fireEvent.change(box, { target: { value: "Look at the tests." } });
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });

  expect(made.saves).toEqual([{ path: `${SAVE}/brief`, body: { value: "Look at the tests." } }]);
});

it("drops an effort the newly picked model does not take", async () => {
  const user = userEvent.setup();
  app();
  const made = service(agentTrio());
  renderPage();

  await user.selectOptions(await screen.findByRole("combobox", { name: "Model" }), "model-a2");

  await waitFor(() => expect(made.saves).toEqual([
    { path: `${SAVE}/model`, body: { value: "model-a2" } },
    { path: `${SAVE}/effort`, body: { value: "" } },
  ]));
});

it("saves a new effort on its own without resending CLI or model", async () => {
  const user = userEvent.setup();
  app();
  const made = service(agentTrio());
  renderPage();

  await user.selectOptions(await screen.findByRole("combobox", { name: "Effort" }), "low");

  await waitFor(() => expect(made.saves).toEqual([
    { path: `${SAVE}/effort`, body: { value: "low" } },
  ]));
});

it("gives someone it is shared with the values, inline help, and no controls", async () => {
  app({ owner: "someone-else" });
  const made = service(
    [
      ...agentTrio(),
      when("later"),
      setting("helpers", "number", { value: 2, set: true, inherited_from: "workflow" }),
      setting("notes", "long_text", { set: true, inherited_from: "workflow" }),
      setting("rules", "long_text"),
    ],
    [{ workflow: WF, lane: null, field: "notes", value: "Mind the retry." }],
  );
  made.database.connections = null;
  renderPage();

  expect((await within(await screen.findByRole("group", { name: "Agent CLI" })).findByText("CLI A"))).toBeInTheDocument();
  expect(within(screen.getByRole("group", { name: "Model" })).getByText("model-a1")).toBeInTheDocument();
  expect(within(screen.getByRole("group", { name: "Effort" })).getByText("high")).toBeInTheDocument();
  expect((await field("when")).getByText("Later")).toBeInTheDocument();
  expect((await field("helpers")).getByText("2")).toBeInTheDocument();
  expect((await field("notes")).getByText("Mind the retry.")).toBeInTheDocument();
  expect((await field("rules")).getByText("Not set")).toBeInTheDocument();
  expect([screen.queryAllByRole("textbox"), screen.queryAllByRole("combobox"), screen.queryAllByRole("button")]).toEqual([[], [], []]);
  expect(screen.queryByRole("group", { name: "Your models" })).toBeNull();
  expect(made.saves).toEqual([]);
});

it("shows a setting of a type it does not know as a plain row", async () => {
  app();
  service([setting("shade", "colour", { value: "teal", set: true, inherited_from: "workflow" })]);
  renderPage();
  const shade = await field("shade");
  expect(shade.getByText("teal")).toBeInTheDocument();
  expect([shade.queryByRole("textbox"), shade.queryByRole("combobox")]).toEqual([null, null]);
});

it("renders Target via WorkflowRepository and leaves hide_off and lane group to level 2", async () => {
  app();
  const records = (lane: string | null) => [
    setting("target", "label", { lane, label: "Target", value: "not set", set: false }),
    setting("group", "choice", { lane, value: "off", set: true, choices: [{ value: "off", label: "Separate" }] }),
    setting("hide_off", "choice", { lane, value: "off", set: true, choices: [{ value: "off", label: "Shown" }] }),
  ];
  const made = service(records(null));
  const view = renderPage();
  expect(await screen.findByRole("group", { name: "Label group" })).toBeInTheDocument();
  expect(within(screen.getByRole("group", { name: "Target" })).getByRole("button", { name: "Link a repository" })).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Label hide_off" })).toBeNull();
  view.unmount();

  made.settings = [...records(null), ...records("mac"), setting("helpers", "number", { lane: "mac", value: 1 })];
  renderPage("mac");
  expect(await screen.findByRole("group", { name: "Label helpers" })).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Label group" })).toBeNull();
});

it("keeps the target repository row and offers Retry while the service does not answer", async () => {
  const user = userEvent.setup();
  app();
  const made = service([when("now")]);
  made.down = true;
  renderPage();
  expect(await screen.findByRole("alert")).toHaveTextContent("Refinement is unavailable. Try again later.");
  expect(screen.getByRole("group", { name: "Target" })).toBeVisible();

  made.down = false;
  await user.click(screen.getByRole("button", { name: "Retry" }));

  expect((await field("when")).getByRole("combobox")).toHaveValue("now");
});

it("shows the defaults card with Refinement is not switched on yet. and asks the service nothing when refinement is off", async () => {
  app({ setUp: false });
  const made = service([when("now")]);
  renderPage();
  expect(await screen.findByText("Refinement is not switched on yet.")).toBeInTheDocument();
  expect(made.reads).toEqual([]);
});
