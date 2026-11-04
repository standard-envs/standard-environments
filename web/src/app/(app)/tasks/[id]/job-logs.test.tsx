import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import * as api from "@/data/client";
import { JobLogs } from "@/components/job-logs";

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

it.each([
  ["withheld", "Subscription-run logs are withheld until capture-time credential redaction is available."],
  ["pending", "Waiting for the first log lines; this refreshes when the job moves, or use Refresh logs."],
] as const)("explains %s previews", async (status, message) => {
  vi.spyOn(api, "fetchJobLogs").mockResolvedValue([{
    phase: "execution", path: "harbor.log", status, content: null, truncated: false,
  }]);
  render(<QueryClientProvider client={new QueryClient()}><JobLogs jobId="job" terminal /></QueryClientProvider>);
  expect(await screen.findByText(message)).toBeInTheDocument();
});


it("does not show stale availability text alongside a failed refresh", async () => {
  vi.spyOn(api, "fetchJobLogs").mockResolvedValueOnce([{
    phase: "execution", path: "harbor.log", status: "withheld", content: null, truncated: false,
  }]).mockRejectedValue(new Error("busy"));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><JobLogs jobId="job" terminal /></QueryClientProvider>);
  expect(await screen.findByText(/Subscription-run logs are withheld/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Refresh logs" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load execution logs");
  expect(screen.queryByText(/Subscription-run logs are withheld/)).not.toBeInTheDocument();
});


it("marks a log that is still being written as streaming", async () => {
  vi.spyOn(api, "fetchJobLogs").mockResolvedValue([{
    phase: "agent", path: "harbor.log", status: "available", content: "vm boot\n",
    truncated: false, streaming: true,
  }]);
  render(<QueryClientProvider client={new QueryClient()}><JobLogs jobId="job" terminal={false} /></QueryClientProvider>);
  expect(await screen.findByText("vm boot")).toBeInTheDocument();
  expect(screen.getByText("streaming")).toBeInTheDocument();
});
