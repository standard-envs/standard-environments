import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import * as fixtures from "@/data/fixtures";
import { trialReviewLayout, workbenchLayout } from "@/data/layouts";

import { ModuleHost, ModuleInstance, projectActions, projectData } from "./host";
import type {
  ActionEnvelope,
  LayoutConfig,
  ModuleCapabilities,
  ResourceEnvelope,
} from "./types";

/**
 * `ModuleHost` is the only place that turns a layout config into rendered
 * modules, and its five steps are the contract every module depends on. Two
 * of them are worth more than the rest:
 *
 *   • step 3 (project) is the loud failure that stops a module from growing
 *     its own data path when the host does not supply what it declared;
 *   • step 4 (gate) is the security property -- a write a viewer may not
 *     perform is *replaced with a no-op*, not merely hidden, so a module
 *     cannot mutate by ignoring `capabilities`.
 */

const CAPS: Record<"admin" | "contributor" | "lab", ModuleCapabilities> = {
  admin: { canWrite: true, canReview: true, isAdmin: true, isOwner: true },
  contributor: { canWrite: true, canReview: false, isAdmin: false, isOwner: false },
  lab: { canWrite: false, canReview: false, isAdmin: false, isOwner: false },
};

const resources: ResourceEnvelope = {
  task: fixtures.task,
  criteria: fixtures.criteria,
  trials: fixtures.trials,
  transcript: fixtures.transcript,
  grade: fixtures.grade,
};

/* ── step 3: projection ───────────────────────────────────────────────── */

describe("projectData", () => {
  it("hands over exactly the declared keys, and nothing wider", () => {
    const result = projectData(["transcript"], resources);
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(Object.keys(result.data)).toEqual(["transcript"]);
      expect(result.data.transcript).toBe(fixtures.transcript);
    }
  });

  it("names every missing key rather than the first one", () => {
    const result = projectData(["transcript", "grade", "task"], { task: fixtures.task });
    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.missing).toEqual(["transcript", "grade"]);
  });

  it("treats an empty requirement list as satisfied", () => {
    expect(projectData([], {})).toEqual({ ok: true, data: {} });
  });
});

/* ── step 4: capability gating ────────────────────────────────────────── */

describe("projectActions", () => {
  it("passes through a write the viewer is permitted to make", () => {
    const setGroundTruth = vi.fn(async () => {});
    const actions = projectActions(
      ["grade.setGroundTruth"],
      { "grade.setGroundTruth": setGroundTruth },
      CAPS.admin,
    );
    expect(actions["grade.setGroundTruth"]).toBe(setGroundTruth);
  });

  it("replaces -- does not merely hide -- a write the viewer may not make", async () => {
    const setGroundTruth = vi.fn(async () => {});
    const actions = projectActions(
      ["grade.setGroundTruth"],
      { "grade.setGroundTruth": setGroundTruth },
      CAPS.contributor, // canReview: false
    );

    expect(actions["grade.setGroundTruth"]).not.toBe(setGroundTruth);
    await (actions["grade.setGroundTruth"] as () => Promise<void>)();
    expect(setGroundTruth).not.toHaveBeenCalled();
  });

  it("keeps catalog refresh for an admin and strips it from a contributor", async () => {
    const refreshCatalog = vi.fn(async () => ["openai"]);
    const refreshModels = vi.fn(async () => []);
    const writes = {
      "credentials.refreshCatalog": refreshCatalog,
      "credentials.refreshModels": refreshModels,
    };
    const admin = projectActions(
      ["credentials.refreshCatalog", "credentials.refreshModels"],
      writes,
      CAPS.admin,
    );
    expect(admin["credentials.refreshCatalog"]).toBe(refreshCatalog);
    expect(admin["credentials.refreshModels"]).toBe(refreshModels);
    const contributor = projectActions(
      ["credentials.refreshCatalog", "credentials.refreshModels"],
      writes,
      CAPS.contributor,
    );
    expect(contributor["credentials.refreshModels"]).toBe(refreshModels);
    expect(contributor["credentials.refreshCatalog"]).not.toBe(refreshCatalog);
    await (contributor["credentials.refreshCatalog"] as () => Promise<void>)();
    expect(refreshCatalog).not.toHaveBeenCalled();
  });

  it("strips every write for a read-only viewer", async () => {
    const setInstruction = vi.fn(async () => {});
    const setTitle = vi.fn(async () => {});
    const actions = projectActions(
      ["task.setInstruction", "task.setTitle"],
      { "task.setInstruction": setInstruction, "task.setTitle": setTitle },
      CAPS.lab,
    );

    await (actions["task.setInstruction"] as () => Promise<void>)();
    await (actions["task.setTitle"] as () => Promise<void>)();
    expect(setInstruction).not.toHaveBeenCalled();
    expect(setTitle).not.toHaveBeenCalled();
  });

  /** A no-op that returns undefined would throw the moment a module awaits it. */
  it("keeps the shape of a stripped write: mutations stay thenable", () => {
    const actions = projectActions(["task.setTitle"], {}, CAPS.lab);
    const result = (actions["task.setTitle"] as () => unknown)();
    expect(result).toBeInstanceOf(Promise);
  });

  it("keeps navigation intents synchronous and ungated", () => {
    const openTrial = vi.fn();
    const actions = projectActions(
      ["ui.openTrial"],
      { "ui.openTrial": openTrial },
      CAPS.lab,
    );
    (actions["ui.openTrial"] as (id: string) => void)("trl_1");
    expect(openTrial).toHaveBeenCalledWith("trl_1");
  });

  it("substitutes a no-op when the host supplies nothing, even if permitted", () => {
    const actions = projectActions(["ui.openCriterion"], {}, CAPS.admin);
    expect(() => (actions["ui.openCriterion"] as (id: string) => void)("c1")).not.toThrow();
  });

  it("never returns a key the module did not declare", () => {
    const actions = projectActions(
      ["ui.openTrial"],
      { "ui.openTrial": vi.fn(), "task.setTitle": vi.fn() },
      CAPS.admin,
    );
    expect(Object.keys(actions)).toEqual(["ui.openTrial"]);
  });
});

/* ── failure surfaces ─────────────────────────────────────────────────── */

describe("ModuleInstance failure cards", () => {
  it("names an unregistered module id", () => {
    render(
      <ModuleInstance
        instance={{ instanceId: "i1", moduleId: "does-not-exist", config: {} }}
        resources={resources}
        actions={{}}
        capabilities={CAPS.admin}
      />,
    );
    expect(screen.getByText("Unknown module")).toBeInTheDocument();
    expect(screen.getByText(/"does-not-exist"/)).toBeInTheDocument();
  });

  it("names the offending field when instance config fails its schema", () => {
    render(
      <ModuleInstance
        instance={{
          instanceId: "i2",
          moduleId: "transcript-viewer",
          config: { density: "spacious" },
        }}
        resources={resources}
        actions={{}}
        capabilities={CAPS.admin}
      />,
    );
    expect(
      screen.getByText('Invalid config for "transcript-viewer"'),
    ).toBeInTheDocument();
    expect(screen.getByText(/density/)).toBeInTheDocument();
  });

  /**
   * The important card. A module missing data is a contract bug, and the fix
   * is to widen `ResourceMap` -- never to let the module fetch. The message
   * has to say so, because the alternative is someone "fixing" an empty panel
   * with an import.
   */
  it("names the missing resource and says modules cannot fetch", () => {
    render(
      <ModuleInstance
        instance={{ instanceId: "i3", moduleId: "grade-panel", config: {} }}
        resources={{ criteria: fixtures.criteria }}
        actions={{}}
        capabilities={CAPS.admin}
      />,
    );
    expect(
      screen.getByText('Unsatisfied data requirement in "grade-panel"'),
    ).toBeInTheDocument();
    expect(screen.getByText(/did not supply: grade/)).toBeInTheDocument();
    expect(screen.getByText(/Modules cannot fetch their own data/)).toBeInTheDocument();
  });

  it("lets a surface name an expected lifecycle absence without weakening the contract", () => {
    render(
      <ModuleInstance
        instance={{ instanceId: "i3", moduleId: "grade-panel", config: {} }}
        resources={{ criteria: fixtures.criteria }}
        actions={{}}
        capabilities={CAPS.admin}
        missingResourceFallback={(missing) => (
          <p>Awaiting ingestion: {missing.join(", ")}</p>
        )}
      />,
    );

    expect(screen.getByText("Awaiting ingestion: grade")).toBeInTheDocument();
    expect(
      screen.queryByText('Unsatisfied data requirement in "grade-panel"'),
    ).not.toBeInTheDocument();
  });

  it("still reports the gap when the surface declines to claim the absence", () => {
    render(
      <ModuleInstance
        instance={{ instanceId: "i4", moduleId: "grade-panel", config: {} }}
        resources={{ criteria: fixtures.criteria }}
        actions={{}}
        capabilities={CAPS.admin}
        missingResourceFallback={() => undefined}
      />,
    );

    expect(
      screen.getByText('Unsatisfied data requirement in "grade-panel"'),
    ).toBeInTheDocument();
  });
});

/* ── the whole path ───────────────────────────────────────────────────── */

describe("ModuleInstance, end to end", () => {
  it("lazy-loads a module and renders it with its projected data", async () => {
    render(
      <ModuleInstance
        instance={{ instanceId: "wb-transcript", moduleId: "transcript-viewer", config: {} }}
        resources={resources}
        actions={{}}
        capabilities={CAPS.admin}
      />,
    );

    expect(await screen.findByText("claude-sonnet-4-5")).toBeInTheDocument();
    expect(screen.getByText("final answer")).toBeInTheDocument();
  });

  it("applies schema defaults rather than the raw config object", async () => {
    // `showTokens` defaults to false, so token counts must not render even
    // though the fixture steps carry them.
    render(
      <ModuleInstance
        instance={{ instanceId: "t", moduleId: "transcript-viewer", config: {} }}
        resources={resources}
        actions={{}}
        capabilities={CAPS.admin}
      />,
    );
    await screen.findByText("claude-sonnet-4-5");
    expect(screen.queryByText(/↓/)).not.toBeInTheDocument();
  });

  it("gates the ground-truth affordance on can_review, from the host down", async () => {
    const setGroundTruth = vi.fn(async () => {});
    const actions: ActionEnvelope = { "grade.setGroundTruth": setGroundTruth };
    const instance = {
      instanceId: "gp",
      moduleId: "grade-panel",
      config: { showGroundTruth: true, collapsePassing: false, animateScore: false },
    };

    const { unmount } = render(
      <ModuleInstance
        instance={instance}
        resources={resources}
        actions={actions}
        capabilities={CAPS.contributor}
      />,
    );
    expect(await screen.findByText(/Recording ground-truth annotations requires reviewer access/)).toBeInTheDocument();
    unmount();

    render(
      <ModuleInstance
        instance={instance}
        resources={resources}
        actions={actions}
        capabilities={CAPS.admin}
      />,
    );
    const controls = await screen.findAllByText("ground truth");
    expect(controls.length).toBeGreaterThan(0);

    await userEvent.click(screen.getAllByRole("button", { name: "0.5" })[0]);
    expect(setGroundTruth).toHaveBeenCalledWith(expect.any(String), 0.5);
  });
});

/* ── slots ────────────────────────────────────────────────────────────── */

describe("ModuleHost", () => {
  it("reports a slot the layout does not define", () => {
    render(
      <ModuleHost
        layout={workbenchLayout}
        slot="nope"
        resources={resources}
        actions={{}}
        capabilities={CAPS.admin}
      />,
    );
    expect(screen.getByText("Empty slot")).toBeInTheDocument();
  });

  it("renders a tabs slot one instance at a time and switches on click", async () => {
    render(
      <ModuleHost
        layout={workbenchLayout}
        slot="run"
        resources={resources}
        actions={{}}
        capabilities={CAPS.admin}
      />,
    );

    const tabs = screen.getAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual(["Transcript", "Grades"]);
    expect(await screen.findByText("final answer")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("tab", { name: "Grades" }));
    expect(await screen.findByText(fixtures.grade.total.toFixed(2))).toBeInTheDocument();
    expect(screen.queryByText("final answer")).not.toBeInTheDocument();
  });

  it("renders every instance of a stack slot at once", async () => {
    const { author, criteria } = workbenchLayout.slots;
    const stacked = { ...workbenchLayout, slots: { author: { ...author, instances: [...author.instances, ...criteria.instances] } } };
    render(
      <ModuleHost
        layout={stacked}
        slot="author"
        resources={resources}
        actions={{}}
        capabilities={CAPS.admin}
      />,
    );
    // instruction-editor and criteria-list, both present, no tablist.
    expect(await screen.findByText(fixtures.criteria.criteria[0].statement)).toBeInTheDocument();
    expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
  });

  it("prefers an instance title over the manifest name", () => {
    render(
      <ModuleHost
        layout={trialReviewLayout}
        slot="grading"
        resources={resources}
        actions={{}}
        capabilities={CAPS.admin}
      />,
    );
    // `tr-criteria` overrides "Criteria" with "Rubric" in the layout.
    expect(screen.getByRole("tab", { name: "Rubric" })).toBeInTheDocument();
  });

  it("survives a layout whose tab index outruns the instance list", async () => {
    const shrinking: LayoutConfig = {
      ...workbenchLayout,
      slots: {
        run: {
          presentation: "tabs",
          instances: [workbenchLayout.slots.run.instances[0]],
        },
      },
    };
    render(
      <ModuleHost
        layout={shrinking}
        slot="run"
        resources={resources}
        actions={{}}
        capabilities={CAPS.admin}
      />,
    );
    expect(await screen.findByText("final answer")).toBeInTheDocument();
  });
});

it("selects the host's failure Logs tab without mounting other tabs", async () => {
  render(<ModuleHost layout={workbenchLayout} slot="run" resources={resources}
    actions={{}} capabilities={CAPS.admin} initialTabId="wb-logs"
    additionalTabs={[{ id: "wb-logs", title: "Logs", content: <pre>Docker pull access denied</pre> }]} />);
  expect(screen.getByRole("tab", { name: "Logs" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByRole("tabpanel", { name: "Logs" })).toHaveTextContent("Docker pull access denied");
  await userEvent.click(screen.getByRole("tab", { name: "Transcript" }));
  expect(screen.queryByText("Docker pull access denied")).not.toBeInTheDocument();
});

it.each([["transcript", "Transcript", "Logs"], ["live", "Live", "Live"]])(
  "moves a reader on %s to the tab a new reopenKey opens on, unless their tab stays open", (_name, on, endsOn) => {
    /** The run pane before and after its run has failed. */
    const pane = (failed: boolean) => (
      <ModuleHost layout={workbenchLayout} slot="run" resources={resources} actions={{}} capabilities={CAPS.admin}
        initialTabId={failed ? "logs" : undefined} reopenKey={String(failed)}
        additionalTabs={[{ id: "live", title: "Live", content: null, staysOpen: true }, { id: "logs", title: "Logs", content: null }]} />
    );
    const { rerender } = render(pane(false));
    fireEvent.click(screen.getByRole("tab", { name: on }));
    rerender(pane(true));
    expect(screen.getByRole("tab", { name: endsOn })).toHaveAttribute("aria-selected", "true");
    fireEvent.click(screen.getByRole("tab", { name: "Transcript" }));
    rerender(pane(true));
    expect(screen.getByRole("tab", { name: "Transcript" })).toHaveAttribute("aria-selected", "true");
  },
);

it("does not mount log readers before the Logs tab is selected", async () => {
  const mounted = vi.fn();
  function LogReader() { mounted(); return <pre>retained stdout</pre>; }
  render(<ModuleHost layout={workbenchLayout} slot="run" resources={resources}
    actions={{}} capabilities={CAPS.admin}
    additionalTabs={[{ id: "wb-logs", title: "Logs", content: <LogReader /> }]} />);
  expect(mounted).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("tab", { name: "Logs" }));
  expect(screen.getByText("retained stdout")).toBeInTheDocument();
});

it("puts the host's own content under a module only while that module's tab is open", async () => {
  render(<ModuleHost layout={workbenchLayout} slot="run" resources={resources}
    actions={{}} capabilities={CAPS.admin} below={{ "wb-transcript": <p>the transcript of each agent</p> }}
    additionalTabs={[{ id: "wb-logs", title: "Logs", content: <pre>retained stdout</pre> }]} />);
  expect(screen.getByRole("tabpanel", { name: "Transcript" })).toHaveTextContent("the transcript of each agent");
  await userEvent.click(screen.getByRole("tab", { name: "Logs" }));
  expect(screen.queryByText("the transcript of each agent")).not.toBeInTheDocument();
});

it("draws its tab strip as bold pills that arrows walk without switching", () => {
  render(<ModuleHost layout={workbenchLayout} slot="run" resources={resources} actions={{}} capabilities={CAPS.admin}
    additionalTabs={[{ id: "wb-logs", title: "Logs", content: null }]} />);
  const tabs = screen.getAllByRole("tab");
  expect(tabs.map((tab) => tab.tabIndex)).toEqual([0, ...tabs.slice(1).map(() => -1)]);
  expect(tabs[0]).toHaveClass("font-bold", "bg-accent-dim", "text-accent");
  expect(tabs.at(-1)).toHaveClass("font-bold", "text-muted");
  tabs[0]!.focus();
  fireEvent.keyDown(tabs[0]!, { key: "End" });
  expect(tabs.at(-1)).toHaveFocus();
  expect(tabs.at(-1)).toHaveAttribute("aria-selected", "false");
});
