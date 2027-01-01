import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AppSidebar } from "@/components/app-sidebar";
import { WorkflowDatabase } from "@/components/workflow-database";
import { refinementKeys } from "@/data/refinement-client";
import { API_BASE_URL } from "@/lib/api-base";
import { DocsProvider } from "@/lib/docs-context";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { SettingsSurface } from "./settings-surface";

const routerPush = vi.fn();
vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/settings",
  useRouter: () => ({ push: routerPush }),
}));

const USER = identityStore.PRESETS.contributor.userId;
const WF_ONE = "f0000000-0000-4000-8000-000000000001";
const WF_TWO = "f0000000-0000-4000-8000-000000000002";
const WF_SHARED = "f0000000-0000-4000-8000-000000000099";
const KEY = { tailnet_id: "7a000000-0000-4000-8000-000000000001", label: "mac", saved_at: "2026-12-01T12:00:00Z" };

type StoredDb = {
  workflow_id: string;
  workflow_name: string;
  lane: string;
  host: string;
  port: number;
  database: string;
  login: string;
  tailnet_id: string | null;
  tailnet_label: string | null;
  ca_certificate: string | null;
  saved_at: string;
};

/** Stub the backend database, folder, lane and Tailscale endpoints for Settings -> Databases. */
function installApi({
  connections = [] as StoredDb[],
  folders = [
    { folder_id: WF_ONE, owner_id: USER, name: "workflow-one", created_at: "2026-12-01T00:00:00Z" },
    { folder_id: WF_TWO, owner_id: USER, name: "workflow-two", created_at: "2026-12-02T00:00:00Z" },
    { folder_id: WF_SHARED, owner_id: "someone-else", name: "shared-only", created_at: "2026-12-03T00:00:00Z" },
  ],
  lanesByWorkflow = { [WF_ONE]: ["mac", "server"], [WF_TWO]: [] } as Record<string, string[]>,
  keys = [KEY],
} = {}) {
  const folderNames = new Map(folders.map((folder) => [folder.folder_id, folder.name]));
  const state = {
    connections: [...connections],
    writes: [] as { method: string; path: string; body?: unknown }[],
    failList: false,
    gatewayFailure: false,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = String(input);
    const stripped = raw.replace(/^https?:\/\/[^/]+/, "");
    const path = stripped.startsWith(API_BASE_URL) ? stripped.slice(API_BASE_URL.length) : stripped;
    if (path === "/refinement/databases") {
      if (state.failList) return new Response("{}", { status: 503 });
      return new Response(JSON.stringify(state.connections));
    }
    if (path === "/trace-folders") {
      return new Response(JSON.stringify(folders));
    }
    if (path === "/settings/tailnets") {
      return new Response(JSON.stringify(keys));
    }
    const lanesMatch = path.match(/^\/workflows\/([^/]+)\/lanes$/);
    if (lanesMatch) {
      const names = lanesByWorkflow[decodeURIComponent(lanesMatch[1])] ?? [];
      return new Response(JSON.stringify({
        lanes: names.map((name) => ({
          name,
          runs: 1,
          has_open_run: false,
          newest: {
            run_id: `r-${name}`,
            workflow_id: decodeURIComponent(lanesMatch[1]),
            lane: name,
            folder: "run-1",
            name: "run-1",
            source_url: null,
            started_at: "2026-12-01T00:00:00Z",
            last_event_at: "2026-12-01T00:05:00Z",
            ended_at: "2026-12-01T00:05:00Z",
            session_count: 1,
            step_count: 1,
            total_tokens: 100,
            estimated_cost_usd: 0.01,
          },
        })),
      }));
    }
    const dbMatch = path.match(/^\/refinement\/workflows\/([^/?]+)\/database(?:\?(.*))?$/);
    if (dbMatch) {
      const workflowId = decodeURIComponent(dbMatch[1]);
      const lane = new URLSearchParams(dbMatch[2] ?? "").get("lane") ?? "";
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        state.writes.push({ method: "POST", path, body });
        if (state.gatewayFailure) return new Response("<html>private", { status: 504 });
        const source = state.connections.find((row) => row.workflow_id === body.source_workflow_id && row.lane === body.source_lane)!;
        const saved = { ...source, workflow_id: workflowId, workflow_name: folderNames.get(workflowId)!, lane };
        state.connections = [...state.connections.filter((row) => row.workflow_id !== workflowId || row.lane !== lane), saved];
        return Response.json(saved);
      }
      if (init?.method === "PUT") {
        const body = JSON.parse(String(init.body));
        state.writes.push({ method: "PUT", path, body });
        const key = keys.find((each) => each.tailnet_id === body.tailnet_id);
        const saved: StoredDb = {
          workflow_id: workflowId,
          workflow_name: folderNames.get(workflowId) ?? workflowId,
          lane,
          host: body.host,
          port: body.port,
          database: body.database,
          login: body.login,
          tailnet_id: body.tailnet_id ?? null,
          tailnet_label: key?.label ?? null,
          ca_certificate: body.ca_certificate ?? null,
          saved_at: "2026-12-28T17:30:00Z",
        };
        state.connections = [
          ...state.connections.filter((each) => !(each.workflow_id === workflowId && each.lane === lane)),
          saved,
        ];
        return new Response(JSON.stringify(saved));
      }
      if (init?.method === "DELETE") {
        state.writes.push({ method: "DELETE", path });
        state.connections = state.connections.filter(
          (each) => !(each.workflow_id === workflowId && each.lane === lane),
        );
        return new Response(null, { status: 204 });
      }
      const wfConns = state.connections.filter((each) => each.workflow_id === workflowId);
      return new Response(JSON.stringify({ is_set: wfConns.length > 0, connections: wfConns }));
    }
    throw new Error(`unexpected fetch ${raw}`);
  }));
  return state;
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  window.history.replaceState(null, "", "/settings?section=databases");
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("Settings → Databases", () => {
  it("lists saved connections, links Tailscale keys, excludes shared workflows from picker, and syncs add/update/remove with Loop settings", async () => {
    const user = userEvent.setup();
    const state = installApi({
      connections: [
        {
          workflow_id: WF_ONE,
          workflow_name: "workflow-one",
          lane: "",
          host: "db.example.com",
          port: 5432,
          database: "boards",
          login: "board_reader",
          tailnet_id: null,
          tailnet_label: null,
          ca_certificate: null,
          saved_at: "2026-12-28T10:00:00Z",
        },
      ],
    });
    const { Wrapper, client } = liveWrapper();
    render(
      <DocsProvider>
        <AppSidebar />
        <SettingsSurface section="databases" />
        <WorkflowDatabase
          place={{ workflowId: WF_ONE, workflowName: "workflow-one", userId: USER, owned: true, lane: "mac" }}
        />
      </DocsProvider>,
      { wrapper: Wrapper },
    );

    expect(screen.getByRole("link", { name: "Databases" })).toHaveAttribute(
      "href",
      "/settings?section=databases",
    );
    expect(document.querySelector('[data-docs-target="settings-databases"]')).toBeInTheDocument();

    const tailscaleLink = await screen.findByRole("link", { name: /Tailscale keys/i });
    expect(tailscaleLink).toHaveAttribute("href", "/settings");

    const settingsPane = document.querySelector('[data-docs-target="settings-databases"]')! as HTMLElement;
    expect(await within(settingsPane).findByText("db.example.com:5432")).toBeInTheDocument();
    expect(within(settingsPane).getByText("workflow-one")).toBeInTheDocument();
    expect(within(settingsPane).getByText("Whole workflow")).toBeInTheDocument();

    // Open Connect a database and verify shared workflow is excluded from picker.
    await user.click(within(settingsPane).getByRole("button", { name: "Connect a database" }));
    const wfPicker = within(settingsPane).getByLabelText("Workflow");
    expect(within(wfPicker).getByRole("option", { name: "workflow-one" })).toBeInTheDocument();
    expect(within(wfPicker).getByRole("option", { name: "workflow-two" })).toBeInTheDocument();
    expect(within(wfPicker).queryByRole("option", { name: "shared-only" })).toBeNull();

    // Connect a Tailscale database for workflow-one / lane mac.
    await user.selectOptions(wfPicker, WF_ONE);
    const lanePicker = within(settingsPane).getByLabelText("Lane (optional)");
    await within(lanePicker).findByRole("option", { name: "mac" });
    await user.selectOptions(lanePicker, "mac");
    await user.click(within(settingsPane).getByRole("button", { name: "Enter fields separately" }));
    fireEvent.change(within(settingsPane).getByLabelText("Server name"), {
      target: { value: "boards.tail1234.ts.net" },
    });
    fireEvent.change(within(settingsPane).getByLabelText("Database name"), { target: { value: "lanes" } });
    fireEvent.change(within(settingsPane).getByLabelText("Login"), { target: { value: "lanes_reader" } });
    fireEvent.change(within(settingsPane).getByLabelText("Password"), { target: { value: "super-secret-pw" } });
    fireEvent.change(within(settingsPane).getByLabelText("Reached by"), { target: { value: "tailscale" } });
    const keyPicker = within(settingsPane).getByLabelText("Tailscale key");
    await within(keyPicker).findByRole("option", { name: /^mac/ });
    fireEvent.change(keyPicker, { target: { value: KEY.tailnet_id } });
    await user.click(within(settingsPane).getByRole("button", { name: "Save" }));

    expect(
      await within(settingsPane).findByText("boards.tail1234.ts.net:5432"),
    ).toBeInTheDocument();
    expect(within(settingsPane).getByText(/Tailscale · mac/)).toBeInTheDocument();
    expect(state.writes[0]).toMatchObject({
      method: "PUT",
      path: `/refinement/workflows/${WF_ONE}/database?lane=mac`,
      body: {
        host: "boards.tail1234.ts.net",
        port: 5432,
        database: "lanes",
        login: "lanes_reader",
        tailnet_id: KEY.tailnet_id,
      },
    });
    // Synced with Loop settings -> Database for lane mac!
    const loopCard = screen.getByRole("region", { name: "Database · mac" });
    expect(await within(loopCard).findByText("boards.tail1234.ts.net:5432")).toBeInTheDocument();
    // Password never retained in React Query mutation cache.
    const cacheDump = JSON.stringify(client.getMutationCache().getAll().map((each) => each.state));
    expect(cacheDump).not.toContain("super-secret-pw");

    // Update the lane connection from Settings -> Databases.
    const macRow = within(settingsPane).getByText("boards.tail1234.ts.net:5432").closest("li")!;
    await user.click(within(macRow).getByRole("button", { name: "Change" }));
    fireEvent.change(within(macRow).getByLabelText("Database name"), { target: { value: "lanes_v2" } });
    fireEvent.change(within(macRow).getByLabelText("Password (optional)"), { target: { value: "secret-v2" } });
    await user.click(within(macRow).getByRole("button", { name: "Save" }));
    expect(await within(macRow).findByText("lanes_v2")).toBeInTheDocument();
    expect(await within(loopCard).findByText("lanes_v2")).toBeInTheDocument();

    // Remove the lane connection from Settings -> Databases and verify fallback in Loop settings.
    expect(within(macRow).getByRole("button", { name: "Remove" })).toHaveClass("bg-danger-soft");
    await user.click(within(macRow).getByRole("button", { name: "Remove" }));
    expect(within(macRow).getByText("The lane goes back to the workflow's database.")).toBeInTheDocument();
    expect(within(macRow).getByRole("button", { name: "Confirm removal" })).toHaveClass("bg-danger");
    await user.click(within(macRow).getByRole("button", { name: "Confirm removal" }));
    await waitFor(() => {
      expect(within(settingsPane).queryByText("boards.tail1234.ts.net:5432")).toBeNull();
    });
    expect(
      await within(loopCard).findByText("Uses the workflow's database: db.example.com:5432, boards."),
    ).toBeInTheDocument();
    expect(state.writes.at(-1)).toEqual({
      method: "DELETE",
      path: `/refinement/workflows/${WF_ONE}/database?lane=mac`,
    });
  });

  it("supports connecting a custom lane name before its first run and trims edge whitespace", async () => {
    const user = userEvent.setup();
    const state = installApi({ lanesByWorkflow: { [WF_ONE]: [], [WF_TWO]: [] } });
    const { Wrapper } = liveWrapper();
    render(
      <DocsProvider>
        <SettingsSurface section="databases" />
      </DocsProvider>,
      { wrapper: Wrapper },
    );

    const settingsPane = document.querySelector('[data-docs-target="settings-databases"]')! as HTMLElement;
    expect(await within(settingsPane).findByText("No database connections saved yet.")).toBeInTheDocument();
    await user.click(within(settingsPane).getByRole("button", { name: "Connect a database" }));
    await user.selectOptions(within(settingsPane).getByLabelText("Workflow"), WF_TWO);
    await user.selectOptions(within(settingsPane).getByLabelText("Lane (optional)"), "__custom__");
    await user.click(within(settingsPane).getByRole("button", { name: "Enter fields separately" }));
    fireEvent.change(within(settingsPane).getByLabelText("Lane name"), { target: { value: "  nightly  " } });
    fireEvent.change(within(settingsPane).getByLabelText("Server name"), { target: { value: "db.example.com" } });
    fireEvent.change(within(settingsPane).getByLabelText("Database name"), { target: { value: "evals" } });
    fireEvent.change(within(settingsPane).getByLabelText("Login"), { target: { value: "reader" } });
    fireEvent.change(within(settingsPane).getByLabelText("Password"), { target: { value: "pw" } });
    await user.click(within(settingsPane).getByRole("button", { name: "Save" }));

    expect(await within(settingsPane).findByText("Lane · nightly")).toBeInTheDocument();
    expect(state.writes[0]).toMatchObject({
      method: "PUT",
      path: `/refinement/workflows/${WF_TWO}/database?lane=nightly`,
    });
  });

  it("tells an account with no owned workflows where to create one instead of offering shared workflows", async () => {
    const user = userEvent.setup();
    installApi({
      folders: [{ folder_id: WF_SHARED, owner_id: "someone-else", name: "shared-only", created_at: "2026-12-03T00:00:00Z" }],
    });
    const { Wrapper } = liveWrapper();
    render(
      <DocsProvider>
        <SettingsSurface section="databases" />
      </DocsProvider>,
      { wrapper: Wrapper },
    );

    const settingsPane = document.querySelector('[data-docs-target="settings-databases"]')! as HTMLElement;
    await user.click(await within(settingsPane).findByRole("button", { name: "Connect a database" }));
    expect(await within(settingsPane).findByText(/You don't own any workflows yet/i)).toBeInTheDocument();
    expect(within(settingsPane).getByRole("link", { name: "Hub → Workflows" })).toHaveAttribute(
      "href",
      "/tasks?section=workflows",
    );
  });

  it("shows Retry without an empty-state placeholder when loading saved databases fails", async () => {
    const user = userEvent.setup();
    const state = installApi({
      connections: [
        {
          workflow_id: WF_ONE,
          workflow_name: "workflow-one",
          lane: "",
          host: "db.example.com",
          port: 5432,
          database: "boards",
          login: "board_reader",
          tailnet_id: null,
          tailnet_label: null,
          ca_certificate: null,
          saved_at: "2026-12-28T10:00:00Z",
        },
      ],
    });
    state.failList = true;
    const { Wrapper } = liveWrapper();
    render(
      <DocsProvider>
        <SettingsSurface section="databases" />
      </DocsProvider>,
      { wrapper: Wrapper },
    );

    const settingsPane = document.querySelector('[data-docs-target="settings-databases"]')! as HTMLElement;
    expect(await within(settingsPane).findByRole("alert")).toHaveTextContent("Could not load saved databases.");
    expect(within(settingsPane).queryByText("No database connections saved yet.")).toBeNull();

    state.failList = false;
    await user.click(within(settingsPane).getByRole("button", { name: "Retry" }));
    expect(await within(settingsPane).findByText("db.example.com:5432")).toBeInTheDocument();
  });

  it("shows a visible error when Other lane is submitted blank and keeps typed form fields while editing the custom lane name", async () => {
    const user = userEvent.setup();
    const state = installApi({ lanesByWorkflow: { [WF_ONE]: [], [WF_TWO]: [] } });
    const { Wrapper } = liveWrapper();
    render(
      <DocsProvider>
        <SettingsSurface section="databases" />
      </DocsProvider>,
      { wrapper: Wrapper },
    );

    const settingsPane = document.querySelector('[data-docs-target="settings-databases"]')! as HTMLElement;
    await user.click(await within(settingsPane).findByRole("button", { name: "Connect a database" }));
    await user.selectOptions(within(settingsPane).getByLabelText("Lane (optional)"), "__custom__");
    await user.click(within(settingsPane).getByRole("button", { name: "Enter fields separately" }));

    // Fill connection fields before typing a lane name, then submit with a blank custom lane.
    fireEvent.change(within(settingsPane).getByLabelText("Server name"), { target: { value: "db.example.com" } });
    fireEvent.change(within(settingsPane).getByLabelText("Database name"), { target: { value: "evals" } });
    fireEvent.change(within(settingsPane).getByLabelText("Login"), { target: { value: "reader" } });
    fireEvent.change(within(settingsPane).getByLabelText("Password"), { target: { value: "pw" } });
    await user.click(within(settingsPane).getByRole("button", { name: "Save" }));

    expect(await within(settingsPane).findByRole("alert")).toHaveTextContent(/lane name/i);
    expect(state.writes).toEqual([]);

    // Typing into the custom lane name input must NOT wipe the already-typed connection fields.
    fireEvent.change(within(settingsPane).getByLabelText("Lane name"), { target: { value: "mac" } });
    expect(within(settingsPane).getByLabelText("Server name")).toHaveValue("db.example.com");
    expect(within(settingsPane).getByLabelText("Database name")).toHaveValue("evals");
    expect(within(settingsPane).getByLabelText("Login")).toHaveValue("reader");
    expect(within(settingsPane).getByLabelText("Password")).toHaveValue("pw");
  });
});

it.each(["Connect", "Change"])("requires a current source and destination on Settings %s", async (mode) => {
  const source = {
    workflow_id: WF_TWO, workflow_name: "workflow-two", lane: "nightly", host: "source.example.com",
    port: 5432, database: "boards", login: "reader", tailnet_id: null, tailnet_label: null,
    ca_certificate: null, saved_at: "2026-12-28T10:00:00.123456Z",
  };
  const target = { ...source, workflow_id: WF_ONE, workflow_name: "workflow-one", lane: "mac", host: "old.example.com" };
  const state = installApi({ connections: [target, source] });
  const { Wrapper, client } = liveWrapper();
  render(<DocsProvider><SettingsSurface section="databases" /></DocsProvider>, { wrapper: Wrapper });
  const row = (await screen.findByText("old.example.com:5432")).closest("li")!;
  if (mode === "Connect") {
    fireEvent.click(screen.getByText("Connect a database"));
    fireEvent.change(await screen.findByLabelText("Lane (optional)"), { target: { value: "__custom__" } });
    fireEvent.change(screen.getByLabelText("Lane name"), { target: { value: "mac" } });
  } else {
    fireEvent.click(within(row).getByText("Change"));
  }
  fireEvent.click(screen.getByText("Copy a saved database"));
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(screen.getByText("Replace the connection for workflow-one · Lane · mac")).toBeVisible();
  /** Pick the single non-target version. */
  function selectSource() {
    const picker = screen.getByLabelText("Saved database") as HTMLSelectElement;
    expect(picker.options).toHaveLength(2);
    expect(picker.options[1].text).toContain("workflow-two · Lane · nightly");
    fireEvent.change(picker, { target: { value: picker.options[1].value } });
  }
  selectSource();
  if (mode === "Connect") {
    fireEvent.change(screen.getByLabelText("Lane name"), { target: { value: "other" } });
    expect(screen.getByText("Save")).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Lane name"), { target: { value: "  mac " } });
    selectSource();
  }
  const changed = { ...source, saved_at: "2026-12-28T10:00:00.123457Z" };
  state.connections = [target, changed];
  await client.invalidateQueries({ queryKey: refinementKeys.databases(USER) });
  await waitFor(() => expect(screen.getByText("Save")).toBeDisabled());
  selectSource();
  state.gatewayFailure = true;
  fireEvent.click(screen.getByText("Save"));
  expect(await screen.findByText(/The site didn't answer/)).toBeVisible();
  state.gatewayFailure = false;
  selectSource();
  fireEvent.click(screen.getByText("Save"));
  await waitFor(() => expect(screen.getAllByText("source.example.com:5432")).toHaveLength(2));
  expect(state.writes.at(-1)).toEqual({ method: "POST", path: `/refinement/workflows/${WF_ONE}/database?lane=mac`,
    body: { source_workflow_id: WF_TWO, source_lane: "nightly", source_saved_at: changed.saved_at } });
  expect(screen.queryByText("old.example.com:5432")).toBeNull();
});
