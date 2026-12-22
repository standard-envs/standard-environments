import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import fixture from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import { rowSchema } from "@/data/custom-benchmark-leaderboard";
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

it("mounts inline grades only while Details is open and follows row updates", () => {
  const sample = fixture.items[0].evidence[0];
  const benchmarkId = "00000000-0000-4000-8000-000000000001";
  const rawRow = {...fixture.items[0], evidence: [sample], evidence_count: 1};
  const row = rowSchema.parse(rawRow);
  const {container, rerender} = render(<Evidence row={row} benchmarkId={benchmarkId} />);
  const details = container.querySelector("details")!;
  const summary = screen.getByText("Details", {selector: "summary"});
  summary.focus();
  expect(container.querySelector("details table")).toBeNull();
  expect(screen.queryByRole("region", {name: /Task grades by round/})).toBeNull();
  expect(screen.queryByRole("link", {name: sample.task_name})).toBeNull();
  expect(screen.queryByRole("link", {name: "Trial"})).toBeNull();
  expect(screen.queryByRole("link", {name: "Run"})).toBeNull();
  expect(document.body.textContent).not.toContain(sample.task_name);
  details.open = true;
  fireEvent(details, new Event("toggle"));
  expect(summary).toHaveFocus();
  expect(container.querySelector("details > summary")).toBe(summary);
  expect(screen.getByRole("region", {name: `Task grades by round for ${row.configuration_id.slice(7, 19)}`})).toBeInTheDocument();
  expect(screen.getByRole("link", {name: sample.task_name})).toHaveAttribute("href", `/tasks/${sample.task_id}`);
  expect(screen.getByRole("link", {name: "Trial"})).toHaveAttribute("href", `/trials/${sample.trial_id}`);
  expect(screen.getByRole("link", {name: "Run"})).toHaveAttribute("href", `/benchmarks/custom/${benchmarkId}?view=runs&group=${sample.group_id}`);
  expect(screen.getByText("0.2750")).toBeInTheDocument();
  rerender(<Evidence row={rowSchema.parse({...rawRow, evidence: [{...sample, score: 0.9}]})} benchmarkId={benchmarkId} />);
  expect(screen.getByText("0.9000")).toBeInTheDocument();
  expect(summary).toHaveFocus();
  expect(container.querySelector("details > summary")).toBe(summary);
  details.open = false;
  fireEvent(details, new Event("toggle"));
  expect(summary).toHaveFocus();
  expect(container.querySelector("details > summary")).toBe(summary);
  expect(container.querySelector("details table")).toBeNull();
  expect(screen.queryByRole("link", {name: sample.task_name})).toBeNull();
  expect(screen.queryByRole("link", {name: "Trial"})).toBeNull();
  expect(screen.queryByRole("link", {name: "Run"})).toBeNull();
  expect(document.body.textContent).not.toContain(sample.task_name);
  rerender(<Evidence row={rowSchema.parse({...rawRow, evidence: [{...sample, score: 0.8}]})} benchmarkId={benchmarkId} />);
  expect(screen.queryByText("0.8000")).toBeNull();
  expect(screen.queryByRole("link", {name: sample.task_name})).toBeNull();
  expect(screen.queryByRole("link", {name: "Trial"})).toBeNull();
  expect(screen.queryByRole("link", {name: "Run"})).toBeNull();
  expect(document.body.textContent).not.toContain(sample.task_name);
  details.open = true;
  fireEvent(details, new Event("toggle"));
  expect(screen.getByText("0.8000")).toBeInTheDocument();
});

it("keeps closed part rows free of grade markup and status text", () => {
  const row = rowSchema.parse({...fixture.items[0], evidence: [], evidence_count: 1, evidence_part: "part"});
  const {container} = render(<Evidence row={row} benchmarkId="00000000-0000-4000-8000-000000000001" />);
  expect(container.querySelector("details table")).toBeNull();
  expect(screen.queryByText("Task grades are unavailable.")).toBeNull();
  expect(screen.queryByText("Loading task grades…")).toBeNull();
  const details = container.querySelector("details")!;
  details.open = true;
  fireEvent(details, new Event("toggle"));
  expect(screen.getByText("Task grades are unavailable.")).toHaveClass("text-warn");
  expect(container.querySelector("details table")).not.toBeNull();
});
