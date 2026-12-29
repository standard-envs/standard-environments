import { onlineManager } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { LoopSettingsCard } from "@/components/loop-settings";
import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { WorkflowSettingsView } from "./workflow-settings";

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const DATABASE = `/refinement/workflows/${WF}/database`;
const KEY = { tailnet_id: "7a000000-0000-4000-8000-000000000001", label: "Office", saved_at: "2025-03-04T12:00:00Z" };

/** A saved connection as the app's route answers its owner. */
function connection(lane: string, host: string) {
  return {
    lane, host, port: 5432, database: "boards", login: "board_reader",
    tailnet_id: null as string | null, ca_certificate: null as string | null, saved_at: "2026-12-04T10:00:00Z",
  };
}
type Connection = ReturnType<typeof connection>;

/** Stand in for the app: the workflow, its database routes and the caller's saved Tailscale keys. */
function app({ owner = USER, connections = [] as Connection[], keys = [KEY], serviceOn = true } = {}) {
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: owner, name: "Refactors", created_at: "2026-12-04T10:00:00Z", groups: [],
    refinement: serviceOn ? { repository: null } : null,
  });
  const made = {
    connections,
    writes: [] as { method: string; path: string; body?: unknown }[],
    keyReads: 0,
    databaseReads: 0,
    listReads: 0,
    failList: false,
    holdList: null as Promise<void> | null,
    offline: false,
    sources: [{ ...connection("", "source.example.com"), workflow_name: "Reports", workflow_id: "f0000000-0000-4000-8000-000000000002", tailnet_label: null }],
    failRead: false,
    failKeys: false,
    hold: null as Promise<void> | null,
    /** What the next save is refused with, when set. */
    refusal: null as unknown,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/|\/settings\/)/, "$1");
    if (path === "/refinement/databases") {
      made.listReads += 1;
      await made.holdList;
      return made.failList ? new Response(null, { status: 503 }) : Response.json(made.sources);
    }
    if (path === "/settings/tailnets") {
      made.keyReads += 1;
      if (made.failKeys) return new Response("{}", { status: 503 });
      return new Response(JSON.stringify(keys));
    }
    if (path.startsWith(`/refinement/workflows/${WF}/settings`)) {
      return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [] }));
    }
    if (!path.startsWith(DATABASE)) throw new Error(`unexpected fetch ${String(input)}`);
    const lane = new URLSearchParams(path.split("?")[1]).get("lane") ?? "";
    const others = made.connections.filter((each) => each.lane !== lane);
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      made.writes.push({ method: "POST", path, body });
      if (made.offline) throw new TypeError("private");
      const source = made.sources.find((row) =>
        row.workflow_id === body.source_workflow_id && row.lane === body.source_lane);
      if (!source) return Response.json({ detail: "Workflow not found" }, { status: 404 });
      if (source.saved_at !== body.source_saved_at) {
        return Response.json({ detail: "The saved database changed. Choose it again." }, { status: 409 });
      }
      const saved = { ...connection(lane, source.host), saved_at: "2026-12-24T07:00:00Z" };
      made.connections = [...others, saved];
      return Response.json(saved);
    }
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      made.writes.push({ method: "PUT", path, body });
      if (made.offline) throw new TypeError("private");
      await made.hold;
      if (made.refusal) return new Response(JSON.stringify({ detail: made.refusal }), { status: 422 });
      const saved = { ...body, lane, saved_at: "2026-12-24T07:00:00Z" };
      delete saved.password;
      made.connections = [...others, saved];
      return new Response(JSON.stringify(saved));
    }
    if (init?.method === "DELETE") {
      made.writes.push({ method: "DELETE", path });
      await made.hold;
      if (made.refusal) return new Response("{}", { status: 503 });
      made.connections = others;
      return new Response(null, { status: 204 });
    }
    made.databaseReads += 1;
    if (made.failRead) return new Response("{}", { status: 503 });
    return new Response(JSON.stringify({
      is_set: made.connections.length > 0,
      connections: owner === USER ? made.connections : null,
    }));
  }));
  return made;
}

/** Mount the page inside the tab's live stream, and hand back the query client it uses. */
function renderPage(lane?: string) {
  const { Wrapper, client } = liveWrapper();
  render(<WorkflowSettingsView workflowId={WF} lane={lane} />, { wrapper: Wrapper });
  return client;
}

/** The page's embedded database row inside the Loop settings card. */
async function card() {
  return within(await screen.findByRole("group", { name: "Database" }));
}

/** Type into the form's four fields that start empty. */
async function fill(user: ReturnType<typeof userEvent.setup>, host: string) {
  await user.click(screen.getByRole("button", { name: "Enter fields separately" }));
  await user.type(screen.getByLabelText("Server name"), host);
  await user.type(screen.getByLabelText("Database name"), "boards");
  await user.type(screen.getByLabelText("Login"), "board_reader");
  await user.type(screen.getByLabelText("Password"), "made-up");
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

it.each([undefined, "mac"])("connects a database for lane %s while refinement is off", async (lane) => {
  const made = app({ serviceOn: false });
  const { Wrapper } = liveWrapper();
  render(<LoopSettingsCard folder={{ folder_id: WF, owner_id: USER, name: "Refactors", created_at: "2026-12-04T10:00:00Z", groups: [], refinement: null }} userId={USER} lane={lane} />, { wrapper: Wrapper });
  fireEvent.click((await screen.findByRole("region", { name: lane ? "Loop settings for mac" : "Loop settings" })).querySelector("summary")!);
  const shown = await card();
  fireEvent.click(await shown.findByRole("button", { name: lane ? "Connect one for this lane" : "Connect a database" }));
  fireEvent.click(shown.getByRole("button", { name: "Enter fields separately" }));
  fireEvent.change(shown.getByLabelText("Server name"), { target: { value: "boards.example.ts.net" } });
  fireEvent.change(shown.getByLabelText("Database name"), { target: { value: "boards" } });
  fireEvent.change(shown.getByLabelText("Login"), { target: { value: "board_reader" } });
  fireEvent.change(shown.getByLabelText("Password"), { target: { value: "made-up" } });
  fireEvent.change(shown.getByLabelText("Reached by"), { target: { value: "tailscale" } });
  const keys = shown.getByLabelText("Tailscale key");
  await within(keys).findByRole("option", { name: /^Office/ });
  fireEvent.change(keys, { target: { value: KEY.tailnet_id } });
  fireEvent.click(shown.getByRole("button", { name: "Save" }));
  expect(await shown.findByText("boards.example.ts.net:5432")).toBeInTheDocument();
  expect(made.writes[0]).toMatchObject({ method: "PUT", path: lane ? `${DATABASE}?lane=mac` : DATABASE,
    body: { host: "boards.example.ts.net", tailnet_id: KEY.tailnet_id } });
});

it("connects the database as typed, and then shows it without the password", async () => {
  const user = userEvent.setup();
  const made = app();
  renderPage();
  const shown = await card();

  await user.click(await shown.findByRole("button", { name: "Connect a database" }));
  await fill(user, "db.example.com");
  await user.click(shown.getByRole("button", { name: "Save" }));

  expect(await shown.findByText("db.example.com:5432")).toBeInTheDocument();
  expect(made.writes).toEqual([{ method: "PUT", path: DATABASE, body: {
    host: "db.example.com", port: 5432, database: "boards", login: "board_reader",
    password: "made-up", tailnet_id: null, ca_certificate: null,
  } }]);
  expect(shown.queryByLabelText("Password")).toBeNull();
  expect(shown.getByText("Saved.")).toBeInTheDocument();
});

it("says why a save was refused, keeping all that was typed but the password", async () => {
  const user = userEvent.setup();
  const made = app();
  made.refusal = "The server refused this login. Made up.";
  renderPage();
  const shown = await card();

  await user.click(await shown.findByRole("button", { name: "Connect a database" }));
  await fill(user, "db.example.com");
  await user.click(shown.getByRole("button", { name: "Save" }));

  expect(await shown.findByRole("alert")).toHaveTextContent("The server refused this login. Made up.");
  expect(shown.getByLabelText("Server name")).toHaveValue("db.example.com");
  expect(shown.getByLabelText("Login")).toHaveValue("board_reader");
  expect(shown.getByLabelText("Password")).toHaveValue("");

  // The route's own checks answer with a list instead.
  made.refusal = [{ type: "value_error", loc: ["body"], msg: "Value error, choose the Tailscale key that reaches this machine" }];
  await user.type(shown.getByLabelText("Password"), "made-up");
  await user.click(shown.getByRole("button", { name: "Save" }));

  await waitFor(() => expect(shown.getByRole("alert").textContent).toBe("choose the Tailscale key that reaches this machine"));
});

it("keeps no password among the client's changes once a save has ended, refused or not", async () => {
  const user = userEvent.setup();
  const made = app();
  made.refusal = "The server refused this login. Made up.";
  const client = renderPage();
  /** What the client still holds of every change: what each was given and how it ended. */
  const held = () => JSON.stringify(client.getMutationCache().getAll().map((each) => each.state));
  const shown = await card();

  await user.click(await shown.findByRole("button", { name: "Connect a database" }));
  await fill(user, "db.example.com");
  await user.click(shown.getByRole("button", { name: "Save" }));
  await shown.findByRole("alert");
  expect(held()).toContain("db.example.com");
  expect(held()).not.toContain("made-up");

  made.refusal = null;
  await user.type(shown.getByLabelText("Password"), "made-up-again");
  await user.click(shown.getByRole("button", { name: "Save" }));
  await shown.findByText("Saved.");
  expect(held()).not.toContain("made-up");
  expect(made.writes.map((each) => (each.body as { password: string }).password)).toEqual(["made-up", "made-up-again"]);
});

it("reaches a private machine with a saved Tailscale key, shown with the day it was saved", async () => {
  const user = userEvent.setup();
  const made = app();
  renderPage();
  const shown = await card();

  await user.click(await shown.findByRole("button", { name: "Connect a database" }));
  await fill(user, "boards.example.ts.net");
  await user.selectOptions(shown.getByLabelText("Reached by"), "Tailscale");
  const keys = shown.getByLabelText("Tailscale key");
  const office = await within(keys).findByRole("option", { name: /^Office \(saved .*2025\)$/ });
  await user.selectOptions(keys, office);
  expect(shown.queryByLabelText("CA certificate (optional)")).toBeNull();
  await user.click(shown.getByRole("button", { name: "Save" }));

  expect(await shown.findByText(/^Tailscale · Office \(saved .*2025\)$/)).toBeInTheDocument();
  expect(made.writes[0].body).toMatchObject({ host: "boards.example.ts.net", tailnet_id: KEY.tailnet_id, ca_certificate: null });
});

it("says where to add a Tailscale key when none is saved, and saves nothing", async () => {
  const user = userEvent.setup();
  app({ keys: [] });
  renderPage();
  const shown = await card();

  await user.click(await shown.findByRole("button", { name: "Connect a database" }));
  await user.click(shown.getByRole("button", { name: "Enter fields separately" }));
  await user.selectOptions(shown.getByLabelText("Reached by"), "Tailscale");

  expect(await shown.findByText("No saved Tailscale key. Add one in Settings, under Tailscale keys.")).toBeInTheDocument();
  expect(shown.getByRole("button", { name: "Save" })).toBeDisabled();
});

it("gives a lane the workflow's connection until it has its own, and again once that is removed", async () => {
  const user = userEvent.setup();
  const made = app({ connections: [connection("", "db.example.com")] });
  renderPage("mac");
  const shown = await card();

  expect(await shown.findByText("Uses the workflow's database: db.example.com:5432, boards.")).toBeInTheDocument();
  await user.click(shown.getByRole("button", { name: "Connect one for this lane" }));
  await fill(user, "mac.example.com");
  await user.click(shown.getByRole("button", { name: "Save" }));
  expect(await shown.findByText("mac.example.com:5432")).toBeInTheDocument();

  await user.click(shown.getByRole("button", { name: "Remove" }));
  expect(shown.getByText("The lane goes back to the workflow's database.")).toBeInTheDocument();
  await user.click(shown.getByRole("button", { name: "Confirm removal" }));

  expect(await shown.findByText("Uses the workflow's database: db.example.com:5432, boards.")).toBeInTheDocument();
  expect(made.writes.map(({ method, path }) => [method, path])).toEqual([
    ["PUT", `${DATABASE}?lane=mac`], ["DELETE", `${DATABASE}?lane=mac`],
  ]);
});

it("tells a reader who does not own the workflow only whether there is a connection", async () => {
  const made = app({ owner: "someone-else", connections: [connection("", "db.example.com")] });
  renderPage();
  const shown = await card();

  expect(await shown.findByText("This workflow has a database connection.")).toBeInTheDocument();
  expect(shown.queryByRole("button")).toBeNull();
  expect(shown.queryByText(/db\.example\.com/)).toBeNull();
  expect(made.keyReads).toBe(0);
  expect(made.listReads).toBe(0);
});

it("retries Database and saved and editing Tailscale reads while folded without submitting the form", async () => {
  const user = userEvent.setup();
  const made = app({ connections: [{ ...connection("", "db.example.com"), tailnet_id: KEY.tailnet_id }] });
  made.failRead = made.failKeys = true;
  renderPage();
  const shown = await card();
  const summary = screen.getByRole("region", { name: "Loop settings" }).querySelector("summary")!;
  expect(summary).toBeVisible();
  expect(await shown.findByRole("alert")).toHaveTextContent("Could not load the database.");
  await user.click(summary);
  await waitFor(() => expect(screen.getByRole("alert")).toBeVisible());
  made.failRead = false;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Could not load Tailscale keys."));
  expect(screen.getByRole("alert")).toBeVisible();
  made.failKeys = false;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  await user.click(summary);
  expect(shown.getByText(/Tailscale · Office/)).toBeVisible();
  made.failKeys = true;
  await user.click(shown.getByRole("button", { name: "Change" }));
  const form = shown.getByLabelText("Password (optional)").closest("form")!;
  const submit = vi.fn();
  form.addEventListener("submit", submit);
  fireEvent.change(shown.getByLabelText("Password (optional)"), { target: { value: "made-up" } });
  expect(form.checkValidity()).toBe(true);
  const inline = await shown.findByRole("button", { name: "Retry" });
  expect(inline).toHaveAttribute("type", "button");
  await user.click(inline);
  await waitFor(() => expect(made.keyReads).toBe(4));
  await user.click(summary);
  await waitFor(() => expect(screen.getByRole("button", { name: "Retry" })).toBeVisible());
  made.failKeys = false;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  await user.click(summary);
  expect(shown.getByLabelText("Password (optional)")).toHaveValue("made-up");
  expect(submit).not.toHaveBeenCalled();
  expect(made.writes).toEqual([]);
  expect(made.databaseReads).toBe(2);
  expect(made.keyReads).toBe(5);
});

it.each(["save", "remove"])("keeps a pending database %s refusal visible when folded", async (action) => {
  const user = userEvent.setup();
  const made = app({ connections: [connection("", "db.example.com")] });
  made.refusal = "Login refused.";
  let release!: () => void;
  made.hold = new Promise<void>((resolve) => { release = resolve; });
  renderPage();
  const shown = await card();
  const summary = screen.getByRole("region", { name: "Loop settings" }).querySelector("summary")!;
  expect(summary).toBeVisible();
  if (action === "save") {
    await user.click(await shown.findByRole("button", { name: "Change" }));
    fireEvent.change(shown.getByLabelText("Login"), { target: { value: "new_login" } });
    fireEvent.change(shown.getByLabelText("Password"), { target: { value: "made-up" } });
    await user.click(shown.getByRole("button", { name: "Save" }));
  } else {
    await user.click(await shown.findByRole("button", { name: "Remove" }));
    await user.click(shown.getByRole("button", { name: "Confirm removal" }));
  }
  await waitFor(() => expect(made.writes).toHaveLength(1));
  await user.click(summary);
  release();
  await waitFor(() => expect(screen.getByRole("alert")).toBeVisible());
  expect(screen.getByRole("alert")).toHaveTextContent(action === "save" ? "Login refused." : "Could not remove the database.");
  await user.click(summary);
  expect(await shown.findByRole("alert")).toBeVisible();
  if (action === "save") {
    expect(shown.getByLabelText("Login")).toHaveValue("new_login");
    expect(shown.getByLabelText("Password")).toHaveValue("");
  }
  await user.click(shown.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(made.writes).toHaveLength(1);
});

it.each([undefined, "mac"])("copies the chosen saved version into Loop settings for %s", async (lane) => {
  const made = app();
  renderPage(lane);
  const shown = await card();
  fireEvent.click(await shown.findByRole("button", { name: /Connect/ }));
  expect(made.listReads).toBe(0);
  fireEvent.click(shown.getByText("Copy a saved database"));
  const picker = await shown.findByLabelText("Saved database") as HTMLSelectElement;
  expect(shown.getByText("Save")).toBeDisabled();
  expect(picker.options[1].text).toBe("Reports · Whole workflow · source.example.com:5432 · boards · board_reader");
  fireEvent.change(picker, { target: { value: picker.options[1].value } });
  expect(made.writes).toEqual([]);
  fireEvent.click(shown.getByText("Save"));
  expect(await shown.findByText("source.example.com:5432")).toBeVisible();
  expect(made.writes).toEqual([{ method: "POST", path: lane ? `${DATABASE}?lane=mac` : DATABASE, body: {
    source_workflow_id: made.sources[0].workflow_id, source_lane: "", source_saved_at: "2026-12-04T10:00:00Z",
  } }]);
  expect(made.listReads).toBeGreaterThan(1);
});

it.each([
  ["changed", "The saved database changed. Choose it again."],
  ["removed", "The workflow or saved database was not found."],
])("recovers after a refused copy when the source was %s", async (change, message) => {
  const made = app();
  renderPage();
  const shown = await card();
  fireEvent.click(await shown.findByText("Connect a database"));
  fireEvent.click(shown.getByText("Copy a saved database"));
  const picker = await shown.findByLabelText("Saved database") as HTMLSelectElement;
  fireEvent.change(picker, { target: { value: picker.options[1].value } });

  const refresh = Promise.withResolvers<void>();
  made.holdList = refresh.promise;
  made.sources = [{
    ...made.sources[0], lane: change === "removed" ? "nightly" : "",
    host: "current.example.com", saved_at: "2026-12-04T11:00:00Z",
  }];
  try {
    fireEvent.click(shown.getByText("Save"));
    expect(await shown.findByText(message)).toBeVisible();
    expect(picker).toHaveValue("");
    expect(shown.getByText("Save")).toBeDisabled();
  } finally {
    refresh.resolve();
  }

  const current = await shown.findByRole("option", { name: /current\.example\.com/ }, { timeout: 500 });
  expect(shown.getByText("Save")).toBeDisabled();
  fireEvent.change(picker, { target: { value: (current as HTMLOptionElement).value } });
  fireEvent.click(shown.getByText("Save"));
  expect(await shown.findByText("current.example.com:5432")).toBeVisible();
}, 1000);

it("keeps manual entry usable after a failed list and drops typed secrets on switching", async () => {
  const made = app();
  made.failList = true;
  renderPage();
  const shown = await card();
  fireEvent.click(await shown.findByText("Connect a database"));
  fireEvent.change(shown.getByLabelText("Connection string"), { target: { value: "postgres://reader:private@db.example.com/board" } });
  fireEvent.click(shown.getByText("Copy a saved database"));
  expect(shown.queryByLabelText("Connection string")).toBeNull();
  expect(await shown.findByRole("alert")).toHaveTextContent("Could not load saved databases.");
  made.failList = false;
  made.sources = [];
  fireEvent.click(shown.getByText("Retry"));
  expect(await shown.findByText("No other saved databases to copy.")).toBeVisible();
  fireEvent.click(shown.getByText("Enter a connection manually"));
  expect(shown.getByLabelText("Connection string")).toHaveValue("");
});

it.each(["manual", "copy"])("shows an offline %s failure while folded and never replays it", async (mode) => {
  const made = app();
  made.offline = true;
  const client = renderPage();
  const shown = await card();
  fireEvent.click(await shown.findByText("Connect a database"));
  if (mode === "manual") {
    fireEvent.change(shown.getByLabelText("Connection string"), { target: { value: "postgres://reader:private@db.example.com/board" } });
  } else {
    fireEvent.click(shown.getByText("Copy a saved database"));
    const picker = await shown.findByLabelText("Saved database") as HTMLSelectElement;
    fireEvent.change(picker, { target: { value: picker.options[1].value } });
  }
  onlineManager.setOnline(false);
  try {
    fireEvent.click(shown.getByText("Save"));
    fireEvent.click(screen.getByRole("region", { name: "Loop settings" }).querySelector("summary")!);
    expect(await screen.findByText(/We couldn't reach the site/, {}, { timeout: 500 })).toBeVisible();
    expect(JSON.stringify(client.getMutationCache().getAll().map((each) => each.state))).not.toContain("private");
  } finally {
    onlineManager.setOnline(true);
  }
  await client.resumePausedMutations();
  expect(made.writes).toHaveLength(1);
}, 1000);
