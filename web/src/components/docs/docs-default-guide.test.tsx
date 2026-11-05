import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ApiRequestError } from "@/data/client";
import type { DocsPage, DocsPageSummary } from "@/data/docs-client";
import { DocsProvider } from "@/lib/docs-context";
import { DocsDock } from "./docs-dock";

const requests = vi.hoisted(() => ({ pages: vi.fn(), page: vi.fn(), request: vi.fn(), push: vi.fn(), pathname: "/benchmarks" }));
vi.mock("next/navigation", () => ({ usePathname: () => requests.pathname, useSearchParams: () => new URLSearchParams(window.location.search), useRouter: () => ({ push: requests.push }) }));
vi.mock("next/dynamic", async () => {
  const { DocsReader } = await import("./docs-reader");
  return { default: () => DocsReader };
});
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "viewer" }, capabilities: { isAdmin: false } }) }));
vi.mock("@/lib/live-events", () => ({ useLiveSubjects: vi.fn() }));
vi.mock("@/data/docs-client", async (original) => ({ ...await original<typeof import("@/data/docs-client")>(), fetchDocsPages: requests.pages, fetchDocsPage: requests.page, docsRequest: requests.request }));

const metadata: DocsPageSummary = { id: "custom", slug: "custom-guide", title: "Custom guide", parent_id: null, position: 0, revision_id: "published", published_revision_id: "published", targets: [], updated_at: "2026-11-05T12:00:00Z" };
const guide: DocsPage = { ...metadata, blocks: [{ id: "intro", type: "paragraph", content: [{ type: "text", text: "A published custom guide." }] }] };
const clients: QueryClient[] = [];

/** Exercise the real provider, dock and reader together with only API responses replaced. */
function openWorkspace() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  return { client, ...render(<QueryClientProvider client={client}><DocsProvider><DocsDock><p>Working application</p></DocsDock></DocsProvider></QueryClientProvider>) };
}

beforeEach(() => {
  vi.clearAllMocks();
  requests.pathname = "/benchmarks";
  localStorage.clear(); localStorage.setItem("ge.docs.open", "true");
  window.history.replaceState(null, "", "/benchmarks");
  requests.pages.mockResolvedValue({ items: [metadata], total: 1, offset: 0, limit: 100 });
  requests.page.mockImplementation(async (slug: string) => {
    if (slug !== "custom-guide") throw new ApiRequestError("Documentation not found.", 404);
    return guide;
  });
  requests.request.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 30 });
});
afterEach(() => { clients.splice(0).forEach((client) => client.clear()); });

it("opens the first published custom guide without requiring imported seed pages", async () => {
  openWorkspace();
  expect(await screen.findByRole("heading", { name: "Custom guide" })).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByText("Working application")).toBeVisible();
  expect(requests.page.mock.calls.map((call) => call[0])).toEqual(["custom-guide"]);
});

it("opens the default landing selection even when the saved dock preference is closed", async () => {
  localStorage.removeItem("ge.docs.open");
  window.history.replaceState(null, "", "/benchmarks?docs=");
  openWorkspace();
  expect(await screen.findByRole("heading", { name: "Custom guide" })).toBeVisible();
});

it("keeps an explicitly requested missing guide as a not-found error", async () => {
  window.history.replaceState(null, "", "/benchmarks?docs=missing-guide");
  openWorkspace();
  expect(await screen.findByRole("alert")).toHaveTextContent("Documentation not found.");
  expect(screen.queryByRole("heading", { name: "Custom guide" })).not.toBeInTheDocument();
});

it("follows a manually selected credentials guide to Settings when Scroll to selection is checked", async () => {
  const credentials: DocsPageSummary = { ...metadata, id: "credentials", slug: "credentials", title: "Credentials/account setup", position: 1, targets: [{ key: "settings", block_id: "credentials-section-0" }] };
  requests.pages.mockResolvedValue({ items: [metadata, credentials], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(async (slug: string) => slug === "credentials" ? { ...credentials, blocks: [] } : guide);
  openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  fireEvent.click(screen.getByRole("checkbox", { name: "Scroll to selection" }));
  fireEvent.click(screen.getByRole("link", { name: "Credentials/account setup" }));
  await waitFor(() => expect(requests.push).toHaveBeenCalledWith("/settings"));
});

it("restores a contextual guide after Back without adding another history entry", async () => {
  const credentials: DocsPageSummary = { ...metadata, id: "credentials", slug: "credentials", title: "Credentials", position: 1, targets: [{ key: "settings", block_id: null }] };
  requests.pages.mockResolvedValue({ items: [{ ...metadata, targets: [{ key: "benchmarks", block_id: null }] }, credentials], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(async (slug: string) => slug === "credentials" ? { ...credentials, blocks: [] } : guide);
  window.history.replaceState(null, "", "/benchmarks?docs=credentials");
  openWorkspace();
  await screen.findByRole("heading", { name: "Credentials" });
  const length = window.history.length;
  window.history.replaceState(null, "", "/benchmarks");
  fireEvent.popState(window);
  await screen.findByRole("heading", { name: "Custom guide" });
  expect(window.history.length).toBe(length);
});

it("follows header app navigation to its published guide after a manual guide choice", async () => {
  const credentials: DocsPageSummary = { ...metadata, id: "credentials", slug: "credentials", title: "Credentials", position: 1, targets: [{ key: "settings", block_id: null }] };
  requests.pages.mockResolvedValue({ items: [{ ...metadata, targets: [{ key: "benchmarks", block_id: null }] }, credentials], total: 2, offset: 0, limit: 100 });
  requests.page.mockImplementation(async (slug: string) => slug === "credentials" ? { ...credentials, blocks: [] } : guide);
  const view = openWorkspace();
  await screen.findByRole("heading", { name: "Custom guide" });
  fireEvent.click(screen.getByRole("link", { name: "Custom guide" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Scroll to selection" }));
  window.history.pushState(null, "", "/settings");
  requests.pathname = "/settings";
  view.rerender(<QueryClientProvider client={view.client}><DocsProvider><DocsDock><p>Working application</p></DocsDock></DocsProvider></QueryClientProvider>);
  expect(await screen.findByRole("heading", { name: "Credentials" })).toBeVisible();
});
