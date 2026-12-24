"use client";

import dynamic from "next/dynamic";
import { type ComponentType, useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import type { BenchmarkView } from "@/lib/benchmark-views";
import { afterContent } from "@/lib/page-reads";

/** The page's own loading line, while a tab's code is on its way. */
function TabLoading() {
  return <p role="status" className="p-4 font-mono text-[11.5px] text-faint">loading…</p>;
}

// Review note: no in-app guide sentence; the line says what happened and what to do (STA-1571 ruling).
/** A tab whose code did not arrive, after a release or a dropped network: a reload gets it. */
function TabNotLoaded() {
  return (
    <p role="alert" className="flex flex-wrap items-center gap-2 p-4 text-[13px] text-warn">
      This tab could not be loaded. Reload the page to open it.
      <Button size="sm" onClick={() => window.location.reload()}>Reload</Button>
    </p>
  );
}

// Review note: Turbopack's loader turns every failed script or stylesheet into a ChunkLoadError,
// so any other error here comes from the tab's own code and has to stay an error.
/** Answer a failed code download with the Reload line; any other error stays an error. */
function notLoaded(error: Error) {
  if (error.name !== "ChunkLoadError") throw error;
  return TabNotLoaded;
}

/** One tab whose code loads on use: asked ahead by `ask`, or by the first render of `Tab` that needs it. */
function onUse<P extends object>(load: () => Promise<ComponentType<P>>, Lazy: ComponentType<P>) {
  let Loaded: ComponentType<P> | undefined;
  /** Draws at once when the code is in, since React holds a lazy component back 300 ms; one choice a mount. */
  function Tab(props: P) {
    const [Shown] = useState(() => Loaded ?? Lazy);
    return <Shown {...props} />;
  }
  /** Ask for the code; a failure shows nothing, and the tab's own load tries again. */
  const ask = () => void load().then((code) => { Loaded = code; }, () => {});
  return { Tab, ask };
}

// Each import() stands twice on purpose: only one written inside dynamic() is preloaded by a direct link's server
// render. The two are built apart, so a tab drawn before its early request lands can fetch up to 10 kB twice.
const analyze = onUse(
  () => import("./benchmark-analyze").then((m) => m.BenchmarkAnalyze),
  dynamic(() => import("./benchmark-analyze").then((m) => m.BenchmarkAnalyze).catch(notLoaded), { loading: TabLoading }),
);
const taskQa = onUse(
  () => import("./task-qa").then((m) => m.TaskQa),
  dynamic(() => import("./task-qa").then((m) => m.TaskQa).catch(notLoaded), { loading: TabLoading }),
);

export const BenchmarkAnalyze = analyze.Tab;
export const TaskQa = taskQa.Tab;

/** The views whose tab loads its code on use. */
const ON_USE: Partial<Record<BenchmarkView, () => void>> = { analyze: analyze.ask, qa: taskQa.ask };

/** Ask for a linked view's code at once, and for every tab of *views* in idle time once the content is on screen,
 *  so that a release cannot take a tab from a page left open. */
export function useTabCode(view: BenchmarkView, views: readonly BenchmarkView[]) {
  useEffect(/** A linked view's code is wanted now. */ () => ON_USE[view]?.(), [view]);
  // Review note: every tab is asked, Task QA also for viewers without it: main sends them that code
  // before the rows, here it follows them. No cancel on unmount: the ask only keeps code.
  useEffect(/** The rest once, behind the drawn content. */ () => afterContent(() => {
    /** Ask for each of this page's tabs that loads on use. */
    const ask = () => views.forEach((tab) => ON_USE[tab]?.());
    if (typeof window.requestIdleCallback === "function") window.requestIdleCallback(ask);
    else setTimeout(ask, 200); // Safari has no idle callback: one short wait lets the content paint.
  }), [views]);
}
