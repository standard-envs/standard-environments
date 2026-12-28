import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import type { ReactNode } from "react";
import { vi } from "vitest";

import * as apiKeysApi from "@/data/api-keys-client";
import * as authoringApi from "@/data/authoring-client";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { TEST_TAXONOMY } from "@/data/custom-benchmarks.test-support";
import * as datasetApi from "@/data/dataset-client";
import { type CorpusTask, type CorpusTaskPage, DatasetRequestError } from "@/data/dataset-client";
import * as organizationsApi from "@/data/organizations-client";
import * as orgsApi from "@/data/orgs-client";
import * as personNamesApi from "@/data/person-names-client";
import * as refinementApi from "@/data/refinement-client";
import * as statusApi from "@/data/refinement-status-client";
import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";

import type { TasksSection } from "./tasks-sections";
import { TasksSurface } from "./tasks-surface";

/** Renders the Evaluations surface under a fresh query client, defaulting to My benchmarks. */
export function renderPage(options?: { readonly section?: TasksSection; readonly tab?: string }) {
  if (options?.section !== undefined || options?.tab !== undefined) {
    const params = new URLSearchParams(window.location.search);
    if (options.section && options.section !== "benchmarks") params.set("section", options.section);
    else if (options.section === "benchmarks") params.delete("section");
    if (options.tab) params.set("tab", options.tab);
    else if (options.tab === "") params.delete("tab");
    const query = params.toString();
    window.history.replaceState(null, "", query ? `/tasks?${query}` : "/tasks");
  }
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
  /** Provide a fresh TanStack Query client for the rendered surface. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return {
    client,
    ...render(<TasksSurface section={options?.section} tab={options?.tab} />, { wrapper: Wrapper }),
  };
}

/** One of the caller's task versions as the task listing returns it. */
export function ownTask(overrides: Partial<CorpusTask> = {}): CorpusTask {
  return {
    id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
    org: "acme",
    contributorId: "dev-contributor",
    name: "page-zero",
    title: "Page zero",
    domain: "finance",
    category: null,
    difficulty: null,
    state: "accepted",
    visibility: "private",
    version: 1,
    digest: `sha256:${"a".repeat(64)}`,
    tags: [],
    appSlugs: [],
    createdAt: "2026-08-21T12:00:00Z",
    provenance: "contributed",
    ...overrides,
  };
}

export const EMPTY_PAGE: CorpusTaskPage = { items: [], total: 0, limit: 50, offset: 0 };

/** Answers the own-tasks listing with `mine` and the forks listing with `forks`. */
export function mockTaskLists(
  mine: (offset: number) => CorpusTaskPage | Promise<CorpusTaskPage>,
  forks: CorpusTaskPage | (() => Promise<CorpusTaskPage>) = EMPTY_PAGE,
) {
  return vi
    .spyOn(datasetApi, "fetchOwnTaskPage")
    .mockImplementation(async (query) => {
      if (!query.forked) return mine(query.offset);
      return typeof forks === "function" ? forks() : forks;
    });
}

/** What every Evaluations render reads besides its task lists, answered as empty. */
export function mockPageDefaults() {
  window.history.replaceState(null, "", "/tasks");
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(new Map());
  vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchSharedCustomBenchmarks").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
  vi.spyOn(organizationsApi, "fetchBillingOrganizations").mockResolvedValue({ organizations: [], invitations: [] });
  vi.spyOn(orgsApi, "fetchOrgs").mockResolvedValue({ orgs: [], githubOrganizations: [] });
  vi.spyOn(apiKeysApi, "fetchApiKeys").mockResolvedValue([]);
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([]);
  vi.spyOn(statusApi, "fetchRefinementStatus").mockResolvedValue({ configured: true });
  // A copy with no refinement service: Evals has nothing to show.
  vi.spyOn(refinementApi, "fetchEvals").mockRejectedValue(new DatasetRequestError("Not Found", 404));
}
