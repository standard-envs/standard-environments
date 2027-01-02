import { readFileSync } from "node:fs";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as apiKeysApi from "@/data/api-keys-client";
import * as apiKeyHooks from "@/data/api-keys-hooks";
import type { ApiKey, CreatedApiKey } from "@/data/api-keys-client";
import * as api from "@/data/client";
import { DatasetRequestError } from "@/data/dataset-client";
import * as plugins from "@/data/plugin-settings-client";
import * as qaApi from "@/data/task-qa-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { TraceFolderDetail, TraceFolderShare, TraceGroup } from "@/data/traces-client";
import * as downloads from "@/lib/download";
import * as identityStore from "@/lib/identity-store";
import { loads, loadsSent, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { FakeSource, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { AgentTraces } from "./agent-traces";
import { AGY_ID, WORKFLOW_PLUGIN_HREF, workflowCredential, workflowPluginCard } from "./workflow-proxy-line.test-support";

vi.mock("../../../services/zero/src/schema", async () => (await import("@/lib/zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("@/lib/zero-reads.test-support")).queriesModule);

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

/** Mount the section with the tab's live stream, as My tasks mounts it. */
function renderSection() {
  const { Wrapper } = liveWrapper();
  return render(<AgentTraces />, { wrapper: Wrapper });
}

const originalClipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue([]);
  vi.spyOn(apiKeysApi, "fetchApiKeys").mockResolvedValue([]);
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(plugins, "fetchPluginSettings").mockResolvedValue([]);
});
afterEach(() => {
  if (originalClipboard) Object.defineProperty(navigator, "clipboard", originalClipboard);
  else Reflect.deleteProperty(navigator, "clipboard");
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("shows the viewer’s Plugins pick above a shared-only workflow list", async () => {
  const shared = { ...FOLDER, owner_id: "another-user" };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([shared]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...shared, groups: [] });
  vi.mocked(plugins.fetchOwnPluginPicks).mockResolvedValue([workflowPluginCard(AGY_ID)]);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([workflowCredential()]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  const link = await screen.findByRole("link", { name: "Change Workflow refinement plugin pick in Settings" });
  expect(link).toHaveAttribute("href", WORKFLOW_PLUGIN_HREF);
  expect(link.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(await screen.findByText("antigravity-cli · gemini-3-pro")).toBeVisible();
  expect(await screen.findByText("my-agy-login (OAuth subscription)")).toBeVisible();
});

it("summarizes lane and run counts on level 1 without calling runs or inferring running totals", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  const runsSpy = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([]);
  vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue([{
    name: "mac",
    runs: 3,
    has_open_run: true,
    newest: {
      run_id: "r-live", workflow_id: FOLDER.folder_id, lane: "mac", folder: "2026-12-22-000000-r-live",
      name: "live-run", source_url: null, started_at: "2026-12-22T00:00:00Z",
      last_event_at: "2026-12-22T00:02:00Z", ended_at: null, session_count: 1, step_count: 1, total_tokens: null,
      estimated_cost_usd: null,
    },
  }]);

  renderSection();

  const folder = await screen.findByRole("listitem", { name: "Refactors" });
  expect(within(folder).getByRole("link", { name: "Refactors" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${FOLDER.folder_id}`,
  );
  expect(await within(folder).findByText("1 lane · 3 runs")).toBeInTheDocument();
  expect(within(folder).queryByText(/running/i)).not.toBeInTheDocument();
  expect(within(folder).queryByText("No uploads yet.")).not.toBeInTheDocument();
  expect(runsSpy).not.toHaveBeenCalled();
  expect(streamSubjects()).not.toContain("trace_run:r-live");
  expect(streamSubjects()).not.toContain(`gateway_calls:${USER}`);
});

it("summarizes each folder's uploaded groups on level 1 and links to level 2 where rows are listed", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([
    group("uploaded"), group("converting"), group("ready", { lane_count: 1 }), group("failed", { failure: "no lead lane in the upload" }),
  ]));

  renderSection();

  const folder = await screen.findByRole("listitem", { name: "Refactors" });
  expect(await within(folder).findByText("4 uploaded groups")).toBeInTheDocument();
  expect(within(folder).getByRole("link", { name: "Refactors" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${FOLDER.folder_id}`,
  );
  expect(within(folder).queryByRole("link", { name: "Open ready session" })).not.toBeInTheDocument();
});

it.each(["contributor", "lab", "admin", "dev"] as const)("opens uploads for %s without asking a plugin for access", async (role) => {
  identityStore.setIdentity(identityStore.PRESETS[role]);
  const launch = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue(null);
  const saved = vi.spyOn(qaApi, "hasSavedConversations");
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([]);

  renderSection();

  expect(await screen.findByLabelText("New workflow name")).toBeVisible();
  expect(screen.getByText("No workflows yet.")).toBeVisible();
  expect(launch).not.toHaveBeenCalled();
  expect(saved).not.toHaveBeenCalled();
});

it.each([404, 503])("keeps the section and offers a retry when the folder list returns %i", async (status) => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockRejectedValue(new DatasetRequestError("upstream down", status));

  renderSection();

  const section = await screen.findByRole("region", { name: "Workflows list" });
  const alert = await within(section).findByRole("alert");
  expect(alert).toHaveTextContent("Could not load your workflows.");
  expect(within(alert).getByRole("button", { name: "Retry" })).toHaveClass("button-secondary");
  expect(within(section).queryByRole("list")).toBeNull();
});

it("keeps a folder whose detail fails for another reason, with a retry styled as a button", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockRejectedValue(new DatasetRequestError("upstream down", 503));

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  const alert = await within(row).findByRole("alert");
  expect(alert).toHaveTextContent("Could not load this workflow.");
  expect(within(alert).getByRole("button", { name: "Retry" })).toHaveClass("button-secondary");
  expect(within(row).queryByRole("list")).toBeNull();
});

it("re-reads the folder list when the viewer's trace_folders subject changes, so a shared folder appears", async () => {
  const shared = { ...FOLDER, folder_id: "f0000000-0000-4000-8000-000000000003", owner_id: "someone-else", name: "Shared with me" };
  let stored = [FOLDER];
  const list = vi.spyOn(tracesApi, "fetchTraceFolders").mockImplementation(async () => stored);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async (id) => ({ ...(id === shared.folder_id ? shared : FOLDER), groups: [] }));

  renderSection();
  expect(await screen.findByRole("listitem", { name: "Refactors" })).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folders:${USER}`));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });
  const before = list.mock.calls.length;

  stored = [FOLDER, shared];
  act(() => FakeSource.instances.at(-1)!.changed([`trace_folders:${USER}`]));

  expect(await screen.findByRole("listitem", { name: "Shared with me" })).toBeInTheDocument();
  expect(list.mock.calls.length).toBe(before + 1);
});

it("drops a folder row whose detail answers 404, as it does once the folder is deleted or unshared", async () => {
  const gone = { ...FOLDER, folder_id: "f0000000-0000-4000-8000-000000000002", name: "Gone" };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER, gone]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async (id) => {
    if (id === gone.folder_id) throw new DatasetRequestError("Trace not found", 404);
    return detail([group("ready")]);
  });

  renderSection();

  expect(await screen.findByText("1 uploaded group")).toBeInTheDocument();
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  expect(screen.queryByRole("listitem", { name: "Gone" })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("drops a shared folder and its summary when a later re-read answers 404, as after an unshare", async () => {
  const shared = { ...FOLDER, owner_id: "u0000000-0000-4000-8000-0000000000aa", name: "Shared with me" };
  let revoked = false;
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([shared]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async () => {
    if (revoked) throw new DatasetRequestError("Trace not found", 404);
    return detail([group("ready", { group_id: "g-1", label: "session" })]);
  });

  renderSection();
  expect(await screen.findByText("1 uploaded group")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${shared.folder_id}`));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });
  revoked = true;
  act(() => FakeSource.instances.at(-1)!.changed([`trace_folder:${shared.folder_id}`]));

  await waitFor(() => expect(screen.queryByRole("listitem", { name: "Shared with me" })).toBeNull());
  expect(screen.queryByText("1 uploaded group")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("re-reads a folder when its trace_folder subject changes, so its upload count updates without a reload", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  let stored = [group("converting", { group_id: "g-1", label: "session" })];
  const read = vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async () => detail(stored));

  renderSection();
  expect(await screen.findByText("1 uploaded group")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toEqual(expect.arrayContaining([`trace_folders:${USER}`, `trace_folder:${FOLDER.folder_id}`])));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });
  const before = read.mock.calls.length;

  stored = [
    group("ready", { group_id: "g-1", label: "session" }),
    group("uploaded", { group_id: "g-2", label: "second" }),
  ];
  act(() => FakeSource.instances.at(-1)!.changed([`trace_folder:${FOLDER.folder_id}`]));

  await waitFor(() => expect(screen.getByText("2 uploaded groups")).toBeInTheDocument());
  expect(read.mock.calls.length).toBe(before + 1);
});

it("says so when the caller has no trace folders", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([]);

  renderSection();

  const section = await screen.findByRole("region", { name: "Workflows list" });
  expect(await within(section).findByText("No workflows yet.")).toBeInTheDocument();
});

it.each([
  ["the folder list", `trace_folders:${USER}`, "Could not load your workflows."],
  ["a folder's detail", `trace_folder:${FOLDER.folder_id}`, "Could not load this workflow."],
])("keeps the groups it showed when a re-read of %s fails, with the alert and Retry", async (_read, subject, message) => {
  let down = false;
  vi.spyOn(tracesApi, "fetchTraceFolders").mockImplementation(async () => {
    if (down && subject.startsWith("trace_folders:")) throw new DatasetRequestError("upstream down", 503);
    return [FOLDER];
  });
  vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async () => {
    if (down && subject.startsWith("trace_folder:")) throw new DatasetRequestError("upstream down", 503);
    return detail([group("ready", { group_id: "g-1", label: "session" })]);
  });

  renderSection();
  expect(await screen.findByText("1 uploaded group")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(subject));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });
  down = true;
  act(() => FakeSource.instances.at(-1)!.changed([subject]));

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent(message);
  expect(within(alert).getByRole("button", { name: "Retry" })).toBeInTheDocument();
  expect(screen.getByText("1 uploaded group")).toBeInTheDocument();
});

it("shows the upload drop zone with button-styled pickers and the privacy notice when open", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));

  renderSection();

  const section = await screen.findByRole("region", { name: "Workflows list" });
  const dropZone = await within(section).findByRole("region", { name: "Upload traces" });
  expect(section).not.toHaveClass("surface-card");
  expect(dropZone).toHaveClass("surface-card");
  expect(within(dropZone).getByText("Masking catches known secret shapes, not every secret or personal detail.")).toHaveClass("text-warn", "bg-warn-dim");
  expect(within(section).getByRole("button", { name: "Create workflow" })).toHaveClass("rounded-full", "bg-accent", "text-accent-fg");
  for (const name of ["Choose trace files", "Choose trace folder", "Setup"]) {
    expect(within(name === "Setup" ? section : dropZone).getByRole("button", { name })).toHaveClass("rounded-full", "bg-action-soft", "text-action-soft-fg");
  }
  expect(within(dropZone).getByLabelText("Target workflow")).toHaveValue(FOLDER.folder_id);
});

it("hides the upload drop zone while the first folder read fails", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockRejectedValue(new DatasetRequestError("upstream down", 503));

  renderSection();

  const section = await screen.findByRole("region", { name: "Workflows list" });
  await within(section).findByRole("alert");
  expect(within(section).queryByRole("region", { name: "Upload traces" })).toBeNull();
});

it("excludes shared folders from the target picker and lets a sharee upload into a new folder instead", async () => {
  const shared = { ...FOLDER, folder_id: "f0000000-0000-4000-8000-000000000099", owner_id: "someone-else", name: "Shared with me" };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([shared]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...shared, groups: [] });
  const upload = vi.spyOn(tracesApi, "uploadTraceGroup").mockResolvedValue(group("uploaded", { group_id: "g-new", label: "fresh-run" }));

  renderSection();

  const dropZone = await screen.findByRole("region", { name: "Upload traces" });
  expect(within(dropZone).queryByLabelText("Target workflow")).toBeNull();
  const folderInput = within(dropZone).getByLabelText("New workflow name");
  const fileInput = within(dropZone).getByLabelText("Trace files input") as HTMLInputElement;
  const traceFile = new File(['{"type":"user"}\n'], "lead.jsonl", { type: "application/x-ndjson" });

  // Dropping/picking with a blank new workflow name shows an inline alert and sends nothing.
  fireEvent.change(fileInput, { target: { files: [traceFile] } });
  expect(await within(dropZone).findByRole("alert")).toHaveTextContent("Enter a workflow name before uploading.");
  expect(upload).not.toHaveBeenCalled();

  fireEvent.change(folderInput, { target: { value: "  My uploads  " } });
  fireEvent.change(within(dropZone).getByLabelText("Trace label (optional)"), { target: { value: "fresh-run" } });
  fireEvent.change(fileInput, { target: { files: [traceFile] } });

  await waitFor(() => expect(upload).toHaveBeenCalledWith(expect.objectContaining({
    folder: "My uploads",
    folderId: undefined,
    label: "fresh-run",
    files: [{ path: "lead.jsonl", file: traceFile }],
  })));
  expect(await within(dropZone).findByRole("status")).toHaveTextContent("Uploaded fresh-run.");
});

it("uploads a dropped folder recursively via webkitGetAsEntry and updates status via live events without polling", async () => {
  let groups: TraceGroup[] = [];
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  const readFolder = vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async () => detail(groups));
  const lead = new File(['{"lead":true}\n'], "sess-1.jsonl");
  const lane = new File(['{"sub":true}\n'], "lane-1.jsonl");
  const upload = vi.spyOn(tracesApi, "uploadTraceGroup").mockImplementation(async () => {
    const created = group("uploaded", { group_id: "g-drop", label: "sess-1", lane_count: 2 });
    groups = [created];
    return created;
  });

  renderSection();
  const dropZone = await screen.findByRole("region", { name: "Upload traces" });
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${FOLDER.folder_id}`));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });

  /** Minimal FileSystemEntry stub matching browser directory drag-and-drop. */
  function fileEntry(fullPath: string, file: File) {
    return { isFile: true, isDirectory: false, fullPath, file: (cb: (f: File) => void) => cb(file) };
  }
  /** Minimal FileSystemDirectoryEntry stub returning *children* on its first readEntries call. */
  function dirEntry(fullPath: string, children: unknown[]) {
    return {
      isFile: false,
      isDirectory: true,
      fullPath,
      createReader: () => {
        let done = false;
        return { readEntries: (cb: (entries: unknown[]) => void) => { cb(done ? [] : children); done = true; } };
      },
    };
  }
  const tree = dirEntry("/export", [
    fileEntry("/export/sess-1.jsonl", lead),
    dirEntry("/export/sess-1", [
      dirEntry("/export/sess-1/subagents", [fileEntry("/export/sess-1/subagents/lane-1.jsonl", lane)]),
    ]),
  ]);

  fireEvent.drop(dropZone, {
    dataTransfer: { items: [{ webkitGetAsEntry: () => tree }], files: [] },
  });

  await waitFor(() => expect(upload).toHaveBeenCalledWith(expect.objectContaining({
    folderId: FOLDER.folder_id,
    folder: undefined,
    files: [
      { path: "export/sess-1.jsonl", file: lead },
      { path: "export/sess-1/subagents/lane-1.jsonl", file: lane },
    ],
  })));
  expect(await within(screen.getByRole("listitem", { name: "Refactors" })).findByText("1 uploaded group")).toBeInTheDocument();

  const readsBeforeEvent = readFolder.mock.calls.length;
  groups = [
    group("ready", { group_id: "g-drop", label: "sess-1", lane_count: 2 }),
    group("uploaded", { group_id: "g-drop-2", label: "sess-2", lane_count: 1 }),
  ];
  act(() => FakeSource.instances.at(-1)!.changed([`trace_folder:${FOLDER.folder_id}`]));

  await waitFor(() => expect(within(screen.getByRole("listitem", { name: "Refactors" })).getByText("2 uploaded groups")).toBeInTheDocument());
  expect(readFolder.mock.calls.length).toBe(readsBeforeEvent + 1);
});

it("shows the server refusal in an alert when uploading fails", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  vi.spyOn(tracesApi, "uploadTraceGroup").mockRejectedValue(new DatasetRequestError("unsupported trace group layout", 422));

  renderSection();

  const dropZone = await screen.findByRole("region", { name: "Upload traces" });
  const fileInput = within(dropZone).getByLabelText("Trace files input") as HTMLInputElement;
  fireEvent.change(fileInput, { target: { files: [new File(["hi"], "notes.txt")] } });

  expect(await within(dropZone).findByRole("alert")).toHaveTextContent("unsupported trace group layout");
});

it("ignores a second upload triggered in the same tick while one is already starting", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  let finish!: (value: TraceGroup) => void;
  const upload = vi.spyOn(tracesApi, "uploadTraceGroup").mockImplementation(
    () => new Promise<TraceGroup>((resolve) => { finish = resolve; }),
  );

  renderSection();
  const dropZone = await screen.findByRole("region", { name: "Upload traces" });
  const fileInput = within(dropZone).getByLabelText("Trace files input") as HTMLInputElement;
  const file = new File(['{"lead":1}\n'], "lead.jsonl");

  act(() => {
    fireEvent.change(fileInput, { target: { files: [file] } });
    fireEvent.change(fileInput, { target: { files: [file] } });
  });
  expect(upload).toHaveBeenCalledTimes(1);

  await act(async () => { finish(group("uploaded", { group_id: "g-once", label: "lead" })); });
  expect(await within(dropZone).findByRole("status")).toHaveTextContent("Uploaded lead.");
});

it("keeps both directory entries and plain file items on a mixed drop instead of discarding directories", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  const lead = new File(['{"lead":true}\n'], "sess-2.jsonl");
  const lane = new File(['{"sub":true}\n'], "lane-2.jsonl");
  const upload = vi.spyOn(tracesApi, "uploadTraceGroup").mockResolvedValue(group("uploaded", { group_id: "g-mix", label: "sess-2" }));

  renderSection();
  const dropZone = await screen.findByRole("region", { name: "Upload traces" });

  const subDir = {
    isFile: false,
    isDirectory: true,
    fullPath: "/sess-2",
    createReader: () => {
      let done = false;
      return {
        readEntries: (cb: (entries: unknown[]) => void) => {
          cb(done ? [] : [{
            isFile: false,
            isDirectory: true,
            fullPath: "/sess-2/subagents",
            createReader: () => {
              let subDone = false;
              return {
                readEntries: (subCb: (entries: unknown[]) => void) => {
                  subCb(subDone ? [] : [{ isFile: true, isDirectory: false, fullPath: "/sess-2/subagents/lane-2.jsonl", file: (fCb: (f: File) => void) => fCb(lane) }]);
                  subDone = true;
                },
              };
            },
          }]);
          done = true;
        },
      };
    },
  };

  fireEvent.drop(dropZone, {
    dataTransfer: {
      items: [
        { kind: "file", webkitGetAsEntry: () => null, getAsFile: () => lead },
        { kind: "file", webkitGetAsEntry: () => subDir, getAsFile: () => null },
      ],
      files: [lead],
    },
  });

  await waitFor(() => expect(upload).toHaveBeenCalledWith(expect.objectContaining({
    files: [
      { path: "sess-2.jsonl", file: lead },
      { path: "sess-2/subagents/lane-2.jsonl", file: lane },
    ],
  })));
});

it("captures all dropped entries synchronously before awaiting filesystem reads", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  const upload = vi.spyOn(tracesApi, "uploadTraceGroup").mockResolvedValue(group("uploaded", { group_id: "g-sync", label: "lead" }));

  renderSection();
  const dropZone = await screen.findByRole("region", { name: "Upload traces" });
  const lead = new File(['{"lead":1}\n'], "lead.jsonl");
  const lane = new File(['{"lane":2}\n'], "a.jsonl");

  let storeClosed = false;
  const leadEntry = {
    isFile: true,
    isDirectory: false,
    fullPath: "/lead.jsonl",
    file: (cb: (f: File) => void) => {
      queueMicrotask(() => {
        storeClosed = true;
        cb(lead);
      });
    },
  };
  const subDirEntry = {
    isFile: false,
    isDirectory: true,
    fullPath: "/lead",
    createReader: () => {
      let done = false;
      return {
        readEntries: (cb: (entries: unknown[]) => void) => {
          cb(done ? [] : [{
            isFile: false,
            isDirectory: true,
            fullPath: "/lead/subagents",
            createReader: () => {
              let subDone = false;
              return {
                readEntries: (subCb: (entries: unknown[]) => void) => {
                  subCb(subDone ? [] : [{ isFile: true, isDirectory: false, fullPath: "/lead/subagents/a.jsonl", file: (fCb: (f: File) => void) => fCb(lane) }]);
                  subDone = true;
                },
              };
            },
          }]);
          done = true;
        },
      };
    },
  };

  fireEvent.drop(dropZone, {
    dataTransfer: {
      items: [
        { kind: "file", webkitGetAsEntry: () => (storeClosed ? null : leadEntry), getAsFile: () => null },
        { kind: "file", webkitGetAsEntry: () => (storeClosed ? null : subDirEntry), getAsFile: () => null },
      ],
      files: [],
    },
  });

  await waitFor(() => expect(upload).toHaveBeenCalledWith(expect.objectContaining({
    files: [
      { path: "lead.jsonl", file: lead },
      { path: "lead/subagents/a.jsonl", file: lane },
    ],
  })));
});

it("reserves busy and disables pickers while walking a dropped directory so a picker cannot race", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  const upload = vi.spyOn(tracesApi, "uploadTraceGroup").mockResolvedValue(group("uploaded", { group_id: "g-walk", label: "lead" }));

  renderSection();
  const dropZone = await screen.findByRole("region", { name: "Upload traces" });
  const lead = new File(['{"lead":1}\n'], "lead.jsonl");
  const pickerFile = new File(['{"other":1}\n'], "other.jsonl");

  let finishRead: (() => void) | null = null;
  const dirEntry = {
    isFile: false,
    isDirectory: true,
    fullPath: "/wrap",
    createReader: () => {
      let done = false;
      return {
        readEntries: (cb: (entries: unknown[]) => void) => {
          if (done) {
            cb([]);
            return;
          }
          done = true;
          finishRead = () => cb([{ isFile: true, isDirectory: false, fullPath: "/wrap/lead.jsonl", file: (fCb: (f: File) => void) => fCb(lead) }]);
        },
      };
    },
  };

  fireEvent.drop(dropZone, {
    dataTransfer: {
      items: [{ kind: "file", webkitGetAsEntry: () => dirEntry, getAsFile: () => null }],
      files: [],
    },
  });

  expect(screen.getByRole("button", { name: "Choose trace files" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Choose trace folder" })).toBeDisabled();

  const fileInput = screen.getByLabelText("Trace files input");
  fireEvent.change(fileInput, { target: { files: [pickerFile] } });
  expect(upload).not.toHaveBeenCalled();

  finishRead!();
  await waitFor(() => expect(upload).toHaveBeenCalledTimes(1));
  expect(upload).toHaveBeenCalledWith(expect.objectContaining({
    files: [{ path: "wrap/lead.jsonl", file: lead }],
  }));
});

it("validates a blank new folder name before walking a dropped directory", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  const upload = vi.spyOn(tracesApi, "uploadTraceGroup");

  renderSection();
  const dropZone = await screen.findByRole("region", { name: "Upload traces" });
  fireEvent.change(screen.getByLabelText("Target workflow"), { target: { value: "__new__" } });

  const createReader = vi.fn();
  fireEvent.drop(dropZone, {
    dataTransfer: {
      items: [{ kind: "file", webkitGetAsEntry: () => ({ isFile: false, isDirectory: true, fullPath: "/wrap", createReader }), getAsFile: () => null }],
      files: [],
    },
  });

  expect(await screen.findByRole("alert")).toHaveTextContent("Enter a workflow name before uploading.");
  expect(createReader).not.toHaveBeenCalled();
  expect(upload).not.toHaveBeenCalled();
});

/** Build a live or revoked API key row matching `api-keys-client.ts`. */
function keyRow(overrides: Partial<ApiKey> = {}): ApiKey {
  return {
    prefix: "abc123def456",
    startsWith: "ge-sk-abc123def456",
    label: "My research",
    workflowId: FOLDER.folder_id,
    createdAt: "2026-12-22T01:00:00Z",
    lastUsedAt: null,
    expiresAt: "2027-03-22T01:00:00Z",
    revokedAt: null,
    reachesModels: true,
    ...overrides,
  };
}

/** Build a `POST /settings/api-keys` creation response. */
function createdKey(secret: string, overrides: Partial<ApiKey> = {}): CreatedApiKey {
  const apiKey = keyRow(overrides);
  return { key: secret, apiKey, reachesModels: true, gatewayBaseUrl: null };
}

/** The one-time key notice naming *workflow*. */
async function findKeyNotice(workflow: string): Promise<HTMLElement> {
  const text = await screen.findByText(`Copy this key for ${workflow} now. It is not shown again.`);
  return text.closest<HTMLElement>("[role=status]")!;
}

/** Open the create form and submit *name*. */
async function submitWorkflow(name: string) {
  fireEvent.click(await screen.findByRole("button", { name: "Create workflow" }));
  fireEvent.change(screen.getByLabelText("Workflow name"), { target: { value: name } });
  fireEvent.click(screen.getByRole("button", { name: "Create" }));
}

/** Open Refactors' Setup panel, name a key and return its row and button. */
async function openKeyForm(label: string) {
  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Setup" }));
  fireEvent.change(within(row).getByLabelText("Key name"), { target: { value: label } });
  return { row, create: within(row).getByRole("button", { name: "Create key" }) };
}

/** A promise with its settlers, for a request a test holds open. */
function held<T>() {
  let resolve!: (value: T) => void;
  let reject!: (cause: Error) => void;
  const promise = new Promise<T>((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}

it("creates a workflow, shows its id, one-time key, terminal commands, and Claude Code prompt without the key", async () => {
  const created = {
    folder_id: "f0000000-0000-4000-8000-000000000010",
    owner_id: USER,
    name: "My research",
    created_at: "2026-12-22T01:00:00Z",
  };
  const secret = "ge-sk-abc123def456.supersecretvalue";
  const createFolder = vi.spyOn(tracesApi, "createTraceFolder").mockResolvedValue(created);
  const createKey = vi.spyOn(apiKeysApi, "createApiKey").mockResolvedValue(
    createdKey(secret, { workflowId: created.folder_id, label: "My research" }),
  );
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([created]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...created, groups: [] });
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });

  renderSection();

  fireEvent.click(await screen.findByRole("button", { name: "Create workflow" }));
  fireEvent.change(screen.getByLabelText("Workflow name"), { target: { value: "  My research  " } });
  fireEvent.click(screen.getByRole("button", { name: "Create" }));

  await waitFor(() => expect(createFolder).toHaveBeenCalledWith("My research"));
  await waitFor(() => expect(createKey).toHaveBeenCalledWith("My research", null, created.folder_id));

  const panel = await screen.findByRole("region", { name: "Workflow setup" });
  expect(within(panel).getByText(created.folder_id)).toBeVisible();
  expect(within(panel).queryByText(/Only accounts that can write/)).toBeNull();
  const notice = await findKeyNotice("My research");
  expect(within(notice).getByText(secret)).toBeVisible();
  expect(notice).toHaveClass("border-warn");
  expect(panel).not.toContainElement(notice);

  const expectedApi = `${window.location.origin}/api/ge`;
  const terminal = within(panel).getByLabelText("Your terminal commands");
  expect(terminal.textContent).toContain(`se auth --url ${expectedApi}`);
  expect(terminal.textContent).toContain("se workflow connect 'My research'");
  const lane = within(panel).getByLabelText(/Lane or process name/);
  const connectLine = () => terminal.textContent?.split("\n")[1];
  expect(connectLine()).toBe("se workflow connect 'My research'");
  for (const [typed, given] of [
    ["  general ", "general"], ["night run", "'night run'"], ["$(id)", "'$(id)'"], ["user's", "'user'\\''s'"],
  ]) {
    fireEvent.change(lane, { target: { value: typed } });
    expect(connectLine()).toBe(`se workflow connect 'My research' --lane ${given}`);
  }
  fireEvent.change(lane, { target: { value: " " } });
  expect(connectLine()).toBe("se workflow connect 'My research'");
  expect(within(panel).getByText(/1\. Paste this into Claude Code/)).toBeVisible();
  expect(within(panel).getByText(/2\. Run these in your own terminal/)).toHaveTextContent(
    "se auth asks for an API key (from Settings → API keys, or this workflow's key); se workflow connect asks for this workflow's key:",
  );

  const prompt = within(panel).getByLabelText("Claude Code setup prompt");
  expect(Boolean(prompt.compareDocumentPosition(terminal) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
  expect(prompt.textContent).toContain("1. uv tool install --upgrade standardenvs\n");
  expect(prompt.textContent).toContain('workflow "My research"');
  expect(prompt.textContent).not.toContain(created.folder_id);
  expect(prompt.textContent).toContain("claude plugin marketplace add standard-envs/live-traces");
  expect(prompt.textContent).toContain("claude plugin install live-traces");
  expect(prompt.textContent).not.toContain("/plugin");
  expect(prompt.textContent).not.toContain(secret);
  expect(prompt.textContent).toMatch(/do not ask/i);
  expect(prompt.textContent).toMatch(/restart claude code/i);

  expect(screen.getByRole("button", { name: "Create workflow" })).toBeDisabled();

  fireEvent.click(within(panel).getByRole("button", { name: "Copy id" }));
  fireEvent.click(within(notice).getByRole("button", { name: "Copy key" }));
  fireEvent.click(within(panel).getByRole("button", { name: "Copy prompt" }));
  expect(writeText).toHaveBeenNthCalledWith(1, created.folder_id);
  expect(writeText).toHaveBeenNthCalledWith(2, secret);
  expect(writeText).toHaveBeenNthCalledWith(3, prompt.textContent);

  fireEvent.click(within(panel).getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("region", { name: "Workflow setup" })).toBeNull();
  expect(screen.getByText(secret)).toBeVisible();
  fireEvent.click(within(notice).getByRole("button", { name: "I have copied it" }));
  expect(screen.queryByText(secret)).toBeNull();
  expect(screen.getByRole("button", { name: "Create workflow" })).toBeEnabled();
});

it("starts the next new workflow's panel with no lane from the last one", async () => {
  const first = { ...FOLDER, folder_id: "f0000000-0000-4000-8000-000000000011", name: "First" };
  const second = { ...FOLDER, folder_id: "f0000000-0000-4000-8000-000000000012", name: "Second" };
  vi.spyOn(tracesApi, "createTraceFolder").mockResolvedValueOnce(first).mockResolvedValueOnce(second);
  vi.spyOn(apiKeysApi, "createApiKey").mockResolvedValue(createdKey("ge-sk-one.secret"));
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([]);
  renderSection();

  await submitWorkflow(first.name);
  await findKeyNotice(first.name);
  fireEvent.change(screen.getByLabelText(/Lane or process name/), { target: { value: "general" } });
  expect(screen.getByLabelText("Your terminal commands")).toHaveTextContent("--lane general");
  fireEvent.click(screen.getByRole("button", { name: "I have copied it" }));

  await submitWorkflow(second.name);
  await findKeyNotice(second.name);
  const commands = screen.getByLabelText("Your terminal commands");
  expect(commands).toHaveTextContent("se workflow connect Second");
  expect(commands).not.toHaveTextContent("--lane");
});

it("lists only this workflow's live keys behind Setup and lets the owner create another", async () => {
  const matching = keyRow({ prefix: "aaa111bbb222", startsWith: "ge-sk-aaa111bbb222", label: "laptop" });
  const otherWorkflow = keyRow({ prefix: "ccc333ddd444", startsWith: "ge-sk-ccc333ddd444", label: "other-wf", workflowId: "f-other" });
  const revoked = keyRow({ prefix: "eee555fff666", startsWith: "ge-sk-eee555fff666", label: "revoked-key", revokedAt: "2026-12-22T01:30:00Z" });
  const listKeys = vi.spyOn(apiKeysApi, "fetchApiKeys").mockResolvedValue([matching, otherWorkflow, revoked]);
  const createKey = vi.spyOn(apiKeysApi, "createApiKey").mockResolvedValue(
    createdKey("ge-sk-new999.secret", { prefix: "new999", startsWith: "ge-sk-new999", label: "ci-box" }),
  );
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  // Collapsed by default on existing rows so the row stays compact.
  expect(within(row).queryByText("laptop")).toBeNull();

  fireEvent.click(within(row).getByRole("button", { name: "Setup" }));
  expect(await within(row).findByText("laptop")).toBeVisible();
  expect(within(row).getByText("ge-sk-aaa111bbb222…")).toBeVisible();
  expect(within(row).queryByText("other-wf")).toBeNull();
  expect(within(row).queryByText("revoked-key")).toBeNull();
  expect(listKeys).toHaveBeenCalledTimes(1);

  fireEvent.change(within(row).getByLabelText("Key name"), { target: { value: "ci-box" } });
  const createBtn = within(row).getByRole("button", { name: "Create key" });
  fireEvent.click(createBtn);

  await waitFor(() => expect(createKey).toHaveBeenCalledWith("ci-box", null, FOLDER.folder_id));
  expect(within(await findKeyNotice("Refactors")).getByText("ge-sk-new999.secret")).toBeVisible();
  // One unacknowledged secret at a time.
  expect(createBtn).toBeDisabled();
});

it("shows no keys, no Setup button, and no key form for a shared workflow", async () => {
  const shared = { ...FOLDER, folder_id: "f-shared", owner_id: "someone-else", name: "Shared workflow" };
  vi.spyOn(apiKeysApi, "fetchApiKeys").mockResolvedValue([
    keyRow({ workflowId: shared.folder_id, label: "should-not-show" }),
  ]);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([shared]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...shared, groups: [] });

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Shared workflow" });
  expect(within(row).queryByRole("button", { name: "Setup" })).toBeNull();
  expect(within(row).queryByText("should-not-show")).toBeNull();
  expect(within(row).queryByText(shared.folder_id)).toBeNull();
  expect(within(row).queryByRole("button", { name: "Create key" })).toBeNull();
  expect(within(row).queryByRole("button", { name: "Actions for Shared workflow" })).toBeNull();
});

it("keeps the created workflow and shows an alert when creating its initial key fails", async () => {
  const created = {
    folder_id: "f0000000-0000-4000-8000-000000000020",
    owner_id: USER,
    name: "Rate limited",
    created_at: "2026-12-22T01:00:00Z",
  };
  vi.spyOn(tracesApi, "createTraceFolder").mockResolvedValue(created);
  vi.spyOn(apiKeysApi, "createApiKey").mockRejectedValue(
    new apiKeysApi.SettingsRequestError("at most 5 keys an hour; try again later", 429),
  );
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([created]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...created, groups: [] });

  renderSection();

  fireEvent.click(await screen.findByRole("button", { name: "Create workflow" }));
  fireEvent.change(screen.getByLabelText("Workflow name"), { target: { value: "Rate limited" } });
  fireEvent.click(screen.getByRole("button", { name: "Create" }));

  const panel = await screen.findByRole("region", { name: "Workflow setup" });
  expect(within(panel).getByText(created.folder_id)).toBeVisible();
  expect(within(panel).getByRole("alert")).toHaveTextContent("at most 5 keys an hour; try again later");
});

it("lets a lab account create a workflow without calling createApiKey", async () => {
  identityStore.setIdentity(identityStore.PRESETS.lab);
  const labUser = identityStore.PRESETS.lab.userId;
  const created = {
    folder_id: "f0000000-0000-4000-8000-000000000030",
    owner_id: labUser,
    name: "Lab workflow",
    created_at: "2026-12-22T01:00:00Z",
  };
  vi.spyOn(tracesApi, "createTraceFolder").mockResolvedValue(created);
  const createKey = vi.spyOn(apiKeysApi, "createApiKey");
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([created]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...created, groups: [] });

  renderSection();

  fireEvent.click(await screen.findByRole("button", { name: "Create workflow" }));
  fireEvent.change(screen.getByLabelText("Workflow name"), { target: { value: "Lab workflow" } });
  fireEvent.click(screen.getByRole("button", { name: "Create" }));

  const panel = await screen.findByRole("region", { name: "Workflow setup" });
  expect(within(panel).getByText(created.folder_id)).toBeVisible();
  expect(within(panel).queryByRole("button", { name: "Create key" })).toBeNull();
  expect(within(panel).getByText("Only accounts that can write can create a key.")).toHaveClass("text-warn");
  expect(createKey).not.toHaveBeenCalled();
});

it.each([
  ["refuses the write", { writeText: vi.fn().mockRejectedValue(new Error("denied")) }],
  ["is missing", undefined],
])("says a copy failed when the clipboard %s", async (_case, clipboard) => {
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: clipboard });
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Setup" }));
  fireEvent.click(within(row).getByRole("button", { name: "Copy id" }));

  expect(await within(row).findByRole("button", { name: "Copy failed" })).toBeVisible();
  expect(within(row).queryByRole("button", { name: "Copied" })).toBeNull();
});

it("keeps the secret when Setup is collapsed while its key request is pending", async () => {
  const request = held<CreatedApiKey>();
  vi.spyOn(apiKeysApi, "createApiKey").mockReturnValue(request.promise);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));

  renderSection();
  const { row, create } = await openKeyForm("ci-box");
  fireEvent.click(create);
  expect(await within(row).findByRole("button", { name: "Creating…" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Create workflow" })).toBeDisabled();

  fireEvent.click(within(row).getByRole("button", { name: "Setup" }));
  expect(within(row).queryByRole("region", { name: "Workflow setup" })).toBeNull();
  await act(async () => { request.resolve(createdKey("ge-sk-pending99.secret")); });

  const notice = await findKeyNotice("Refactors");
  expect(within(notice).getByText("ge-sk-pending99.secret")).toBeVisible();
  expect(screen.getByRole("button", { name: "Create workflow" })).toBeDisabled();
  fireEvent.click(within(notice).getByRole("button", { name: "I have copied it" }));
  expect(screen.queryByText("ge-sk-pending99.secret")).toBeNull();
  expect(screen.getByRole("button", { name: "Create workflow" })).toBeEnabled();
});

it("scrolls a new key's notice into view, since the row that asked can be far below it", async () => {
  const scrolled = vi.fn();
  Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value: scrolled });
  onTestFinished(() => void delete (Element.prototype as Partial<Element>).scrollIntoView);
  vi.spyOn(apiKeysApi, "createApiKey").mockResolvedValue(createdKey("ge-sk-far.secret"));
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));

  renderSection();
  fireEvent.click((await openKeyForm("ci-box")).create);

  const notice = await findKeyNotice("Refactors");
  expect(scrolled.mock.contexts).toEqual([notice]);
});

it("says Creating… in a new workflow's panel, and no other, while its first key is made", async () => {
  const created = { ...FOLDER, folder_id: "f0000000-0000-4000-8000-000000000010", name: "My research" };
  const key = held<CreatedApiKey>();
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  vi.spyOn(tracesApi, "createTraceFolder").mockResolvedValue(created);
  const createKey = vi.spyOn(apiKeysApi, "createApiKey").mockReturnValue(key.promise);

  renderSection();

  const { row } = await openKeyForm("laptop");
  await submitWorkflow("My research");
  await waitFor(() => expect(createKey).toHaveBeenCalled());

  const panel = screen.getAllByRole("region", { name: "Workflow setup" }).find((region) => !row.contains(region))!;
  expect(within(panel).getByRole("button", { name: "Creating…" })).toBeDisabled();
  expect(within(row).getByRole("button", { name: "Create key" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();

  await act(async () => key.resolve(createdKey("ge-sk-abc.secret", { workflowId: created.folder_id })));

  expect(await findKeyNotice("My research")).toBeVisible();
  expect(within(panel).getByRole("button", { name: "Create key" })).toBeDisabled();
});

it("cuts a long name's first key label between characters, not through one", async () => {
  const name = `${"x".repeat(99)}😀 tail`;
  vi.spyOn(tracesApi, "createTraceFolder").mockResolvedValue({ ...FOLDER, name });
  const createKey = vi.spyOn(apiKeysApi, "createApiKey").mockResolvedValue(createdKey("ge-sk-long.secret"));
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([]);

  renderSection();
  await submitWorkflow(name);
  await waitFor(() => expect(createKey).toHaveBeenCalled());

  expect(createKey.mock.calls[0]![0]).toBe(`${"x".repeat(99)}😀`);
});

it("keeps no secret in the create hook once the notice is dismissed", async () => {
  const realHook = apiKeyHooks.useCreateApiKey;
  let held: string | undefined;
  vi.spyOn(apiKeyHooks, "useCreateApiKey").mockImplementation(
    /** The real hook, noting the secret it holds on each render. */ (userId, current) => {
      const create = realHook(userId, current);
      held = create.data?.key;
      return create;
    },
  );
  vi.spyOn(tracesApi, "createTraceFolder").mockResolvedValue(FOLDER);
  vi.spyOn(apiKeysApi, "createApiKey").mockResolvedValue(createdKey("ge-sk-gone.secret"));
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([]);

  renderSection();
  await submitWorkflow("Refactors");
  const notice = await findKeyNotice("Refactors");
  expect(held).toBe("ge-sk-gone.secret");
  fireEvent.click(within(notice).getByRole("button", { name: "I have copied it" }));

  await waitFor(() => expect(held).toBeUndefined());
});

it("refuses a key from another panel while a workflow is being created", async () => {
  const created = { ...FOLDER, folder_id: "f0000000-0000-4000-8000-000000000040", name: "Second" };
  const folder = held<typeof created>();
  vi.spyOn(tracesApi, "createTraceFolder").mockReturnValue(folder.promise);
  const createKey = vi.spyOn(apiKeysApi, "createApiKey").mockImplementation(
    async (label, _days, workflowId) => createdKey(`ge-sk-${label}.secret`, { workflowId }),
  );
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));

  renderSection();
  const { create } = await openKeyForm("row-key");
  await submitWorkflow("Second");
  expect(create).toBeDisabled();
  fireEvent.click(create);
  await act(async () => { folder.resolve(created); });

  expect(within(await findKeyNotice("Second")).getByText("ge-sk-Second.secret")).toBeVisible();
  expect(createKey.mock.calls).toEqual([["Second", null, created.folder_id]]);
  expect(create).toBeDisabled();
});

it("keeps an uncopied secret when its workflow's row answers 404", async () => {
  let gone = false;
  vi.spyOn(apiKeysApi, "createApiKey").mockResolvedValue(createdKey("ge-sk-orphan.secret"));
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async () => {
    if (gone) throw new DatasetRequestError("Trace not found", 404);
    return detail([]);
  });

  renderSection();
  fireEvent.click((await openKeyForm("ci-box")).create);
  expect(await screen.findByText("ge-sk-orphan.secret")).toBeVisible();
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${FOLDER.folder_id}`));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });
  gone = true;
  act(() => FakeSource.instances.at(-1)!.changed([`trace_folder:${FOLDER.folder_id}`]));

  await waitFor(() => expect(screen.queryByRole("listitem", { name: "Refactors" })).toBeNull());
  expect(screen.getByText("ge-sk-orphan.secret")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "I have copied it" }));
  expect(screen.getByRole("button", { name: "Create workflow" })).toBeEnabled();
});

it("shows a failed retry's own error, and none while the retry runs", async () => {
  const created = { ...FOLDER, folder_id: "f0000000-0000-4000-8000-000000000050", name: "Retried" };
  const retry = held<CreatedApiKey>();
  vi.spyOn(tracesApi, "createTraceFolder").mockResolvedValue(created);
  vi.spyOn(apiKeysApi, "createApiKey")
    .mockRejectedValueOnce(new apiKeysApi.SettingsRequestError("first failure", 429))
    .mockReturnValueOnce(retry.promise);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([]);

  renderSection();
  await submitWorkflow("Retried");
  const panel = await screen.findByRole("region", { name: "Workflow setup" });
  expect(await within(panel).findByRole("alert")).toHaveTextContent("first failure");

  fireEvent.change(within(panel).getByLabelText("Key name"), { target: { value: "again" } });
  fireEvent.click(within(panel).getByRole("button", { name: "Create key" }));
  await waitFor(() => expect(within(panel).queryByRole("alert")).toBeNull());
  await act(async () => { retry.reject(new apiKeysApi.SettingsRequestError("second failure", 503)); });

  expect(await within(panel).findByRole("alert")).toHaveTextContent("second failure");
  expect(within(panel).getByRole("button", { name: "Create key" })).toBeEnabled();
});

it("sends one request for two Create key clicks before a re-render", async () => {
  const createKey = vi.spyOn(apiKeysApi, "createApiKey").mockResolvedValue(createdKey("ge-sk-once.secret"));
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));

  renderSection();
  const { create } = await openKeyForm("ci-box");
  act(() => { fireEvent.click(create); fireEvent.click(create); });

  expect(await screen.findByText("ge-sk-once.secret")).toBeVisible();
  expect(createKey).toHaveBeenCalledTimes(1);
});

it("keeps the typed name and its error when creating the workflow fails, and frees the slot", async () => {
  vi.spyOn(tracesApi, "createTraceFolder").mockRejectedValue(new DatasetRequestError("name already used", 409));
  const createKey = vi.spyOn(apiKeysApi, "createApiKey");
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([]);

  renderSection();
  await submitWorkflow("Taken");

  expect(await screen.findByRole("alert")).toHaveTextContent("name already used");
  expect(screen.getByLabelText("Workflow name")).toHaveValue("Taken");
  expect(screen.getByRole("button", { name: "Create" })).toBeEnabled();
  expect(createKey).not.toHaveBeenCalled();
});


it("offers rename, share, download and delete actions to the workflow owner", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
    "Rename…",
    "Share…",
    "Export workflow (.zip)",
    "Delete…",
  ]);
});

it("saves a workflow's zip from its row only once all of it came", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  const saved = vi.spyOn(downloads, "saveBlob").mockImplementation(/** Keep the browser out of it. */ () => {});
  let body!: ReadableStreamDefaultController<Uint8Array>;
  const fetched = vi.fn(
    async () => new Response(new ReadableStream<Uint8Array>({ start: (controller) => { body = controller; } })),
  );
  vi.stubGlobal("fetch", fetched);
  renderSection();
  const row = await screen.findByRole("listitem", { name: FOLDER.name });
  /** Choose Download in the row's menu, and let the first piece arrive. */
  const choose = async () => {
    fireEvent.click(within(row).getByRole("button", { name: `Actions for ${FOLDER.name}` }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Export workflow (.zip)" }));
    expect(await within(row).findByText("Downloading…")).toBeInTheDocument();
    body.enqueue(new Uint8Array([80, 75]));
  };

  await choose();
  expect(fetched).toHaveBeenCalledWith(`/api/ge/workflows/${FOLDER.folder_id}/archive`, { cache: "no-store" });
  body.error(new TypeError("network error"));
  expect(await within(row).findByRole("alert")).toHaveTextContent("The download broke off. Try again.");
  expect(within(row).queryByText("Downloading…")).toBeNull();
  expect(saved).not.toHaveBeenCalled();

  await choose();
  expect(within(row).queryByRole("alert")).toBeNull();
  body.close();
  await waitFor(() => expect(saved).toHaveBeenCalledWith(`${FOLDER.name}.zip`, expect.any(Blob)));
  expect((saved.mock.calls[0][1] as Blob).size).toBe(2);
});

it("renames an owned workflow from its row with the trimmed name", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  const rename = vi
    .spyOn(tracesApi, "renameTraceFolder")
    .mockResolvedValue({ ...FOLDER, name: "Renamed" });

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Rename…" }));
  const input = within(row).getByLabelText("Workflow name");
  expect(input).toHaveValue("Refactors");
  fireEvent.change(input, { target: { value: "  Renamed  " } });
  fireEvent.click(within(row).getByRole("button", { name: "Save" }));

  await waitFor(() => expect(rename).toHaveBeenCalledWith(FOLDER.folder_id, "Renamed"));
  const renamed = await screen.findByRole("listitem", { name: "Renamed" });
  expect(within(renamed).queryByLabelText("Workflow name")).toBeNull();
});

it("reads a renamed workflow again with no live notice, since its own page takes the name from that read", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  const read = vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  vi.spyOn(tracesApi, "renameTraceFolder").mockResolvedValue({ ...FOLDER, name: "Renamed" });

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Rename…" }));
  fireEvent.change(within(row).getByLabelText("Workflow name"), { target: { value: "Renamed" } });
  fireEvent.click(within(row).getByRole("button", { name: "Save" }));

  await screen.findByRole("listitem", { name: "Renamed" });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
});

it("shows a refused rename as an alert and keeps its form", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  vi.spyOn(tracesApi, "renameTraceFolder").mockRejectedValue(
    new DatasetRequestError("you already have a workflow with that name", 409),
  );

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Rename…" }));
  fireEvent.change(within(row).getByLabelText("Workflow name"), { target: { value: "Taken" } });
  fireEvent.click(within(row).getByRole("button", { name: "Save" }));

  expect(await within(row).findByRole("alert")).toHaveTextContent(
    "you already have a workflow with that name",
  );
  expect(within(row).getByLabelText("Workflow name")).toHaveValue("Taken");
});

it("closes the created workflow's setup panel when that workflow is deleted from its row", async () => {
  const lab = identityStore.PRESETS.lab;
  identityStore.setIdentity(lab);
  const created = {
    folder_id: "f0000000-0000-4000-8000-000000000020",
    owner_id: lab.userId,
    name: "Lab walk",
    created_at: "2026-12-22T02:00:00Z",
  };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([created]);
  vi.spyOn(tracesApi, "createTraceFolder").mockResolvedValue(created);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...created, groups: [] });
  vi.spyOn(tracesApi, "deleteTraceFolder").mockResolvedValue(undefined);

  renderSection();
  fireEvent.click(await screen.findByRole("button", { name: "Create workflow" }));
  fireEvent.change(screen.getByLabelText("Workflow name"), { target: { value: "Lab walk" } });
  fireEvent.click(screen.getByRole("button", { name: "Create" }));
  expect(await screen.findByRole("region", { name: "Workflow setup" })).toBeVisible();
  const row = await screen.findByRole("listitem", { name: "Lab walk" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Lab walk" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  fireEvent.click(within(row).getByRole("button", { name: "Delete" }));

  await waitFor(() => expect(screen.queryByRole("listitem", { name: "Lab walk" })).toBeNull());
  expect(screen.queryByRole("region", { name: "Workflow setup" })).toBeNull();
});

it("puts a new workflow's setup away when its delete starts, keeps its one-time key, and opens Setup again after a refusal", async () => {
  const request = held<void>();
  const secret = "ge-sk-abc123def456.supersecretvalue";
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  vi.spyOn(tracesApi, "createTraceFolder").mockResolvedValue(FOLDER);
  vi.spyOn(apiKeysApi, "createApiKey").mockResolvedValue(
    createdKey(secret, { workflowId: FOLDER.folder_id, label: FOLDER.name }),
  );
  vi.spyOn(tracesApi, "deleteTraceFolder").mockReturnValue(request.promise);

  renderSection();
  fireEvent.click(await screen.findByRole("button", { name: "Create workflow" }));
  fireEvent.change(screen.getByLabelText("Workflow name"), { target: { value: FOLDER.name } });
  fireEvent.click(screen.getByRole("button", { name: "Create" }));
  await findKeyNotice(FOLDER.name);
  expect(screen.getByRole("region", { name: "Workflow setup" })).toBeVisible();
  const row = await screen.findByRole("listitem", { name: FOLDER.name });
  fireEvent.click(within(row).getByRole("button", { name: `Actions for ${FOLDER.name}` }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  fireEvent.click(within(row).getByRole("button", { name: "Delete" }));

  expect(await within(row).findByText("Deleting…")).toBeVisible();
  expect(screen.queryByRole("region", { name: "Workflow setup" })).toBeNull();
  expect(screen.getByText(secret)).toBeVisible();
  await act(async () => { request.reject(new DatasetRequestError("Trace not found", 404)); });
  expect(await within(row).findByRole("alert")).toHaveTextContent("Trace not found");
  fireEvent.click(within(row).getByRole("button", { name: "Setup" }));
  expect(within(row).getByRole("region", { name: "Workflow setup" })).toBeVisible();
  expect(screen.getByText(secret)).toBeVisible();
});

it("shares a workflow by email, lists recipients and removes one", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  let shares = [
    { user_id: "u-2", email: "reader@example.com", display_name: "Reader" },
  ];
  vi.spyOn(tracesApi, "fetchTraceFolderShares").mockImplementation(async () => shares);
  const share = vi.spyOn(tracesApi, "shareTraceFolder").mockImplementation(async (_id, email) => {
    shares = [...shares, { user_id: "u-3", email, display_name: "New reader" }];
  });
  const unshare = vi.spyOn(tracesApi, "unshareTraceFolder").mockImplementation(async (_id, userId) => {
    shares = shares.filter((person) => person.user_id !== userId);
  });

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Share…" }));
  const dialog = await screen.findByRole("dialog", { name: "Share workflow" });
  expect(await within(dialog).findByText("Reader")).toBeVisible();
  expect(within(dialog).getByText("reader@example.com")).toBeVisible();
  expect(within(dialog).getByText(/^Share Refactors/)).toHaveTextContent(
    "They can read its groups, lanes and runs, and its repository, settings and refinement results if it has them. They cannot change anything.",
  );
  fireEvent.change(within(dialog).getByLabelText("Account email"), {
    target: { value: " new@example.com " },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "Share" }));

  await waitFor(() => expect(share).toHaveBeenCalledWith(FOLDER.folder_id, "new@example.com"));
  expect(await within(dialog).findByText("New reader")).toBeVisible();
  expect(within(dialog).getByRole("status")).toHaveClass("text-ok");
  expect(within(dialog).getByLabelText("Account email")).toHaveValue("");
  const reader = (await within(dialog).findByText("Reader")).closest("li")!;
  fireEvent.click(within(reader).getByRole("button", { name: "Remove" }));
  await waitFor(() => expect(unshare).toHaveBeenCalledWith(FOLDER.folder_id, "u-2"));
  await waitFor(() => expect(within(dialog).queryByText("Reader")).toBeNull());
  fireEvent.click(within(dialog).getByRole("button", { name: "Done" }));
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("keeps a typed email when removing a recipient", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  let shares = [
    { user_id: "u-2", email: "reader@example.com", display_name: "Reader" },
  ];
  vi.spyOn(tracesApi, "fetchTraceFolderShares").mockImplementation(async () => shares);
  const unshare = vi.spyOn(tracesApi, "unshareTraceFolder").mockImplementation(async (_id, userId) => {
    shares = shares.filter((person) => person.user_id !== userId);
  });

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Share…" }));
  const dialog = await screen.findByRole("dialog", { name: "Share workflow" });
  expect(await within(dialog).findByText("Reader")).toBeVisible();
  fireEvent.change(within(dialog).getByLabelText("Account email"), {
    target: { value: "kept@example.com" },
  });
  const reader = within(dialog).getByText("Reader").closest("li")!;
  fireEvent.click(within(reader).getByRole("button", { name: "Remove" }));

  await waitFor(() => expect(unshare).toHaveBeenCalledWith(FOLDER.folder_id, "u-2"));
  await waitFor(() => expect(within(dialog).queryByText("Reader")).toBeNull());
  expect(within(dialog).getByLabelText("Account email")).toHaveValue("kept@example.com");
});

it("waits for the sharee list read before allowing Share", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  const reading = held<TraceFolderShare[]>();
  vi.spyOn(tracesApi, "fetchTraceFolderShares").mockReturnValue(reading.promise);

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Share…" }));
  const dialog = await screen.findByRole("dialog", { name: "Share workflow" });
  fireEvent.change(within(dialog).getByLabelText("Account email"), {
    target: { value: "reader@example.com" },
  });
  const shareButton = within(dialog).getByRole("button", { name: "Share" });
  expect(shareButton).toBeDisabled();
  await act(async () => { reading.resolve([]); });
  await waitFor(() => expect(shareButton).toBeEnabled());
});

it("keeps the email and shows the server refusal in the share dialog", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  vi.spyOn(tracesApi, "fetchTraceFolderShares").mockResolvedValue([]);
  vi.spyOn(tracesApi, "shareTraceFolder").mockRejectedValue(
    new DatasetRequestError(
      "Use the exact email of one active GE account. The recipient must sign in first; duplicate emails need an administrator to resolve them.",
      422,
    ),
  );

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Share…" }));
  const dialog = await screen.findByRole("dialog", { name: "Share workflow" });
  expect(await within(dialog).findByText("Not shared with anyone.")).toBeVisible();
  fireEvent.change(within(dialog).getByLabelText("Account email"), {
    target: { value: "missing@example.com" },
  });
  fireEvent.click(within(dialog).getByRole("button", { name: "Share" }));

  expect(await within(dialog).findByRole("alert")).toHaveTextContent(
    "Use the exact email of one active GE account.",
  );
  expect(within(dialog).getByLabelText("Account email")).toHaveValue("missing@example.com");
});

it("hides an owned workflow's body, stops its reads and removes its row at once while delete succeeds", async () => {
  const request = held<void>();
  const readFolders = vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  const readDetail = vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(
    detail([group("ready", { group_id: "g-1", label: "ready session" })]),
  );
  const remove = vi.spyOn(tracesApi, "deleteTraceFolder").mockReturnValue(request.promise);

  renderSection();

  expect(await screen.findByText("1 uploaded group")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${FOLDER.folder_id}`));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });
  const row = screen.getByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  const service = readFileSync("../services/api/src/ge_api/services/data_removals.py", "utf8");
  const days = /^KEPT_DAYS = (\d+)$/m.exec(service)![1];
  expect(within(row).getByText(/Delete "Refactors"\?/)).toHaveTextContent(
    `It leaves the list now for you and everyone you shared it with. Its runs and saved traces are deleted ${days} days later. Stored files of uploaded traces are removed later by cleanup. Its keys stop working at once.`,
  );
  fireEvent.click(within(row).getByRole("button", { name: "Keep" }));
  expect(remove).not.toHaveBeenCalled();
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  fireEvent.click(within(row).getByRole("button", { name: "Delete" }));

  expect(remove).toHaveBeenCalledWith(FOLDER.folder_id);
  expect(await within(row).findByRole("status")).toHaveTextContent("Deleting…");
  expect(screen.queryByText("1 uploaded group")).toBeNull();
  expect(within(row).queryByRole("button", { name: "Setup" })).toBeNull();
  await waitFor(() => expect(streamSubjects()).not.toContain(`trace_folder:${FOLDER.folder_id}`));
  const detailReads = readDetail.mock.calls.length;
  const listReads = readFolders.mock.calls.length;
  expect(screen.queryByText("Could not load this workflow.")).toBeNull();

  await act(async () => { request.resolve(undefined); });

  await waitFor(() => expect(screen.queryByRole("listitem", { name: "Refactors" })).toBeNull());
  expect(readDetail.mock.calls.length).toBe(detailReads);
  expect(readFolders.mock.calls.length).toBe(listReads);
});

it("puts an open rename form away while a delete runs, so nothing can be saved to it", async () => {
  const request = held<void>();
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  vi.spyOn(tracesApi, "deleteTraceFolder").mockReturnValue(request.promise);

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Rename…" }));
  expect(within(row).getByLabelText("Workflow name")).toBeVisible();
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  fireEvent.click(within(row).getByRole("button", { name: "Delete" }));

  expect(await within(row).findByRole("status")).toHaveTextContent("Deleting…");
  expect(within(row).queryByLabelText("Workflow name")).toBeNull();
  await act(async () => { request.resolve(undefined); });
  await waitFor(() => expect(screen.queryByRole("listitem", { name: "Refactors" })).toBeNull());
});

it("restores the row and shows the server refusal when delete fails", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(
    detail([group("ready", { group_id: "g-1", label: "ready session" })]),
  );
  vi.spyOn(tracesApi, "deleteTraceFolder").mockRejectedValue(
    new DatasetRequestError("Trace not found", 404),
  );

  renderSection();

  expect(await screen.findByText("1 uploaded group")).toBeInTheDocument();
  const row = await screen.findByRole("listitem", { name: "Refactors" });
  fireEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  fireEvent.click(within(row).getByRole("button", { name: "Delete" }));

  expect(await within(row).findByRole("alert")).toHaveTextContent("Trace not found");
  expect(within(row).getByText("1 uploaded group")).toBeInTheDocument();
  expect(screen.getByRole("listitem", { name: "Refactors" })).toBeInTheDocument();
});

/** How each row of the mark table is arranged: the workflow list read answers as the row names. */
const MARK_STATES: Record<string, () => Promise<unknown>> = {
  "list pending": async () => {
    const read = vi.spyOn(tracesApi, "fetchTraceFolders").mockReturnValue(new Promise(() => undefined));
    renderSection();
    await waitFor(() => expect(read).toHaveBeenCalled());
  },
  "list read failed": async () => {
    vi.spyOn(tracesApi, "fetchTraceFolders").mockRejectedValue(new Error("unavailable"));
    renderSection();
    await screen.findByText("Could not load your workflows.");
  },
  "list read": async () => {
    vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([]);
    renderSection();
    await screen.findByText("No workflows yet.");
  },
};

it("has an arrangement for every tasks-workflows row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("tasks-workflows").map((row) => row.state).sort());
});

it.each(markCases("tasks-workflows"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/tasks?section=workflows");
  await MARK_STATES[state]();
  if (marks) await loadsSent(marks);
  expect(loads()).toHaveLength(marks);
});
