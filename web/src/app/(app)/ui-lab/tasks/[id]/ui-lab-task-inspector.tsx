"use client";

import {
  TaskInspectorController,
  TaskInspectorView,
} from "@/app/(app)/tasks/[id]/inspect/task-inspector";

export function UiLabTaskInspector({ taskId }: { taskId: string }) {
  return <TaskInspectorController taskId={taskId} View={TaskInspectorView} />;
}
