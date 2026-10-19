"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { AgentSelector } from "@/components/agent-selector";
import { FourRowScroll } from "@/components/four-row-scroll";
import { useTargetPick } from "@/components/run-setup";
import { Button } from "@/components/ui/button";
import type { RunTargetSelection } from "@/contracts";
import type { CredentialModelListing } from "@/data/client";
import { useVault } from "@/data/hooks";
import {
  fetchPluginRunArchive,
  fetchPluginRunFile,
  fetchPluginRunFiles,
  fetchPluginRuns,
  fetchPluginSettings,
  pickFromRequest,
  routeRefusal,
  savePluginSettings,
  selectionOf,
  type PluginLaunch,
  type PluginPick,
  type PluginRun,
  type PluginSettings,
} from "@/data/plugin-settings-client";
import { configuredRunRequest } from "@/data/run-setup";
import { saveBlob } from "@/lib/download";
import { displayModelName } from "@/lib/self-hosted";
import { useIdentity } from "@/lib/identity";
import { formatViewerDate } from "@/lib/utils";

const PLUGINS_KEY = ["settings", "plugins"] as const;

/** Measure a run's wrapped summary while leaving its expanded files below the cap. */
function collapsedPluginRunHeight(row: HTMLElement, index: number): number {
  const summary = row.querySelector<HTMLElement>("[data-run-summary]");
  if (!summary) return row.getBoundingClientRect().height;
  const style = getComputedStyle(row);
  const rowGap = index > 0 && row.parentElement
    ? Number.parseFloat(getComputedStyle(row.parentElement).rowGap) || 0
    : 0;
  const padding = (Number.parseFloat(style.paddingTop) || 0) + (Number.parseFloat(style.paddingBottom) || 0);
  const border = (Number.parseFloat(style.borderTopWidth) || 0) + (Number.parseFloat(style.borderBottomWidth) || 0);
  return summary.getBoundingClientRect().height + padding + border + rowGap;
}

/** A save with nothing picked: the plugin waits until an admin picks. */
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

/** The in-app plugins, each with who may launch it and the agent, model and credential
 *  its runs use. */
export function Plugins() {
  const plugins = useQuery({ queryKey: PLUGINS_KEY, queryFn: ({ signal }) => fetchPluginSettings(signal) });
  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Plugins ship with the app and run on their own: one CLI with the plugin installed, in a
        container of its own, with no benchmark job. Choose who may launch each one, and the CLI,
        model and credential its runs use: one of your own sign-ins or API keys. Each run&apos;s agent
        holds the credential while it reads the run&apos;s files, which their launcher wrote.
      </p>
      <a href="/settings?section=skill-revisions" className="block text-sm underline">
        Manage private skill revisions
      </a>
      {plugins.isError ? <p role="alert" className="text-err">Could not read the plugins.</p> : null}
      {plugins.data?.map((plugin) => (
        <PluginForm key={plugin.plugin} plugin={plugin} />
      ))}
    </div>
  );
}

/** One plugin's settings form: who may launch it, and the run form's own picker for
 *  how its runs are made. */
function PluginForm({ plugin }: { plugin: PluginSettings }) {
  const queryClient = useQueryClient();
  const { identity } = useIdentity();
  const vault = useVault(identity.userId);
  const [launch, setLaunch] = useState<PluginLaunch>(
    plugin.conversational && plugin.launch === "everyone" ? "admins" : plugin.launch,
  );
  const [chosen, setChosen] = useState<readonly RunTargetSelection[] | null>(() => {
    const saved = selectionOf(plugin);
    return saved ? [saved] : null;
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
  const saved = request && first && !refusal ? pickFromRequest(request, first) : null;
  const agents = pick.picker.agents.filter((agent) => plugin.clis.includes(agent.name));
  const save = useMutation({
    mutationFn: () => savePluginSettings(plugin.plugin, { launch, ...(saved ?? UNSET) }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: PLUGINS_KEY }),
  });
  const setUp = Boolean(plugin.agent && plugin.model && plugin.credentialId);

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
        <fieldset className="grid min-w-0 max-w-[340px] gap-3">
          <legend className="mb-2 font-mono text-[10.5px] text-faint">how its runs are made</legend>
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
            Supported harnesses: {plugin.clis.join(", ")}.
          </span>
        </fieldset>
        <div className="flex items-center gap-3 sm:col-span-2">
          {/* Off saves even when the saved pick went bad, which is when an admin needs it. */}
          <Button type="submit" variant="primary" disabled={save.isPending || (chosen !== null && !saved && launch !== "off")}>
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
      <PluginRuns plugin={plugin.plugin} />
      </div>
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
