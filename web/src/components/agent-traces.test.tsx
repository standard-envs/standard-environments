import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import { DatasetRequestError } from "@/data/dataset-client";
import * as qaApi from "@/data/task-qa-client";
import * as tracesApi from "@/data/traces-client";
import type { TraceFolderDetail, TraceGroup } from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { FakeSource, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { AgentTraces } from "./agent-traces";

const USER = identityStore.PRESETS.contributor.userId;
const FOLDER = { folder_id: "f0000000-0000-4000-8000-000000000001", owner_id: USER, name: "Refactors", created_at: "2026-12-04T10:00:00Z" };

/** One group of the folder as the API returns it. */
function group(status: TraceGroup["status"], overrides: Partial<TraceGroup> = {}): TraceGroup {
  return {
    group_id: `g-${status}`, folder_id: FOLDER.folder_id, label: `${status} session`, source: "claude-code",
    status, failure: null, uploaded_at: "2026-12-04T11:00:00Z", byte_count: 2048, lane_count: 3, ...overrides,
  };
}

/** The folder detail holding *groups*. */
function detail(groups: TraceGroup[]): TraceFolderDetail {
  return { ...FOLDER, groups };
}

/** Answer the launch switch with *refusal*, and the kept-out caller's saved conversations as none. */
function launchSwitch(refusal: analysesApi.AnalysisLaunchOptions["refusal"]) {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "trace-to-skill", version: "0.1.0", targets: [], refusal });
  vi.spyOn(qaApi, "hasSavedConversations").mockResolvedValue(false);
}

/** Mount the section with the tab's live stream, as My tasks mounts it. */
function renderSection() {
  const { Wrapper } = liveWrapper();
  return render(<AgentTraces />, { wrapper: Wrapper });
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

it("lists each folder's groups with a colored status, the failure reason and a button to the group", async () => {
  launchSwitch(null);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([
    group("uploaded"), group("converting"), group("ready", { lane_count: 1 }), group("failed", { failure: "no lead lane in the upload" }),
  ]));

  renderSection();

  const folder = await screen.findByRole("listitem", { name: "Refactors" });
  const tones = { uploaded: "text-muted", converting: "text-accent", ready: "text-ok", failed: "text-err" } as const;
  for (const [status, tone] of Object.entries(tones)) {
    const row = await within(folder).findByRole("listitem", { name: `${status} session` });
    expect(within(row).getByText(status)).toHaveClass(tone);
    expect(within(row).getByRole("link", { name: `Open ${status} session` })).toHaveAttribute("href", `/tasks/traces/g-${status}`);
  }
  const ready = within(folder).getByRole("listitem", { name: "ready session" });
  expect(within(ready).getByText(/^1 lane ·/)).toBeInTheDocument();
  const failed = within(folder).getByRole("listitem", { name: "failed session" });
  expect(within(failed).getByText("no lead lane in the upload")).toHaveClass("text-err");
});

it.each([
  ["the switch is off and the caller saved nothing", () => launchSwitch("off")],
  ["the switch is admins only", () => launchSwitch("admins_only")],
  ["the plugin is not installed", () => vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockRejectedValue(new DatasetRequestError("unknown_plugin", 400))],
])("shows nothing and reads no traces when %s", async (_case, arrange) => {
  arrange();
  const folders = vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);

  renderSection();

  await waitFor(() => expect(analysesApi.fetchAnalysisLaunchOptions).toHaveBeenCalled());
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  expect(screen.queryByRole("region", { name: "Agent traces" })).toBeNull();
  expect(folders).not.toHaveBeenCalled();
});

it("shows nothing to an operator the switch lets in, since the trace API refuses operators with 404", async () => {
  launchSwitch(null);
  const folders = vi.spyOn(tracesApi, "fetchTraceFolders").mockRejectedValue(new DatasetRequestError("Trace not found", 404));

  renderSection();

  await waitFor(() => expect(folders).toHaveBeenCalled());
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  expect(screen.queryByRole("region", { name: "Agent traces" })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("keeps the section and offers a retry when the folder list fails for another reason", async () => {
  launchSwitch(null);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockRejectedValue(new DatasetRequestError("upstream down", 503));

  renderSection();

  const section = await screen.findByRole("region", { name: "Agent traces" });
  expect(await within(section).findByRole("alert")).toHaveTextContent("Could not load your trace folders.");
});

it("drops a folder row whose detail answers 404, as it does once the folder is deleted or unshared", async () => {
  launchSwitch(null);
  const gone = { ...FOLDER, folder_id: "f0000000-0000-4000-8000-000000000002", name: "Gone" };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER, gone]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async (id) => {
    if (id === gone.folder_id) throw new DatasetRequestError("Trace not found", 404);
    return detail([group("ready")]);
  });

  renderSection();

  expect(await screen.findByRole("listitem", { name: "ready session" })).toBeInTheDocument();
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  expect(screen.queryByRole("listitem", { name: "Gone" })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("re-reads a folder when its trace_folder subject changes, so a status moves without a reload", async () => {
  launchSwitch(null);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  let stored: TraceGroup["status"] = "converting";
  const read = vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async () => detail([group(stored, { group_id: "g-1", label: "session" })]));

  renderSection();
  const row = await screen.findByRole("listitem", { name: "session" });
  expect(within(row).getByText("converting")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toEqual(expect.arrayContaining([`trace_folders:${USER}`, `trace_folder:${FOLDER.folder_id}`])));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });
  const before = read.mock.calls.length;

  stored = "ready";
  act(() => FakeSource.instances.at(-1)!.changed([`trace_folder:${FOLDER.folder_id}`]));

  await waitFor(() => expect(within(screen.getByRole("listitem", { name: "session" })).getByText("ready")).toBeInTheDocument());
  expect(read.mock.calls.length).toBe(before + 1);
});

it("says so when the caller has no trace folders", async () => {
  launchSwitch(null);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([]);

  renderSection();

  const section = await screen.findByRole("region", { name: "Agent traces" });
  expect(await within(section).findByText("No trace folders yet.")).toBeInTheDocument();
});
