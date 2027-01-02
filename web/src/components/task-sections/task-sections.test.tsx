import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createRef, StrictMode, type ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { GateCheck, Task } from "@/contracts";
import type { ManifestEntry, TaskRuns } from "@/data/dataset-client";
import * as analysesApi from "@/data/analyses-client";
import * as api from "@/data/client";
import * as datasetApi from "@/data/dataset-client";
import * as reviewsApi from "@/data/human-reviews-client";
import { queryKeys } from "@/data/hooks";
import * as download from "@/lib/download";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import * as trialStream from "@/data/trial-stream";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroRunsByFamily } from "@/lib/zero-reads";
import type { ZeroRunRow } from "@/lib/zero-run-types";

import {
  TaskEnvironment,
  TaskFiles,
  TaskGateEvidence,
  TaskPageSection,
  TaskRunsSection,
} from "./task-sections";

const navigation = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => navigation }));
vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroRunsByFamily: vi.fn(),
}));

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const JOB_ID = "efcb7487-750b-4d3a-acb5-336c5d0268b5";
const DIGEST = `sha256:${"a".repeat(64)}`;
const USER = "dev-contributor";

const TASK_TOML = `
[environment]
docker_image = "ge-composed:abc123"
network_mode = "public"
cpus = 2
memory_mb = 4096

[[environment.mcp_servers]]
name = "clock"
transport = "stdio"
command = "/usr/local/bin/ge-mcp"
args = ["clock"]
`;

const CHECKS: readonly GateCheck[] = [
  { id: "schema", label: "schema valid", kind: "check", status: "pass" },
  { id: "canary", label: "canary present", kind: "info", status: "pass" },
  { id: "nop", label: "nop 0.0", kind: "check", status: "pass" },
  { id: "oracle", label: "oracle 1.0", kind: "check", status: "pass" },
  {
    id: "check",
    label: "check · harbor check",
    kind: "check",
    status: "pass",
    trialId: "44444444-4444-4444-8444-444444444444",
    report: {
      agent: "claude-code",
      model: "claude-sonnet-4-6",
      criteria: [{ id: "taskgen_quality", outcome: "pass", explanation: "The task is self-contained." }],
    },
  },
];

/** A task as `loadTaskPreviewWorkspace` maps `GET /tasks/{id}/workspace`, with overrides. */
function task(overrides: Partial<Task> = {}): Task {
  return {
    id: TASK_ID,
    org: "mercor",
    name: "apex-0001",
    version: "1",
    digest: DIGEST,
    archiveDigest: `sha256:${"b".repeat(64)}`,
    title: "Reconcile the Q3 ledger",
    instruction: "Reconcile every ledger entry against the bank statement.",
    domain: "finance",
    state: "accepted",
    harborVersion: "1.4",
    contributorId: "corpus",
    updatedAt: "2026-08-21T12:00:00Z",
    apps: [{ id: "sheets", name: "sheets" }],
    gate: CHECKS,
    gateOutcome: "passing",
    gatePassed: true,
    gateEvidence: { nopReward: 0, oracleReward: 1, canaryPresent: true },
    provenance: "benchmark_reference",
    taskToml: TASK_TOML,
    ...overrides,
  };
}

/** The gate checks with the one named rung replaced. */
function withCheck(id: GateCheck["id"], change: Partial<GateCheck>): readonly GateCheck[] {
  return CHECKS.map((check) => (check.id === id ? { ...check, ...change } : check));
}

const MANIFEST: readonly ManifestEntry[] = [
  { path: "instruction.md", directory: false, sizeBytes: 21, digest: DIGEST, mode: "0644" },
  { path: "task.toml", directory: false, sizeBytes: 512, digest: DIGEST, mode: "0644" },
];

const NO_RUNS: TaskRuns = { items: [] };

/** Two runs shaped as `fetchTaskRuns` merges the corpus and `GET /trials`. */
function runs(overrides: Partial<TaskRuns> = {}): TaskRuns {
  return {
    items: [
      {
        trialId: "corpus-trial-1",
        agent: "claude-code",
        model: "claude-sonnet-5",
        reward: 0,
        stepCount: 16,
        toolCallCount: 21,
        durationMs: 128_000,
        costUsd: 1.28,
        exceptionType: null,
        startedAt: null,
        finishedAt: null,
        source: "corpus",
        taskVersion: null,
        canAnalyze: false,
        href: "/bench/corpus-trial-1",
      },
      {
        trialId: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
        agent: "codex",
        model: "gpt-5.4-mini",
        reward: 1,
        stepCount: null,
        toolCallCount: null,
        durationMs: 14_000,
        costUsd: 0.14,
        exceptionType: null,
        startedAt: null,
        finishedAt: null,
        source: "api",
        taskVersion: null,
        canAnalyze: false,
        href: "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
      },
    ],
    ...overrides,
  };
}

/** One analyzable API run of the test job, launched by *submittedBy*. */
function analyzable(submittedBy: string): TaskRuns {
  return {
    items: [
      {
        trialId: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
        agent: "codex",
        model: "gpt-5.4-mini",
        reward: 1,
        stepCount: null,
        toolCallCount: null,
        durationMs: 14_000,
        costUsd: 0.14,
        exceptionType: null,
        startedAt: "2026-08-22T12:00:00Z",
        finishedAt: "2026-08-22T12:00:14Z",
        source: "api",
        taskVersion: null,
        canAnalyze: true,
        jobId: JOB_ID,
        submittedBy,
        href: "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
      },
    ],
  };
}

/** A ready hosted GE analysis of the test run's job, as the analyses client maps one. */
function analysis(analysisId: string, createdAt: string): analysesApi.Analysis {
  return {
    analysisId, targetKind: "jobs", roundId: null, roundRevision: null, currentRevision: null, stale: false,
    groupId: null, jobIds: [JOB_ID], trialIds: [], status: "ready", agent: "codex", error: null,
    canCancel: false, canDelete: false, tokens: null, fileCount: 4, producer: "run-analysis@0.3.0",
    model: "gpt-6-luna", author: "Ada", createdAt,
  };
}

/** The run's job as `GET /jobs/{id}` maps it, in *status*. */
function job(status: api.PlatformJob["status"]): api.PlatformJob {
  return { id: JOB_ID, submittedBy: USER, submittedAt: "2026-08-22T11:59:00Z", kind: "harbor_run", status, environment: "gcpbatch", cancelRequestedAt: null, estimatedUsd: 0.2, trialIds: [], liveTrialIds: [] };
}

/** Lets SE analyze launch, as the analyses launch options allow it by default. */
function stubLaunchOptions() {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "run-analysis", version: "0.3.0", targets: ["round", "run_group", "jobs"], refusal: null });
}

/** Renders *element* under a fresh query client. */
function show(element: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(<QueryClientProvider client={client}>{element}</QueryClientProvider>);
}

beforeEach(() => {
  Object.defineProperty(Element.prototype, "getAnimations", { configurable: true, value: () => [] });
  vi.spyOn(api, "fetchJob").mockResolvedValue(job("succeeded"));
});

afterEach(() => {
  Reflect.deleteProperty(Element.prototype, "getAnimations");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("heads each section with its plain label and counts, as the instruction and criteria headers do", async () => {
  vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue([{ path: "a/b.md", directory: false, sizeBytes: 12, digest: DIGEST, mode: "0644" }]);
  vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(runs());
  show(<><TaskEnvironment task={task()} /><TaskFiles task={task()} devUserId={USER} /><TaskRunsSection task={task()} devUserId={USER} /><TaskGateEvidence task={task()} /></>);

  expect(await screen.findByText("1 files · 12 B")).toBeVisible();
  expect(await screen.findByText(/^2 runs · mean /)).toBeVisible();
  for (const label of ["Environment", "Files", "Runs", "Gate checks"]) expect(screen.getByText(label, { selector: ".section-label" })).toBeVisible();
  for (const copy of [/Explore every artifact/, /Compare every visible run/, /Validity gate/, /Recorded per check/, /manifest verified/, /Runtime profile/, /verified GCS object/, /^0[1-4]$/]) {
    expect(screen.queryByText(copy)).toBeNull();
  }
});

describe("TaskEnvironment", () => {
  it("surfaces the runtime and the MCP servers the task declares in task.toml", async () => {
    show(<TaskEnvironment task={task()} />);

    expect(screen.getByText("ge-composed:abc123")).toBeInTheDocument();
    expect(screen.getByText("sheets")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /MCP servers/ }));
    expect(await screen.findByText("clock")).toBeInTheDocument();
    expect(screen.getByText("/usr/local/bin/ge-mcp clock")).toBeInTheDocument();
  });

  it("names each connected application, not just how many there are", () => {
    show(<TaskEnvironment task={{ ...task(), apps: [{ id: "sheets", name: "sheets" }, { id: "gmail", name: "gmail" }] }} />);

    expect(screen.getByText("sheets, gmail")).toBeInTheDocument();
  });

  it("downloads the task archive through the authenticated bridge", () => {
    show(<TaskEnvironment task={task()} />);

    expect(screen.getByRole("link", { name: "Download task bundle" })).toHaveAttribute(
      "href", `/api/ge/tasks/${TASK_ID}/archive`,
    );
  });

  it("offers no download for a task indexed with no archive", () => {
    show(<TaskEnvironment task={task({ archiveDigest: null })} />);

    expect(screen.getByText("Not stored")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Download task bundle" })).toBeNull();
  });

  it("shows the HTTP 402 remedy below the bundle strip instead of navigating away", async () => {
    const remedy =
      "The organization paying for this download has no prepaid credit left. Ask an owner to add credit in Settings → Usage, then retry.";
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ detail: remedy }), {
            status: 402,
            headers: { "content-type": "application/json" },
          }),
      ),
    );
    show(<TaskEnvironment task={task()} />);

    await userEvent.click(screen.getByRole("link", { name: "Download task bundle" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(remedy);
    vi.unstubAllGlobals();
  });

  it("clears a bundle refusal when the page shows another task", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ detail: "Ask an owner to add credit" }, { status: 402 })));
    const view = render(<TaskEnvironment task={task()} />);
    await userEvent.click(screen.getByRole("link", { name: "Download task bundle" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Ask an owner to add credit");

    view.rerender(<TaskEnvironment task={task({ id: "another-task" })} />);
    expect(screen.queryByRole("alert")).toBeNull();
    vi.unstubAllGlobals();
  });
});

describe("TaskFiles", () => {
  it("opens on the instruction like the harness page, and fetches another file when picked", async () => {
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    const file = vi.spyOn(datasetApi, "fetchTaskFile").mockImplementation(async (_task, path) => (
      path === "task.toml"
        ? { path, content: TASK_TOML, digest: DIGEST, sizeBytes: 512, mode: "0644" }
        : { path, content: "Reconcile every ledger entry.", digest: DIGEST, sizeBytes: 21, mode: "0644" }
    ));
    show(<TaskFiles task={task()} devUserId={USER} />);

    await waitFor(() => expect(screen.getByLabelText("Preview instruction.md")).toHaveTextContent("Reconcile every ledger entry."));
    const preview = screen.getByLabelText("Preview instruction.md");
    expect(preview.parentElement).toHaveClass("bg-panel", "border-border");
    expect(preview).toHaveClass("lg:border-l", "border-border");
    const rail = preview.parentElement?.querySelector("aside");
    expect(rail).toHaveClass("border-b", "lg:border-b-0");
    expect(rail).not.toHaveClass("lg:border-r");
    expect(within(preview).getByRole("button", { name: "Copy" }).parentElement).toHaveClass("border-b", "border-border");
    expect(within(preview).getByRole("button", { name: "Copy" })).toHaveClass("bg-action-soft", "text-action-soft-fg");
    expect(within(preview).getByRole("button", { name: "Raw / download" })).toHaveClass("bg-action-soft", "text-action-soft-fg");
    expect(file).not.toHaveBeenCalledWith(TASK_ID, "task.toml", expect.anything());
    await userEvent.click(screen.getByRole("button", { name: /task\.toml/ }));
    await waitFor(() => expect(screen.getByLabelText("Preview task.toml")).toHaveTextContent('docker_image = "ge-composed:abc123"'));
    expect(file).toHaveBeenCalledWith(TASK_ID, "task.toml", expect.anything());
  });

  it("shows the open file's mode and content digest from the manifest", async () => {
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue([{ ...MANIFEST[0], mode: "0755" }, MANIFEST[1]]);
    vi.spyOn(datasetApi, "fetchTaskFile").mockResolvedValue({ path: "instruction.md", content: "Reconcile every ledger entry.", digest: DIGEST, sizeBytes: 21, mode: "0755" });
    show(<TaskFiles task={task()} devUserId={USER} />);

    const preview = await screen.findByLabelText("Preview instruction.md");
    expect(await within(preview).findByText("0755")).toBeInTheDocument();
    expect(within(preview).getByText(`${DIGEST.slice(0, 13)}…`)).toHaveAttribute("title", DIGEST);
  });

  it("opens with a named file previewed", async () => {
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    vi.spyOn(datasetApi, "fetchTaskFile").mockResolvedValue({ path: "task.toml", content: "[task]", digest: DIGEST, sizeBytes: 6, mode: "0644" });
    show(<TaskFiles task={task()} devUserId={USER} initialFile="task.toml" />);

    await waitFor(() => expect(screen.getByLabelText("Preview task.toml")).toHaveTextContent("[task]"));
  });

  it("saves the whole file when the preview stops at the viewer's limit", async () => {
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    vi.spyOn(datasetApi, "fetchTaskFile").mockResolvedValue({ path: "instruction.md", content: "x".repeat(10_001), digest: DIGEST, sizeBytes: 10_001, mode: "0644" });
    const saved = vi.spyOn(download, "saveBlob").mockImplementation(() => {});
    show(<TaskFiles task={task()} devUserId={USER} />);

    await userEvent.click(await screen.findByRole("button", { name: "Raw / download" }));
    expect(saved).toHaveBeenCalledWith("instruction.md", expect.any(Blob));
    expect(await (saved.mock.calls[0][1] as Blob).text()).toHaveLength(10_001);
  });

  it("makes no object URL until Raw / download is pressed, under React's dev double render too", async () => {
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    vi.spyOn(datasetApi, "fetchTaskFile").mockImplementation(async (_task, path) => ({ path, content: `# ${path}`, digest: DIGEST, sizeBytes: 8, mode: "0644" }));
    const created = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:unused");
    show(<StrictMode><TaskFiles task={task()} devUserId={USER} /></StrictMode>);

    await screen.findByRole("button", { name: "Raw / download" });
    await userEvent.click(screen.getByRole("button", { name: /task\.toml/ }));
    await waitFor(() => expect(screen.getByLabelText("Preview task.toml")).toHaveTextContent("# task.toml"));
    expect(created).not.toHaveBeenCalled();
  });

  it("names the tree gap rather than showing an empty file list", async () => {
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(undefined);
    show(<TaskFiles task={task()} devUserId={USER} />);

    expect(await screen.findByText(`GET /tasks/${TASK_ID}/tree`)).toBeInTheDocument();
  });
});

describe("TaskGateEvidence", () => {
  it("names the check rung after harbor check, whose verdict it shows", () => {
    // Before: "Analyze", while Harbor checks gives analyze a line of its own.
    show(<TaskGateEvidence task={task()} />);

    expect(screen.getByText("Check").parentElement).toHaveTextContent("Passed");
    expect(screen.queryByText("Analyze")).not.toBeInTheDocument();
  });

  it("shows retained gate facts and analysis without a singular verdict", () => {
    show(<TaskGateEvidence task={task()} />);

    expect(screen.getByText("NOP").parentElement).toHaveTextContent("PassedReward 0 · target 0.0");
    expect(screen.getByText("Oracle").parentElement).toHaveTextContent("PassedReward 1 · target 1.0");
    expect(screen.queryByText("passing")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Run (NOP|Oracle)/ })).toBeNull();
    expect(screen.getByText("The task is self-contained.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open retained analysis" })).toHaveAttribute(
      "href",
      "/trials/44444444-4444-4444-8444-444444444444",
    );
  });

  it("keeps void rung errors visible instead of replacing them with targets", () => {
    show(<TaskGateEvidence task={task({
      gate: withCheck("nop", { status: "void", detail: "Verifier reward is missing." }),
      gateEvidence: { nopReward: null, oracleReward: 1, canaryPresent: true },
    })} />);

    expect(screen.getByText("NOP").parentElement).toHaveTextContent("VoidVerifier reward is missing.");
    expect(screen.getByText("NOP").parentElement).not.toHaveTextContent("Target 0.0");
  });

  it("sets rewards in the measurement face and explanations in the reading face", () => {
    show(<TaskGateEvidence task={task({
      gate: withCheck("nop", { status: "void", detail: "Verifier reward is missing." }).map((check) =>
        check.id === "canary" ? { ...check, detail: "Imported bundles legitimately carry no platform canary." } : check),
      gateEvidence: { nopReward: null, oracleReward: 1, canaryPresent: true },
    })} />);

    expect(screen.getByText("Reward 1 · target 1.0")).toHaveAttribute("data-measured", "true");
    expect(screen.getByText("Verifier reward is missing.")).not.toHaveAttribute("data-measured");
    expect(screen.getByText("Imported bundles legitimately carry no platform canary.")).not.toHaveAttribute("data-measured");
  });

  it("marks retained analysis outcomes with their failure semantics", () => {
    const check = CHECKS.find((item) => item.id === "check")!;
    show(<TaskGateEvidence task={task({
      gate: withCheck("check", {
        report: {
          ...check.report!,
          criteria: [
            { id: "retained_complete", outcome: "pass", explanation: "The retained evidence is complete." },
            { id: "taskgen_quality", outcome: "fail", explanation: "The retained evidence is incomplete." },
          ],
        },
      }),
    })} />);

    const passing = screen.getByText("pass");
    const failing = screen.getByText("fail");
    expect(failing).toHaveAttribute("data-outcome", "fail");
    expect(failing.className).not.toBe("");
    expect(failing.className).not.toBe(passing.className);
    expect(screen.getByText("The retained evidence is incomplete.")).toBeInTheDocument();
  });

  it("renders an absent import canary as provenance rather than a failed rung", () => {
    show(<TaskGateEvidence task={task({
      gate: withCheck("canary", { label: "canary absent", status: "not_run", detail: "Imported bundles legitimately carry no platform canary." }),
      gateEvidence: { nopReward: 0, oracleReward: 1, canaryPresent: false },
    })} />);

    const canary = screen.getByText("Canary").parentElement;
    expect(canary).toHaveAttribute("data-kind", "info");
    expect(canary).toHaveTextContent("AbsentImported bundles legitimately carry no platform canary.");
    expect(canary).not.toHaveTextContent("Failed");
  });

  it("names the server-owned lane for an active rung and opens its job on the task page", () => {
    show(<TaskGateEvidence task={task({
      gate: withCheck("nop", { status: "running", jobId: "11111111-1111-4111-8111-111111111111", executionLane: "GCP Batch · us-east1" }),
      gateEvidence: { nopReward: null, oracleReward: 1, canaryPresent: true },
    })} />);

    expect(screen.getByText("NOP").parentElement).toHaveTextContent("RunningTarget 0.0GCP Batch · us-east1");
    expect(screen.getByRole("link", { name: "Open active NOP job" })).toHaveAttribute(
      "href",
      `/tasks/${TASK_ID}?job=11111111-1111-4111-8111-111111111111`,
    );
  });

  it("says a gate has not run instead of drawing a null reward as zero", () => {
    show(<TaskGateEvidence task={task({ gateEvidence: null, gateOutcome: null })} />);

    expect(screen.getByText("no check run yet")).toBeInTheDocument();
    expect(screen.queryByText(/Reward 0/)).toBeNull();
  });
});

describe("TaskRunsSection", () => {
  it("names no model for a team run that recorded none, and still says so for a single agent", async () => {
    const [first] = runs().items;
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(runs({ items: [
      { ...first, trialId: "team", agent: "team-harness", model: null, stepCount: null, toolCallCount: 3 },
      { ...first, trialId: "solo", model: null, stepCount: null, toolCallCount: null },
    ] }));
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText("team-harness")).toBeInTheDocument();
    expect(screen.getByText("3 calls")).toBeInTheDocument();
    expect(screen.getAllByText("no model")).toHaveLength(1);
  });

  it("lists each run with its configuration and links to its trace", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(runs());
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText("claude-code")).toBeInTheDocument();
    expect(screen.getByText(/claude-sonnet-5 · 16 steps · 21 calls/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open claude-code run" })).toHaveAttribute("href", "/bench/corpus-trial-1");
    expect(datasetApi.fetchTaskRuns).toHaveBeenCalledWith(
      expect.objectContaining({ id: TASK_ID, org: "mercor", name: "apex-0001" }),
      expect.anything(),
    );
  });

  /** A run row shows the version it ran on, and the header counts runs of every version. */
  it("labels each run with the task version it ran on and counts every version in the header", async () => {
    const [first, second] = runs().items;
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({
      items: [{ ...first, taskVersion: 2 }, { ...second, taskVersion: 1 }, { ...second, trialId: "no-version-trial", taskVersion: null }],
    });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText("v2")).toBeInTheDocument();
    expect(screen.getByText("v1")).toBeInTheDocument();
    expect(screen.queryByText("v0")).toBeNull();
    expect(screen.queryByText("vnull")).toBeNull();
    expect(screen.getByText(/^3 runs/)).toBeInTheDocument();
  });

  it("includes the older page in the run count, mean duration and recorded cost", async () => {
    const recent = Array.from({ length: 50 }, (_, index) => ({
      trial_id: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
      task_id: TASK_ID,
      task_version: 2,
      agent_name: "codex",
      model_name: "gpt-6.1-sol",
      exception_type: null,
      started_at: "2026-11-20T12:00:00Z",
      finished_at: "2026-11-20T12:01:00Z",
      cost_usd: 1,
    }));
    const older = {
      ...recent[0],
      trial_id: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
      task_id: "b6ba3404-be9b-4d25-acbb-5c82a1f4bc16",
      task_version: 1,
      started_at: "2026-10-01T12:00:00Z",
      finished_at: "2026-10-01T12:52:00Z",
      cost_usd: 5,
    };
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (url.includes("/versions?")) return Response.json({ items: [], total: 0, limit: 50, offset: 0 });
      const offset = Number(new URL(url, "https://example.test").searchParams.get("offset"));
      return Response.json({ items: [...recent, older].slice(offset, offset + 50), total: 51, limit: 50, offset });
    }));
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText(/^(50|51) runs · mean/)).toHaveTextContent("51 runs · mean 2:00 · $55.00");
    expect(screen.getByText("v1")).toBeInTheDocument();
  });

  it("states who can see runs and routes to the runs surface when there are none", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(NO_RUNS);
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText("No visible runs")).toBeInTheDocument();
    expect(screen.getByText(/everyone’s runs for a public task/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Browse all runs/ })).not.toBeInTheDocument();
  });

  it("reloads the run history when the reader tries again after a failed load", async () => {
    const load = vi.spyOn(datasetApi, "fetchTaskRuns")
      .mockRejectedValueOnce(new datasetApi.DatasetRequestError("Service unavailable", 503))
      .mockResolvedValueOnce(runs());
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText("Runs unavailable")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));

    expect(await screen.findByRole("table")).toBeVisible();
    expect(load).toHaveBeenCalledTimes(2);
  });

  it("reads a reviewed run's preference when its grader wrote no reward", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({
      items: [{ ...runs().items[1], reward: null, humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 1, decided: 1, leading: true } }],
    });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByRole("button", { name: "Preferred 1 of 1 · Leading: show votes" })).toBeInTheDocument();
  });

  it("opens a reviewed run's votes in a row under it, as the other run lists do", async () => {
    const user = userEvent.setup();
    const reviewed = { ...runs().items[1], humanPreference: { role: "execution_integrity" as const, reviewEnabled: true, preferred: 1, decided: 1, leading: true } };
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [reviewed] });
    const picked = { trial_id: reviewed.trialId, agent: "grok-build", agent_version: "1.0.70", model: "grok-4.7" };
    const read = vi.spyOn(reviewsApi, "fetchTrialHumanReview").mockResolvedValue({
      trial_id: reviewed.trialId, job_id: null,
      human_preference: { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 1, decided_count: 1, leading: true },
      decisions: [{ reviewer_id: "dev-admin", round_number: 1, label: "B", outcome: "favorite", chosen: true, saved_at: "2026-11-02T22:58:51Z", chosen_runs: [picked] }],
      leaders: [{ ...picked, preferred_count: 1, decided_count: 1 }],
    });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    await user.click(await screen.findByRole("button", { name: "Preferred 1 of 1 · Leading: show votes" }));
    const votes = await screen.findByRole("table", { name: "Votes" });
    expect(within(votes).getByText("Favorite")).toBeInTheDocument();
    expect(within(votes).getByText("Winner so far")).toBeInTheDocument();
    expect(read).toHaveBeenCalledWith(reviewed.trialId, expect.anything());
  });

  it("draws a void run as a dash rather than a failing zero", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({
      items: [{ ...runs().items[1], trialId: "void-1", agent: "claude-code", model: null, reward: null, durationMs: null, costUsd: null, exceptionType: "Timeout", href: "/trials/void-1" }],
    });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    const row = (await screen.findByRole("link", { name: "Open claude-code run" })).closest("tr")!;
    expect(within(row).queryByText("0.00")).not.toBeInTheDocument();
    expect(within(row).getAllByText(/—/).length).toBeGreaterThanOrEqual(2);
    expect(within(row).getByText("Timeout")).toBeInTheDocument();
  });

  it("names the dimension a score came from when it is not the reward", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({
      items: [{ ...runs().items[1], reward: 0.9, rewardDimension: "accuracy" }, { ...runs().items[0], rewardDimension: "reward" }],
    });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    const accuracy = (await screen.findByText("0.90")).closest("td")!;
    expect(within(accuracy).getByText("accuracy")).toBeInTheDocument();
    expect(within(screen.getByText("0.00").closest("td")!).queryByText("reward")).toBeNull();
  });

  it("names no grader dimension beside a reviewed run's preference", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({
      items: [{ ...runs().items[1], reward: 1, rewardDimension: "output_integrity", humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 1, decided: 1, leading: true } }],
    });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    const cell = (await screen.findByRole("button", { name: "Preferred 1 of 1 · Leading: show votes" })).closest("td")!;
    expect(within(cell).queryByText("output_integrity")).toBeNull();
  });

  it("colours a partial score distinctly from a pass and a failure", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({
      items: [1, 0.6, 0].map((reward, index) => ({ ...runs().items[0], trialId: `t${index}`, agent: `agent-${index}`, reward, href: `/bench/t${index}` })),
    });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    const classes = new Set([(await screen.findByText("1.00")).className, screen.getByText("0.60").className, screen.getByText("0.00").className]);
    expect(classes.size).toBe(3);
  });

  it("colours a run as passing only when its task's pass measure solved it", async () => {
    const graded = [{ reward: 1, solved: true }, { reward: 1, solved: false }, { reward: 0.98, solved: false }];
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({
      items: graded.map((grade, index) => ({ ...runs().items[1], ...grade, trialId: `s${index}`, agent: `agent-${index}`, href: `/trials/s${index}` })),
    });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    const [solved, unsolved] = await screen.findAllByText("1.00");
    expect(unsolved.className).not.toBe(solved.className);
    expect(screen.getByText("0.98").className).toBe(unsolved.className);
  });

  it("reads analysis and job details only when a run row comes near", async () => {
    const near = analyzable(USER).items[0];
    const far = {
      ...near,
      agent: "claude-code",
      trialId: "7c2d4e10-1d3f-4a52-9a1e-1b0a0c0d0e0f",
      jobId: "6774db92-7c34-46c8-bf1e-341461258471",
      href: "/trials/7c2d4e10-1d3f-4a52-9a1e-1b0a0c0d0e0f",
    };
    let notify!: (entries: Pick<IntersectionObserverEntry, "target" | "isIntersecting">[]) => void;
    const observe = vi.fn();
    const observer = { observe, unobserve: vi.fn(), disconnect: vi.fn() };
    vi.stubGlobal("IntersectionObserver", vi.fn(function MockObserver(callback: typeof notify) {
      notify = callback;
      return observer;
    }));
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [near, far] });
    const history = vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    const trial = vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);
    const jobRead = vi.mocked(api.fetchJob);
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    const nearRow = (await screen.findByRole("link", { name: "Open codex run" })).closest("tr")!;
    const farRow = screen.getByRole("link", { name: "Open claude-code run" }).closest("tr")!;
    expect(history).not.toHaveBeenCalled();
    expect(trial).not.toHaveBeenCalled();
    expect(jobRead).not.toHaveBeenCalled();
    expect(observe).toHaveBeenCalledWith(nearRow);
    expect(observe).toHaveBeenCalledWith(farRow);

    act(() => notify([
      { target: nearRow, isIntersecting: true },
      { target: farRow, isIntersecting: false },
    ]));

    expect(await within(nearRow).findByRole("button", { name: "SE analyze" })).toBeVisible();
    expect(history).toHaveBeenCalledExactlyOnceWith({ kind: "jobs", jobIds: [JOB_ID] }, expect.anything());
    expect(trial).toHaveBeenCalledExactlyOnceWith(near.trialId);
    expect(jobRead).toHaveBeenCalledExactlyOnceWith(JOB_ID);
    expect(within(farRow).queryByRole("button", { name: "SE analyze" })).toBeNull();
  });

  /** *count* ended, idle runs, each its own job, changed by *change*. */
  function listed(count: number, change: (n: number) => Partial<TaskRuns["items"][number]> = () => ({})) {
    return Array.from({ length: count }, (_, n) => {
      const id = String(n).padStart(12, "0");
      return { ...analyzable(USER).items[0], trialId: `22222222-2222-4222-8222-${id}`, jobId: `33333333-3333-4333-8333-${id}`, href: `/trials/${id}`, jobStatus: "succeeded", analysisRunning: false, analysisHistoryReadable: true, ...change(n) };
    });
  }

  it("sends no history read for forty runs whose history would be refused", async () => {
    const history = vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: listed(40, () => ({ submittedBy: null, canAnalyze: false, jobStatus: null, analysisRunning: null, analysisHistoryReadable: false })) });
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);
    await waitFor(() => expect(screen.getAllByRole("row")).toHaveLength(41));
    await act(async () => {});
    expect(history).not.toHaveBeenCalled();
  });

  it("sends one history read, naming only the runs the list does not refuse", async () => {
    const history = vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    // The second run's list answer predates the field, so it reads as before.
    const items = listed(3, (n) => ({ analysisHistoryReadable: [true, undefined, false][n] }));
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items });
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);
    await waitFor(() => expect(history).toHaveBeenCalled());
    await act(async () => {});
    expect(history.mock.calls.map(([target]) => target)).toEqual([{ kind: "jobs", jobIds: [items[0].jobId, items[1].jobId] }]);
  });

  it("sends no more row reads for forty ended runs than for one", async () => {
    const trial = vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);
    const history = vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    const jobRead = vi.mocked(api.fetchJob);
    stubLaunchOptions();
    /** The job, analysis and batched history reads one open of *count* ended runs sends. */
    async function readsFor(count: number) {
      vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: listed(count) });
      const view = show(<TaskRunsSection task={task()} devUserId={USER} />);
      await waitFor(() => expect(screen.getAllByText("SE analyze")).toHaveLength(count));
      const sent = [jobRead.mock.calls.length, trial.mock.calls.length, history.mock.calls.length];
      view.unmount();
      for (const read of [jobRead, trial, history]) read.mockClear();
      return sent;
    }

    const one = await readsFor(1);
    expect(one).toEqual([0, 0, 1]);
    expect(await readsFor(40)).toEqual(one);
  });

  it("reads a running run's job and offers SE analyze once it ends", async () => {
    installFakeEventSource();
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [{ ...analyzable(USER).items[0], jobStatus: "running", analysisRunning: false }] });
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    const jobRead = vi.mocked(api.fetchJob).mockResolvedValue(job("running"));
    stubLaunchOptions();
    render(<TaskRunsSection task={task()} devUserId={USER} />, { wrapper: liveWrapper().Wrapper });
    await waitFor(() => expect(streamSubjects()).toContain(`job:${JOB_ID}`));
    expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();

    jobRead.mockResolvedValue(job("succeeded"));
    act(() => { markReady(); emitChange([`job:${JOB_ID}`]); });

    expect(await screen.findByRole("button", { name: "SE analyze" })).toBeVisible();
  });

  it("offers SE analyze on a run the list calls ended, whatever an older job read said", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [{ ...analyzable(USER).items[0], jobStatus: "succeeded", analysisRunning: false }] });
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    stubLaunchOptions();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(queryKeys.job(JOB_ID, USER), job("running"));
    render(<QueryClientProvider client={client}><TaskRunsSection task={task()} devUserId={USER} /></QueryClientProvider>);

    expect(await screen.findByRole("button", { name: "SE analyze" })).toBeVisible();
  });

  it.each([null, "succeeded"])("starts no read and offers no launch for another person's redacted run, its job status %s", async (jobStatus) => {
    const trial = vi.spyOn(trialStream, "fetchTrialAnalysis");
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [{ ...analyzable(USER).items[0], submittedBy: null, canAnalyze: false, jobStatus, analysisRunning: null }] });
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([analysis("40d7460c-4d0f-48e1-b2d8-a9ea175f9a2e", "2026-08-22T13:00:00Z")]);
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByRole("button", { name: "View analysis" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Analyze" })).toBeNull();
    expect(vi.mocked(api.fetchJob)).not.toHaveBeenCalled();
    expect(trial).not.toHaveBeenCalled();
  });

  it("reads no job for a run that names none", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [{ ...analyzable(USER).items[0], jobId: null }] });
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByRole("button", { name: "Analyze" })).toBeVisible();
    expect(vi.mocked(api.fetchJob)).not.toHaveBeenCalled();
  });

  it("scrolls to the linked Harbor report after a run row grows", async () => {
    const linked = analyzable(USER).items[0];
    const analysisId = "40d7460c-4d0f-48e1-b2d8-a9ea175f9a2e";
    const initialUrl = window.location.href;
    const scrollIntoView = vi.fn();
    vi.stubGlobal("IntersectionObserver", class {
      observe = vi.fn();
      unobserve = vi.fn();
      disconnect = vi.fn();
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [runs().items[0], linked] });
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);
    const attempt = vi.spyOn(trialStream, "fetchTrialAnalysisAttempt").mockResolvedValue({
      jobId: analysisId, sourceTrialId: linked.trialId, status: "succeeded",
      agent: "codex", model: "gpt-5.4-mini", reportAvailable: true, report: null, error: null,
    });
    const reportBody = Promise.withResolvers<string>();
    const report = vi.spyOn(trialStream, "fetchTrialAnalysisReport").mockReturnValue(reportBody.promise);
    stubLaunchOptions();
    Element.prototype.scrollIntoView = scrollIntoView;
    window.history.replaceState(null, "", `?analysisTrial=${linked.trialId}&analysis=${analysisId}`);

    try {
      const pane = createRef<HTMLDivElement>();
      show(
        <div ref={pane}>
          <TaskPageSection id="runs" label="Runs" root={pane} focused>
            <TaskRunsSection task={task()} devUserId={USER} scrollRoot={pane} />
          </TaskPageSection>
        </div>,
      );

      const row = (await screen.findByRole("link", { name: "Open codex run" })).closest("tr")!;
      expect(scrollIntoView.mock.contexts[0]).toBe(screen.getByRole("region", { name: "Runs" }));

      await waitFor(() => expect(report).toHaveBeenCalledWith(linked.trialId, analysisId));
      const panel = await screen.findByRole("region", { name: "Harbor analysis" });
      expect(scrollIntoView.mock.contexts).not.toContain(panel);
      row.style.height = "180px";
      reportBody.resolve("## Saved Harbor report");

      expect(await within(panel).findByRole("heading", { name: "Saved Harbor report" })).toBeVisible();
      expect(scrollIntoView.mock.contexts.at(-1)).toBe(panel);
      expect(scrollIntoView.mock.contexts).not.toContain(row);
      expect(attempt).toHaveBeenCalledWith(linked.trialId, analysisId);
    } finally {
      window.history.replaceState(null, "", initialUrl);
      Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    }
  });

  it("restores a newly linked offscreen Harbor report on popstate", async () => {
    const near = { ...analyzable(USER).items[0], jobId: null };
    const linkedId = "7c2d4e10-1d3f-4a52-9a1e-1b0a0c0d0e0f";
    const linked = { ...near, agent: "claude-code", trialId: linkedId, href: `/trials/${linkedId}` };
    const analysisId = "40d7460c-4d0f-48e1-b2d8-a9ea175f9a2e";
    const initialUrl = window.location.href;
    const scrollIntoView = vi.fn();
    let notify!: (entries: Pick<IntersectionObserverEntry, "target" | "isIntersecting">[]) => void;
    vi.stubGlobal("IntersectionObserver", class {
      constructor(callback: typeof notify) { notify = callback; }
      observe = vi.fn();
      unobserve = vi.fn();
      disconnect = vi.fn();
    });
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [near, linked] });
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);
    vi.spyOn(trialStream, "fetchTrialAnalysisHistory").mockResolvedValue({ items: [], total: 0 });
    const attempt = vi.spyOn(trialStream, "fetchTrialAnalysisAttempt").mockResolvedValue({
      jobId: analysisId, sourceTrialId: linkedId, status: "succeeded",
      agent: "claude-code", model: "claude-sonnet-5", reportAvailable: true, report: null, error: null,
    });
    const report = vi.spyOn(trialStream, "fetchTrialAnalysisReport").mockResolvedValue("## Report restored on navigation");
    Element.prototype.scrollIntoView = scrollIntoView;

    try {
      show(<TaskRunsSection task={task()} devUserId={USER} />);
      const nearRow = (await screen.findByRole("link", { name: "Open codex run" })).closest("tr")!;
      const linkedRow = screen.getByRole("link", { name: "Open claude-code run" }).closest("tr")!;
      act(() => notify([{ target: nearRow, isIntersecting: true }]));
      await userEvent.click(await within(nearRow).findByRole("button", { name: /^History/ }));
      const previousPanel = await screen.findByRole("region", { name: "Harbor analysis" });
      expect(within(linkedRow).queryByRole("button", { name: "Analyze" })).toBeNull();
      expect(attempt).not.toHaveBeenCalled();

      act(() => {
        window.history.replaceState(null, "", `?analysisTrial=${linkedId}&analysis=${analysisId}`);
        window.dispatchEvent(new PopStateEvent("popstate"));
      });

      expect(await screen.findByRole("heading", { name: "Report restored on navigation" })).toBeVisible();
      expect(previousPanel).not.toBeInTheDocument();
      expect(within(linkedRow).getByRole("button", { name: "Analyze" })).toBeVisible();
      expect(report).toHaveBeenCalledWith(linkedId, analysisId);
      expect(scrollIntoView.mock.contexts.at(-1)).toBe(screen.getByRole("region", { name: "Harbor analysis" }));
    } finally {
      window.history.replaceState(null, "", initialUrl);
      Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    }
  });

  it("offers SE analyze on the run's job to the person who launched it", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(analyzable(USER));
    const fetched = vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByRole("button", { name: "SE analyze" })).toBeVisible();
    expect(fetched).toHaveBeenCalledWith({ kind: "jobs", jobIds: [JOB_ID] }, expect.anything());
  });

  it("offers no SE analyze launch while the run's job is still running, even once this trial has finished", async () => {
    vi.spyOn(api, "fetchJob").mockResolvedValue(job("running"));
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(analyzable(USER));
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([analysis("a1", "2026-10-21T10:00:00Z")]);
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByRole("button", { name: "View analysis" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  });

  it("shows another person's earlier GE analyses without offering a launch", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(analyzable("someone-else"));
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([analysis("a1", "2026-10-21T10:00:00Z")]);
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByRole("button", { name: "View analysis" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "SE analyze" })).toBeNull();
  });

  it("picks between earlier GE analyses and opens the chosen report", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(analyzable(USER));
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([
      analysis("a2", "2026-10-22T10:00:00Z"),
      analysis("a1", "2026-10-21T10:00:00Z"),
    ]);
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Analysis to view" }), "a1");
    await userEvent.click(screen.getByRole("button", { name: "View analysis" }));
    expect(navigation.push).toHaveBeenCalledWith("/benchmarks/analyses/a1");
  });

  it("keeps Harbor analyze beside SE analyze, with the credential it needs", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(analyzable(USER));
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByRole("button", { name: "SE analyze" })).toBeVisible();
    expect(await screen.findByRole("button", { name: "Analyze" })).toHaveAttribute("title", "Requires a configured credential compatible with codex and gpt-5.4-mini");
  });

  it("names why an attempt failed before grading instead of an empty error", async () => {
    const failed = { ...runs().items[1], trialId: "failed-1", agent: "antigravity-cli", model: "gpt-oss-120b", reward: null, exceptionType: null, attemptOutcome: "failed" as const, attemptFailure: { phase: "agent" as const, code: "agent_environment_error", message: "step security: ApiOverloadedError: Command failed (exit 3)", retryable: false }, href: "/trials/failed-1" };
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [failed] });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    const row = (await screen.findByRole("link", { name: "Open antigravity-cli run" })).closest("tr")!;
    expect(within(row).getByText("Failed")).toBeInTheDocument();
    expect(within(row).getByText("agent_environment_error")).toHaveAttribute("title", "step security: ApiOverloadedError: Command failed (exit 3)");
  });

  it("shows one Harbor analysis at a time across run rows", async () => {
    const first = analyzable(USER).items[0];
    const second = { ...first, trialId: "7c2d4e10-1d3f-4a52-9a1e-1b0a0c0d0e0f", agent: "claude-code", href: "/trials/7c2d4e10-1d3f-4a52-9a1e-1b0a0c0d0e0f" };
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [first, second] });
    vi.spyOn(analysesApi, "fetchAnalyses").mockResolvedValue([]);
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);
    vi.spyOn(trialStream, "fetchTrialAnalysisHistory").mockResolvedValue({ items: [], total: 0 });
    stubLaunchOptions();
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    const [one, two] = await screen.findAllByRole("button", { name: /^History/ });
    await userEvent.click(one);
    await userEvent.click(two);
    expect(screen.getAllByRole("region", { name: "Harbor analysis" })).toHaveLength(1);
  });

  it("names the platform's failure code over the exception when a run has both", async () => {
    const failed = { ...runs().items[1], trialId: "verifier-1", agent: "codex", reward: null, exceptionType: "RewardFileNotFoundError", attemptOutcome: "failed" as const, attemptFailure: { phase: "verifier" as const, code: "judge_credential_unusable", message: "the judge credential was refused", retryable: false }, href: "/trials/verifier-1" };
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [failed] });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    const row = (await screen.findByRole("link", { name: "Open codex run" })).closest("tr")!;
    expect(within(row).getByText("judge_credential_unusable")).toHaveAttribute("title", "RewardFileNotFoundError: the judge credential was refused");
  });

  it("shows retained partial cost estimates", async () => {
    const fixture = runs();
    const items = [...fixture.items];
    items[0] = { ...items[0], costUsd: null, retainedMetrics: { total_trajectories: 8, observed_trajectories: 8, estimated_cost_usd: 0.5, estimated_trajectories: 6, known_prompt_tokens: null, prompt_tokens_covered_trajectories: 0, known_cached_tokens: null, cached_tokens_covered_trajectories: 0, known_completion_tokens: null, completion_tokens_covered_trajectories: 0, known_cost_usd: null, cost_usd_covered_trajectories: 0, pricing_basis: "Frozen catalog token rates" } };
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText("$0.5000 · partial")).toBeVisible();
  });
});

describe("TaskRunsSection follows its task's runs", () => {
  const family = vi.mocked(useZeroRunsByFamily);
  const apiRun = { ...runs().items[1], solved: true };

  afterEach(() => family.mockReset());

  /** A run-group run as `runs.byFamily` syncs it. Its trial is stored as it ends, just before its status says so. */
  function familyRow(status: "running" | "succeeded", { grades = [] as string[], cost = 0.1, stored = status === "succeeded" } = {}): ZeroRunRow {
    const done = status === "succeeded";
    const outcomes = stored ? { [apiRun.trialId]: { configuration: DIGEST, eligible: true, graded: true, solved: true, reward: 1, grades } } : {};
    return {
      jobId: JOB_ID, submittedAt: Date.parse("2026-08-22T11:59:00Z"), statusRank: done ? 3 : 2, hasReward: done, bestReward: done ? 1 : null, graded: done,
      row: { job_id: JOB_ID, task_id: TASK_ID, task_org: "mercor", task_name: "apex-0001", task_version: 1, status, cost_usd: cost, trial_ids: stored ? [apiRun.trialId] : [], trial_outcomes: outcomes },
      outcomeParts: [],
    };
  }

  /** The section with the family feed answering *first*; the returned call delivers the feed's next answer. */
  function follow(first: ZeroRunRow[], client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
    family.mockReturnValue(first);
    const section = () => <QueryClientProvider client={client}><TaskRunsSection task={task()} devUserId={USER} /></QueryClientProvider>;
    const view = render(section());
    return (next: ZeroRunRow[]) => { family.mockReturnValue(next); view.rerender(section()); };
  }

  it("reads the list again when a run group's run finishes, so its row shows", async () => {
    const load = vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValueOnce(NO_RUNS).mockResolvedValue({ items: [apiRun] });
    const deliver = follow([familyRow("running")]);
    await screen.findByText("No visible runs");

    deliver([familyRow("running", { stored: true })]);
    await act(async () => {});
    expect(load).toHaveBeenCalledTimes(1);
    deliver([familyRow("succeeded")]);

    expect(await screen.findByRole("link", { name: "Open codex run" })).toBeVisible();
    expect(load).toHaveBeenCalledTimes(2);
    expect(family).toHaveBeenCalledWith("mercor/apex-0001", true);
  });

  it("reads again after a list read already under way when a run finishes during it", async () => {
    const first = Promise.withResolvers<TaskRuns>();
    const load = vi.spyOn(datasetApi, "fetchTaskRuns").mockReturnValueOnce(first.promise).mockResolvedValue({ items: [apiRun] });
    const deliver = follow([familyRow("running")]);

    deliver([familyRow("succeeded")]);
    await act(async () => first.resolve(NO_RUNS));

    expect(await screen.findByRole("link", { name: "Open codex run" })).toBeVisible();
    expect(load).toHaveBeenCalledTimes(2);
  });

  it("reads the list again when a finished run is regraded", async () => {
    const load = vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValueOnce({ items: [apiRun] }).mockResolvedValue({ items: [{ ...apiRun, reward: 0.5 }] });
    const deliver = follow([familyRow("succeeded")]);
    await screen.findByText("1.00");
    expect(load).toHaveBeenCalledTimes(1);

    deliver([familyRow("succeeded", { grades: ["0.5"] })]);

    expect(await screen.findByText("0.50")).toBeVisible();
    expect(load).toHaveBeenCalledTimes(2);
  });

  it("reads nothing while a run in flight changes, or the feed repeats itself", async () => {
    const load = vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(NO_RUNS);
    const deliver = follow([familyRow("running")]);
    await screen.findByText("No visible runs");

    deliver([familyRow("running", { cost: 0.4 })]);
    deliver([familyRow("running", { cost: 0.4 })]);
    await act(async () => {});

    expect(load).toHaveBeenCalledTimes(1);
  });

  it("reads once when the feed's first answer names a finished run the cached list lacks", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
    client.setQueryData(queryKeys.taskRuns(TASK_ID, USER), NO_RUNS);
    const load = vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [apiRun] });

    follow([familyRow("succeeded")], client);

    expect(await screen.findByRole("link", { name: "Open codex run" })).toBeVisible();
    expect(load).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["the row's public outcome", (row: ZeroRunRow) => row],
    ["a part the reader's key holds", (row: ZeroRunRow) => ({ ...row, row: { ...(row.row as object), trial_outcomes: {} }, outcomeParts: [{ outcomes: (row.row as { trial_outcomes: NonNullable<ZeroRunRow["outcomeParts"]>[number]["outcomes"] }).trial_outcomes }] })],
  ])("reads once when the feed's first answer rescores a listed trial in %s", async (_case, carried) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
    client.setQueryData(queryKeys.taskRuns(TASK_ID, USER), { items: [{ ...apiRun, reward: 0.5 }] });
    const load = vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [apiRun] });

    follow([carried(familyRow("succeeded"))], client);

    expect(await screen.findByText("1.00")).toBeVisible();
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("reads nothing when the feed's first answer scores the cached list as it stands, or names only grades", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
    client.setQueryData(queryKeys.taskRuns(TASK_ID, USER), { items: [apiRun] });
    const load = vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [apiRun] });

    follow([{ ...familyRow("succeeded"), outcomeParts: [{ outcomes: { [apiRun.trialId]: { grades: ["graded-elsewhere"] } } }] }], client);
    await act(async () => {});

    expect(load).not.toHaveBeenCalled();
  });

  it.each([["answers", []], ["is awaited", ZERO_PENDING]] as const)("holds no stream subject while the replica %s", async (_case, answer) => {
    installFakeEventSource();
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [apiRun] });
    family.mockReturnValue(answer as ReturnType<typeof useZeroRunsByFamily>);

    render(<TaskRunsSection task={task()} devUserId={USER} />, { wrapper: liveWrapper().Wrapper });
    await screen.findByRole("link", { name: "Open codex run" });
    await act(async () => {});

    expect(streamSubjects()).toEqual([]);
  });

  it.each([["no replica answers", undefined], ["the replica's read was revoked", { zeroReadRevokedAt: 1 }]])(
    "re-reads on the viewer's runs alone while %s, and on no other task's event", async (_case, answer) => {
      installFakeEventSource();
      const load = vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(NO_RUNS);
      family.mockReturnValue(answer);
      render(<TaskRunsSection task={task()} devUserId={USER} />, { wrapper: liveWrapper().Wrapper });
      await waitFor(() => expect(streamSubjects()).toEqual([`user_runs:${USER}`]));
      await screen.findByText("No visible runs");
      await act(async () => markReady());
      const before = load.mock.calls.length;

      await act(async () => emitChange(["job:11111111-1111-4111-8111-111111111111", "trial:22222222-2222-4222-8222-222222222222", "run_group:33333333-3333-4333-8333-333333333333"]));
      expect(load).toHaveBeenCalledTimes(before);

      load.mockResolvedValue({ items: [apiRun] });
      act(() => emitChange([`user_runs:${USER}`]));
      expect(await screen.findByRole("link", { name: "Open codex run" })).toBeVisible();
    });
});
