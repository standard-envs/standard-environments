/**
 * Layout configs.
 *
 * These live in the data layer because that is where they will come from: the
 * server's `projects` service owns "module layout config" (SPEC §7), which is
 * the ~10% of the dead world object that survives. They are plain data — no
 * imports from `src/modules` beyond the type — so a project can ship its own
 * without a deploy.
 *
 * Note what is NOT here: a bespoke component per surface. The workbench and
 * the trial view are the same four modules arranged differently, with
 * different per-instance config. That is the whole point of SPEC §6.3.4.
 */

import { callModelsGuideHref } from "@/lib/guide-links";
import type { LayoutConfig } from "@/modules/types";

/** The contributor workbench (SPEC §6.4 screen 1). Task sections left, run right. */
export const workbenchLayout: LayoutConfig = {
  id: "workbench.default",
  name: "Contributor workbench",
  slots: {
    author: {
      presentation: "stack",
      instances: [
        {
          instanceId: "wb-instruction",
          moduleId: "instruction-editor",
          config: { minRows: 7, showProvenanceHint: true },
        },
      ],
    },
    criteria: {
      presentation: "stack",
      instances: [
        {
          instanceId: "wb-criteria",
          moduleId: "criteria-list",
          config: { groupByDimension: true, showWeights: true, showPaths: true },
        },
      ],
    },
    run: {
      presentation: "tabs",
      instances: [
        {
          instanceId: "wb-transcript",
          moduleId: "transcript-viewer",
          config: { showTimings: true, showTokens: true, showThinking: true },
        },
        {
          instanceId: "wb-grades",
          moduleId: "grade-panel",
          config: { showGroundTruth: false, collapsePassing: true, animateScore: true },
        },
      ],
    },
  },
};

/**
 * Trial review (SPEC §6.4 screen 2). Same modules, different arrangement and
 * config: ground-truth capture is on, thinking steps are hidden, the score
 * animation is off because a reviewer working a queue does not want it.
 */
export const trialReviewLayout: LayoutConfig = {
  id: "trial.review",
  name: "Trial review",
  slots: {
    transcript: {
      presentation: "stack",
      instances: [
        {
          instanceId: "tr-transcript",
          moduleId: "transcript-viewer",
          config: {
            showTimings: true,
            showThinking: false,
            expandPayloads: false,
            density: "dense",
          },
        },
      ],
    },
    /**
     * The verifier's own verdict, for a trial the platform actually ran.
     *
     * A separate slot rather than a third tab beside the two below, because
     * the two below are fed from the preview fixtures and this one is fed from
     * `GET /trials/{id}/rewards` plus the `reward-details.json` trace. A slot
     * per data source is what lets the trial page mount the one it has: an API
     * trial has a verifier verdict and no authored rubric, and hosting both in
     * one slot would put a loud missing-resource card next to real content.
     *
     * `showGate: false` — the nop/oracle ladder is a fact about the *task*
     * version, and it has its own panel on the task page (SPEC R9: a panel
     * that showed one scope as the other is the confusion to prevent).
     */
    verifier: {
      presentation: "stack",
      instances: [
        {
          instanceId: "tr-verifier",
          moduleId: "verifier-panel",
          config: {
            showGate: false,
            collapsePassing: false,
            showReasoning: true,
            showWeights: true,
          },
        },
      ],
    },
    grading: {
      presentation: "tabs",
      instances: [
        {
          instanceId: "tr-grades",
          moduleId: "grade-panel",
          config: {
            showGroundTruth: true,
            collapsePassing: false,
            animateScore: false,
          },
        },
        {
          instanceId: "tr-criteria",
          moduleId: "criteria-list",
          title: "Rubric",
          config: {
            groupByDimension: true,
            showPaths: false,
            defaultExpanded: false,
            kinds: ["judge"],
          },
        },
      ],
    },
  },
};


/**
 * The diagnostics surface (SPEC §8.4a — benchmarks as the teaching surface).
 *
 * Trajectory on the left, the three diagnostic instruments tabbed on the
 * right. They are tabbed rather than stacked because they answer escalating
 * questions — what scored, why it failed, how hard the task is — and a reader
 * arrives wanting the first.
 *
 * Note what this is not: a bespoke page. It is four modules and a JSON object,
 * exactly like the workbench and trial review above it.
 */
export const diagnosticsLayout: LayoutConfig = {
  id: "bench.diagnostics",
  name: "Trajectory and diagnostics",
  slots: {
    trajectory: {
      presentation: "stack",
      instances: [
        {
          instanceId: "dx-trajectory",
          moduleId: "trajectory-viewer",
          config: {
            showScene: false,
            showMinimap: true,
            expandResults: false,
            showCost: true,
            density: "comfortable",
          },
        },
      ],
    },
    diagnostics: {
      presentation: "tabs",
      instances: [
        {
          instanceId: "dx-verifier",
          moduleId: "verifier-panel",
          config: { showGate: true, collapsePassing: true, showReasoning: true },
        },
        {
          instanceId: "dx-failures",
          moduleId: "failure-modes",
          config: { showMatrix: true, showTaxonomy: true, showPending: true },
        },
        {
          instanceId: "dx-hints",
          moduleId: "hint-ladder",
          config: { showScalars: true, showRuns: true, showProvenance: true },
        },
      ],
    },
  },
};

/**
 * User settings (SPEC §8.4j). One slot, one module, and that is not a sign the
 * layout is pointless -- it is what makes the settings page the same kind of
 * thing as the workbench. A second section (notifications, defaults, spend
 * ceilings) is an entry in this array rather than a rewrite of the page.
 */
export const settingsLayout: LayoutConfig = {
  id: "settings.default",
  name: "User settings",
  slots: {
    main: {
      presentation: "stack",
      instances: [
        {
          instanceId: "settings-credentials",
          moduleId: "credential-vault",
          config: {
            showTierNotice: true,
            allowAdd: true,
            allowRevoke: true,
            allowEdit: true,
            allowUsageCheck: true,
            callModelsGuideHref: callModelsGuideHref("/settings"),
          },
        },
        {
          instanceId: "settings-endpoints",
          moduleId: "self-hosted-servers",
          config: {},
        },
      ],
    },
  },
};

/** Explicit comparison route; intentionally absent from the default draft editor. */
export const forkComparisonLayout: LayoutConfig = {
  id: "fork.comparison",
  name: "Parent vs fork comparison",
  slots: {
    main: {
      presentation: "stack",
      instances: [
        {
          instanceId: "fork-diff",
          moduleId: "fork-comparison",
          config: {},
        },
      ],
    },
  },
};

export const LAYOUTS: Readonly<Record<string, LayoutConfig>> = {
  [workbenchLayout.id]: workbenchLayout,
  [trialReviewLayout.id]: trialReviewLayout,
  [diagnosticsLayout.id]: diagnosticsLayout,
  [settingsLayout.id]: settingsLayout,
  [forkComparisonLayout.id]: forkComparisonLayout,
};
