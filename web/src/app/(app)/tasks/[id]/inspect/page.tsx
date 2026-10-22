import { redirect } from "next/navigation";

import { taskPageHref } from "@/lib/task-links";

/** Keep old inspect links working: the task page's Files section now shows the bundle. */
export default async function TaskInspectPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ file?: string }>;
}) {
  const { id } = await params;
  const { file } = await searchParams;
  return redirect(taskPageHref(id, { view: "files", file }));
}
