import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { TraceBody } from "@/components/trace-body";
import { trialReviewLayout } from "@/data/layouts";
import { ModuleHost } from "@/modules/host";

const TRIAL = "36af7554-ad7d-4141-b9bb-d31b12933aa0";
const TRACE = { name: "agent/agent1/trajectory.json", kind: "agent-trajectory" } as const;

/** Answer the trace's prepared transcript, one step a page; `refuse` fails the reads while it returns true. */
function stubDisplay(messages: readonly string[], refuse: () => boolean = () => false) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://test");
    if (refuse()) return new Response(null, { status: 500 });
    if (!url.pathname.endsWith("/chunks")) {
      return Response.json({
        state: "ready", revision: "r1", chunk_count: messages.length, total_bytes: 90, reason: null,
        metadata: { schema_version: "ATIF-v1.7", agent: { name: "claude-code", model_name: "claude-opus-5-5" }, step_count: messages.length },
      });
    }
    const index = Number(url.searchParams.get("offset"));
    return Response.json({
      state: "ready", revision: "r1", next_offset: index + 1 < messages.length ? index + 1 : null,
      chunks: [{
        chunk_index: index, step_index: index, part_index: 0, part_count: 1,
        content: JSON.stringify({ step_id: index + 1, source: "agent", message: messages[index] }),
      }],
    });
  }));
}

/** Open the trace in the transcript viewer, as the trial page does. */
function renderTrace() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <TraceBody trialId={TRIAL} devUserId="dev-contributor" row={TRACE} runStatus="complete">
        {(transcript) => (
          <ModuleHost layout={trialReviewLayout} slot="transcript" resources={{ transcript }} actions={{}}
            capabilities={{ canWrite: false, canReview: false, isAdmin: false, isOwner: false }} />
        )}
      </TraceBody>
    </QueryClientProvider>,
  );
}

afterEach(() => vi.unstubAllGlobals());

it("offers the rest of a long transcript and shows it when asked", async () => {
  stubDisplay(["The first page.", "The second page."]);
  renderTrace();
  expect(await screen.findByText("The first page.")).toBeVisible();
  expect(screen.getByText(/1 of 2 recorded steps loaded/)).toBeVisible();
  expect(screen.queryByText("The second page.")).toBeNull();

  await userEvent.click(screen.getByRole("button", { name: "Load more steps" }));
  expect(await screen.findByText("The second page.")).toBeVisible();
  expect(screen.queryByText(/recorded steps loaded/)).toBeNull();
});

it("says that a transcript could not be read and reads it on Retry", async () => {
  let refused = true;
  stubDisplay(["The only page."], () => refused);
  renderTrace();
  const retry = await screen.findByRole("button", { name: "Retry transcript" });
  expect(screen.getByRole("alert")).toHaveTextContent("Trajectory read failed (500).");

  refused = false;
  await userEvent.click(retry);
  expect(await screen.findByText("The only page.")).toBeVisible();
});
