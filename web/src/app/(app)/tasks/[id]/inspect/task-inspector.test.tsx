import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ManifestEntry, TaskInspection, TaskRuns } from "@/data/dataset-client";
import * as datasetApi from "@/data/dataset-client";
import * as trialStream from "@/data/trial-stream";
import * as identityStore from "@/lib/identity-store";

import {
  TaskInspector,
  TaskInspectorController,
  TaskInspectorView,
  type TaskInspectorViewProps,
} from "./task-inspector";

const routerPush = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
}));

const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const DIGEST = `sha256:${"a".repeat(64)}`;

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

function inspection(overrides: Partial<TaskInspection> = {}): TaskInspection {
  return {
    id: TASK_ID,
    org: "mercor",
    name: "apex-0001",
    version: 1,
    title: "Reconcile the Q3 ledger",
    summary: null,
    domain: "finance",
    category: "Research",
    difficulty: "hard",
    state: "accepted",
    tags: ["ledger"],
    appSlugs: ["sheets"],
    digest: DIGEST,
    archiveDigest: `sha256:${"b".repeat(64)}`,
    contributorId: "corpus",
    createdAt: "2026-08-21T12:00:00Z",
    instruction: "Reconcile every ledger entry against the bank statement.",
    taskToml: TASK_TOML,
    config: {
      environment: {
        docker_image: "ge-composed:abc123",
        network_mode: "public",
        cpus: 2,
        memory_mb: 4096,
        mcp_servers: [
          { name: "clock", transport: "stdio", command: "/usr/local/bin/ge-mcp", args: ["clock"] },
        ],
      },
    },
    verifierModes: { task: "shared", steps: [] },
    criteria: {
      aggregation: "weighted_mean",
      criteria: [
        {
          id: "c1",
          statement: "Every entry is reconciled",
          kind: "judge",
          weight: 2,
          path: "tests/reconcile.py",
          dimension: "accuracy",
          fn: "rk.judge",
          config: {},
        },
      ],
    },
    gate: {
      checks: [
        { id: "schema", label: "schema valid", kind: "check", status: "pass" },
        {
          id: "canary",
          label: "canary present",
          kind: "info",
          status: "pass",
        },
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
            criteria: [
              {
                id: "taskgen_quality",
                outcome: "pass",
                explanation: "The task is self-contained.",
              },
            ],
          },
        },
      ],
      outcome: "passing",
      passed: true,
      nopReward: 0,
      oracleReward: 1,
      canaryPresent: true,
      schemaValid: true,
      qualityCheckPassed: true,
      checkedAt: "2026-08-22T12:00:00Z",
    },
    bundleUrl: "https://storage.invalid/bundle.tar.gz",
    canEdit: false,
    provenance: "benchmark_reference",
    ...overrides,
  };
}

const MANIFEST: readonly ManifestEntry[] = [
  { path: "task.toml", directory: false, sizeBytes: 512, digest: DIGEST, mode: "0644" },
];

function renderInspector() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return render(
    <TaskInspectorController taskId={TASK_ID} View={TaskInspectorView} />,
    { wrapper: Wrapper },
  );
}

function renderHeroInspector() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <TaskInspector taskId={TASK_ID} />
    </QueryClientProvider>,
  );
}

function ContractProbe({
  task,
  manifest,
  runs: taskRuns,
  capabilities,
}: TaskInspectorViewProps) {
  return (
    <output data-testid="inspector-contract">
      {task.name}:{manifest.data?.length ?? 0}:{taskRuns.data?.items.length ?? 0}:
      {String(capabilities.canWrite)}
    </output>
  );
}

const NO_RUNS: TaskRuns = { items: [] };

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

beforeEach(() => {
  Object.defineProperty(Element.prototype, "getAnimations", {
    configurable: true,
    value: () => [],
  });
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(NO_RUNS);
});

afterEach(() => {
  Reflect.deleteProperty(Element.prototype, "getAnimations");
  vi.restoreAllMocks();
});

describe("TaskInspector", () => {
  it.each(["standard", "hero"])("hides undeclared native weights in the %s inspector", async (view) => {
    const task = inspection();
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue({ ...task, criteria: { ...task.criteria, aggregation: "reported" } });
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    if (view === "hero") {
      renderHeroInspector();
      await userEvent.click(await screen.findByRole("tab", { name: /Evaluation/ }));
    } else renderInspector();
    expect(await screen.findByText("Every entry is reconciled")).toBeVisible();
    expect(screen.getByText(/verifier-defined scoring/)).toBeVisible();
    expect(screen.queryByText(/weight/i)).toBeNull();
  });

  it.each(["standard", "hero"])("shows supported weights in a mixed %s inspector", async (view) => {
    /** Check each row, not only the mixed rubric column heading. */
    const task = inspection();
    const supported = { ...task.criteria.criteria[0], editable: true };
    const advanced = { ...supported, id: "advanced", editable: false, statement: "Advanced rubric", weight: -1 };
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue({ ...task, criteria: { ...task.criteria, aggregation: "reported", criteria: [supported, advanced] } });
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    if (view === "hero") {
      renderHeroInspector();
      await userEvent.click(await screen.findByRole("tab", { name: /Evaluation/ }));
    } else renderInspector();
    const advancedCopy = await screen.findByText("Advanced rubric");
    const supportedCopy = screen.getByText("Every entry is reconciled");
    const supportedRow = view === "hero" ? supportedCopy.parentElement!.parentElement! : supportedCopy.closest("li")!;
    const advancedRow = view === "hero" ? advancedCopy.parentElement!.parentElement! : advancedCopy.closest("li")!;
    expect(within(supportedRow).getByText(view === "hero" ? "2" : "weight 2")).toBeVisible();
    expect(within(advancedRow).queryByText(view === "hero" ? "-1" : "weight -1")).toBeNull();
  });

  it("feeds alternate renderers the same task, manifest, runs, and permissions", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    vi.mocked(datasetApi.fetchTaskRuns).mockResolvedValue(runs());

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    render(
      <QueryClientProvider client={client}>
        <TaskInspectorController taskId={TASK_ID} View={ContractProbe} />
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(screen.getByTestId("inspector-contract")).toHaveTextContent(
        "apex-0001:1:2:true",
      ),
    );
  });

  it("shows the instruction, criteria, and gate without creating a draft", async () => {
    const load = vi
      .spyOn(datasetApi, "fetchTaskInspection")
      .mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderInspector();

    expect(
      await screen.findByText(
        "Reconcile every ledger entry against the bank statement.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Every entry is reconciled")).toBeInTheDocument();
    // The pane header and the gate row both name the outcome.
    expect(screen.getAllByText("passing")).toHaveLength(2);
    expect(load).toHaveBeenCalledWith(TASK_ID, expect.anything());
  });

  it("renders no status chip for an imported benchmark task", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(
      inspection({ provenance: "benchmark_reference", state: "draft" }),
    );
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderHeroInspector();

    await screen.findByText("Reconcile every ledger entry against the bank statement.");
    expect(screen.queryByText("draft")).not.toBeInTheDocument();
    expect(document.querySelector("[data-task-inspector='heroui']")).toBeInTheDocument();
    expect(document.querySelector("main[data-task-inspector='heroui']")).toBeNull();
  });

  it("shows the status chip for a contributed task", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(
      inspection({ provenance: "contributed", state: "accepted" }),
    );
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderHeroInspector();

    expect(await screen.findByText("accepted")).toBeInTheDocument();
  });

  it("renders an empty taxonomy domain without breaking the inspector", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(
      inspection({ domain: null }),
    );
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderHeroInspector();

    const domain = await screen.findByText("Domain");
    expect(domain.parentElement).toHaveTextContent("Domain—");
  });

  it("shows retained gate facts and analysis without a singular verdict", async () => {
    const task = inspection();
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(task);
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Evaluation/ }));

    expect(screen.getByText("NOP").parentElement).toHaveTextContent(
      "PassedReward 0 · target 0.0",
    );
    expect(screen.getByText("Oracle").parentElement).toHaveTextContent(
      "PassedReward 1 · target 1.0",
    );
    expect(screen.queryByText("passing")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Run (NOP|Oracle)/ })).toBeNull();
    expect(screen.getByText("The task is self-contained.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open retained analysis" })).toHaveAttribute(
      "href",
      "/trials/44444444-4444-4444-8444-444444444444",
    );
  });

  it("keeps void rung errors visible instead of replacing them with targets", async () => {
    const task = inspection();
    const gate = task.gate!;
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(
      inspection({
        gate: {
          ...gate,
          nopReward: null,
          checks: gate.checks.map((check) =>
            check.id === "nop"
              ? { ...check, status: "void", detail: "Verifier reward is missing." }
              : check,
          ),
        },
      }),
    );
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Evaluation/ }));

    expect(screen.getByText("NOP").parentElement).toHaveTextContent(
      "VoidVerifier reward is missing.",
    );
    expect(screen.getByText("NOP").parentElement).not.toHaveTextContent("Target 0.0");
  });

  it("marks retained analysis outcomes with their failure semantics", async () => {
    const task = inspection();
    const gate = task.gate!;
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(
      inspection({
        gate: {
          ...gate,
          checks: gate.checks.map((check) =>
            check.id === "check" && check.report
              ? {
                  ...check,
                  report: {
                    ...check.report,
                    criteria: [
                      {
                        id: "retained_complete",
                        outcome: "pass",
                        explanation: "The retained evidence is complete.",
                      },
                      {
                        id: "taskgen_quality",
                        outcome: "fail",
                        explanation: "The retained evidence is incomplete.",
                      },
                    ],
                  },
                }
              : check,
          ),
        },
      }),
    );
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Evaluation/ }));

    const passing = screen.getByText("pass");
    const failing = screen.getByText("fail");
    expect(failing).toHaveAttribute("data-outcome", "fail");
    expect(failing.className).not.toBe("");
    expect(failing.className).not.toBe(passing.className);
    expect(screen.getByText("The retained evidence is incomplete.")).toBeInTheDocument();
  });

  it("renders an absent import canary as provenance rather than a failed rung", async () => {
    const task = inspection();
    const gate = task.gate!;
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(
      inspection({
        gate: {
          ...gate,
          canaryPresent: false,
          checks: gate.checks.map((check) =>
            check.id === "canary"
              ? {
                  ...check,
                  label: "canary absent",
                  status: "not_run",
                  detail: "Imported bundles legitimately carry no platform canary.",
                }
              : check,
          ),
        },
      }),
    );
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Evaluation/ }));

    const canary = screen.getByText("Canary").parentElement;
    expect(canary).toHaveAttribute("data-kind", "info");
    expect(canary).toHaveTextContent(
      "AbsentImported bundles legitimately carry no platform canary.",
    );
    expect(canary).not.toHaveTextContent("Failed");
  });

  it("names and links the server-owned lane for an active gate rung", async () => {
    const task = inspection();
    const gate = task.gate!;
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(
      inspection({
        gate: {
          ...gate,
          nopReward: null,
          checks: gate.checks.map((check) =>
            check.id === "nop"
              ? {
                  ...check,
                  status: "running",
                  jobId: "11111111-1111-4111-8111-111111111111",
                  executionLane: "GCP Batch · us-east1",
                }
              : check,
          ),
        },
      }),
    );
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Evaluation/ }));

    expect(screen.getByText("NOP").parentElement).toHaveTextContent(
      "RunningTarget 0.0GCP Batch · us-east1",
    );
    expect(screen.getByRole("link", { name: "Open active NOP job" })).toHaveAttribute(
      "href",
      `/tasks/${TASK_ID}`,
    );
  });

  it("uses semantic pill colors for taxonomy and tools", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderInspector();

    expect(await screen.findByText("Domain · finance")).toHaveClass("text-model");
    expect(screen.getByText("Category · Research")).toHaveClass("text-model");
    expect(screen.getByText("ledger")).toHaveClass("text-model");
    expect(screen.getByText("sheets")).toHaveClass("text-cost");
    expect(
      screen.getAllByTitle(DIGEST).find((element) =>
        element.classList.contains("rounded-full"),
      ),
    ).toHaveClass("text-muted");
  });

  it("surfaces the MCP servers the task declares in task.toml", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderInspector();

    expect(await screen.findByText("clock")).toBeInTheDocument();
    expect(screen.getByText("/usr/local/bin/ge-mcp clock")).toBeInTheDocument();
    expect(screen.getByText("ge-composed:abc123")).toBeInTheDocument();
  });

  it("maps the bundle to object storage without downloading it", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderInspector();

    expect(
      await screen.findByRole("link", { name: "download bundle" }),
    ).toHaveAttribute("href", "https://storage.invalid/bundle.tar.gz");
    expect(screen.getByText("1 files · 0 directories · 512 B")).toBeInTheDocument();
  });

  it("fetches and renders a selected bundle file on demand", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    const file = vi.spyOn(datasetApi, "fetchTaskFile").mockResolvedValue({
      path: "task.toml",
      content: TASK_TOML,
      digest: DIGEST,
      sizeBytes: 512,
      mode: "0644",
    });

    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Files/ }));
    expect(screen.getByText("Select a file to preview")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /task\.toml/ }));
    expect(await screen.findByLabelText("Preview task.toml")).toHaveTextContent(
      'docker_image = "ge-composed:abc123"',
    );
    expect(file).toHaveBeenCalledWith(TASK_ID, "task.toml", expect.anything());
  });

  it("names the tree gap rather than showing an empty file list", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(undefined);

    renderInspector();

    expect(
      await screen.findByText(`GET /tasks/${TASK_ID}/tree`),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("The manifest describes no entries."),
    ).not.toBeInTheDocument();
  });

  it("says a gate has not run instead of drawing a null reward as zero", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(
      inspection({ gate: null, bundleUrl: null }),
    );
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderInspector();

    expect(
      await screen.findByText("The validity gate has not run against this version."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("not stored — the row is indexed with no archive"),
    ).toBeInTheDocument();
  });

  it("disables Run for a read-only identity and says why", async () => {
    identityStore.setIdentity(identityStore.PRESETS.lab);
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderHeroInspector();

    const run = await screen.findByRole("button", { name: "Run task" });
    expect(run).toBeDisabled();
    expect(run.parentElement).toHaveAttribute(
      "title",
      "Read-only identity — launching a run needs an authoring identity",
    );
    expect(run).toHaveAccessibleDescription(
      "Read-only identity — launching a run needs an authoring identity",
    );
  });

  it("offers Harbor analysis for a completed owned API run", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(
      runs({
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
            canAnalyze: true,
            href: "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
          },
        ],
      }),
    );
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);

    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Runs/ }));

    expect(await screen.findByRole("button", { name: "Analyze" })).toHaveAttribute(
      "title",
      "Requires a configured credential compatible with codex and gpt-5.4-mini",
    );
  });

  it("names a self-hosted run's bare model in the Analyze tooltip", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(
      runs({
        items: [
          {
            trialId: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
            agent: "codex",
            model: "self-hosted/unsloth/NVIDIA-Nemotron-3.5-GGUF",
            reward: 1,
            stepCount: null,
            toolCallCount: null,
            durationMs: 14_000,
            costUsd: 0.14,
            exceptionType: null,
            startedAt: "2026-08-22T12:00:00Z",
            finishedAt: "2026-08-22T12:00:14Z",
            source: "api",
            canAnalyze: true,
            href: "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
          },
        ],
      }),
    );
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);

    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Runs/ }));

    expect(await screen.findByRole("button", { name: "Analyze" })).toHaveAttribute(
      "title",
      "Requires a configured credential compatible with codex and NVIDIA-Nemotron-3.5-GGUF",
    );
  });

  it("keeps Harbor analysis available for inline model repair", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(
      runs({
        items: [
          {
            trialId: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
            agent: "codex",
            model: null,
            reward: 1,
            stepCount: null,
            toolCallCount: null,
            durationMs: 14_000,
            costUsd: null,
            exceptionType: null,
            startedAt: "2026-08-22T12:00:00Z",
            finishedAt: "2026-08-22T12:00:14Z",
            source: "api",
            canAnalyze: true,
            href: "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
          },
        ],
      }),
    );
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue(null);

    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Runs/ }));

    expect(await screen.findByRole("link", { name: "Open codex run" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Analyze" })).toBeVisible();
  });

  it("offers a retained analysis report when no source model was retained", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(
      runs({
        items: [
          {
            trialId: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
            agent: "codex",
            model: null,
            reward: 1,
            stepCount: null,
            toolCallCount: null,
            durationMs: 14_000,
            costUsd: null,
            exceptionType: null,
            startedAt: "2026-08-22T12:00:00Z",
            finishedAt: "2026-08-22T12:00:14Z",
            source: "api",
            canAnalyze: true,
            href: "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
          },
        ],
      }),
    );
    vi.spyOn(trialStream, "fetchTrialAnalysis").mockResolvedValue({
      jobId: "26af7554-ad7d-4141-b9bb-d31b12933aa0",
      sourceTrialId: "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
      status: "succeeded",
      agent: "codex",
      model: "gpt-5.4-mini",
      report: { summary: "Retained Beast analysis" },
      error: null,
    });
    const startAnalysis = vi
      .spyOn(trialStream, "startTrialAnalysis")
      .mockRejectedValue(new Error("must not launch"));

    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Runs/ }));

    vi.spyOn(trialStream, "fetchTrialAnalysisHistory").mockResolvedValue({ items: [], total: 0 });
    vi.spyOn(trialStream, "fetchTrialAnalysisReport").mockResolvedValue("Retained Beast analysis");
    const view = await screen.findByRole("button", { name: "History" });
    await userEvent.click(view);
    expect(await screen.findByRole("region", { name: "Harbor analysis" })).toHaveTextContent(
      "Retained Beast analysis",
    );
    expect(startAnalysis).not.toHaveBeenCalled();
  });

  it("reports a load failure as an alert", async () => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockRejectedValue(
      new Error("no task 138920ac"),
    );
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);

    renderInspector();

    expect(await screen.findByRole("alert")).toHaveTextContent("no task 138920ac");
  });
});

describe("TaskInspector runs", () => {
  beforeEach(() => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
  });

  it("lists each run in the bench row language and links to its trace", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(runs());

    renderInspector();

    expect(await screen.findByText("claude-code")).toBeInTheDocument();
    expect(
      screen.getByText("claude-sonnet-5 · 16 steps · 21 tool calls · 2:08"),
    ).toBeInTheDocument();
    expect(screen.getByText("$1.28")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /claude-code/ }),
    ).toHaveAttribute("href", "/bench/corpus-trial-1");
  });

  it("marks which runs open a real trajectory and which are metadata only", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(runs());

    renderInspector();

    expect(await screen.findByText("trajectory")).toBeInTheDocument();
    expect(screen.getByText("metadata only")).toBeInTheDocument();
  });

  it("names the spread so the reader opens a trace asking the right question", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(runs());

    renderInspector();

    // One scored 0.00 and one scored 1.00 — that is a split, not a failure.
    expect(await screen.findByText("agents split")).toBeInTheDocument();
  });

  /**
   * The copy here used to claim `GET /trials` returns only trials you
   * submitted. That stopped being true when trial visibility became
   * own-OR-benchmark (`services/visibility.py`) — the rule the principal
   * restated on 2026-08-27 as own runs plus everyone's on a public task — so
   * the page now states the real rule and points at the surface that lists
   * runs across every task.
   */
  it("states the real visibility rule and routes to the runs surface", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(NO_RUNS);

    renderInspector();

    expect(
      await screen.findByText("No runs are visible for this task."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/returns only trials\s+you submitted/),
    ).not.toBeInTheDocument();
    expect(screen.getByText(/if this task is public/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "All runs" })).toHaveAttribute(
      "href",
      "/runs",
    );
  });

  it("draws a void run as a dash rather than a failing zero", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(
      runs({
        items: [
          {
            trialId: "void-1",
            agent: "claude-code",
            model: null,
            reward: null,
            stepCount: null,
            toolCallCount: null,
            durationMs: null,
            costUsd: null,
            exceptionType: "Timeout",
            startedAt: null,
            finishedAt: null,
            source: "api",
            canAnalyze: false,
            href: "/trials/void-1",
          },
        ],
      }),
    );

    renderInspector();

    const row = (await screen.findByRole("link", { name: /claude-code/ })) as HTMLElement;
    // Both the score and the cost are absent, and neither is drawn as a zero.
    expect(within(row).getAllByText("—")).toHaveLength(2);
    expect(within(row).queryByText("0.00")).not.toBeInTheDocument();
    expect(within(row).queryByText("$0.0000")).not.toBeInTheDocument();
    expect(within(row).getByText("Timeout")).toBeInTheDocument();
  });
});

describe("TaskInspector partial rewards", () => {
  function scored(...rewards: (number | null)[]): TaskRuns {
    return {
      items: rewards.map((reward, index) => ({
        trialId: `t${index}`,
        agent: `agent-${index}`,
        model: null,
        reward,
        stepCount: null,
        toolCallCount: null,
        durationMs: null,
        costUsd: null,
        exceptionType: null,
        startedAt: null,
        finishedAt: null,
        source: "corpus" as const,
        canAnalyze: false,
        href: `/bench/t${index}`,
      })),
    };
  }

  beforeEach(() => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
  });

  it("colours a partial score distinctly from a pass and a failure", async () => {
    // APEX criteria aggregate weighted_mean, so 0.60 is real partial credit.
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(scored(1, 0.6, 0));

    renderInspector();

    expect((await screen.findByText("1.00")).className).toContain("text-ok");
    expect(screen.getByText("0.60").className).toContain("text-warn");
    expect(screen.getByText("0.00").className).toContain("text-err");
  });

  it("never claims all agents failed when one scored partial credit", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(scored(0.6, 0));

    renderInspector();

    expect(await screen.findByText("agents split")).toBeInTheDocument();
    expect(screen.queryByText("all agents failed")).not.toBeInTheDocument();
  });

  it("still calls a clean sweep of zeros an all-agents failure", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(scored(0, 0));

    renderInspector();

    expect(await screen.findByText("all agents failed")).toBeInTheDocument();
  });

  it("counts only a full score as a pass", async () => {
    vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue(scored(1, 1));

    renderInspector();

    expect(await screen.findByText("all agents passed")).toBeInTheDocument();
  });
});

describe("TaskInspector run affordance", () => {
  beforeEach(() => {
    vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
    vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
  });

  it("does not wrap the disabled Run in a navigating link", async () => {
    identityStore.setIdentity(identityStore.PRESETS.lab);

    renderInspector();

    const run = await screen.findByRole("button", { name: "▸ Run" });
    expect(run).toBeDisabled();
    // A disabled button inside an anchor still navigates on click, because
    // `disabled` sets pointer-events-none and the anchor takes the event.
    expect(run.closest("a")).toBeNull();
  });

  it("links Run to the workbench for an identity that may launch", async () => {
    renderInspector();

    const run = await screen.findByRole("button", { name: "▸ Run" });
    expect(run).not.toBeDisabled();
    expect(run.closest("a")).toHaveAttribute("href", `/tasks/${TASK_ID}`);
  });
});


it.each(["standard", "hero"])("shows retained partial estimates in the %s inspector", async (view) => {
  vi.spyOn(datasetApi, "fetchTaskInspection").mockResolvedValue(inspection());
  vi.spyOn(datasetApi, "fetchTaskManifest").mockResolvedValue(MANIFEST);
  const fixture = runs();
  const items = [...fixture.items];
  items[0] = { ...items[0], costUsd: null, retainedMetrics: { total_trajectories: 8, observed_trajectories: 8, estimated_cost_usd: 0.5, estimated_trajectories: 6, known_prompt_tokens: null, prompt_tokens_covered_trajectories: 0, known_cached_tokens: null, cached_tokens_covered_trajectories: 0, known_completion_tokens: null, completion_tokens_covered_trajectories: 0, known_cost_usd: null, cost_usd_covered_trajectories: 0, pricing_basis: "Frozen catalog token rates" } };
  vi.mocked(datasetApi.fetchTaskRuns).mockResolvedValue({ ...fixture, items });
  if (view === "hero") {
    renderHeroInspector();
    await userEvent.click(await screen.findByRole("tab", { name: /Runs/ }));
  } else renderInspector();
  expect(await screen.findByText("$0.5000 estimated · partial (6/8 trajectories)")).toBeVisible();
});
