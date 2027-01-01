import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as authoringApi from "@/data/authoring-client";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { customBenchmark } from "@/data/custom-benchmarks.test-support";
import * as datasetApi from "@/data/dataset-client";
import * as organizationsApi from "@/data/organizations-client";
import * as refinementApi from "@/data/refinement-client";
import * as statusApi from "@/data/refinement-status-client";
import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { loads, loadsSent, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

import { EMPTY_PAGE, mockPageDefaults, mockTaskLists, ownTask, renderPage } from "./page.test-support";
import { CORE_TASKS_SECTIONS } from "./tasks-sections";
import { TasksSurface } from "./tasks-surface";

const routerPush = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

beforeEach(mockPageDefaults);

afterEach(() => {
  vi.restoreAllMocks();
  routerPush.mockReset();
});

describe("TasksSurface sidebar and category views", () => {
  it("defaults to My benchmarks with sidebar links, counts, and aria-current", async () => {
    vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Suite A" }),
      customBenchmark({ benchmarkId: "b-2", name: "Suite B" }),
    ]);
    mockTaskLists(() => ({
      ...EMPTY_PAGE,
      total: 12,
      items: [ownTask({ title: "Authored task" })],
    }));

    renderPage();

    expect(screen.getByRole("heading", { name: "Hub", level: 1 })).toHaveClass("sr-only");
    expect(document.querySelector(".workspace-header")).toBeNull();
    const nav = screen.getByRole("navigation", { name: "Hub sections" });
    const links = within(nav).getAllByRole("link");
    expect(links.slice(0, CORE_TASKS_SECTIONS.length).map((link) => link.getAttribute("href"))).toEqual([
      "/tasks",
      "/tasks?section=tasks",
      "/tasks?section=evals",
      "/tasks?section=eval-library",
      "/tasks?section=edd",
      "/tasks?section=workflows",
      "/tasks?section=refinements",
    ]);
    const [benchmarksLink, tasksLink, evalsLink, evalLibraryLink, eddLink, workflowsLink, refinementsLink] = links;
    expect(benchmarksLink).toHaveAttribute("aria-current", "page");
    expect(tasksLink).not.toHaveAttribute("aria-current");
    expect(evalsLink).toHaveTextContent(/^Evals$/);
    expect(evalLibraryLink).toHaveTextContent(/^Eval library$/);
    expect(evalLibraryLink).toHaveAttribute("data-docs-follow-target", "tasks-eval-library");
    expect(eddLink).toHaveTextContent(/^EDD$/);
    expect(eddLink).toHaveAttribute("data-docs-follow-target", "tasks-edd");
    expect(workflowsLink).toHaveTextContent(/^Workflows$/);
    expect(refinementsLink).toHaveTextContent(/^Refinements$/);
    expect(await within(benchmarksLink!).findByText("2")).toBeVisible();
    expect(await within(tasksLink!).findByText("12")).toBeVisible();
    expect(screen.queryByRole("tablist", { name: "Benchmark views" })).not.toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Evaluations" })).not.toBeInTheDocument();
  });

  it("isolates organization benchmark and task queries to their owning categories", async () => {
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockResolvedValue({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });
    const orgBenchmarks = vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([
      customBenchmark({ benchmarkId: "org-b", name: "Org suite", ownerId: "teammate", canShare: false }),
    ]);
    const orgTasks = vi.spyOn(datasetApi, "fetchOrganizationTaskPage").mockResolvedValue({
      items: [ownTask({ id: "org-t", title: "Org task", contributorId: "teammate" })],
      total: 1,
      limit: 50,
      offset: 0,
    });
    mockTaskLists(() => EMPTY_PAGE);

    const benchView = renderPage({ section: "benchmarks" });
    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(within(tablist).getByRole("tab", { name: /My organization 1/ })).toBeVisible();
    expect(orgBenchmarks).toHaveBeenCalledTimes(1);
    expect(orgTasks).not.toHaveBeenCalled();
    benchView.unmount();

    orgBenchmarks.mockClear();
    orgTasks.mockClear();

    renderPage({ section: "tasks" });
    const nav = screen.getByRole("navigation", { name: "Hub sections" });
    expect(within(nav).getByRole("link", { name: /Tasks/ })).toHaveAttribute("aria-current", "page");
    const tasksTabs = await screen.findByRole("tablist", { name: "Tasks views" });
    const orgTab = await within(tasksTabs).findByRole("tab", { name: /My organization 1/ });
    await userEvent.setup().click(orgTab);
    expect(await screen.findByRole("table", { name: "Organization tasks" })).toBeVisible();
    expect(orgTasks).toHaveBeenCalledTimes(1);
    expect(orgBenchmarks).not.toHaveBeenCalled();
  });

  it("switches My benchmarks sub-tabs in place while preserving docs query params", async () => {
    /** Each benchmark keeps its own card without a second frame around the list. */
    function expectBenchmarkTile(region: string) {
      const list = within(screen.getByRole("region", { name: region })).getByRole("list");
      expect(within(list).getByRole("listitem")).toHaveClass("surface-card");
      expect(list.closest(".surface-card")).toBeNull();
    }

    window.history.replaceState(null, "", "/tasks?docs=tasks&docsBlock=");
    vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Owned suite" }),
    ]);
    vi.mocked(customBenchmarksApi.fetchSharedCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-shared", name: "Shared suite", ownerId: "other", canShare: false }),
    ]);
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockResolvedValue({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });
    vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([
      customBenchmark({ benchmarkId: "b-org", name: "Org suite", ownerId: "teammate", canShare: false }),
    ]);
    mockTaskLists(() => EMPTY_PAGE);
    const user = userEvent.setup();

    renderPage();

    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(within(tablist).getByRole("tab", { name: /My benchmarks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Owned suite/ })).toBeVisible();
    expectBenchmarkTile("My benchmarks");

    await user.click(within(tablist).getByRole("tab", { name: /Shared with me 1/ }));
    expect(within(tablist).getByRole("tab", { name: /Shared with me 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Shared suite/ })).toBeVisible();
    expectBenchmarkTile("Shared with me");
    expect(screen.queryByRole("button", { name: "Create custom benchmark" })).toBeNull();
    expect(screen.queryByText("0 tasks")).toBeNull();
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&tab=shared");

    await user.click(within(tablist).getByRole("tab", { name: /My organization 1/ }));
    expect(within(tablist).getByRole("tab", { name: /My organization 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Org suite/ })).toBeVisible();
    expectBenchmarkTile("My organization");
    expect(screen.queryByRole("button", { name: "Create custom benchmark" })).toBeNull();
    expect(screen.queryByText("0 tasks")).toBeNull();
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&tab=organization");

    await user.click(within(tablist).getByRole("tab", { name: /My benchmarks 1/ }));
    expect(window.location.search).toBe("?docs=tasks&docsBlock=");
    expect(screen.getByRole("link", { name: /Owned suite/ })).toBeVisible();
  });

  it("keeps My benchmarks active when organization lookup resolves after leaving ?tab=shared", async () => {
    window.history.replaceState(null, "", "/tasks?tab=shared");
    vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Owned suite" }),
    ]);
    vi.mocked(customBenchmarksApi.fetchSharedCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-shared", name: "Shared suite", ownerId: "other", canShare: false }),
    ]);
    let resolveOrgs!: (value: organizationsApi.BillingOrganizations) => void;
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockImplementation(
      () => new Promise((resolve) => { resolveOrgs = resolve; }),
    );
    vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([
      customBenchmark({ benchmarkId: "b-org", name: "Org suite", ownerId: "teammate", canShare: false }),
    ]);
    mockTaskLists(() => EMPTY_PAGE);
    const user = userEvent.setup();

    renderPage({ tab: "shared" });

    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(within(tablist).getByRole("tab", { name: /Shared with me 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Shared suite/ })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Create custom benchmark" })).toBeNull();
    expect(screen.queryByText("0 tasks")).toBeNull();

    await user.click(within(tablist).getByRole("tab", { name: /My benchmarks 1/ }));
    expect(window.location.search).toBe("");
    expect(within(tablist).getByRole("tab", { name: /My benchmarks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Owned suite/ })).toBeVisible();

    resolveOrgs({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });

    await screen.findByRole("tab", { name: /My organization 1/ });
    const updatedTablist = screen.getByRole("tablist", { name: "Benchmark views" });
    expect(within(updatedTablist).getByRole("tab", { name: /My benchmarks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Owned suite/ })).toBeVisible();
    expect(screen.queryByRole("link", { name: /Shared suite/ })).not.toBeInTheDocument();
    expect(window.location.search).toBe("");
  });

  it("initializes the active benchmark tab from the current URL even when initialTab is retained", async () => {
    window.history.replaceState(null, "", "/tasks");
    vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Owned suite" }),
    ]);
    vi.mocked(customBenchmarksApi.fetchSharedCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-shared", name: "Shared suite", ownerId: "other", canShare: false }),
    ]);
    mockTaskLists(() => EMPTY_PAGE);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <TasksSurface tab="shared" />
      </QueryClientProvider>,
    );

    const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });
    expect(within(tablist).getByRole("tab", { name: /My benchmarks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("link", { name: /Owned suite/ })).toBeVisible();
    expect(screen.queryByRole("link", { name: /Shared suite/ })).not.toBeInTheDocument();
  });

  it("keeps owned benchmark card interactions mounted when organization lookup resolves", async () => {
    vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Owned suite", canShare: true }),
    ]);
    let resolveOrgs!: (value: organizationsApi.BillingOrganizations) => void;
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockImplementation(
      () => new Promise((resolve) => { resolveOrgs = resolve; }),
    );
    vi.spyOn(customBenchmarksApi, "fetchOrganizationBenchmarks").mockResolvedValue([
      customBenchmark({ benchmarkId: "b-org", name: "Org suite", ownerId: "teammate", canShare: false }),
    ]);
    mockTaskLists(() => EMPTY_PAGE);
    const user = userEvent.setup();

    renderPage();

    const actionsButton = await screen.findByRole("button", { name: "Actions for Owned suite" });
    await user.click(actionsButton);
    expect(screen.getByRole("menu")).toBeVisible();

    resolveOrgs({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });

    await screen.findByRole("tab", { name: /My organization 1/ });
    expect(screen.getByRole("menu")).toBeVisible();
  });

  it("consolidates Tasks, Drafts, Forks, and conditional My organization into sub-tabs with URL sync", async () => {
    window.history.replaceState(null, "", "/tasks?docs=tasks&docsBlock=");
    vi.spyOn(authoringApi, "fetchDraftList").mockResolvedValue([
      { draftId: "d-1", org: "dev-contributor", name: "draft-one", state: "draft", updatedAt: "2026-10-12T12:00:00Z" },
    ]);
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockResolvedValue({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });
    vi.spyOn(datasetApi, "fetchOrganizationTaskPage").mockResolvedValue({
      items: [ownTask({ id: "org-t", title: "Org task", contributorId: "teammate" })],
      total: 1,
      limit: 50,
      offset: 0,
    });
    mockTaskLists(
      () => ({ items: [ownTask({ id: "t-1", title: "Owned task" })], total: 1, limit: 50, offset: 0 }),
      { items: [ownTask({ id: "f-1", title: "Forked task", provenance: "benchmark_reference" })], total: 1, limit: 50, offset: 0 },
    );
    const user = userEvent.setup();

    renderPage({ section: "tasks" });

    const tablist = await screen.findByRole("tablist", { name: "Tasks views" });
    expect(within(tablist).getByRole("tab", { name: /Tasks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("Owned task")).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Collapse / })).not.toBeInTheDocument();

    await user.click(within(tablist).getByRole("tab", { name: /Drafts 1/ }));
    expect(within(tablist).getByRole("tab", { name: /Drafts 1/ })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByRole("link", { name: /draft-one/ })).toBeVisible();
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&section=tasks&tab=drafts");

    await user.click(within(tablist).getByRole("tab", { name: /Forks 1/ }));
    expect(within(tablist).getByRole("tab", { name: /Forks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("Forked task")).toBeVisible();
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&section=tasks&tab=forks");

    const orgTab = await within(tablist).findByRole("tab", { name: /My organization 1/ });
    await user.click(orgTab);
    expect(orgTab).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("Org task")).toBeVisible();
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&section=tasks&tab=organization");

    await user.click(within(tablist).getByRole("tab", { name: /Tasks 1/ }));
    expect(window.location.search).toBe("?docs=tasks&docsBlock=&section=tasks");
    expect(await screen.findByText("Owned task")).toBeVisible();
  });

  it("renders clean empty states and Retry alerts on Drafts and Forks tabs", async () => {
    mockTaskLists(() => EMPTY_PAGE, EMPTY_PAGE);
    const user = userEvent.setup();

    const emptyView = renderPage({ section: "tasks" });
    const tablist = await screen.findByRole("tablist", { name: "Tasks views" });
    expect(within(tablist).queryByRole("tab", { name: /My organization/ })).not.toBeInTheDocument();

    await user.click(within(tablist).getByRole("tab", { name: /Drafts 0/ }));
    const emptyDrafts = await screen.findByText("No drafts yet.");
    expect(emptyDrafts).toBeVisible();
    expect(emptyDrafts.closest(".surface-card, .font-mono")).toBeNull();

    await user.click(within(tablist).getByRole("tab", { name: /Forks 0/ }));
    const emptyForks = await screen.findByText(/No forks yet\./);
    expect(emptyForks).toBeVisible();
    expect(emptyForks.closest(".surface-card, .font-mono")).toBeNull();
    expect(screen.getByRole("link", { name: "benchmark" })).toHaveAttribute("href", "/benchmarks");
    emptyView.unmount();

    vi.spyOn(authoringApi, "fetchDraftList").mockRejectedValueOnce(new Error("drafts down")).mockResolvedValue([]);
    renderPage({ section: "tasks", tab: "drafts" });
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not load your drafts.");
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("No drafts yet.")).toBeVisible();
  });

  it("keeps open task actions and Tasks tab active when organization lookup resolves", async () => {
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockImplementation(
      () => new Promise((resolve) => {
        resolveOrgs = resolve;
      }),
    );
    let resolveOrgs!: (value: organizationsApi.BillingOrganizations) => void;
    vi.spyOn(datasetApi, "fetchOrganizationTaskPage").mockResolvedValue({
      items: [ownTask({ id: "org-t", title: "Org task", contributorId: "teammate" })],
      total: 1,
      limit: 50,
      offset: 0,
    });
    mockTaskLists(() => ({ items: [ownTask({ id: "t-1", title: "Owned task" })], total: 1, limit: 50, offset: 0 }));
    const user = userEvent.setup();

    renderPage({ section: "tasks", tab: "forks" });
    await user.click(await screen.findByRole("tab", { name: /Tasks 1/ }));
    expect(window.location.search).toBe("?section=tasks");

    const actions = await screen.findByRole("button", { name: /^Actions for .*page-zero/ });
    await user.click(actions);
    expect(screen.getByRole("menu")).toBeVisible();

    resolveOrgs({
      organizations: [{ organizationId: "acme", name: "Acme", kind: "shared", role: "member" }],
      invitations: [],
    });

    await screen.findByRole("tab", { name: /My organization 1/ });
    expect(screen.getByRole("tab", { name: /Tasks 1/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("menu")).toBeVisible();
    expect(window.location.search).toBe("?section=tasks");
  });

  it("keeps creation controls and task totals out of the Tasks section", /** Check Tasks after the table loads. */ async () => {
    mockTaskLists(/** Give the Tasks section a nonzero total. */ () => ({ ...EMPTY_PAGE, items: [ownTask()], total: 1 }));

    renderPage({ section: "tasks" });

    await screen.findByRole("table", { name: "Evaluations" });
    expect(screen.queryByRole("button", { name: "New task" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create custom benchmark" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Build with agent" })).not.toBeInTheDocument();
    expect(screen.queryByText(/^1 tasks/)).not.toBeInTheDocument();
    expect(document.querySelector(".workspace-header")).toBeNull();
  });

  it("preserves SelectionRun across section switches", async () => {
    const task = ownTask({ id: "t-1", title: "Selected task" });
    mockTaskLists(() => ({ items: [task], total: 1, limit: 50, offset: 0 }));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
    });
    const user = userEvent.setup();

    const view = render(
      <QueryClientProvider client={client}>
        <TasksSurface section="tasks" />
      </QueryClientProvider>,
    );

    await user.click(await screen.findByRole("checkbox", { name: "Select Selected task" }));
    expect(screen.getByRole("region", { name: "Run selection" })).toHaveTextContent("1 task version");

    view.rerender(
      <QueryClientProvider client={client}>
        <TasksSurface section="benchmarks" />
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(screen.getByRole("region", { name: "Run selection" })).toHaveTextContent("1 task version"),
    );
    expect(screen.getByRole("region", { name: "My benchmarks" })).toBeVisible();
  });

  it("surfaces shared and organization benchmark read errors inline with Retry", async () => {
    vi.mocked(customBenchmarksApi.fetchSharedCustomBenchmarks).mockRejectedValueOnce(new Error("down"));
    vi.mocked(organizationsApi.fetchBillingOrganizations).mockRejectedValueOnce(new Error("down"));
    mockTaskLists(() => EMPTY_PAGE);

    renderPage();

    const alerts = await screen.findAllByRole("alert");
    expect(alerts.map((node) => node.textContent)).toEqual(
      expect.arrayContaining([
        expect.stringContaining("Could not load shared benchmarks."),
        expect.stringContaining("Could not load your organization's work."),
      ]),
    );
  });

  it("shows task totals without creation controls for a read-only account", /** Check the lab identity on My benchmarks. */ async () => {
    identityStore.setIdentity(identityStore.PRESETS.lab);
    mockTaskLists(() => EMPTY_PAGE);

    renderPage();

    expect(await screen.findByText(/Read-only identity/)).toBeVisible();
    expect(await screen.findByText("0 tasks")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Create custom benchmark" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Build with agent" })).toBeNull();
    expect(screen.queryByRole("button", { name: "New task" })).not.toBeInTheDocument();
  });

  it("explains when Evals is off without fetching its list or exposing creation controls", /** Check the disabled Evals panel and its requests. */ async () => {
    const draftsSpy = vi.spyOn(authoringApi, "fetchDraftList");
    const orgsSpy = vi.spyOn(organizationsApi, "fetchBillingOrganizations");
    const tracesSpy = vi.spyOn(tracesApi, "fetchTraceFolders");
    vi.mocked(statusApi.fetchRefinementStatus).mockResolvedValue({ configured: false });
    mockTaskLists(() => EMPTY_PAGE);
    renderPage({ section: "evals" });

    const nav = screen.getByRole("navigation", { name: "Hub sections" });
    expect(within(nav).getByRole("link", { name: "Evals" })).toHaveAttribute("aria-current", "page");
    const evalsSection = screen.getByRole("region", { name: "Evals" });
    expect(await within(evalsSection).findByText("Refinement is not switched on yet.")).toBeVisible();
    expect(refinementApi.fetchEvals).not.toHaveBeenCalled();
    expect(draftsSpy).not.toHaveBeenCalled();
    expect(orgsSpy).not.toHaveBeenCalled();
    expect(tracesSpy).not.toHaveBeenCalled();

    expect(screen.queryByRole("button", { name: "New task" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Create custom benchmark" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Build with agent" })).toBeNull();
  });

  it("shows the Eval library section with its guide target and explains when refinement is off", async () => {
    vi.mocked(statusApi.fetchRefinementStatus).mockResolvedValue({ configured: false });
    const librarySpy = vi.spyOn(refinementApi, "fetchEvalLibrary").mockResolvedValue({ tasks: [], projects: [], total: 0, next: null });
    mockTaskLists(() => EMPTY_PAGE);

    renderPage({ section: "eval-library" });

    const nav = screen.getByRole("navigation", { name: "Hub sections" });
    const link = within(nav).getByRole("link", { name: "Eval library" });
    expect(link).toHaveAttribute("aria-current", "page");
    expect(link).toHaveAttribute("data-docs-follow-target", "tasks-eval-library");
    expect(link).not.toHaveTextContent(/\d/);
    const section = screen.getByRole("region", { name: "Eval library" });
    expect(section).toHaveAttribute("data-docs-target", "tasks-eval-library");
    expect(await within(section).findByText("Refinement is not switched on yet.")).toBeVisible();
    expect(librarySpy).not.toHaveBeenCalled();
  });

  it("shows the Refinements section with its guide target even when refinement is off", async () => {
    vi.mocked(statusApi.fetchRefinementStatus).mockResolvedValue({ configured: false });
    mockTaskLists(() => EMPTY_PAGE);

    renderPage({ section: "refinements" });

    const nav = screen.getByRole("navigation", { name: "Hub sections" });
    const link = within(nav).getByRole("link", { name: "Refinements" });
    expect(link).toHaveAttribute("aria-current", "page");
    expect(link).toHaveAttribute("data-docs-follow-target", "tasks-refinements");
    const target = document.querySelector<HTMLElement>('[data-docs-target="tasks-refinements"]');
    expect(target).not.toBeNull();
    expect(target).toHaveAttribute("tabindex", "-1");
    expect(await within(target!).findByText("Refinement is not switched on yet.")).toBeVisible();
  });

  it("shows Agent traces under Workflows without the plugin", async () => {
    mockTaskLists(() => EMPTY_PAGE);
    const launch = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue(null);
    const folder = {
      folder_id: "f-1",
      owner_id: identityStore.PRESETS.contributor.userId,
      name: "Workflow traces",
      created_at: "2026-12-04T10:00:00Z",
    };
    vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([folder]);
    vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...folder, groups: [] });

    // Agent traces no longer renders under My benchmarks.
    const benchmarksView = renderPage({ section: "benchmarks" });
    await waitFor(() => expect(screen.queryByRole("region", { name: "Workflows list" })).not.toBeInTheDocument());
    benchmarksView.unmount();

    renderPage({ section: "workflows" });
    const nav = screen.getByRole("navigation", { name: "Hub sections" });
    expect(within(nav).getByRole("link", { name: "Workflows" })).toHaveAttribute("aria-current", "page");
    const workflowsSection = screen.getByRole("region", { name: "Workflows" });
    const tracesSection = await within(workflowsSection).findByRole("region", { name: "Workflows list" });
    expect(await within(tracesSection).findByRole("listitem", { name: "Workflow traces" })).toBeVisible();
    expect(launch.mock.calls.map(([, plugin]) => plugin)).not.toContain("trace-to-skill");

    expect(screen.queryByRole("button", { name: "New task" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Create custom benchmark" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Build with agent" })).toBeNull();
  });

  it("renders a mocked extension link, body, and raw tab value", async () => {
    /** Stateful extension panel verifying isolated hook mounting and tab forwarding. */
    function ProbeBody({ tab }: { tab?: string }) {
      const [label] = useState("hooked");
      return (
        <div data-testid="probe-body">
          probe:{label}:{tab ?? "none"}
        </div>
      );
    }
    vi.resetModules();
    vi.doMock("./tasks-extensions", () => ({
      EXTRA_TASKS_SECTIONS: [{ id: "probe", label: "Probe" }],
    }));
    vi.doMock("./tasks-surface-extensions", () => ({
      EXTRA_TASKS_SECTION_BODY: {
        probe: /** Render the mocked extension panel with its tab. */ (tab?: string) => (
          <ProbeBody tab={tab} />
        ),
      },
    }));
    try {
      const mockedSupport = await import("./page.test-support");
      const mockedBenchmarksApi = await import("@/data/custom-benchmarks-client");
      const mockedSections = await import("./tasks-sections");
      const { TasksSurface: MockedTasksSurface } = await import("./tasks-surface");
      mockedSupport.mockPageDefaults();
      const tasksSpy = mockedSupport.mockTaskLists(() => mockedSupport.EMPTY_PAGE);
      const benchmarksSpy = vi.mocked(mockedBenchmarksApi.fetchCustomBenchmarks);
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
      });

      const view = render(
        <QueryClientProvider client={client}>
          <MockedTasksSurface section={mockedSections.tasksSectionFrom("probe")} tab="sub-x" />
        </QueryClientProvider>,
      );

      const nav = screen.getByRole("navigation", { name: "Hub sections" });
      const probeLink = within(nav).getByRole("link", { name: "Probe" });
      expect(probeLink).toHaveAttribute("href", "/tasks?section=probe");
      expect(probeLink).toHaveAttribute("aria-current", "page");
      expect(screen.getByTestId("probe-body")).toHaveTextContent("probe:hooked:sub-x");
      expect(screen.queryByText("0 tasks")).toBeNull();
      expect(screen.queryByRole("button", { name: "New task" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Create custom benchmark" })).toBeNull();
      expect(screen.queryByRole("link", { name: "Build with agent" })).toBeNull();
      expect(document.querySelector(".workspace-header")).toBeNull();
      await waitFor(() => expect(client.isFetching()).toBe(0));
      expect(within(nav).getByRole("link", { name: "Tasks" })).not.toHaveTextContent(/\d/);
      expect(tasksSpy).not.toHaveBeenCalled();
      expect(benchmarksSpy).not.toHaveBeenCalled();

      view.rerender(
        <QueryClientProvider client={client}>
          <MockedTasksSurface section="evals" />
        </QueryClientProvider>,
      );
      const evalsSection = screen.getByRole("region", { name: "Evals" });
      expect(await within(evalsSection).findByText("Could not load your evals.")).toBeVisible();
      expect(screen.queryByTestId("probe-body")).toBeNull();
      await waitFor(() => expect(client.isFetching()).toBe(0));
      expect(tasksSpy).not.toHaveBeenCalled();
      expect(benchmarksSpy).not.toHaveBeenCalled();
    } finally {
      vi.doUnmock("./tasks-extensions");
      vi.doUnmock("./tasks-surface-extensions");
      vi.resetModules();
    }
  });

  it("hides and refuses an owner-only extension section for non-owners", async () => {
    const ownerBody = vi.fn(/** Render the owner-only extension panel. */ () => <p>owner extension panel</p>);
    vi.resetModules();
    vi.doMock("./tasks-extensions", () => ({
      EXTRA_TASKS_SECTIONS: [{ id: "owner-only", label: "Owner only", audience: "owner" }],
    }));
    vi.doMock("./tasks-surface-extensions", () => ({
      EXTRA_TASKS_SECTION_BODY: { "owner-only": ownerBody },
    }));
    try {
      const mockedSupport = await import("./page.test-support");
      const mockedIdentityStore = await import("@/lib/identity-store");
      const { TasksSurface: MockedTasksSurface } = await import("./tasks-surface");
      mockedSupport.mockPageDefaults();
      mockedSupport.mockTaskLists(() => mockedSupport.EMPTY_PAGE);
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
      });

      render(
        <QueryClientProvider client={client}>
          <MockedTasksSurface section={"owner-only" as never} />
        </QueryClientProvider>,
      );

      const nav = screen.getByRole("navigation", { name: "Hub sections" });
      expect(within(nav).queryByRole("link", { name: "Owner only" })).not.toBeInTheDocument();
      expect(screen.getByRole("status")).toHaveTextContent("Owner only: not available for this identity.");
      expect(ownerBody).not.toHaveBeenCalled();

      act(() => mockedIdentityStore.setIdentity(mockedIdentityStore.PRESETS.admin));
      const updatedNav = screen.getByRole("navigation", { name: "Hub sections" });
      const ownerLink = within(updatedNav).getByRole("link", { name: "Owner only" });
      expect(ownerLink).toHaveAttribute("href", "/tasks?section=owner-only");
      expect(screen.getByText("owner extension panel")).toBeVisible();
      expect(ownerBody).toHaveBeenCalledTimes(1);
    } finally {
      vi.doUnmock("./tasks-extensions");
      vi.doUnmock("./tasks-surface-extensions");
      vi.resetModules();
    }
  });

  it.each(["evals", "eval-library", "edd", "workflows", "refinements"] as const)(
    "skips task, fork, and custom benchmark reads on cold %s loads",
    async (section) => {
      const tasksSpy = mockTaskLists(() => EMPTY_PAGE);
      const benchmarksSpy = vi.mocked(customBenchmarksApi.fetchCustomBenchmarks);
      const { client } = renderPage({ section });

      await waitFor(() => expect(client.isFetching()).toBe(0));
      expect(tasksSpy).not.toHaveBeenCalled();
      expect(benchmarksSpy).not.toHaveBeenCalled();
      const nav = screen.getByRole("navigation", { name: "Hub sections" });
      expect(within(nav).getByRole("link", { name: "My benchmarks" })).not.toHaveTextContent(/\d/);
      expect(within(nav).getByRole("link", { name: "Tasks" })).not.toHaveTextContent(/\d/);
    },
  );

  it("loads task, fork, and benchmark reads when switching from workflows to tasks or benchmarks", async () => {
    const tasksSpy = mockTaskLists(
      () => ({ ...EMPTY_PAGE, total: 3, items: [ownTask({ id: "t-1", title: "Authored task" })] }),
      { ...EMPTY_PAGE, total: 1, items: [ownTask({ id: "f-1", title: "Forked task", provenance: "benchmark_reference" })] },
    );
    const benchmarksSpy = vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockResolvedValue([
      customBenchmark({ benchmarkId: "b-1", name: "Suite A" }),
      customBenchmark({ benchmarkId: "b-2", name: "Suite B" }),
    ]);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
    });

    const view = render(
      <QueryClientProvider client={client}>
        <TasksSurface section="workflows" />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(tasksSpy).not.toHaveBeenCalled();
    expect(benchmarksSpy).not.toHaveBeenCalled();

    view.rerender(
      <QueryClientProvider client={client}>
        <TasksSurface section="tasks" />
      </QueryClientProvider>,
    );

    const nav = screen.getByRole("navigation", { name: "Hub sections" });
    expect(await within(within(nav).getByRole("link", { name: /Tasks/ })).findByText("3")).toBeVisible();
    expect(await within(within(nav).getByRole("link", { name: /My benchmarks/ })).findByText("2")).toBeVisible();

    view.rerender(
      <QueryClientProvider client={client}>
        <TasksSurface section="benchmarks" />
      </QueryClientProvider>,
    );
    expect(await screen.findByRole("link", { name: /Suite A/ })).toBeVisible();
    expect(screen.getByText("3 tasks · 1 fork")).toBeInTheDocument();
  });

  it("hides cached task and benchmark counts on inactive sections and refreshes on return", async () => {
    let taskTotal = 2;
    let benchmarkList = [
      customBenchmark({ benchmarkId: "b-1", name: "Suite A" }),
      customBenchmark({ benchmarkId: "b-2", name: "Suite B" }),
    ];
    const tasksSpy = mockTaskLists(() => ({
      ...EMPTY_PAGE,
      total: taskTotal,
      items: [ownTask({ id: "t-1", title: "Authored task" })],
    }));
    const benchmarksSpy = vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockImplementation(
      async () => benchmarkList,
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
    });

    const view = render(
      <QueryClientProvider client={client}>
        <TasksSurface section="tasks" />
      </QueryClientProvider>,
    );

    const nav = screen.getByRole("navigation", { name: "Hub sections" });
    expect(await within(within(nav).getByRole("link", { name: /Tasks/ })).findByText("2")).toBeVisible();
    expect(await within(within(nav).getByRole("link", { name: /My benchmarks/ })).findByText("2")).toBeVisible();

    view.rerender(
      <QueryClientProvider client={client}>
        <TasksSurface section="workflows" />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(client.isFetching()).toBe(0));
    tasksSpy.mockClear();
    benchmarksSpy.mockClear();
    taskTotal = 1;
    benchmarkList = [customBenchmark({ benchmarkId: "b-1", name: "Suite A" })];

    await act(async () => {
      await client.invalidateQueries({ queryKey: ["tasks", identityStore.PRESETS.contributor.userId] });
      await client.invalidateQueries({ queryKey: ["custom-benchmarks", identityStore.PRESETS.contributor.userId] });
    });

    expect(within(nav).getByRole("link", { name: "Tasks" })).not.toHaveTextContent(/\d/);
    expect(within(nav).getByRole("link", { name: "My benchmarks" })).not.toHaveTextContent(/\d/);
    expect(tasksSpy).not.toHaveBeenCalled();
    expect(benchmarksSpy).not.toHaveBeenCalled();

    view.rerender(
      <QueryClientProvider client={client}>
        <TasksSurface section="tasks" />
      </QueryClientProvider>,
    );
    expect(await within(within(nav).getByRole("link", { name: /Tasks/ })).findByText("1")).toBeVisible();
    expect(await within(within(nav).getByRole("link", { name: /My benchmarks/ })).findByText("1")).toBeVisible();
  });

  it("keeps task and fork reads live on workflows while tasks are picked without refetching custom benchmarks", async () => {
    let taskRunnable = true;
    let forkRunnable = true;
    const tasksSpy = mockTaskLists(
      () => ({
        ...EMPTY_PAGE,
        total: 1,
        items: [
          ownTask({
            id: "t-1",
            title: "Selected task",
            runReadiness: taskRunnable
              ? { runnable: true, admission: "ok", reason: null }
              : { runnable: false, admission: "blocked", reason: "No bundle" },
          }),
        ],
      }),
      async () => ({
        ...EMPTY_PAGE,
        total: 1,
        items: [
          ownTask({
            id: "f-1",
            title: "Selected fork",
            provenance: "benchmark_reference",
            runReadiness: forkRunnable
              ? { runnable: true, admission: "ok", reason: null }
              : { runnable: false, admission: "blocked", reason: "No bundle" },
          }),
        ],
      }),
    );
    const benchmarksSpy = vi.mocked(customBenchmarksApi.fetchCustomBenchmarks);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
    });
    const user = userEvent.setup();

    const view = render(
      <QueryClientProvider client={client}>
        <TasksSurface section="tasks" />
      </QueryClientProvider>,
    );

    await user.click(await screen.findByRole("checkbox", { name: "Select Selected task" }));
    await user.click(screen.getByRole("tab", { name: /Forks 1/ }));
    await user.click(await screen.findByRole("checkbox", { name: "Select Selected fork" }));
    expect(screen.getByRole("region", { name: "Run selection" })).toHaveTextContent("2 task versions");

    view.rerender(
      <QueryClientProvider client={client}>
        <TasksSurface section="workflows" />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(client.isFetching()).toBe(0));
    tasksSpy.mockClear();
    benchmarksSpy.mockClear();

    forkRunnable = false;
    await act(async () => {
      await client.invalidateQueries();
    });
    await waitFor(() =>
      expect(screen.getByRole("region", { name: "Run selection" })).toHaveTextContent("1 task version"),
    );
    expect(tasksSpy.mock.calls.some(([query]) => query.forked === true)).toBe(true);

    taskRunnable = false;
    await act(async () => {
      await client.invalidateQueries();
    });
    await waitFor(() =>
      expect(screen.getByRole("region", { name: "Run selection" })).toHaveTextContent("0 task versions"),
    );
    expect(tasksSpy.mock.calls.some(([query]) => !query.forked)).toBe(true);
    expect(benchmarksSpy).not.toHaveBeenCalled();
  });

  it("throws at module load when an extension section has no body renderer", async () => {
    vi.resetModules();
    vi.doMock("./tasks-extensions", () => ({
      EXTRA_TASKS_SECTIONS: [{ id: "probe", label: "Probe" }],
    }));
    vi.doMock("./tasks-surface-extensions", () => ({
      EXTRA_TASKS_SECTION_BODY: {},
    }));
    try {
      await expect(import("./tasks-surface")).rejects.toThrow("Missing tasks section body: probe");
    } finally {
      vi.doUnmock("./tasks-extensions");
      vi.doUnmock("./tasks-surface-extensions");
      vi.resetModules();
    }
  });
});

type Read = "pending" | "failed" | "read";

/** Answer a list's read as the row names it. */
function answered<T>(read: Read, value: T): Promise<T> {
  if (read === "pending") return new Promise(() => undefined);
  return read === "failed" ? Promise.reject(new Error("unavailable")) : Promise.resolve(value);
}

/** Each list this surface marks: its address, the one read it waits for, and the line each answer draws. */
const MARK_LISTS = [
  { page: "tasks-benchmarks", options: {}, url: "/tasks", failed: /Could not load your benchmarks/, loaded: /No custom benchmarks yet/,
    arrange: (read: Read) => { vi.mocked(customBenchmarksApi.fetchCustomBenchmarks).mockImplementation(() => answered(read, [])); mockTaskLists(() => EMPTY_PAGE); } },
  { page: "tasks-tasks", options: { section: "tasks" }, url: "/tasks?section=tasks", failed: /Retry tasks/, loaded: /authored any tasks yet/,
    arrange: (read: Read) => { mockTaskLists(() => answered(read, EMPTY_PAGE)); } },
  { page: "tasks-drafts", options: { section: "tasks", tab: "drafts" }, url: "/tasks?section=tasks&tab=drafts", failed: /Could not load your drafts/, loaded: /No drafts yet/,
    arrange: (read: Read) => { mockTaskLists(() => EMPTY_PAGE); vi.mocked(authoringApi.fetchDraftList).mockImplementation(() => answered(read, [])); } },
  { page: "tasks-forks", options: { section: "tasks", tab: "forks" }, url: "/tasks?section=tasks&tab=forks", failed: /Could not load your forks/, loaded: /No forks yet/,
    arrange: (read: Read) => { mockTaskLists(() => EMPTY_PAGE, () => answered(read, EMPTY_PAGE)); } },
] as const;

describe.each(MARK_LISTS)("$page's page_load", ({ page, options, url, arrange, failed, loaded }) => {
  it("has an arrangement for every row of the mark table", () => {
    expect(markCases(page).map((row) => row.state).sort()).toEqual(["list pending", "list read", "list read failed"]);
  });

  it.each(markCases(page))("sends $marks page_load with $state", async ({ state, marks }) => {
    const read: Read = state === "list pending" ? "pending" : state === "list read" ? "read" : "failed";
    visitFresh(url);
    arrange(read);
    const { client } = renderPage(options);
    // Every other read has answered, so only the list's own answer can hold the mark back.
    await waitFor(() => expect(client.isFetching()).toBe(read === "pending" ? 1 : 0));
    if (read !== "pending") expect((await screen.findAllByText(read === "read" ? loaded : failed))[0]).toBeInTheDocument();
    if (marks) await loadsSent(marks);
    expect(loads()).toHaveLength(marks);
  });
});
