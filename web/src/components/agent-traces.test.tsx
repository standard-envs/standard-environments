import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

/** Answer the launch switch with *refusal*, and whether a kept-out caller has *saved* conversations. */
function launchSwitch(refusal: analysesApi.AnalysisLaunchOptions["refusal"], saved = false) {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "trace-to-skill", version: "0.1.0", targets: [], refusal });
  vi.spyOn(qaApi, "hasSavedConversations").mockResolvedValue(saved);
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
  ["the switch is off though the caller saved a trace-to-skill conversation", () => launchSwitch("off", true)],
  ["the plugin is not installed", () => vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockRejectedValue(new DatasetRequestError("unknown_plugin", 404))],
  ["the plugin is absent on a server that returns 204", () => vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue(null)],
])("shows nothing and reads no traces when %s", async (_case, arrange) => {
  arrange();
  const folders = vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);

  renderSection();

  await waitFor(() => expect(analysesApi.fetchAnalysisLaunchOptions).toHaveBeenCalled());
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  expect(screen.queryByRole("region", { name: "Agent traces" })).toBeNull();
  expect(folders).not.toHaveBeenCalled();
});

it("says in the section that the switch could not be checked, without reading traces", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockRejectedValue(new DatasetRequestError("upstream down", 503));
  const folders = vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);

  renderSection();

  const section = await screen.findByRole("region", { name: "Agent traces" });
  expect(within(section).getByRole("alert")).toHaveTextContent("Could not check whether agent traces are open to your account.");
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
  const alert = await within(section).findByRole("alert");
  expect(alert).toHaveTextContent("Could not load your trace folders.");
  expect(within(alert).getByRole("button", { name: "Retry" })).toHaveClass("button-secondary");
  expect(within(section).queryByRole("list")).toBeNull();
});

it("keeps a folder whose detail fails for another reason, with a retry styled as a button", async () => {
  launchSwitch(null);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockRejectedValue(new DatasetRequestError("upstream down", 503));

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  const alert = await within(row).findByRole("alert");
  expect(alert).toHaveTextContent("Could not load this folder.");
  expect(within(alert).getByRole("button", { name: "Retry" })).toHaveClass("button-secondary");
  expect(within(row).queryByRole("list")).toBeNull();
});

it("re-reads the folder list when the viewer's trace_folders subject changes, so a shared folder appears", async () => {
  launchSwitch(null);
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

it("drops a shared folder and the groups it showed when a later re-read answers 404, as after an unshare", async () => {
  launchSwitch(null);
  const shared = { ...FOLDER, owner_id: "u0000000-0000-4000-8000-0000000000aa", name: "Shared with me" };
  let revoked = false;
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([shared]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async () => {
    if (revoked) throw new DatasetRequestError("Trace not found", 404);
    return detail([group("ready", { group_id: "g-1", label: "session" })]);
  });

  renderSection();
  expect(await screen.findByRole("listitem", { name: "session" })).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${shared.folder_id}`));
  await act(async () => {
    FakeSource.instances.at(-1)!.emit("ready");
    await new Promise((resolve) => setTimeout(resolve));
  });
  revoked = true;
  act(() => FakeSource.instances.at(-1)!.changed([`trace_folder:${shared.folder_id}`]));

  await waitFor(() => expect(screen.queryByRole("listitem", { name: "Shared with me" })).toBeNull());
  expect(screen.queryByRole("listitem", { name: "session" })).toBeNull();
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

it.each([
  ["the folder list", `trace_folders:${USER}`, "Could not load your trace folders."],
  ["a folder's detail", `trace_folder:${FOLDER.folder_id}`, "Could not load this folder."],
])("keeps the groups it showed when a re-read of %s fails, with the alert and Retry", async (_read, subject, message) => {
  launchSwitch(null);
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
  expect(await screen.findByRole("listitem", { name: "session" })).toBeInTheDocument();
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
  expect(screen.getByRole("listitem", { name: "session" })).toBeInTheDocument();
});

it("shows no section to a caller the switch keeps out, even if their saved chats cannot be read", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "trace-to-skill", version: "0.1.0", targets: [], refusal: "off" });
  const saved = vi.spyOn(qaApi, "hasSavedConversations").mockRejectedValue(new DatasetRequestError("upstream down", 503));
  const folders = vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);

  renderSection();

  await waitFor(() => expect(saved).toHaveBeenCalled());
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  expect(screen.queryByRole("region", { name: "Agent traces" })).toBeNull();
  expect(folders).not.toHaveBeenCalled();
});

it("shows the upload drop zone with button-styled pickers and the privacy notice when open", async () => {
  launchSwitch(null);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));

  renderSection();

  const section = await screen.findByRole("region", { name: "Agent traces" });
  const dropZone = await within(section).findByRole("region", { name: "Upload traces" });
  expect(within(dropZone).getByText("Masking catches known secret shapes, not every secret or personal detail.")).toHaveClass("text-warn");
  expect(within(dropZone).getByRole("button", { name: "Choose trace files" })).toHaveClass("button-secondary");
  expect(within(dropZone).getByRole("button", { name: "Choose trace folder" })).toHaveClass("button-secondary");
  expect(within(dropZone).getByLabelText("Target folder")).toHaveValue(FOLDER.folder_id);
});

it("hides the upload drop zone while the first folder read fails and for operators refused with 404", async () => {
  launchSwitch(null);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockRejectedValue(new DatasetRequestError("upstream down", 503));

  renderSection();

  const section = await screen.findByRole("region", { name: "Agent traces" });
  await within(section).findByRole("alert");
  expect(within(section).queryByRole("region", { name: "Upload traces" })).toBeNull();
});

it("excludes shared folders from the target picker and lets a sharee upload into a new folder instead", async () => {
  launchSwitch(null);
  const shared = { ...FOLDER, folder_id: "f0000000-0000-4000-8000-000000000099", owner_id: "someone-else", name: "Shared with me" };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([shared]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...shared, groups: [] });
  const upload = vi.spyOn(tracesApi, "uploadTraceGroup").mockResolvedValue(group("uploaded", { group_id: "g-new", label: "fresh-run" }));

  renderSection();

  const dropZone = await screen.findByRole("region", { name: "Upload traces" });
  expect(within(dropZone).queryByLabelText("Target folder")).toBeNull();
  const folderInput = within(dropZone).getByLabelText("New folder name");
  const fileInput = within(dropZone).getByLabelText("Trace files input") as HTMLInputElement;
  const traceFile = new File(['{"type":"user"}\n'], "lead.jsonl", { type: "application/x-ndjson" });

  // Dropping/picking with a blank new folder name shows an inline alert and sends nothing.
  fireEvent.change(fileInput, { target: { files: [traceFile] } });
  expect(await within(dropZone).findByRole("alert")).toHaveTextContent("Enter a folder name before uploading.");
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
  launchSwitch(null);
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
  expect(await within(screen.getByRole("listitem", { name: "Refactors" })).findByText("uploaded")).toBeInTheDocument();

  const readsBeforeEvent = readFolder.mock.calls.length;
  groups = [group("ready", { group_id: "g-drop", label: "sess-1", lane_count: 2 })];
  act(() => FakeSource.instances.at(-1)!.changed([`trace_folder:${FOLDER.folder_id}`]));

  await waitFor(() => expect(within(screen.getByRole("listitem", { name: "sess-1" })).getByText("ready")).toBeInTheDocument());
  expect(readFolder.mock.calls.length).toBe(readsBeforeEvent + 1);
});

it("shows the server refusal in an alert when uploading fails", async () => {
  launchSwitch(null);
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
  launchSwitch(null);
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
  launchSwitch(null);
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
  launchSwitch(null);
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
  launchSwitch(null);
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
  launchSwitch(null);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([FOLDER]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue(detail([]));
  const upload = vi.spyOn(tracesApi, "uploadTraceGroup");

  renderSection();
  const dropZone = await screen.findByRole("region", { name: "Upload traces" });
  fireEvent.change(screen.getByLabelText("Target folder"), { target: { value: "__new__" } });

  const createReader = vi.fn();
  fireEvent.drop(dropZone, {
    dataTransfer: {
      items: [{ kind: "file", webkitGetAsEntry: () => ({ isFile: false, isDirectory: true, fullPath: "/wrap", createReader }), getAsFile: () => null }],
      files: [],
    },
  });

  expect(await screen.findByRole("alert")).toHaveTextContent("Enter a folder name before uploading.");
  expect(createReader).not.toHaveBeenCalled();
  expect(upload).not.toHaveBeenCalled();
});
