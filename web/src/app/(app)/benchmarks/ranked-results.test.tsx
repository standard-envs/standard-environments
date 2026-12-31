import { act, fireEvent, render, screen } from "@testing-library/react";
import Link from "next/link";
import type { ComponentProps } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ReadIntentPrefetch } from "@/components/read-intent-prefetch";
import { TaskSearchResultCard } from "@/components/search";
import { packHits } from "@/data/zero-search-codec";
import { FakeSource, installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";
import { ZeroReadProvider } from "@/lib/zero-reads";
import { connectTo, resetSync, sync, syncJwt } from "@/lib/zero-reads.test-support";

import BenchmarksPage from "./page";
import TaskSearchPage from "./tasks/page";

vi.mock("next/link", /** Expose the route prefetch choice on the actual link. */ async original => {
  const { default: NextLink } = await original<typeof import("next/link")>();
  return {
    default: /** Preserve navigation and children. */ (props: ComponentProps<typeof NextLink>) =>
      <NextLink {...props} data-prefetch={String(props.prefetch)} />,
  };
});

const preload = vi.hoisted(/** Observe Zero intent reads independently of HTTP. */ () => vi.fn());
vi.mock("@/lib/identity", /** Supply the same viewer as the mint. */ async () => (await import("@/lib/zero-reads.test-support")).identityModule);
vi.mock("@rocicorp/zero", /** Deliver named query answers through the mounted provider. */ async (original) => {
  const { zeroModule } = await import("@/lib/zero-reads.test-support");
  return {
    ...await original<typeof import("@rocicorp/zero")>(),
    /** Track display preloads on the test replica. */
    Zero: class extends zeroModule.Zero {
      preload = preload;
    },
  };
});

const datasetId = "11111111-1111-4111-8111-111111111111";
const taskId = "22222222-2222-4222-8222-222222222222";
const digest = "sha256:" + "a".repeat(64);
const publication = {
  datasetId, isCurrent: true, name: "lab/messages", version: "1", createdAt: 1, sourceRevisionKind: "git_commit",
  sourceRevisionValue: "a".repeat(40), converterName: "fixture", converterVersion: "1", harborVersion: "1",
  sourceUpstream: "urn:lab:messages", sourceDigest: digest, sourcePublishedAt: null, licenseExpression: "MIT",
  licenseSource: null, notices: [], signedInScoredRunCount: 3,
  dataset: { datasetId, name: "lab/messages", org: "lab", taskCount: 1, description: null },
};
const task = { taskId, digest, name: "send-mail", title: "Send mail", appSlugs: ["mail"], difficulty: "easy" };
const pin = {
  datasetId, ordinal: 5, taskId, taskDigest: digest, org: "lab", name: task.name, title: task.title,
  domain: null, category: null, tags: [], appSlugs: task.appSlugs, difficulty: task.difficulty, primaryDomainKey: null,
  primaryCapabilityKey: null, visibility: "benchmark", provenance: "benchmark_reference", state: "active",
  version: 1, digest, forkedFromDigest: null, createdAt: 1, searchText: "send-mail send mail",
  signedInRunCount: 0, signedInGradedTrialCount: 0, runReadiness: null, task,
};
const requests: string[] = [];

beforeEach(/** Allow the replica mint and record any other network activity. */ () => {
  installFakeEventSource();
  requests.length = 0;
  preload.mockReset().mockReturnValue({ cleanup: vi.fn(), complete: Promise.resolve() });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", /** Only the sync exchange needs an HTTP answer. */ async (input: RequestInfo | URL) => {
    const url = String(input);
    if (!url.includes("/sync/token")) requests.push(url);
    return Response.json({ token: syncJwt("sync") });
  });
});
afterEach(resetSync);

/** Finish minting the viewer's token and flush batched notifications. */
async function flush() {}

/** Deliver a complete answer to the current listener for this named request. */
async function deliver(name: string, rows: unknown[]) {
  const view = sync.views.findLast(/** Inspect the real named query. */ ({ query }) =>
    (query as { query: { queryName: string } }).query.queryName === name);
  expect(view, name).toBeDefined();
  await act(/** Flush this delivery. */ async () => view!.listeners[0](rows, "complete"));
}

it.each(["tasks", "library"])("renders %s from Zero and clears it on disconnect without HTTP or SSE", /** Observe both transports. */ async surface => {
  const tasks = surface === "tasks";
  history.replaceState(null, "", (tasks ? "/benchmarks/tasks" : "/benchmarks") + "?q=mail");
  render(<ZeroReadProvider>{tasks ? <TaskSearchPage /> : <BenchmarksPage />}</ZeroReadProvider>, { wrapper: liveWrapper().Wrapper });
  await act(flush);
  expect({ requests, streams: FakeSource.instances.map(/** Include closed streams. */ source => source.url) }).toEqual({ requests: [], streams: [] });
  await deliver("datasets.list", [publication]);
  await deliver("search.facets", []);
  if (tasks) await deliver("search.keyedTasks", []);
  await deliver("search.word", [{ datasetId, word: "mail", directScore: 0, taskCount: 1, bestScore: 90, hits: packHits([[5, 90]]) }]);
  const query = tasks ? "search.members" : "search.benchmarks";
  const cards = tasks ? [pin] : [publication];
  await deliver(query, cards);
  const label = tasks ? "Send mail" : "View 1 matching task";
  expect(screen.getByRole("link", { name: label })).toHaveAttribute("href",
    tasks ? `/tasks/${taskId}` : `/benchmarks/tasks?q=mail&dataset_id=${datasetId}`);
  expect(screen.getByRole("link", { name: label })).toHaveAttribute("data-prefetch", "false");
  expect(screen.getByRole("link", { name: tasks ? "Library" : "Tasks" })).toHaveAttribute("data-prefetch", "false");
  expect(screen.getByRole("link", { name: "Community" })).toHaveAttribute("data-prefetch", "undefined");
  expect(screen.getByText(tasks ? "Name match" : "Task match")).toBeInTheDocument();
  await deliver(query, []);
  expect(screen.queryByText(label)).toBeNull();
  await deliver(query, cards);
  expect(screen.getByText(label)).toBeInTheDocument();
  act(/** Stop the live connection. */ () => connectTo("disconnected"));
  expect(screen.queryByText(label)).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent(/connection/i);
  act(/** Reconnect and reject the first answer. */ () => connectTo("connected"));
  await deliver("datasets.list", [publication]);
  await deliver("search.facets", []);
  if (tasks) await deliver("search.keyedTasks", []);
  const old = sync.views.findLast(/** Hold an obsolete callback across retry. */ view =>
    (view.query as { query: { queryName: string } }).query.queryName === "search.word")!;
  await act(/** Surface a failed dependency. */ async () => old.listeners[0]([], "error"));
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await deliver("datasets.list", [publication]);
  await deliver("search.facets", []);
  if (tasks) await deliver("search.keyedTasks", []);
  await deliver("search.word", []);
  await act(/** Late deliveries cannot replace a complete empty answer. */ async () => old.listeners[0]([], "error"));
  expect(screen.getByText(tasks ? "0 tasks found" : "0 benchmarks found")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(requests).toEqual([]);
  expect(FakeSource.instances).toHaveLength(0);
});

it("skips task previews on ranked links and still warms the same ordinary destination", /** Compare both link contexts. */ async () => {
  const href = `/tasks/${taskId}`;
  const { client, Wrapper } = liveWrapper();
  const preview = vi.spyOn(client, "prefetchQuery").mockResolvedValue();
  render(<ZeroReadProvider>
    <ReadIntentPrefetch />
    <TaskSearchResultCard taskHref={href} hit={{ task_id: taskId, digest, title: "Send mail", reason: { kind: "name" }, runtime: null, score: 1 }} />
    <Link href={href}>Ordinary task</Link>
  </ZeroReadProvider>, { wrapper: Wrapper });
  await act(flush);
  const result = screen.getByRole("link", { name: "Send mail" });
  fireEvent.pointerMove(result);
  fireEvent.focusIn(result);
  fireEvent.touchStart(result);
  expect([preview.mock.calls.length, preload.mock.calls.length]).toEqual([0, 0]);
  fireEvent.pointerMove(screen.getByRole("link", { name: "Ordinary task" }));
  expect([preview.mock.calls.length, preload.mock.calls.length]).toEqual([1, 1]);
});

it("ignores a retired word after navigation", /** An older listener cannot restore stale cards. */ async () => {
  history.replaceState(null, "", "/benchmarks?q=old");
  render(<ZeroReadProvider><BenchmarksPage /></ZeroReadProvider>, { wrapper: liveWrapper().Wrapper });
  await act(flush);
  await deliver("datasets.list", [publication]);
  await deliver("search.facets", []);
  const old = sync.views.findLast(/** Identify the previous word by argument. */ view =>
    (view.query as { args: { word?: string } }).args.word === "old")!;
  act(/** Navigate to a different keyword. */ () => {
    history.replaceState(null, "", "/benchmarks?q=mail");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  await deliver("search.word", [{ datasetId, word: "mail", directScore: 1, taskCount: 0, bestScore: 0, hits: "" }]);
  await deliver("search.benchmarks", [publication]);
  expect(screen.getByText("Benchmark match")).toBeVisible();
  act(/** Return to the same term with a fresh subscription. */ () => {
    history.replaceState(null, "", "/benchmarks?q=old");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  await deliver("search.word", []);
  await act(/** The discarded listener reports a direct match. */ async () => old.listeners[0]([
    { datasetId, word: "old", directScore: 1, taskCount: 0, bestScore: 0, hits: "" },
  ], "complete"));
  expect(screen.getByText("0 benchmarks found")).toBeVisible();
  expect(screen.queryByRole("article")).toBeNull();
});
