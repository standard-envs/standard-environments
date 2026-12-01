import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "./analyses-client";
import { useAnalysisFiles } from "./analysis-files-hooks";

/** The generation the mocked replica says the viewer's permission list last moved to. */
const list = vi.hoisted(() => ({ movedTo: undefined as number | undefined }));
vi.mock("@/lib/zero-reads", () => ({ useZeroListChange: () => list.movedTo }));

afterEach(() => { vi.restoreAllMocks(); list.movedTo = undefined; });

/** A fresh query cache per test. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{children}</QueryClientProvider>;
}

/** Show the paths the hook returns for an analysis that is ready or not. */
function Probe({ ready }: { ready: boolean }) {
  const { files } = useAnalysisFiles("alice", "a1", ready);
  return <span data-testid="files">{files ? files.map((file) => file.path).join(",") : "pending"}</span>;
}

const restFiles = [{ path: "SUMMARY.md", directory: false, sizeBytes: 3, digest: "sha256:a", mode: null }];

it("reads a ready analysis's files from REST", async () => {
  const fetch = vi.spyOn(analysesApi, "fetchAnalysisFiles").mockResolvedValue(restFiles);
  render(<Probe ready />, { wrapper });
  await waitFor(() => expect(screen.getByTestId("files")).toHaveTextContent("SUMMARY.md"));
  expect(fetch).toHaveBeenCalledWith("a1", expect.any(AbortSignal));
});

it("reads nothing while the analysis is not ready", async () => {
  const fetch = vi.spyOn(analysesApi, "fetchAnalysisFiles").mockResolvedValue(restFiles);
  render(<Probe ready={false} />, { wrapper });
  await Promise.resolve();
  expect(screen.getByTestId("files")).toHaveTextContent("pending");
  expect(fetch).not.toHaveBeenCalled();
});

it("hides the files it holds and reads them again once the viewer's permission list moves", async () => {
  let answer: ((files: typeof restFiles) => void) | undefined;
  const fetch = vi.spyOn(analysesApi, "fetchAnalysisFiles").mockResolvedValueOnce(restFiles)
    .mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
  const view = render(<Probe ready />, { wrapper });
  await waitFor(() => expect(screen.getByTestId("files")).toHaveTextContent("SUMMARY.md"));
  // The list moves after the first read: what that read returned was checked against the old list.
  await new Promise((resolve) => setTimeout(resolve, 5));
  list.movedTo = 5;
  view.rerender(<Probe ready />);
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  expect(screen.getByTestId("files")).toHaveTextContent("pending");
  await new Promise((resolve) => setTimeout(resolve, 5));
  await act(async () => { answer!([{ ...restFiles[0], path: "REPORT.md" }]); });
  await waitFor(() => expect(screen.getByTestId("files")).toHaveTextContent("REPORT.md"));
});

it("drops a read still in flight when the list moves and shows only the read asked after it", async () => {
  const answers: ((files: typeof restFiles) => void)[] = [];
  const fetch = vi.spyOn(analysesApi, "fetchAnalysisFiles").mockImplementation(() => new Promise((resolve) => { answers.push(resolve); }));
  const view = render(<Probe ready />, { wrapper });
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  list.movedTo = 5;
  view.rerender(<Probe ready />);
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  // The first read was checked against the old list, so its late answer is never shown.
  await act(async () => { answers[0](restFiles); });
  expect(screen.getByTestId("files")).toHaveTextContent("pending");
  await act(async () => { answers[1]([{ ...restFiles[0], path: "REPORT.md" }]); });
  await waitFor(() => expect(screen.getByTestId("files")).toHaveTextContent("REPORT.md"));
});
