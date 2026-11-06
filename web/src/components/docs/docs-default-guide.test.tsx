import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ApiRequestError } from "@/data/client";
import { docsPageSummarySchema, type DocsPage, type DocsPageSummary } from "@/data/docs-client";
import { DocsProvider, useDocs } from "@/lib/docs-context";
import { DocsDock } from "./docs-dock";

const requests = vi.hoisted(/** Create the pages test state. */ () => ({ pages: vi.fn(), page: vi.fn(), request: vi.fn(), push: vi.fn(), isAdmin: true, pathname: "/benchmarks" }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ usePathname: /** Return the mocked pathname. */ () => requests.pathname, useSearchParams: /** Return the mocked search params. */ () => new URLSearchParams(window.location.search), useRouter: /** Return the mocked router. */ () => ({ push: requests.push }) }));
vi.mock("next/dynamic", /** Provide the dynamic test mock. */ async () => {
  const { DocsReader } = await import("./docs-reader");
  return { default: /** Return the default guide test component. */ () => DocsReader };
});
vi.mock("@/lib/identity", /** Provide the identity test mock. */ () => ({ useIdentity: /** Return the mocked identity. */ () => ({ identity: { userId: "viewer" }, capabilities: { isAdmin: requests.isAdmin } }) }));
vi.mock("@/lib/live-events", /** Provide the live events test mock. */ () => ({ useLiveSubjects: vi.fn() }));
vi.mock("@/data/docs-client", /** Provide the docs client test mock. */ async (original) => ({ ...await original<typeof import("@/data/docs-client")>(), fetchDocsPages: requests.pages, fetchDocsPage: requests.page, docsRequest: requests.request }));

const metadata: DocsPageSummary = { id: "custom", slug: "custom-guide", title: "Custom guide", parent_id: null, position: 0, revision_id: "published", published_revision_id: "published", targets: [], updated_at: "2026-11-05T12:00:00Z" };
const guide: DocsPage = { ...metadata, blocks: [{ id: "intro", type: "paragraph", content: [{ type: "text", text: "A published custom guide." }] }] };
const clients: QueryClient[] = [];

/** Expose the normal app trigger and the selection retained while its modal reader is closed. */
function Application() {
  const docs = useDocs();
  return <><p>Working application</p><button onClick={/** Toggle the documentation dock. */ () => docs.setOpen(true)}>Open Docs</button><output data-testid="retained-passage">{docs.slug}:{docs.blockId}</output></>;
}

/** Exercise the real provider, dock and reader together with only API responses replaced. */
function openWorkspace() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  return { client, ...render(<QueryClientProvider client={client}><DocsProvider><DocsDock><Application /></DocsDock></DocsProvider></QueryClientProvider>) };
}

beforeEach(/** Reset default guide fixtures before each test. */ () => {
  vi.clearAllMocks();
  Element.prototype.scrollIntoView = vi.fn();
  requests.pathname = "/benchmarks"; requests.isAdmin = true;
  localStorage.clear(); localStorage.setItem("ge.docs.open", "true");
  window.history.replaceState(null, "", "/benchmarks");
  requests.pages.mockResolvedValue({ items: [metadata], total: 1, offset: 0, limit: 100 });
  requests.page.mockImplementation(/** Return the guide selected by its slug. */ async (slug: string) => {
    if (slug !== "custom-guide") throw new ApiRequestError("Documentation not found.", 404);
    return guide;
  });
  requests.request.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 30 });
});
afterEach(/** Release default guide fixtures after each test. */ () => { clients.splice(0).forEach(/** Clear each query client. */ (client) => client.clear()); vi.unstubAllGlobals(); });

it("opens the first published custom guide without requiring imported seed pages", /** Opens the first published custom guide without requiring imported seed pages. */ async () => {
  openWorkspace();
  expect(await screen.findByRole("heading", { name: "Custom guide" })).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByText("Working application")).toBeVisible();
  expect(requests.page.mock.calls.map(/** Read the requested guide slug. */ (call) => call[0])).toEqual(["custom-guide"]);
});

it("opens the default landing selection even when the saved dock preference is closed", /** Opens the default landing selection even when the saved dock preference is closed. */ async () => {
  localStorage.removeItem("ge.docs.open");
  window.history.replaceState(null, "", "/benchmarks?docs=");
  openWorkspace();
  expect(await screen.findByRole("heading", { name: "Custom guide" })).toBeVisible();
});

it("keeps an explicitly requested missing guide as a not-found error", /** Keeps an explicitly requested missing guide as a not-found error. */ async () => {
  window.history.replaceState(null, "", "/benchmarks?docs=missing-guide");
  openWorkspace();
  expect(await screen.findByRole("alert")).toHaveTextContent("Documentation not found.");
  expect(screen.queryByRole("heading", { name: "Custom guide" })).not.toBeInTheDocument();
});

it("follows a manually selected credentials guide to Settings when Scroll to selection is checked", /** Follows a manually selected credentials guide to Settings when Scroll to selection is checked. */ async () => {
  const credentials: DocsPageSummary = { ...metadata, id: "credentials", slug: "credentials", title: "Credentials/account setup", position: 1, targets: [{ key: "settings", block_id: "credentials-section-0" }] };
  requests.pages.mockResolvedValue({ items: [metadata, credentials], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(/** Return the guide selected by its slug. */ async (slug: string) => slug === "credentials" ? { ...credentials, blocks: [] } : guide);
  openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  fireEvent.click(screen.getByRole("checkbox", { name: "Scroll to selection" }));
  fireEvent.click(screen.getByRole("link", { name: "Credentials/account setup" }));
  await waitFor(/** Wait for navigation to the accepted draft. */ () => expect(requests.push).toHaveBeenCalledWith("/settings?docs=credentials&docsBlock="));
});

it("restores a contextual guide after Back without adding another history entry", /** Restores a contextual guide after Back without adding another history entry. */ async () => {
  const credentials: DocsPageSummary = { ...metadata, id: "credentials", slug: "credentials", title: "Credentials", position: 1, targets: [{ key: "settings", block_id: null }] };
  requests.pages.mockResolvedValue({ items: [{ ...metadata, targets: [{ key: "benchmarks", block_id: null }] }, credentials], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(/** Return the guide selected by its slug. */ async (slug: string) => slug === "credentials" ? { ...credentials, blocks: [] } : guide);
  window.history.replaceState(null, "", "/benchmarks?docs=credentials");
  openWorkspace();
  await screen.findByRole("heading", { name: "Credentials" });
  const length = window.history.length;
  window.history.replaceState(null, "", "/benchmarks");
  fireEvent.popState(window);
  await screen.findByRole("heading", { name: "Custom guide" });
  expect(window.history.length).toBe(length);
});

it("follows header app navigation to its published guide after a manual guide choice", /** Follows header app navigation to its published guide after a manual guide choice. */ async () => {
  const credentials: DocsPageSummary = { ...metadata, id: "credentials", slug: "credentials", title: "Credentials", position: 1, targets: [{ key: "settings", block_id: null }] };
  requests.pages.mockResolvedValue({ items: [{ ...metadata, targets: [{ key: "benchmarks", block_id: null }] }, credentials], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(/** Return the guide selected by its slug. */ async (slug: string) => slug === "credentials" ? { ...credentials, blocks: [] } : guide);
  const view = openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  fireEvent.click(screen.getByRole("link", { name: "Custom guide" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Scroll to selection" }));
  window.history.pushState(null, "", "/settings");
  requests.pathname = "/settings";
  view.rerender(<QueryClientProvider client={view.client}><DocsProvider><DocsDock><Application /></DocsDock></DocsProvider></QueryClientProvider>);
  expect(await screen.findByRole("heading", { name: "Credentials" })).toBeVisible();
});

it("keeps a chosen run guide when revealing the fallback app workspace focuses it", /** Keeps a chosen run guide when revealing the fallback app workspace focuses it. */ async () => {
  const run: DocsPage = { ...metadata, id: "run-guide", slug: "run-guide", title: "Starting a run", position: 1, targets: [{ key: "run-agent", block_id: "agent" }], blocks: [{ id: "agent", type: "heading", content: [{ type: "text", text: "Agent setup" }] }] };
  requests.pages.mockResolvedValue({ items: [{ ...metadata, targets: [{ key: "benchmarks", block_id: null }] }, docsPageSummarySchema.parse(run)], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(/** Return the guide selected by its slug. */ async (slug: string) => slug === "run-guide" ? run : guide);
  const view = openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  fireEvent.click(screen.getByRole("checkbox", { name: "Scroll to selection" }));
  fireEvent.click(screen.getByRole("link", { name: "Starting a run" }));
  await act(/** Flush queued React effects. */ async () => { await Promise.resolve(); });
  await waitFor(/** Wait until the initial reads finish. */ () => expect(view.client.isFetching()).toBe(0));
  expect(screen.getByRole("heading", { name: "Starting a run" })).toBeVisible();
  expect(new URL(window.location.href).searchParams.get("docs")).toBe("run-guide");
});

it("preserves a reader-selected passage across its app route reveal and follows later header navigation", /** Preserves a reader-selected passage across its app route reveal and follows later header navigation. */ async () => {
  const run: DocsPage = { ...metadata, id: "run-guide", slug: "run-guide", title: "Starting a run", position: 1, targets: [{ key: "run-agent", block_id: "agent" }], blocks: [{ id: "agent", type: "heading", content: [{ type: "text", text: "Agent setup" }] }] };
  const benchmarks: DocsPageSummary = { ...metadata, id: "benchmarks", slug: "benchmarks", title: "Benchmark library", position: 2, targets: [{ key: "benchmarks", block_id: null }] };
  requests.pages.mockResolvedValue({ items: [{ ...metadata, targets: [{ key: "tasks", block_id: null }] }, docsPageSummarySchema.parse(run), benchmarks], total: 3, offset: 0, limit: 100 });
  requests.page.mockImplementation(/** Return the guide selected by its slug. */ async (slug: string) => slug === "run-guide" ? run : slug === "benchmarks" ? { ...benchmarks, blocks: [] } : guide);
  requests.pathname = "/registry";
  window.history.replaceState(null, "", "/registry?docs=run-guide&docsBlock=agent");
  localStorage.setItem("ge.docs.follow", "true");
  const view = openWorkspace();
  await screen.findByRole("heading", { name: "Starting a run" });
  fireEvent.click(screen.getByRole("link", { name: "Agent setup" }));
  await waitFor(/** Wait for navigation to the accepted draft. */ () => expect(requests.push).toHaveBeenCalled());
  const destination = String(requests.push.mock.calls.at(-1)![0]);
  await act(/** Apply navigation inside React. */ async () => {
    window.history.pushState(null, "", destination);
    requests.pathname = "/tasks";
    view.rerender(<QueryClientProvider client={view.client}><DocsProvider><DocsDock><Application /></DocsDock></DocsProvider></QueryClientProvider>);
  });
  await waitFor(/** Wait until the initial reads finish. */ () => expect(view.client.isFetching()).toBe(0));
  expect(screen.getByRole("heading", { name: "Starting a run" })).toBeVisible();
  const url = new URL(window.location.href);
  expect(url.pathname).toBe("/tasks");
  expect(url.searchParams.get("docs")).toBe("run-guide");
  expect(url.searchParams.get("docsBlock")).toBe("agent");
  await act(/** Apply navigation inside React. */ async () => {
    window.history.pushState(null, "", "/benchmarks");
    requests.pathname = "/benchmarks";
    view.rerender(<QueryClientProvider client={view.client}><DocsProvider><DocsDock><Application /></DocsDock></DocsProvider></QueryClientProvider>);
  });
  expect(await screen.findByRole("heading", { name: "Benchmark library" })).toBeVisible();
});

it.each([
  { key: "settings", destination: "/settings", routeKey: undefined },
  { key: "run-agent", destination: "/tasks", routeKey: "tasks" },
  { key: "task-qa", destination: "/benchmarks", routeKey: "benchmarks" },
])("retains a mobile reader's chosen passage after revealing $key and reopening Docs", /** Retains a mobile reader's chosen passage after revealing $key and reopening Docs. */ async ({ key, destination, routeKey }) => {
  vi.stubGlobal("matchMedia", vi.fn(/** Supply the narrow-screen media query. */ () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })));
  const chosen: DocsPage = { ...guide, id: "chosen", slug: "chosen-guide", title: "Chosen guide", targets: [{ key, block_id: "bound" }], blocks: [{ id: "bound", type: "heading", content: [{ type: "text", text: "Bound passage" }] }, { id: "chosen", type: "heading", content: [{ type: "text", text: "Chosen passage" }] }] };
  const generic = { ...metadata, targets: routeKey ? [{ key: routeKey, block_id: null }] : [] };
  requests.pages.mockResolvedValue({ items: [generic, docsPageSummarySchema.parse(chosen)], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(/** Return the guide selected by its slug. */ async (slug: string) => slug === chosen.slug ? chosen : { ...generic, blocks: [] });
  requests.pathname = "/registry";
  window.history.replaceState(null, "", "/registry?docs=chosen-guide&docsBlock=chosen");
  localStorage.setItem("ge.docs.follow", "true");
  const view = openWorkspace();
  await screen.findByRole("heading", { name: "Chosen guide" });
  fireEvent.click(screen.getByRole("button", { name: /^Show .+ in app$/ }));
  expect(screen.queryByRole("dialog", { name: "Documentation" })).not.toBeInTheDocument();
  expect(requests.push).toHaveBeenCalledWith(destination);
  expect(window.location.search).toBe("");
  await act(/** Apply navigation inside React. */ async () => {
    window.history.pushState(null, "", destination);
    requests.pathname = destination;
    view.rerender(<QueryClientProvider client={view.client}><DocsProvider><DocsDock><Application /></DocsDock></DocsProvider></QueryClientProvider>);
  });
  fireEvent.click(screen.getByRole("button", { name: "Open Docs" }));
  await act(/** Flush queued React effects. */ async () => { await Promise.resolve(); });
  await waitFor(/** Wait until the initial reads finish. */ () => expect(view.client.isFetching()).toBe(0));
  expect(screen.getByRole("heading", { name: "Chosen guide" })).toBeVisible();
  expect(screen.getByTestId("retained-passage")).toHaveTextContent("chosen-guide:chosen");
});

it("keeps the mobile reveal guidance visible while the requested QA control is pending", /** Keeps the mobile reveal guidance visible while the requested QA control is pending. */ async () => {
  vi.stubGlobal("matchMedia", vi.fn(/** Supply the narrow-screen media query. */ () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })));
  const chosen: DocsPage = { ...guide, targets: [{ key: "task-qa", block_id: "intro" }] };
  requests.pages.mockResolvedValue({ items: [docsPageSummarySchema.parse(chosen)], total: 1, offset: 0, limit: 100 });
  requests.page.mockResolvedValue(chosen);
  openWorkspace();
  fireEvent.click(await screen.findByRole("button", { name: "Show Task QA conversation in app" }));
  expect(screen.queryByRole("dialog", { name: "Documentation" })).not.toBeInTheDocument();
  expect(screen.getByText("Choose a custom benchmark and open its Task QA conversation to see this control.")).toBeVisible();
});

it("restores the default guide and passage when Back removes the docs query", /** Restores the default guide and passage when Back removes the docs query. */ async () => {
  const second = { ...metadata, id: "second", slug: "second", title: "Second guide", position: 1 };
  requests.pages.mockResolvedValue({ items: [metadata, second], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(/** Return the guide selected by its slug. */ async (slug: string) => slug === "second" ? { ...second, blocks: [] } : guide);
  openWorkspace();
  fireEvent.click(await screen.findByRole("link", { name: "Second guide" }));
  expect(await screen.findByRole("heading", { name: "Second guide" })).toBeVisible();
  window.history.replaceState(null, "", "/benchmarks");
  fireEvent.popState(window);
  expect(await screen.findByRole("heading", { name: "Custom guide" })).toBeVisible();
  expect(screen.getByTestId("retained-passage")).toHaveTextContent("benchmarks:");
});


it("keeps an unbound published guide when following an app control", /** Ignore controls with no published documentation binding. */ async () => {
  localStorage.setItem("ge.docs.follow", "true");
  window.history.replaceState(null, "", "/benchmarks?docs=custom-guide");
  openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  const button = document.createElement("button"); button.dataset.docsTarget = "run-agent"; document.body.append(button);
  fireEvent.click(button); button.remove();
  await act(/** Flush the target-resolution effect. */ async () => { await Promise.resolve(); });
  expect(screen.getByRole("heading", { name: "Custom guide" })).toBeVisible();
  expect(requests.page.mock.calls.map(/** Read each requested slug. */ (call) => call[0])).not.toContain("starting-runs");
});

it("replaces history when following a published target", /** Verify automatic following does not insert a Back entry. */ async () => {
  const bound = { ...metadata, targets: [{ key: "run-grading", block_id: "intro" }] };
  requests.pages.mockResolvedValue({ items: [bound], total: 1, offset: 0, limit: 100 });
  requests.page.mockResolvedValue({ ...guide, ...bound });
  localStorage.setItem("ge.docs.follow", "true");
  window.history.replaceState(null, "", "/tasks/example?docs=custom-guide"); requests.pathname = "/tasks/example";
  openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  const length = window.history.length;
  const button = document.createElement("button"); button.dataset.docsTarget = "run-grading"; document.body.append(button);
  fireEvent.click(button); button.remove();
  await waitFor(/** Wait for the bound passage to be selected. */ () => expect(new URL(window.location.href).searchParams.get("docsBlock")).toBe("intro"));
  expect(window.history.length).toBe(length);
});


it("restores passage selections through browser history", /** Check Back restores the previous URL and passage. */ async () => {
  requests.page.mockResolvedValue({ ...guide, blocks: [
    { id: "first", type: "heading", content: [{ type: "text", text: "First passage" }] },
    { id: "second", type: "heading", content: [{ type: "text", text: "Second passage" }] },
  ] });
  openWorkspace();
  fireEvent.click(await screen.findByRole("link", { name: "First passage" }));
  fireEvent.click(screen.getByRole("link", { name: "Second passage" }));
  expect(new URL(window.location.href).searchParams.get("docsBlock")).toBe("second");
  window.history.back();
  await waitFor(/** Wait for the previous passage to be restored. */ () => expect(screen.getByTestId("retained-passage")).toHaveTextContent("custom-guide:first"));
  expect(new URL(window.location.href).searchParams.get("docsBlock")).toBe("first");
  expect(Element.prototype.scrollIntoView).toHaveBeenCalled();
});

it("restores a shared guide fragment as its selected passage", /** Keep the inherited browser fragment after a guide redirect. */ async () => {
  window.history.replaceState(null, "", "/benchmarks?docs=custom-guide#intro");
  openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  expect(screen.getByTestId("retained-passage")).toHaveTextContent("custom-guide:intro");
  expect(Element.prototype.scrollIntoView).toHaveBeenCalled();
});

it("cancels a followed target when following is disabled before metadata arrives", /** A late hierarchy must not override the user's decision. */ async () => {
  let finish!: (value: unknown) => void;
  requests.pages.mockImplementation(/** Delay the hierarchy response. */ () => new Promise(/** Capture the pending response. */ (resolve) => { finish = resolve; }));
  localStorage.setItem("ge.docs.follow", "true");
  window.history.replaceState(null, "", "/benchmarks?docs=custom-guide");
  const view = openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  const button = document.createElement("button"); button.dataset.docsTarget = "run-grading"; document.body.append(button);
  fireEvent.click(button); button.remove();
  fireEvent.click(screen.getByRole("checkbox", { name: "Scroll to selection" }));
  await waitFor(/** Wait for the delayed request to start. */ () => expect(requests.pages).toHaveBeenCalled());
  await act(/** Deliver a guide bound to the abandoned target. */ async () => finish({ items: [{ ...metadata, id: "other", slug: "other", targets: [{ key: "run-grading", block_id: null }] }], total: 1, offset: 0, limit: 100 }));
  await waitFor(/** Wait until the reader finishes processing metadata. */ () => expect(view.client.isFetching()).toBe(0));
  expect(new URL(window.location.href).searchParams.get("docs")).toBe("custom-guide");
  expect(screen.getByRole("heading", { name: "Custom guide" })).toBeVisible();
});

it("clears an inherited fragment when another guide is selected", /** Avoid restoring an old passage for a newly selected guide. */ async () => {
  const second = { ...metadata, id: "second", slug: "second", title: "Second guide", position: 1 };
  requests.pages.mockResolvedValue({ items: [metadata, second], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(/** Return the selected guide. */ async (slug: string) => slug === "second" ? { ...second, blocks: [] } : guide);
  window.history.replaceState(null, "", "/benchmarks?docs=custom-guide#intro");
  openWorkspace();
  fireEvent.click(await screen.findByRole("link", { name: "Second guide" }));
  await screen.findByRole("heading", { name: "Second guide" });
  expect(window.location.hash).toBe("");
});

it("keeps the selected guide in the URL after app navigation", /** Preserve the reader selection when following an app link. */ async () => {
  window.history.replaceState(null, "", "/benchmarks?docs=custom-guide&docsBlock=intro");
  const view = openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  window.history.pushState(null, "", "/settings?tab=credentials"); requests.pathname = "/settings";
  view.rerender(<QueryClientProvider client={view.client}><DocsProvider><DocsDock><Application /></DocsDock></DocsProvider></QueryClientProvider>);
  await waitFor(/** Wait until the retained selection is written. */ () => expect(new URL(window.location.href).searchParams.get("docs")).toBe("custom-guide"));
  const params = new URL(window.location.href).searchParams;
  expect(params.get("docsBlock")).toBe("intro");
  expect(params.get("tab")).toBe("credentials");
});

it("preserves a workspace fragment while selecting a guide", /** Keep the app's fragment distinct from a documentation passage. */ async () => {
  window.history.replaceState(null, "", "/benchmarks#workspace-panel");
  const view = openWorkspace();
  fireEvent.click(await screen.findByRole("link", { name: "Custom guide" }));
  expect(window.location.hash).toBe("#workspace-panel");
  expect(new URL(window.location.href).searchParams.get("docsBlock")).toBe("");
  view.unmount();
  openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  expect(screen.getByTestId("retained-passage")).toHaveTextContent("custom-guide:");
  expect(screen.getByTestId("retained-passage")).not.toHaveTextContent("workspace-panel");
});

it("selects a fragment-only article link while preserving the workspace fragment", /** Persist the clicked passage in docsBlock for reload and history. */ async () => {
  const linked: DocsPage = { ...guide, blocks: [
    { id: "intro", type: "paragraph", content: [{ type: "link", href: "#details", content: [{ type: "text", text: "Read details" }] }] },
    { id: "details", type: "heading", content: [{ type: "text", text: "Details" }] },
  ] };
  requests.page.mockResolvedValue(linked);
  window.history.replaceState(null, "", "/benchmarks?docs=custom-guide&docsBlock=intro#workspace-panel");
  openWorkspace();
  fireEvent.click(await screen.findByRole("link", { name: "Read details" }));
  await waitFor(/** Wait for the selected passage to update. */ () => expect(screen.getByTestId("retained-passage")).toHaveTextContent("custom-guide:details"));
  const url = new URL(window.location.href);
  expect(url.searchParams.get("docsBlock")).toBe("details");
  expect(url.hash).toBe("#workspace-panel");
  fireEvent.popState(window);
  await waitFor(/** Restore the same passage from its URL. */ () => expect(screen.getByTestId("retained-passage")).toHaveTextContent("custom-guide:details"));
});

it("opens the guide bound to a newly focused control when Follow is enabled", /** Follow the captured context through the real reader after reopening. */ async () => {
  const agent: DocsPageSummary = { ...metadata, id: "agent-guide", slug: "agent-guide", title: "Agent guide", targets: [{ key: "run-agent", block_id: "agent" }] };
  const grading: DocsPageSummary = { ...metadata, id: "grading-guide", slug: "grading-guide", title: "Grading guide", targets: [{ key: "run-grading", block_id: "grading" }] };
  requests.pathname = "/tasks/example";
  window.history.replaceState(null, "", "/tasks/example?docs=agent-guide&docsBlock=agent");
  localStorage.setItem("ge.docs.follow", "true");
  requests.pages.mockResolvedValue({ items: [agent, grading], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(/** Return the requested bound guide. */ async (slug: string) => ({ ...(slug === "grading-guide" ? grading : agent), blocks: [] }));
  const rects = vi.spyOn(Element.prototype, "getClientRects").mockReturnValue([{ width: 10, height: 10 }] as unknown as DOMRectList);
  const control = document.createElement("button"); control.dataset.docsTarget = "run-grading"; document.body.append(control);
  try {
    openWorkspace();
    await screen.findByRole("heading", { name: "Agent guide" });
    fireEvent.click(screen.getByRole("button", { name: "Close documentation" }));
    fireEvent.focusIn(control);
    fireEvent.click(screen.getByRole("button", { name: "Open Docs" }));
    expect(await screen.findByRole("heading", { name: "Grading guide" })).toBeVisible();
    expect(new URL(window.location.href).searchParams.get("docsBlock")).toBe("grading");
  } finally { control.remove(); rects.mockRestore(); }
});
