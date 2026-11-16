import { useState } from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ViewTab } from "@/components/view-tab";
import { CUSTOM_BENCHMARK_VIEWS, type BenchmarkView } from "@/lib/benchmark-views";
import { DocsProvider, useDocs } from "./docs-context";
import { DOCS_TARGETS, docsTargetFallbackPath, docsTargetHostsPath, type DocsTargetKey } from "./docs-targets";

const navigation = vi.hoisted(/** Create the pathname the mocked router reports. */ () => ({ pathname: "/benchmarks/custom/b1" }));
vi.mock("next/navigation", /** Provide the navigation test mock. */ () => ({
  useSearchParams: /** Return the mocked search params. */ () => new URLSearchParams(window.location.search),
  usePathname: /** Return the mocked pathname. */ () => navigation.pathname,
  useRouter: /** Return the mocked router. */ () => ({ push: vi.fn(), replace: vi.fn() }),
}));

beforeEach(/** Reset the page and the scroll stub before each test. */ () => {
  window.history.replaceState(null, "", "/benchmarks/custom/b1");
  Element.prototype.scrollIntoView = vi.fn();
});
afterEach(cleanup);

const ANALYZE_KEYS = DOCS_TARGETS.filter(/** Keep the Analyze board's section rows. */ (row) => row.slug === "analyze").map(/** Name the key. */ (row) => row.key);

/** A benchmark page stand-in: the real tab links over views, with the anchor mounted only in one of them. */
function Page({ anchor, mountedIn, tabs = true }: { anchor: DocsTargetKey; mountedIn: BenchmarkView; tabs?: boolean }) {
  const docs = useDocs();
  const [view, setView] = useState<BenchmarkView>("tasks");
  return (
    <>
      <button onClick={/** Reveal the anchor in the app. */ () => docs.showInApp(anchor)}>Reveal</button>
      {tabs ? (
        <div role="tablist">
          {(["tasks", "analyze", "qa"] as const).map(/** Draw one tab. */ (id) => (
            <ViewTab key={id} view={id} selected={view === id} onSelect={setView} docsFollowTarget={id === "qa" ? "task-qa" : undefined}>{id}</ViewTab>
          ))}
        </div>
      ) : null}
      {tabs && view === mountedIn ? <section data-docs-target={anchor} tabIndex={-1}>Mounted section</section> : null}
    </>
  );
}

/** Press Reveal and let the provider's observer see the page the tab switch mounts. */
async function reveal() {
  await act(async () => { fireEvent.click(screen.getByText("Reveal")); });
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

it("switches to the Task QA tab for a Task QA reveal", /** The Task QA tab toggle matched nothing while it was a link tab. */ async () => {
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
  await act(async () => { view.rerender(<DocsProvider><Page anchor="analyze-cost" mountedIn="analyze" /></DocsProvider>); });
  expect(screen.getByRole("tab", { name: "analyze" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByText("Mounted section")).toHaveFocus();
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
  expect(docsTargetFallbackPath("benchmark-tabs", "/benchmarks")).toBe(true);
});
