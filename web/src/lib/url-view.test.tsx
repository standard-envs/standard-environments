import { act, cleanup, render, screen } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { CATALOG_BENCHMARK_VIEWS, CUSTOM_BENCHMARK_VIEWS } from "./benchmark-views";
import { replaceUrl, useUrlParam, useUrlView, viewHref, type BenchmarkView } from "./url-view";

// Next re-renders `useSearchParams` readers when page code calls history.replaceState, as here.
const nav = vi.hoisted(() => ({
  replace: vi.fn(),
  listeners: new Set<() => void>(),
  search: undefined as string | undefined,
}));
vi.mock("next/navigation", async () => {
  const { useSyncExternalStore } = await import("react");
  /** Subscribe to the URL writes the patched history reports. */
  const subscribe = (listener: () => void) => { nav.listeners.add(listener); return () => { nav.listeners.delete(listener); }; };
  return {
    useRouter: () => ({ replace: nav.replace }),
    useSearchParams: () => new URLSearchParams(useSyncExternalStore(subscribe, () => nav.search ?? window.location.search)),
  };
});

const replaceState = window.history.replaceState.bind(window.history);
beforeEach(() => {
  nav.replace.mockReset();
  nav.search = undefined;
  window.history.replaceState = (...args: Parameters<History["replaceState"]>) => { replaceState(...args); nav.listeners.forEach((listener) => listener()); };
});
afterEach(() => { cleanup(); window.history.replaceState = replaceState; window.history.replaceState(null, "", "/"); });

/** A view that records the URL it sees when it mounts, as Analyze's selection restore reads it. */
function View({ name, seen }: { name: BenchmarkView; seen: string[] }) {
  useEffect(/** Record the URL on mount. */ () => { seen.push(`${name}:${window.location.search}`); }, [name, seen]);
  return <p>{name}</p>;
}

/** A page with two tabs, rendering only the selected view. */
function Page({ seen, initialView = "leaderboard", views = CUSTOM_BENCHMARK_VIEWS }: {
  seen: string[];
  initialView?: BenchmarkView;
  views?: readonly BenchmarkView[];
}) {
  const [view, selectView] = useUrlView(initialView, views);
  return <>
    <button onClick={/** Open Analyze. */ () => selectView("analyze")}>Analyze</button>
    <View key={view} name={view} seen={seen} />
  </>;
}

it.each([
  { url: "/?view=runs", initialView: "tasks", expected: "runs" },
  { url: "/", initialView: "runs", expected: "tasks" },
  { url: "/?view=qa", initialView: "runs", expected: "tasks" },
  { url: "/?view=unknown", initialView: "runs", expected: "tasks" },
] as const)("mounts $expected first at $url with a retained $initialView prop", /** Record every mounted view from the restored URL. */ ({ url, initialView, expected }) => {
  window.history.replaceState(null, "", url);
  const seen: string[] = [];

  render(<Page seen={seen} initialView={initialView} views={CATALOG_BENCHMARK_VIEWS} />);

  expect(seen).toEqual([`${expected}:${new URL(url, window.location.href).search}`]);
});

it("follows a later prop update when the query snapshot has not changed", /** Keep mounted-page navigation through fresh props. */ () => {
  window.history.replaceState(null, "", "/");
  const seen: string[] = [];
  const { rerender } = render(<Page seen={seen} initialView="tasks" />);

  rerender(<Page seen={seen} initialView="runs" />);

  expect(seen).toEqual(["tasks:", "runs:"]);
});

it("puts the selected tab in the URL before that tab's view mounts", async () => {
  window.history.replaceState(null, "", "/?view=leaderboard");
  nav.search = "?view=leaderboard";
  const seen: string[] = [];
  render(<Page seen={seen} />);
  await act(async () => { screen.getByRole("button", { name: "Analyze" }).click(); });
  expect(seen).toEqual(["leaderboard:?view=leaderboard", "analyze:?view=analyze"]);
  expect(window.location.search).toBe("?view=analyze");
  nav.search = undefined;
  act(/** Let Next report the new query. */ () => replaceUrl("/?view=analyze"));
  expect(seen).toEqual(["leaderboard:?view=leaderboard", "analyze:?view=analyze"]);
});

// A router navigation reloads the whole page when the server answers from another build.
it("switches tabs without a router navigation", async () => {
  window.history.replaceState(null, "", "/?view=leaderboard");
  render(<Page seen={[]} />);
  await act(async () => { screen.getByRole("button", { name: "Analyze" }).click(); });
  expect(screen.getByText("analyze")).toBeInTheDocument();
  expect(nav.replace).not.toHaveBeenCalled();
});

it("follows a view another part of the page writes into the URL", async () => {
  window.history.replaceState(null, "", "/?view=leaderboard");
  render(<Page seen={[]} />);
  act(() => replaceUrl("/?view=prompts&previous_analysis=a1"));
  expect(screen.getByText("prompts")).toBeInTheDocument();
  act(() => replaceUrl("/?view=unknown"));
  expect(screen.getByText("tasks")).toBeInTheDocument();
});

/** Shows the group and issue the page follows. */
function Selection() {
  return <>
    <p>group {useUrlParam("group", "g1") ?? "none"}</p>
    <p>issue {useUrlParam("issue", "i1") ?? "none"}</p>
  </>;
}

it("starts a parameter at the server's value and follows later in-page writes", () => {
  window.history.replaceState(null, "", "/?view=runs&group=g1");
  render(<Selection />);
  expect(screen.getByText("group g1")).toBeInTheDocument();
  act(() => replaceUrl("/?view=runs&group=g2"));
  expect(screen.getByText("group g2")).toBeInTheDocument();
  act(() => replaceUrl("/"));
  expect(screen.getByText("group none")).toBeInTheDocument();
});

it.each([
  { url: "/?view=runs&group=g2&issue=i2", group: "g2", issue: "i2" },
  { url: "/", group: "none", issue: "none" },
])("restores group $group and issue $issue from $url", /** Ignore retained parameters on the first commit. */ ({ url, group, issue }) => {
  window.history.replaceState(null, "", url);

  render(<Selection />);

  expect(screen.getByText(`group ${group}`)).toBeInTheDocument();
  expect(screen.getByText(`issue ${issue}`)).toBeInTheDocument();
});

it("builds each tab's URL the way a switch writes it", () => {
  const search = "?docs=benchmarks&docsBlock=&view=runs&group=g1";
  expect(viewHref("/b/1", search, "runs")).toBe("/b/1?docs=benchmarks&docsBlock=&view=runs&group=g1");
  expect(viewHref("/b/1", search, "analyze")).toBe("/b/1?docs=benchmarks&docsBlock=&view=analyze");
  expect(viewHref("/b/1", search, "tasks")).toBe("/b/1?docs=benchmarks&docsBlock=");
  expect(viewHref("/b/1", "?view=runs", "tasks")).toBe("/b/1");
});
