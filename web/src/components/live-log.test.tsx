/** STA-1581: the log a task names, live and after the end, with a filter for each source. */

import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import type { AtifStep } from "@/contracts";
import * as trialStream from "@/data/trial-stream";
import type { TrialStreamEvent } from "@/data/trial-stream";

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

afterEach(() => vi.restoreAllMocks());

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

it("shows only the log's own text, whole, however the updates cut it", () => {
  const steps = [step(1, "Say hello.", "user"), step(2, LOG.slice(0, 57)), step(3, LOG.slice(57)), step(4, "Verifier started.", "system")];
  const stream = vi.spyOn(trialStream, "streamTrial");
  render(<LiveLog {...props} live={{ steps, error: null, isPending: false }} />);

  expect(shown()).toBe(
    "10:00:01  planner  says  Start with the parser.\n    It fails on an empty file." +
    "10:00:02  builder  runs  make test\n\n    2 passed" +
    "--:--:--  planner  says  Good.",
  );
  expect(filters()).toEqual(["All*", "planner", "builder"]);
  expect(stream, "the page's own stream is read, not a second one").not.toHaveBeenCalled();
});

it("masks text shaped like a credential, as the transcript does, also across two updates", () => {
  const line = `10:00:03  builder  runs  curl -H "Authorization: Bearer ${"f".repeat(40)}"\n`;
  render(<LiveLog {...props} live={{ steps: [step(1, line.slice(0, 70)), step(2, line.slice(70))], error: null, isPending: false }} />);

  expect(shown()).toBe('10:00:03  builder  runs  curl -H "Authorization: «redacted:bearer»"');
});

it("keeps one source's entries with the lines below them, and goes back to all", async () => {
  const user = userEvent.setup();
  render(<LiveLog {...props} live={{ steps: [step(1, LOG)], error: null, isPending: false }} />);

  await user.click(screen.getByRole("button", { name: "builder" }));
  expect(shown()).toBe("10:00:02  builder  runs  make test\n\n    2 passed");
  expect(filters()).toEqual(["All", "planner", "builder*"]);

  await user.click(screen.getByRole("button", { name: "All" }));
  expect(shown()).toContain("Start with the parser.");
});

it("replays an ended run's log, and its final trajectory does not replace it", async () => {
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
  render(<LiveLog {...props} trialId={TRIAL} running={false} live={{ error: null, isPending: false }} />);

  await waitFor(() => expect(shown()).toContain("Start with the parser."));
  expect(shown()).not.toContain("the final transcript");
  expect(stream).toHaveBeenCalledOnce();
  expect(stream.mock.calls[0]![0]).toBe(TRIAL);
});

it.each([
  [{ live: { error: null, isPending: true }, running: true }, "Loading the log…"],
  [{ live: { steps: [], error: null, isPending: false }, running: true }, "Waiting for the first lines."],
  [{ live: { steps: [step(1, "Say hello.", "user")], error: null, isPending: false }, running: false }, "This run streamed no log."],
])("says why there is no line yet", (state, text) => {
  render(<LiveLog {...props} {...state} />);
  expect(screen.getByRole("status")).toHaveTextContent(text);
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

it("follows the newest line until the reader scrolls up, and opens an ended log at its start", () => {
  const size = { scrollHeight: 1000, clientHeight: 200 };
  for (const [name, value] of Object.entries(size)) {
    vi.spyOn(HTMLElement.prototype, name as "scrollHeight", "get").mockReturnValue(value);
  }
  const at = (steps: AtifStep[]) => ({ steps, error: null, isPending: false });
  const { rerender, unmount } = render(<LiveLog {...props} live={at([step(1, LOG)])} />);
  const box = screen.getByTestId("live-log-text");
  expect(box.scrollTop).toBe(1000);

  box.scrollTop = 300;
  act(() => { box.dispatchEvent(new Event("scroll", { bubbles: true })); });
  rerender(<LiveLog {...props} live={at([step(1, LOG), step(2, "10:00:09  board  task  closed\n")])} />);
  expect(shown()).toContain("closed");
  expect(box.scrollTop).toBe(300);
  unmount();

  render(<LiveLog {...props} running={false} live={at([step(1, LOG)])} />);
  expect(screen.getByTestId("live-log-text").scrollTop).toBe(0);
});
