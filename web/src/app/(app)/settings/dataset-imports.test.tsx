import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type {
  DatasetPipelineDefinition,
  DatasetPipelineRun,
} from "@/data/dataset-pipeline-client";
import { DatasetPipelineRequestError } from "@/data/dataset-pipeline-client";
import * as identityStore from "@/lib/identity-store";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

import { DatasetImports } from "./dataset-imports";

const DEFINITION_ID = "e9700fb9-eac2-54d4-ab34-377a8e744186";
const BLOCKED_DEFINITION_ID = "0ed545e7-7bc8-4e56-9918-13cd3950ab83";
const RUN_ID = "4f9d918b-f8bc-41ec-b068-0d0924275d5a";
const RETRY_RUN_ID = "1e546eaf-c919-4533-af30-66fb6a02eab8";
const REQUESTED_RUN_ID = "f1a9c81a-6c5c-472c-9bce-2f8e4d5101fd";
const PUBLICATION_ID = "3610d952-ff91-4008-8d96-d6517423aee7";
const MISSING_DEFINITION_ID = "d961e665-6a2c-48b1-ab9d-e8d3d80a5ad8";

const mocks = vi.hoisted(() => ({
  definitions: vi.fn(),
  runs: vi.fn(),
  sync: vi.fn(),
  start: vi.fn(),
  cancel: vi.fn(),
  names: vi.fn(),
}));

vi.mock("@/data/person-names-hooks", () => ({ usePersonNames: mocks.names }));

vi.mock("@/data/dataset-pipeline-hooks", () => ({
  useDatasetPipelineDefinitions: mocks.definitions,
  useDatasetPipelineRuns: mocks.runs,
  useSyncDatasetCatalog: mocks.sync,
  useStartDatasetPipelineRun: mocks.start,
  useCancelDatasetPipelineRun: mocks.cancel,
}));

function definition(
  overrides: Partial<DatasetPipelineDefinition> = {},
): DatasetPipelineDefinition {
  return {
    definitionId: DEFINITION_ID,
    catalogDatasetId: "agencybench",
    manifestPath: "agencybench/tasks/dataset.toml",
    sourceId: "agencybench/source",
    sourceRevision: "a".repeat(40),
    family: "agencybench",
    readiness: "runnable",
    taskCount: 14,
    adapterName: "catalog-adoption",
    adapterVersion: "1",
    mappingDigest: `sha256:${"b".repeat(64)}`,
    catalogDigest: `sha256:${"d".repeat(64)}`,
    blockedReasons: [],
    active: true,
    observedAt: "2026-08-26T12:00:00Z",
    ...overrides,
  };
}

function run(overrides: Partial<DatasetPipelineRun> = {}): DatasetPipelineRun {
  return {
    runId: RUN_ID,
    definitionId: DEFINITION_ID,
    workflowId: `dataset-publish-${RUN_ID}`,
    status: "running",
    stage: "curate",
    requestedBy: "dev-admin",
    forceAdd: false,
    conversionIdentity: `sha256:${"f".repeat(64)}`,
    manifestDigest: null,
    publicationDatasetId: null,
    taskTotal: null,
    failureTotal: null,
    logicalBytes: null,
    uniqueBytes: null,
    dedupRatio: null,
    walkSeconds: null,
    uploadSeconds: null,
    replayVerified: null,
    errorCode: null,
    errorDetail: null,
    createdAt: "2026-08-26T12:00:00Z",
    startedAt: "2026-08-26T12:00:01Z",
    finishedAt: null,
    ...overrides,
  };
}

function mutation(overrides: Record<string, unknown> = {}) {
  return {
    mutate: vi.fn(),
    isPending: false,
    data: undefined,
    error: null,
    variables: undefined,
    ...overrides,
  };
}

function setDefinitions(items: readonly DatasetPipelineDefinition[]) {
  mocks.definitions.mockReturnValue({
    data: { items, total: items.length, limit: 50, offset: 0 },
    isLoading: false,
    error: null,
  });
}

function setRuns(items: readonly DatasetPipelineRun[]) {
  mocks.runs.mockReturnValue({
    data: { items, total: items.length, limit: 25, offset: 0 },
    isLoading: false,
    error: null,
  });
}

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  setDefinitions([]);
  setRuns([]);
  mocks.sync.mockReturnValue(mutation());
  mocks.start.mockReturnValue(mutation());
  mocks.cancel.mockReturnValue(mutation());
  mocks.names.mockReset().mockReturnValue({ data: new Map(), isSuccess: true });
});

describe("DatasetImports", () => {
  it("names who requested a run with a role label and never prints the account id", () => {
    mocks.names.mockReturnValue({
      data: new Map([["dev-admin", { name: "Ada Lovelace", role: "admin" }]]),
      isSuccess: true,
    });
    setDefinitions([definition()]);
    setRuns([run(), run({ runId: RETRY_RUN_ID, requestedBy: "7b1c2f6e-0000-4000-8000-000000000001" })]);

    render(<DatasetImports />);

    expect(mocks.names).toHaveBeenCalledWith([
      "dev-admin",
      "7b1c2f6e-0000-4000-8000-000000000001",
    ]);
    expect(screen.getByText("Ada Lovelace")).toBeInTheDocument();
    expect(screen.getByText("admin")).toBeInTheDocument();
    expect(screen.getByText("Unnamed")).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent("dev-admin");
    expect(document.body).not.toHaveTextContent("7b1c2f6e");
  });

  it("loads definitions without synchronizing and keeps blockers visible", async () => {
    const sync = mutation();
    const start = mutation();
    mocks.sync.mockReturnValue(sync);
    mocks.start.mockReturnValue(start);
    setDefinitions([
      definition(),
      definition({
        definitionId: BLOCKED_DEFINITION_ID,
        catalogDatasetId: "blocked",
        readiness: "blocked",
        blockedReasons: ["catalog_readiness:blocked"],
      }),
    ]);

    render(<DatasetImports />);

    expect(sync.mutate).not.toHaveBeenCalled();
    expect(screen.getByText("catalog_readiness:blocked")).toBeInTheDocument();
    const imports = screen.getAllByRole("button", { name: "Import dataset" });
    expect(imports[1]).toBeDisabled();
    await userEvent.click(imports[0]);
    expect(start.mutate).toHaveBeenCalledWith(DEFINITION_ID);
  });

  it("runs catalog sync only after an explicit click", async () => {
    const sync = mutation({
      data: {
        active: 76,
        blocked: 8,
        catalogDigest: `sha256:${"b".repeat(64)}`,
      },
    });
    mocks.sync.mockReturnValue(sync);

    render(<DatasetImports />);

    expect(sync.mutate).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Sync catalog" }));
    expect(sync.mutate).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/76 active · 8 blocked/)).toBeInTheDocument();
    expect(screen.getByText(/catalog digest sha256:b/)).toBeInTheDocument();
    expect(screen.queryByText(/converter/i)).not.toBeInTheDocument();
  });

  it("renders zero metrics, replay evidence, failures, and publication links", () => {
    setDefinitions([definition()]);
    setRuns([
      run({
        status: "succeeded",
        stage: "complete",
        taskTotal: 0,
        failureTotal: 0,
        logicalBytes: 0,
        uniqueBytes: 0,
        dedupRatio: 0,
        walkSeconds: 0,
        uploadSeconds: 0,
        replayVerified: true,
        publicationDatasetId: PUBLICATION_ID,
        manifestDigest: `sha256:${"8".repeat(64)}`,
      }),
      run({
        runId: RETRY_RUN_ID,
        definitionId: MISSING_DEFINITION_ID,
        status: "failed",
        stage: "complete",
        errorCode: "curation_incomplete",
        errorDetail: "task ale/big exceeds max_task_bytes (9 bytes > 8)",
      }),
    ]);

    render(<DatasetImports />);

    expect(screen.getByText("0 tasks · 0 failures")).toBeInTheDocument();
    expect(screen.getByText("0 B logical · 0 B unique · 0× dedup")).toBeInTheDocument();
    expect(screen.getByText("0ms walk · 0ms upload")).toBeInTheDocument();
    expect(screen.getByText("replay verified")).toBeInTheDocument();
    expect(screen.getByText("curation_incomplete")).toBeInTheDocument();
    expect(
      screen.getByText("task ale/big exceeds max_task_bytes (9 bytes > 8)"),
    ).toBeInTheDocument();
    expect(screen.getByText(MISSING_DEFINITION_ID)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open benchmark" })).toHaveAttribute(
      "href",
      `/benchmarks/${PUBLICATION_ID}`,
    );
  });

  it("cancels active runs and exposes retry only after dispatch failure", async () => {
    const cancel = mutation();
    mocks.cancel.mockReturnValue(cancel);
    setRuns([
      run(),
      run({
        runId: RETRY_RUN_ID,
        status: "cancel_requested",
        errorCode: "cancellation_dispatch_failed",
      }),
      run({
        runId: REQUESTED_RUN_ID,
        status: "cancel_requested",
        errorCode: null,
      }),
      run({ runId: crypto.randomUUID(), status: "cancelled", stage: "complete" }),
    ]);

    render(<DatasetImports />);

    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.click(screen.getByRole("button", { name: "Retry cancel" }));
    expect(cancel.mutate).toHaveBeenNthCalledWith(1, RUN_ID);
    expect(cancel.mutate).toHaveBeenNthCalledWith(2, RETRY_RUN_ID);
    expect(screen.getByRole("button", { name: "Cancel requested" })).toBeDisabled();
    expect(screen.getAllByRole("button", { name: /Cancel/ })).toHaveLength(2);
  });

  it("keeps rows visible with pending and structured mutation feedback", () => {
    setDefinitions([definition()]);
    mocks.start.mockReturnValue(
      mutation({
        isPending: true,
        variables: DEFINITION_ID,
        data: run({ status: "queued", stage: "queued" }),
        error: new DatasetPipelineRequestError(
          "dataset pipeline is blocked",
          409,
          "pipeline_blocked",
          ["catalog_readiness:blocked"],
        ),
      }),
    );

    render(<DatasetImports />);

    expect(screen.getByText("agencybench")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Importing…" })).toBeDisabled();
    expect(screen.getByText(`Run queued: ${RUN_ID}`)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "catalog_readiness:blocked",
    );
  });
});

/** A list read as its hook returns it: *items* with the failure a reread left, or still waiting when there are none. */
const answer = (items: readonly unknown[] | undefined, limit: number, error: Error | null = null) => ({
  data: items && { items, total: items.length, limit, offset: 0 },
  isLoading: items === undefined && !error,
  error,
});

/** How each row of the mark table is arranged: the reads answer as the row names. */
const MARK_STATES: Record<string, () => void> = {
  "definitions pending": () => mocks.definitions.mockReturnValue(answer(undefined, 50)),
  "runs pending": () => mocks.runs.mockReturnValue(answer(undefined, 25)),
  "definitions cached with a retained failure": () => mocks.definitions.mockReturnValue(answer([definition()], 50, new Error("definitions unavailable"))),
  "runs cached with a retained failure": () => mocks.runs.mockReturnValue(answer([run()], 25, new Error("runs unavailable"))),
  "no definitions or runs": () => undefined,
  "definitions and runs read": () => {
    setDefinitions([definition()]);
    setRuns([run()]);
  },
};

it("has an arrangement for every dataset-imports row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("dataset-imports").map((row) => row.state).sort());
});

it.each(markCases("dataset-imports"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/settings?section=dataset-imports");
  MARK_STATES[state]!();
  render(<DatasetImports />);
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
