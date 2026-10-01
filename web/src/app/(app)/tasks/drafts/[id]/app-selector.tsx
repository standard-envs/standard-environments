"use client";

import { useEffect, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import type { AppSelectionCatalog } from "@/data/authoring-client";

interface AppSelectorProps {
  readonly catalog: AppSelectionCatalog;
  readonly selectedSlugs: readonly string[];
  readonly initialBaseImageId: string | null;
  readonly pending: boolean;
  readonly onApply: (
    baseImageId: string,
    appIds: readonly string[],
    wireStateDumps: boolean,
  ) => Promise<void>;
  /** Told while a base image, app or state-dump choice differs from the draft, unapplied. */
  readonly onStagedChange?: (staged: boolean) => void;
}

export function AppSelector({
  catalog,
  selectedSlugs,
  initialBaseImageId,
  pending,
  onApply,
  onStagedChange,
}: AppSelectorProps) {
  const selectedIdsFromDraft = useMemo(() => {
    const slugs = new Set(selectedSlugs);
    return catalog.apps.filter((app) => slugs.has(app.slug)).map((app) => app.appId);
  }, [catalog.apps, selectedSlugs]);
  const [baseImageId, setBaseImageId] = useState(
    catalog.baseImages.some((image) => image.imageId === initialBaseImageId)
      ? (initialBaseImageId ?? "")
      : (catalog.baseImages[0]?.imageId ?? ""),
  );
  const [domain, setDomain] = useState("all");
  const [selectedIds, setSelectedIds] = useState<readonly string[]>(selectedIdsFromDraft);
  const [wireStateDumps, setWireStateDumps] = useState(true);
  // Compared with the choices this selector opened on, so a fallback base is not staged.
  const [initial] = useState(() => ({ baseImageId, selectedIds }));
  const staged =
    baseImageId !== initial.baseImageId ||
    // The state-dump box only shows with a stateful app selected, so only then is it staged.
    (!wireStateDumps &&
      catalog.apps.some((app) => app.isStateful && selectedIds.includes(app.appId))) ||
    selectedIds.length !== initial.selectedIds.length ||
    selectedIds.some((id) => !initial.selectedIds.includes(id));
  useEffect(() => {
    onStagedChange?.(staged);
  }, [staged, onStagedChange]);
  useEffect(() => () => onStagedChange?.(false), [onStagedChange]);

  const domains = useMemo(
    () => [...new Set(catalog.apps.flatMap((app) => app.domains))].sort(),
    [catalog.apps],
  );
  const visibleApps =
    domain === "all"
      ? catalog.apps
      : catalog.apps.filter((app) => app.domains.includes(domain));
  const selected = new Set(selectedIds);
  const hasStatefulSelection = catalog.apps.some(
    (app) => app.isStateful && selected.has(app.appId),
  );

  return (
    <section aria-labelledby="app-catalog-heading" className="border-t border-border p-3">
      <div className="mb-3 flex flex-wrap items-end gap-3">
        <div>
          <h2 id="app-catalog-heading" className="text-sm font-semibold">
            App catalog
          </h2>
          <p className="mt-1 text-[11.5px] text-faint">
            Select only the reviewed tools this task needs. The image is cached by selection.
          </p>
        </div>
        <label className="ml-auto grid gap-1 text-[11px] text-muted">
          Domain
          <select
            aria-label="Filter apps by domain"
            className="h-7 rounded border border-border bg-panel px-2 text-xs text-text"
            value={domain}
            onChange={(event) => setDomain(event.target.value)}
          >
            <option value="all">All domains</option>
            {domains.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </label>
        <label className="grid gap-1 text-[11px] text-muted">
          Certified base image
          <select
            aria-label="Certified base image"
            className="h-7 min-w-48 rounded border border-border bg-panel px-2 font-mono text-xs text-text"
            value={baseImageId}
            onChange={(event) => setBaseImageId(event.target.value)}
          >
            {catalog.baseImages.map((image) => (
              <option key={image.imageId} value={image.imageId}>
                {image.reference} ({image.origin})
              </option>
            ))}
          </select>
        </label>
      </div>

      {catalog.baseImages.length === 0 ? (
        <p role="status" className="rounded border border-warn p-2 text-xs text-warn">
          No certified selector-ready base image is available.
        </p>
      ) : null}
      {visibleApps.length === 0 ? (
        <p className="rounded border border-border p-3 text-xs text-faint">
          No reviewed apps match this domain. You can still use the minimal base with no apps.
        </p>
      ) : (
        <div className="grid gap-2 md:grid-cols-2">
          {visibleApps.map((app) => {
            const requiredCredentials = app.credentials.filter(
              (credential) => credential.required,
            );
            const blocked = requiredCredentials.length > 0;
            return (
              <article key={app.appId} className="surface-card p-3">
                <div className="flex items-start gap-2">
                  <label className="flex min-w-0 flex-1 items-start gap-2">
                    <input
                      type="checkbox"
                      aria-label={`Select ${app.name}`}
                      aria-describedby={
                        blocked ? `${app.appId}-credential-block` : undefined
                      }
                      className="mt-1"
                      checked={selected.has(app.appId)}
                      disabled={blocked || pending}
                      onChange={(event) => {
                        setSelectedIds((current) =>
                          event.target.checked
                            ? [...current, app.appId]
                            : current.filter((id) => id !== app.appId),
                        );
                      }}
                    />
                    <span>
                      <span className="font-medium">{app.name}</span>{" "}
                      <span className="font-mono text-[10px] text-faint">v{app.version}</span>
                      {app.description ? (
                        <span className="mt-1 block text-xs text-muted">{app.description}</span>
                      ) : null}
                    </span>
                  </label>
                  {app.isStateful ? (
                    <span className="rounded border border-warn px-1.5 py-0.5 text-[10px] text-warn">
                      Stateful
                    </span>
                  ) : null}
                </div>

                <div className="mt-2 text-[11px] text-muted">
                  <h3 className="font-medium text-text">Tools</h3>
                  <ul className="mt-1 space-y-1">
                    {app.tools.map((tool) => (
                      <li key={tool.name} className="flex flex-wrap items-center gap-1.5">
                        <code>{tool.name}</code>
                        {tool.isDestructive ? (
                          <span className="rounded border border-err px-1 py-0.5 text-[10px] text-err">
                            Destructive
                          </span>
                        ) : null}
                        {tool.description ? <span>{tool.description}</span> : null}
                      </li>
                    ))}
                  </ul>
                </div>

                {app.credentials.length > 0 ? (
                  <div className="mt-2 text-[11px] text-muted">
                    <h3 className="font-medium text-text">
                      Credentials required at run time
                    </h3>
                    <ul className="mt-1 space-y-1">
                      {app.credentials.map((credential) => (
                        <li key={credential.envVar}>
                          <code>{credential.envVar}</code>
                          {credential.required ? " — required" : " — optional"}
                          {credential.thirdPartyApi ? " — live third-party API" : ""}
                          {credential.description ? (
                            <span className="block">{credential.description}</span>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                    {blocked ? (
                      <p id={`${app.appId}-credential-block`} className="mt-1 text-warn">
                        Selection is unavailable until per-run app credentials are supported.
                      </p>
                    ) : null}
                  </div>
                ) : null}
                {app.isStateful ? (
                  <p className="mt-2 text-[11px] text-warn">
                    Stateful app: dump application state into the collected artifact for grading.
                  </p>
                ) : null}
              </article>
            );
          })}
        </div>
      )}

      <div className="mt-3 flex items-center justify-end gap-3">
        {hasStatefulSelection ? (
          <label className="mr-auto flex items-center gap-2 text-xs text-muted">
            <input
              type="checkbox"
              checked={wireStateDumps}
              disabled={pending}
              onChange={(event) => setWireStateDumps(event.target.checked)}
            />
            Collect selected apps&apos; state dumps for grading
          </label>
        ) : null}
        <Button
          type="button"
          variant="primary"
          disabled={!baseImageId || pending}
          onClick={() => onApply(baseImageId, selectedIds, wireStateDumps)}
        >
          {pending ? "Applying…" : "Apply app selection"}
        </Button>
      </div>
    </section>
  );
}
