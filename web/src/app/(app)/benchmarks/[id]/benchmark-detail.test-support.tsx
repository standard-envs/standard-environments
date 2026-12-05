import { QueryClient } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { expect } from "vitest";

import type { CorpusTask, CorpusTaskPage, TaxonomyFacets } from "@/data/dataset-client";
import * as datasetApi from "@/data/dataset-client";
import type { RunGroupPage } from "@/data/run-groups-client";
import type { Run, RunPage } from "@/data/runs-client";

import { BenchmarkDetail } from "./benchmark-detail";

import { installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";

export const APEX_AGENTS_ID = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";
export const AGENCY_BENCH_ID = "7c2a5b3d-5b2f-5b0f-9a3c-3a1a1c7eab22";

export const APEX_SECTORS: TaxonomyFacets = {
  items: [
    { value: "Investment Banking", taskCount: 37 },
    { value: "Management Consulting", taskCount: 29 },
  ],
  total: 480,
  derived: false,
  truncated: false,
};

export const AGENCY_SECTORS: TaxonomyFacets = {
  items: [{ value: "Legal", taskCount: 14 }],
  total: 14,
  derived: true,
  truncated: false,
};

export const CATEGORIES: TaxonomyFacets = {
  items: [{ value: "Research", taskCount: 12 }],
  total: 480,
  derived: false,
  truncated: false,
};

/** Renders the detail page for a dataset, domain and view, returning its query client. */
export function renderDetail(
  datasetId = datasetApi.DERIVED_CORPUS_ID,
  initialDomain = "",
  initialView: "tasks" | "leaderboard" | "runs" = "tasks",
) {
  installFakeEventSource();
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  /** Provides this render's query client and a fake live stream to the tree under test. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <LiveQueryProvider client={client}>{children}</LiveQueryProvider>
  );
  return {
    client,
    ...render(
      <BenchmarkDetail
        datasetId={datasetId}
        initialDomain={initialDomain}
        initialView={initialView}
      />,
      { wrapper: Wrapper },
    ),
  };
}

/** The corpus pager's Next or Previous button. */
export function corpusPageButton(name: "Next page" | "Previous page") {
  return within(
    screen.getByRole("navigation", { name: "Corpus pages" }),
  ).getByRole("button", { name });
}

/** A selection control found by its button text, checked to be a visible, named button;
 * the controls have no named container, so text narrows before semantics. */
export function selectionButton(name: string) {
  const button = screen.getByText(name, { selector: "button" });
  expect(button).toHaveRole("button");
  expect(button).toHaveAccessibleName(name);
  expect(button).toBeVisible();
  return button;
}

/** Scope runs by dataset identity; task org can differ from publication org. */
export function task(index: number, org = "apex-agents"): CorpusTask {
  return {
    id: `0000000${index}-ccea-4887-b7f7-d8e53cd0d2f3`,
    org,
    name: `apex-${index}`,
    title: `Task ${index}`,
    domain: "finance",
    category: null,
    difficulty: "hard",
    state: "accepted",
    version: 1,
    digest: `sha256:${String(index).repeat(64).slice(0, 64)}`,
    tags: ["ledger"],
    appSlugs: ["sheets"],
    createdAt: "2026-08-21T12:00:00Z",
    provenance: "benchmark_reference",
    memberCounts: { runCount: 0, gradedTrialCount: 0 },
    runReadiness: { runnable: true, admission: "accepted", reason: null },
  };
}

/** A one-task corpus page at *offset* holding task *index*. */
export function corpusPage(offset: number, index: number, total = 480): CorpusTaskPage {
  return { items: [task(index)], total, limit: 50, offset };
}

/** A page of `count` sequential tasks starting at `offset + 1` (ticket 172:
 * proves the header checkbox never reaches past the rendered page). */
export function manyTasksPage(
  offset: number,
  count: number,
  total: number,
  limit = 50,
): CorpusTaskPage {
  const items = Array.from({ length: count }, (_unused, i) => task(offset + i + 1));
  return { items, total, limit, offset };
}

export const EMPTY_RUN_PAGE: RunPage = { items: [], total: 0, limit: 50, offset: 0 };
export const EMPTY_GROUP_PAGE: RunGroupPage = {
  items: [],
  total: 0,
  limit: 50,
  offset: 0,
};

/** A graded run of apex-1 as the runs API returns it, with *overrides* applied. */
export function run(overrides: Partial<Run> = {}): Run {
  return {
    jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    taskId: "00000001-ccea-4887-b7f7-d8e53cd0d2f3",
    taskName: "apex-1",
    taskVersion: null,
    org: "apex-agents",
    dataset: "apex-agents/apex-agents",
    agent: "codex",
    model: "gpt-5.4",
    status: "succeeded",
    cancelRequestedAt: null,
    reward: 1,
    costUsd: 0.36,
    lastError: null,
    failureStage: null,
    failureReason: null,
    failureRetryable: null,
    retryOfJobId: null,
    retryOfTrialId: null,
    replacedByJobId: null,
    replacedByJobStatus: null,
    submittedAt: "2026-08-27T02:15:00Z",
    startedAt: "2026-08-27T02:15:04Z",
    finishedAt: "2026-08-27T02:17:41Z",
    submittedBy: "dev-contributor",
    trialIds: ["9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f"],
    ...overrides,
  };
}

/** A published dataset's detail row as the dataset route returns it. */
export function datasetDetail(
  id: string,
  org: string,
  name: string,
): datasetApi.DatasetDetail {
  return {
    id,
    org,
    name,
    version: "1.0.0",
    taskCount: 14,
    scoredRunCount: 0,
    licenseExpression: "UNKNOWN",
    sourceRevision: "a45098c",
    description: `${name} benchmark.`,
    sourcePublishedAt: "2026-06-18T21:09:53Z",
    derived: false,
    provenance: {
      sourceUpstream: `urn:ge:harbor-dataset:${name}`,
      sourceRevisionKind: "sha256",
      sourceRevisionValue: "a45098c",
      sourceDigest: null,
      converterName: "ge-harbor-dataset-curate",
      converterVersion: "1.0.0",
      harborVersion: "0.21.0",
      licenseExpression: "UNKNOWN",
      licenseSource: null,
      notices: [],
      createdAt: "2026-08-26T18:54:31.968066Z",
    },
  };
}
