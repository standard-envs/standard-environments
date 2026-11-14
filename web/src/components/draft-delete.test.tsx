import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import * as authoringApi from "@/data/authoring-client";
import type { DraftDeletionPreview, DraftListEntry } from "@/data/authoring-client";
import { queryKeys } from "@/data/hooks";
import type { PersonName } from "@/data/person-names-client";

import { DraftCard } from "./draft-delete";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

/** A draft as `GET /drafts` lists it after the client maps it. */
const DRAFT: DraftListEntry = {
  draftId: "5f0c2a41-2b8e-4c39-9d1e-3c1f6e2a7b90",
  org: "acme",
  name: "triage",
  state: "draft",
  updatedAt: "2026-10-12T12:00:00Z",
};

/** A preview shaped like `POST /drafts/{id}/delete/preview`. */
function preview(overrides: Partial<DraftDeletionPreview> = {}): DraftDeletionPreview {
  return {
    preview_token: "draft-token",
    expires_at: "2026-10-12T12:05:00Z",
    deletable: 3,
    later: 0,
    still_running: 0,
    held_back: 0,
    revisions: 2,
    published_versions: ["acme/triage v1"],
    published_task_ids: ["5f0c1e9a-2b7d-4c3e-9a1f-6d8b2e4c7a90"],
    ...overrides,
  };
}

/** Renders one draft card under a query client the delete rereads through. */
function renderCard(
  canDelete = true,
  held = false,
  people?: ReadonlyMap<string, PersonName>,
  draft: DraftListEntry = DRAFT,
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const reread = vi.spyOn(client, "invalidateQueries");
  const deleted = vi.fn();
  render(
    <QueryClientProvider client={client}>
      <ul>
        <DraftCard draft={draft} canDelete={canDelete} onDeleted={deleted} held={held} people={people} />
      </ul>
    </QueryClientProvider>,
  );
  return { client, reread, deleted };
}

/** Opens the card's menu and picks Delete draft…. */
async function openDelete(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Actions for acme/triage" }));
  await user.click(screen.getByRole("menuitem", { name: "Delete draft…" }));
}

it("reads a personal org as the person, keeping the raw org/name on hover and in the menu label", () => {
  const people = new Map([["dev-contributor", { name: "Dev Contributor", role: "contributor" as const }]]);
  renderCard(true, false, people, { ...DRAFT, org: "dev-contributor", name: "my-first-task" });

  expect(screen.getByTitle("dev-contributor/my-first-task")).toHaveTextContent("Dev Contributor/my-first-task");
  expect(screen.getByRole("button", { name: "Actions for dev-contributor/my-first-task" })).toBeVisible();
});

it("deletes a draft from its card, naming its revisions, runs and published versions", async () => {
  vi.spyOn(authoringApi, "previewDraftDeletion").mockResolvedValueOnce(preview());
  const remove = vi.spyOn(authoringApi, "deleteDraft").mockResolvedValueOnce({
    deleted_job_ids: ["a", "b", "c"],
    failed_job_ids: [],
    remaining: 0,
    outcome: "deleted",
  });
  const user = userEvent.setup();
  const { client, reread, deleted } = renderCard();
  client.setQueryData(queryKeys.draftAuthoring(DRAFT.draftId, "dev-user"), { seeded: true });
  client.setQueryData(queryKeys.forkComparisonDraft(DRAFT.draftId, "dev-user"), { seeded: true });

  await openDelete(user);
  expect(
    await screen.findByText(/Delete acme\/triage with 2 revisions and 3 runs, and its private acme\/triage v1/),
  ).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Delete draft" }));

  expect(remove).toHaveBeenCalledWith(DRAFT.draftId, "draft-token");
  await waitFor(() => expect(reread).toHaveBeenCalledWith({ queryKey: ["drafts"] }));
  // Review (PR 895): the page drops the gone published versions from its run selection.
  expect(deleted).toHaveBeenCalledWith(["5f0c1e9a-2b7d-4c3e-9a1f-6d8b2e4c7a90"]);
  // The workbench's reads of the gone draft would answer 404, so they go.
  expect(client.getQueryData(queryKeys.draftAuthoring(DRAFT.draftId, "dev-user"))).toBeUndefined();
  expect(client.getQueryData(queryKeys.forkComparisonDraft(DRAFT.draftId, "dev-user"))).toBeUndefined();
  // Every read of one draft is keyed under its root, so the delete drops them by that prefix.
  expect(queryKeys.draftAuthoring(DRAFT.draftId, "u").slice(0, 2)).toEqual(queryKeys.draft(DRAFT.draftId));
  expect(queryKeys.forkComparisonDraft(DRAFT.draftId, "u").slice(0, 2)).toEqual(queryKeys.draft(DRAFT.draftId));
});

it("keeps the draft and says what is left when runs remain", async () => {
  vi.spyOn(authoringApi, "previewDraftDeletion").mockResolvedValueOnce(preview({ still_running: 1 }));
  vi.spyOn(authoringApi, "deleteDraft").mockResolvedValueOnce({
    deleted_job_ids: ["a"],
    failed_job_ids: [],
    remaining: 1,
    outcome: "kept",
  });
  const user = userEvent.setup();
  const { deleted } = renderCard();

  await openDelete(user);
  await user.click(await screen.findByRole("button", { name: "Delete draft" }));

  expect(await screen.findByRole("status")).toHaveTextContent(
    // Review (PR 895): the count includes live gates and quality checks, not only runs.
    "1 run or check still to remove; the draft stays until then. Delete again once they finish.",
  );
  // A kept draft keeps its published versions, so the selection keeps them too.
  expect(deleted).not.toHaveBeenCalled();
});

it("asks for a fresh preview when a confirm keeps a draft that changed meanwhile", async () => {
  vi.spyOn(authoringApi, "previewDraftDeletion").mockResolvedValueOnce(preview());
  vi.spyOn(authoringApi, "deleteDraft").mockResolvedValueOnce({
    deleted_job_ids: ["a", "b", "c"],
    failed_job_ids: [],
    remaining: 0,
    outcome: "kept",
  });
  const user = userEvent.setup();
  const { deleted } = renderCard();

  await openDelete(user);
  await user.click(await screen.findByRole("button", { name: "Delete draft" }));

  expect(await screen.findByRole("status")).toHaveTextContent(
    "The draft changed meanwhile and was kept; Delete again to preview it afresh.",
  );
  expect(deleted).not.toHaveBeenCalled();
});

it("shows a refused preview's reason beside the card", async () => {
  vi.spyOn(authoringApi, "previewDraftDeletion").mockRejectedValueOnce(
    new Error("draft acme/triage has a submission in review; withdraw it or wait for the review first"),
  );
  const user = userEvent.setup();
  renderCard();

  await openDelete(user);

  expect(await screen.findByRole("alert")).toHaveTextContent("has a submission in review");
});

it("offers no menu to someone who cannot write", () => {
  renderCard(false);

  expect(screen.queryByRole("button", { name: "Actions for acme/triage" })).toBeNull();
  expect(screen.getByRole("link", { name: /triage/ })).toHaveAttribute(
    "href",
    `/tasks/drafts/${DRAFT.draftId}`,
  );
});

it.each([
  ["a refused confirm", 409, "the draft changed; preview again"],
  ["a draft deleted from another tab", 404, "no draft of yours to delete"],
])("rereads the lists after %s, since its runs may already be gone", async (_, status, detail) => {
  vi.spyOn(authoringApi, "previewDraftDeletion").mockResolvedValueOnce(preview());
  vi.spyOn(authoringApi, "deleteDraft").mockRejectedValueOnce(
    new authoringApi.AuthoringRequestError(detail, status),
  );
  const user = userEvent.setup();
  const { reread } = renderCard();

  await openDelete(user);
  await user.click(await screen.findByRole("button", { name: "Delete draft" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(detail);
  // Review: a confirm purges runs before it re-admits the draft, so even a refusal changed them.
  expect(reread).toHaveBeenCalledWith({ queryKey: ["drafts"] });
  expect(reread).toHaveBeenCalledWith({ queryKey: ["runs"] });
});

it("holds the delete while a launch holds the selection, as task rows do", () => {
  renderCard(true, true);

  expect(screen.getByRole("button", { name: "Actions for acme/triage" })).toBeDisabled();
});
