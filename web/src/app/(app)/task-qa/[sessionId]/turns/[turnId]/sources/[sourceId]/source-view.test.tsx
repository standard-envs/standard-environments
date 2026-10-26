import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { qaRequest } from "@/data/task-qa-client";
import { QaSourceView } from "./source-view";

vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "owner" } }) }));
vi.mock("@/data/task-qa-client", () => ({ qaRequest: vi.fn() }));

it("keeps file pagination bound to the cited turn and displays its immutable identity", async () => {
  const source = { path: "steps/review/instruction.md", revision_id: "frozen-revision", manifest_digest: "manifest", digest: "file-digest", job_id: "executed-job" };
  vi.mocked(qaRequest).mockResolvedValueOnce({ source, content: "first part ", next_offset: 24000 }).mockResolvedValueOnce({ source, content: "second part", next_offset: null });
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><QaSourceView sessionId="session" turnId="turn" sourceId="source" /></QueryClientProvider>);
  expect(await screen.findByText("frozen-revision")).toBeInTheDocument();
  expect(screen.getByText("steps/review/instruction.md")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Load more of this file" }));
  expect(await screen.findByText("first part second part")).toBeInTheDocument();
  expect(qaRequest).toHaveBeenLastCalledWith("/sessions/session/turns/turn/sources/source?offset=24000", "GET", undefined, expect.any(AbortSignal));
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
});

it("owns its scroll container because the app shell clips overflow", /** Verify the cited-file view scrolls inside the clipped shell. */ async () => {
  vi.mocked(qaRequest).mockResolvedValueOnce({ source: { path: "a.md", digest: "d" }, content: "x", next_offset: null });
  const { container } = render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><QaSourceView sessionId="session" turnId="turn" sourceId="source" /></QueryClientProvider>);
  await screen.findByText("a.md");
  expect(container.firstElementChild).toHaveClass("h-full", "overflow-auto");
});
