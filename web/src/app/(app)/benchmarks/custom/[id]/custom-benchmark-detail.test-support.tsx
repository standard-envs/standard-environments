import { QueryClient } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { vi } from "vitest";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import type { CustomBenchmarkMember } from "@/data/custom-benchmarks-client";
import { customBenchmark } from "@/data/custom-benchmarks.test-support";
import type { CorpusTask } from "@/data/dataset-client";
import * as personNamesApi from "@/data/person-names-client";
import * as runGroupsApi from "@/data/run-groups-client";
import type { RunGroup, RunGroupPage } from "@/data/run-groups-client";


import { installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";

import { CustomBenchmarkDetail } from "./custom-benchmark-detail";

export const BENCHMARK_ID = "5d0c1e2f-0000-4000-8000-00000000c0de";

/** A member row for fork `index`, shaped as the members endpoint returns it. */
export function member(index: number): CustomBenchmarkMember {
  const task: CorpusTask = {
    id: `00000000-0000-4000-8000-${index.toString().padStart(12, "0")}`,
    org: "dev-contributor",
    name: `task-${index}-fork`,
    title: `Task ${index}`,
    domain: "finance",
    category: null,
    difficulty: null,
    state: "accepted",
    visibility: "private",
    version: 1,
    digest: `sha256:${"a".repeat(64)}`,
    tags: [],
    appSlugs: [],
    createdAt: "2026-09-30T12:00:00Z",
    provenance: "benchmark_reference",
    primaryDomainKey: null,
    primaryCapabilityKey: null,
  };
  return { ordinal: index - 1, runCount: 0, gradedTrialCount: 0, task };
}

/** Renders the detail with a URL and an optional differing server view. */
export function renderDetail(view: "tasks" | "runs" | "analyze" | "scores" | "prompts" | "qa" | "leaderboard" = "tasks", initialView = view) {
  const url = new URL(window.location.href);
  if (view === "tasks" && url.searchParams.get("view") !== "tasks") url.searchParams.delete("view");
  else url.searchParams.set("view", view);
  window.history.replaceState(null, "", url);
  installFakeEventSource();
  // Task orgs that are people are named by one names read; no account unless the test says so.
  if (!vi.isMockFunction(personNamesApi.fetchPersonNames)) {
    vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(new Map());
  }
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  /** Provides this test's query client and a fake live stream to the tree under test. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <LiveQueryProvider client={client}>{children}</LiveQueryProvider>
  );
  return {
    client,
    ...render(<CustomBenchmarkDetail benchmarkId={BENCHMARK_ID} initialView={initialView} />, {
      wrapper: Wrapper,
    }),
  };
}

/** The Tasks view over a client that keeps its reads once the page closes, for a test that opens the page again. */
export function reopenableDetail() {
  installFakeEventSource();
  if (!vi.isMockFunction(personNamesApi.fetchPersonNames)) {
    vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(new Map());
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = (
    <LiveQueryProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCHMARK_ID} initialView="tasks" />
    </LiveQueryProvider>
  );
  return { client, ui };
}

/** Answers the benchmark and its members reads with these rows. */
export function serve(members: readonly CustomBenchmarkMember[], archived = false) {
  if (!vi.isMockFunction(customBenchmarksApi.fetchBehindForksSummary)) {
    vi.spyOn(customBenchmarksApi, "fetchBehindForksSummary").mockResolvedValue(members.some((member) => member.task.forkOrigin?.canUpdate === true));
  }
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(
    customBenchmark({
      taskCount: members.length,
      archivedAt: archived ? "2026-09-30T13:00:00Z" : null,
    }),
  );
  if (!vi.isMockFunction(runGroupsApi.fetchRunGroups)) {
    vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue(groupPage([]));
  }
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockResolvedValue({
    items: members,
    total: members.length,
    limit: 500,
    offset: 0,
  });
}

/** A run group over this benchmark with `active` tasks still queued, as the API returns it. */
export function runGroupWith(active: number, groupId = "11111111-0000-4000-8000-0000000000aa"): RunGroup {
  return {
    groupId,
    progress: { queuedCount: active, runningCount: 0 },
  } as unknown as RunGroup;
}

/** One page of run groups. */
export function groupPage(items: readonly RunGroup[]): RunGroupPage {
  return { items, total: items.length, limit: 50, offset: 0 };
}

/** The fork names in the member table, top to bottom. */
export function rowNames(): string[] {
  const table = screen.getByRole("table", { name: "Benchmark tasks" });
  return within(table)
    .queryAllByRole("link")
    .flatMap((link) => link.textContent?.match(/task-\d+-fork/)?.[0] ?? []);
}
