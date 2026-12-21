import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import type { ComparisonVerdict } from "@/data/comparison-verdicts";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { ComparisonVerdicts, MeasuredRows } from "./measured-verdicts";

vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "me" } }) }));

/** A row as the verdicts route returns it. */
function wire(overrides: Record<string, unknown> = {}) {
  return {
    comparison_id: "c1", group_id: "g2", baseline_group_id: "g1", measure: "reward", label: "Mean reward", verdict: "improved",
    tasks: 12, delta: 0.125, ci_low: 0.03, ci_high: 0.21, mde: 0.06, wins: 9, losses: 2, ...overrides,
  };
}

/** The same row as the client holds it. */
function row(overrides: Partial<ComparisonVerdict> = {}): ComparisonVerdict {
  return {
    comparisonId: "c1", groupId: "g2", baselineGroupId: "g1", measure: "reward", label: "Mean reward", verdict: "improved",
    tasks: 12, delta: 0.125, ciLow: 0.03, ciHigh: 0.21, mde: 0.06, wins: 9, losses: 2, ...overrides,
  };
}

/** *ui* inside a fresh query client. */
function withClient(ui: React.ReactNode) {
  return <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{ui}</QueryClientProvider>;
}

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

it("prints the smallest gap the run could have seen beside no detectable change", () => {
  render(<MeasuredRows rows={[row({ verdict: "no_change", delta: 0.01, ciLow: -0.2, ciHigh: 0.22 })]} />);
  expect(screen.getByText("Mean reward: No detectable change")).toBeInTheDocument();
  expect(screen.getByText(/smallest detectable gap 0\.060/)).toBeInTheDocument();
});

it("says how few tasks there were when there are no numbers", () => {
  render(<MeasuredRows rows={[row({ verdict: "too_few", tasks: 1, delta: null, ciLow: null, ciHigh: null, wins: null, losses: null })]} />);
  expect(screen.getByText("Mean reward: Too few shared tasks")).toBeInTheDocument();
  expect(screen.getByText(/1 shared/)).toBeInTheDocument();
});

it("names the run when a comparison has several siblings", () => {
  render(<MeasuredRows rows={[row({ groupId: "aaaaaaaa-1" }), row({ groupId: "bbbbbbbb-2" })]} />);
  expect(screen.getByText(/run aaaaaaaa/)).toBeInTheDocument();
  expect(screen.getByText(/run bbbbbbbb/)).toBeInTheDocument();
});

it("shows each row once when two chosen groups share a comparison", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([wire()])));
  render(withClient(<ComparisonVerdicts groupIds={["g1", "g2"]} />));
  expect(await screen.findAllByText("Mean reward: Improved")).toHaveLength(1);
});

it("gives one run's verdict one line, with every measure's numbers on hover", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([wire(), wire({ measure: "cost_usd", label: "Cost", verdict: "no_change" })])));
  render(withClient(<ComparisonVerdicts groupIds={["g2"]} only="g2" />));
  const line = await screen.findByText("Mean reward: Improved");
  expect(line).toHaveAttribute("title", expect.stringContaining("Cost: No detectable change"));
  expect(line).toHaveAttribute("title", expect.stringContaining("+0.125"));
  expect(screen.queryByText("Cost: No detectable change")).not.toBeInTheDocument();
});

it("asks once for the sibling rows of one comparison", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([wire()])));
  render(withClient(<>
    <ComparisonVerdicts groupIds={["g1"]} comparisonId="c1" only="g1" />
    <ComparisonVerdicts groupIds={["g2"]} comparisonId="c1" only="g2" />
  </>));
  await screen.findByText("Mean reward: Improved");
  expect(vi.mocked(fetch)).toHaveBeenCalledTimes(1);
});

it("keeps only the asked run's rows", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([wire()])));
  render(withClient(<>
    <div data-testid="asked"><ComparisonVerdicts groupIds={["g2"]} comparisonId="c1" only="g2" /></div>
    <div data-testid="other"><ComparisonVerdicts groupIds={["g1"]} comparisonId="c1" only="g1" /></div>
  </>));
  expect(await within(screen.getByTestId("asked")).findByText("Mean reward: Improved")).toBeInTheDocument();
  expect(screen.getByTestId("other")).toBeEmptyDOMElement();
});

it("refreshes an empty comparison once for sibling verdicts and ignores ordinary run changes", async () => {
  vi.useFakeTimers();
  installFakeEventSource();
  const { client, Wrapper } = liveWrapper();
  const other = ["comparison-verdicts", "another-reader", "c1"];
  client.setQueryData(other, []);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json([])).mockResolvedValueOnce(Response.json([wire()])));
  render(<Wrapper>
    <ComparisonVerdicts groupIds={["g1"]} comparisonId="c1" only="g1" />
    <ComparisonVerdicts groupIds={["g2"]} comparisonId="c1" only="g2" />
  </Wrapper>);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(streamSubjects()).toEqual(["run_group_verdicts:g1", "run_group_verdicts:g2"]);
  await act(async () => { emitChange(["run_group:g2"]); await vi.advanceTimersByTimeAsync(1); });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(screen.queryByText("Mean reward: Improved")).toBeNull();
  await act(async () => { emitChange(streamSubjects()); await vi.advanceTimersByTimeAsync(1); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(screen.getByText("Mean reward: Improved")).toBeInTheDocument();
  expect(client.getQueryState(other)?.isInvalidated).toBe(false);
});

it.each(["comparison", "group"])("re-reads only the affected verdict query when keyed by %s", async (key) => {
  vi.useFakeTimers();
  installFakeEventSource();
  const { Wrapper } = liveWrapper();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));
  render(<Wrapper>
    {key === "comparison" ? <>
      <ComparisonVerdicts groupIds={["g1"]} comparisonId="c1" />
      <ComparisonVerdicts groupIds={["g3"]} comparisonId="c2" />
    </> : <ComparisonVerdicts groupIds={["g1", "g3"]} />}
  </Wrapper>);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(fetch).toHaveBeenCalledTimes(2);
  vi.mocked(fetch).mockClear();
  await act(async () => { emitChange(["run_group_verdicts:g1"]); await vi.advanceTimersByTimeAsync(1); });
  expect(vi.mocked(fetch).mock.calls.map(([url]) => url)).toEqual([expect.stringContaining("/run-groups/g1/verdicts")]);
});
