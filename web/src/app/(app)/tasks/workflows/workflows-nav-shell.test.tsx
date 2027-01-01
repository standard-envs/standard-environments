import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { EXTRA_TASKS_SECTIONS } from "../tasks-extensions";
import TraceGroupPage from "../traces/[groupId]/page";
import * as identityStore from "@/lib/identity-store";
import { liveWrapper } from "@/lib/live-events.test-support";

const navState = vi.hoisted(() => ({ pathname: "/tasks/workflows/wf-1", search: "" }));

vi.mock("next/navigation", () => ({
  usePathname: () => navState.pathname,
  useSearchParams: () => new URLSearchParams(navState.search),
}));

vi.mock("../traces/[groupId]/trace-group", () => ({
  TraceGroupView: ({ groupId }: { groupId: string }) => <div data-testid="trace-group">{groupId}</div>,
}));

import { isWorkflowRoundPath, workflowRoundHref } from "./workflow-addresses";
import { activeWorkflowsSection, WorkflowsNavShell } from "./workflows-nav-shell";

const WF = "f0000000-0000-4000-8000-000000000001";

beforeEach(() => {
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  navState.pathname = `/tasks/workflows/${WF}`;
  navState.search = "";
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it.each([
  [`/tasks/workflows/${WF}`, "", "workflows"],
  [`/tasks/workflows/${WF}`, "view=log", "workflows"],
  [`/tasks/workflows/${WF}/lanes/web`, "", "workflows"],
  [`/tasks/workflows/${WF}/runs/run-1`, "session=s1", "workflows"],
  [`/tasks/workflows/${WF}/rounds/r1`, "", "workflows"],
  [`/tasks/workflows/${WF}/rounds/r1`, "from=refinements", "refinements"],
  [`/tasks/workflows/${WF}/rounds/r1`, "from=other", "workflows"],
  [`/tasks/workflows/${WF}/rounds/r1`, "from=refinements&from=refinements", "workflows"],
  [`/tasks/workflows/${WF}/rounds/r1`, "from=refinements&from=other", "workflows"],
  [`/tasks/workflows/${WF}/rounds/r1/eval`, "from=refinements", "workflows"],
  [`/tasks/workflows/${WF}/settings`, "lane=web", "workflows"],
  [`/tasks/workflows/${WF}/refine`, "", "workflows"],
])("selects %s?%s as %s in the Hub rail", /** Check the current link for this route. */ (pathname, search, expected) => {
  expect(activeWorkflowsSection(pathname, new URLSearchParams(search).getAll("from"))).toBe(expected);
  navState.pathname = pathname;
  navState.search = search;
  const { Wrapper } = liveWrapper();
  render(
    <WorkflowsNavShell>
      <div data-testid="child">page</div>
    </WorkflowsNavShell>,
    { wrapper: Wrapper },
  );
  const nav = screen.getByRole("navigation", { name: "Hub sections" });
  const label = expected === "refinements" ? "Refinements" : "Workflows";
  const other = expected === "refinements" ? "Workflows" : "Refinements";
  expect(within(nav).getByRole("link", { name: label })).toHaveAttribute("aria-current", "page");
  expect(within(nav).getByRole("link", { name: other })).not.toHaveAttribute("aria-current");
  expect(within(nav).getByRole("link", { name: "My benchmarks" })).not.toHaveTextContent(/\d/);
  expect(within(nav).getByRole("link", { name: "Tasks" })).not.toHaveTextContent(/\d/);
  expect(within(nav).getByRole("link", { name: "Eval library" })).toHaveAttribute("data-docs-follow-target", "tasks-eval-library");
  expect(within(nav).getByRole("link", { name: "EDD" })).toHaveAttribute("data-docs-follow-target", "tasks-edd");
  expect(within(nav).getByRole("link", { name: "Workflows" })).toHaveAttribute("data-docs-follow-target", "tasks-agent-traces");
  expect(within(nav).getAllByRole("link")).toHaveLength(7 + EXTRA_TASKS_SECTIONS.length);
  expect(screen.getByTestId("child")).toHaveTextContent("page");
});

it("reveals the active Hub link on mobile viewports", /** Check that Refinements scrolls into view. */ () => {
  const scrollIntoView = vi.fn();
  const originalScroll = Element.prototype.scrollIntoView;
  const originalMatchMedia = window.matchMedia;
  Element.prototype.scrollIntoView = scrollIntoView;
  window.matchMedia = vi.fn().mockReturnValue({ matches: true } as MediaQueryList);
  try {
    navState.pathname = `/tasks/workflows/${WF}/rounds/r1`;
    navState.search = "from=refinements";
    const { Wrapper } = liveWrapper();
    render(
      <WorkflowsNavShell>
        <div>page</div>
      </WorkflowsNavShell>,
      { wrapper: Wrapper },
    );
    expect(scrollIntoView).toHaveBeenCalledWith({ inline: "nearest", block: "nearest" });
    expect(scrollIntoView.mock.contexts[0]).toBe(
      within(screen.getByRole("navigation", { name: "Hub sections" })).getByRole("link", { name: "Refinements" }),
    );
  } finally {
    Element.prototype.scrollIntoView = originalScroll;
    window.matchMedia = originalMatchMedia;
  }
});

it("wraps TraceGroupPage in the Hub rail with Workflows active and no counts", /** Check the rail around a trace group. */ async () => {
  const page = await TraceGroupPage({ params: Promise.resolve({ groupId: "g-1" }) });
  const { Wrapper } = liveWrapper();
  render(page, { wrapper: Wrapper });
  const nav = screen.getByRole("navigation", { name: "Hub sections" });
  expect(within(nav).getByRole("link", { name: "Workflows" })).toHaveAttribute("aria-current", "page");
  expect(within(nav).getByRole("link", { name: "Tasks" })).not.toHaveTextContent(/\d/);
  expect(screen.getByTestId("trace-group")).toHaveTextContent("g-1");
});

it("keeps isWorkflowRoundPath in sync with workflowRoundHref", () => {
  expect(isWorkflowRoundPath(workflowRoundHref(WF, "r1"))).toBe(true);
  expect(isWorkflowRoundPath(workflowRoundHref(WF, "r1") + "/")).toBe(true);
  expect(isWorkflowRoundPath(workflowRoundHref(WF, "r1") + "/eval")).toBe(false);
});

it("reveals the active Hub link when resized from desktop to mobile", /** Check scrolling and listener cleanup. */ () => {
  const scrollIntoView = vi.fn();
  const originalScroll = Element.prototype.scrollIntoView;
  const originalMatchMedia = window.matchMedia;
  const listeners = new Set<() => void>();
  const media = {
    matches: false,
    addEventListener: vi.fn((_event: string, listener: () => void) => listeners.add(listener)),
    removeEventListener: vi.fn((_event: string, listener: () => void) => listeners.delete(listener)),
  };
  Element.prototype.scrollIntoView = scrollIntoView;
  window.matchMedia = vi.fn().mockReturnValue(media as unknown as MediaQueryList);
  try {
    navState.pathname = `/tasks/workflows/${WF}/rounds/r1`;
    navState.search = "from=refinements";
    const { Wrapper } = liveWrapper();
    const view = render(
      <WorkflowsNavShell>
        <div>page</div>
      </WorkflowsNavShell>,
      { wrapper: Wrapper },
    );
    expect(scrollIntoView).not.toHaveBeenCalled();
    media.matches = true;
    for (const listener of listeners) listener();
    expect(scrollIntoView).toHaveBeenCalledWith({ inline: "nearest", block: "nearest" });
    expect(scrollIntoView.mock.contexts[0]).toBe(
      within(screen.getByRole("navigation", { name: "Hub sections" })).getByRole("link", { name: "Refinements" }),
    );
    view.unmount();
    expect(media.removeEventListener).toHaveBeenCalledTimes(1);
    expect(listeners.size).toBe(0);
  } finally {
    Element.prototype.scrollIntoView = originalScroll;
    window.matchMedia = originalMatchMedia;
  }
});
