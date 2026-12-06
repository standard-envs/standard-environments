import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import fixture from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import { rowSchema } from "@/data/custom-benchmark-leaderboard";
import { linesBeside } from "./counted-lines.test-support";
import { Evidence } from "./leaderboard-table";

const replica = vi.hoisted(() => ({ client: undefined as unknown }));
const connected = {state: {current: {name: "connected"}, subscribe: () => () => undefined}};
vi.mock("@/lib/zero-reads", () => ({
  useZeroReadClient: () => replica.client,
  zeroReadQueries: {leaderboards: {evidence: (args: unknown) => args}},
}));
afterEach(() => {cleanup(); replica.client = undefined;});

it.each([undefined, "saved-evidence"])("subscribes and withdraws a revoked part with digest %s", (digest) => {
  const sample = fixture.items[0].evidence[0];
  const pageId = "00000000-0000-4000-8000-0000000000aa";
  const boardId = "00000000-0000-4000-8000-0000000000bb";
  const page = {benchmarkId: boardId, groupId: null, partitionId: null};
  const part = JSON.stringify(["pageEvidence", pageId, "row"]);
  const row = rowSchema.parse({...fixture.items[0], evidence: [], evidence_count: 1, evidence_part: part, evidence_digest: digest, evidence_ref: {page, pageId, boardId}});
  let publish: (rows: unknown[], state: string) => void = () => undefined;
  const destroy = vi.fn();
  const materialize = vi.fn(() => ({
    addListener(listener: typeof publish) {publish = listener; return () => undefined;},
    destroy,
  }));
  replica.client = {materialize, connection: connected};
  const {container} = render(<Evidence row={row} benchmarkId={boardId} />);
  expect(materialize).not.toHaveBeenCalled();
  const details = container.querySelector("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  expect(materialize).toHaveBeenCalledWith({page, pageId, boardId, part}, {ttl: 0});
  expect(screen.getByText("Loading task grades…")).toHaveClass("text-ok");
  act(() => publish([{digest: "saved-evidence", content: [sample]}], "complete"));
  expect(screen.getByText(sample.task_name)).toBeTruthy();
  act(() => publish([], "complete"));
  expect(screen.queryByText(sample.task_name)).toBeNull();
  expect(screen.getByText("Task grades are unavailable.")).toHaveClass("text-warn");
  details.open = false;
  fireEvent(details, new Event("toggle"));
  expect(destroy).toHaveBeenCalledOnce();
});

it("does not pair a newer part with an older replicated page", () => {
  const sample = fixture.items[0].evidence[0];
  const pageId = "00000000-0000-4000-8000-0000000000aa";
  const boardId = "00000000-0000-4000-8000-0000000000bb";
  const part = JSON.stringify(["pageEvidence", pageId, "row"]);
  const row = rowSchema.parse({...fixture.items[0], evidence: [], evidence_count: 1, evidence_part: part,
    evidence_digest: "old-digest", evidence_ref: {page: {benchmarkId: boardId, groupId: null, partitionId: null}, pageId, boardId}});
  let publish: (rows: unknown[], state: string) => void = () => undefined;
  replica.client = {connection: connected, materialize: () => ({addListener(listener: typeof publish) {publish = listener; return () => undefined;}, destroy() {}})};
  const {container} = render(<Evidence row={row} benchmarkId={boardId} />);
  const details = container.querySelector("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  act(() => publish([{digest: "new-digest", content: [{...sample, score: 0.9}]}], "complete"));
  expect(screen.getByText("Task grades are unavailable.")).toBeInTheDocument();
  expect(screen.queryByText("0.9000")).toBeNull();
});

it("shows unavailable for a split row without a board reference", () => {
  const row = rowSchema.parse({...fixture.items[0], evidence: [], evidence_count: 1, evidence_part: "part"});
  const {container} = render(<Evidence row={row} benchmarkId="00000000-0000-4000-8000-000000000001" />);
  const details = container.querySelector("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  expect(screen.getByText("Task grades are unavailable.")).toHaveClass("text-warn");
});

it("keeps restored inline grades when a row also names its part", () => {
  const sample = fixture.items[0].evidence[0];
  const row = rowSchema.parse({...fixture.items[0], evidence: [sample], evidence_count: 1, evidence_part: "part"});
  const {container} = render(<Evidence row={row} benchmarkId="00000000-0000-4000-8000-000000000001" />);
  const details = container.querySelector("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  expect(screen.getByText(sample.task_name)).toBeInTheDocument();
  expect(screen.queryByText("Task grades are unavailable.")).toBeNull();
});

it("prints a row's judges and options as the table's cells do", () => {
  const parsed = rowSchema.parse(fixture.items[0]);
  /** The fixture's judge, regraded to `model` over `trialCount` tasks. */
  const judge = (model: string, trialCount: number) => ({...parsed.configuration.judges[0], model, trialCount});
  const row = {...parsed, task_count: 10, configuration: {...parsed.configuration, agentOptions: {reasoning_effort: "xhigh", max_turns: 80}, judges: [judge("claude-haiku-5-5", 7), judge("claude-opus-5-5", 3)]}};
  render(<Evidence row={row} benchmarkId="00000000-0000-4000-8000-000000000001" />);
  expect(linesBeside(document.body, "Judges:")).toEqual([["claude-haiku-5-5", "7"], ["claude-opus-5-5", "3"]]);
  expect(screen.getByText("Options: max_turns=80")).toBeInTheDocument();
});
