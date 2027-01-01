import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { IdentityProvider } from "@/lib/identity";
import { PRESETS } from "@/lib/identity-store";

import { TasksNavShell } from "./tasks-nav-shell";
import type { TasksSectionMeta } from "./tasks-sections";

vi.mock("./tasks-extensions", /** Compose extensions with and without a Follow key. */ () => ({
  EXTRA_TASKS_SECTIONS: [
    { id: "sandboxes", label: "Agent Control Plane", audience: "owner", docsFollowTarget: "sandboxes-home" },
    { id: "probe", label: "Probe" },
  ] as const satisfies readonly TasksSectionMeta[],
}));

afterEach(cleanup);

it("keeps core Follow targets and uses each extension's optional key", /** Check the rendered Hub links. */ () => {
  render(
    <IdentityProvider initialIdentity={PRESETS.admin}>
      <TasksNavShell section="tasks">Tasks pane</TasksNavShell>
    </IdentityProvider>,
  );

  /** Read the target the docs listener sees on a sidebar link. */
  const target = (name: string) => screen.getByRole("link", { name }).getAttribute("data-docs-follow-target");
  expect(target("My benchmarks")).toBe("tasks-custom-benchmarks");
  expect(target("Tasks")).toBe("tasks-table");
  expect(target("Evals")).toBe("tasks-evals");
  expect(target("Eval library")).toBe("tasks-eval-library");
  expect(target("EDD")).toBe("tasks-edd");
  expect(target("Workflows")).toBe("tasks-agent-traces");
  expect(target("Refinements")).toBe("tasks-refinements");
  expect(target("Probe")).toBeNull();
  expect(target("Agent Control Plane")).toBe("sandboxes-home");
});
