import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { refinementKeys, type RefinementSettings } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowSettingsView } from "./workflow-settings";

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const SAVE = `/refinement/workflows/${WF}/settings`;

/** A setting's record with every field the record format requires; the words are made up. */
function setting(name: string, type: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, lane: null, name, type, label: `Label ${name}`, help: `Help ${name}.`, choices: null, value: null,
    set: false, inherited_from: "default", withheld: null, ...over,
  };
}

/** A choice setting between "now" and "later", saved by the workflow as *value*. */
function when(value: string, over: Record<string, unknown> = {}) {
  return setting("when", "choice", {
    value, set: true, inherited_from: "workflow",
    choices: [{ value: "now", label: "Now" }, { value: "later", label: "Later" }], ...over,
  });
}

/** An agent setting on the first of two made-up CLIs. */
function agent(over: Record<string, unknown> = {}) {
  return setting("agent", "agent", {
    value: { cli: "cli-a", model: "model-a1", effort: "high" }, set: true, inherited_from: "workflow",
    choices: [
      {
        value: "cli-a", label: "CLI A",
        models: [{ value: "model-a1", efforts: ["low", "high"] }, { value: "model-a2", efforts: ["low"] }],
      },
      { value: "cli-b", label: "CLI B", models: [{ value: "model-b1", efforts: ["low"] }] },
    ],
    ...over,
  });
}

/** Stand in for the app's settings routes: what a read answers and each save sent. */
function service(settings: ReturnType<typeof setting>[], texts: unknown[] = []) {
  const made = {
    settings,
    texts,
    reads: [] as string[],
    saves: [] as { path: string; body: unknown }[],
    /** What every save is refused with, when set. */
    refusal: null as { status: number; detail: string } | null,
    down: false,
    /** A save waits for this before it is answered. */
    held: null as Promise<void> | null,
    /** What the app's database route answers; `connections` is null for a reader who is not the owner. */
    database: { is_set: false, connections: [] as never[] | null },
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (!path.startsWith("/refinement/")) throw new Error(`unexpected fetch ${String(input)}`);
    if (path.endsWith("/database")) return new Response(JSON.stringify(made.database));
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
  return vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async (folderId) => ({
    folder_id: folderId, owner_id: owner, name: "Refactors", created_at: "2026-12-04T10:00:00Z", groups: [],
    refinement: setUp ? { repository: null } : null,
  }));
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

it("draws a number setting it has never heard of, and saves it by its name", async () => {
  const user = userEvent.setup();
  app();
  const made = service([setting("example_limit", "number", { value: 3, set: true, inherited_from: "workflow" })]);
  renderPage();
  const box = (await field("example_limit")).getByRole("textbox", { name: "Label example_limit" });
  expect(box).toHaveValue("3");

  await user.clear(box);
  await user.type(box, "12{Enter}");

  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/example_limit`, body: { value: "12" } }]));
  expect(made.reads[0]).toBe(SAVE);
});

it("shows what a lane inherits, saves its own, and goes back to the workflow's", async () => {
  const user = userEvent.setup();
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
  expect([box.getAttribute("placeholder"), (box as HTMLInputElement).value]).toEqual(["2", ""]);
  expect(helpers.getByText("Workflow's")).toBeInTheDocument();
  expect(helpers.queryByRole("button", { name: "Use the workflow's" })).toBeNull();
  const choice = (await field("when")).getByRole("combobox") as HTMLSelectElement;
  expect([choice.value, choice.options[0].textContent]).toEqual(["", "Same as Refactors: Later"]);
  expect((await field("notes")).getByRole("textbox")).toHaveAttribute("placeholder", "Mind the retry.");
  expect(made.reads).toEqual([`${SAVE}?lane=a%26b`]);

  made.settings = onLane(4, "lane");
  await user.type(box, "4{Enter}");
  await user.click(await helpers.findByRole("button", { name: "Use the workflow's" }));
  made.settings = onLane(2, "workflow");

  await waitFor(() => expect(made.saves).toEqual([
    { path: `${SAVE}/helpers`, body: { value: "4", lane: "a&b" } },
    { path: `${SAVE}/helpers`, body: { value: "", lane: "a&b" } },
  ]));
});

it("sends the older of two changes first, and the newer only once it is answered", async () => {
  const user = userEvent.setup();
  app();
  const made = service([setting("helpers", "number", { value: 1, set: true, inherited_from: "workflow" })]);
  let answer = () => {};
  made.held = new Promise<void>((resolve) => { answer = resolve; });
  renderPage();
  const box = (await field("helpers")).getByRole("textbox");

  await user.clear(box);
  await user.type(box, "4{Enter}");
  await user.clear(box);
  await user.type(box, "5{Enter}");
  await waitFor(() => expect(made.saves).toHaveLength(1));
  made.held = null;
  act(() => answer());

  await waitFor(() => expect(made.saves.map((save) => save.body)).toEqual([{ value: "4" }, { value: "5" }]));
});

it("shows the service's sentence for a refused value and keeps what was typed", async () => {
  const user = userEvent.setup();
  app();
  const made = service([setting("helpers", "number", { value: 1, set: true, inherited_from: "workflow" })]);
  made.refusal = { status: 422, detail: "Give a whole number." };
  renderPage();
  const row = await field("helpers");
  const box = row.getByRole("textbox");

  await user.clear(box);
  await user.type(box, "lots{Enter}");

  expect(await row.findByRole("alert")).toHaveTextContent("Give a whole number.");
  expect(box).toHaveValue("lots");
  expect(row.queryByText("Saved.")).toBeNull();
});

it("does not say Saved. beside text typed while the save ran, until that is saved too", async () => {
  const user = userEvent.setup();
  app();
  const made = service([setting("helpers", "number", { value: 1, set: true, inherited_from: "workflow" })]);
  let answer = () => {};
  made.held = new Promise<void>((resolve) => { answer = resolve; });
  renderPage();
  const row = await field("helpers");
  const box = row.getByRole("textbox");

  await user.clear(box);
  await user.type(box, "4{Enter}");
  await user.type(box, "5");
  made.held = null;
  act(() => answer());

  await waitFor(() => expect(row.queryByText("Saving…")).toBeNull());
  expect(box).toHaveValue("45");
  expect(row.queryByText("Saved.")).toBeNull();

  await user.type(box, "{Enter}");
  expect(await row.findByText("Saved.")).toBeInTheDocument();
});

it("does not say Saved. beside an agent half picked while the save ran", async () => {
  const user = userEvent.setup();
  app();
  const made = service([agent()]);
  let answer = () => {};
  made.held = new Promise<void>((resolve) => { answer = resolve; });
  renderPage();
  const row = await field("agent");

  await user.selectOptions(row.getByRole("combobox", { name: "Effort" }), "low");
  await user.selectOptions(row.getByRole("combobox", { name: "Harness" }), "CLI B");
  made.held = null;
  act(() => answer());

  await waitFor(() => expect(row.queryByText("Saving…")).toBeNull());
  expect(row.getByRole("button", { name: "Model: Choose a model" })).toBeInTheDocument();
  expect(row.queryByText("Saved.")).toBeNull();
});

it("marks a saved model the list lacks as picked and not offered", async () => {
  const user = userEvent.setup();
  app();
  service([agent({ value: { cli: "cli-a", model: "model-gone", effort: "" } })]);
  renderPage();
  const row = await field("agent");

  await user.click(row.getByRole("button", { name: "Model: model-gone" }));

  const picked = within(row.getByRole("listbox", { name: "Model results" })).getByRole("option", { selected: true });
  expect(picked).toHaveTextContent("model-gone");
  expect(picked).toHaveTextContent("not offered");
  expect(picked).toBeDisabled();
});

it("still offers the CLI's default among an agent's models", async () => {
  const user = userEvent.setup();
  app();
  service([agent()]);
  renderPage();
  const row = await field("agent");

  await user.click(row.getByRole("button", { name: "Model: model-a1" }));

  const models = within(row.getByRole("listbox", { name: "Model results" }));
  expect(models.getByRole("option", { name: /CLI's default/ })).toBeEnabled();
});

it("offers the default back for the workflow's own value, and marks a value that is only the default", async () => {
  app();
  service([
    setting("helpers", "number", { value: 3, set: true, inherited_from: "workflow" }),
    setting("limit", "number", { value: 2, set: true }),
  ]);
  renderPage();
  const own = await field("helpers");
  expect(own.getByRole("button", { name: "Use the default" })).toBeInTheDocument();
  expect(own.queryByText("Default")).toBeNull();
  const limit = await field("limit");
  expect(limit.getByText("Default")).toBeInTheDocument();
  expect(limit.queryByRole("button", { name: "Use the default" })).toBeNull();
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

it("refreshes two owned model catalogs once each after an add or remove", async () => {
  const sibling = "f0000000-0000-4000-8000-000000000002";
  const modelSubject = `refinement_models:${USER}`;
  const privateModel = "team-model";
  const reads = [SAVE, `/refinement/workflows/${sibling}/settings`];
  app();
  const made = service([agent()]);
  const { client, Wrapper } = liveWrapper();
  render(
    <><WorkflowSettingsView workflowId={WF} /><WorkflowSettingsView workflowId={sibling} /></>,
    { wrapper: Wrapper },
  );

  /** Read the first CLI's model choices through the query each page renders. */
  const catalog = (workflowId: string) => client.getQueryData<RefinementSettings>(
    [...refinementKeys.settings(USER, workflowId), ""],
  )?.workflow[0]?.choices[0]?.models?.map(({ value }) => value);

  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${sibling}`));
  expect(streamSubjects()).toContain(modelSubject);
  await act(async () => markReady());
  await waitFor(() => expect([catalog(WF), catalog(sibling)]).toEqual([
    ["model-a1", "model-a2"], ["model-a1", "model-a2"],
  ]));
  made.reads.length = 0;
  made.settings = [agent({
    choices: [{ value: "cli-a", label: "CLI A", models: [
      { value: "model-a1", efforts: ["high"] }, { value: privateModel, efforts: ["high"] },
    ] }],
  })];
  await act(async () => emitChange([`refinement:${WF}`, modelSubject]));
  await waitFor(() => expect([catalog(WF), catalog(sibling)]).toEqual([
    ["model-a1", privateModel], ["model-a1", privateModel],
  ]));
  expect([...made.reads].sort()).toEqual(reads);

  made.reads.length = 0;
  made.settings = [agent()];
  await act(async () => emitChange([`refinement:${sibling}`, modelSubject]));
  await waitFor(() => expect([catalog(WF), catalog(sibling)]).toEqual([
    ["model-a1", "model-a2"], ["model-a1", "model-a2"],
  ]));
  expect([...made.reads].sort()).toEqual(reads);
});

it("shows a text that is not sent as set, and saves nothing until Save", async () => {
  const user = userEvent.setup();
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

  await user.click(brief.getByRole("button", { name: "Replace" }));
  const box = brief.getByRole("textbox");
  expect(box).toHaveValue("");
  await user.tab();
  await user.click(brief.getByRole("button", { name: "Cancel" }));
  expect([brief.queryByRole("textbox"), made.saves]).toEqual([null, []]);

  await user.click(brief.getByRole("button", { name: "Replace" }));
  await user.type(brief.getByRole("textbox"), "Look at the tests.");
  await user.tab();
  expect(made.saves).toEqual([]);
  await user.click(brief.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/brief`, body: { value: "Look at the tests." } }]));
});

it("shows a short text that is not sent as set, not as an empty box", async () => {
  const user = userEvent.setup();
  app();
  const made = service([
    setting("word", "text", {
      set: true, inherited_from: "workflow", withheld: { code: "made_up", summary: "This word is not shown here." },
    }),
  ]);
  renderPage();
  const word = await field("word");
  expect(word.getByText("This word is not shown here.")).toBeInTheDocument();
  expect(word.queryByRole("textbox")).toBeNull();

  await user.click(word.getByRole("button", { name: "Replace" }));
  await user.type(word.getByRole("textbox"), "heron{Enter}");

  await waitFor(() => expect(made.saves).toEqual([{ path: `${SAVE}/word`, body: { value: "heron" } }]));
});

it("saves an agent once its model is picked, and nothing for its CLI alone", async () => {
  const user = userEvent.setup();
  app();
  const made = service([agent()]);
  renderPage();
  const row = await field("agent");
  const harness = row.getByRole("combobox", { name: "Harness" });
  expect(harness).toHaveDisplayValue("CLI A");

  await user.selectOptions(harness, "CLI B");
  expect(harness).toHaveDisplayValue("CLI B");
  await user.click(row.getByRole("button", { name: "Model: Choose a model" }));
  expect(row.getByRole("searchbox", { name: "Search model" })).toBeInTheDocument();
  expect(row.getByRole("dialog", { name: "Model choices" })).toBeInTheDocument();
  const models = within(row.getByRole("listbox", { name: "Model results" }));
  expect(models.queryByRole("option", { name: /model-a1|CLI [AB]/ })).toBeNull();
  expect(made.saves).toEqual([]);

  await user.click(models.getByRole("option", { name: /model-b1/ }));
  await waitFor(() => expect(made.saves).toEqual([
    { path: `${SAVE}/agent`, body: { value: { cli: "cli-b", model: "model-b1", effort: "" } } },
  ]));
});

it("goes back to the saved agent, effort and all, when its CLI is picked again", async () => {
  const user = userEvent.setup();
  app();
  const made = service([agent()]);
  renderPage();
  const row = await field("agent");
  const harness = row.getByRole("combobox", { name: "Harness" });
  await user.selectOptions(harness, "CLI B");

  await user.selectOptions(harness, "CLI A");

  expect(row.getByRole("button", { name: "Model: model-a1" })).toBeInTheDocument();
  expect(row.getByRole("combobox", { name: "Effort" })).toHaveValue("high");
  expect(made.saves).toEqual([]);
});

it("names a saved CLI the service no longer offers, rather than another", async () => {
  app();
  const made = service([agent({ value: { cli: "cli-gone", model: "model-x", effort: "" } })]);
  renderPage();
  const harness = (await field("agent")).getByRole("combobox", { name: "Harness" });
  expect(harness).toHaveDisplayValue("cli-gone — not offered");
  expect(made.saves).toEqual([]);
});

it("drops an effort the newly picked model does not take", async () => {
  const user = userEvent.setup();
  app();
  const made = service([agent()]);
  renderPage();
  const row = await field("agent");

  await user.click(row.getByRole("button", { name: "Model: model-a1" }));
  await user.click(row.getByRole("option", { name: /model-a2/ }));

  await waitFor(() => expect(made.saves).toEqual([
    { path: `${SAVE}/agent`, body: { value: { cli: "cli-a", model: "model-a2", effort: "" } } },
  ]));
});

it("saves a new effort with the agent's CLI and model", async () => {
  const user = userEvent.setup();
  app();
  const made = service([agent()]);
  renderPage();

  await user.selectOptions((await field("agent")).getByRole("combobox", { name: "Effort" }), "low");

  await waitFor(() => expect(made.saves).toEqual([
    { path: `${SAVE}/agent`, body: { value: { cli: "cli-a", model: "model-a1", effort: "low" } } },
  ]));
});

it("gives someone it is shared with the values and no control", async () => {
  app({ owner: "someone-else" });
  // The app's API leaves an agent's models out for them.
  const made = service(
    [
      agent({ choices: [{ value: "cli-a", label: "CLI A" }] }),
      when("later"),
      setting("helpers", "number", { value: 2, set: true, inherited_from: "workflow" }),
      setting("notes", "long_text", { set: true, inherited_from: "workflow" }),
      setting("rules", "long_text"),
    ],
    [{ workflow: WF, lane: null, field: "notes", value: "Mind the retry." }],
  );
  made.database.connections = null;
  renderPage();

  expect((await field("agent")).getByText("CLI A · model-a1 · high")).toBeInTheDocument();
  expect((await field("when")).getByText("Later")).toBeInTheDocument();
  expect((await field("helpers")).getByText("2")).toBeInTheDocument();
  expect((await field("notes")).getByText("Mind the retry.")).toBeInTheDocument();
  expect((await field("rules")).getByText("Not set")).toBeInTheDocument();
  expect(streamSubjects()).not.toContain("refinement_models:someone-else");
  expect(streamSubjects()).not.toContain(`refinement_models:${USER}`);
  expect([screen.queryAllByRole("textbox"), screen.queryAllByRole("combobox")]).toEqual([[], []]);
  // The only buttons left open a field's help.
  expect(screen.queryAllByRole("button").filter((button) => !button.textContent?.includes("About "))).toEqual([]);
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

it("leaves the repository to its own row, and to the list what the list draws", async () => {
  app();
  const records = (lane: string | null) => [
    setting("target", "label", { lane, value: "made-up / repo", set: true }),
    setting("group", "choice", { lane, value: "off", set: true, choices: [{ value: "off", label: "Separate" }] }),
    setting("hide_off", "choice", { lane, value: "off", set: true, choices: [{ value: "off", label: "Shown" }] }),
  ];
  const made = service(records(null));
  const view = renderPage();
  expect(await screen.findByRole("group", { name: "Label group" })).toBeInTheDocument();
  expect(screen.getByText("Repository")).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Label target" })).toBeNull();
  expect(screen.queryByRole("group", { name: "Label hide_off" })).toBeNull();
  view.unmount();

  made.settings = [...records(null), ...records("mac"), setting("helpers", "number", { lane: "mac", value: 1 })];
  renderPage("mac");
  expect(await screen.findByRole("group", { name: "Label helpers" })).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Label group" })).toBeNull();
});

it("keeps the repository row and offers Retry while the service does not answer", async () => {
  const user = userEvent.setup();
  app();
  const made = service([when("now")]);
  made.down = true;
  renderPage();
  expect(await screen.findByRole("alert")).toHaveTextContent("Refinement is unavailable. Try again later.");
  expect(screen.getByText("Repository")).toBeVisible();

  made.down = false;
  await user.click(screen.getByRole("button", { name: "Retry" }));

  expect((await field("when")).getByRole("combobox")).toHaveValue("now");
});

it("says the page was not found, and asks the service nothing, where refinement is not set up", async () => {
  app({ setUp: false });
  const made = service([when("now")]);
  renderPage();
  expect(await screen.findByText("This page was not found.")).toBeInTheDocument();
  expect(made.reads).toEqual([]);
});
