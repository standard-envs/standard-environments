import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AnalyzeBoard } from "./analyze-board";
import stored from "./fixtures/stored-board.json";

const BENCHMARK = "c01beb85-f6c3-41d8-969c-cd36a344ef8e";
const GROUP = "00000000-0000-0000-0000-000000000000";
const SOURCE = { kind: "custom", id: BENCHMARK, groupId: GROUP, partitionId: "" } as const;
const STATUS = { board_id: "11111111-1111-4111-8111-111111111111", judge_board_id: null, computed_at: "2026-10-23T14:00:00+00:00",
  scores_updating: true, scores_stale: false, regrades: stored.stats.regrades, replicated: true, building: true };
const MARK = { part: '["stale"]', digest: "2026-10-30 21:00:00+00", content: { why: "definition" } };
const SCORE_MARK = { ...MARK, content: { why: "score" } };

const zero = vi.hoisted(() => ({ parts: [] as unknown[] }));
vi.mock("./echart", () => ({
  /** Charts draw on canvas, which jsdom lacks; the board's own logic is what is tested. */
  EChart: () => null,
}));
vi.mock("@/lib/zero-reads", () => ({
  /** The replica's parts for the board on screen, which the test moves on. */
  useZeroBoardParts: (id?: string) => (id ? zero.parts : undefined),
  useZeroBoardView: (id?: string) => (id ? zero.parts : undefined),
  useZeroLaterParts: () => undefined,
  useZeroReadClient: () => ({}),
  /** Leave custom selection grants to REST; these tests exercise board-key parts. */
  useZeroAnalyzeGrant: () => ({ grant: undefined, state: undefined }),
  useZeroPublicAnalyze: () => ({ grant: undefined, state: undefined }),
}));

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("leaves the building state when a rebuild with nothing to store removes the placeholder", async () => {
  zero.parts = [MARK];
  const answers = [new Response(JSON.stringify(STATUS), { status: 200, headers: { "content-type": "application/json" } }),
    new Response(JSON.stringify({ detail: "no statistics stored for this group yet" }), { status: 404, headers: { "content-type": "application/json" } })];
  vi.stubGlobal("fetch", vi.fn(async () => answers.shift()));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = () => <QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[]} select={vi.fn()} limit={20} /></QueryClientProvider>;
  const { rerender } = render(page());
  expect(await screen.findByText(/Building this board/)).toBeTruthy();
  zero.parts = [];
  rerender(page());
  expect((await screen.findByRole("alert")).textContent).toContain("no statistics stored for this group yet");
  expect(screen.queryByText(/Building this board/)).toBeNull();
});

it("reads the status again when the replica's first delivery already holds the rebuilt board", async () => {
  HTMLCanvasElement.prototype.getContext = () => null;
  zero.parts = [{ part: '["board"]', digest: "1", content: stored }];
  const body = (building: boolean) => new Response(JSON.stringify({ ...STATUS, scores_updating: false, building }), { status: 200, headers: { "content-type": "application/json" } });
  const answers = [body(true), body(false)];
  const fetchMock = vi.fn(async () => answers.shift());
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  expect(await screen.findByRole("heading", { name: "Outcome and quality" })).toBeTruthy();
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(screen.queryByText(/Building this board/)).toBeNull();
});

it("keeps a drawn board on screen while a rebuild of it runs", async () => {
  HTMLCanvasElement.prototype.getContext = () => null;
  zero.parts = [{ part: '["board"]', digest: "1", content: stored }];
  const body = (building: boolean) => new Response(JSON.stringify({ ...STATUS, scores_updating: building, building }), { status: 200, headers: { "content-type": "application/json" } });
  const answers = [body(false), body(true)];
  const fetchMock = vi.fn(async () => answers.shift());
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = () => <QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[]} select={vi.fn()} limit={20} /></QueryClientProvider>;
  const { rerender } = render(page());
  const heading = await screen.findByRole("heading", { name: "Outcome and quality" });
  // The rebuild marks the board and rewrites a part; the status then says it is building.
  zero.parts = [MARK, { part: '["board"]', digest: "2", content: stored }];
  rerender(page());
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(client.getQueryCache().findAll().some((q) => (q.state.data as { building?: boolean } | undefined)?.building)).toBe(true));
  expect(await screen.findByText(/Scores are being recalculated/)).toBeTruthy();
  expect(screen.queryByText(/Building this board/)).toBeNull();
  expect(screen.getByRole("heading", { name: "Outcome and quality" })).toBe(heading);
});

/** The replica's score mark alone picks the held notice; the status read says nothing of it. */
it("says a run is in progress, and not that scores are recalculated, under a score mark", async () => {
  HTMLCanvasElement.prototype.getContext = () => null;
  zero.parts = [SCORE_MARK, { part: '["board"]', digest: "1", content: stored }];
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ ...STATUS, scores_updating: false, building: false }), { status: 200, headers: { "content-type": "application/json" } })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  expect(await screen.findByText(/A run is in progress\. These statistics are calculated once, when the run finishes/)).toBeTruthy();
  expect(screen.queryByText(/Scores are being recalculated/)).toBeNull();
});

/** The run's end swaps the score mark for a data mark and refetches no status, so the mark's reason wins. */
it("says scores are recalculated once the run's end replaces the score mark, whatever the cached status says", async () => {
  HTMLCanvasElement.prototype.getContext = () => null;
  zero.parts = [{ ...MARK, content: { why: "data" } }, { part: '["board"]', digest: "1", content: stored }];
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ ...STATUS, scores_updating: true, building: false, run_in_progress: true }), { status: 200, headers: { "content-type": "application/json" } })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[]} select={vi.fn()} limit={20} /></QueryClientProvider>);
  expect(await screen.findByText(/Scores are being recalculated/)).toBeTruthy();
  expect(screen.queryByText(/A run is in progress/)).toBeNull();
});

/** The build clears the mark and the status read it triggers has not answered: the delivered parts decide. */
it("takes the run notice down when the mark goes, while the status read the change starts is still pending", async () => {
  HTMLCanvasElement.prototype.getContext = () => null;
  zero.parts = [SCORE_MARK, { part: '["board"]', digest: "1", content: stored }];
  const held = new Response(JSON.stringify({ ...STATUS, scores_updating: true, building: false, run_in_progress: true }), { status: 200, headers: { "content-type": "application/json" } });
  const answers: Promise<Response>[] = [Promise.resolve(held), new Promise<Response>(() => undefined)];
  const fetchMock = vi.fn(async () => answers.shift());
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = () => <QueryClientProvider client={client}><AnalyzeBoard source={SOURCE} userId="owner" selected={[]} select={vi.fn()} limit={20} /></QueryClientProvider>;
  const { rerender } = render(page());
  expect(await screen.findByText(/A run is in progress/)).toBeTruthy();
  zero.parts = [{ part: '["board"]', digest: "2", content: stored }];
  rerender(page());
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  expect(screen.queryByText(/A run is in progress/)).toBeNull();
});
