import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as analysesApi from "./analyses-client";
import { useAnalysisFiles } from "./analysis-files-hooks";

const replica = vi.hoisted(() => ({ value: undefined as unknown }));
vi.mock("@/lib/zero-reads", () => ({ useZeroAnalysisFiles: () => replica.value }));

afterEach(() => { vi.restoreAllMocks(); replica.value = undefined; });

/** A fresh query cache per test. */
function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{children}</QueryClientProvider>;
}

/** Show the paths the hook returns. */
function Probe() {
  const { files } = useAnalysisFiles("alice", "a1", true);
  return <span data-testid="files">{files ? files.map((file) => file.path).join(",") : "pending"}</span>;
}

const restFiles = [{ path: "SUMMARY.md", directory: false, sizeBytes: 3, digest: "sha256:a", mode: null }];

it("reads the files from REST when no replica answers", async () => {
  const fetch = vi.spyOn(analysesApi, "fetchAnalysisFiles").mockResolvedValue(restFiles);
  render(<Probe />, { wrapper });
  await waitFor(() => expect(screen.getByTestId("files")).toHaveTextContent("SUMMARY.md"));
  expect(fetch).toHaveBeenCalledWith("a1", expect.any(AbortSignal));
});

it("uses a complete replica walk and never reads REST", async () => {
  const fetch = vi.spyOn(analysesApi, "fetchAnalysisFiles").mockResolvedValue(restFiles);
  replica.value = [{ path: "SUMMARY.md", digest: "sha256:a", sizeBytes: 3 }, { path: "metrics.json", digest: "sha256:b", sizeBytes: 9 }];
  render(<Probe />, { wrapper });
  expect(screen.getByTestId("files")).toHaveTextContent("SUMMARY.md,metrics.json");
  expect(fetch).not.toHaveBeenCalled();
});

it("reads REST when the replica's complete walk is empty", async () => {
  // Review (2026-10-21): a ready analysis always has files, so an empty replica walk means its
  // rows or grant have not reached the replica (or never will); it showed an empty report.
  const fetch = vi.spyOn(analysesApi, "fetchAnalysisFiles").mockResolvedValue(restFiles);
  replica.value = [];
  render(<Probe />, { wrapper });
  await waitFor(() => expect(screen.getByTestId("files")).toHaveTextContent("SUMMARY.md"));
  expect(fetch).toHaveBeenCalled();
});

it("answers a revoked replica read from a fresh REST read", async () => {
  const fetch = vi.spyOn(analysesApi, "fetchAnalysisFiles").mockResolvedValue(restFiles);
  replica.value = { zeroReadRevokedAt: Date.now() - 1 };
  render(<Probe />, { wrapper });
  await waitFor(() => expect(screen.getByTestId("files")).toHaveTextContent("SUMMARY.md"));
  expect(fetch).toHaveBeenCalled();
});
