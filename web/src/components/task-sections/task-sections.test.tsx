import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { GateCheck, Task } from "@/contracts";
import type { ManifestEntry, TaskRuns } from "@/data/dataset-client";
import * as datasetApi from "@/data/dataset-client";
import * as trialStream from "@/data/trial-stream";

import {
  TaskEnvironment,
  TaskFiles,
  TaskGateEvidence,
  TaskRunsSection,
} from "./task-sections";

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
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
    label: "check · harbor analyze",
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
        canAnalyze: false,
        href: "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
      },
    ],
    ...overrides,
  };
}

/** One analyzable API run with the given model. */
function analyzable(model: string | null): TaskRuns {
  return {
    items: [
      {
        trialId: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
        agent: "codex",
        model,
        reward: 1,
        stepCount: null,
        toolCallCount: null,
        durationMs: 14_000,
        costUsd: model ? 0.14 : null,
        exceptionType: null,
        startedAt: "2026-08-22T12:00:00Z",
        finishedAt: "2026-08-22T12:00:14Z",
        source: "api",
        canAnalyze: true,
        href: "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
      },
    ],
  };
}

/** Renders *element* under a fresh query client. */
function show(element: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(<QueryClientProvider client={client}>{element}</QueryClientProvider>);
}

beforeEach(() => {
  Object.defineProperty(Element.prototype, "getAnimations", { configurable: true, value: () => [] });
});

afterEach(() => {
  Reflect.deleteProperty(Element.prototype, "getAnimations");
  vi.restoreAllMocks();
});

describe("TaskEnvironment", () => {
  it("surfaces the runtime and the MCP servers the task declares in task.toml", async () => {
    show(<TaskEnvironment task={task()} />);

    expect(screen.getByText("ge-composed:abc123")).toBeInTheDocument();
    expect(screen.getByText("1 connected")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /MCP servers/ }));
    expect(await screen.findByText("clock")).toBeInTheDocument();
    expect(screen.getByText("/usr/local/bin/ge-mcp clock")).toBeInTheDocument();
  });

  it("reads the bundle URL only when the download is pressed", async () => {
    const bundle = vi.spyOn(datasetApi, "fetchTaskBundleUrl").mockResolvedValue("https://storage.invalid/bundle.tar.gz");
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    show(<TaskEnvironment task={task()} />);

    expect(bundle).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Download task bundle" }));
    expect(bundle).toHaveBeenCalledWith(TASK_ID);
    expect(open).toHaveBeenCalledWith("https://storage.invalid/bundle.tar.gz", "_blank", "noopener,noreferrer");
  });

  it("offers no download for a task indexed with no archive", () => {
    show(<TaskEnvironment task={task({ archiveDigest: null })} />);

    expect(screen.getByText("Index only")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Download task bundle" })).toBeNull();
  });
});

describe("TaskFiles", () => {
  it("fetches and renders a selected bundle file on demand", async () => {
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    const file = vi.spyOn(datasetApi, "fetchTaskFile").mockResolvedValue({
      path: "task.toml",
      content: TASK_TOML,
      digest: DIGEST,
      sizeBytes: 512,
      mode: "0644",
    });
    show(<TaskFiles task={task()} devUserId={USER} />);

    expect(await screen.findByText("Select a file to preview")).toBeInTheDocument();
    expect(file).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: /task\.toml/ }));
    expect(await screen.findByLabelText("Preview task.toml")).toHaveTextContent('docker_image = "ge-composed:abc123"');
    expect(file).toHaveBeenCalledWith(TASK_ID, "task.toml", expect.anything());
  });

  it("opens with a named file previewed", async () => {
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    vi.spyOn(datasetApi, "fetchTaskFile").mockResolvedValue({ path: "task.toml", content: "[task]", digest: DIGEST, sizeBytes: 6, mode: "0644" });
    show(<TaskFiles task={task()} devUserId={USER} initialFile="task.toml" />);

    expect(await screen.findByLabelText("Preview task.toml")).toHaveTextContent("[task]");
  });

  it("names the tree gap rather than showing an empty file list", async () => {
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(undefined);
    show(<TaskFiles task={task()} devUserId={USER} />);

    expect(await screen.findByText(`GET /tasks/${TASK_ID}/tree`)).toBeInTheDocument();
  });
});

describe("TaskGateEvidence", () => {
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

    expect(screen.getByText("Awaiting first check")).toBeInTheDocument();
    expect(screen.queryByText(/Reward 0/)).toBeNull();
  });
});

describe("TaskRunsSection", () => {
  it("lists each run with its trace state and links to its trace", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(runs());
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText("claude-code")).toBeInTheDocument();
    expect(screen.getByText(/claude-sonnet-5 · 16 steps · 21 calls/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open claude-code run" })).toHaveAttribute("href", "/bench/corpus-trial-1");
    expect(screen.getByText("trajectory")).toBeInTheDocument();
    expect(screen.getByText("metadata only")).toBeInTheDocument();
    expect(datasetApi.fetchTaskRuns).toHaveBeenCalledWith(TASK_ID, DIGEST, expect.anything());
  });

  it("states who can see runs and routes to the runs surface when there are none", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(NO_RUNS);
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText("No visible runs")).toBeInTheDocument();
    expect(screen.getByText(/everyone’s runs for a public task/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Browse all runs/ })).toHaveAttribute("href", "/runs");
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

  it.each([
    [[1, 0.6, 0], "Agents split"],
    [[0.6, 0], "Agents split"],
    [[0, 0], "All agents failed"],
    [[1, 1], "All agents passed"],
  ] as const)("names the spread of %j as %s", async (rewards, label) => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({
      items: rewards.map((reward, index) => ({ ...runs().items[0], trialId: `t${index}`, agent: `agent-${index}`, reward, href: `/bench/t${index}` })),
    });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText(label)).toBeInTheDocument();
  });

  it("colours a partial score distinctly from a pass and a failure", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({
      items: [1, 0.6, 0].map((reward, index) => ({ ...runs().items[0], trialId: `t${index}`, agent: `agent-${index}`, reward, href: `/bench/t${index}` })),
    });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    const classes = new Set([(await screen.findByText("1.00")).className, screen.getByText("0.60").className, screen.getByText("0.00").className]);
    expect(classes.size).toBe(3);
  });

  it.each([
    ["gpt-5.4-mini", "Requires a configured credential compatible with codex and gpt-5.4-mini"],
    ["self-hosted/unsloth/NVIDIA-Nemotron-3.5-GGUF", "Requires a configured credential compatible with codex and NVIDIA-Nemotron-3.5-GGUF"],
  ])("offers Harbor analysis for a completed owned API run of %s", async (model, title) => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(analyzable(model));
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByRole("button", { name: "Analyze" })).toHaveAttribute("title", title);
  });

  it("keeps Harbor analysis available for inline model repair", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(analyzable(null));
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByRole("link", { name: "Open codex run" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Analyze" })).toBeVisible();
  });

  it("offers a retained analysis report when no source model was retained", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(analyzable(null));
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue({
      jobId: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
      sourceTrialId: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
      status: "succeeded",
      agent: "codex",
      model: "gpt-5.4-mini",
      report: { summary: "Retained Beast analysis" },
      error: null,
    });
    const startAnalysis = vi.spyOn(trialStream, "startTrialAnalysis").mockRejectedValue(new Error("must not launch"));
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    vi.spyOn(trialStream, "fetchTrialAnalysisHistory").mockResolvedValue({ items: [], total: 0 });
    vi.spyOn(trialStream, "fetchTrialAnalysisReport").mockResolvedValue("Retained Beast analysis");
    await userEvent.click(await screen.findByRole("button", { name: "History" }));
    expect(await screen.findByRole("region", { name: "Harbor analysis" })).toHaveTextContent("Retained Beast analysis");
    expect(startAnalysis).not.toHaveBeenCalled();
  });

  it("shows retained partial cost estimates", async () => {
    const fixture = runs();
    const items = [...fixture.items];
    items[0] = { ...items[0], costUsd: null, retainedMetrics: { total_trajectories: 8, observed_trajectories: 8, estimated_cost_usd: 0.5, estimated_trajectories: 6, known_prompt_tokens: null, prompt_tokens_covered_trajectories: 0, known_cached_tokens: null, cached_tokens_covered_trajectories: 0, known_completion_tokens: null, completion_tokens_covered_trajectories: 0, known_cost_usd: null, cost_usd_covered_trajectories: 0, pricing_basis: "Frozen catalog token rates" } };
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items });
    show(<TaskRunsSection task={task()} devUserId={USER} />);

    expect(await screen.findByText("$0.5000 estimated · partial (6/8 trajectories)")).toBeVisible();
  });
});
