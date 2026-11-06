import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ApiRequestError } from "@/data/client";
import { type DocsPage, type DocsPageSummary } from "@/data/docs-client";
import { DocsProvider, useDocs } from "@/lib/docs-context";
import { DocsDock } from "./docs-dock";

const requests = vi.hoisted(/** Create the pages test state. */ () => ({ pages: vi.fn(), page: vi.fn(), request: vi.fn(), push: vi.fn(), pathname: "/benchmarks" }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ usePathname: /** Return the mocked pathname. */ () => requests.pathname, useSearchParams: /** Return the mocked search params. */ () => new URLSearchParams(window.location.search), useRouter: /** Return the mocked router. */ () => ({ push: requests.push }) }));
vi.mock("next/dynamic", /** Load the reader without Next dynamic rendering. */ async () => {
  const { DocsReader } = await import("./docs-reader");
  return { default: /** Return the real reader to the dock. */ () => DocsReader };
});
vi.mock("@/lib/identity", /** Provide the identity test mock. */ () => ({ useIdentity: /** Return the mocked identity. */ () => ({ identity: { userId: "viewer" }, capabilities: { isAdmin: false } }) }));
vi.mock("@/lib/live-events", /** Provide the live events test mock. */ () => ({ useLiveSubjects: vi.fn() }));
vi.mock("@/data/docs-client", /** Provide the docs client test mock. */ async (original) => ({ ...await original<typeof import("@/data/docs-client")>(), fetchDocsPages: requests.pages, fetchDocsPage: requests.page, docsRequest: requests.request }));

const metadata: DocsPageSummary = { id: "custom", slug: "custom-guide", title: "Custom guide", parent_id: null, position: 0, revision_id: "published", published_revision_id: "published", targets: [], updated_at: "2026-11-05T12:00:00Z" };
const guide: DocsPage = { ...metadata, blocks: [{ id: "intro", type: "paragraph", content: [{ type: "text", text: "A published custom guide." }] }] };
const clients: QueryClient[] = [];

/** Expose the normal app trigger and the selection retained while its modal reader is closed. */
function Application() {
  const docs = useDocs();
  return <><p>Working application</p><button onClick={/** Open the documentation dock. */ () => docs.setOpen(true)}>Open Docs</button><output data-testid="retained-passage">{docs.slug}:{docs.blockId}</output></>;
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
  requests.pathname = "/benchmarks";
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
  expect(screen.getByTestId("retained-passage")).toHaveTextContent("getting-started:");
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
