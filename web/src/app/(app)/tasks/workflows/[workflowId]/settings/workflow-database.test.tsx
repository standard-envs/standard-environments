import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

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
function app({ owner = USER, connections = [] as Connection[], keys = [KEY] } = {}) {
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: owner, name: "Refactors", created_at: "2026-12-04T10:00:00Z", groups: [],
    refinement: { repository: null },
  });
  const made = {
    connections,
    writes: [] as { method: string; path: string; body?: unknown }[],
    keyReads: 0,
    /** What the next save is refused with, when set. */
    refusal: null as unknown,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/|\/settings\/)/, "$1");
    if (path === "/settings/tailnets") {
      made.keyReads += 1;
      return new Response(JSON.stringify(keys));
    }
    if (path.startsWith(`/refinement/workflows/${WF}/settings`)) {
      return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [] }));
    }
    if (!path.startsWith(DATABASE)) throw new Error(`unexpected fetch ${String(input)}`);
    const lane = new URLSearchParams(path.split("?")[1]).get("lane") ?? "";
    const others = made.connections.filter((each) => each.lane !== lane);
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      made.writes.push({ method: "PUT", path, body });
      if (made.refusal) return new Response(JSON.stringify({ detail: made.refusal }), { status: 422 });
      const saved = { ...body, lane, saved_at: "2026-12-24T07:00:00Z" };
      delete saved.password;
      made.connections = [...others, saved];
      return new Response(JSON.stringify(saved));
    }
    if (init?.method === "DELETE") {
      made.writes.push({ method: "DELETE", path });
      made.connections = others;
      return new Response(null, { status: 204 });
    }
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
});
