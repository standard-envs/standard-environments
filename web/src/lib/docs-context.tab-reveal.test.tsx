import { useState } from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ViewTab } from "@/components/view-tab";
import { CUSTOM_BENCHMARK_VIEWS, type BenchmarkView } from "@/lib/benchmark-views";
import { DocsProvider, useDocs } from "./docs-context";
import { DOCS_TARGETS, docsTargetFallbackPath, docsTargetHostsPath, type DocsTargetKey } from "./docs-targets";

const navigation = vi.hoisted(/** Create the pathname the mocked router reports. */ () => ({ pathname: "/benchmarks/custom/b1", push: vi.fn() }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({
  useSearchParams: /** Return the mocked search params. */ () => new URLSearchParams(window.location.search),
  usePathname: /** Return the mocked pathname. */ () => navigation.pathname,
  useRouter: /** Return the mocked router. */ () => ({ push: navigation.push, replace: vi.fn() }),
}));

beforeEach(/** Reset the page and the scroll stub before each test. */ () => {
  window.history.replaceState(null, "", "/benchmarks/custom/b1");
  Element.prototype.scrollIntoView = vi.fn();
  navigation.push.mockClear();
});
afterEach(cleanup);

const ANALYZE_KEYS = DOCS_TARGETS.filter(/** Keep the Analyze board's section rows. */ (row) => row.slug === "analyze").map(/** Name the key. */ (row) => row.key);

/** A benchmark page stand-in: the real tab links over views, with the anchor mounted only in one of them.
 * Like the real pages, a tab switch changes the tab classes and swaps the view's content. */
function Page({ anchor, mountedIn, tabs = true, initialView = "tasks" }: { anchor: DocsTargetKey; mountedIn: BenchmarkView; tabs?: boolean; initialView?: BenchmarkView }) {
  const docs = useDocs();
  const [view, setView] = useState<BenchmarkView>(initialView);
  return (
    <>
      <button onClick={/** Reveal the anchor in the app. */ () => docs.showInApp(anchor)}>Reveal</button>
      {tabs ? (
        <div role="tablist">
          {(["tasks", "analyze", "qa"] as const).map(/** Draw one tab. */ (id) => (
            <ViewTab key={id} view={id} selected={view === id} onSelect={setView} className={view === id ? "tab-on" : "tab-off"} docsFollowTarget={id === "qa" ? "task-qa" : undefined}>{id}</ViewTab>
          ))}
        </div>
      ) : null}
      {tabs ? <div key={view}>{view} content</div> : null}
      {tabs && view === mountedIn ? <section data-docs-target={anchor} tabIndex={-1}>Mounted section</section> : null}
    </>
  );
}

/** Press Reveal and let the provider's observer see the page the tab switch mounts. */
async function reveal() {
  await act(/** Click Reveal. */ async () => { fireEvent.click(screen.getByText("Reveal")); });
}

for (const pathname of ["/benchmarks/custom/b1", "/benchmarks/b1"]) {
  it.each(ANALYZE_KEYS)(`switches ${pathname} to the Analyze tab and focuses %s`, /** An Analyze section is only mounted under its tab. */ async (key) => {
    navigation.pathname = pathname; window.history.replaceState(null, "", pathname);
    render(<DocsProvider><Page anchor={key} mountedIn="analyze" /></DocsProvider>);
    expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "false");
    await reveal();
    expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText("Mounted section")).toHaveFocus();
  });
}

it("switches to the Task QA tab for a Task QA reveal", /** Task QA's tab is selected like any other benchmark tab. */ async () => {
  render(<DocsProvider><Page anchor="task-qa" mountedIn="qa" /></DocsProvider>);
  await reveal();
  expect(screen.getByRole("tab", { name: "qa" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByText("Mounted section")).toHaveFocus();
});

it("leaves the tabs alone when the section is already on screen", /** A mounted anchor is focused without touching the tab strip. */ async () => {
  render(<DocsProvider><Page anchor="analyze-cost" mountedIn="tasks" /></DocsProvider>);
  await reveal();
  expect(screen.getByRole("tab", { name: "tasks" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "false");
  expect(screen.getByText("Mounted section")).toHaveFocus();
});

it("waits on the library list and opens the Analyze tab once a benchmark page mounts", /** The list hosts the Analyze rows with no tab to click, so the reveal stays pending there. */ async () => {
  navigation.pathname = "/benchmarks"; window.history.replaceState(null, "", "/benchmarks");
  const view = render(<DocsProvider><Page anchor="analyze-cost" mountedIn="analyze" tabs={false} /></DocsProvider>);
  await reveal();
  navigation.pathname = "/benchmarks/b1"; window.history.pushState(null, "", "/benchmarks/b1");
  await act(/** Open a benchmark page. */ async () => { view.rerender(<DocsProvider><Page anchor="analyze-cost" mountedIn="analyze" /></DocsProvider>); });
  expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByText("Mounted section")).toHaveFocus();
});

it("opens its tab once, so a tab the user picks next stays when the section cannot mount", /** A reveal whose anchor never mounts must not pull the user back to its tab. */ async () => {
  navigation.pathname = "/benchmarks/b1"; window.history.replaceState(null, "", "/benchmarks/b1");
  render(<DocsProvider><Page anchor="analyze-cost" mountedIn="qa" /></DocsProvider>);
  await reveal();
  expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "true");
  await act(/** Pick the Tasks tab. */ async () => { fireEvent.click(screen.getByRole("tab", { name: "tasks" })); });
  expect(screen.getByRole("tab", { name: "tasks" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "false");
});

it("counts a tab found already open as its click, so a tab the user picks next stays", /** An Analyze board still loading has its tab open and no section to show. */ async () => {
  navigation.pathname = "/benchmarks/b1"; window.history.replaceState(null, "", "/benchmarks/b1");
  render(<DocsProvider><Page anchor="analyze-cost" mountedIn="qa" initialView="analyze" /></DocsProvider>);
  await reveal();
  expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "true");
  await act(/** Pick the Tasks tab. */ async () => { fireEvent.click(screen.getByRole("tab", { name: "tasks" })); });
  expect(screen.getByRole("tab", { name: "tasks" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "false");
});

it("opens its tab again when the user leaves a benchmark and reopens it with the reveal pending", /** The click is spent per visit, so a remounted page on the same path still gets it. */ async () => {
  navigation.pathname = "/benchmarks/b1"; window.history.replaceState(null, "", "/benchmarks/b1");
  const view = render(<DocsProvider><Page key="first" anchor="analyze-cost" mountedIn="qa" /></DocsProvider>);
  await reveal();
  expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "true");
  navigation.pathname = "/benchmarks"; window.history.pushState(null, "", "/benchmarks");
  await act(/** Return to the library list. */ async () => { view.rerender(<DocsProvider><Page key="library" anchor="analyze-cost" mountedIn="qa" tabs={false} /></DocsProvider>); });
  navigation.pathname = "/benchmarks/b1"; window.history.pushState(null, "", "/benchmarks/b1");
  await act(/** Reopen the same benchmark. */ async () => { view.rerender(<DocsProvider><Page key="second" anchor="analyze-cost" mountedIn="qa" /></DocsProvider>); });
  expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "true");
});

it("opens its tab on the next benchmark while the reveal is still pending",/** The one click is per page, so a second benchmark still gets its Analyze tab. */ async () => {
  navigation.pathname = "/benchmarks/b1"; window.history.replaceState(null, "", "/benchmarks/b1");
  const view = render(<DocsProvider><Page key="b1" anchor="analyze-cost" mountedIn="qa" /></DocsProvider>);
  await reveal();
  await act(/** Pick the Tasks tab. */ async () => { fireEvent.click(screen.getByRole("tab", { name: "tasks" })); });
  expect(screen.getByRole("tab", { name: "tasks" })).toHaveAttribute("aria-selected", "true");
  navigation.pathname = "/benchmarks/b2"; window.history.pushState(null, "", "/benchmarks/b2");
  await act(/** Open another benchmark. */ async () => { view.rerender(<DocsProvider><Page key="b2" anchor="analyze-cost" mountedIn="qa" /></DocsProvider>); });
  expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "true");
});

it.each(["benchmark-tabs", ...ANALYZE_KEYS] as const)("opens the benchmark library from an analysis report for %s", /** A report has no tab strip or board, so the reveal falls back instead of waiting on it. */ async (key) => {
  navigation.pathname = "/benchmarks/analyses/a1"; window.history.replaceState(null, "", "/benchmarks/analyses/a1");
  render(<DocsProvider><Page anchor={key} mountedIn="tasks" tabs={false} /></DocsProvider>);
  await reveal();
  expect(navigation.push).toHaveBeenCalledWith("/benchmarks");
});

it("names a view each tab-hosted row can open, and the Analyze rows share one", /** A row's view must be one a benchmark page offers. */ () => {
  const views = new Set<string>(CUSTOM_BENCHMARK_VIEWS);
  for (const row of DOCS_TARGETS) if ("view" in row) expect(views.has(row.view), row.key).toBe(true);
  for (const key of ANALYZE_KEYS) expect(DOCS_TARGETS.find(/** Match the row. */ (row) => row.key === key), key).toMatchObject({ view: "analyze" });
  expect(DOCS_TARGETS.find(/** Match the row. */ (row) => row.key === "task-qa")).toMatchObject({ view: "qa" });
});

it("hosts the public benchmark page's tab strip on a benchmark page only", /** The strip is not on the library list or the private benchmark pages. */ () => {
  expect(docsTargetHostsPath("benchmark-tabs", "/benchmarks/b1")).toBe(true);
  expect(docsTargetHostsPath("benchmark-tabs", "/benchmarks")).toBe(false);
  expect(docsTargetHostsPath("benchmark-tabs", "/benchmarks/custom")).toBe(false);
  expect(docsTargetHostsPath("benchmark-tabs", "/benchmarks/custom/b1")).toBe(false);
  expect(docsTargetHostsPath("benchmark-tabs", "/benchmarks/analyses/a1")).toBe(false);
  expect(docsTargetFallbackPath("benchmark-tabs", "/benchmarks")).toBe(true);
  expect(docsTargetHostsPath("benchmark-tabs", "/benchmarks/benchmark/")).toBe(true);
  expect(docsTargetHostsPath("benchmark-tabs", "/benchmarks/b1/history")).toBe(false);
  expect(docsTargetHostsPath("custom-benchmark-tabs", "/benchmarks/custom/b1/")).toBe(true);
  expect(docsTargetHostsPath("custom-benchmark-tabs", "/benchmarks/custom/b1/history")).toBe(false);
});

it.each(ANALYZE_KEYS)("hosts %s on the benchmark pages and the library, not on an analysis report", /** A report mounts neither the tab strip nor the board. */ (key) => {
  for (const path of ["/benchmarks", "/benchmarks/b1", "/benchmarks/custom/b1"]) expect(docsTargetHostsPath(key, path), path).toBe(true);
  expect(docsTargetHostsPath(key, "/benchmarks/analyses/a1")).toBe(false);
});
