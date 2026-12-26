"use client";

/**
 * ModuleHost — the only thing that knows how to turn a layout config into
 * rendered modules.
 *
 * Per instance it does five things, in order, and refuses to render if any
 * of them fails:
 *
 *   1. resolve   — moduleId → manifest, or an error card
 *   2. validate  — instance config → zod, or an error card
 *   3. project   — envelope → exactly `manifest.requires`, or an error card
 *   4. gate      — envelope → exactly `manifest.writes`, no-oped if read-only
 *   5. load      — `manifest.load()` behind Suspense + an error boundary
 *
 * Step 3's error card is the important one. A module that needs data the host
 * did not supply is a *contract* bug, and the fix is to widen `ResourceMap`
 * and have the host pass it — never to let the module fetch it itself. So the
 * failure is loud and names the missing key, rather than degrading into an
 * empty state that someone "fixes" with an import.
 */

import { Component, Suspense, useCallback, useEffect, useMemo, useState, type ReactNode } from "react";

import { cn } from "@/lib/utils";

import { MODULE_COMPONENTS, MODULE_REGISTRY } from "./registry";
import { ACTION_CAPABILITY } from "./types";
import type {
  ActionEnvelope,
  ActionKey,
  LayoutConfig,
  ModuleCapabilities,
  ModuleInstanceConfig,
  ResourceEnvelope,
  ResourceKey,
} from "./types";

/* ── failure surfaces ─────────────────────────────────────────────────── */

function ModuleError({ title, detail }: { title: string; detail: string }) {
  return (
    <div className="m-3 rounded-[var(--radius)] border border-err bg-err-dim p-3">
      <div className="text-[12.5px] font-semibold text-err">{title}</div>
      <div className="mt-1 font-mono text-[11.5px] leading-relaxed text-muted">
        {detail}
      </div>
    </div>
  );
}

function ModuleSkeleton() {
  return (
    <div className="flex items-center gap-2 p-3 font-mono text-[11.5px] text-faint">
      <span className="pulse-dot h-1.5 w-1.5 rounded-full bg-accent" />
      loading module…
    </div>
  );
}

class ModuleBoundary extends Component<
  { moduleId: string; onModuleDrawn?: () => void; children: ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  render() {
    if (this.state.error) {
      return (
        <>
          <ModuleError
            title={`Module "${this.props.moduleId}" crashed`}
            detail={this.state.error.message}
          />
          <Drawn onDrawn={this.props.onModuleDrawn} />
        </>
      );
    }
    return this.props.children;
  }
}

/** Notify the page once the module or its fallback card commits; Suspense holds it until lazy code draws. */
function Drawn({ onDrawn }: { onDrawn?: () => void }) {
  useEffect(() => { onDrawn?.(); }, [onDrawn]);
  return null;
}

/* ── projection ───────────────────────────────────────────────────────── */

/* Exported for direct test: step 4 is the security property (a write a viewer
   may not perform is replaced, not merely hidden), and asserting it through a
   rendered module only ever proves the module hid its own button. */

export type Projection =
  | { ok: true; data: Record<string, unknown> }
  | { ok: false; missing: readonly ResourceKey[] };

export function projectData(
  requires: readonly ResourceKey[],
  envelope: ResourceEnvelope,
): Projection {
  const data: Record<string, unknown> = {};
  const missing: ResourceKey[] = [];
  for (const key of requires) {
    const value = envelope[key];
    if (value === undefined) missing.push(key);
    else data[key] = value;
  }
  return missing.length > 0 ? { ok: false, missing } : { ok: true, data };
}

/** A write that exists in the contract but is not available to this viewer. */
const NOOP_ASYNC = async () => {};
const NOOP_SYNC = () => {};

export function projectActions(
  writes: readonly ActionKey[],
  envelope: ActionEnvelope,
  capabilities: ModuleCapabilities,
): Record<string, unknown> {
  const actions: Record<string, unknown> = {};
  for (const key of writes) {
    const required = ACTION_CAPABILITY[key];
    const permitted = required === null || capabilities[required];
    const supplied = envelope[key];
    if (permitted && supplied) {
      actions[key] = supplied;
    } else {
      // Navigation intents are synchronous; mutations return a promise. The
      // no-op must keep the same shape or a module awaiting it would throw.
      actions[key] = required === null ? NOOP_SYNC : NOOP_ASYNC;
    }
  }
  return actions;
}

/* ── single instance ──────────────────────────────────────────────────── */

interface InstanceProps {
  instance: ModuleInstanceConfig;
  resources: ResourceEnvelope;
  actions: ActionEnvelope;
  capabilities: ModuleCapabilities;
  missingResourceFallback?: (missing: readonly ResourceKey[]) => ReactNode;
  onModuleDrawn?: (instanceId: string) => void;
}

export function ModuleInstance({
  instance,
  resources,
  actions,
  capabilities,
  missingResourceFallback,
  onModuleDrawn,
}: InstanceProps) {
  const manifest = MODULE_REGISTRY[instance.moduleId];

  // Computed unconditionally (hooks cannot be), empty when there is no
  // manifest to declare a write surface.
  const projectedActions = useMemo(
    () => (manifest ? projectActions(manifest.writes, actions, capabilities) : {}),
    [manifest, actions, capabilities],
  );
  const noteDrawn = useCallback(
    () => onModuleDrawn?.(instance.instanceId),
    [instance.instanceId, onModuleDrawn],
  );

  const drawn = <Drawn onDrawn={onModuleDrawn ? noteDrawn : undefined} />;
  if (!manifest) {
    return (
      <>
        <ModuleError
          title="Unknown module"
          detail={`Layout references "${instance.moduleId}", which is not in the registry.`}
        />
        {drawn}
      </>
    );
  }

  const parsed = manifest.configSchema.safeParse(instance.config);
  if (!parsed.success) {
    return (
      <>
        <ModuleError
          title={`Invalid config for "${manifest.id}"`}
          detail={parsed.error.issues
            .map((i) => `${i.path.join(".") || "(root)"}: ${i.message}`)
            .join("; ")}
        />
        {drawn}
      </>
    );
  }

  const projected = projectData(manifest.requires, resources);
  if (!projected.ok) {
    // `undefined` means the surface did not claim this absence; falling
    // through to ModuleError keeps it from rendering as empty space.
    const fallback = missingResourceFallback?.(projected.missing);
    if (fallback !== undefined) return <>{fallback}{drawn}</>;
    return (
      <>
        <ModuleError
          title={`Unsatisfied data requirement in "${manifest.id}"`}
          detail={`This host did not supply: ${projected.missing.join(", ")}. Modules cannot fetch their own data — either the host must provide it, or the module's manifest is wrong.`}
        />
        {drawn}
      </>
    );
  }

  const LazyModule = MODULE_COMPONENTS[manifest.id];
  if (!LazyModule) {
    return (
      <>
        <ModuleError
          title={`Module "${manifest.id}" has no component`}
          detail="Registered manifest with no lazy component — the registry is out of sync."
        />
        {drawn}
      </>
    );
  }

  return (
    <ModuleBoundary moduleId={manifest.id} onModuleDrawn={noteDrawn}>
      <Suspense fallback={<ModuleSkeleton />}>
        <LazyModule
          instanceId={instance.instanceId}
          config={parsed.data}
          data={projected.data}
          actions={projectedActions}
          capabilities={capabilities}
        />
        <Drawn onDrawn={noteDrawn} />
      </Suspense>
    </ModuleBoundary>
  );
}

/* ── slot ─────────────────────────────────────────────────────────────── */

export interface ModuleHostProps {
  layout: LayoutConfig;
  /** Which named slot of the layout to render. */
  slot: string;
  resources: ResourceEnvelope;
  actions: ActionEnvelope;
  capabilities: ModuleCapabilities;
  className?: string;
  /** Rendered to the right of the tab strip, e.g. a model chip. */
  toolbar?: ReactNode;
  initialTabId?: string;
  /** A change opens `initialTabId` again, unless the open tab is one that `staysOpen`. */
  reopenKey?: string;
  additionalTabs?: readonly { id: string; title: string; content: ReactNode; staysOpen?: boolean }[];
  /** Content the host puts under a module in its own tab, by instance id. */
  below?: Readonly<Record<string, ReactNode>>;
  missingResourceFallback?: (missing: readonly ResourceKey[]) => ReactNode;
  /** Called once every module the shown slot renders has drawn, including error cards and extra tabs. */
  onModuleDrawn?: () => void;
  /** The page's own box scrolls this stack slot, so the slot makes no scroll box of its own. */
  pageScrolls?: boolean;
}

export function ModuleHost({
  layout,
  slot,
  resources,
  actions,
  capabilities,
  className,
  toolbar,
  missingResourceFallback,
  initialTabId,
  reopenKey,
  additionalTabs = [],
  below,
  onModuleDrawn,
  pageScrolls,
}: ModuleHostProps) {
  const slotConfig = layout.slots[slot];
  const [selectedTab, setSelectedTab] = useState(initialTabId);
  const [openedFor, setOpenedFor] = useState(reopenKey);
  const tabIds = slotConfig?.presentation === "tabs"
    ? [...slotConfig.instances.map((instance) => instance.instanceId), ...additionalTabs.map((tab) => tab.id)]
    : [];
  const activeTabId = slotConfig?.presentation === "tabs"
    ? (selectedTab && tabIds.includes(selectedTab) ? selectedTab : tabIds[0] ?? "")
    : undefined;
  const requiredIds = !slotConfig
    ? []
    : slotConfig.presentation === "stack"
      ? slotConfig.instances.map((instance) => instance.instanceId)
      : activeTabId ? [activeTabId] : [];
  const instanceKey = slotConfig
    ? slotConfig.instances.map((instance) => `${instance.instanceId}:${instance.moduleId}`).join(",")
    : "missing";
  const drawnKey = `${layout.id}\u0000${slot}\u0000${instanceKey}\u0000${activeTabId ?? ""}`;
  const [drawn, setDrawn] = useState<{ key: string; ids: ReadonlySet<string> }>(() => ({ key: drawnKey, ids: new Set() }));
  const drawnIds = drawn.key === drawnKey ? drawn.ids : new Set<string>();
  /** Count each drawn instance for the current layout and notify once every required module has drawn. */
  const noteModuleDrawn = useCallback((instanceId: string) => {
    setDrawn((current) => {
      const ids = current.key === drawnKey ? current.ids : new Set<string>();
      if (ids.has(instanceId)) return current.key === drawnKey ? current : { key: drawnKey, ids };
      return { key: drawnKey, ids: new Set(ids).add(instanceId) };
    });
  }, [drawnKey]);
  const allDrawn = requiredIds.every((id) => drawnIds.has(id));
  useEffect(() => {
    if (allDrawn) onModuleDrawn?.();
  }, [allDrawn, drawnKey, onModuleDrawn]);
  if (openedFor !== reopenKey) {
    setOpenedFor(reopenKey);
    if (!additionalTabs.some((tab) => tab.id === selectedTab && tab.staysOpen)) setSelectedTab(initialTabId);
  }

  if (!slotConfig) {
    return (
      <ModuleError
        title="Empty slot"
        detail={`Layout "${layout.id}" has no slot named "${slot}".`}
      />
    );
  }

  const titleFor = (instance: ModuleInstanceConfig) =>
    instance.title ?? MODULE_REGISTRY[instance.moduleId]?.name ?? instance.moduleId;

  if (slotConfig.presentation === "tabs") {
    const tabs = [
      ...slotConfig.instances.map((instance) => ({ id: instance.instanceId, title: titleFor(instance) })),
      ...additionalTabs,
    ];
    const active = tabs.find((tab) => tab.id === selectedTab) ?? tabs[0];
    const moduleInstance = slotConfig.instances.find((instance) => instance.instanceId === active.id);
    const extra = additionalTabs.find((tab) => tab.id === active.id);
    return (
      <div className={cn("flex min-h-0 flex-col", className)}>
        <div className={cn(
          "flex shrink-0 items-center gap-1 border-b border-border bg-panel px-3",
          toolbar ? "min-h-[37px] flex-wrap py-1" : "h-[37px]",
        )}>
          <div className="flex gap-0.5" role="tablist" aria-label={layout.name}>
            {tabs.map((tab) => (
              <button
                key={tab.id}
                type="button"
                role="tab"
                id={`${tab.id}-tab`}
                aria-selected={tab.id === active.id}
                aria-controls={`${tab.id}-panel`}
                onClick={() => setSelectedTab(tab.id)}
                className={cn(
                  "rounded-md px-2.5 py-1 text-[12.5px] font-medium transition-colors duration-100",
                  tab.id === active.id
                    ? "bg-elev2 text-text"
                    : "text-muted hover:bg-elev hover:text-text",
                )}
              >
                {tab.title}
              </button>
            ))}
          </div>
          <div className="flex-1" />
          {toolbar}
        </div>
        <div
          className="min-h-0 flex-1 overflow-y-auto"
          role="tabpanel"
          id={`${active.id}-panel`}
          aria-labelledby={`${active.id}-tab`}
        >
          {moduleInstance ? <ModuleInstance
            key={moduleInstance.instanceId}
            instance={moduleInstance}
            resources={resources}
            actions={actions}
            capabilities={capabilities}
            missingResourceFallback={missingResourceFallback}
            onModuleDrawn={noteModuleDrawn}
          /> : extra?.content}
          {moduleInstance ? null : <Drawn onDrawn={() => noteModuleDrawn(active.id)} />}
          {below?.[active.id]}
        </div>
      </div>
    );
  }

  return (
    <div className={cn("flex min-h-0 flex-col", className)}>
      {toolbar ? (
        <div className="flex h-[37px] shrink-0 items-center gap-2 border-b border-border bg-panel px-3">
          <span className="section-label">{layout.slots[slot] ? slot : ""}</span>
          <div className="flex-1" />
          {toolbar}
        </div>
      ) : null}
      <div className={cn("min-h-0 flex-1", !pageScrolls && "overflow-y-auto")}>
        {slotConfig.instances.map((instance) => (
          <ModuleInstance
            key={instance.instanceId}
            instance={instance}
            resources={resources}
            actions={actions}
            capabilities={capabilities}
            missingResourceFallback={missingResourceFallback}
            onModuleDrawn={noteModuleDrawn}
          />
        ))}
      </div>
    </div>
  );
}
