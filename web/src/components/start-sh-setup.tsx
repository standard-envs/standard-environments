"use client";

import { useQuery } from "@tanstack/react-query";
import { type ReactNode, useId, useState } from "react";

import { Button } from "@/components/ui/button";
import type { VerifierModes } from "@/contracts";
import type { RunLaunchRequest } from "@/data/run-setup";
import { fetchStartEnv, type StartEnv, type StartEnvOptions } from "@/data/start-env-client";
import type { Choices } from "@/data/team-plans-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { startShSiteGrades } from "@/lib/start-sh-picks";

/** The page's own way to start a run, and why it cannot right now. */
type Launch = {
  start: (request: RunLaunchRequest) => Promise<unknown>; disabled: boolean; refusal: string | null;
};
/** What one name holds while it is edited: a login's option value, or typed text. */
type Pick = { login?: string; value?: string };
/** The names form while it is edited: what each name holds, the names added by hand, and the one being typed. */
type Names = { picks: Record<string, Pick>; added: string[]; draft: string };
/** One exact launcher argument row with a stable key. */
type ArgRow = { id: number; value: string };
/** Exact-argument state: off by default, ordered literal tokens, and next row key. */
type ArgsState = { exact: boolean; items: ArgRow[]; nextId: number };
/** What the panel over the form fills: the agents changed, the judge as the script's names or, where the site grades, as an
 *  ordinary run sends it, the names the form leaves to it, and why it cannot start. */
export type Panel = {
  seats?: Choices["seats"]; env?: StartEnv; judge?: { env: Record<string, string>; judgeCredentialId: string };
  names: ReadonlySet<string>; refusal: string | null;
};
/** A start.sh run being set up: what it can take, whether the site grades it, and its form. */
export type StartSh = {
  offer: StartEnvOptions;
  siteGradesFor: (hiddenJudgeNames: ReadonlySet<string>, suppliedJudgeNames?: ReadonlySet<string>) => boolean;
  form: (panel?: Panel) => ReactNode;
};

/** A login's option value: the credential and which part of it the name takes. */
function loginId({ credential_id, part }: StartEnvOptions["logins"][number]) {
  return `${credential_id}:${part}`;
}

/** The `.env` names currently filled in the form, excluding declared names hidden by the judge panel. */
function filledEnvNames(offer: StartEnvOptions, names: Names, hiddenJudgeNames: ReadonlySet<string>): Set<string> {
  const filled = new Set<string>();
  const declared = offer.names.filter(({ name }) => !hiddenJudgeNames.has(name) && !names.added.includes(name));
  for (const name of [...declared.map((row) => row.name), ...names.added]) {
    const pick = names.picks[name];
    const hasLogin = Boolean(pick?.login && offer.logins.some((login) => loginId(login) === pick.login));
    if (hasLogin || pick?.value) filled.add(name);
  }
  return filled;
}

/** The option to run this version's own start.sh, over the setup that shows its form. */
export function StartShSetup({ taskId, contributorId, devUserId, on, onToggle, verifierModes, children, ...launch }: {
  taskId: string; contributorId: string; devUserId: string; children: (startSh?: StartSh) => ReactNode;
  on: boolean; onToggle: (on: boolean) => void; verifierModes?: VerifierModes | null;
} & Launch) {
  const key = ["start-env", devUserId, taskId];
  const own = contributorId === devUserId;
  const offer = useQuery({
    queryKey: key, queryFn: ({ signal }) => fetchStartEnv(taskId, signal), enabled: own, retry: false,
  });
  useLiveSubjects([own && Boolean(offer.data) && liveSubject.credentials(devUserId)], key);
  // Held here, so switching the option loses nothing picked or typed.
  const [names, setNames] = useState<Names>({ picks: {}, added: [], draft: "" });
  const [args, setArgs] = useState<ArgsState>({ exact: false, items: [], nextId: 0 });
  const options = on ? offer.data : undefined;
  return <>
    {offer.data ? <label className="flex items-center gap-2 border-b border-border px-3 py-2 text-xs text-text">
      <input type="checkbox" checked={on} onChange={(event) => onToggle(event.target.checked)} />
      Run the package&apos;s start.sh
    </label> : offer.isError && <p role="alert" className="p-3 text-xs text-err">
      {offer.error.message} <Button type="button" size="sm" onClick={() => void offer.refetch()}>Retry</Button>
    </p>}
    {children(options ? {
      offer: options,
      siteGradesFor: (hidden, supplied) =>
        startShSiteGrades(options, verifierModes, args.exact, filledEnvNames(options, names, hidden), supplied),
      form: (panel) => <StartEnvForm offer={options} names={names} onNames={setNames} args={args} onArgs={setArgs} panel={panel} {...launch} />,
    } : undefined)}
  </>;
}

/** One row per name of the package's `.env` the panel does not fill; a name left empty is not written. */
function StartEnvForm({ offer, names, onNames, args, onArgs, panel, start, disabled, refusal: blocked }: {
  offer: StartEnvOptions; names: Names; onNames: (names: Names) => void;
  args: ArgsState; onArgs: (args: ArgsState) => void; panel?: Panel;
} & Launch) {
  const note = useId();
  const { picks, added, draft } = names;
  const declared = offer.names.filter(({ name }) => !panel?.names.has(name) && !added.includes(name));
  const live = [...declared.filter((row) => !row.optional).map((row) => row.name), ...added];
  const optional = declared.filter((row) => row.optional).map((row) => row.name);
  const refusal = blocked ?? panel?.refusal;
  const canAdd = /^[A-Za-z_][A-Za-z0-9_]*$/.test(draft) && !live.includes(draft);
  /** The saved login picked for *name*, if the person still has it. */
  const loginOf = (name: string) => offer.logins.find((login) => loginId(login) === picks[name]?.login);

  /** Keep what one name holds. */
  function edit(name: string, pick: Pick) {
    onNames({ ...names, picks: { ...picks, [name]: pick } });
  }

  /** Append one empty literal argument token. */
  function addArg() {
    onArgs({ ...args, items: [...args.items, { id: args.nextId, value: "" }], nextId: args.nextId + 1 });
  }

  /** Replace one argument token verbatim without trimming or splitting. */
  function editArg(id: number, value: string) {
    onArgs({ ...args, items: args.items.map((item) => item.id === id ? { id, value } : item) });
  }

  /** Remove one argument token by its stable row id. */
  function removeArg(id: number) {
    onArgs({ ...args, items: args.items.filter((item) => item.id !== id) });
  }

  /** Start the run with every name that holds something and the panel's picks, which win. */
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
    Object.assign(startEnv, panel?.env);
    // The API starts a package's own launcher on this lane only.
    void start({
      selection: "team-harness", sandbox: "gcpbatch", startEnv,
      ...(args.exact && { startArgs: args.items.map((item) => item.value) }),
      ...panel?.judge, ...(panel?.seats && { teamSeats: panel.seats }),
    }).catch(() => undefined);
  }

  /** The saved login and the typed value one name can take. */
  function row(name: string) {
    const login = loginOf(name);
    return <div key={name} className="grid gap-1">
      <span className="break-all font-mono text-[11px] text-muted">{name}</span>
      <div className="flex min-w-0 flex-wrap gap-2">
        <select aria-label={`${name} login`} className="input min-w-0 flex-1" value={login ? loginId(login) : ""}
          onChange={(event) => edit(name, { ...picks[name], login: event.target.value })}>
          <option value="">No saved login</option>
          {offer.logins.map((one) => <option key={loginId(one)} value={loginId(one)}>{one.label} · {one.part}</option>)}
        </select>
        {!login && <input aria-label={`${name} value`} aria-describedby={note} className="input min-w-0 flex-1"
          autoComplete="off" value={picks[name]?.value ?? ""}
          onChange={(event) => edit(name, { value: event.target.value })} />}
      </div>
    </div>;
  }

  return <section aria-label="start.sh setup" className="min-h-0 min-w-0 flex-1 overflow-y-auto p-4 text-xs">
    <div className="mx-auto grid max-w-[560px] gap-3">
      {/* Review finding (an unasked caveat, UI rule 2) shown invalid: this wording was asked for. */}
      <p id={note} className="text-warn">
        Plain values and arguments are saved with the run and visible to anyone who can open it. Pick a saved login for a key.
      </p>
      {live.map(row)}
      {optional.length > 0 && <details>
        <summary className="cursor-pointer text-muted">Optional names ({optional.length})</summary>
        <div className="mt-2 grid gap-3">{optional.map(row)}</div>
      </details>}
      <div className="flex gap-2">
        <input aria-label="Add a name" placeholder="ANOTHER_NAME" className="input min-w-0 flex-1 font-mono"
          value={draft} onChange={(event) => onNames({ ...names, draft: event.target.value.trim() })} />
        <Button type="button" disabled={!canAdd} onClick={() => onNames({ picks, added: [...added, draft], draft: "" })}>Add</Button>
      </div>
      <div className="grid gap-2 border-t border-border pt-3">
        <label className="flex items-center gap-2 text-xs text-text">
          <input type="checkbox" checked={args.exact} onChange={(event) => onArgs({ ...args, exact: event.target.checked })} />
          Pass exact arguments
        </label>
        {args.exact && <div className="grid gap-2">
          <p className="text-muted">
            {`start.sh receives ${args.items.length} ${args.items.length === 1 ? "argument" : "arguments"}. The platform adds no flags. The script grades the run.`}
          </p>
          {args.items.map((item, index) => <div key={item.id} className="flex items-start gap-2">
            <textarea rows={1} aria-label={`Argument ${index + 1}`} aria-describedby={note} autoComplete="off"
              className="input min-w-0 flex-1 resize-y font-mono" value={item.value}
              onChange={(event) => editArg(item.id, event.target.value)} />
            <Button type="button" size="sm" aria-label={`Remove argument ${index + 1}`}
              onClick={() => removeArg(item.id)}>Remove</Button>
          </div>)}
          <div>
            <Button type="button" size="sm" onClick={addArg}>Add argument</Button>
          </div>
        </div>}
      </div>
      {refusal && <p role="status" className="text-warn">{refusal}</p>}
      <Button type="button" variant="primary" disabled={disabled || Boolean(panel?.refusal)} onClick={run}>▸ Run start.sh</Button>
    </div>
  </section>;
}
