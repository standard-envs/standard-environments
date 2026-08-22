import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DraftWorkbench } from "./workbench";

const DRAFT_ID = "bc5c2804-e7c5-416f-b13f-5b6e61ef25cd";

function wrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

function workspaceResponse(
  instruction = "Edit this exact fork instruction.",
  revisionId = "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
  sequence = 1,
  isFork = true,
): Response {
  return new Response(
    JSON.stringify({
      draft: {
        draft_id: DRAFT_ID,
        base_task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
        forked_from_digest: isFork ? `sha256:${"a".repeat(64)}` : null,
        org: "acme",
        name: "my-private-fork",
        current: {
            revision_id: revisionId,
            sequence,
          manifest_digest: `sha256:${"b".repeat(64)}`,
          harbor_digest: `sha256:${"c".repeat(64)}`,
        },
        contributor_id: "dev-contributor",
        updated_at: "2026-08-22T12:00:00Z",
        state: "draft",
        submission_id: null,
      },
      parent_task_id: isFork
        ? "138920ac-ccea-4887-b7f7-d8e53cd0d2f3"
        : null,
      revision_id: revisionId,
      sequence,
      manifest_digest: `sha256:${"b".repeat(64)}`,
      harbor_digest: `sha256:${"c".repeat(64)}`,
      forked_from_digest: isFork ? `sha256:${"a".repeat(64)}` : null,
      instruction,
      task_toml: '[task]\nname = "acme/my-private-fork"\n',
      app_slugs: ["clock"],
      criteria: {
        aggregation: "weighted_mean",
        criteria: [
          {
            id: "judge-ledger",
            statement: "The ledger balances.",
            kind: "judge",
            path: "tests/ledger/rubric.toml",
            dimension: "ledger",
            function: "judge",
            config: {},
            weight: 1,
            rubric: null,
            shared: false,
          },
        ],
      },
      estimated_usd: 1.25,
      active_job_id: null,
      active_job_status: null,
      active_live_trial_ids: [],
      validity_gate: null,
    }),
    { status: 200, headers: { "content-type": "application/json" } },
  );
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("DraftWorkbench", () => {
  it("loads the coherent returned draft without unsupported criteria controls", async () => {
    const fetch = vi.fn().mockResolvedValue(workspaceResponse());
    vi.stubGlobal("fetch", fetch);

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByDisplayValue("Edit this exact fork instruction."))
      .toBeInTheDocument();
    expect(screen.queryByText("The ledger balances.")).not.toBeInTheDocument();
    expect(screen.getByText("my-private-fork")).toBeInTheDocument();
    expect(screen.getByText(/a21c4102-86f0/)).toBeInTheDocument();
    const comparisonLink = screen.getByRole("link", {
      name: "Compare with parent",
    });
    expect(comparisonLink).toHaveAttribute(
      "href",
      `/tasks/drafts/${DRAFT_ID}/compare`,
    );
    expect(comparisonLink).not.toHaveClass("button-secondary");
    expect(comparisonLink).toHaveClass("inline-flex");
    expect(fetch).toHaveBeenCalledWith(
      `http://localhost:8000/drafts/${DRAFT_ID}/workspace`,
      {
        method: "GET",
        headers: { "X-Dev-User": "dev-contributor" },
        signal: expect.any(AbortSignal),
      },
    );
  });

  it("keeps comparison opt-in and absent from a non-fork draft", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        workspaceResponse(
          "Edit a standalone draft.",
          "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
          1,
          false,
        ),
      ),
    );

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });

    expect(await screen.findByDisplayValue("Edit a standalone draft."))
      .toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Compare with parent" }),
    ).not.toBeInTheDocument();
  });

  it("renders generic unavailable and categorical storage failure without partial editor", async () => {
    const fetch = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          code: "authoring_not_found",
          detail: "private draft secret-name does not exist",
        }),
        { status: 404 },
      ),
    );
    vi.stubGlobal("fetch", fetch);

    const hidden = render(<DraftWorkbench draftId={DRAFT_ID} />, {
      wrapper: wrapper(),
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Draft is unavailable.",
    );
    expect(screen.queryByText(/secret-name/)).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    hidden.unmount();

    fetch.mockResolvedValue(
      new Response(
        JSON.stringify({
          code: "authoring_storage_unavailable",
          detail: "object store /private/path is unavailable",
        }),
        { status: 503 },
      ),
    );
    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Draft storage is unavailable. Try again.",
    );
    expect(screen.queryByText(/private\/path/)).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
  });

  it("writes the returned draft through the narrow document action", async () => {
    const nextRevision = "f9469e6b-8100-475a-b64f-132576118cc3";
    const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "PUT") {
        return new Response(
          JSON.stringify({
            draft_id: DRAFT_ID,
            base_task_id: "138920ac-ccea-4887-b7f7-d8e53cd0d2f3",
            forked_from_digest: `sha256:${"a".repeat(64)}`,
            org: "acme",
            name: "my-private-fork",
            current: {
              revision_id: nextRevision,
              sequence: 2,
              manifest_digest: `sha256:${"b".repeat(64)}`,
              harbor_digest: `sha256:${"c".repeat(64)}`,
            },
          }),
          { status: 200 },
        );
      }
      return fetch.mock.calls.length === 1
        ? workspaceResponse()
        : workspaceResponse("Updated exact instruction", nextRevision, 2);
    });
    vi.stubGlobal("fetch", fetch);
    const user = (await import("@testing-library/user-event")).default.setup();

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    const editor = await screen.findByDisplayValue(
      "Edit this exact fork instruction.",
    );
    await user.clear(editor);
    await user.type(editor, "Updated exact instruction");
    await user.tab();

    expect(
      await screen.findByDisplayValue("Updated exact instruction"),
    ).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith(
      `http://localhost:8000/drafts/${DRAFT_ID}/files/instruction.md`,
      {
        method: "PUT",
        headers: {
          "X-Dev-User": "dev-contributor",
          "content-type": "application/json",
        },
        body: JSON.stringify({
          expected_revision_id: "a21c4102-86f0-408d-b39e-00b0a4f3aa42",
          content: "Updated exact instruction",
        }),
        signal: expect.any(AbortSignal),
      },
    );
    expect(await screen.findByText(/f9469e6b-8100/)).toBeInTheDocument();
  });

  it("shows the current revision and reload or retry guidance after a stale draft write", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(workspaceResponse())
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            code: "revision_conflict",
            detail: "draft revision is stale",
            current_revision_id: "f9469e6b-8100-475a-b64f-132576118cc3",
          }),
          { status: 409 },
        ),
      );
    vi.stubGlobal("fetch", fetch);
    const user = (await import("@testing-library/user-event")).default.setup();

    render(<DraftWorkbench draftId={DRAFT_ID} />, { wrapper: wrapper() });
    const editor = await screen.findByDisplayValue(
      "Edit this exact fork instruction.",
    );
    await user.clear(editor);
    await user.type(editor, "Newer local instruction");
    await user.tab();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Revision f9469e6b-8100-475a-b64f-132576118cc3 is current. Reload, then retry your preserved edit.",
    );
    expect(editor).toHaveValue("Newer local instruction");
  });
});
