import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { fetchPersonNames } from "@/data/person-names-client";
import { customBenchmarkSource, datasetSource } from "@/data/run-groups-client";
import { runGroupsQuery } from "@/data/run-groups-hooks";
import * as identityStore from "@/lib/identity-store";
import { appears } from "@/test/events";
import { RunGroupsTable } from "./run-groups-table";
import { DATASET_ID, GROUP_ID, groupWire, pageOf, renderTable } from "./run-groups.test-support";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

// The names request has its own fetch-level test; here it answers with no names.
vi.mock("@/data/person-names-client", () => ({ fetchPersonNames: vi.fn() }));
// The judge picker has its own tests; this page test does not open the picker.
vi.mock("@/components/trial-grading-retry-control", () => ({
  JudgePicker: ({ submitLabel, onSubmit }: { submitLabel: string; onSubmit: (judge: { env: Record<string, string>; judgeCredentialId?: string }) => void }) => (
    <button type="button" onClick={() => onSubmit({ env: { REWARDKIT_JUDGE: "codex", REWARDKIT_MODEL: "gpt-5.4" }, judgeCredentialId: "cred-1" })}>
      {submitLabel}
    </button>
  ),
}));

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.mocked(fetchPersonNames).mockReset();
  vi.mocked(fetchPersonNames).mockResolvedValue(new Map());
});

afterEach(() => vi.unstubAllGlobals());

/** Cached pages in a new viewer or benchmark scope start at their first group. */
it.each(["viewer", "source kind", "source ID"])("resets scroll when the %s changes to a cached page at the same offset", async (scope) => {
  const source = datasetSource(DATASET_ID);
  const nextSource = scope === "source kind"
    ? customBenchmarkSource(DATASET_ID)
    : scope === "source ID"
      ? datasetSource("4ca16ac3-0000-4000-8000-000000000001")
      : source;
  const nextViewer = scope === "viewer" ? "dev-admin" : "dev-contributor";
  const groups = Array.from({ length: 5 }, (_, index) => groupWire({
    group_id: `${String(index + 1).padStart(8, "0")}-66c5-489b-90de-09fe18ed07fa`,
  }));
  const nextGroups = Array.from({ length: 5 }, (_, index) => groupWire({
    group_id: `${String(index + 101).padStart(8, "0")}-66c5-489b-90de-09fe18ed07fa`,
    dataset_id: nextSource.kind === "dataset" ? nextSource.id : null,
    custom_benchmark_id: nextSource.kind === "custom" ? nextSource.id : null,
  }));
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(pageOf(groups))
    .mockResolvedValueOnce(pageOf(nextGroups)));
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  const page = { limit: 50, offset: 0 };
  await queryClient.fetchQuery(runGroupsQuery("dev-contributor", source, page));
  await queryClient.fetchQuery(runGroupsQuery(nextViewer, nextSource, page));
  const { rerender } = render(
    <QueryClientProvider client={queryClient}>
      <RunGroupsTable devUserId="dev-contributor" source={source} />
    </QueryClientProvider>,
  );
  const viewport = screen.getByRole("region", { name: "Run groups" });
  expect(within(viewport).getByRole("checkbox", { name: "Select run group 00000001" })).toBeInTheDocument();
  viewport.scrollTop = 180;

  rerender(
    <QueryClientProvider client={queryClient}>
      <RunGroupsTable devUserId={nextViewer} source={nextSource} />
    </QueryClientProvider>,
  );

  const nextViewport = screen.getByRole("region", { name: "Run groups" });
  expect(within(nextViewport).getByRole("checkbox", { name: "Select run group 00000101" })).toBeInTheDocument();
  expect(within(nextViewport).queryByRole("checkbox", { name: "Select run group 00000001" })).not.toBeInTheDocument();
  expect(nextViewport.scrollTop).toBe(0);
});

/** Long Harbor metric lists retain every authorized action and measure four rows with their gaps. */
it("keeps a group's Harbor metrics in a measured four-row scroll viewport", async () => {
  const sourceGroup = groupWire();
  const terminalChildren = sourceGroup.children.map((child) => ({
    ...child,
    status: "succeeded",
  }));
  const group = groupWire({
    children: terminalChildren,
    progress: {
      ...sourceGroup.progress,
      queued_count: 0,
      running_count: 0,
      terminal_count: 3,
      succeeded_count: 3,
    },
    harbor_aggregates: Array.from({ length: 6 }, (_, index) => {
      const child = terminalChildren[index % terminalChildren.length];
      return {
        task_id: child.task_id,
        job_id: child.job_id,
        eval_name: `grok-build__benchmark-${index + 1}`,
        metrics: [{ reward: 0.3 + index / 100 }],
        pass_at_k: { "1": 0.625 },
      };
    }),
  });
  const rowHeights = [31, 42, 53, 64, 75, 86];
  const observations: { target: Element; callback: ResizeObserverCallback }[] = [];

  /** Captures resize callbacks for the measured viewport. */
  class TestResizeObserver {
    /** Retain the layout callback for the wrapped-row update. */
    constructor(private readonly callback: ResizeObserverCallback) {}
    /** Record the element whose resize would trigger a measurement. */
    observe(target: Element) { observations.push({ target, callback: this.callback }); }
    /** No native observer exists in this layout fixture. */
    disconnect() {}
  }
  vi.stubGlobal("ResizeObserver", TestResizeObserver);
  const nativeGetComputedStyle = window.getComputedStyle.bind(window);
  vi.stubGlobal("getComputedStyle", (element: Element) => {
    if (element.classList.contains("grid") && element.classList.contains("gap-1.5")) {
      return { rowGap: "6px" } as CSSStyleDeclaration;
    }
    return nativeGetComputedStyle(element);
  });
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    const index = this.getAttribute("data-aggregate-row");
    return { height: index === null ? 0 : rowHeights[Number(index)] } as DOMRect;
  });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (String(input).endsWith(`/run-groups/${GROUP_ID}`)) {
      return Response.json({
        ...group,
        workbench_targets: { tasks: terminalChildren.map(({ task_id }) => task_id), jobs: {} },
      });
    }
    return pageOf([group]);
  }));
  renderTable();

  fireEvent.click(await appears(() => screen.queryByText("63e9790c")));

  const metrics = await appears(() => screen.queryByRole("region", {
    name: `Harbor metrics of group ${GROUP_ID.slice(0, 8)}`,
  }));
  const aggregateRows = metrics.querySelectorAll("div[data-aggregate-row]");
  const actions = await appears(() => {
    const buttons = within(metrics).queryAllByRole("button");
    return buttons.length ? buttons : null;
  });
  expect(aggregateRows).toHaveLength(6);
  expect(within(metrics).getByText("grok-build__benchmark-6")).toBeInTheDocument();
  expect(actions).toHaveLength(6);
  expect(metrics).toHaveProperty("tabIndex", 0);
  expect(actions[5]).toHaveProperty("tabIndex", 0);
  actions[5].focus();
  expect(document.activeElement).toBe(actions[5]);
  expect(metrics).toHaveStyle({ maxHeight: "208px" });

  const aggregateList = metrics.querySelector(":scope > div")!;
  const observer = observations.find(({ target }) => target === aggregateList)!;
  rowHeights[0] = 48;
  act(() => observer.callback([], {} as ResizeObserver));
  expect(metrics).toHaveStyle({ maxHeight: "225px" });

  const destination = Promise.withResolvers<string>();
  push.mockImplementationOnce(destination.resolve);
  await act(async () => { fireEvent.click(actions[5]); await destination.promise; });
  expect(await destination.promise).toBe(`/tasks/${terminalChildren[2].task_id}`);
});

/** The linked group leads the scrollable page and expanded details keep their measured height. */
it("scrolls run groups, leads with a deep link, and resets on page changes", async () => {
  const groupIds = Array.from({ length: 50 }, (_, index) =>
    `${String(index + 1).padStart(8, "0")}-66c5-489b-90de-09fe18ed07fa`,
  );
  const groups = groupIds.map((group_id) => groupWire({ group_id }));
  const linkedGroupId = groupIds[5];
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.tagName === "THEAD") return { height: 30 } as DOMRect;
    if (this.tagName === "TR" && this.parentElement?.tagName === "TBODY") {
      const index = Array.from(this.parentElement.children).indexOf(this);
      if (this.hasAttribute("data-group-panel")) return { height: this.classList.contains("hidden") ? 0 : 500 } as DOMRect;
      return { height: 40 + index * 10 } as DOMRect;
    }
    return { height: 0 } as DOMRect;
  });
  let resolveNextPage!: (response: Response) => void;
  const nextPage = new Promise<Response>((resolve) => { resolveNextPage = resolve; });
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/lineage?")) {
      return Promise.resolve(new Response(JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }), {
        status: 200, headers: { "content-type": "application/json" },
      }));
    }
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(new Response(JSON.stringify({
        can_run_again: false,
        active_count: 0,
        pending_count: 0,
        retryable_count: 0,
        unavailable_count: 0,
        recoverable_count: 0,
        retryable_estimated_usd: "0",
        regradable_count: 0,
        void_rerun_count: 0,
      }), { status: 200, headers: { "content-type": "application/json" } }));
    }
    if (url.endsWith(linkedGroupId)) {
      return Promise.resolve(new Response(JSON.stringify(groups[5]), {
        status: 200, headers: { "content-type": "application/json" },
      }));
    }
    return url.includes("offset=50") ? nextPage : Promise.resolve(pageOf(groups, 51, 0));
  }));
  renderTable(undefined, linkedGroupId);

  const groupsViewport = await screen.findByRole("region", { name: "Run groups" });
  const groupCheckboxes = within(groupsViewport).getAllByRole("checkbox", {
    name: /^Select run group /,
  });
  expect(groupCheckboxes).toHaveLength(50);
  expect(groupCheckboxes[0]).toHaveAccessibleName(`Select run group ${linkedGroupId.slice(0, 8)}`);
  expect(groupsViewport).toHaveStyle({ maxHeight: "810px" });
  expect(groupsViewport.querySelector("thead")).toHaveClass("sticky", "top-0", "bg-panel");
  const pager = within(screen.getByText("1–50 of 51").parentElement!);
  const toolbar = within(screen.getByText("run groups").parentElement!);
  expect(groupsViewport).not.toContainElement(pager.getByRole("button", { name: "Next" }));
  expect(groupsViewport).toHaveProperty("tabIndex", 0);
  fireEvent.click(groupCheckboxes[0]);
  expect(toolbar.getByRole("button", { name: "Add a judge to 1 selected" })).toBeInTheDocument();

  groupsViewport.scrollTop = 120;
  fireEvent.click(pager.getByRole("button", { name: "Next" }));
  const loadingViewport = screen.getByRole("region", { name: "Run groups" });
  expect(loadingViewport.scrollTop).toBe(0);
  loadingViewport.scrollTop = 180;
  await act(async () => {
    resolveNextPage(pageOf([groupWire({ group_id: "83e9790c-66c5-489b-90de-09fe18ed07fa" })], 51, 50));
  });
  await screen.findByRole("checkbox", { name: "Select run group 83e9790c" });
  const nextViewport = screen.getByRole("region", { name: "Run groups" });
  expect(nextViewport.scrollTop).toBe(0);

  nextViewport.scrollTop = 100;
  fireEvent.click(screen.getByRole("button", { name: "Previous" }));
  await screen.findByText("1–50 of 51");
  const returnedViewport = screen.getByRole("region", { name: "Run groups" });
  expect(returnedViewport.scrollTop).toBe(0);
  expect(toolbar.getByRole("button", { name: "Add a judge to 1 selected" })).toBeInTheDocument();
});

/** A deep-linked group's disclosure choice survives paging while the group stays pinned. */
it("keeps a collapsed pinned group collapsed across run group pages", async () => {
  const groups = Array.from({ length: 50 }, (_, index) => groupWire({
    group_id: index === 0 ? GROUP_ID : `${String(index).padStart(8, "0")}-66c5-489b-90de-09fe18ed07fa`,
  }));
  const nextGroupId = "83e9790c-66c5-489b-90de-09fe18ed07fa";
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/lineage?")) {
      return Promise.resolve(new Response(JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }), {
        status: 200, headers: { "content-type": "application/json" },
      }));
    }
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(new Response(JSON.stringify({
        can_run_again: false, active_count: 0, pending_count: 0, retryable_count: 0,
        unavailable_count: 0, recoverable_count: 0, retryable_estimated_usd: "0",
        regradable_count: 0, void_rerun_count: 0,
      }), { status: 200, headers: { "content-type": "application/json" } }));
    }
    if (url.endsWith(GROUP_ID)) {
      return Promise.resolve(new Response(JSON.stringify(groups[0]), {
        status: 200, headers: { "content-type": "application/json" },
      }));
    }
    return Promise.resolve(url.includes("offset=50")
      ? pageOf([groupWire({ group_id: nextGroupId })], 51, 50)
      : pageOf(groups, 51, 0));
  }));
  renderTable(undefined, GROUP_ID);

  await screen.findByText("1–50 of 51");
  const summary = screen.getByText(GROUP_ID.slice(0, 8));
  expect(summary.closest("details")).toHaveAttribute("open");
  fireEvent.click(summary);
  await waitFor(() => expect(summary.closest("details")).not.toHaveAttribute("open"));

  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await screen.findByRole("checkbox", { name: "Select run group 83e9790c" });
  expect(screen.getByText(GROUP_ID.slice(0, 8)).closest("details")).not.toHaveAttribute("open");
  expect(within(screen.getByRole("region", { name: "Run groups" })).getAllByRole("checkbox", {
    name: /^Select run group /,
  })[0]).toHaveAccessibleName(`Select run group ${GROUP_ID.slice(0, 8)}`);

  fireEvent.click(screen.getByRole("button", { name: "Previous" }));
  await screen.findByText("1–50 of 51");
  expect(screen.getByText(GROUP_ID.slice(0, 8)).closest("details")).not.toHaveAttribute("open");
});

/** Hold the next list and detail requests after a linked group arrives in a full first page. */
async function renderDelayedPinnedPage() {
  const groups = Array.from({ length: 50 }, (_, index) => groupWire({
    group_id: index === 0 ? GROUP_ID : `${String(index).padStart(8, "0")}-66c5-489b-90de-09fe18ed07fa`,
  }));
  let resolveNextPage!: (response: Response) => void;
  let resolveDetail!: (response: Response) => void;
  const nextPage = new Promise<Response>((resolve) => { resolveNextPage = resolve; });
  const detail = new Promise<Response>((resolve) => { resolveDetail = resolve; });
  let detailRequests = 0;
  vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/lineage?")) {
      return Promise.resolve(new Response(JSON.stringify({ items: [], total: 0, limit: 50, next_cursor: null }), {
        status: 200, headers: { "content-type": "application/json" },
      }));
    }
    if (url.endsWith("/retry-state")) {
      return Promise.resolve(new Response(JSON.stringify({
        can_run_again: false, active_count: 0, pending_count: 0, retryable_count: 0,
        unavailable_count: 0, recoverable_count: 0, retryable_estimated_usd: "0",
        regradable_count: 0, void_rerun_count: 0,
      }), { status: 200, headers: { "content-type": "application/json" } }));
    }
    if (url.endsWith(`/run-groups/${GROUP_ID}`)) {
      detailRequests += 1;
      return detailRequests === 2 ? detail : new Promise<Response>(() => {});
    }
    if (!url.includes("/run-groups?")) return new Promise<Response>(() => {});
    return url.includes("offset=50") ? nextPage.then((response) => response.clone()) : Promise.resolve(pageOf(groups, 51, 0));
  }));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const rendered = render(
    <QueryClientProvider client={queryClient}>
      <RunGroupsTable devUserId="dev-contributor" source={datasetSource(DATASET_ID)} initialGroupId={GROUP_ID} />
    </QueryClientProvider>,
  );
  await screen.findByText("1–50 of 51");
  const summary = screen.getByText(GROUP_ID.slice(0, 8));
  fireEvent.click(summary);
  await waitFor(() => expect(summary.closest("details")).not.toHaveAttribute("open"));
  const viewport = screen.getByRole("region", { name: "Run groups" });
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() => expect(detailRequests).toBe(2));
  return { ...rendered, queryClient, viewport, summary, resolveNextPage, resolveDetail,
    nextPageResponse: pageOf([groupWire({ group_id: "83e9790c-66c5-489b-90de-09fe18ed07fa" })], 51, 50) };
}

/** Slow list and detail requests keep the linked disclosure mounted in either completion order. */
it.each(["detail", "list"])("keeps a collapsed linked group while both requests wait and %s resolves first", async (first) => {
  const pending = await renderDelayedPinnedPage();
  expect(screen.getByRole("region", { name: "Run groups" })).toBe(pending.viewport);
  expect(screen.getByText(GROUP_ID.slice(0, 8))).toBe(pending.summary);
  expect(pending.summary.closest("details")).not.toHaveAttribute("open");
  const detailResponse = new Response(JSON.stringify(groupWire({ environment: "awsbatch" })), {
    status: 200, headers: { "content-type": "application/json" },
  });
  await act(async () => {
    if (first === "detail") pending.resolveDetail(detailResponse);
    else pending.resolveNextPage(pending.nextPageResponse);
  });
  if (first === "detail") await screen.findByText("awsbatch");
  else await screen.findByText("51–51 of 51");
  expect(screen.getByText(GROUP_ID.slice(0, 8))).toBe(pending.summary);
  expect(pending.summary.closest("details")).not.toHaveAttribute("open");
  await act(async () => {
    if (first === "detail") pending.resolveNextPage(pending.nextPageResponse);
    else pending.resolveDetail(detailResponse);
  });
  await screen.findByText("awsbatch");
  await screen.findByText("51–51 of 51");
  expect(screen.getByText(GROUP_ID.slice(0, 8))).toBe(pending.summary);
  expect(pending.summary.closest("details")).not.toHaveAttribute("open");
  expect(within(pending.viewport).getAllByRole("checkbox", { name: /^Select run group / })[0])
    .toHaveAccessibleName(`Select run group ${GROUP_ID.slice(0, 8)}`);
});

/** An authoritative rejection removes a previously authorized pin while the list is still pending. */
it.each([404, 403, 200])("drops the held linked group after a %s detail rejection", async (status) => {
  const pending = await renderDelayedPinnedPage();
  await act(async () => pending.resolveDetail(new Response(JSON.stringify(status === 200
    ? groupWire({ dataset_id: "4ca16ac3-0000-4000-8000-000000000001" })
    : { detail: status === 403 ? "Forbidden" : "Run group not found" }), {
    status, headers: { "content-type": "application/json" },
  })));
  await screen.findByRole("alert");
  expect(screen.queryByText(GROUP_ID.slice(0, 8))).not.toBeInTheDocument();
  await act(async () => pending.resolveNextPage(pending.nextPageResponse));
  await screen.findByText("51–51 of 51");
  expect(screen.queryByText(GROUP_ID.slice(0, 8))).not.toBeInTheDocument();
});

/** Held linked data belongs only to the viewer, benchmark source, and linked group that authorized it. */
it.each(["viewer", "source", "group"])("drops the held linked group when its %s scope changes", async (scope) => {
  const pending = await renderDelayedPinnedPage();
  pending.rerender(
    <QueryClientProvider client={pending.queryClient}>
      <RunGroupsTable
        devUserId={scope === "viewer" ? "dev-admin" : "dev-contributor"}
        source={scope === "source" ? customBenchmarkSource(DATASET_ID) : datasetSource(DATASET_ID)}
        initialGroupId={scope === "group" ? "73e9790c-66c5-489b-90de-09fe18ed07fa" : GROUP_ID}
      />
    </QueryClientProvider>,
  );
  expect(screen.queryByText(GROUP_ID.slice(0, 8))).not.toBeInTheDocument();
  await act(async () => {
    pending.resolveDetail(new Response(JSON.stringify(groupWire()), {
      status: 200, headers: { "content-type": "application/json" },
    }));
    pending.resolveNextPage(pending.nextPageResponse);
  });
  await screen.findByText("51–51 of 51");
  expect(screen.queryByText(GROUP_ID.slice(0, 8))).not.toBeInTheDocument();
});


/** The groups viewport grows by the open panel's height and shrinks back on close once the table's resize observer fires (#1818). */
it("resizes the groups viewport by the open panel when a group opens and closes", async () => {
  const observations: { target: Element; callback: ResizeObserverCallback }[] = [];

  /** Captures resize callbacks for the measured viewport. */
  class TestResizeObserver {
    /** Retain the layout callback for the panel toggle. */
    constructor(private readonly callback: ResizeObserverCallback) {}
    /** Record the element whose resize would trigger a measurement. */
    observe(target: Element) { observations.push({ target, callback: this.callback }); }
    /** No native observer exists in this layout fixture. */
    disconnect() {}
  }
  vi.stubGlobal("ResizeObserver", TestResizeObserver);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.tagName === "THEAD") return { height: 30 } as DOMRect;
    if (this.hasAttribute("data-group-panel")) return { height: this.classList.contains("hidden") ? 0 : 500 } as DOMRect;
    return { height: this.hasAttribute("data-group-row") ? 40 : 0 } as DOMRect;
  });
  vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(pageOf([groupWire()]))));
  renderTable();

  const viewport = await screen.findByRole("region", { name: "Run groups" });
  const table = viewport.querySelector("table")!;
  /** Fire the table's latest resize callback, as the browser's observer does once a toggled panel changes its height. */
  const remeasure = () => act(() => observations.filter(({ target }) => target === table).at(-1)!.callback([], {} as ResizeObserver));
  expect(viewport).toHaveStyle({ maxHeight: "70px" });
  expect(observations.some(({ target }) => target === table)).toBe(true);

  const panelRow = table.querySelector("tr[data-group-panel]")!;
  fireEvent.click(screen.getByText("63e9790c"));
  await waitFor(() => expect(panelRow).not.toHaveClass("hidden"));
  remeasure();
  expect(viewport).toHaveStyle({ maxHeight: "570px" });
  fireEvent.click(screen.getByText("63e9790c"));
  await waitFor(() => expect(panelRow).toHaveClass("hidden"));
  remeasure();
  expect(viewport).toHaveStyle({ maxHeight: "70px" });
});
