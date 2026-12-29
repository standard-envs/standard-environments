import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import fixture from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import { rowSchema } from "@/data/custom-benchmark-leaderboard";
import { modelGroupPageSchema } from "@/data/leaderboard-model-groups";
import { Evidence } from "./leaderboard-table";

const fakes = vi.hoisted(() => ({zero: undefined as unknown, read: vi.fn()}));
const digest = "saved-evidence";
const fullPage = {...fixture, items: fixture.items.map(item => ({...item, evidence_digest: digest}))};
const filters = { seat_filters: [{ role: ["builder"], labels: { rung: ["high"] } }], min_score: 0.2, max_score: 0.5 };
vi.mock("@/lib/zero-reads", () => ({
  useZeroReadClient: () => fakes.zero,
  zeroReadQueries: {leaderboards: {evidence: (args: unknown) => args}},
}));
vi.mock("@/data/custom-benchmarks-client", () => ({fetchCustomBenchmarkJson: fakes.read}));
afterEach(() => {cleanup(); fakes.zero = undefined; fakes.read.mockReset();});

/** Open Details once and wait for the browser's toggle event. */
async function openDetails(container: HTMLElement) {
  const details = container.querySelector("details")!;
  const toggled = new Promise<void>(/** Wait for the native toggle. */ (resolve) => details.addEventListener("toggle", /** Signal the opening. */ () => resolve(), {once: true}));
  await act(/** Open the panel and let React process its toggle. */ async () => {fireEvent.click(details.querySelector("summary")!); await toggled;});
}

/** A split row and a disconnected client whose live part has not arrived. */
function disconnected() {
  const boardId = "00000000-0000-4000-8000-0000000000bb";
  const pageId = "00000000-0000-4000-8000-0000000000aa";
  const page = {benchmarkId: boardId, groupId: null, partitionId: null};
  const part = JSON.stringify(["pageEvidence", pageId, "row"]);
  const row = rowSchema.parse({...fixture.items[0], evidence: [], evidence_count: fixture.items[0].evidence.length, evidence_part: part, evidence_digest: digest, evidence_ref: {page, pageId, boardId}});
  let connectionListener: (state: {name: string}) => void = () => undefined;
  let partListener: (rows: unknown[], state: string) => void = () => undefined;
  const state = {current: {name: "disconnected"}, subscribe(listener: typeof connectionListener) {connectionListener = listener; return () => undefined;}};
  const materialize = vi.fn(() => ({addListener(listener: typeof partListener) {partListener = listener; listener([], "unknown"); return () => undefined;}, destroy() {}}));
  fakes.zero = {connection: {state}, materialize};
  return {row, boardId, reconnect() {state.current = {name: "connected"}; connectionListener(state.current);},
    disconnect() {state.current = {name: "disconnected"}; connectionListener(state.current);}, publish(rows: unknown[]) {partListener(rows, "complete");}};
}

it("reads the authorized filtered Standard page once when Details opens offline", async () => {
  const {row, boardId} = disconnected();
  fakes.read.mockResolvedValue(fullPage);
  const {container} = render(<Evidence row={row} benchmarkId={boardId} filters={filters} />);
  expect(fakes.read).not.toHaveBeenCalled();
  await openDetails(container);
  expect(await screen.findAllByText("0.2750")).toHaveLength(2);
  expect(fakes.read).toHaveBeenCalledTimes(1);
  const params = new URL(fakes.read.mock.calls[0][0], "http://localhost").searchParams;
  expect(JSON.parse(params.get("seat_filters")!)).toEqual(filters.seat_filters);
  expect(params.get("min_score")).toBe("0.2");
  expect(params.get("max_score")).toBe("0.5");
});

it("reads a pre-digest page while disconnected", async () => {
  const {row, boardId} = disconnected();
  fakes.read.mockResolvedValue(fixture);
  const {container} = render(<Evidence row={{...row, evidence_digest: undefined}} benchmarkId={boardId} />);
  await openDetails(container);
  expect(await screen.findAllByText("0.2750")).toHaveLength(2);
  expect(fakes.read).toHaveBeenCalledTimes(1);
});

it("shows unavailable after one failed offline read", async () => {
  const {row, boardId} = disconnected();
  let reject: (error: Error) => void = /** Wait until the request starts. */ () => undefined;
  fakes.read.mockReturnValue(new Promise(/** Retain the rejection until loading is visible. */ (_resolve, fail) => {reject = fail;}));
  const {container} = render(<Evidence row={row} benchmarkId={boardId} />);
  await openDetails(container);
  expect(screen.getByRole("status")).toHaveTextContent("Loading task grades…");
  await act(/** Fail the authorized read after loading appears. */ async () => reject(new Error("offline")));
  expect(screen.getByRole("alert")).toHaveTextContent("Task grades are unavailable.");
  expect(screen.queryByText("Loading task grades…")).toBeNull();
  expect(fakes.read).toHaveBeenCalledTimes(1);
});

it.each(["changed", "unchanged"])("does not attach newer REST grades to a disconnected page with %s mean", async (mean) => {
  const {row, boardId} = disconnected();
  const changed = {...fixture.items[0], mean_score: mean === "changed" ? 0.9 : row.mean_score, evidence_digest: "new-evidence",
    evidence: fixture.items[0].evidence.map(item => ({...item, score: 0.9}))};
  fakes.read.mockResolvedValue({...fixture, items: [changed]});
  const {container} = render(<Evidence row={row} benchmarkId={boardId} />);
  await openDetails(container);
  expect(await screen.findByText("Task grades are unavailable.")).toBeInTheDocument();
  expect(screen.queryByText("0.9000")).toBeNull();
  expect(fakes.read).toHaveBeenCalledTimes(1);
});

it("abandons an in-flight fallback on reconnect and takes the live part", async () => {
  const {row, boardId, reconnect, publish} = disconnected();
  let resolve: (value: unknown) => void = () => undefined;
  fakes.read.mockReturnValue(new Promise((done) => {resolve = done;}));
  const {container} = render(<Evidence row={row} benchmarkId={boardId} />);
  await openDetails(container);
  await waitFor(() => expect(fakes.read).toHaveBeenCalledTimes(1));
  act(reconnect);
  await act(async () => resolve(fixture));
  expect(screen.queryAllByText("0.2750")).toHaveLength(0);
  act(() => publish([{digest, content: fixture.items[0].evidence}]));
  expect(screen.getAllByText("0.2750")).toHaveLength(2);
});

it.each(["page", "selection", "offset", "sort", "identity", "count", "configuration", "digest"])("drops the in-flight answer when the %s changes", async (change) => {
  const {row, boardId} = disconnected();
  let resolve: (value: unknown) => void = () => undefined;
  fakes.read.mockReturnValue(new Promise((done) => {resolve = done;}));
  const {container, rerender} = render(<Evidence row={row} benchmarkId={boardId} />);
  await openDetails(container);
  await waitFor(() => expect(fakes.read).toHaveBeenCalledTimes(1));
  const signal = fakes.read.mock.calls[0][1].signal as AbortSignal;
  if (change === "identity") disconnected();
  const next = change === "page" ? {...row, evidence_ref: {...row.evidence_ref!, pageId: "00000000-0000-4000-8000-0000000000cc"}}
    : change === "selection" ? {...row, evidence_ref: {...row.evidence_ref!, page: {benchmarkId: boardId, groupId: boardId, partitionId: null}}}
      : change === "count" ? {...row, evidence_count: 9} : change === "configuration" ? {...row, configuration_id: "changed"}
        : change === "digest" ? {...row, evidence_digest: "new-digest"} : row;
  rerender(<Evidence row={next} benchmarkId={boardId} offset={change === "offset" ? 50 : 0} sort={change === "sort" ? ["mean_score:desc"] : []} />);
  expect(signal.aborted).toBe(true);
  await act(async () => resolve(fixture));
  expect(screen.queryAllByText("0.2750")).toHaveLength(0);
  expect(screen.getByText("Task grades are unavailable.")).toBeInTheDocument();
  expect(screen.queryByText("Loading task grades…")).toBeNull();
  expect(fakes.read).toHaveBeenCalledTimes(1);
});

it("does not start REST when a panel opened connected later disconnects", async () => {
  const {row, boardId, reconnect, disconnect} = disconnected();
  reconnect();
  const {container} = render(<Evidence row={row} benchmarkId={boardId} />);
  await openDetails(container);
  act(disconnect);
  expect(fakes.read).not.toHaveBeenCalled();
});

it("keeps the live grades after reconnect when the identity does not change", async () => {
  const {row, boardId, reconnect, disconnect, publish} = disconnected();
  reconnect();
  const {container} = render(<Evidence row={row} benchmarkId={boardId} />);
  await openDetails(container);
  act(() => publish([{digest, content: fixture.items[0].evidence}]));
  expect(screen.getAllByText("0.2750")).toHaveLength(2);
  act(disconnect);
  act(reconnect);
  expect(screen.getAllByText("0.2750")).toHaveLength(2);
  act(disconnect);
  act(reconnect);
  expect(screen.getAllByText("0.2750")).toHaveLength(2);
  expect(screen.queryByText("Loading task grades…")).toBeNull();
  expect(fakes.read).not.toHaveBeenCalled();
});

it("shows unavailable after an open connected panel changes identity offline, then follows Zero on reconnect", async () => {
  const {row, boardId, reconnect, disconnect, publish} = disconnected();
  reconnect();
  const {container, rerender} = render(<Evidence row={row} benchmarkId={boardId} />);
  await openDetails(container);
  act(disconnect);
  rerender(<Evidence row={row} benchmarkId={boardId} sort={["mean_score:desc"]} />);
  expect(screen.getByText("Task grades are unavailable.")).toBeInTheDocument();
  expect(fakes.read).not.toHaveBeenCalled();
  act(reconnect);
  act(() => publish([{digest, content: fixture.items[0].evidence}]));
  expect(screen.getAllByText("0.2750")).toHaveLength(2);
});

it("uses the dataset model audience, offset, sort and filters on its one-shot read", async () => {
  const {boardId} = disconnected();
  const group = "00000000-0000-4000-8000-0000000000dd";
  const pageId = "00000000-0000-4000-8000-0000000000aa";
  const raw = {...fixture.items[0], evidence_digest: digest, model_group_id: group, model_group_name: "Model A"};
  const response = {...fixture, items: [raw], incomplete: []};
  fakes.read.mockResolvedValue(response);
  const model = modelGroupPageSchema.parse(response).items[0];
  const row = {...model, evidence: [], evidence_count: raw.evidence.length,
    evidence_part: JSON.stringify(["pageEvidence", pageId, group]), evidence_ref: {page: {settingsId: group, owner: "dataset" as const}, pageId, boardId}};
  const {container} = render(<Evidence row={row} benchmarkId={boardId} ownerKind="dataset" audience="public" offset={50} sort={["mean_score:desc"]} filters={filters} />);
  await openDetails(container);
  expect(await screen.findAllByText("0.2750")).toHaveLength(2);
  expect(fakes.read).toHaveBeenCalledTimes(1);
  const url = new URL(fakes.read.mock.calls[0][0], "http://localhost");
  expect(url.pathname).toBe(`/datasets/${boardId}/leaderboard/model-groups`);
  const params = url.searchParams;
  expect(Object.fromEntries(params)).toMatchObject({ limit: "50", offset: "50", sort: "mean_score:desc", kind: "public" });
  expect(JSON.parse(params.get("seat_filters")!)).toEqual(filters.seat_filters);
  expect(params.get("min_score")).toBe("0.2");
  expect(params.get("max_score")).toBe("0.5");
});
