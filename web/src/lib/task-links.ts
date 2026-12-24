/** The task page's sections, in the order the page scrolls through them. */
export const TASK_SECTIONS = ["instruction", "criteria", "start", "environment", "files", "runs", "gate"] as const;

export type TaskSection = (typeof TASK_SECTIONS)[number];

/** Whether *value* names a task page section. */
export function isTaskSection(value: string | undefined): value is TaskSection {
  return (TASK_SECTIONS as readonly string[]).includes(value ?? "");
}

/** The one address of a task, optionally scrolled to a section, a file or an exact job. */
export function taskPageHref(
  taskId: string,
  options: { readonly view?: TaskSection; readonly file?: string; readonly job?: string } = {},
): string {
  const params = new URLSearchParams();
  if (options.job) params.set("job", options.job);
  if (options.view) params.set("view", options.view);
  if (options.file) params.set("file", options.file);
  const search = params.toString();
  return `/tasks/${taskId}${search ? `?${search}` : ""}`;
}
