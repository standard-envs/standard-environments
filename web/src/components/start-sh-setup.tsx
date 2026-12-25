"use client";

import { useQuery } from "@tanstack/react-query";
import { Activity, type ReactNode, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import type { RunLaunchRequest } from "@/data/run-setup";
import { fetchStartEnv, type StartEnv, type StartEnvOptions } from "@/data/start-env-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

/** The page's own way to start a run, and why it cannot right now. */
type Launch = {
  start: (request: RunLaunchRequest) => Promise<unknown>; disabled: boolean; refusal: string | null;
};
/** What one name holds while it is edited: a login's option value, or typed text. */
type Pick = { login?: string; value?: string };

/** A login's option value: the credential and which part of it the name takes. */
function loginId({ credential_id, part }: StartEnvOptions["logins"][number]) {
  return `${credential_id}:${part}`;
}

/** The option to run this version's own start.sh, over the ordinary setup it replaces. */
export function StartShSetup({ taskId, contributorId, devUserId, on, onToggle, children, ...launch }: {
  taskId: string; contributorId: string; devUserId: string; children: ReactNode;
  on: boolean; onToggle: (on: boolean) => void;
} & Launch) {
  const key = ["start-env", devUserId, taskId];
  const own = contributorId === devUserId;
  const offer = useQuery({
    queryKey: key, queryFn: ({ signal }) => fetchStartEnv(taskId, signal), enabled: own, retry: false,
  });
  useLiveSubjects([own && Boolean(offer.data) && liveSubject.credentials(devUserId)], key);
  const shown = on && Boolean(offer.data);
  return <>
    {offer.data ? <label className="flex items-center gap-2 border-b border-border px-3 py-2 text-xs text-text">
      <input type="checkbox" checked={on} onChange={(event) => onToggle(event.target.checked)} />
      Run the package&apos;s start.sh
    </label> : offer.isError && <p role="alert" className="p-3 text-xs text-err">
      {offer.error.message} <Button type="button" size="sm" onClick={() => void offer.refetch()}>Retry</Button>
    </p>}
    {/* The hidden side keeps its state, so a switch loses nothing picked or typed. */}
    {offer.data && <Activity mode={shown ? "visible" : "hidden"}><StartEnvForm offer={offer.data} {...launch} /></Activity>}
    <Activity mode={shown ? "hidden" : "visible"}>{children}</Activity>
  </>;
}

/** One row per name of the package's `.env`; a name left empty is not written. */
function StartEnvForm({ offer, start, disabled, refusal }: { offer: StartEnvOptions } & Launch) {
  const note = useId();
  const [picks, setPicks] = useState<Record<string, Pick>>({});
  const [added, setAdded] = useState<string[]>([]);
  const [draft, setDraft] = useState("");
  const live = [...offer.names.filter((row) => !row.optional).map((row) => row.name), ...added];
  const optional = offer.names.filter((row) => row.optional).map((row) => row.name)
    .filter((name) => !added.includes(name));
  const canAdd = /^[A-Za-z_][A-Za-z0-9_]*$/.test(draft) && !live.includes(draft);
  /** The saved login picked for *name*, if the person still has it. */
  const loginOf = (name: string) => offer.logins.find((login) => loginId(login) === picks[name]?.login);

  /** Start the run with every name that holds something. */
  function run() {
    // No prototype, so the name `__proto__` is sent like any other.
    const startEnv: StartEnv = Object.create(null);
    for (const name of [...live, ...optional]) {
      const login = loginOf(name);
      const value = picks[name]?.value;
      if (login) startEnv[name] = { credential: login.credential_id, part: login.part };
      // Review finding (an empty name must stop the run) shown invalid: only the launcher
      // knows whether it has a default, so the name is left out (Code rule 14).
      else if (value) startEnv[name] = { value };
    }
    // The API starts a package's own launcher on this lane only, and it picks its own models.
    void start({ selection: "team-harness", sandbox: "gcpbatch", startEnv }).catch(() => undefined);
  }

  /** The saved login and the typed value one name can take. */
  function row(name: string) {
    const login = loginOf(name);
    return <div key={name} className="grid gap-1">
      <span className="break-all font-mono text-[11px] text-muted">{name}</span>
      <div className="flex min-w-0 flex-wrap gap-2">
        <select aria-label={`${name} login`} className="input min-w-0 flex-1" value={login ? loginId(login) : ""}
          onChange={(event) => setPicks({ ...picks, [name]: { ...picks[name], login: event.target.value } })}>
          <option value="">No saved login</option>
          {offer.logins.map((one) => <option key={loginId(one)} value={loginId(one)}>{one.label} · {one.part}</option>)}
        </select>
        {!login && <input aria-label={`${name} value`} aria-describedby={note} className="input min-w-0 flex-1"
          autoComplete="off" value={picks[name]?.value ?? ""}
          onChange={(event) => setPicks({ ...picks, [name]: { value: event.target.value } })} />}
      </div>
    </div>;
  }

  return <section aria-label="start.sh setup" className="min-h-0 min-w-0 flex-1 overflow-y-auto p-4 text-xs">
    <div className="mx-auto grid max-w-[560px] gap-3">
      {/* Review finding (an unasked caveat, UI rule 2) shown invalid: this wording was asked for. */}
      <p id={note} className="text-warn">
        Saved with the run and visible to anyone who can open it. Pick a saved login for a key.
      </p>
      {live.map(row)}
      {optional.length > 0 && <details>
        <summary className="cursor-pointer text-muted">Optional names ({optional.length})</summary>
        <div className="mt-2 grid gap-3">{optional.map(row)}</div>
      </details>}
      <div className="flex gap-2">
        <input aria-label="Add a name" placeholder="ANOTHER_NAME" className="input min-w-0 flex-1 font-mono"
          value={draft} onChange={(event) => setDraft(event.target.value.trim())} />
        <Button type="button" disabled={!canAdd} onClick={() => { setAdded([...added, draft]); setDraft(""); }}>Add</Button>
      </div>
      {refusal && <p role="status" className="text-warn">{refusal}</p>}
      <Button type="button" variant="primary" disabled={disabled} onClick={run}>▸ Run start.sh</Button>
    </div>
  </section>;
}
