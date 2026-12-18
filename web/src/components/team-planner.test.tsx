import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TeamSetup } from "./team-planner";

const member = { name: "lead", cli: "cli-one", model: "one", start: "now", role: "lead", reasoning: "high", model_in_command: true, reasoning_in_command: true };
const members = [member, { ...member, name: "worker", model: "two", reasoning_in_command: false }, { ...member, name: "fixed", cli: "script", model: null }];
const task = { id: "first", title: "Alpha", version: 2, tags: ["team-harness"] };
const second = { ...task, id: "second", title: "Beta" };

/** Capture every request, including any accidental job submission. */
function setup(tasks = [task]) {
  const fetch = vi.fn<(path: string, opts: RequestInit) => Promise<Response>>(async () => {
    const entry = { members, lineups: "1", trials: "1", experiment: "authored = true" };
    return Response.json({ tasks: { first: entry, second: entry }, trials: String(tasks.length) });
  });
  vi.stubGlobal("fetch", fetch);
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamSetup tasks={tasks} devUserId="owner"><button>Run ordinary task</button></TeamSetup>
  </QueryClientProvider>);
  return fetch;
}

afterEach(() => vi.unstubAllGlobals());

it("leaves ordinary tasks alone", () => {
  const fetch = setup([{ ...task, tags: [] }]);
  expect(screen.getByText("Run ordinary task")).toBeVisible();
  expect(fetch).not.toHaveBeenCalled();
});

it("links seats, keeps other tasks authored and invalidates a stale download", async () => {
  const fetch = setup([task, second]);
  expect(await screen.findByText("2 trials")).toBeVisible();
  expect(screen.queryByText("Run ordinary task")).toBeNull();
  expect(screen.getAllByText("Download TOML")).toHaveLength(2);
  fireEvent.click(screen.getByText("Grid"));
  fireEvent.click(screen.getByText("Add axis"));
  fireEvent.click(screen.getByLabelText("Link worker"));
  fireEvent.click(screen.getByLabelText("Use worker"));
  expect(screen.queryByLabelText("Link fixed")).toBeNull();
  expect(screen.queryByText("Download TOML")).toBeNull();
  fireEvent.change(screen.getByLabelText("Rounds"), { target: { value: "3" } });
  fireEvent.click(screen.getByText("Preview trials"));
  await screen.findByText("2 trials");
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(["/api/ge/tasks/team-plans", "/api/ge/tasks/team-plans"]);
  expect(JSON.parse(fetch.mock.calls[1][1].body as string)).toEqual({
    rounds: 3, concurrency: 1,
    tasks: { first: { axes: [{ seats: ["lead", "worker"], choices: ["lead", "worker"] }] }, second: {} },
  });
});

it("does not preview an empty grid as the authored team", async () => {
  setup();
  fireEvent.click(await screen.findByText("Grid"));
  expect(screen.getByText("Preview trials")).toBeDisabled();
  expect(screen.queryByText("Download TOML")).toBeNull();
});

it("applies the chosen variant to matching teams and preserves fixed seats", async () => {
  const fetch = setup([task, second]);
  fireEvent.click(await screen.findByText("Mixed"));
  fireEvent.change(screen.getByLabelText("Model"), { target: { value: "other" } });
  fireEvent.change(screen.getByLabelText("Reasoning"), { target: { value: "medium" } });
  fireEvent.click(screen.getByText("Add profile"));
  fireEvent.change(screen.getByLabelText("Profile for worker"), { target: { value: "variant-1" } });
  expect(screen.queryByLabelText("Profile for fixed")).toBeNull();
  fireEvent.click(screen.getByText("Apply to 2 matching teams"));
  fireEvent.click(screen.getByText("Preview trials"));
  await screen.findByText("2 trials");
  const choice = { profiles: { "variant-1": { source: "lead", model: "other", reasoning: "medium" } }, mixed: [{worker: "variant-1"}] };
  expect(JSON.parse(fetch.mock.calls[1][1].body as string).tasks).toEqual({ first: choice, second: choice });
});

it("keeps a task's edited plan when benchmark rows move", async () => {
  const client = new QueryClient();
  vi.stubGlobal("fetch", vi.fn(async () => {
    const entry = { members, lineups: "1", trials: "1", experiment: "rounds = 1" };
    return Response.json({ tasks: { first: entry, second: entry }, trials: "2" });
  }));
  const view = (tasks: typeof task[]) => (
    <QueryClientProvider client={client}>
      <TeamSetup tasks={tasks} devUserId="owner">Ordinary</TeamSetup>
    </QueryClientProvider>
  );
  const { rerender } = render(view([task, second]));
  fireEvent.click(await screen.findByText("Uniform"));
  fireEvent.change(screen.getByLabelText("Uniform profile"), { target: { value: "worker" } });
  fireEvent.change(screen.getByLabelText("Rounds"), { target: { value: "3" } });
  rerender(view([second, task]));
  expect(screen.getByLabelText("Rounds")).toHaveValue(3);
  expect(screen.getByLabelText("Uniform profile")).toHaveValue("worker");
  expect(screen.getByText("Alpha · v2")).toHaveAttribute("aria-pressed", "true");
});

it("drops unused overrides when switching commands and supports effort in model templates", async () => {
  setup();
  fireEvent.click(await screen.findByText("Mixed"));
  const effort = screen.getByLabelText("Reasoning");
  fireEvent.change(effort, { target: { value: "low" } });
  fireEvent.change(screen.getByLabelText("Source harness"), { target: { value: "worker" } });
  expect(effort).toHaveValue("");
  expect(effort).toBeDisabled();
  expect(screen.getByText("Add profile")).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Model"), { target: { value: "model-{reasoning}" } });
  expect(effort).toBeEnabled();
});

it("keeps the ordinary launcher out of mixed previews", async () => {
  const fetch = setup([task, { ...second, tags: [] }]);
  expect(screen.queryByText("Run ordinary task")).toBeNull();
  expect(await screen.findByText(/Select ordinary tasks separately/)).toBeVisible();
  expect(screen.queryByText("Run ordinary task")).toBeNull();
  expect(JSON.parse(fetch.mock.calls[0][1].body as string).tasks).toEqual({ first: {} });
});

it("retries unavailable team files without handing the selection to ordinary submission", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(new Response(null, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ tasks: { first: null }, trials: "0" }));
  vi.stubGlobal("fetch", fetch);
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamSetup tasks={[task]} devUserId="owner"><button>Ordinary submit</button></TeamSetup>
  </QueryClientProvider>);
  const retry = await screen.findByText("Retry team setup");
  expect(screen.queryByText("Ordinary submit")).toBeNull();
  fireEvent.click(retry);
  expect(await screen.findByText("Ordinary submit")).toBeVisible();
});
