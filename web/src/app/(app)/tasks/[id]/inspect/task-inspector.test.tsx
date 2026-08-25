import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ManifestEntry, TaskInspection } from "@/data/dataset-client";
import * as datasetApi from "@/data/dataset-client";
import * as identityStore from "@/lib/identity-store";

import { TaskInspector } from "./task-inspector";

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
  return render(<TaskInspector taskId={TASK_ID} />, { wrapper: Wrapper });
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("TaskInspector", () => {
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
    expect(load).toHaveBeenCalledWith(TASK_ID, "dev-contributor", expect.anything());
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

    renderInspector();

    const run = await screen.findByRole("button", { name: "▸ Run" });
    expect(run).toBeDisabled();
    expect(run).toHaveAttribute(
      "title",
      "Read-only identity — launching a run needs an authoring identity",
    );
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
