"use client";

import { ModelSamplingForm, type SettingsSave } from "@/components/model-sampling-form";
import { ModelSettingsForm } from "@/components/model-settings-form";
import { StudioLoadForm } from "@/components/studio-load-form";
import { Chip } from "@/components/ui/chip";
import type {
  EndpointModel,
  EndpointStatus,
  ModelEndpoint,
  StudioLoadRequest,
  StudioLoadStatus,
} from "@/contracts";
import type { Choices } from "@/data/team-plans-client";
import {
  findSelfHostedModel,
  serverKindLabel,
  statusPresentation,
} from "@/lib/self-hosted";
import type { StudioSettingsModel } from "@/lib/use-model-settings";

export interface TeamModelActions {
  readonly setSampling?: (
    endpointId: string,
    gatewayAlias: string,
    sampling: Readonly<Record<string, number | string | null>>,
  ) => Promise<void>;
  readonly load?: (
    endpointId: string,
    gatewayAlias: string,
    request: StudioLoadRequest,
  ) => Promise<StudioLoadStatus | undefined>;
  readonly unload?: (endpointId: string, gatewayAlias: string) => Promise<void>;
  readonly loadProgress?: (
    endpointId: string,
    gatewayAlias: string,
  ) => Promise<StudioLoadStatus | undefined>;
}

export interface TeamModelSettingEntry {
  readonly key: string;
  readonly endpointId: string;
  readonly endpointLabel: string;
  readonly endpointSource: string;
  readonly endpointStatus: EndpointStatus;
  readonly model: EndpointModel;
  readonly aliases: readonly string[];
  readonly mode: "settings" | "load" | "sampling";
  readonly seats: readonly string[];
}

type BoundModel = { readonly endpointId: string; readonly model: EndpointModel };
type TeamSummary = { readonly title: string; readonly seats: NonNullable<Choices["seats"]> };

/** Group selected unkeyed self-hosted seats and judge into one editor per model. */
export function collectTeamModelSettings(options: {
  readonly teams: readonly TeamSummary[];
  readonly judgeBackend: string;
  readonly judgeModel: string;
  readonly endpoints: readonly ModelEndpoint[] | undefined;
  readonly studioBindings: ReadonlyMap<string, BoundModel>;
  readonly actions: TeamModelActions;
  readonly disabled: boolean;
  /** Aliases another editor on the page already has: a model takes one, or the two overwrite each other's save. */
  readonly editedElsewhere?: readonly (string | undefined)[];
}): readonly TeamModelSettingEntry[] {
  const { teams, judgeBackend, judgeModel, endpoints, studioBindings, actions, disabled, editedElsewhere = [] } = options;
  if (disabled || !endpoints) return [];
  const hasLoad = Boolean(actions.load && actions.unload && actions.loadProgress);
  const byKey = new Map<string, {
    key: string;
    endpointId: string;
    endpointLabel: string;
    endpointSource: string;
    endpointStatus: EndpointStatus;
    model: EndpointModel;
    aliases: string[];
    mode: "settings" | "load" | "sampling";
    seats: string[];
  }>();

  /** Add one seat or judge alias to its shared model entry without duplicating labels. */
  const addAlias = (alias: string, label: string) => {
    const studio = studioBindings.get(alias);
    const found = studio ?? findSelfHostedModel(endpoints, alias);
    if (!found) return;
    const endpoint = endpoints.find((candidate) => candidate.id === found.endpointId);
    if (endpoint?.revokedAt) return;
    const isLiveAlias = Boolean(
      endpoint?.models.some(
        (candidate) =>
          candidate.modelId === found.model.modelId &&
          candidate.gatewayAlias === found.model.gatewayAlias,
      ),
    );
    const usesLoad = Boolean(studio?.model.loadOptions && hasLoad);
    const hasSampling = Boolean(actions.setSampling && found.model.samplingFields?.length);
    let mode: TeamModelSettingEntry["mode"] | null = null;
    if (usesLoad && actions.setSampling) {
      mode = "settings";
    } else if (usesLoad) {
      mode = "load";
    } else if (hasSampling) {
      mode = "sampling";
    }
    if (!mode) return;
    const key = usesLoad
      ? `studio:${found.endpointId}:${found.model.modelId}`
      : `sampling:${found.endpointId}:${found.model.gatewayAlias}`;
    const existing = byKey.get(key);
    if (existing) {
      if (!existing.seats.includes(label)) existing.seats.push(label);
      if (!existing.aliases.includes(found.model.gatewayAlias)) {
        existing.aliases.push(found.model.gatewayAlias);
      }
      if (isLiveAlias) existing.model = found.model;
      return;
    }
    const kind = endpoint?.serverKind ? serverKindLabel(endpoint.serverKind) : "Self-hosted";
    const endpointLabel = endpoint?.label ?? "Self-hosted";
    byKey.set(key, {
      key,
      endpointId: found.endpointId,
      endpointLabel,
      endpointSource: endpoint ? `${kind} · ${endpoint.label}` : "Self-hosted",
      endpointStatus: endpoint?.status ?? "unknown",
      model: found.model,
      aliases: [found.model.gatewayAlias],
      mode,
      seats: [label],
    });
  };

  for (const team of teams) {
    for (const [seatName, pick] of Object.entries(team.seats)) {
      if ("harness" in pick && pick.gateway === "litellm" && !pick.credentialId && pick.providerModelId) {
        addAlias(pick.providerModelId, teams.length > 1 ? `${team.title}: ${seatName}` : seatName);
      }
    }
  }
  if (judgeBackend && judgeModel) {
    addAlias(judgeModel, "judge");
  }
  return [...byKey.values()].filter((entry) => !entry.aliases.some((alias) => editedElsewhere.includes(alias)));
}

/** Render one shared settings or load editor per selected self-hosted model across seats and judge. */
export function TeamModelSettingsPanel({
  entries,
  actions,
  onModelSettingsReady,
  onModelSamplingPending,
  onStudioLoadSettled,
  onStudioLoadActive,
}: {
  readonly entries: readonly TeamModelSettingEntry[];
  readonly actions: TeamModelActions;
  readonly onModelSettingsReady: (model: StudioSettingsModel, save: SettingsSave | null) => void;
  readonly onModelSamplingPending: (gatewayAlias: string, pending: boolean, formId: string) => void;
  readonly onStudioLoadSettled: (
    endpointId: string,
    model: EndpointModel,
    extraPreviousAliases?: readonly string[],
  ) => Promise<void> | void;
  readonly onStudioLoadActive: (entryKey: string, active: boolean) => void;
}) {
  if (entries.length === 0) return null;
  return (
    <section
      aria-label="Shared model settings"
      className="mt-3 grid min-w-0 gap-3 rounded border border-border p-3"
    >
      <h4 className="text-sm font-semibold">Shared model settings</h4>
      {entries.map((entry) => {
        const status = statusPresentation(entry.endpointStatus);
        return (
          <div key={entry.key} className="grid min-w-0 gap-2 rounded border border-border-soft bg-elev/30 p-3">
            <div className="flex flex-wrap items-center gap-2">
              <strong className="break-words">{entry.model.displayName || entry.model.modelId}</strong>
              <span className="font-mono text-[11px] text-muted">{entry.endpointSource}</span>
              <code className="break-all font-mono text-[11px] text-model">{entry.model.gatewayAlias}</code>
              {entry.endpointStatus !== "connected" && (
                <Chip tone={status.tone}>{status.label}</Chip>
              )}
            </div>
            <p className="text-[11px] text-muted">
              Shared by {entry.seats.join(", ")} on {entry.endpointLabel}. Settings apply to alias {entry.model.gatewayAlias} across every seat and run that uses it.
            </p>
            {entry.mode === "settings" && actions.setSampling && actions.load && actions.unload && actions.loadProgress && (
              <ModelSettingsForm
                endpointId={entry.endpointId}
                model={entry.model}
                onSave={actions.setSampling}
                onSaveReady={(save) =>
                  onModelSettingsReady(
                    {
                      endpointId: entry.endpointId,
                      gatewayAlias: entry.model.gatewayAlias,
                      aliases: entry.aliases,
                    },
                    save,
                  )
                }
                onLoad={actions.load}
                onUnload={actions.unload}
                onLoadProgress={actions.loadProgress}
                onLoaded={() =>
                  onStudioLoadSettled(
                    entry.endpointId,
                    entry.model,
                    entry.aliases.filter((alias) => alias !== entry.model.gatewayAlias),
                  )
                }
                onActiveChange={(active) => onStudioLoadActive(entry.key, active)}
              />
            )}
            {entry.mode === "load" && actions.load && actions.unload && actions.loadProgress && (
              <StudioLoadForm
                endpointId={entry.endpointId}
                model={entry.model}
                onLoad={actions.load}
                onUnload={actions.unload}
                onLoadProgress={actions.loadProgress}
                onLoaded={() =>
                  onStudioLoadSettled(
                    entry.endpointId,
                    entry.model,
                    entry.aliases.filter((alias) => alias !== entry.model.gatewayAlias),
                  )
                }
                onActiveChange={(active) => onStudioLoadActive(entry.key, active)}
              />
            )}
            {entry.mode === "sampling" && actions.setSampling && (
              <ModelSamplingForm
                endpointId={entry.endpointId}
                model={entry.model}
                onSave={actions.setSampling}
                onPendingChange={(pending, formId) =>
                  onModelSamplingPending(entry.model.gatewayAlias, pending, formId)
                }
              />
            )}
          </div>
        );
      })}
    </section>
  );
}
