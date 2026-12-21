import { cleanup, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { CorpusTaskPage } from "@/data/dataset-client";

import { EMPTY_PAGE, mockPageDefaults, mockTaskLists, ownTask, renderPage } from "./page.test-support";

const routerPush = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

beforeEach(mockPageDefaults);

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  routerPush.mockReset();
});

it("names each fork's original benchmark", async () => {
  const fork = ownTask({
    id: "fork-0",
    name: "widget-fork",
    title: "Widget",
    provenance: "benchmark_reference",
    sourceBenchmark: "acme/suite",
  });
  mockTaskLists(() => EMPTY_PAGE, () => Promise.resolve({ items: [fork], total: 1, limit: 50, offset: 0 }));

  renderPage({ section: "tasks" });

  const section = await screen.findByRole("region", { name: "Forks" });
  expect(await within(section).findByRole("columnheader", { name: "Benchmark" })).toBeVisible();
  expect(within(section).getByRole("cell", { name: "suite" })).toBeVisible();
});

/** Forks retain paging and selection when the viewport resets for the next page. */
it("scrolls forks after four rows and starts each page at the top", async () => {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    return { height: this.tagName === "THEAD" ? 30 : 60 } as DOMRect;
  });
  const firstForkPage: CorpusTaskPage = {
    items: Array.from({ length: 50 }, (_, index) => ownTask({
      id: `fork-${index}`,
      name: `fork-${index}`,
      title: `Fork ${index}`,
      provenance: "benchmark_reference",
    })),
    total: 52,
    limit: 50,
    offset: 0,
  };
  const secondForkPage: CorpusTaskPage = {
    items: Array.from({ length: 2 }, (_, index) => ownTask({
      id: `fork-${index + 50}`,
      name: `fork-${index + 50}`,
      title: `Fork ${index + 50}`,
      provenance: "benchmark_reference",
    })),
    total: 52,
    limit: 50,
    offset: 50,
  };
  let forkCalls = 0;
  mockTaskLists(() => EMPTY_PAGE, () => Promise.resolve(
    forkCalls++ === 0 ? firstForkPage : secondForkPage,
  ));
  const user = userEvent.setup();

  renderPage({ section: "tasks" });

  const section = await screen.findByRole("region", { name: "Forks" });
  const viewport = await within(section).findByRole("region", { name: "Fork tasks" });
  expect(viewport).toHaveStyle({ maxHeight: "270px" });
  expect(viewport).toHaveAttribute("tabindex", "0");
  expect(within(viewport).getAllByRole("row")).toHaveLength(51);
  expect(viewport.querySelector("thead")).toHaveClass("sticky", "top-0");
  const pages = within(section).getByRole("navigation", { name: "Fork pages" });
  const next = within(pages).getByRole("button", { name: "Next forks" });
  expect(pages).not.toContainElement(viewport);
  expect(viewport).not.toContainElement(next);

  await user.click(within(viewport).getByRole("checkbox", { name: "Select Fork 0" }));
  expect(screen.getByRole("region", { name: "Run selection" })).toHaveTextContent("1 task version");
  viewport.scrollTop = 180;
  await user.click(next);

  expect(await within(section).findByText("Fork 50")).toBeInTheDocument();
  const nextViewport = within(section).getByRole("region", { name: "Fork tasks" });
  expect(nextViewport).not.toBe(viewport);
  expect(nextViewport.scrollTop).toBe(0);
  expect(nextViewport).toHaveStyle({ maxHeight: "150px" });
  expect(within(nextViewport).getAllByRole("row")).toHaveLength(3);
  expect(nextViewport.querySelector("thead")).toHaveClass("sticky", "top-0");
  expect(screen.getByRole("region", { name: "Run selection" })).toHaveTextContent("1 task version");
  expect(within(pages).getByRole("button", { name: "Previous forks" })).toBeEnabled();
  expect(within(pages).getByRole("button", { name: "Next forks" })).toBeDisabled();
  expect(pages).not.toContainElement(nextViewport);
});
