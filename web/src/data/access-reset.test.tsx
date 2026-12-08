import { QueryClientProvider, useQuery } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { createQueryClient } from "@/lib/query-client";

import { AccessReset } from "./access-reset";
import { groupVerdictsQuery } from "./comparison-verdicts";
import { customBenchmarkKeys } from "./custom-benchmark-keys";
import { queryKeys } from "./hooks";

const list = vi.hoisted(() => ({ movedTo: undefined as number | undefined }));
vi.mock("@/lib/zero-reads", async (original) => ({
  ...(await original<typeof import("@/lib/zero-reads")>()),
  useZeroListChange: /** The viewer's list generation. */ () => list.movedTo,
}));

beforeEach(() => { list.movedTo = undefined; });

/** A page that draws its read's answer and a box to type in, and its failure in place of both. */
function Page({ queryKey, read }: { queryKey: readonly unknown[]; read: () => Promise<string> }) {
  const { data, error } = useQuery({ queryKey, queryFn: read, staleTime: Infinity });
  if (error) return <p>{error.message}</p>;
  return data === undefined ? <p>loading</p> : <><p>{data}</p><input aria-label="Model" /></>;
}

/** Open a page at *queryKey* and type in it; `move` moves the viewer's list. */
async function openPage(queryKey: readonly unknown[]) {
  const read = vi.fn(async () => "a teammate's work");
  const client = createQueryClient();
  /** The shell with the page open in it. */
  const shell = () => <QueryClientProvider client={client}><AccessReset /><Page queryKey={queryKey} read={read} /></QueryClientProvider>;
  const view = render(shell());
  fireEvent.change(await screen.findByLabelText("Model"), { target: { value: "typed" } });
  view.rerender(shell());
  expect(read).toHaveBeenCalledTimes(1);
  return { client, read, /** Move the list. */ move: () => { list.movedTo = 5; view.rerender(shell()); } };
}

const READS = [
  ["task", queryKeys.previewWorkspace("task", "me")],
  ["task's files", queryKeys.taskManifest("task", "me")],
  ["launch task", queryKeys.launchTask("task", "me")],
  ["task list", ["tasks", "me", "organization", "acme", 0, 50]],
  ["benchmark", customBenchmarkKeys.detail("me", "benchmark")],
  ["benchmark's tasks", customBenchmarkKeys.members("me", "benchmark")],
  ["benchmark list", customBenchmarkKeys.organization("me", "acme")],
  ["run", queryKeys.trialTask("trial", "me")],
  ["run's group", ["run-group", "me", "group"]],
  ["run group's verdicts", groupVerdictsQuery("me", "group").queryKey],
  ["run's log", ["job-logs", "me", "job", false]],
] as const;

it.each(READS)("re-reads an open page's %s in place, keeping what was typed, when the viewer's access changes", async (_name, queryKey) => {
  const { read, move } = await openPage(queryKey);
  read.mockResolvedValue("the work now");
  move();
  expect(await screen.findByText("the work now")).toBeInTheDocument();
  expect(screen.getByLabelText("Model")).toHaveValue("typed");
});

it.each(READS)("forgets a %s no page has open", async (_name, queryKey) => {
  const { client, move } = await openPage(["credentials", "me"]);
  client.setQueryData(queryKey, "a teammate's other work");
  move();
  expect(client.getQueryData(queryKey)).toBeUndefined();
});

it("leaves a read that is not of a task, benchmark or run alone", async () => {
  const { read, move } = await openPage(["credentials", "me"]);
  move();
  await waitFor(() => expect(screen.getByText("a teammate's work")).toBeInTheDocument());
  expect(read).toHaveBeenCalledTimes(1);
});
