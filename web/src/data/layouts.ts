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

import type { LayoutConfig } from "@/modules/types";

/** The contributor workbench (SPEC §6.4 screen 1). Authoring left, run right. */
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

export const LAYOUTS: Readonly<Record<string, LayoutConfig>> = {
  [workbenchLayout.id]: workbenchLayout,
  [trialReviewLayout.id]: trialReviewLayout,
};
