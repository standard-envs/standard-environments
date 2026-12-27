/** STA-1581: the log a task names, live and after the end, with a filter for each source. */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render as draw, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement, ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { AtifStep } from "@/contracts";
import * as trialStream from "@/data/trial-stream";
import type { TrialStreamEvent } from "@/data/trial-stream";
import { sizeWatcher } from "@/lib/follow-end.test-support";

import { LiveLog, logEntries } from "./live-log";

const LIVE = "7db115b0-5575-4d8a-a6f1-dd2481988ceb:hello__abc1234";
const TRIAL = "e0500b01-e52e-4635-934f-c329c85a432c";
const LOG = [
  "10:00:01  planner  says  Start with the parser.",
  "    It fails on an empty file.",
  "10:00:02  builder  runs  make test",
  "",
  "    2 passed",
  "--:--:--  planner  says  Good.",
  "",
].join("\n");

/** One streamed step of the run's agent phase, or of the grader. */
const step = (id: number, message: string, source: AtifStep["source"] = "agent"): AtifStep =>
  ({ step_id: id, source, message });
const shown = () => screen.getByTestId("live-log-text").textContent;
const filters = () => within(screen.getByRole("group", { name: "Show lines from" })).getAllByRole("button")
  .map((button) => `${button.textContent}${button.getAttribute("aria-pressed") === "true" ? "*" : ""}`);
const props = { trialId: LIVE, devUserId: "dev", running: true, cancel: null };
/** Stream *steps* and stay open, as a running run does; the answer sends more of them. */
function streaming(...steps: AtifStep[]) {
  let send: ((event: TrialStreamEvent) => void | Promise<void>) | undefined;
  const more = async (...next: AtifStep[]) => {
    for (const data of next) await send!({ type: "step", id: data.step_id, data });
  };
  const stream = vi.spyOn(trialStream, "streamTrial").mockImplementation(async (_reference, onEvent) => {
    send = onEvent;
    await more(...steps);
    return new Promise(() => undefined);
  });
  return { stream, more };
}

/** Draw *ui* over a query cache of its own. */
function render(ui: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return draw(ui, { wrapper: ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> });
}

const ROW: trialStream.TrialTrace = {
  name: "live/combined.log", kind: "task-log", mediaType: "text/plain", sizeBytes: LOG.length, modifiedAt: null, truncated: false,
};
/** A stored trial whose list has *rows* and whose log reads as *text*. */
function stored(rows: readonly trialStream.TrialTrace[], text: string | null = LOG) {
  return {
    list: vi.spyOn(trialStream, "fetchTrialTraces").mockResolvedValue(rows),
    read: vi.spyOn(trialStream, "fetchTrialTrace").mockResolvedValue(text === null ? null : { ...ROW, text }),
  };
}

// A stored trial has no log file, unless a test says so.
beforeEach(() => { stored([]); });
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("gives an entry every line below it that opens with no time", () => {
  expect(logEntries(LOG)).toEqual([
    { head: "10:00:01  ", source: "planner", rest: "  says  Start with the parser.\n    It fails on an empty file." },
    { head: "10:00:02  ", source: "builder", rest: "  runs  make test\n\n    2 passed" },
    { head: "--:--:--  ", source: "planner", rest: "  says  Good." },
  ]);
  expect(logEntries("")).toEqual([]);
  expect(logEntries("no time here\n2026-12-24T10:00:01Z  board  opened\n")).toEqual([
    { head: "", source: null, rest: "no time here" },
    { head: "2026-12-24T10:00:01Z  ", source: "board", rest: "  opened" },
  ]);
});

it("reads the date and time other logs open with, and takes a log with no times line by line", () => {
  expect(logEntries("2026-12-24 10:00:01,250 INFO started\n[10:00:02] worker-1 done\n")).toEqual([
    { head: "2026-12-24 10:00:01,250 ", source: "INFO", rest: " started" },
    { head: "[10:00:02] ", source: "worker-1", rest: " done" },
  ]);
  expect(logEntries("compiling\n\nok 12 tests\n")).toEqual([
    { head: "", source: null, rest: "compiling" },
    { head: "", source: null, rest: "" },
    { head: "", source: null, rest: "ok 12 tests" },
  ]);
});

// 2026-12-24 (local review): 60,000 characters of `00:` took 0.6 s to read, 300,000 took 19 s.
it("reads one long line of times and no spaces at once", () => {
  const line = "00:".repeat(100_000);
  expect(logEntries(line)).toEqual([{ head: "", source: null, rest: line }]);
}, 1000);

it("shows only the log's own text, whole, however the updates cut it", async () => {
  const steps = [step(1, "Say hello.", "user"), step(2, LOG.slice(0, 57)), step(3, LOG.slice(57)), step(4, "Verifier started.", "system")];
  const { stream } = streaming(...steps);
  render(<LiveLog {...props} />);

  await waitFor(() => expect(shown()).toBe(
    "10:00:01  planner  says  Start with the parser.\n    It fails on an empty file." +
    "10:00:02  builder  runs  make test\n\n    2 passed" +
    "--:--:--  planner  says  Good.",
  ));
  expect(filters()).toEqual(["All*", "planner", "builder"]);
  expect(stream.mock.calls.map(([reference]) => reference)).toEqual([LIVE]);
});

it("masks text shaped like a credential, as the transcript does, also across two updates", async () => {
  const line = `10:00:03  builder  runs  curl -H "Authorization: Bearer ${"f".repeat(40)}"\n`;
  streaming(step(1, line.slice(0, 70)), step(2, line.slice(70)));
  render(<LiveLog {...props} />);

  await waitFor(() => expect(shown()).toBe('10:00:03  builder  runs  curl -H "Authorization: «redacted:bearer»"'));
});

// 2026-12-26 (PR 4823): laying out all of a 50 MB log froze the page for 4 to 6 s; this way it takes 1 to 1.5 s.
it("lets the browser skip the layout of a long log's blocks, except the two a following reader stands on", async () => {
  const lines = Array.from({ length: 350 }, (_, at) => `10:00:01  planner  says  line ${at}`);
  streaming(step(1, `${lines.join("\n")}\n`));
  render(<LiveLog {...props} />);

  await waitFor(() => expect(shown()).toBe(lines.join("")));
  expect([...screen.getByTestId("live-log-text").children].map((block) => block.classList.contains("[content-visibility:auto]")))
    .toEqual([true, true, false, false]);
});

it("keeps one source's entries with the lines below them, and goes back to all", async () => {
  const user = userEvent.setup();
  streaming(step(1, LOG));
  render(<LiveLog {...props} />);

  await user.click(await screen.findByRole("button", { name: "builder" }));
  expect(shown()).toBe("10:00:02  builder  runs  make test\n\n    2 passed");
  expect(filters()).toEqual(["All", "planner", "builder*"]);

  await user.click(screen.getByRole("button", { name: "All" }));
  expect(shown()).toContain("Start with the parser.");
});

it("reads an ended run's log from its stored file, from the first line, and opens no stream", async () => {
  const user = userEvent.setup();
  const { stream } = streaming(step(1, "10:00:01  other  says  The replay.\n"));
  const { list, read } = stored([{ ...ROW, name: "agent/x.json", kind: "agent-trajectory" }, ROW]);
  const onText = vi.fn();
  render(<LiveLog {...props} trialId={TRIAL} running={false} onText={onText} />);

  await waitFor(() => expect(shown()).toContain("Start with the parser."));
  expect(filters()).toEqual(["All*", "planner", "builder"]);
  expect(screen.getByRole("region", { name: "Combined log" })).toBeInTheDocument();
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.queryByRole("button", { name: "Show the whole log" })).toBeNull();
  expect(list).toHaveBeenCalledWith(TRIAL, { outputs: false });
  expect(read).toHaveBeenCalledWith(TRIAL, "live/combined.log", expect.anything(), { taskLog: true });
  expect(stream).not.toHaveBeenCalled();
  expect(onText).toHaveBeenCalled();

  const download = vi.spyOn(trialStream, "fetchTrialTraceDownload").mockRejectedValue(new Error("offline"));
  await user.click(screen.getByRole("button", { name: "download" }));
  expect(download).toHaveBeenCalledWith(TRIAL, "live/combined.log", undefined, { taskLog: true });
  expect(await screen.findByRole("button", { name: "download failed" })).toBeInTheDocument();
});

it("opens a log past one read with its last part, and shows all of it only when the reader asks", async () => {
  const user = userEvent.setup();
  const { read } = stored([ROW]);
  read.mockResolvedValue({ ...ROW, truncated: true, text: "arser.\n10:00:02  builder  runs  make test\n" });
  const whole = vi.spyOn(trialStream, "fetchTrialTraceDownload").mockRejectedValueOnce(new Error("HTTP 503"))
    .mockResolvedValue({ filename: "x", blob: { text: async () => LOG } as Blob });
  render(<LiveLog {...props} trialId={TRIAL} running={false} />);

  expect(await screen.findByText("Showing the last 4 MiB. Download for the complete file.")).toBeInTheDocument();
  expect(shown()).toBe("arser.10:00:02  builder  runs  make test");
  expect(whole).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "builder" }));
  await user.click(screen.getByRole("button", { name: "Show the whole log" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the log: HTTP 503");
  expect(shown()).toBe("10:00:02  builder  runs  make test");

  const box = screen.getByTestId("live-log-text");
  box.scrollTop = 500;
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(filters()).toEqual(["All", "planner", "builder*"]));
  expect(box.scrollTop).toBe(0);
  expect(whole).toHaveBeenLastCalledWith(TRIAL, "live/combined.log", expect.anything(), { taskLog: true });
  await user.click(screen.getByRole("button", { name: "All" }));
  expect(shown()).toContain("Start with the parser.");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText(/Showing the last/)).toBeNull();
  expect(screen.queryByRole("button", { name: "Show the whole log" })).toBeNull();
});

it("masks a stored log as it masks a live one", async () => {
  stored([ROW], `10:00:03  builder  runs  curl -H "Authorization: Bearer ${"f".repeat(40)}"\n`);
  render(<LiveLog {...props} trialId={TRIAL} running={false} />);
  await waitFor(() => expect(shown()).toBe('10:00:03  builder  runs  curl -H "Authorization: «redacted:bearer»"'));
});

it("says that a stored log could not be read, and reads it on Retry", async () => {
  const user = userEvent.setup();
  const { read } = stored([ROW]);
  read.mockRejectedValueOnce(new Error("HTTP 503"));
  render(<LiveLog {...props} trialId={TRIAL} running={false} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the log: HTTP 503");
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(shown()).toContain("Start with the parser."));
  expect(screen.queryByRole("alert")).toBeNull();
});

it("says that the file list could not be read, opens no stream for it, and reads the log on Retry", async () => {
  const user = userEvent.setup();
  const { stream } = streaming(step(1, "10:00:01  other  says  The replay.\n"));
  const { list } = stored([ROW]);
  list.mockRejectedValueOnce(new Error("HTTP 503"));
  const onEmpty = vi.fn();
  render(<LiveLog {...props} trialId={TRIAL} running={false} onEmpty={onEmpty} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the log: HTTP 503");
  expect(stream).not.toHaveBeenCalled();
  expect(onEmpty).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(shown()).toContain("Start with the parser."));
  expect(screen.queryByRole("alert")).toBeNull();
});

it.each([["ends without a line", true, 1], ["has a line", false, 0], ["is lost", null, 0]] as const)(
  "tells the page that a log is empty only when its stream %s", async (_what, empty, calls) => {
    const stream = vi.spyOn(trialStream, "streamTrial").mockImplementation(async (_reference, onEvent) => {
      if (empty === null) throw new trialStream.TrialStreamError("Trial stream request failed with HTTP 404", 404, false);
      if (!empty) await onEvent({ type: "step", id: 1, data: step(1, LOG) });
      await onEvent({ type: "failed", data: { state: "failed", trial_id: TRIAL } } as TrialStreamEvent);
    });
    const onEmpty = vi.fn();
    render(<LiveLog {...props} trialId={TRIAL} running={false} onEmpty={onEmpty} />);
    await (empty === null ? screen.findByRole("alert") : waitFor(() => expect(empty ? screen.getByRole("status").textContent : shown())
      .toContain(empty ? "This run streamed no log." : "Good.")));
    // The text can show before the run's end is read, so the count is taken once the stream is through.
    await act(() => stream.mock.results[0]!.value.catch(() => undefined));
    await waitFor(() => expect(onEmpty).toHaveBeenCalledTimes(calls));
  },
);

it("keeps an open stream when the run ends, though the trial stored its log", async () => {
  const { stream, more } = streaming(step(1, LOG));
  const { list } = stored([ROW], "10:00:01  planner  says  The file.\n");
  const { rerender } = render(<LiveLog {...props} />);
  await waitFor(() => expect(shown()).toContain("Good."));
  const box = screen.getByTestId("live-log-text");
  rerender(<LiveLog {...props} trialId={TRIAL} running={false} />);
  await act(() => more(step(2, "10:00:09  board  task  closed\n")));
  await waitFor(() => expect(shown()).toContain("closed"));
  expect(screen.getByTestId("live-log-text")).toBe(box);
  expect(stream).toHaveBeenCalledOnce();
  expect(list).not.toHaveBeenCalled();
});

it("replays an ended run's log when none is stored, and its final trajectory does not replace it", async () => {
  const stream = vi.spyOn(trialStream, "streamTrial").mockImplementation(async (_reference, onEvent) => {
    const send = (event: TrialStreamEvent) => onEvent(event);
    await send({ type: "step", id: 1, data: step(1, LOG) });
    await send({
      type: "cancelled",
      data: {
        state: "cancelled", trial_id: TRIAL,
        trajectory: { schema_version: "ATIF-v1.7", agent: { name: "claude-code" }, steps: [step(1, "the final transcript")] },
      },
    } as TrialStreamEvent);
  });
  render(<LiveLog {...props} trialId={TRIAL} running={false} />);

  await waitFor(() => expect(shown()).toContain("Start with the parser."));
  expect(shown()).not.toContain("the final transcript");
  expect(stream).toHaveBeenCalledOnce();
  expect(stream.mock.calls[0]![0]).toBe(TRIAL);
});

it.each([
  [[], true, "Loading the log…"],
  [[step(1, "Say hello.", "user")], true, "Waiting for the first lines."],
  [[step(1, "Say hello.", "user")], false, "This run streamed no log."],
] as const)("says why there is no line yet", async (steps, running, text) => {
  streaming(...steps);
  render(<LiveLog {...props} running={running} />);
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(text));
  expect(screen.queryByRole("button")).toBeNull();
});

it("says that the stream paused, and that a log could not be read", async () => {
  let send: ((event: TrialStreamEvent) => void | Promise<void>) | undefined;
  vi.spyOn(trialStream, "streamTrial").mockImplementationOnce((_reference, onEvent) => {
    send = onEvent;
    return new Promise(() => undefined);
  }).mockRejectedValue(new trialStream.TrialStreamError("Trial stream request failed with HTTP 404", 404, false));
  const { unmount } = render(<LiveLog {...props} />);
  await act(async () => {
    await send!({ type: "step", id: 1, data: step(1, LOG) });
    await send!({ type: "degraded", data: { stream_ref: LIVE, trial_name: "hello__abc1234", agent_name: "x", model_name: null, state: "degraded", last_step_id: 1, trial_id: null, detail: "live view paused; full text when the run ends" } } as TrialStreamEvent);
  });
  expect(screen.getByRole("status")).toHaveTextContent("live view paused; full text when the run ends");
  expect(shown()).toContain("Start with the parser.");
  unmount();

  render(<LiveLog {...props} trialId={TRIAL} running={false} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the live log: Trial stream request failed with HTTP 404");
});

it.each(["state", "step"])("keeps the degraded preview visible through a %s update", async (update) => {
  vi.useFakeTimers();
  try {
    const { stream, more } = streaming();
    render(<LiveLog {...props} />);
    const send = stream.mock.calls[0]![1];
    const paused: trialStream.LiveTrialState = {
      stream_ref: LIVE, trial_name: "hello__abc1234", agent_name: "team-harness", model_name: null,
      state: "degraded", last_step_id: 2, detail: "live preview paused", live_tier: "raw",
      estimated_cost_usd: null, total_tokens: null, trial_id: null,
    };
    const line = "10:00:01  lead  checkpoint ok";
    await act(async () => {
      await more(step(1, line + "\n"), step(2, line + "\n"));
      await send({ type: "state", data: paused });
      await send({ type: "degraded", data: paused });
    });
    expect(screen.getByRole("status")).toHaveTextContent("live preview paused");
    if (update === "state") {
      await act(async () => send({ type: "state", data: { ...paused, detail: "waiting for output" } }));
      expect(shown()).toBe(line + line);
      expect(screen.getByRole("status")).toHaveTextContent("waiting for output");
    } else {
      await act(() => more(step(3, "10:00:08  lead  more\n")));
      await act(async () => vi.advanceTimersByTimeAsync(50));
      expect(shown()).toBe(line + line + "10:00:08  lead  more");
      expect(screen.getByRole("status")).toHaveTextContent("live preview paused");
    }
    await act(async () => send({
      type: "state", data: { ...paused, state: "running", detail: null, last_step_id: update === "step" ? 3 : 2 },
    }));
    expect(screen.queryByRole("status")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it("moves on to a new live reference of the same run, and keeps its stream when the trial is stored", async () => {
  const next = `${LIVE.split(":")[0]}:hello__def5678`;
  const stream = vi.spyOn(trialStream, "streamTrial").mockImplementation(async (reference, onEvent) => {
    await onEvent({ type: "step", id: 1, data: step(1, `10:00:01  planner  says  ${reference}\n`) });
    return new Promise(() => undefined);
  });
  const { rerender } = render(<LiveLog {...props} />);
  await waitFor(() => expect(shown()).toBe(`10:00:01  planner  says  ${LIVE}`));

  rerender(<LiveLog {...props} trialId={next} />);
  await waitFor(() => expect(shown()).toBe(`10:00:01  planner  says  ${next}`));
  rerender(<LiveLog {...props} trialId={TRIAL} running={false} />);
  expect(shown()).toBe(`10:00:01  planner  says  ${next}`);
  expect(stream.mock.calls.map(([reference]) => reference)).toEqual([LIVE, next]);
});

it("reads the stored trial's log when the live one could not be read", async () => {
  vi.spyOn(trialStream, "streamTrial").mockImplementation(async (reference, onEvent) => {
    if (reference === LIVE) throw new trialStream.TrialStreamError("Trial stream request failed with HTTP 404", 404, false);
    await onEvent({ type: "step", id: 1, data: step(1, LOG) });
    return new Promise(() => undefined);
  });
  const { rerender } = render(<LiveLog {...props} />);
  await screen.findByRole("alert");
  rerender(<LiveLog {...props} trialId={TRIAL} running={false} />);
  await waitFor(() => expect(shown()).toContain("Start with the parser."));
  expect(screen.queryByRole("alert")).toBeNull();
});

it("reads the stored trial's whole log when the live stream was lost after some text", async () => {
  vi.spyOn(trialStream, "streamTrial").mockImplementation(async (reference, onEvent) => {
    await onEvent({ type: "step", id: 1, data: step(1, reference === LIVE ? LOG.slice(0, 57) : LOG) });
    if (reference === LIVE) throw new trialStream.TrialStreamError("Trial stream request failed with HTTP 404", 404, false);
    return new Promise(() => undefined);
  });
  const { rerender } = render(<LiveLog {...props} />);
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("HTTP 404"));
  expect(shown()).toContain("Start with the parser.");

  rerender(<LiveLog {...props} trialId={TRIAL} running={false} />);
  await waitFor(() => expect(shown()).toContain("Good."));
  expect(screen.queryByRole("status")).toBeNull();
});

it("reads the stored trial's whole log when a paused live stream was then lost", async () => {
  let lose: ((error: Error) => void) | undefined;
  vi.spyOn(trialStream, "streamTrial").mockImplementation(async (reference, onEvent) => {
    await onEvent({ type: "step", id: 1, data: step(1, reference === LIVE ? LOG.slice(0, 57) : LOG) });
    if (reference !== LIVE) return new Promise(() => undefined);
    await onEvent({ type: "degraded", data: { stream_ref: LIVE, trial_name: "hello__abc1234", agent_name: "x", model_name: null, state: "degraded", last_step_id: 1, trial_id: null, detail: "live view paused; full text when the run ends" } } as TrialStreamEvent);
    return new Promise((_resolve, reject) => { lose = reject; });
  });
  const { rerender } = render(<LiveLog {...props} />);
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("live view paused"));
  await act(async () => lose!(new trialStream.TrialStreamError("Trial stream request failed with HTTP 404", 404, false)));

  rerender(<LiveLog {...props} trialId={TRIAL} running={false} />);
  await waitFor(() => expect(shown()).toContain("Good."));
  expect(screen.queryByRole("status")).toBeNull();
});

it("shows every source of a new live reference, whatever was picked on the one before it", async () => {
  const user = userEvent.setup();
  const next = `${LIVE.split(":")[0]}:hello__def5678`;
  vi.spyOn(trialStream, "streamTrial").mockImplementation(async (reference, onEvent) => {
    await onEvent({ type: "step", id: 1, data: step(1, `10:00:01  ${reference === LIVE ? "planner" : "builder"}  says  Hi.\n`) });
    return new Promise(() => undefined);
  });
  const { rerender } = render(<LiveLog {...props} />);
  await user.click(await screen.findByRole("button", { name: "planner" }));

  rerender(<LiveLog {...props} trialId={next} />);
  await screen.findByRole("button", { name: "builder" });
  expect(filters()).toEqual(["All*", "builder"]);
  expect(shown()).toBe("10:00:01  builder  says  Hi.");
});

it("follows the newest line until the reader scrolls up, and opens an ended log at its start", async () => {
  const size = { scrollHeight: 1000, clientHeight: 200 };
  for (const [name, value] of Object.entries(size)) {
    vi.spyOn(HTMLElement.prototype, name as "scrollHeight", "get").mockReturnValue(value);
  }
  const { more } = streaming(step(1, LOG));
  const { unmount } = render(<LiveLog {...props} />);
  const box = screen.getByTestId("live-log-text");
  await waitFor(() => expect(shown()).toContain("Good."));
  expect(box.scrollTop).toBe(1000);

  box.scrollTop = 300;
  act(() => { box.dispatchEvent(new Event("scroll", { bubbles: true })); });
  await act(() => more(step(2, "10:00:09  board  task  closed\n")));
  await waitFor(() => expect(shown()).toContain("closed"));
  expect(box.scrollTop).toBe(300);
  unmount();

  render(<LiveLog {...props} running={false} />);
  await waitFor(() => expect(shown()).toContain("Good."));
  expect(screen.getByTestId("live-log-text").scrollTop).toBe(0);
});

/** A running log of 1000 px in a 200 px box, at its newest line, with each scroll made as a browser would. */
async function openAtEnd() {
  const size = { scrollHeight: 1000, clientHeight: 200 };
  for (const name of ["scrollHeight", "clientHeight"] as const) {
    vi.spyOn(HTMLElement.prototype, name as "scrollHeight", "get").mockImplementation(() => size[name]);
  }
  const { more } = streaming(step(1, LOG));
  render(<LiveLog {...props} />);
  const box = screen.getByTestId("live-log-text");
  await waitFor(() => expect(shown()).toContain("Good."));
  /** The view is at *top* and the page reads that scroll. */
  const scrolled = (top: number) => act(() => { box.scrollTop = top; fireEvent.scroll(box); });
  /** One more line lands. */
  const line = async (id: number, text: string) => {
    await act(() => more(step(id, `10:00:${id}  board  ${text}\n`)));
    await waitFor(() => expect(shown()).toContain(text));
  };
  return { box, size, scrolled, line };
}

it("stays at the newest line when its box gets shorter", async () => {
  const resized = sizeWatcher();
  const { box, size, scrolled } = await openAtEnd();
  scrolled(800);
  size.clientHeight = 150;
  resized(box);
  expect(box.scrollTop).toBe(1000);
});

it("leaves a reader who scrolled up where they are when its box gets shorter", async () => {
  const resized = sizeWatcher();
  const { box, size, scrolled } = await openAtEnd();
  scrolled(800);
  scrolled(300);
  size.clientHeight = 150;
  resized(box);
  expect(box.scrollTop).toBe(300);
});

it("keeps following when new lines land before the scroll of its last write is read", async () => {
  const { box, size, scrolled, line } = await openAtEnd();
  scrolled(800);
  size.scrollHeight = 1200;
  scrolled(800);
  await line(2, "task closed");
  expect(box.scrollTop).toBe(1200);
});

it("stops following at a small scroll up, and starts again only at the end", async () => {
  const { box, size, scrolled, line } = await openAtEnd();
  scrolled(800);
  scrolled(750);
  await line(2, "task closed");
  expect(box.scrollTop).toBe(750);
  scrolled(760);
  await line(3, "still here");
  expect(box.scrollTop).toBe(760);
  scrolled(800);
  size.scrollHeight = 1100;
  await line(4, "the last");
  expect(box.scrollTop).toBe(1100);
});

it("stops at a scroll up made before the scroll of its last write is read", async () => {
  const { box, size, scrolled, line } = await openAtEnd();
  scrolled(800);
  size.scrollHeight = 1200;
  await line(2, "task closed");
  scrolled(900);
  await line(3, "still here");
  expect(box.scrollTop).toBe(900);
});
