import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import fixture from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import { rowSchema } from "@/data/custom-benchmark-leaderboard";
import { Evidence } from "./leaderboard-table";

const replica = vi.hoisted(() => ({ client: undefined as unknown }));
vi.mock("@/lib/zero-reads", () => ({
  useZeroReadClient: () => replica.client,
  zeroReadQueries: {leaderboards: {evidence: (args: unknown) => args}},
}));
afterEach(() => {cleanup(); replica.client = undefined;});

it("subscribes only while details are open and withdraws a revoked part", () => {
  const sample = fixture.items[0].evidence[0];
  const pageId = "00000000-0000-4000-8000-0000000000aa";
  const boardId = "00000000-0000-4000-8000-0000000000bb";
  const page = {benchmarkId: boardId, groupId: null, partitionId: null};
  const part = JSON.stringify(["pageEvidence", pageId, "row"]);
  const row = rowSchema.parse({...fixture.items[0], evidence: [], evidence_count: 1, evidence_part: part, evidence_ref: {page, pageId, boardId}});
  let publish: (rows: unknown[], state: string) => void = () => undefined;
  const destroy = vi.fn();
  const materialize = vi.fn(() => ({
    addListener(listener: typeof publish) {publish = listener; return () => undefined;},
    destroy,
  }));
  replica.client = {materialize};
  const {container} = render(<Evidence row={row} benchmarkId={boardId} />);
  expect(materialize).not.toHaveBeenCalled();
  const details = container.querySelector("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  expect(materialize).toHaveBeenCalledWith({page, pageId, boardId, part}, {ttl: 0});
  expect(screen.getByText("Loading task grades…")).toBeTruthy();
  act(() => publish([{content: [sample]}], "complete"));
  expect(screen.getByText(sample.task_name)).toBeTruthy();
  act(() => publish([], "complete"));
  expect(screen.queryByText(sample.task_name)).toBeNull();
  expect(screen.getByText("Task grades are unavailable.")).toBeTruthy();
  details.open = false;
  fireEvent(details, new Event("toggle"));
  expect(destroy).toHaveBeenCalledOnce();
});
