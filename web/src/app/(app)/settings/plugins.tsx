"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { fetchCredentials } from "@/data/client";
import { queryKeys } from "@/data/hooks";
import {
  fetchPluginSettings,
  savePluginSettings,
  type PluginLaunch,
  type PluginSettings,
} from "@/data/plugin-settings-client";
import { useIdentity } from "@/lib/identity";
import { formatViewerDate } from "@/lib/utils";

const PLUGINS_KEY = ["settings", "plugins"] as const;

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
    <div className="mx-auto max-w-4xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Plugins ship with the app and run as ordinary jobs on GCP Batch. Choose who may launch
        each one, and the agent, model and credential its runs use. Runs are submitted as the
        credential&apos;s owner, so pick one of your own. Each run&apos;s agent holds the credential while it reads the
        run&apos;s files, which their launcher wrote.
      </p>
      {plugins.isError ? <p role="alert" className="text-err">Could not read the plugins.</p> : null}
      {plugins.data?.map((plugin) => (
        <PluginForm key={plugin.plugin} plugin={plugin} />
      ))}
    </div>
  );
}

/** One plugin's settings form. */
function PluginForm({ plugin }: { plugin: PluginSettings }) {
  const queryClient = useQueryClient();
  const { identity } = useIdentity();
  const credentials = useQuery({
    queryKey: queryKeys.credentials(identity.userId),
    queryFn: ({ signal }) => fetchCredentials(signal),
  });
  const [launch, setLaunch] = useState<PluginLaunch>(plugin.launch);
  const [agent, setAgent] = useState(plugin.agent ?? "");
  const [model, setModel] = useState(plugin.model ?? "");
  const [credentialId, setCredentialId] = useState(plugin.credentialId ?? "");
  const save = useMutation({
    mutationFn: () => savePluginSettings(plugin.plugin, { launch, agent, model, credentialId }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: PLUGINS_KEY }),
  });
  const setUp = Boolean(agent && model && credentialId);

  return (
    <section aria-label={plugin.title} className="surface-card space-y-3 p-4">
      <div className="flex items-baseline gap-2">
        <h2 className="text-[13px] font-medium">{plugin.title}</h2>
        <span className="font-mono text-[11px] text-faint">
          {plugin.plugin} {plugin.version}
        </span>
      </div>
      <p className="text-[12.5px] text-muted">{plugin.description}</p>
      <form
        className="grid gap-3 text-[12px] sm:grid-cols-2"
        onSubmit={(event) => {
          event.preventDefault();
          save.mutate();
        }}
      >
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          who can launch it
          <select className="input" value={launch} onChange={(event) => setLaunch(event.target.value as PluginLaunch)}>
            {(Object.keys(LAUNCH_LABEL) as PluginLaunch[]).map((value) => (
              <option key={value} value={value}>
                {LAUNCH_LABEL[value]}
              </option>
            ))}
          </select>
        </label>
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          credential
          <select className="input" value={credentialId} onChange={(event) => setCredentialId(event.target.value)}>
            <option value="">none chosen</option>
            {(credentials.data ?? [])
              .filter((credential) => credential.usable || credential.id === credentialId)
              .map((credential) => (
                <option key={credential.id} value={credential.id}>
                  {credential.label} · {credential.hint}
                </option>
              ))}
          </select>
        </label>
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          agent
          <input className="input" value={agent} placeholder="e.g. claude-code" onChange={(event) => setAgent(event.target.value)} />
        </label>
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          model
          <input className="input" value={model} placeholder="e.g. claude-sonnet-5-5" onChange={(event) => setModel(event.target.value)} />
        </label>
        <div className="flex items-center gap-3 sm:col-span-2">
          <Button type="submit" variant="primary" disabled={save.isPending}>
            {save.isPending ? "Saving…" : "Save"}
          </Button>
          {!setUp ? (
            <span className="font-mono text-[11px] text-warn">Launches wait until agent, model and credential are set.</span>
          ) : null}
          {save.isSuccess ? <span role="status" className="font-mono text-[11px] text-faint">Saved.</span> : null}
          {save.error ? <span role="alert" className="font-mono text-[11px] text-err">{save.error.message}</span> : null}
          {plugin.updatedAt ? (
            <span className="ml-auto font-mono text-[11px] text-faint">updated {formatViewerDate(plugin.updatedAt)}</span>
          ) : null}
        </div>
      </form>
    </section>
  );
}
