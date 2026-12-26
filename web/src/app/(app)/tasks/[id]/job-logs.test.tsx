import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import * as api from "@/data/client";
import { JobLogs } from "@/components/job-logs";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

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
  ["pending", "Waiting for the first log lines. Refresh logs asks again."],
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

/** One read of a log that is still being written. */
const running = (content: string) => [{
  phase: "agent", path: "harbor.log", status: "available" as const, content, truncated: false, streaming: true,
}];

/** Mount a running job's log under the tab's live stream, once its first text is shown. */
async function mountRunning(): Promise<void> {
  installFakeEventSource();
  const { Wrapper } = liveWrapper();
  render(<JobLogs jobId="job" terminal={false} />, { wrapper: Wrapper });
  await screen.findByText("line 1");
  await waitFor(() => expect(streamSubjects()).toEqual(["job:job", "job_log:job"]));
  await act(async () => { markReady(); });
}

it("shows new lines when the run's log moves, though the job itself did not", async () => {
  const read = vi.spyOn(api, "fetchJobLogs").mockResolvedValue(running("line 1"));
  await mountRunning();
  read.mockResolvedValue(running("line 1 and 2"));
  await act(async () => { emitChange(["job_log:job"]); });
  expect(await screen.findByText("line 1 and 2")).toBeInTheDocument();
});

it("reads once more after the read in flight, however often the log moved during it", async () => {
  const read = vi.spyOn(api, "fetchJobLogs").mockResolvedValue(running("line 1"));
  await mountRunning();
  await waitFor(() => expect(screen.getByRole("button", { name: "Refresh logs" })).toBeEnabled());
  read.mockClear();
  const answers: Array<(logs: ReturnType<typeof running>) => void> = [];
  read.mockImplementation(() => new Promise((resolve) => { answers.push(resolve); }));
  await act(async () => { emitChange(["job_log:job"]); });
  expect(read).toHaveBeenCalledTimes(1);
  for (let n = 0; n < 5; n += 1) await act(async () => { emitChange(["job_log:job"]); });
  expect(read).toHaveBeenCalledTimes(1);
  await act(async () => { answers[0]!(running("line 2")); });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
  await act(async () => { answers[1]!(running("line 7")); });
  expect(await screen.findByText("line 7")).toBeInTheDocument();
  expect(read).toHaveBeenCalledTimes(2);
});

it("keeps the log's text on the page when one re-read fails", async () => {
  const read = vi.spyOn(api, "fetchJobLogs").mockResolvedValue(running("line 1"));
  await mountRunning();
  read.mockRejectedValue(new Error("storage unavailable"));
  await act(async () => { emitChange(["job_log:job"]); });
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load execution logs");
  expect(screen.getByText("line 1")).toBeInTheDocument();
});

it("keeps a running log at its newest line until the reader scrolls up", async () => {
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(900);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(300);
  const read = vi.spyOn(api, "fetchJobLogs").mockResolvedValue(running("line 1"));
  await mountRunning();
  const box = screen.getByText("line 1");
  expect(box.scrollTop).toBe(900);
  box.scrollTop = 100;
  fireEvent.scroll(box);
  read.mockResolvedValue(running("line 2"));
  await act(async () => { emitChange(["job_log:job"]); });
  expect(await screen.findByText("line 2")).toBe(box);
  expect(box.scrollTop).toBe(100);
  box.scrollTop = 600;
  fireEvent.scroll(box);
  read.mockResolvedValue(running("line 3"));
  await act(async () => { emitChange(["job_log:job"]); });
  expect(await screen.findByText("line 3")).toBe(box);
  expect(box.scrollTop).toBe(900);
});

it("keeps following when new text lands before the scroll of its last write is read", async () => {
  let height = 900;
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(() => height);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(300);
  const read = vi.spyOn(api, "fetchJobLogs").mockResolvedValue(running("line 1"));
  await mountRunning();
  const box = screen.getByText("line 1");
  box.scrollTop = 600;
  fireEvent.scroll(box);
  height = 1100;
  fireEvent.scroll(box);
  read.mockResolvedValue(running("line 2"));
  await act(async () => { emitChange(["job_log:job"]); });
  expect(await screen.findByText("line 2")).toBe(box);
  expect(box.scrollTop).toBe(1100);
});

/** A running job's log on screen, then the run ends with the read of its retained log still unanswered. */
async function endRun(scrollTop: number) {
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(900);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(300);
  const read = vi.spyOn(api, "fetchJobLogs").mockResolvedValue(running("line 1"));
  installFakeEventSource();
  const { Wrapper } = liveWrapper();
  const { rerender } = render(<JobLogs jobId="job" terminal={false} />, { wrapper: Wrapper });
  const box = await screen.findByText("line 1");
  box.scrollTop = scrollTop;
  fireEvent.scroll(box);
  let answer: (logs: ReturnType<typeof running>) => void = () => {};
  read.mockImplementation(/** Hold the ended run's read open. */ () => new Promise((resolve) => { answer = resolve; }));
  rerender(<JobLogs jobId="job" terminal />);
  /** Answer the retained log's read. */
  const retained = (content: string) => act(async () => { answer(running(content)); });
  return { box, retained, rerender };
}

it.each([
  ["a reader who scrolled up", 100, 100],
  ["a reader at the end", 600, 900],
])("keeps the log on screen for %s while the ended run's log is read", async (_reader, from, to) => {
  const { box, retained } = await endRun(from);
  expect(screen.getByText("line 1")).toBe(box);
  expect(screen.queryByText("Loading retained logs…")).not.toBeInTheDocument();
  await retained("line 2");
  expect(await screen.findByText("line 2")).toBe(box);
  expect(box.scrollTop).toBe(to);
});

it("does not show one job's log while another job's is read", async () => {
  const { rerender } = await endRun(100);
  rerender(<JobLogs jobId="other" terminal />);
  expect(screen.queryByText("line 1")).not.toBeInTheDocument();
  expect(screen.getByText("Loading retained logs…")).toBeInTheDocument();
});
