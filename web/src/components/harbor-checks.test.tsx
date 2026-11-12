import { QueryClient } from "@tanstack/react-query";
import { act, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { harborChecksKey, type HarborChecksSubject, useHarborChecks } from "@/data/harbor-checks";
import { queryKeys } from "@/data/hooks";
import { emitChange, installFakeEventSource, LiveQueryProvider, streamSubjects } from "@/lib/live-events.test-support";

import { HarborChecks } from "./harbor-checks";

const TASK_ID = "5b0124fe-84cb-4bab-b04c-9d633545aaed";
const NOP_TRIAL = "0f1e2d3c-4b5a-4968-8777-a6b5c4d3e2f1";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

type Passed = boolean | null;

/** The five lines as `ge_core.harbor_checks.line_items` writes them. */
function lines(results: readonly [Passed, string][]) {
  const steps = [["nop", "No-op"], ["oracle", "Oracle"], ["analyze", "Analyze"], ["check", "Check"], ["lint", "Lint"]];
  return steps.map(([step, label], index) => ({
    number: index + 1,
    step,
    label,
    passed: results[index][0],
    result: results[index][1],
  }));
}

const PENDING = lines([[null, "pending"], [null, "pending"], [null, "pending"], [null, "pending"], [null, "pending"]]);
const LINT_FAILED = lines([[true, "0.00"], [true, "1.00"], [true, "2 trials, none flagged"], [true, "11/11"], [false, "2 findings"]]);
const ALL_PASSED = lines([[true, "0.00"], [true, "1.00"], [true, "2 trials, none flagged"], [true, "11/11"], [true, "no findings"]]);

/** The API's card for one state; a run is attached unless the version was never checked.
 *  A viewer who may run has a saved pick unless *hasPick* says otherwise. */
function card(state: string, canRun: boolean, runLines = PENDING, recordedAt: string | null = null, hasPick = canRun, refusal: string | null = null) {
  return {
    state,
    can_run: canRun,
    has_pick: hasPick,
    refusal: refusal ?? (canRun && !hasPick ? "choose your own CLI, model and credential in Settings, Plugins" : null),
    estimated_usd: 0.75,
    run: state === "none" ? null : {
      job_id: "c2b8e2d4-1f7a-4bb2-9a63-2b58f4c3e9a1",
      digest: `sha256:${"a".repeat(64)}`,
      agent: "claude-code",
      model: "claude-sonnet-4-6",
      harbor_version: "0.25.0",
      job_status: recordedAt ? "succeeded" : "running",
      created_at: "2026-11-11T10:00:00Z",
      recorded_at: recordedAt,
      lines: runLines,
      report: recordedAt ? {
        version: 1,
        steps: {
          analyze: {
            status: "ran",
            results: [
              { trial_name: "sha256-2e74__UMmw", agent: "nop", summary: "the agent did nothing", checks: {} },
              { trial_name: "sha256-2e74__gone", agent: null, summary: "no config", checks: {} },
            ],
          },
          check: { status: "ran", checks: { verifiable: { outcome: "pass", explanation: "the tests read the output" } } },
          lint: {
            status: "ran",
            findings: [
              { rule: "root-agent", path: "task.toml", message: "the agent runs as root", line: 3, column: 1 },
              { rule: "unpinned-image", path: "environment/Dockerfile", message: "pin the base image", line: null, column: null },
            ],
          },
        },
      } : null,
      nop_trial_id: recordedAt ? NOP_TRIAL : null,
      oracle_trial_id: null,
    },
  };
}

/** Answer GETs with each card in turn (the last repeats) and POSTs with `pressed`. */
function serve(reads: readonly unknown[], pressed?: unknown) {
  let read = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    expect(String(input)).toMatch(new RegExp(`/tasks/${TASK_ID}/harbor-checks$`));
    const body = init?.method === "POST" ? pressed : reads[Math.min(read++, reads.length - 1)];
    return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

/** Render a task's Harbor checks with an isolated query cache and fake live events. */
function renderChecks() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  installFakeEventSource();
  render(
    <LiveQueryProvider client={client}>
      <HarborChecks devUserId="dev-contributor" subject={{ kind: "task", id: TASK_ID }} />
    </LiveQueryProvider>,
  );
  return client;
}

describe("HarborChecks", () => {
  it("offers the press on a version never checked, then shows the run going", async () => {
    const fetch = serve([card("none", true)], card("running", false));
    renderChecks();

    const button = await screen.findByRole("button", { name: "Harbor checks" });
    await waitFor(() => expect(button).toBeEnabled());
    expect(screen.queryByRole("button", { name: /Report card/ })).not.toBeInTheDocument();
    await userEvent.click(button);

    expect(fetch).toHaveBeenCalledWith(expect.stringMatching(/harbor-checks$/), expect.objectContaining({ method: "POST", body: "{}" }));
    expect(await screen.findByRole("button", { name: "Harbor checks running…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Report card/ })).toHaveTextContent("running");
  });

  it("sends a presser with no saved pick to Settings instead of pressing", async () => {
    const fetch = serve([card("none", true, PENDING, null, false)]);
    renderChecks();

    const settings = await screen.findByRole("link", { name: "Harbor checks settings" });
    expect(settings).toHaveAttribute("href", expect.stringContaining("section=plugins&plugin=harbor-checks"));
    const button = screen.getByRole("button", { name: "Harbor checks" });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("title", expect.stringContaining("Settings, Plugins"));
    expect(fetch).not.toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ method: "POST" }));
  });

  it("names the switch's refusal when an admin limited Harbor checks to admins", async () => {
    serve([card("none", true, PENDING, null, false, "an admin has limited this plugin to admins")]);
    renderChecks();

    const button = await screen.findByRole("button", { name: "Harbor checks" });
    await waitFor(() => expect(button).toHaveAttribute("title", "an admin has limited this plugin to admins"));
    expect(button).toBeDisabled();
  });

  it.each([
    ["claude-code claude-sonnet-5-5 medium", true, "AI judge: claude-code claude-sonnet-5-5 medium"],
    [null, true, "AI judge: none, so the grader's judged findings did not score"],
    [null, false, "No AI judge in this task"],
  ] as const)("names the judge %s on the card (needed: %s)", async (judge, needed, text) => {
    const recorded = card("failed_lines", false, LINT_FAILED, "2026-11-11T10:20:00Z");
    serve([{ ...recorded, run: { ...recorded.run, judge, judge_needed: needed } }]);
    renderChecks();

    await userEvent.click(await screen.findByRole("button", { name: /Report card/ }));

    expect(within(screen.getByRole("dialog")).getByText(text)).toBeInTheDocument();
  });

  it("says nothing of a judge for a run pressed before the card recorded the task's need", async () => {
    serve([card("failed_lines", false, LINT_FAILED, "2026-11-11T10:20:00Z")]);
    renderChecks();

    await userEvent.click(await screen.findByRole("button", { name: /Report card/ }));

    expect(within(screen.getByRole("dialog")).queryByText(/AI judge/)).not.toBeInTheDocument();
  });

  it("lets a reader open the card but not press", async () => {
    serve([card("failed_lines", false, LINT_FAILED, "2026-11-11T10:20:00Z")]);
    renderChecks();

    const report = await screen.findByRole("button", { name: /Report card/ });
    expect(report).toHaveTextContent("1 failed");
    const button = screen.getByRole("button", { name: "Harbor checks" });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("title", "Only the author or an admin may run Harbor checks");
  });

  it("lets whoever the server allows press, with no task write rights of their own", async () => {
    // Before: the button also needed `canWrite`, so a lab user on a benchmark reference was refused.
    serve([card("failed_lines", true, LINT_FAILED, "2026-11-11T10:20:00Z")]);
    renderChecks();

    await waitFor(() => expect(screen.getByRole("button", { name: "Harbor checks" })).toBeEnabled());
  });

  it("takes focus into the card and gives it back to its opener on close", async () => {
    // Before: focus stayed on the obscured Report card button behind the modal.
    serve([card("failed_lines", true, LINT_FAILED, "2026-11-11T10:20:00Z")]);
    renderChecks();

    const opener = await screen.findByRole("button", { name: /Report card/ });
    await userEvent.click(opener);
    const dialog = screen.getByRole("dialog", { name: "Harbor checks report card" });
    expect(dialog).toHaveFocus();
    await userEvent.keyboard("{Escape}");
    expect(opener).toHaveFocus();
  });

  it("opens numbered lines with what each step read, and closes on Escape", async () => {
    serve([card("failed_lines", true, LINT_FAILED, "2026-11-11T10:20:00Z")]);
    renderChecks();

    await userEvent.click(await screen.findByRole("button", { name: /Report card/ }));
    const dialog = screen.getByRole("dialog", { name: "Harbor checks report card" });
    const items = within(dialog).getAllByRole("listitem").filter((item) => item.hasAttribute("data-line"));
    expect(items.map((item) => item.textContent?.split(/pass|fail/)[0].trim())).toEqual([
      "1. No-op: 0.00",
      "2. Oracle: 1.00",
      "3. Analyze: 2 trials, none flagged",
      "4. Check: 11/11",
      "5. Lint: 2 findings",
    ]);
    expect(within(items[4]).getByText("fail")).toBeInTheDocument();
    expect(within(dialog).getByText("task.toml:3 [root-agent] the agent runs as root")).toBeInTheDocument();
    expect(within(dialog).getByText("verifiable")).toBeInTheDocument();
    expect(within(items[2]).getByText("No-op trial")).toBeInTheDocument();
    expect(within(items[2]).getByText("sha256-2e74__gone")).toBeInTheDocument();
    expect(within(dialog).getByRole("link", { name: "Open the no-op trial" })).toHaveAttribute("href", `/trials/${NOP_TRIAL}`);

    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("opens the card on the page body, outside the header that would clip it", async () => {
    serve([card("failed_lines", true, LINT_FAILED, "2026-11-11T10:20:00Z")]);
    renderChecks();
    const header = screen.getByRole("button", { name: /Harbor checks/ }).parentElement as HTMLElement;

    await userEvent.click(await screen.findByRole("button", { name: /Report card/ }));

    const dialog = screen.getByRole("dialog", { name: "Harbor checks report card" });
    expect(header.contains(dialog)).toBe(false);
    expect(document.body.contains(dialog)).toBe(true);
  });

  it("greys the press out once every line passed for this version", async () => {
    serve([card("passed", false, ALL_PASSED, "2026-11-11T10:20:00Z")]);
    renderChecks();

    expect(await screen.findByRole("button", { name: /Report card/ })).toHaveTextContent("all passed");
    const button = screen.getByRole("button", { name: "Harbor checks" });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("title", "Every line passed for this version");
  });

  it("re-reads on its live subject and refreshes the task view once a run is recorded", async () => {
    const fetch = serve([card("running", false), card("failed_lines", true, LINT_FAILED, "2026-11-11T10:20:00Z")]);
    const client = renderChecks();
    const invalidate = vi.spyOn(client, "invalidateQueries");

    await screen.findByRole("button", { name: "Harbor checks running…" });
    await waitFor(() => expect(streamSubjects()).toContain(`harbor_checks:${TASK_ID}`));
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: queryKeys.task(TASK_ID) });

    await act(async () => { emitChange([`harbor_checks:${TASK_ID}`]); });

    expect(await screen.findByRole("button", { name: "Harbor checks" })).toBeEnabled();
    expect(fetch.mock.calls.filter(([, init]) => init?.method !== "POST")).toHaveLength(2);
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.task(TASK_ID) }));
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.previewWorkspace(TASK_ID, "dev-contributor") });
  });
});

describe("useHarborChecks", () => {
  it("files a press's answer under the revision it pressed, even after the draft moves", async () => {
    // Before: the press wrote with the latest render's key, so R1's run landed under R2.
    const draftId = "6c0b0e2a-4a1e-4c5e-9f1a-0d2b3c4d5e6f";
    const first: HarborChecksSubject = { kind: "draft", id: draftId, revisionId: "11111111-1111-4111-8111-111111111111" };
    const moved: HarborChecksSubject = { ...first, revisionId: "22222222-2222-4222-8222-222222222222" };
    let answer: ((body: unknown) => void) | null = null;
    vi.stubGlobal("fetch", vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const body = init?.method === "POST" ? await new Promise((resolve) => { answer = resolve; }) : card("none", true);
      return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
    }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
    installFakeEventSource();
    const { result, rerender } = renderHook(({ subject }) => useHarborChecks("dev-contributor", subject), {
      initialProps: { subject: first },
      wrapper: ({ children }) => <LiveQueryProvider client={client}>{children}</LiveQueryProvider>,
    });

    act(() => result.current.run.mutate(first));
    await waitFor(() => expect(answer).not.toBeNull());
    rerender({ subject: moved });
    await act(async () => answer?.(card("running", false)));

    await waitFor(() => expect(client.getQueryData<{ state: string }>(harborChecksKey("dev-contributor", first))?.state).toBe("running"));
    expect(client.getQueryData<{ state: string }>(harborChecksKey("dev-contributor", moved))?.state).not.toBe("running");
  });
});
