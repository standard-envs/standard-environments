import { render, renderHook, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Component, type ComponentProps, type ReactNode } from "react";
import { expect, it, vi } from "vitest";

import { CATALOG_BENCHMARK_VIEWS } from "@/lib/benchmark-views";
import { useMarkContent } from "@/lib/page-reads";
import { visitFresh } from "@/test/beacons";

import { BenchmarkAnalyze, TaskQa, useTabCode } from "./lazy-tabs";

/** The tabs whose module has been evaluated, in order. */
const asked = vi.hoisted(() => [] as string[]);
// Production's App Router loader, which throws a failed load to the error boundary.
vi.mock("next/dynamic", async () => ({ default: (await vi.importActual<{ default: unknown }>("next/dist/shared/lib/app-dynamic")).default }));
vi.mock("@/components/benchmark-analyze", () => {
  asked.push("analyze");
  return {
    /** A tab whose file is gone. */
    get BenchmarkAnalyze(): never { throw Object.assign(new Error("Failed to load chunk"), { name: "ChunkLoadError" }); },
  };
});
vi.mock("@/components/task-qa", () => ({
  /** A tab whose code arrives and breaks. */
  get TaskQa(): never { throw new Error("broken tab"); },
}));

/** Shows what an error boundary was handed. */
class Boundary extends Component<{ children: ReactNode }, { message?: string }> {
  state: { message?: string } = {};
  /** Keep the thrown message. */
  static getDerivedStateFromError(error: Error) { return { message: error.message }; }
  /** The children until one of them throws. */
  render() { return this.state.message ? <p>caught: {this.state.message}</p> : this.props.children; }
}

// Break: a linked view's code waiting for the content mark. First, while no module is loaded yet.
it("asks for a linked view's code at once, before any content is drawn", async () => {
  renderHook(() => useTabCode("analyze", CATALOG_BENCHMARK_VIEWS));
  await vi.dynamicImportSettled();
  expect(asked).toEqual(["analyze"]);
});

// Break: a test that opens no tab still loads every tab's code, 200 ms after its page draws.
it("asks for no other tab's code in a test that sets no idle callback", () => {
  vi.useFakeTimers({ toFake: ["setTimeout"] });
  visitFresh("/benchmarks/idle");
  renderHook(() => { useTabCode("tasks", CATALOG_BENCHMARK_VIEWS); useMarkContent(true); });
  const waiting = vi.getTimerCount();
  vi.useRealTimers();
  expect(waiting).toBe(0);
});

// Break: a missing file reaching the page's error screen, or a Reload that reloads nothing.
it("says the tab could not be loaded when its code does not arrive, and Reload reloads", async () => {
  const reload = vi.fn();
  render(<BenchmarkAnalyze {...({} as ComponentProps<typeof BenchmarkAnalyze>)} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("This tab could not be loaded. Reload the page to open it.");
  vi.stubGlobal("location", { reload });
  await userEvent.setup().click(screen.getByRole("button", { name: "Reload" }));
  vi.unstubAllGlobals();
  expect(reload).toHaveBeenCalledOnce();
});

// Break: every failure read as a missing file.
it("leaves any other failure to the error boundary", async () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  render(<Boundary><TaskQa {...({} as ComponentProps<typeof TaskQa>)} /></Boundary>);
  expect(await screen.findByText("caught: broken tab")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  vi.restoreAllMocks();
});
