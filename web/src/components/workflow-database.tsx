"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, useRef, useState, type FormEvent, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { SettingFailure } from "@/components/loop-settings-alert";
import { accessErrorStatus, type SettingPlace } from "@/components/workflow-setting-field";
import type { SavedTailnet } from "@/contracts";
import { savedTailnets } from "@/data/client";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  fetchOwnedWorkflowDatabases,
  fetchWorkflowDatabases,
  refinementKeys,
  removeWorkflowDatabase,
  saveWorkflowDatabase,
  type DatabaseCopy,
  type DatabaseWrite,
  type SavedDatabase,
} from "@/data/refinement-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { keyRefusal, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";
import {
  connectionStringFrom,
  parsePostgresConnectionString,
  tailscaleHostOf,
  withFieldPassword,
  withoutPassword,
} from "@/components/postgres-connection-string";

/** Settings and the owner picker share a list and the event that refreshes it. */
export function useOwnedDatabases(userId: string) {
  const queryKey = refinementKeys.databases(userId);
  useLiveSubjects([liveSubject.traceFolders(userId)], queryKey);
  return useQuery({ queryKey, queryFn: ({ signal }) => fetchOwnedWorkflowDatabases(signal) });
}

type SaveArgs = { workflowId: string; lane: string; payload: Omit<DatabaseWrite, "password"> | DatabaseCopy };

/** Send the selected scope even if the page changes while saving. Keep passwords out of mutation arguments. */
export function useDatabaseSave(userId: string, workflowId: string, lane: string, done: () => void) {
  const client = useQueryClient();
  const unsent = useRef("");
  const save = useMutation({
    networkMode: "always",
    /** Release the password when the request starts. */
    mutationFn: ({ workflowId, lane, payload }: SaveArgs) => {
      const password = unsent.current;
      unsent.current = "";
      return saveWorkflowDatabase(workflowId, "source_workflow_id" in payload ? payload : { ...payload, password }, lane);
    },
    /** Refresh both pages before leaving the form. */
    onSuccess: async (_, target) => {
      await Promise.all([
        client.invalidateQueries({ queryKey: refinementKeys.database(userId, target.workflowId) }),
        client.invalidateQueries({ queryKey: refinementKeys.databases(userId) }),
      ]);
      done();
    },
  });
  /** Save an exact selection or the typed fields. */
  function send(connection: DatabaseWrite | DatabaseCopy, refused: () => void) {
    if ("password" in connection) {
      const { password, ...payload } = connection;
      unsent.current = password;
      save.mutate({ workflowId, lane, payload }, { onError: refused });
    } else {
      save.mutate({ workflowId, lane, payload: connection }, {
        /** Refresh stale selections without issuing a read after an uncertain save. */
        onError: (error) => {
          if (error instanceof DatasetRequestError && (error.status === 409 || error.status === 404)) refused();
        },
      });
    }
  }
  return { ...save, send };
}

/** A saved key by its name, with the day it was saved where one was kept. */
export function keyName({ label, saved_at }: SavedTailnet): string {
  return saved_at ? `${label} (saved ${new Date(saved_at).toLocaleDateString()})` : label;
}

/** The caller's saved Tailscale keys, read only while one is to be shown or picked. */
export function useTailnetKeys(userId: string, wanted: boolean) {
  return useQuery({
    queryKey: refinementKeys.tailnets(userId),
    // With no change to make, the call answers the list.
    queryFn: async () => (await savedTailnets()) as readonly SavedTailnet[],
    enabled: wanted,
    // A key is added on another page, so the list is read again each time one is wanted.
    staleTime: 0,
  });
}

/** The team database of a workflow, or with a lane that lane's. */
export function WorkflowDatabase({ place, embedded = false }: {
  place: SettingPlace;
  /** When true, renders as a field row inside the Loop settings card instead of a standalone section. */
  embedded?: boolean;
}) {
  const { workflowId, userId, lane } = place;
  useObserveQueryRefusals();
  const client = useQueryClient();
  const key = refinementKeys.database(userId, workflowId);
  const refused = keyRefusal(client, key);
  const databases = useQuery({
    queryKey: key,
    queryFn: ({ signal }) => fetchWorkflowDatabases(workflowId, signal),
    notifyOnChangeProps: refused ? "all" : undefined,
  });
  // A save and a removal are announced as a change of the workflow's folder.
  useLiveSubjects([liveSubject.traceFolder(workflowId)], key);
  const heading = lane ? `Database · ${lane}` : "Database";
  const errStatus = accessErrorStatus(databases.error) ?? accessErrorStatus(refused);
  const accessLost = errStatus !== null;
  const data = accessLost ? undefined : databases.data;
  const owned = place.owned && data?.connections;
  const content = (
    <div className="space-y-2 text-[12px]">
      {accessLost ? (
        <SettingFailure
          text={errStatus === 404 ? "Database settings were not found." : "You don't have access to this database."}
        />
      ) : databases.isError ? (
        <SettingFailure text="Could not load the database." onRetry={() => void databases.refetch()} />
      ) : null}
      {!data && !databases.isError ? <p role="status" className="font-mono text-[11px] text-faint">Loading database…</p> : null}
      {owned ? <OwnerDatabase connections={owned} place={place} /> : null}
      {data && !owned ? (
        <p>{data.is_set ? "This workflow has a database connection." : "This workflow has no database connection."}</p>
      ) : null}
    </div>
  );
  if (embedded) {
    return (
      <div role="group" aria-label="Database" className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3">
        <span className="self-start text-[12px] text-muted">Database</span>
        <div className="min-w-0 space-y-1">
          {content}
          <p className="text-[11px] text-muted">
            Postgres database holding the run&apos;s board (tickets, messages, grades) that refinement jobs read.
          </p>
        </div>
      </div>
    );
  }
  return (
    <section aria-label={heading} className="surface-card">
      <h2 className="min-w-0 break-words rounded-t-[inherit] border-b border-border-soft bg-elev/65 px-4 py-2.5 font-mono text-[11.5px] font-medium">
        {heading}
      </h2>
      <div className="px-4 py-3">{content}</div>
    </section>
  );
}

/** The owner's view of one level: its saved connection, the workflow's it uses, or none, and the form. */
function OwnerDatabase({ connections, place }: { connections: SavedDatabase[]; place: SettingPlace }) {
  const { workflowId, userId, lane = "" } = place;
  const client = useQueryClient();
  const [step, setStep] = useState<"view" | "form" | "removal">("view");
  const own = connections.find((each) => each.lane === lane);
  const inherited = lane ? connections.find((each) => each.lane === "") : undefined;
  /** Read the connections again after a change, syncing Settings -> Databases too. */
  // Review note: a re-read that fails is not silent. The query turns to error with its old data kept,
  // and `WorkflowDatabase` shows "Could not load the database." with Retry above this view.
  const reread = () =>
    Promise.all([
      client.invalidateQueries({ queryKey: refinementKeys.database(userId, workflowId) }),
      client.invalidateQueries({ queryKey: refinementKeys.databases(userId) }),
    ]);
  const save = useDatabaseSave(userId, workflowId, lane, () => setStep("view"));
  const remove = useMutation({
    mutationFn: () => removeWorkflowDatabase(workflowId, lane),
    onSuccess: async () => {
      await reread();
      setStep("view");
    },
  });
  /** Move to another step, with nothing said of an earlier try. */
  const go = (next: typeof step) => {
    save.reset();
    remove.reset();
    setStep(next);
  };
  if (step === "form") {
    return <DatabaseForm saved={own} userId={userId} target={{ workflowId, workflowName: place.workflowName, lane }}
      save={save} onSave={save.send} onCancel={() => go("view")} />;
  }
  if (!own) {
    return (
      <>
        <p className="break-words">
          {inherited ? `Uses the workflow's database: ${inherited.host}:${inherited.port}, ${inherited.database}.` : "No database connected."}
        </p>
        <Button onClick={() => go("form")}>{lane ? "Connect one for this lane" : "Connect a database"}</Button>
      </>
    );
  }
  return (
    <>
      <SavedConnection connection={own} userId={userId} />
      {step === "removal" ? (
        <div className="flex flex-wrap items-center gap-2">
          {/* Review note: asked for with STA-1431; it says what confirming does, nothing about a figure. */}
          {inherited ? <span className="text-muted">The lane goes back to the workflow&apos;s database.</span> : null}
          <Button disabled={remove.isPending} onClick={() => go("view")}>Cancel</Button>
          <Button variant="danger" disabled={remove.isPending} onClick={() => remove.mutate()}>Confirm removal</Button>
        </div>
      ) : (
        <div className="flex flex-wrap gap-2">
          <Button onClick={() => go("form")}>Change</Button>
          <Button variant="danger-soft" onClick={() => go("removal")}>Remove</Button>
        </div>
      )}
      {save.isSuccess ? <p role="status" className="text-[11px] text-ok">Saved.</p> : null}
      {remove.isError ? <SettingFailure text="Could not remove the database." /> : null}
    </>
  );
}

/** One saved connection as its owner reads it; the app never sends the password back. */
function SavedConnection({ connection, userId }: { connection: SavedDatabase; userId: string }) {
  const keys = useTailnetKeys(userId, connection.tailnet_id !== null);
  const key = keys.data?.find((each) => each.tailnet_id === connection.tailnet_id);
  let way = connection.ca_certificate ? "Public address, with your CA certificate" : "Public address";
  if (connection.tailnet_id) way = key ? `Tailscale · ${keyName(key)}` : "Tailscale";
  const rows = [
    ["Server", `${connection.host}:${connection.port}`],
    ["Database name", connection.database],
    ["Login", connection.login],
    ["Reached by", way],
  ];
  return (
    <>
      <dl className="grid gap-x-3 sm:grid-cols-[11rem_minmax(0,1fr)]">
        {rows.map(([term, value]) => (
          <Fragment key={term}>
            <dt className="text-muted">{term}</dt>
            <dd className="mb-1 min-w-0 break-words">{value}</dd>
          </Fragment>
        ))}
      </dl>
      {keys.isError ? <SettingFailure text="Could not load Tailscale keys." onRetry={() => void keys.refetch()} /> : null}
    </>
  );
}

/** A form control under its name. */
function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="grid min-w-0 content-start gap-1">
      <span className="font-mono text-[10.5px] text-faint">{label}</span>
      {children}
    </label>
  );
}

type DatabaseFormProps = {
  saved: SavedDatabase | undefined;
  userId: string;
  target: { workflowId: string; workflowName: string; lane: string };
  save: Pick<ReturnType<typeof useDatabaseSave>, "isPending" | "isError" | "error" | "reset">;
  onSave: (connection: DatabaseWrite | DatabaseCopy, refused: () => void) => void;
  onCancel: () => void;
};

/** Switching to copy unmounts the manual fields, including any typed password or URI. */
export function DatabaseForm(props: DatabaseFormProps) {
  const [copying, setCopying] = useState(false);
  const { save, target } = props;
  return (
    <div className="grid gap-2">
      <button type="button" className="w-fit font-mono text-[10.5px] text-link" disabled={save.isPending}
        onClick={() => { save.reset(); setCopying(!copying); }}>
        {copying ? "Enter a connection manually" : "Copy a saved database"}
      </button>
      {copying ? (
        <CopyDatabaseForm key={JSON.stringify([target.workflowId, target.lane])} {...props} />
      ) : <ManualDatabaseForm {...props} />}
      {save.isError ? (
        <SettingFailure field="Database" text={save.error instanceof DatasetRequestError ? save.error.message : "Could not save the database."} />
      ) : null}
    </div>
  );
}

/** A source is selectable only while the listed version still exists at a different scope. */
function CopyDatabaseForm({ target, userId, save, onSave, onCancel, saved }: DatabaseFormProps) {
  const list = useOwnedDatabases(userId);
  const [choice, setChoice] = useState("");
  const { workflowId, workflowName, lane } = target;
  const options = (list.isError ? [] : list.data ?? [])
    .filter((row) => row.workflow_id !== workflowId || row.lane !== lane)
    .map((row) => ({ row, id: JSON.stringify([row.workflow_id, row.lane, row.saved_at]) }));
  const source = options.find(({ id }) => id === choice)?.row;
  const replacing = saved || list.data?.some((row) => row.workflow_id === workflowId && row.lane === lane);

  /** Send just the version chosen, never any editable fields. */
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!source || save.isPending) return;
    onSave({
      source_workflow_id: source.workflow_id, source_lane: source.lane, source_saved_at: source.saved_at,
    }, () => {
      setChoice("");
      void list.refetch();
    });
  }

  return (
    <form className="grid min-w-0 gap-2" onSubmit={submit}>
      {list.isError ? (
        <SettingFailure field="Database" text="Could not load saved databases." onRetry={() => void list.refetch()} />
      ) : list.isPending ? (
        <p role="status" className="text-muted">Loading saved databases…</p>
      ) : options.length ? (
        <>
          <Field label="Saved database">
            <select className="input min-w-0 max-w-full text-[12px]" required disabled={save.isPending}
              value={source ? choice : ""} onChange={(event) => { save.reset(); setChoice(event.target.value); }}>
              <option value="">Choose a saved database</option>
              {options.map(({ id, row }) => (
                <option key={id} value={id}>
                  {row.workflow_name} · {row.lane ? `Lane · ${row.lane}` : "Whole workflow"} · {row.host}:{row.port} · {row.database} · {row.login}
                </option>
              ))}
            </select>
          </Field>
          <p className="break-words text-muted">
            {replacing ? "Replace the connection for" : "Copy the connection to"} {workflowName} · {lane ? `Lane · ${lane}` : "Whole workflow"}
          </p>
        </>
      ) : <p role="status" className="text-muted">No other saved databases to copy.</p>}
      <SaveButtons pending={save.isPending} disabled={!source} onCancel={onCancel} />
    </form>
  );
}

/** Both entry modes wait for the save and its refresh before closing. */
function SaveButtons({ pending, disabled, onCancel }: { pending: boolean; disabled: boolean; onCancel: () => void }) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Button type="submit" variant="primary" disabled={pending || disabled}>Save</Button>
      <Button type="button" disabled={pending} onClick={onCancel}>Cancel</Button>
      {pending ? <span role="status" className="text-[11px] text-muted">Saving…</span> : null}
    </div>
  );
}

/** The password starts empty and is cleared again on refusal. */
function ManualDatabaseForm({ saved, userId, save, onSave, onCancel }: DatabaseFormProps) {
  const [host, setHost] = useState(saved?.host ?? "");
  const [port, setPort] = useState(String(saved?.port ?? 5432));
  const [database, setDatabase] = useState(saved?.database ?? "");
  const [login, setLogin] = useState(saved?.login ?? "");
  const [password, setPassword] = useState("");
  const [tailscale, setTailscale] = useState(Boolean(saved?.tailnet_id));
  const [tailnet, setTailnet] = useState(saved?.tailnet_id ?? "");
  const [certificate, setCertificate] = useState(saved?.ca_certificate ?? "");
  // A fresh form takes one string; a saved connection opens on its fields.
  const [asString, setAsString] = useState(!saved);
  const [showConnectionString, setShowConnectionString] = useState(false);
  const [connectionString, setConnectionString] = useState(
    saved
      ? connectionStringFrom({
          host: saved.host,
          port: saved.port,
          database: saved.database,
          login: saved.login,
        })
      : "",
  );
  const [stringError, setStringError] = useState("");
  const keys = useTailnetKeys(userId, tailscale);
  const noKey = tailscale && keys.data?.length === 0;
  const passwordOptional = tailscale;

  /** Apply a URI pasted into Server name; anything else stays the server name. */
  function hostChanged(value: string) {
    if (/^\s*postgres(ql)?:\/\//i.test(value)) {
      const parsed = parsePostgresConnectionString(value, { allowMissingPassword: true });
      if (!("error" in parsed)) {
        setHost(parsed.host);
        setPort(String(parsed.port));
        setDatabase(parsed.database);
        setLogin(parsed.login);
        setPassword(parsed.password);
        setTailscale(parsed.tailscale);
        setConnectionString(connectionStringFrom(parsed));
        return;
      }
    }
    setHost(value);
  }

  /** Send what is typed; a refusal keeps all of it but the password. */
  function submit(event: FormEvent) {
    event.preventDefault();
    let connection = {
      host,
      port: Number(port),
      database,
      login,
      password,
      tailnet_id: tailscale ? tailnet : null,
      ca_certificate: !tailscale && certificate.trim() ? certificate : null,
    };
    if (asString) {
      const parsed = parsePostgresConnectionString(
        withFieldPassword(connectionString, password),
      );
      if ("error" in parsed) {
        setStringError(parsed.error);
        return;
      }
      setStringError("");
      if (parsed.tailscale !== tailscale) setTailscale(parsed.tailscale);
      // The key picker renders only once Tailscale is chosen, so this click cannot have picked one.
      if (parsed.tailscale && !tailnet) {
        setStringError("Choose the Tailscale key that reaches this machine.");
        return;
      }
      connection = {
        ...connection,
        host: parsed.host,
        port: parsed.port,
        database: parsed.database,
        login: parsed.login,
        // The string carries no password after a switch from the fields, which kept it.
        password: parsed.password || password,
        tailnet_id: parsed.tailscale ? tailnet : null,
        ca_certificate:
          !parsed.tailscale && certificate.trim() ? certificate : null,
      };
    } else if (!password && !tailscale) {
      setStringError("A public address needs a password.");
      return;
    }
    setStringError("");
    setShowConnectionString(false);
    onSave(connection, () => {
      setPassword("");
      setConnectionString(withoutPassword);
    });
  }

  /** Swap between one string and the separate fields, keeping what was parsed. */
  function toggleMode() {
    setShowConnectionString(false);
    if (asString) {
      const parsed = parsePostgresConnectionString(connectionString, { allowMissingPassword: true });
      if (!("error" in parsed)) {
        setHost(parsed.host);
        setPort(String(parsed.port));
        setDatabase(parsed.database);
        setLogin(parsed.login);
        // The string's own password wins. An empty one clears the retained one only
        // when the string was edited: its input clears it on each change.
        if (parsed.password) setPassword(parsed.password);
        setTailscale(parsed.tailscale);
      }
    } else if (host && database && login) {
      setConnectionString(connectionStringFrom({ host, port: Number(port) || 5432, database, login }));
    } else {
      // A cleared field leaves no URI, so the switch cannot submit the previous one.
      setConnectionString("");
    }
    setStringError("");
    setAsString(!asString);
  }

  return (
    <form className="grid gap-2" onSubmit={submit}>
      <fieldset className="grid min-w-0 gap-2" disabled={save.isPending}>
        <div className="flex items-center justify-between gap-2">
          <button
            type="button"
            className="font-mono text-[10.5px] text-link"
            onClick={toggleMode}
          >
            {asString ? "Enter fields separately" : "Use a connection string"}
          </button>
          {asString ? (
            <Button
              type="button"
              size="sm"
              aria-pressed={showConnectionString}
              onClick={() => setShowConnectionString(!showConnectionString)}
            >
              {showConnectionString ? "Hide" : "Show"}
            </Button>
          ) : null}
        </div>
        {asString ? (
          <Field label="Connection string">
            <input
              type={showConnectionString ? "text" : "password"}
              className="input w-full text-[12px]"
              required
              autoComplete="off"
              placeholder="postgresql://login@host:5432/database"
              aria-invalid={stringError ? true : undefined}
              value={connectionString}
              onChange={(event) => {
                setConnectionString(event.target.value);
                setStringError("");
                // Editing the string drops the password typed for the host before it.
                setPassword("");
                // Reachability follows the host, even while the password is still missing.
                const tailscaleHost = tailscaleHostOf(event.target.value);
                if (tailscaleHost !== null) setTailscale(tailscaleHost);
              }}
            />
          </Field>
        ) : (
          <>
            <div className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_8rem]">
              <Field label="Server name">
                <input className="input w-full text-[12px]" required autoComplete="off" placeholder="db.example.com"
                  value={host} onChange={(event) => hostChanged(event.target.value)} />
              </Field>
              <Field label="Port">
                <input className="input w-full text-[12px]" type="number" required min={1} max={65535}
                  value={port} onChange={(event) => setPort(event.target.value)} />
              </Field>
            </div>
            <div className="grid gap-2 sm:grid-cols-3">
              <Field label="Database name">
                <input className="input w-full text-[12px]" required autoComplete="off"
                  value={database} onChange={(event) => setDatabase(event.target.value)} />
              </Field>
              <Field label="Login">
                <input className="input w-full text-[12px]" required autoComplete="off"
                  value={login} onChange={(event) => setLogin(event.target.value)} />
              </Field>
              <Field label={passwordOptional ? "Password (optional)" : "Password"}>
                <input className="input w-full text-[12px]" type="password" required={!passwordOptional} autoComplete="new-password"
                  value={password} onChange={(event) => setPassword(event.target.value)} />
              </Field>
            </div>
          </>
        )}
        <Field label="Reached by">
          <select className="input w-fit max-w-full text-[12px]" value={tailscale ? "tailscale" : "public"}
            onChange={(event) => setTailscale(event.target.value === "tailscale")}>
            <option value="public">Public address</option>
            <option value="tailscale">Tailscale</option>
          </select>
        </Field>
        {!tailscale ? (
          <Field label="CA certificate (optional)">
            <textarea className="input min-h-20 w-full font-mono text-[11px]" placeholder="-----BEGIN CERTIFICATE-----"
              value={certificate} onChange={(event) => setCertificate(event.target.value)} />
          </Field>
        ) : null}
        {tailscale && noKey ? <p className="text-warn">No saved Tailscale key. Add one in Settings, under Tailscale keys.</p> : null}
        {tailscale && !noKey ? (
          <Field label="Tailscale key">
            <select className="input w-fit max-w-full text-[12px]" required value={tailnet}
              onChange={(event) => setTailnet(event.target.value)}>
              <option value="">{keys.isPending ? "Loading Tailscale keys…" : "Choose a key"}</option>
              {keys.data?.map((each) => (
                <option key={each.tailnet_id} value={each.tailnet_id}>{keyName(each)}</option>
              ))}
              {/* Review note: the app won't remove a key a saved connection uses (`remove_tailnet` answers
                  409), so the saved one is missing here only while the list is unread. */}
              {tailnet && !keys.data?.some((each) => each.tailnet_id === tailnet) ? (
                <option value={tailnet}>Linked Tailscale key</option>
              ) : null}
            </select>
          </Field>
        ) : null}
      </fieldset>
      {tailscale && keys.isError ? <SettingFailure text="Could not load Tailscale keys." onRetry={() => void keys.refetch()} /> : null}
      <SaveButtons pending={save.isPending} disabled={noKey} onCancel={onCancel} />
      {stringError ? <p role="alert" className="text-[11px] text-warn">{stringError}</p> : null}
    </form>
  );
}
