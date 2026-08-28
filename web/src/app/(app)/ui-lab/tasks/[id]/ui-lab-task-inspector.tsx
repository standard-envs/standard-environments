"use client";

import "./hero-ui-components.css";

import { useEffect } from "react";

import { TaskInspectorController } from "@/app/(app)/tasks/[id]/inspect/task-inspector";

import { HeroTaskInspectorView } from "./hero-task-inspector-view";

export function UiLabTaskInspector({ taskId }: { taskId: string }) {
  useEffect(() => {
    const root = document.documentElement;
    root.classList.add("ui-lab-sky");
    return () => root.classList.remove("ui-lab-sky");
  }, []);

  return <TaskInspectorController taskId={taskId} View={HeroTaskInspectorView} />;
}
