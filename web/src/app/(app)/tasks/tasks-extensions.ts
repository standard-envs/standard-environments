import type { TasksSectionMeta } from "./tasks-sections";

/** Additional Evaluations sections composed at build time; empty in public core. */
export const EXTRA_TASKS_SECTIONS = [] as const satisfies readonly TasksSectionMeta[];

export type ExtraTasksSection = (typeof EXTRA_TASKS_SECTIONS)[number]["id"];
