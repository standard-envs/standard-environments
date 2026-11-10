"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";

import { AgentSelector } from "@/components/agent-selector";
import { FourRowScroll, listedHeight, rowGapBefore } from "@/components/four-row-scroll";
import { useTargetPick } from "@/components/run-setup";
import { Button } from "@/components/ui/button";
import type { RunTargetSelection } from "@/contracts";
import { launchOptionsKey } from "@/data/analyses-client";
import type { CredentialModelListing } from "@/data/client";
import { useVault } from "@/data/hooks";
import {
  fetchPluginRunArchive,
  fetchPluginRunFile,
  fetchPluginRunFiles,
  fetchOwnPluginPicks,
  fetchPluginRuns,
  fetchPluginSettings,
  pickFromRequest,
  routeRefusal,
  saveOwnPluginPick,
  savePluginSettings,
  selectionOf,
  type PluginLaunch,
  type PluginPick,
  type PluginRole,
  type PluginRun,
  type PluginSettings,
} from "@/data/plugin-settings-client";
import { configuredRunRequest } from "@/data/run-setup";
import { saveBlob } from "@/lib/download";
import { displayModelName } from "@/lib/self-hosted";
import { useIdentity } from "@/lib/identity";
import { formatViewerDate } from "@/lib/utils";

import { PluginSourcesSection } from "./plugin-sources";

const PLUGINS_KEY = ["settings", "plugins"] as const;

/** Measure a run's wrapped summary while leaving its expanded files below the cap. */
function collapsedPluginRunHeight(row: HTMLElement, index: number): number {
  const summary = row.querySelector<HTMLElement>("[data-run-summary]");
  if (!summary) return listedHeight(row, index);
  const style = getComputedStyle(row);
  const padding = (Number.parseFloat(style.paddingTop) || 0) + (Number.parseFloat(style.paddingBottom) || 0);
  const border = (Number.parseFloat(style.borderTopWidth) || 0) + (Number.parseFloat(style.borderBottomWidth) || 0);
  return summary.getBoundingClientRect().height + padding + border + rowGapBefore(row, index);
}

/** A save with nothing picked: launches wait until a pick is saved. */
const UNSET: PluginPick = {
  agent: null,
  model: null,
  credentialId: null,
  agentOptions: {},
  pickedModel: null,
};

const LAUNCH_LABEL: Record<PluginLaunch, string> = {
  everyone: "Everyone",
  admins: "Admins only",
  off: "Off",
};

/** The in-app plugins: an admin sees every one, with who may launch it; anyone else
 *  sees those open to everyone. Each card holds the pick the viewer's runs use. */
export function Plugins() {
  const { identity, capabilities } = useIdentity();
  const plugins = useQuery({
    queryKey: [...PLUGINS_KEY, identity.userId, capabilities.isAdmin],
    queryFn: ({ signal }) => (capabilities.isAdmin ? fetchPluginSettings(signal) : fetchOwnPluginPicks(signal)),
  });
  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Plugins ship with the app and run on their own: one CLI with the plugin installed, in a
        container of its own, with no benchmark job. {capabilities.isAdmin ? "Choose who may launch each one. " : null}
        Choose the CLI, model and credential your runs use: one of your own sign-ins or API keys.
        Each run&apos;s agent holds the credential while it reads the run&apos;s files.
      </p>
      <a href="/settings?section=skill-revisions" className="block text-sm underline">
        Manage private skill revisions
      </a>
      {plugins.isError ? <p role="alert" className="text-err">Could not read the plugins.</p> : null}
      {plugins.data?.length === 0 ? (
        <p className="text-[13px] text-muted">No plugins are open to everyone right now.</p>
      ) : null}
      {plugins.data?.map((plugin) => (
        <PluginForm key={plugin.plugin} plugin={plugin} admin={capabilities.isAdmin} />
      ))}
    </div>
  );
}

/** What one role's picker reports upward: the pick to save, or why it cannot be saved. */
interface RoleReport {
  readonly pick: PluginPick | null;
  /** A pick was made that cannot be saved as it stands. */
  readonly blocked: boolean;
}

/** The key a plugin with one pick reports under. */
const SINGLE = "";

/** One pick's run-form picker: the roster the plugin's CLIs (or a role's) draw on, the
 *  saved pick it reopens on, and the pick it reports as the viewer changes it. */
function PickSelector({
  label,
  saved,
  clis,
  onReport,
}: {
  label: string;
  saved: PluginPick & Pick<PluginSettings, "gateway">;
  clis: readonly string[];
  onReport: (report: RoleReport) => void;
}) {
  const { identity } = useIdentity();
  const vault = useVault(identity.userId);
  const [chosen, setChosen] = useState<readonly RunTargetSelection[] | null>(() => {
    const reopened = selectionOf(saved);
    return reopened ? [reopened] : null;
  });
  const [listings, setListings] = useState<ReadonlyMap<string, CredentialModelListing>>(new Map());
  const pick = useTargetPick(identity.userId, chosen, listings, vault.resources.credentials);
  const request = configuredRunRequest({
    roster: pick.roster,
    selectedTargets: pick.selectedTargets,
    judgeSources: [],
    judgeBackend: "",
    judgeModel: "",
    judgeEffort: "",
    judgeCredentialId: "",
    sandboxProvider: "gcpbatch",
  });
  const first = pick.selectedTargets[0];
  const refusal = pick.pickRefusal ?? (request ? routeRefusal(request) : null);
  const picked = request && first && !refusal ? pickFromRequest(request, first) : null;
  const agents = pick.picker.agents.filter((agent) => clis.includes(agent.name));
  const blocked = chosen !== null && !picked;
  const reported = JSON.stringify([picked, blocked]);
  useEffect(() => {
    onReport({ pick: picked, blocked });
    // The report is the pick's content, so it repeats only when that changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reported]);

  return (
    <fieldset className="grid min-w-0 max-w-[340px] gap-3">
      <legend className="mb-2 font-mono text-[10.5px] text-faint">{label}</legend>
      <AgentSelector
        agents={agents}
        rows={pick.picker.rows}
        rowErrors={pick.picker.rowErrors}
        unreadable={pick.picker.unreadable}
        targets={chosen ?? []}
        onTargetsChange={(next) => setChosen(next.length > 0 ? [next[0]] : [])}
        isLoading={pick.agents.isPending}
        devUserId={identity.userId}
        credentials={vault.resources.credentials}
        endpoints={vault.resources.endpoints}
        maxTargets={1}
        onCredentialListingsChange={setListings}
        onLoadAgentModels={pick.agents.loadAgentModels}
        onRelist={pick.agents.relist}
      />
      {refusal && first ? (
        <span role="alert" className="font-mono text-[11px] text-warn">{refusal}</span>
      ) : null}
      <span className="font-mono text-[11px] text-faint">
        Supported harnesses: {clis.join(", ")}.
      </span>
    </fieldset>
  );
}

/** Whether a saved pick names a CLI, a model and a credential. */
function isSet(pick: PluginPick): boolean {
  return Boolean(pick.agent && pick.model && pick.credentialId);
}

/** The legend over a picker: on Everyone the viewer's own runs, otherwise the plugin's. */
function pickLegend(launch: PluginLaunch, role: string | null): string {
  const own = launch === "everyone";
  return role ? `how ${own ? "your" : "the"} ${role} role runs` : `how ${own ? "your" : "its"} runs are made`;
}

/** One plugin's settings form: the run form's own picker for how its runs are made, one
 *  for each role a plugin declares. An admin also sets who may launch it and sees its runs. */
function PluginForm({ plugin, admin }: { plugin: PluginSettings; admin: boolean }) {
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const [launch, setLaunch] = useState<PluginLaunch>(
    plugin.conversational && plugin.launch === "everyone" ? "admins" : plugin.launch,
  );
  const roles: readonly PluginRole[] = plugin.roles ?? [];
  const [reports, setReports] = useState<Readonly<Record<string, RoleReport>>>({});
  const report = useCallback(
    (key: string) => (next: RoleReport) => setReports((current) => ({ ...current, [key]: next })),
    [],
  );
  const keys = roles.length > 0 ? roles.map((role) => role.role) : [SINGLE];
  const blocked = keys.some((key) => reports[key]?.blocked);
  const save = useMutation({
    mutationFn: () => {
      const picks =
        roles.length > 0
          ? {
              ...UNSET,
              rolePicks: Object.fromEntries(roles.map((role) => [role.role, reports[role.role]?.pick ?? UNSET])),
            }
          : (reports[SINGLE]?.pick ?? UNSET);
      return admin ? savePluginSettings(plugin.plugin, { launch, ...picks }) : saveOwnPluginPick(plugin.plugin, picks);
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: PLUGINS_KEY });
      void queryClient.invalidateQueries({ queryKey: launchOptionsKey(identity.userId, identity.role) });
    },
  });
  const setUp = roles.length > 0 ? roles.every(isSet) : isSet(plugin);

  return (
    <section aria-label={plugin.title} className="surface-card space-y-3 p-4">
      <div className="flex items-baseline gap-2">
        <h2 className="text-[13px] font-medium">{plugin.title}</h2>
        <span className="font-mono text-[11px] text-faint">
          {plugin.plugin} {plugin.version}
        </span>
      </div>
      <p className="text-[12.5px] text-muted">{plugin.description}</p>
      <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
      <form
        className="flex flex-col items-start gap-3 text-[12px]"
        onSubmit={(event) => {
          event.preventDefault();
          save.mutate();
        }}
      >
        {admin ? (
          <label className="grid max-w-[340px] gap-1 font-mono text-[10.5px] text-faint">
            who can launch it
            <select className="input" value={launch} onChange={(event) => setLaunch(event.target.value as PluginLaunch)}>
              {(Object.keys(LAUNCH_LABEL) as PluginLaunch[]).filter((value) => !plugin.conversational || value !== "everyone").map((value) => (
                <option key={value} value={value}>
                  {LAUNCH_LABEL[value]}
                </option>
              ))}
            </select>
          </label>
        ) : null}
        {admin && launch === "everyone" ? (
          <p className="max-w-[340px] font-mono text-[11px] text-faint">
            Everyone picks their own credential; no one runs on yours.
          </p>
        ) : null}
        {roles.length > 0 ? (
          roles.map((role) => (
            <PickSelector key={`${plugin.launch}:${role.role}`} label={pickLegend(launch, role.role)} saved={role} clis={role.clis} onReport={report(role.role)} />
          ))
        ) : (
          <PickSelector key={plugin.launch} label={pickLegend(launch, null)} saved={plugin} clis={plugin.clis} onReport={report(SINGLE)} />
        )}
        <div className="flex items-center gap-3 sm:col-span-2">
          {/* Off saves even when the saved pick went bad, which is when an admin needs it. */}
          <Button type="submit" variant="primary" disabled={save.isPending || (blocked && launch !== "off")}>
            {save.isPending ? "Saving…" : "Save"}
          </Button>
          {!setUp ? (
            <span className="font-mono text-[11px] text-warn">Launches wait until a CLI, model and credential are picked.</span>
          ) : null}
          {save.isSuccess ? <span role="status" className="font-mono text-[11px] text-faint">Saved.</span> : null}
          {save.error ? <span role="alert" className="font-mono text-[11px] text-err">{save.error.message}</span> : null}
          {plugin.updatedAt ? (
            <span className="ml-auto font-mono text-[11px] text-faint">updated {formatViewerDate(plugin.updatedAt)}</span>
          ) : null}
        </div>
      </form>
      {admin ? <PluginRuns plugin={plugin.plugin} /> : null}
      </div>
      {admin && plugin.sources ? <PluginSourcesSection plugin={plugin.plugin} spec={plugin.sources} /> : null}
    </section>
  );
}

/** A plugin's recent runs, each opening to the files it kept: its result and every
 *  trace, downloadable one by one or together. */
function PluginRuns({ plugin }: { plugin: string }) {
  const runs = useQuery({
    queryKey: [...PLUGINS_KEY, plugin, "runs"],
    queryFn: ({ signal }) => fetchPluginRuns(plugin, signal),
  });
  return (
    <section aria-label="Recent runs" className="min-w-0 space-y-2">
      <h3 className="font-mono text-[10.5px] text-faint">recent runs</h3>
      {runs.isError ? <p role="alert" className="text-[12px] text-err">Could not read the runs.</p> : null}
      {runs.data?.length === 0 ? <p className="text-[12px] text-muted">No runs yet.</p> : null}
      {runs.data?.length ? (
        <FourRowScroll label={`Recent plugin runs for ${plugin}`} rowSelector="li[data-plugin-run-row]" rowHeight={collapsedPluginRunHeight}>
          <ul className="min-w-0 flex flex-col gap-1">
            {runs.data.map((run) => (
              <RunFiles key={run.analysisId} run={run} />
            ))}
          </ul>
        </FourRowScroll>
      ) : null}
    </section>
  );
}

/** One run's line; opening it lists the run's kept files, each downloadable, and all
 *  of them as one `.zip`. */
function RunFiles({ run }: { run: PluginRun }) {
  const [open, setOpen] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const files = useQuery({
    queryKey: [...PLUGINS_KEY, "run-files", run.analysisId],
    queryFn: ({ signal }) => fetchPluginRunFiles(run.analysisId, signal),
    enabled: open,
  });
  /** Save one kept file, or the whole run as a `.zip` when *path* is null. */
  const download = async (path: string | null) => {
    setFailed(null);
    try {
      const { filename, blob } =
        path === null ? await fetchPluginRunArchive(run.analysisId) : await fetchPluginRunFile(run.analysisId, path);
      saveBlob(filename, blob);
    } catch (error) {
      setFailed(error instanceof Error ? error.message : "Download failed.");
    }
  };
  return (
    <li data-plugin-run-row data-analysis-id={run.analysisId} className="min-w-0 rounded border border-border px-2 py-1.5 text-[12px]">
      <button type="button" data-run-summary className="min-w-0 flex w-full flex-wrap items-baseline gap-2 text-left" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="font-mono text-[11px] text-faint">{formatViewerDate(run.createdAt)}</span>
        <span>{run.targetKind.replace("_", " ")}</span>
        <span className="min-w-0 break-all font-mono text-[11px] text-muted">{displayModelName(run.model) ?? run.producer}</span>
        <span className="ml-auto font-mono text-[11px]">{run.status}</span>
      </button>
      {open ? (
        <div className="mt-1.5 space-y-1">
          <div className="flex flex-wrap gap-3">
            <a className="font-mono text-[11px] text-accent hover:underline" href={`/benchmarks/analyses/${run.analysisId}`}>
              open the report
            </a>
            {files.data?.length ? (
              <button type="button" className="font-mono text-[11px] text-accent hover:underline" onClick={() => void download(null)}>
                download all (.zip)
              </button>
            ) : null}
          </div>
          {files.isPending ? <p className="font-mono text-[11px] text-faint">Reading files…</p> : null}
          {files.isError ? <p role="alert" className="text-err">Could not list the files.</p> : null}
          {files.data?.length === 0 ? (
            <p className="font-mono text-[11px] text-faint">Nothing kept yet; files appear when the run ends.</p>
          ) : null}
          <ul className="space-y-0.5">
            {files.data?.map((path) => (
              <li key={path}>
                <button type="button" className="break-all text-left font-mono text-[11px] text-accent hover:underline" onClick={() => void download(path)}>
                  {path}
                </button>
              </li>
            ))}
          </ul>
          {failed ? <p role="alert" className="text-err">{failed}</p> : null}
        </div>
      ) : null}
    </li>
  );
}
