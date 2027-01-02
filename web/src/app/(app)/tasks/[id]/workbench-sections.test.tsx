import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { Task } from "@/contracts";
import * as authoringApi from "@/data/authoring-client";
import * as api from "@/data/client";
import * as benchmarks from "@/data/custom-benchmarks-client";
import * as datasetApi from "@/data/dataset-client";
import * as personNamesApi from "@/data/person-names-client";
import { stubAgentRoster } from "@/data/roster.test-support";
import * as lanesApi from "@/data/run-groups-client";
import * as startEnvApi from "@/data/start-env-client";
import { IdentityProvider } from "@/lib/identity";
import type { TaskSection } from "@/lib/task-links";
import { loads, loadsSent, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

import TaskWorkbenchPage from "./page";
import { Workbench } from "./workbench";

const navigation = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => navigation }));

const lazyHold = vi.hoisted(() => ({
  author: undefined as { promise: Promise<void>; released: boolean } | undefined,
}));

const layoutState = vi.hoisted(() => ({ omitCriteria: false }));

vi.mock("@/data/layouts", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/data/layouts")>();
  const withoutCriteria = {
    ...actual.workbenchLayout,
    slots: Object.fromEntries(
      Object.entries(actual.workbenchLayout.slots).filter(([slot]) => slot !== "criteria"),
    ),
  };
  return {
    ...actual,
    get workbenchLayout() {
      return layoutState.omitCriteria ? withoutCriteria : actual.workbenchLayout;
    },
  };
});

vi.mock("@/modules/instruction-editor/module", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/modules/instruction-editor/module")>();
  const Actual = actual.default;
  /** Hold the instruction editor while a test's chunk gate is pending. */
  function HeldInstruction(props: Parameters<typeof Actual>[0]) {
    const hold = lazyHold.author;
    if (hold && !hold.released) throw hold.promise;
    return <Actual {...props} />;
  }
  return { ...actual, default: HeldInstruction };
});

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const DIGEST = `sha256:${"a".repeat(64)}`;
const VIEWER = "dev-contributor";
/** An imported benchmark task as `loadTaskPreviewWorkspace` maps it for a non-owner. */
const TASK: Task = {
  id: TASK_ID, org: "mercor", name: "apex-0001", version: "3", digest: DIGEST,
  title: "Reconcile the Q3 ledger", instruction: "Reconcile every ledger entry.",
  domain: "finance", state: "accepted", visibility: "benchmark", harborVersion: "1.4",
  contributorId: "corpus", updatedAt: "2026-08-21T12:00:00Z", apps: [], gate: [],
  gatePassed: false, gateEvidence: null, provenance: "benchmark_reference", canEdit: false,
  canRun: true, archiveDigest: `sha256:${"b".repeat(64)}`, taskToml: "[environment]\ncpus = 2\n",
};
const SECTIONS = ["Instruction", "Criteria", "Environment", "Files", "Runs", "Gate checks"];

/** IntersectionObserver stand-in that reports a section near only when the test says so. */
class FakeObserver {
  static instances: FakeObserver[] = [];
  readonly targets: Element[] = [];
  /** Keep the callback and register this observer for the test to drive. */
  constructor(readonly callback: IntersectionObserverCallback, readonly options?: IntersectionObserverInit) {
    FakeObserver.instances.push(this);
  }
  /** Record *target* so a test can report it near. */
  observe(target: Element) { this.targets.push(target); }
  /** No-op: the fake keeps every target. */
  unobserve() {}
  /** No-op: the fake keeps every target. */
  disconnect() {}
  /** Nothing is queued; tests deliver entries through the callback. */
  takeRecords() { return []; }
}

/** The elements `scrollIntoView` was called on, in call order. */
function scrolledTo(): unknown[] {
  return vi.mocked(Element.prototype.scrollIntoView).mock.contexts;
}

/** Reports the named section as within reach of the pane's viewport. */
function scrollNear(section: string) {
  const region = screen.getByRole("region", { name: section });
  const observer = FakeObserver.instances.find((item) => item.targets.includes(region));
  if (!observer) throw new Error(`no observer for ${section}`);
  act(() => observer.callback([{ isIntersecting: true, target: region } as unknown as IntersectionObserverEntry], observer as unknown as IntersectionObserver));
}

/** Mounts the real task page with hermetic API seams. */
function renderTaskPage(task: Task = TASK, options: { view?: TaskSection; file?: string; workbench?: ReactElement; arrange?: () => void } = {}) {
  vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue({ task, criteria: { aggregation: "weighted_mean", criteria: [] } });
  vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
  vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue([
    { path: "a/b.md", directory: false, sizeBytes: 12, digest: DIGEST, mode: "0644" },
  ]);
  vi.spyOn(datasetApi, "fetchTaskFile").mockResolvedValue({ path: "a/b.md", content: "# cited", digest: DIGEST, sizeBytes: 12, mode: "0644" });
  vi.spyOn(api, "resolveLaunchTaskId").mockResolvedValue(TASK_ID);
  vi.spyOn(api, "fetchActiveJob").mockResolvedValue(null);
  stubAgentRoster({ items: [], total: 0, limit: 100, offset: 0 });
  vi.spyOn(api, "fetchJudgeCatalog").mockReturnValue(new Promise(() => undefined));
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  vi.spyOn(lanesApi, "fetchRunGroupLaneReadiness").mockResolvedValue({ lanes: [] });
  vi.spyOn(benchmarks, "fetchCustomBenchmarks").mockResolvedValue([]);
  // No start.sh launches this task, which the server answers with a 404.
  vi.spyOn(startEnvApi, "fetchStartEnv").mockResolvedValue(null);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({})));
  options.arrange?.();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** The page at one address, under the same query client across rerenders. */
  const page = (file?: string) => (
    <IdentityProvider initialIdentity={{ userId: VIEWER, displayName: "Viewer", role: "contributor", canReview: false }}>
      <QueryClientProvider client={client}>
        {options.workbench ?? <Workbench taskId={TASK_ID} initialView={options.view} initialFile={file} />}
      </QueryClientProvider>
    </IdentityProvider>
  );
  const result = render(page(options.file));
  return { ...result, openFile: (file: string) => result.rerender(page(file)) };
}

beforeEach(() => {
  FakeObserver.instances = [];
  vi.stubGlobal("IntersectionObserver", FakeObserver);
  Element.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Reflect.deleteProperty(Element.prototype, "scrollIntoView");
  lazyHold.author = undefined;
  layoutState.omitCriteria = false;
});

it("shows the task definition as one column of sections, in order, without opening a draft", async () => {
  const draft = vi.spyOn(authoringApi, "openTaskDraft");
  renderTaskPage();

  const pane = await screen.findByRole("region", { name: "Task definition" });
  const order = within(pane).getAllByRole("region").map((region) => region.getAttribute("aria-label"));
  expect(order).toEqual(SECTIONS);
  expect(within(pane).queryByRole("tab")).toBeNull();
  expect(screen.getByText("v3")).toBeInTheDocument();
  expect(draft).not.toHaveBeenCalled();
});

it("keeps Update fork in the header as the behind indicator clears", async () => {
  const fork: Task = {
    ...TASK,
    org: VIEWER,
    name: "apex-0001-fork",
    contributorId: VIEWER,
    isFork: true,
    forkOrigin: { version: 3, latestVersion: 5, canUpdate: true },
  };
  const { unmount } = renderTaskPage(fork);
  expect(await screen.findByText("behind origin v3 → v5")).toBeVisible();
  expect(screen.getByRole("button", { name: "Update fork" })).toBeEnabled();
  unmount();

  renderTaskPage({ ...fork, forkOrigin: { version: 3, latestVersion: null, canUpdate: false } });
  expect(await screen.findByRole("button", { name: "Update fork" })).toBeEnabled();
  expect(screen.queryByText(/behind origin/)).toBeNull();
});

it("reads the bundle manifest and the runs only once their sections come near", async () => {
  renderTaskPage();
  await screen.findByRole("region", { name: "Files" });

  expect(datasetApi.fetchTaskManifest).not.toHaveBeenCalled();
  expect(datasetApi.fetchTaskRuns).not.toHaveBeenCalled();
  const observer = FakeObserver.instances[0];
  expect(observer.options).toMatchObject({ rootMargin: "0px 0px 100px 0px" });
  expect(observer.options?.root).toBe(screen.getByTestId("task-definition-scroll"));

  scrollNear("Files");
  await waitFor(() => expect(datasetApi.fetchTaskManifest).toHaveBeenCalledWith(TASK_ID, expect.anything()));
  expect(datasetApi.fetchTaskRuns).not.toHaveBeenCalled();

  vi.mocked(datasetApi.fetchTaskRuns).mockResolvedValue({ items: [{
    trialId: "run-1",
    agent: "codex",
    model: null,
    taskVersion: 3,
    reward: null,
    stepCount: null,
    toolCallCount: null,
    durationMs: null,
    costUsd: null,
    exceptionType: null,
    attemptOutcome: null,
    attemptFailure: null,
    startedAt: null,
    finishedAt: null,
    source: "api",
    canAnalyze: true,
    href: "/trials/run-1",
  }] });
  scrollNear("Runs");
  const row = (await screen.findByRole("link", { name: "Open codex run" })).closest("tr")!;
  const rowObserver = FakeObserver.instances.find((item) => item.targets.includes(row));
  expect(rowObserver?.options?.root).toBe(screen.getByTestId("task-definition-scroll"));
  expect(rowObserver?.options?.rootMargin).toBe("100px 0px");
  expect(datasetApi.fetchTaskRuns).toHaveBeenCalledTimes(1);
  expect(datasetApi.fetchTaskRuns).toHaveBeenCalledWith(
    expect.objectContaining({ id: TASK_ID, org: TASK.org, name: TASK.name }),
    expect.anything(),
  );
});

it("opens at a cited file in the Files section from ?view=files&file=", async () => {
  renderTaskPage(TASK, { view: "files", file: "a/b.md" });

  const files = await screen.findByRole("region", { name: "Files" });
  expect(await within(files).findByLabelText("Preview a/b.md")).toHaveTextContent("# cited");
  expect(scrolledTo()).toEqual([files]);
  expect(datasetApi.fetchTaskFile).toHaveBeenCalledWith(TASK_ID, "a/b.md", expect.anything());
});

it("opens Runs for a saved Harbor analysis link without a section view", async () => {
  const workbench = await TaskWorkbenchPage({
    params: Promise.resolve({ id: TASK_ID }),
    searchParams: Promise.resolve({ analysis: "saved-analysis", analysisTrial: "source-trial" }),
  });
  renderTaskPage(TASK, { workbench });

  const runs = await screen.findByRole("region", { name: "Runs" });
  expect(scrolledTo()).toContain(runs);
  expect(await within(runs).findByText("No visible runs")).toBeVisible();
});

it("names the task by its title beside the slug", async () => {
  renderTaskPage();

  expect(await screen.findByText("apex-0001")).toBeInTheDocument();
  expect(screen.getByText("Reconcile the Q3 ledger")).toBeInTheDocument();
});

// Principal, 2026-11-12: with the docs panel open the one-line header scrolled sideways,
// hiding Harbor checks and Report card and breaking the name mid-word.
it("wraps the header onto more rows instead of scrolling it sideways", async () => {
  renderTaskPage();

  const name = await screen.findByText("apex-0001");
  const header = name.closest(".workspace-header");
  expect(header).toHaveClass("flex-wrap", "min-h-[45px]");
  expect(header).not.toHaveClass("h-[45px]", "overflow-x-auto");
  expect(name).toHaveClass("whitespace-nowrap");
});

it("reads a personal org in the header as the person, with the raw org/name on hover", async () => {
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(
    new Map([["dev-contributor", { name: "Dev Contributor", role: "contributor" }]]),
  );
  renderTaskPage({ ...TASK, org: "dev-contributor" });

  const person = await screen.findByText("Dev Contributor");
  expect(person).toHaveClass("font-sans");
  expect(person.closest("[title]")).toHaveAttribute("title", "dev-contributor/apex-0001");
  expect(screen.getByText("apex-0001")).toBeInTheDocument();
});

it("shows the task's domain, category and tags", async () => {
  renderTaskPage({ ...TASK, category: "reconciliation", tags: ["ledger", "quarter-end"] });

  expect(await screen.findByText("Domain · finance")).toBeInTheDocument();
  expect(screen.getByText("Category · reconciliation")).toBeInTheDocument();
  expect(screen.getByText("ledger")).not.toBeVisible();
  fireEvent.click(screen.getByText(/Task metadata/));
  expect(screen.getByText("ledger")).toBeVisible();
  expect(screen.getByText("quarter-end")).toBeInTheDocument();
});

it("keeps the instruction read-only, since edits on this page would only reach the browser", async () => {
  renderTaskPage();

  expect(await screen.findByDisplayValue("Reconcile every ledger entry.")).toHaveAttribute("readonly");
});

it("opens Files at a ?file= link that names no ?view=", async () => {
  renderTaskPage(TASK, { file: "a/b.md" });

  const files = await screen.findByRole("region", { name: "Files" });
  await waitFor(() => expect(within(files).getByLabelText("Preview a/b.md")).toHaveTextContent("# cited"));
  expect(scrolledTo()).toEqual([files]);
});

it("follows a new ?file= on the same page instead of keeping the first file open", async () => {
  const { openFile } = renderTaskPage(TASK, { view: "files", file: "a/b.md" });
  const files = await screen.findByRole("region", { name: "Files" });
  await waitFor(() => expect(within(files).getByLabelText("Preview a/b.md")).toHaveTextContent("# cited"));

  vi.mocked(datasetApi.fetchTaskFile).mockResolvedValue({ path: "c.md", content: "# second", digest: DIGEST, sizeBytes: 8, mode: "0644" });
  openFile("c.md");
  await waitFor(() => expect(within(screen.getByRole("region", { name: "Files" })).getByLabelText("Preview c.md")).toHaveTextContent("# second"));
});

it("scrolls to the named section from ?view=", async () => {
  renderTaskPage(TASK, { view: "gate" });

  const gate = await screen.findByRole("region", { name: "Gate checks" });
  await waitFor(() => expect(scrolledTo()).toEqual([gate]));
});

it("shows every section to a viewer who may not run the task, with Run disabled", async () => {
  renderTaskPage({ ...TASK, canRun: false });

  const pane = await screen.findByRole("region", { name: "Task definition" });
  expect(within(pane).getAllByRole("region").map((region) => region.getAttribute("aria-label"))).toEqual(SECTIONS);
  const runActions = screen.getAllByRole("button", { name: "▸ Run" });
  for (const run of runActions) expect(run).toBeDisabled();
  expect(runActions[0]).toHaveAttribute("title", "You do not have permission to run this task.");
});

const OFFERABLE_GATE: Task["gate"] = [
  { id: "schema", label: "schema valid", kind: "check", status: "pass" },
  { id: "nop", label: "nop 0.0", kind: "check", status: "not_run", offerable: true },
  { id: "oracle", label: "oracle 1.0", kind: "check", status: "not_run", offerable: true },
];

it("hides Run nop → oracle from a non-author when the server withholds the gate capability", async () => {
  const task = { ...TASK, gate: OFFERABLE_GATE, canRun: true, canRunGate: false } as Task;
  renderTaskPage(task);
  await screen.findByRole("region", { name: "Gate checks" });
  expect(screen.queryByRole("button", { name: "Run nop → oracle" })).toBeNull();
});

it("offers Run nop → oracle when the server grants the gate capability", async () => {
  const task = { ...TASK, gate: OFFERABLE_GATE, canRun: true, canRunGate: true } as Task;
  renderTaskPage(task);
  expect(await screen.findByRole("button", { name: "Run nop → oracle" })).toBeInTheDocument();
});

it("lets the reader resize the definition and run panes, keeping the split per browser", async () => {
  localStorage.removeItem("ge.task-pane-share");
  renderTaskPage();
  await screen.findByRole("region", { name: "Task definition" });
  const separator = screen.getByRole("separator", { name: "Resize the task definition and run panes" });
  const row = separator.parentElement!;
  vi.spyOn(row, "getBoundingClientRect").mockReturnValue({ left: 0, width: 1200 } as DOMRect);
  vi.spyOn(row.firstElementChild!, "getBoundingClientRect").mockReturnValue({ width: 600 } as DOMRect);

  fireEvent.keyDown(separator, { key: "ArrowRight" });

  expect(row.style.getPropertyValue("--pane-left")).toBe("min(52%, calc(100% - 401px))");
  expect(localStorage.getItem("ge.task-pane-share")).toBe("52");
  expect(row.className).toContain("minmax(var(--pane-floor-left),var(--pane-left,1fr))_1px_minmax(var(--pane-floor-right),1.1fr)");
});

const never = new Promise<never>(() => undefined);

/** How each row of the mark table is arranged: the reads behind the address's view answer as the row names. */
const MARK_STATES: Record<string, () => Promise<unknown>> = {
  "workspace pending": async () => {
    renderTaskPage(TASK, { arrange: () => { vi.mocked(authoringApi.loadTaskPreviewWorkspace).mockReturnValue(never); } });
    await screen.findByText("loading workspace…");
  },
  "workspace read failed": async () => {
    renderTaskPage(TASK, { arrange: () => { vi.mocked(authoringApi.loadTaskPreviewWorkspace).mockRejectedValue(new Error("task unavailable")); } });
    await screen.findByText(/Failed to load task/);
  },
  "workspace read": async () => {
    renderTaskPage();
    await screen.findByText("v3");
  },
  "Files view, listing pending": async () => {
    renderTaskPage(TASK, { view: "files", arrange: () => { vi.mocked(datasetApi.fetchTaskManifest).mockReturnValue(never); } });
    await screen.findByText("v3");
  },
  "Files view, file pending": async () => {
    renderTaskPage(TASK, { view: "files", arrange: () => { vi.mocked(datasetApi.fetchTaskFile).mockReturnValue(never); } });
    await screen.findAllByText(/1 files/);
  },
  "Files view, file read failed": async () => {
    renderTaskPage(TASK, { view: "files", arrange: () => { vi.mocked(datasetApi.fetchTaskFile).mockRejectedValue(new Error("file unavailable")); } });
    await screen.findByText(/file unavailable/);
  },
  "Files view read": async () => {
    renderTaskPage(TASK, { view: "files" });
    await screen.findByText(/# cited/);
  },
  "Runs view, runs pending": async () => {
    renderTaskPage(TASK, { view: "runs", arrange: () => { vi.mocked(datasetApi.fetchTaskRuns).mockReturnValue(never); } });
    await screen.findByText("v3");
  },
  "Runs view, runs read failed": async () => {
    renderTaskPage(TASK, { view: "runs", arrange: () => { vi.mocked(datasetApi.fetchTaskRuns).mockRejectedValue(new Error("runs unavailable")); } });
    await screen.findByText("Runs unavailable");
  },
  "Runs view read": async () => {
    renderTaskPage(TASK, { view: "runs" });
    await screen.findByText("No visible runs");
  },
};

it("has an arrangement for every task-page row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("task-page").map((row) => row.state).sort());
});

it.each(markCases("task-page"))("sends $marks page_load with $state", async ({ state, marks }) => {
  const view = state.startsWith("Files view") ? "?view=files" : state.startsWith("Runs view") ? "?view=runs" : "";
  visitFresh(`/tasks/${TASK_ID}${view}`);
  await MARK_STATES[state]();
  if (marks) await loadsSent(marks);
  expect(loads()).toHaveLength(marks);
});

it("waits for the instruction module to draw before sending page_load", async () => {
  const gate = Promise.withResolvers<void>();
  lazyHold.author = { promise: gate.promise, released: false };
  visitFresh(`/tasks/${TASK_ID}`);
  renderTaskPage();
  await screen.findByText("v3");
  await screen.findByText("loading module…");
  expect(loads()).toHaveLength(0);
  act(() => {
    lazyHold.author!.released = true;
    gate.resolve();
  });
  await loadsSent(1);
  expect(loads()).toHaveLength(1);
});

it("sends page_load when the workbench layout has no criteria slot", async () => {
  layoutState.omitCriteria = true;
  visitFresh(`/tasks/${TASK_ID}`);
  renderTaskPage();
  await loadsSent(1);
  expect(loads()).toHaveLength(1);
});

it("shows a structured error with retry and back-to-tasks recovery when loading a task fails", async () => {
  const load = vi.spyOn(authoringApi, "loadTaskPreviewWorkspace");
  renderTaskPage(TASK, {
    arrange: () => {
      load.mockRejectedValueOnce(new Error("task unavailable"));
    },
  });

  const alert = await screen.findByRole("alert");
  const heading = within(alert).getByRole("heading", { name: "Failed to load task" });
  expect(heading).toHaveClass("text-err");
  expect(within(alert).getByText(/task unavailable/)).toBeInTheDocument();
  expect(within(alert).getByRole("link", { name: "Back to tasks" })).toHaveAttribute("href", "/tasks");

  fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));

  await screen.findByText("v3");
  expect(load).toHaveBeenCalledTimes(2);
});
