"use client";

import "./hero-ui-components.css";

import { TaskInspectorController } from "@/app/(app)/tasks/[id]/inspect/task-inspector";

import { HeroTaskInspectorView } from "./hero-task-inspector-view";

export function UiLabTaskInspector({ taskId }: { taskId: string }) {
  return <TaskInspectorController taskId={taskId} View={HeroTaskInspectorView} />;
}
