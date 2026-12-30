import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { DocsProvider, useDocs } from "./docs-context";
import { DOCS_TARGETS, docsTargetMatchesLocation } from "./docs-targets";

const push = vi.fn();
const replace = vi.fn();
const navigation = vi.hoisted(/** Create the active-target navigation state. */ () => ({ pathname: "/benchmarks" }));
const reader = vi.hoisted(/** Create the reader query mocks. */ () => ({ pages: vi.fn(), page: vi.fn(), request: vi.fn() }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ useSearchParams: /** Return the mocked search params. */ () => new URLSearchParams(window.location.search), usePathname: /** Return the mocked pathname. */ () => navigation.pathname, useRouter: /** Return the mocked router. */ () => ({ push, replace }) }));
vi.mock("@/lib/identity", /** Provide an owner reader identity for integration tests. */ () => ({ useIdentity: /** Return the mocked identity. */ () => ({ identity: { userId: "reader" }, capabilities: { isAdmin: false, isOwner: true, canWrite: true } }) }));
vi.mock("@/lib/live-events", /** Stub live-event subscriptions in reader tests. */ () => ({ useLiveSubjects: vi.fn() }));
vi.mock("@/data/docs-client", /** Keep the docs keys and stub page queries for reader tests. */ async (original) => ({ ...await original<typeof import("@/data/docs-client")>(), fetchDocsPages: reader.pages, fetchDocsPage: reader.page, docsRequest: reader.request }));
vi.mock("../components/docs/docs-discussion", /** Skip discussion queries in the reader integration test. */ () => ({ DocsDiscussion: /** Render no discussion panel. */ () => null }));
vi.mock("../components/docs/docs-table-extension", /** Skip table extensions in the reader integration test. */ () => ({ DocsTableExtension: /** Render no table extension. */ () => null }));

/** Expose the current context target beside the Docs toggle. */
function ActiveTargetWorkspace() {
  const docs = useDocs();
  return <><span data-testid="context-target">{docs.contextTarget ?? "none"}</span><button onClick={/** Toggle the documentation dock. */ () => docs.setOpen(!docs.open)}>Docs</button></>;
}

/** Build a published guide summary for the real-reader integration test. */
function readerSummary(slug: string, title: string, targets: Array<{ key: string; block_id: string | null }>) {
  return { id: slug, slug, title, parent_id: null, position: 0, revision_id: "revision", published_revision_id: "revision", targets, updated_at: "2026-11-05T12:00:00Z" };
}

beforeEach(/** Reset active-target fixtures before each test. */ () => {
  vi.unstubAllGlobals();
  localStorage.clear();
  navigation.pathname = "/benchmarks";
  window.history.replaceState(null, "", "/benchmarks");
  push.mockReset();
  replace.mockReset();
  reader.pages.mockReset();
  reader.page.mockReset();
  reader.request.mockReset();
  reader.request.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 0 });
  Element.prototype.scrollIntoView = vi.fn();
});
afterEach(cleanup);

const SANDBOX_TARGET_KEYS = ["sandboxes-home", "sandboxes-mcp", "sandboxes-triggers", "sandboxes-schedules", "sandboxes-setups"] as const;

/** Load DocsProvider and its context with the tasks extension supplying the sandboxes section. */
async function loadSandboxDocs() {
  vi.resetModules();
  vi.doMock("@/app/(app)/tasks/tasks-extensions", /** Supply the optional sandbox Hub section in this test build. */ () => ({
    EXTRA_TASKS_SECTIONS: [{ id: "sandboxes", label: "Agent Control Plane", audience: "owner" }],
  }));
  const targetModule = await import("./docs-targets");
  const contextModule = await import("./docs-context");
  return { ...contextModule, ...targetModule };
}

/** Restore the public module graph after a test mocks the tasks extension. */
function unloadSandboxDocs() {
  vi.doUnmock("@/app/(app)/tasks/tasks-extensions");
  vi.resetModules();
}

it("prefers a visible target matching the active section and tab over unrelated controls", /** Rank a section/tab target above earlier mounted controls and unrelated focuses. */ () => {
  navigation.pathname = "/tasks";
  window.history.replaceState(null, "", "/tasks?section=tasks&tab=forks");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  try {
    render(
      <DocsProvider>
        <ActiveTargetWorkspace />
        <div data-docs-target="tasks-custom-benchmarks" tabIndex={-1}>Benchmark controls</div>
        <div data-docs-target="tasks-forks" tabIndex={-1}>Forks panel</div>
      </DocsProvider>,
    );
    fireEvent.focusIn(screen.getByText("Benchmark controls"));
    fireEvent.click(screen.getByText("Docs"));
    expect(screen.getByTestId("context-target")).toHaveTextContent("tasks-forks");
  } finally {
    rects.mockRestore();
  }
});

it("keeps a last focused target when it matches the active section and tab", /** Preserve a relevant field focus inside the active Settings panel. */ () => {
  navigation.pathname = "/settings";
  window.history.replaceState(null, "", "/settings?section=api-keys");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  try {
    render(
      <DocsProvider>
        <ActiveTargetWorkspace />
        <div data-docs-target="settings-api-keys" tabIndex={-1}>API keys panel</div>
        <div data-docs-target="settings-api-keys-create" tabIndex={-1}>Create key field</div>
      </DocsProvider>,
    );
    fireEvent.focusIn(screen.getByText("Create key field"));
    fireEvent.click(screen.getByText("Docs"));
    expect(screen.getByTestId("context-target")).toHaveTextContent("settings-api-keys-create");
  } finally {
    rects.mockRestore();
  }
});

it("registers the five Agent Control Plane targets only for an owner when the extension supplies sandboxes", /** Keep optional Hub target rows behind the composed sections and owner audience. */ async () => {
  for (const key of SANDBOX_TARGET_KEYS) expect(DOCS_TARGETS.some(/** Match the public key. */ (target) => target.key === key), key).toBe(false);
  const { DOCS_TARGETS: sandboxTargets, docsTargetAccessible: accessible, docsTargetHostsPath: hostsPath } = await loadSandboxDocs();
  try {
    for (const key of SANDBOX_TARGET_KEYS) {
      const target = sandboxTargets.find(/** Match the extension key. */ (item) => item.key === key);
      expect(target, key).toBeDefined();
      expect(target?.slug).toBe("sandboxes");
      expect(accessible(key, { isOwner: false, isAdmin: true, canWrite: true }), key).toBe(false);
      expect(accessible(key, { isOwner: true }), key).toBe(true);
    }
    expect(hostsPath("sandboxes-triggers", "/tasks")).toBe(true);
    expect(hostsPath("sandboxes-triggers", "/tasks/example")).toBe(false);
  } finally {
    unloadSandboxDocs();
  }
});

it("prefers the active tab target over SelectionRun-style controls and reverse reveals it from another section", /** Rank the mounted active section/tab target over competing controls and navigate to it on reveal. */ async () => {
  const { DocsProvider: SandboxProvider, useDocs } = await loadSandboxDocs();
  try {
    navigation.pathname = "/tasks";
    window.history.replaceState(null, "", "/tasks?section=sandboxes&tab=triggers");
    const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
    try {
      /** Render a workspace with competing controls, an active panel and reveal actions. */
      function SandboxWorkspace({ mounted = true }: { mounted?: boolean }) {
        const docs = useDocs();
        return (
          <>
            <span data-testid="context-target">{docs.contextTarget ?? "none"}</span>
            <button onClick={/** Open docs. */ () => docs.setOpen(!docs.open)}>Docs</button>
            <button onClick={/** Reveal the triggers panel. */ () => docs.showInApp("sandboxes-triggers")}>Reveal triggers</button>
            <div data-docs-target="tasks-custom-benchmarks" tabIndex={-1}>SelectionRun benchmark action</div>
            <div data-docs-target="tasks-create-benchmark" tabIndex={-1}>SelectionRun create action</div>
            {mounted ? <section data-docs-target="sandboxes-triggers" tabIndex={-1}>Triggers panel</section> : null}
          </>
        );
      }
      const view = render(<SandboxProvider><SandboxWorkspace /></SandboxProvider>);
      fireEvent.focusIn(screen.getByText("SelectionRun create action"));
      fireEvent.click(screen.getByText("Docs"));
      expect(screen.getByTestId("context-target")).toHaveTextContent("sandboxes-triggers");

      view.unmount();
      window.history.replaceState(null, "", "/tasks?section=tasks");
      const revealView = render(<SandboxProvider><SandboxWorkspace mounted={false} /></SandboxProvider>);
      fireEvent.click(screen.getByText("Reveal triggers"));
      expect(push).toHaveBeenCalledWith("/tasks?section=sandboxes&tab=triggers");
      window.history.pushState(null, "", "/tasks?section=sandboxes&tab=triggers");
      revealView.rerender(<SandboxProvider><SandboxWorkspace /></SandboxProvider>);
      await waitFor(/** Wait for the revealed panel to receive focus. */ () => expect(screen.getByText("Triggers panel")).toHaveFocus());
    } finally {
      rects.mockRestore();
    }
  } finally {
    unloadSandboxDocs();
  }
});

it("keeps the view-named task section ahead of an unrelated active control", /** Use the URL view query when no active tab target carries that task section. */ () => {
  navigation.pathname = "/tasks";
  window.history.replaceState(null, "", "/tasks?section=tasks&tab=forks&view=runs");
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  try {
    render(
      <DocsProvider>
        <ActiveTargetWorkspace />
        <div data-docs-target="tasks-forks" tabIndex={-1}>Forks panel</div>
        <div data-docs-target="tasks-runs" data-task-section="runs" tabIndex={-1}>Runs panel</div>
      </DocsProvider>,
    );
    fireEvent.click(screen.getByText("Docs"));
    expect(screen.getByTestId("context-target")).toHaveTextContent("tasks-runs");
  } finally {
    rects.mockRestore();
  }
});

it("does not treat targets on non-sectioned routes as active", /** Limit section and tab matching to Hub and Settings routes. */ () => {
  expect(docsTargetMatchesLocation("benchmarks", "/benchmarks", "")).toBe(false);
});

it("treats explicit default Hub tabs like omitted tabs for active targets", /** Normalize default My benchmarks and Tasks tabs when matching locations. */ () => {
  expect(docsTargetMatchesLocation("tasks-custom-benchmarks", "/tasks", "?section=benchmarks&tab=mine")).toBe(true);
  expect(docsTargetMatchesLocation("tasks-table", "/tasks", "?section=tasks&tab=tasks")).toBe(true);
  expect(docsTargetMatchesLocation("tasks-forks", "/tasks", "?section=tasks&tab=forks")).toBe(true);
  expect(docsTargetMatchesLocation("tasks-table", "/tasks", "?section=tasks&tab=forks")).toBe(false);
});

it("ignores unrelated class mutations when refreshing opening context", /** Do not scan targets for styling changes outside the target list. */ async () => {
  const { DocsProvider: SandboxProvider, useDocs } = await loadSandboxDocs();
  try {
    navigation.pathname = "/tasks";
    window.history.replaceState(null, "", "/tasks?section=sandboxes&tab=triggers");
    localStorage.setItem("ge.docs.open", "true");
    const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
    try {
      /** Show a competing control whose class can change while the dock is open. */
      function StylingWorkspace() {
        const docs = useDocs();
        return <><span data-testid="context-target">{docs.contextTarget ?? "none"}</span><div data-docs-target="tasks-custom-benchmarks" tabIndex={-1}>Competing control</div></>;
      }
      render(<SandboxProvider><StylingWorkspace /></SandboxProvider>);
      const competing = screen.getByText("Competing control");
      const callsBefore = rects.mock.calls.length;
      competing.className = "toggled";
      await act(/** Flush the mutation observer microtask. */ async () => { await Promise.resolve(); });
      expect(rects.mock.calls.length).toBe(callsBefore);
    } finally {
      rects.mockRestore();
    }
  } finally {
    unloadSandboxDocs();
  }
});

it("updates opening context when a lazy active tab target mounts", /** Refresh the saved-open context once the active panel mounts. */ async () => {
  const { DocsProvider: SandboxProvider, useDocs } = await loadSandboxDocs();
  try {
    navigation.pathname = "/tasks";
    window.history.replaceState(null, "", "/tasks?section=sandboxes&tab=triggers");
    localStorage.setItem("ge.docs.open", "true");
    const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
    try {
      /** Show the current opening target beside the competing controls. */
      function LazyWorkspace() {
        const docs = useDocs();
        return <><span data-testid="context-target">{docs.contextTarget ?? "none"}</span><div data-docs-target="tasks-custom-benchmarks" tabIndex={-1}>Competing control</div></>;
      }
      const view = render(<SandboxProvider><LazyWorkspace /></SandboxProvider>);
      expect(screen.getByTestId("context-target")).not.toHaveTextContent("sandboxes-triggers");
      view.rerender(<SandboxProvider><LazyWorkspace /><section data-docs-target="sandboxes-triggers" tabIndex={-1}>Triggers panel</section></SandboxProvider>);
      await waitFor(/** Wait for the mounted panel to replace the fallback context. */ () => expect(screen.getByTestId("context-target")).toHaveTextContent("sandboxes-triggers"));
    } finally {
      rects.mockRestore();
    }
  } finally {
    unloadSandboxDocs();
  }
});

it("keeps the active section target when the Docs modal makes the workspace inert", /** Ignore the modal workspace's own inert state when opening context. */ async () => {
  const { DocsProvider: SandboxProvider, useDocs } = await loadSandboxDocs();
  try {
    navigation.pathname = "/tasks";
    window.history.replaceState(null, "", "/tasks?section=sandboxes&tab=triggers");
    const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
    try {
      /** Mirror the narrow DocsDock marking its app workspace inert while open. */
      function NarrowWorkspace() {
        const docs = useDocs();
        return (
          <div data-docs-workspace data-docs-target="tasks" inert={docs.open ? true : undefined}>
            <span data-testid="context-target">{docs.contextTarget ?? "none"}</span>
            <button onClick={/** Open the documentation modal. */ () => docs.setOpen(true)}>Docs</button>
            <section data-docs-target="sandboxes-triggers" tabIndex={-1}>Triggers panel</section>
          </div>
        );
      }
      render(<SandboxProvider><NarrowWorkspace /></SandboxProvider>);
      fireEvent.click(screen.getByText("Docs"));
      expect(screen.getByTestId("context-target")).toHaveTextContent("sandboxes-triggers");
    } finally {
      rects.mockRestore();
    }
  } finally {
    unloadSandboxDocs();
  }
});

const visibilityMutations = [
  ["hidden on the target", /** Hide the active panel itself. */ (panel: HTMLElement) => { panel.hidden = true; }],
  ["inert on an ancestor", /** Make the active panel's wrapper inert. */ (panel: HTMLElement) => { panel.parentElement!.setAttribute("inert", ""); }],
  ["aria-hidden on the target", /** Hide the active panel from the accessibility tree. */ (panel: HTMLElement) => { panel.setAttribute("aria-hidden", "true"); }],
] as const;

it.each(visibilityMutations)("refreshes opening context after %s", /** Recompute the opening context when the active target becomes hidden. */ async (_name, hide) => {
  const { DocsProvider: SandboxProvider, useDocs } = await loadSandboxDocs();
  try {
    navigation.pathname = "/tasks";
    window.history.replaceState(null, "", "/tasks?section=sandboxes&tab=triggers");
    localStorage.setItem("ge.docs.open", "true");
    const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
    try {
      /** Render a competing control beside the active target in its own wrapper. */
      function VisibilityWorkspace() {
        const docs = useDocs();
        return <><span data-testid="context-target">{docs.contextTarget ?? "none"}</span><div data-docs-target="tasks-custom-benchmarks" tabIndex={-1}>Competing control</div><div><section data-docs-target="sandboxes-triggers" tabIndex={-1}>Triggers panel</section></div></>;
      }
      render(<SandboxProvider><VisibilityWorkspace /></SandboxProvider>);
      await waitFor(/** Wait for the active panel to supply the opening context. */ () => expect(screen.getByTestId("context-target")).toHaveTextContent("sandboxes-triggers"));
      await act(/** Apply the visibility mutation. */ async () => { hide(screen.getByText("Triggers panel")); });
      await waitFor(/** Wait for the observer to choose the visible fallback. */ () => expect(screen.getByTestId("context-target")).toHaveTextContent("tasks-custom-benchmarks"));
    } finally {
      rects.mockRestore();
    }
  } finally {
    unloadSandboxDocs();
  }
});

it("refreshes opening context when the active target is removed", /** Recompute the opening context after the active panel unmounts. */ async () => {
  const { DocsProvider: SandboxProvider, useDocs } = await loadSandboxDocs();
  try {
    navigation.pathname = "/tasks";
    window.history.replaceState(null, "", "/tasks?section=sandboxes&tab=triggers");
    localStorage.setItem("ge.docs.open", "true");
    const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
    try {
      /** Mount the active target only while requested. */
      function RemovalWorkspace({ active = true }: { active?: boolean }) {
        const docs = useDocs();
        return <><span data-testid="context-target">{docs.contextTarget ?? "none"}</span><div data-docs-target="tasks-custom-benchmarks" tabIndex={-1}>Competing control</div>{active ? <section data-docs-target="sandboxes-triggers" tabIndex={-1}>Triggers panel</section> : null}</>;
      }
      const view = render(<SandboxProvider><RemovalWorkspace /></SandboxProvider>);
      await waitFor(/** Wait for the active panel to supply the opening context. */ () => expect(screen.getByTestId("context-target")).toHaveTextContent("sandboxes-triggers"));
      view.rerender(<SandboxProvider><RemovalWorkspace active={false} /></SandboxProvider>);
      await waitFor(/** Wait for the observer to choose the visible fallback. */ () => expect(screen.getByTestId("context-target")).toHaveTextContent("tasks-custom-benchmarks"));
    } finally {
      rects.mockRestore();
    }
  } finally {
    unloadSandboxDocs();
  }
});

it("switches the real reader from an automatic fallback when the active panel mounts", /** Keep the lazy observer active after an automatic opening-context selection. */ async () => {
  const { DocsProvider: SandboxProvider, useDocs } = await loadSandboxDocs();
  try {
    const { DocsReader } = await import("../components/docs/docs-reader");
    navigation.pathname = "/tasks";
    window.history.replaceState(null, "", "/tasks?section=sandboxes&tab=triggers");
    localStorage.setItem("ge.docs.open", "true");
    const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
    try {
      const tasksSummary = readerSummary("tasks", "Hub", [{ key: "tasks-custom-benchmarks", block_id: "tasks-custom" }]);
      const sandboxSummary = readerSummary("sandboxes", "Agent Control Plane", [{ key: "sandboxes-triggers", block_id: "sandboxes-trig-head" }]);
      reader.pages.mockResolvedValue({ items: [tasksSummary, sandboxSummary], total: 2, offset: 0, limit: 100 });
      reader.page.mockImplementation(/** Read either guide's blocks. */ async (slug: string) => slug === "tasks" ? { ...tasksSummary, blocks: [] } : { ...sandboxSummary, blocks: [] });
      /** Render the selected guide and expose its slug beside the opening context. */
      function ReaderWorkspace() {
        const docs = useDocs();
        return <><span data-testid="context-target">{docs.contextTarget ?? "none"}</span><span data-testid="selected-slug">{docs.selectedSlug ?? "none"}</span><div data-docs-target="tasks-custom-benchmarks" tabIndex={-1}>Fallback panel</div><DocsReader slug={docs.selectedSlug} /></>;
      }
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const view = render(<QueryClientProvider client={client}><SandboxProvider><ReaderWorkspace /></SandboxProvider></QueryClientProvider>);
      await waitFor(/** Wait for the fallback opening guide to be selected automatically. */ () => expect(screen.getByTestId("selected-slug")).toHaveTextContent("tasks"));
      view.rerender(
        <QueryClientProvider client={client}>
          <SandboxProvider>
            <ReaderWorkspace />
            <section data-docs-target="sandboxes-triggers" tabIndex={-1}>Triggers panel</section>
          </SandboxProvider>
        </QueryClientProvider>,
      );
      await waitFor(/** Wait for the mounted active panel to replace the automatic fallback guide. */ () => expect(screen.getByTestId("selected-slug")).toHaveTextContent("sandboxes"));
    } finally {
      rects.mockRestore();
    }
  } finally {
    unloadSandboxDocs();
  }
});

it("preserves an automatic opening guide when Follow is off and the app section changes", /** Keep an automatic opening selection across app navigation while Follow is off. */ async () => {
  const { DocsProvider: SettingsProvider, useDocs } = await loadSandboxDocs();
  try {
    const { DocsReader } = await import("../components/docs/docs-reader");
    navigation.pathname = "/settings";
    window.history.replaceState(null, "", "/settings?section=api-keys");
    localStorage.setItem("ge.docs.open", "true");
    localStorage.setItem("ge.docs.follow", "false");
    const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
    try {
      const keysSummary = readerSummary("settings-credentials", "Credentials", [{ key: "settings-api-keys", block_id: "api-keys" }]);
      const profileSummary = readerSummary("credentials", "Settings", [{ key: "settings-profile", block_id: "profile" }]);
      reader.pages.mockResolvedValue({ items: [keysSummary, profileSummary], total: 2, offset: 0, limit: 100 });
      reader.page.mockImplementation(/** Read either Settings guide. */ async (slug: string) => slug === "settings-credentials" ? { ...keysSummary, blocks: [] } : { ...profileSummary, blocks: [] });
      /** Render the selected guide and both Settings section targets. */
      function SettingsWorkspace() {
        const docs = useDocs();
        return <><span data-testid="selected-slug">{docs.selectedSlug ?? "none"}</span><div data-docs-target="settings-api-keys" tabIndex={-1}>API keys</div><div data-docs-target="settings-profile" tabIndex={-1}>Profile</div><DocsReader slug={docs.selectedSlug} /></>;
      }
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const view = render(<QueryClientProvider client={client}><SettingsProvider><SettingsWorkspace /></SettingsProvider></QueryClientProvider>);
      await waitFor(/** Wait for the Settings API keys opening guide. */ () => expect(screen.getByTestId("selected-slug")).toHaveTextContent("settings-credentials"));
      navigation.pathname = "/settings";
      window.history.replaceState(null, "", "/settings?section=profile");
      view.rerender(<QueryClientProvider client={client}><SettingsProvider><SettingsWorkspace /></SettingsProvider></QueryClientProvider>);
      await act(/** Flush the app navigation effects. */ async () => { await Promise.resolve(); await Promise.resolve(); });
      expect(screen.getByTestId("selected-slug")).toHaveTextContent("settings-credentials");
    } finally {
      rects.mockRestore();
    }
  } finally {
    unloadSandboxDocs();
  }
});

it.each([true, false])("keeps the explicit guide while the active tab target follows only with Follow %s", /** Follow the focused active target only when Follow is enabled. */ async (follow) => {
  const { DocsProvider: SandboxProvider, useDocs } = await loadSandboxDocs();
  try {
    navigation.pathname = "/tasks";
    window.history.replaceState(null, "", "/tasks?section=sandboxes&tab=triggers&docs=results&docsBlock=score");
    localStorage.setItem("ge.docs.open", "true");
    localStorage.setItem("ge.docs.follow", String(follow));
    const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
    try {
      /** Expose the selected guide and opening/followed context. */
      function FollowWorkspace() {
        const docs = useDocs();
        return <><output>{docs.open ? docs.slug : "closed"}</output><span data-testid="context-target">{docs.contextTarget ?? "none"}</span><section data-docs-target="sandboxes-triggers" tabIndex={-1}>Triggers panel</section></>;
      }
      render(<SandboxProvider><FollowWorkspace /></SandboxProvider>);
      fireEvent.focusIn(screen.getByText("Triggers panel"));
      expect(screen.getByRole("status")).toHaveTextContent("results");
      expect(screen.getByTestId("context-target")).toHaveTextContent(follow ? "sandboxes-triggers" : "none");
    } finally {
      rects.mockRestore();
    }
  } finally {
    unloadSandboxDocs();
  }
});
