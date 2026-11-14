import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { emitChange, installFakeEventSource, LiveQueryProvider, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { DocsFeedbackQueue, DocsProposals } from "./docs-feedback";
import type { DocsProposal } from "./docs-discussions-client";

const state = vi.hoisted(/** Create the request test state. */ () => ({ admin: true, request: vi.fn(), items: [] as DocsProposal[] }));
vi.mock("@/lib/identity", /** Provide the identity test mock. */ () => ({ useIdentity: /** Return the mocked identity. */ () => ({ identity: { userId: "viewer" }, capabilities: { isAdmin: state.admin } }) }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({ useRouter: /** Return the mocked router. */ () => ({ push: vi.fn() }) }));
vi.mock("@/data/docs-client", /** Provide the docs client test mock. */ async (original) => ({ ...await original<typeof import("@/data/docs-client")>(), docsRequest: state.request }));

/** Match the persisted proposal envelope, with its draft-only source kept on the server. */
function proposal(text: string): DocsProposal {
  return { id: "proposal", page_id: "page", base_revision_id: "draft-revision", kind: "replace", target_block_id: "section",
    blocks: [{ id: "section", type: "paragraph", content: [{ type: "text", text }] }], title: null, slug: null, parent_id: null,
    position: 0, status: "pending", created_at: "2026-11-05T12:00:00Z", author_id: "other", author_name: "Sam", accepted_revision_id: null, decision_note: null, decided_by: null, decided_by_name: null, decided_at: null };
}

const clients: QueryClient[] = [];

/** Mount the production live-event provider around the proposal query. */
async function openProposals(queue = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  render(<LiveQueryProvider client={client}>{queue ? <DocsFeedbackQueue pages={[]} /> : <DocsProposals />}</LiveQueryProvider>);
  await screen.findByText("No pending suggestions.");
  await waitFor(/** Wait until the stream subscribes to documentation. */ () => expect(streamSubjects()).toContain("docs"));
  await act(/** Confirm the stream listens to its subjects. */ async () => markReady());
  await waitFor(/** Wait until the initial reads finish. */ () => expect(client.isFetching()).toBe(0));
  return client;
}

beforeEach(/** Reset feedback live fixtures before each test. */ () => {
  vi.clearAllMocks(); state.admin = true; state.items = [];
  installFakeEventSource();
  state.request.mockImplementation(/** Return the current proposal list for live updates. */ async (path: string) => ({ items: path.startsWith("/proposals") ? state.items : [], total: path.startsWith("/proposals") ? state.items.length : 0, offset: 0, limit: 30 }));
});
afterEach(/** Release feedback live fixtures after each test. */ () => { clients.splice(0).forEach(/** Clear each query client. */ (client) => client.clear()); vi.unstubAllGlobals(); });

describe("proposal live updates", /** Group proposal live updates checks. */ () => {
  it("refreshes the operator queue when another operator adds a private draft proposal", /** Refreshes the operator queue when another operator adds a private draft proposal. */ async () => {
    await openProposals(true);
    state.items = [proposal("New private suggestion")];
    await act(/** Emit a private draft change. */ async () => emitChange(["docs_drafts"]));
    fireEvent.click(await screen.findByRole("button", { name: "Show suggested content" }));
    expect(await screen.findByText("New private suggestion")).toBeVisible();
    expect(streamSubjects()).toEqual(["docs", "docs_drafts"]);
  });

  it("keeps readers on public events while refreshing public suggestions", /** Keeps readers on public events while refreshing public suggestions. */ async () => {
    state.admin = false;
    await openProposals();
    expect(streamSubjects()).toEqual(["docs"]);
    const reads = state.request.mock.calls.length;
    await act(/** Emit a private draft change. */ async () => emitChange(["docs_drafts"]));
    expect(state.request).toHaveBeenCalledTimes(reads);
    state.items = [proposal("New public suggestion")];
    await act(/** Emit a published documentation change. */ async () => emitChange(["docs"]));
    fireEvent.click(await screen.findByRole("button", { name: "Show suggested content" }));
    expect(await screen.findByText("New public suggestion")).toBeVisible();
  });

  it("names the deciding operator and time for a reviewed suggestion, never their account id", /** Names the decider by name and time, never by account id. */ async () => {
    await openProposals();
    state.items = [{ ...proposal("Reviewed change"), status: "rejected", decided_by: "operator-id", decided_by_name: "Alex", decided_at: "2026-11-05T12:00:00Z" }];
    fireEvent.change(screen.getByLabelText("Status"), { target: { value: "rejected" } });
    const line = await screen.findByText(/^Decided by Alex/);
    expect(line).toHaveTextContent(new Date("2026-11-05T12:00:00Z").toLocaleString());
    expect(line).not.toHaveTextContent("operator-id");
  });

  it("reads Unnamed for an author and a decider who saved no name, never their account id", /** People with no saved name read Unnamed. */ async () => {
    await openProposals();
    state.items = [{ ...proposal("Reviewed change"), status: "rejected", author_name: null, decided_by: "operator-id", decided_by_name: null, decided_at: "2026-11-05T12:00:00Z" }];
    fireEvent.change(screen.getByLabelText("Status"), { target: { value: "rejected" } });
    const line = await screen.findByText(/^Decided by Unnamed/);
    expect(line).not.toHaveTextContent("operator-id");
    expect(screen.getByText("Unnamed")).toBeVisible();
    expect(screen.queryByText("Contributor")).toBeNull();
  });

});
