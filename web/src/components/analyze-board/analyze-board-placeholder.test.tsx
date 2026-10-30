import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AnalyzeBoard } from "./analyze-board";
import stored from "./fixtures/stored-board.json";

const BENCHMARK = "c01beb85-f6c3-41d8-969c-cd36a344ef8e";
const GROUP = "00000000-0000-0000-0000-000000000000";
const SOURCE = { kind: "custom", id: BENCHMARK, groupId: GROUP, partitionId: "" } as const;
const STATUS = { board_id: "11111111-1111-4111-8111-111111111111", judge_board_id: null, computed_at: "2026-10-23T14:00:00+00:00",
  scores_updating: true, scores_stale: false, regrades: stored.stats.regrades, replicated: true, building: true };
const MARK = { part: '["stale"]', digest: "2026-10-30 21:00:00+00", content: { why: "definition" } };

const zero = vi.hoisted(() => ({ parts: [] as unknown[] }));
vi.mock("./echart", () => ({
  /** Charts draw on canvas, which jsdom lacks; the board's own logic is what is tested. */
  EChart: () => null,
}));
vi.mock("@/lib/zero-reads", () => ({
  /** The replica's parts for the board on screen, which the test moves on. */
  useZeroBoardParts: (id?: string) => (id ? zero.parts : undefined),
  useZeroReadClient: () => ({}),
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
