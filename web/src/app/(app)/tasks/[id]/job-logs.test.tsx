import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import * as api from "@/data/client";
import { JobLogs, JobLogsDisclosure } from "./job-logs";

afterEach(() => vi.restoreAllMocks());

it("shows retained pretrial failure text without a trial", async () => {
  vi.spyOn(api, "fetchJobLogs").mockResolvedValue([{ phase: "agent", path: "harbor.log",
    status: "available", content: "AGY_MODEL_EFFORT is missing", truncated: false }]);
  render(<QueryClientProvider client={new QueryClient()}><JobLogs jobId="job" terminal /></QueryClientProvider>);
  expect(await screen.findByText("AGY_MODEL_EFFORT is missing")).toBeInTheDocument();
  expect(screen.getByText("agent / harbor.log")).toBeInTheDocument();
});

it("exposes retrieval failure and a refresh control", async () => {
  vi.spyOn(api, "fetchJobLogs").mockRejectedValue(new Error("storage unavailable"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><JobLogs jobId="job" terminal /></QueryClientProvider>);
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load execution logs");
  expect(screen.getByRole("button", { name: "Refresh logs" })).toBeEnabled();
});

it("explains oversized preview refusal", async () => {
  vi.spyOn(api, "fetchJobLogs").mockResolvedValue([{
    phase: "agent", path: "harbor.log", status: "too_large", content: null, truncated: false,
  }]);
  render(<QueryClientProvider client={new QueryClient()}><JobLogs jobId="job" terminal /></QueryClientProvider>);
  expect(await screen.findByText("This log exceeds the 32 MiB preview limit.")).toBeInTheDocument();
});

it("does not fetch collapsed logs and loads them when expanded", async () => {
  const fetch = vi.spyOn(api, "fetchJobLogs").mockResolvedValue([]);
  render(<QueryClientProvider client={new QueryClient()}><JobLogsDisclosure jobId="job" terminal={false} /></QueryClientProvider>);
  expect(fetch).not.toHaveBeenCalled();
  const disclosure = screen.getByText("Execution logs").closest("details")!;
  disclosure.open = true;
  fireEvent(disclosure, new Event("toggle"));
  await waitFor(() => expect(fetch).toHaveBeenCalledOnce());
  disclosure.open = false;
  fireEvent(disclosure, new Event("toggle"));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Refresh logs" })).not.toBeInTheDocument());
});

it.each([
  ["withheld", "Subscription-run logs are withheld until capture-time credential redaction is available."],
  ["pending", "Local execution logs will be available after this run finishes."],
] as const)("explains %s previews", async (status, message) => {
  vi.spyOn(api, "fetchJobLogs").mockResolvedValue([{
    phase: "execution", path: "harbor.log", status, content: null, truncated: false,
  }]);
  render(<QueryClientProvider client={new QueryClient()}><JobLogs jobId="job" terminal /></QueryClientProvider>);
  expect(await screen.findByText(message)).toBeInTheDocument();
});

it.each([
  ["available", "pull access denied for apex-agents-env"],
  ["withheld", "Subscription-run logs are withheld until capture-time credential redaction is available."],
] as const)("opens failure diagnostics immediately for %s logs", async (status, message) => {
  vi.spyOn(api, "fetchJobLogs").mockResolvedValue([{
    phase: "execution", path: "harbor.log", status,
    content: status === "available" ? message : null, truncated: false,
  }]);
  render(<QueryClientProvider client={new QueryClient()}>
    <JobLogsDisclosure jobId="failed-job" terminal initiallyOpen />
  </QueryClientProvider>);
  expect(await screen.findByText(message)).toBeInTheDocument();
  expect(screen.getByRole("group")).toHaveAttribute("open");
});
