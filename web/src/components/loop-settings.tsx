"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { Chip } from "@/components/ui/chip";
import { WorkflowDatabase } from "@/components/workflow-database";
import { Failure, refusalOf, UNAVAILABLE } from "@/components/workflow-refinement";
import { WorkflowRepository } from "@/components/workflow-repository";
import {
  AgentSettingsRows,
  choiceLabel,
  SettingRow,
  type SettingPlace,
  type SettingSaver,
} from "@/components/workflow-setting-field";
import { DEFAULT_LOOP_SETTINGS } from "@/data/loop-settings-defaults";
import {
  fetchRefinementSettings,
  refinementKeys,
  saveRefinementSetting,
  type RefinementSetting,
} from "@/data/refinement-client";
import type { LinkedRepository, TraceFolderDetail } from "@/data/traces-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { SITE_NAME } from "@/lib/site";

const OFF_TITLE = "Refinement is not switched on yet";

/** Whether a setting is drawn elsewhere: `hide_off` and lane `group` live on level 2. */
function drawnElsewhere(name: string, lane: string | undefined): boolean {
  return name === "hide_off" || (name === "group" && lane !== undefined);
}

/** Format the target phrase of the card's summary line from the linked repository or record. */
function targetSummary(repository: LinkedRepository | null, record: RefinementSetting | undefined): string {
  if (repository) {
    return repository.folder ? `Target ${repository.full_name} / ${repository.folder}` : `Target ${repository.full_name}`;
  }
  if (record?.set && typeof record.value === "string" && record.value && record.value !== "not set") {
    return `Target ${record.value}`;
  }
  return "No target: runs wait";
}

/** Dev's collapsible Loop settings card for a workflow (level 2) or one of its lanes (level 3). */
export function LoopSettingsCard({ folder, userId, lane }: {
  folder: TraceFolderDetail;
  userId: string;
  lane?: string;
}) {
  // Scoping by key resets open/closed state and unsent drafts only when moving to another workflow or lane.
  return <LoopSettingsScope key={`${folder.folder_id}\n${lane ?? ""}`} folder={folder} userId={userId} lane={lane} />;
}

/** One workflow-or-lane scope of the Loop settings card, holding its own debounced save queue. */
function LoopSettingsScope({ folder, userId, lane }: {
  folder: TraceFolderDetail;
  userId: string;
  lane?: string;
}) {
  const workflowId = folder.folder_id;
  const serviceOn = folder.refinement !== null;
  const owned = folder.owner_id === userId;
  const repository = folder.refinement?.repository ?? null;
  const client = useQueryClient();
  const key = refinementKeys.settings(userId, workflowId);
  const settings = useQuery({
    queryKey: [...key, lane ?? ""],
    queryFn: ({ signal }) => fetchRefinementSettings(workflowId, lane, signal),
    enabled: serviceOn,
  });
  useLiveSubjects([serviceOn && liveSubject.refinement(workflowId)], key);

  const timersRef = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  const queuesRef = useRef<Record<string, Promise<void>>>({});
  const failedRef = useRef<Record<string, string>>({});
  const inflightRef = useRef(0);
  const dirtyRef = useRef<Set<string>>(new Set());
  const mountedRef = useRef(true);
  const [status, setStatus] = useState<string>("");

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      for (const timer of Object.values(timersRef.current)) clearTimeout(timer);
      timersRef.current = {};
    };
  }, []);

  /** Recompute the single bottom status line from in-flight, failed and dirty fields. */
  const refreshStatus = useCallback((savedNow: boolean) => {
    if (!mountedRef.current) return;
    if (inflightRef.current > 0) {
      setStatus("Saving…");
      return;
    }
    const errors = Object.values(failedRef.current);
    if (errors.length > 0) {
      setStatus(`Not saved: ${errors.join(" · ")}`);
      return;
    }
    if (dirtyRef.current.size > 0) {
      setStatus("");
      return;
    }
    if (savedNow) setStatus("Saved.");
  }, []);

  /** Send one field save on that field's ordered queue, keeping failed fields reported until fixed. */
  const sendOne = useCallback((field: string, value: string, reread = true): Promise<boolean> => {
    inflightRef.current += 1;
    refreshStatus(false);
    const run = (queuesRef.current[field] ?? Promise.resolve()).then(async () => {
      try {
        await saveRefinementSetting(workflowId, field, value, lane);
        delete failedRef.current[field];
        if (!timersRef.current[field]) dirtyRef.current.delete(field);
        if (reread) {
          await client.invalidateQueries({ queryKey: refinementKeys.settings(userId, workflowId) });
        }
        if (field === "group" || field === "master_start") {
          void client.invalidateQueries({ queryKey: refinementKeys.workflow(userId, workflowId) });
          void client.invalidateQueries({ queryKey: refinementKeys.list(userId) });
        }
        return true;
      } catch (error) {
        failedRef.current[field] = refusalOf(error);
        return false;
      } finally {
        inflightRef.current = Math.max(0, inflightRef.current - 1);
        refreshStatus(true);
      }
    });
    queuesRef.current[field] = run.then(() => undefined);
    return run;
  }, [client, lane, refreshStatus, userId, workflowId]);

  const saver = useMemo<SettingSaver>(() => ({
    save: (field, value, wait = 600, onSettled) => {
      if (!serviceOn) return;
      if (timersRef.current[field]) {
        clearTimeout(timersRef.current[field]);
        delete timersRef.current[field];
      }
      const fire = () => {
        void sendOne(field, value).then((ok) => {
          if (ok && mountedRef.current) onSettled?.();
        });
      };
      if (wait === 0) {
        fire();
        return;
      }
      timersRef.current[field] = setTimeout(() => {
        delete timersRef.current[field];
        fire();
      }, wait);
    },
    saveAll: (entries, onSettled) => {
      if (!serviceOn || entries.length === 0) return;
      for (const [field] of entries) {
        if (timersRef.current[field]) {
          clearTimeout(timersRef.current[field]);
          delete timersRef.current[field];
        }
      }
      void (async () => {
        let ok = true;
        for (let i = 0; i < entries.length; i += 1) {
          const [field, value] = entries[i];
          ok = (await sendOne(field, value, i === entries.length - 1)) && ok;
        }
        if (ok && mountedRef.current) onSettled?.();
      })();
    },
    markDirty: (field, dirty) => {
      if (dirty) dirtyRef.current.add(field);
      else dirtyRef.current.delete(field);
    },
  }), [sendOne, serviceOn]);

  const data = serviceOn ? settings.data : DEFAULT_LOOP_SETTINGS;
  const workflowRows = data?.workflow ?? [];
  const rows = (lane ? data?.lane : data?.workflow) ?? [];
  const place: SettingPlace = { workflowId, userId, workflowName: folder.name, lane, owned, serviceOn };

  const targetRecord = rows.find((each) => each.name === "target");
  const stopAtRecord = rows.find((each) => each.name === "stop_at");
  const groupRecord = workflowRows.find((each) => each.name === "group");
  const cliRecord = rows.find((each) => each.name === "cli");
  const modelRecord = rows.find((each) => each.name === "model");
  const effortRecord = rows.find((each) => each.name === "effort");
  const wfCli = lane ? workflowRows.find((each) => each.name === "cli") : undefined;
  const wfModel = lane ? workflowRows.find((each) => each.name === "model") : undefined;
  const wfEffort = lane ? workflowRows.find((each) => each.name === "effort") : undefined;

  const heading = lane ? `Loop settings for ${lane}` : "Loop settings";
  const summaryParts = [
    targetSummary(repository, targetRecord),
    stopAtRecord ? `stops at ${choiceLabel(stopAtRecord, stopAtRecord.value)}` : null,
    !lane && groupRecord ? `new lanes: ${choiceLabel(groupRecord, groupRecord.value)}` : null,
  ].filter(Boolean);
  const defaultOpen = !repository;

  const visibleRows = rows.filter((setting) => !drawnElsewhere(setting.name, lane));
  const hasTargetRow = visibleRows.some((setting) => setting.name === "target");
  const hasLinear = visibleRows.some((setting) => setting.name === "linear");

  return (
    <div className="space-y-2">
      <details open={defaultOpen} aria-label={heading} className="surface-card">
        <summary className="cursor-pointer rounded-[inherit] border-b border-border-soft bg-elev/65 px-4 py-2.5">
          <div className="inline-flex flex-col gap-0.5 align-top">
            <h2 className="min-w-0 break-words font-mono text-[12px] font-medium">{heading}</h2>
            {summaryParts.length > 0 ? (
              <span className="text-[11px] text-muted">{summaryParts.join(" · ")}</span>
            ) : null}
          </div>
        </summary>
        <div className="px-4 py-3">
          {!serviceOn ? (
            <p role="status" className="mb-2 text-[12px] text-warn">
              Refinement is not switched on yet.
            </p>
          ) : null}
          <p className="mb-1 text-[11.5px] text-muted">
            {lane
              ? `Empty fields use ${folder.name}'s settings.`
              : "Every lane uses these unless it sets its own on its page."}
          </p>
          {serviceOn && settings.isError ? (
            <Failure text={UNAVAILABLE} onRetry={() => void settings.refetch()} />
          ) : null}
          {serviceOn && !settings.data && !settings.isError ? (
            <p role="status" className="py-2 font-mono text-[11px] text-faint">Loading settings…</p>
          ) : null}
          <div className="divide-y divide-border-soft">
            {!hasTargetRow && serviceOn ? (
              <div role="group" aria-label="Target" className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
                <span className="self-start text-[12px] text-muted">Target</span>
                <div className="flex flex-wrap items-baseline gap-2">
                  <WorkflowRepository
                    workflowId={workflowId}
                    userId={userId}
                    repository={repository}
                    owned={owned && !lane}
                    embedded
                  />
                  {lane ? <Chip>Workflow&apos;s</Chip> : null}
                </div>
              </div>
            ) : null}
            {visibleRows.map((setting) => {
              if (setting.name === "target") {
                return (
                  <div
                    key="target"
                    role="group"
                    aria-label={setting.label}
                    className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3"
                  >
                    <span className="self-start text-[12px] text-muted">{setting.label}</span>
                    <div className="min-w-0 space-y-1">
                      <div className="flex flex-wrap items-baseline gap-2">
                        <WorkflowRepository
                          workflowId={workflowId}
                          userId={userId}
                          repository={repository}
                          owned={owned && !lane}
                          embedded
                          disabledReason={serviceOn ? undefined : OFF_TITLE}
                        />
                        {lane ? <Chip>Workflow&apos;s</Chip> : null}
                      </div>
                      {setting.help ? <p className="text-[11px] text-muted">{setting.help}</p> : null}
                    </div>
                  </div>
                );
              }
              if (setting.name === "cli" && cliRecord && modelRecord && effortRecord) {
                return (
                  <AgentSettingsRows
                    key="agent-trio"
                    cliRecord={cliRecord}
                    modelRecord={modelRecord}
                    effortRecord={effortRecord}
                    wfCli={wfCli}
                    wfModel={wfModel}
                    wfEffort={wfEffort}
                    place={place}
                    saver={saver}
                  />
                );
              }
              if ((setting.name === "model" || setting.name === "effort") && cliRecord && modelRecord && effortRecord) {
                return null;
              }
              const row = (
                <SettingRow
                  key={setting.name}
                  setting={setting}
                  inherited={lane ? workflowRows.find((each) => each.name === setting.name) : undefined}
                  place={place}
                  saver={saver}
                />
              );
              if (setting.name === "linear") {
                return (
                  <Fragment key="linear-and-db">
                    {row}
                    <WorkflowDatabase key={`db-${lane ?? ""}`} place={place} embedded serviceOn={serviceOn} />
                  </Fragment>
                );
              }
              return row;
            })}
            {!hasLinear && serviceOn && Boolean(settings.data) ? (
              <WorkflowDatabase key={`db-tail-${lane ?? ""}`} place={place} embedded serviceOn={serviceOn} />
            ) : null}
          </div>
          {status ? (
            <p
              role={status.startsWith("Not saved:") ? "alert" : "status"}
              className={`mt-2 text-[11.5px] ${
                status.startsWith("Not saved:") ? "text-err" : status === "Saved." ? "text-ok" : "text-muted"
              }`}
            >
              {status}
            </p>
          ) : null}
        </div>
      </details>
      {owned ? (
        <p className="px-1 text-xs text-muted">
          When your workflow is refined or an eval is made for it, the agents&apos; sessions can also be kept for the
          admins of {SITE_NAME}, who use them to improve refinement. They can hold parts of your traces and your
          repository, and are deleted together with your workflow.
        </p>
      ) : null}
    </div>
  );
}
