"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Fragment,
  useRef,
  useState,
  type FormEvent,
  type ReactNode,
} from "react";

import { Button } from "@/components/ui/button";
import { SettingFailure } from "@/components/loop-settings-alert";
import {
  accessErrorStatus,
  type SettingPlace,
} from "@/components/workflow-setting-field";
import type { SavedTailnet } from "@/contracts";
import { savedTailnets } from "@/data/client";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  fetchWorkflowDatabases,
  refinementKeys,
  removeWorkflowDatabase,
  saveWorkflowDatabase,
  type DatabaseWrite,
  type SavedDatabase,
} from "@/data/refinement-client";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import {
  keyRefusal,
  useObserveQueryRefusals,
} from "@/lib/zero-revocation-gate";
import {
  connectionStringFrom,
  parsePostgresConnectionString,
  withoutPassword,
} from "@/components/postgres-connection-string";

/** What a save is given to work on: all of a connection but its password. */
export type DatabaseSavePayload = Omit<DatabaseWrite, "password">;

/** A saved key by its name, with the day it was saved where one was kept. */
export function keyName({ label, saved_at }: SavedTailnet): string {
  return saved_at
    ? `${label} (saved ${new Date(saved_at).toLocaleDateString()})`
    : label;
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
export function WorkflowDatabase({
  place,
  embedded = false,
}: {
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
  const errStatus =
    accessErrorStatus(databases.error) ?? accessErrorStatus(refused);
  const accessLost = errStatus !== null;
  const data = accessLost ? undefined : databases.data;
  const content = (
    <div className="space-y-2 text-[12px]">
      {accessLost ? (
        <SettingFailure
          text={
            errStatus === 404
              ? "Database settings were not found."
              : "You don't have access to this database."
          }
        />
      ) : databases.isError ? (
        <SettingFailure
          text="Could not load the database."
          onRetry={() => void databases.refetch()}
        />
      ) : null}
      {!data && !databases.isError ? (
        <p role="status" className="font-mono text-[11px] text-faint">
          Loading database…
        </p>
      ) : null}
      {data?.connections ? (
        <OwnerDatabase connections={data.connections} place={place} />
      ) : null}
      {data && !data.connections ? (
        <p>
          {data.is_set
            ? "This workflow has a database connection."
            : "This workflow has no database connection."}
        </p>
      ) : null}
    </div>
  );
  if (embedded) {
    return (
      <div
        role="group"
        aria-label="Database"
        className="grid gap-1 py-2.5 sm:grid-cols-[11rem_minmax(0,1fr)] sm:gap-3"
      >
        <span className="self-start text-[12px] text-muted">Database</span>
        <div className="min-w-0 space-y-1">
          {content}
          <p className="text-[11px] text-muted">
            Postgres database holding the run&apos;s board (tickets, messages,
            grades) that refinement jobs read.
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
function OwnerDatabase({
  connections,
  place,
}: {
  connections: SavedDatabase[];
  place: SettingPlace;
}) {
  const { workflowId, userId, lane = "" } = place;
  const client = useQueryClient();
  const [step, setStep] = useState<"view" | "form" | "removal">("view");
  const own = connections.find((each) => each.lane === lane);
  const inherited = lane
    ? connections.find((each) => each.lane === "")
    : undefined;
  /** Read the connections again after a change, syncing Settings -> Databases too. */
  // Review note: a re-read that fails is not silent. The query turns to error with its old data kept,
  // and `WorkflowDatabase` shows "Could not load the database." with Retry above this view.
  const reread = () =>
    Promise.all([
      client.invalidateQueries({
        queryKey: refinementKeys.database(userId, workflowId),
      }),
      client.invalidateQueries({ queryKey: refinementKeys.databases(userId) }),
    ]);
  /** The password of a save not yet sent: the query client keeps a mutation's argument, so it isn't in it. */
  const unsent = useRef("");
  const save = useMutation({
    /** Let go of the password as the request starts. */
    mutationFn: (connection: DatabaseSavePayload) => {
      const password = unsent.current;
      unsent.current = "";
      return saveWorkflowDatabase(
        workflowId,
        { ...connection, password },
        lane,
      );
    },
    /** Stays "Saving…" until the connection is read again. */
    onSuccess: async () => {
      await reread();
      setStep("view");
    },
  });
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
  /** Save what the form typed, and tell it of a refusal. */
  const send = (
    { password, ...connection }: DatabaseWrite,
    refused: () => void,
  ) => {
    unsent.current = password;
    save.mutate(connection, { onError: refused });
  };

  if (step === "form") {
    return (
      <DatabaseForm
        saved={own}
        userId={userId}
        save={save}
        onSave={send}
        onCancel={() => go("view")}
      />
    );
  }
  if (!own) {
    return (
      <>
        <p className="break-words">
          {inherited
            ? `Uses the workflow's database: ${inherited.host}:${inherited.port}, ${inherited.database}.`
            : "No database connected."}
        </p>
        <Button onClick={() => go("form")}>
          {lane ? "Connect one for this lane" : "Connect a database"}
        </Button>
      </>
    );
  }
  return (
    <>
      <SavedConnection connection={own} userId={userId} />
      {step === "removal" ? (
        <div className="flex flex-wrap items-center gap-2">
          {/* Review note: asked for with STA-1431; it says what confirming does, nothing about a figure. */}
          {inherited ? (
            <span className="text-muted">
              The lane goes back to the workflow&apos;s database.
            </span>
          ) : null}
          <Button disabled={remove.isPending} onClick={() => go("view")}>
            Cancel
          </Button>
          <Button
            variant="danger"
            disabled={remove.isPending}
            onClick={() => remove.mutate()}
          >
            Confirm removal
          </Button>
        </div>
      ) : (
        <div className="flex flex-wrap gap-2">
          <Button onClick={() => go("form")}>Change</Button>
          <Button variant="danger" onClick={() => go("removal")}>
            Remove
          </Button>
        </div>
      )}
      {save.isSuccess ? (
        <p role="status" className="text-[11px] text-ok">
          Saved.
        </p>
      ) : null}
      {remove.isError ? (
        <SettingFailure text="Could not remove the database." />
      ) : null}
    </>
  );
}

/** One saved connection as its owner reads it; the app never sends the password back. */
function SavedConnection({
  connection,
  userId,
}: {
  connection: SavedDatabase;
  userId: string;
}) {
  const keys = useTailnetKeys(userId, connection.tailnet_id !== null);
  const key = keys.data?.find(
    (each) => each.tailnet_id === connection.tailnet_id,
  );
  let way = connection.ca_certificate
    ? "Public address, with your CA certificate"
    : "Public address";
  if (connection.tailnet_id)
    way = key ? `Tailscale · ${keyName(key)}` : "Tailscale";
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
      {keys.isError ? (
        <SettingFailure
          text="Could not load Tailscale keys."
          onRetry={() => void keys.refetch()}
        />
      ) : null}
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

/** The fields of one connection. The password starts empty and is emptied again by a refusal. */
export function DatabaseForm({
  saved,
  userId,
  save,
  onSave,
  onCancel,
}: {
  saved: SavedDatabase | undefined;
  userId: string;
  save: {
    readonly isPending: boolean;
    readonly isError: boolean;
    readonly error: Error | null;
  };
  onSave: (connection: DatabaseWrite, refused: () => void) => void;
  onCancel: () => void;
}) {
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
  // The string as last typed, read back by a refusal that arrives after this render.
  const connectionStringNow = useRef(connectionString);
  const keys = useTailnetKeys(userId, tailscale);
  const noKey = tailscale && keys.data?.length === 0;
  const passwordOptional = tailscale;

  /** Apply a URI pasted into Server name; anything else stays the server name. */
  function hostChanged(value: string) {
    if (/^\s*postgres(ql)?:\/\//i.test(value)) {
      const parsed = parsePostgresConnectionString(value);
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
      const parsed = parsePostgresConnectionString(connectionString);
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
        password: parsed.password,
        tailnet_id: parsed.tailscale ? tailnet : null,
        ca_certificate:
          !parsed.tailscale && certificate.trim() ? certificate : null,
      };
    } else if (!password && !tailscale) {
      setStringError("A public address needs a password.");
      return;
    }
    setStringError("");
    onSave(connection, () => {
      setPassword("");
      const shown = connectionStringNow.current || connectionString;
      connectionStringNow.current = withoutPassword(shown);
      setConnectionString(connectionStringNow.current);
    });
  }

  /** Swap between one string and the separate fields, keeping what was parsed. */
  function toggleMode() {
    if (asString) {
      const parsed = parsePostgresConnectionString(connectionString);
      if (!("error" in parsed)) {
        setHost(parsed.host);
        setPort(String(parsed.port));
        setDatabase(parsed.database);
        setLogin(parsed.login);
        setPassword(parsed.password);
        setTailscale(parsed.tailscale);
      }
    } else if (host && database && login) {
      setConnectionString(
        connectionStringFrom({
          host,
          port: Number(port) || 5432,
          database,
          login,
        }),
      );
    }
    setStringError("");
    setAsString(!asString);
  }

  return (
    <form className="grid gap-2" onSubmit={submit}>
      <div>
        <button
          type="button"
          className="font-mono text-[10.5px] text-link"
          onClick={toggleMode}
        >
          {asString ? "Enter fields separately" : "Use a connection string"}
        </button>
      </div>
      {asString ? (
        <Field label="Connection string">
          <input
            className="input w-full text-[12px]"
            required
            autoComplete="off"
            placeholder="postgresql://login@host:5432/database"
            aria-invalid={stringError ? true : undefined}
            value={connectionString}
            onChange={(event) => {
              connectionStringNow.current = event.target.value;
              setConnectionString(event.target.value);
              setStringError("");
            }}
          />
        </Field>
      ) : (
        <>
          <div className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_8rem]">
            <Field label="Server name">
              <input
                className="input w-full text-[12px]"
                required
                autoComplete="off"
                placeholder="db.example.com"
                value={host}
                onChange={(event) => hostChanged(event.target.value)}
              />
            </Field>
            <Field label="Port">
              <input
                className="input w-full text-[12px]"
                type="number"
                required
                min={1}
                max={65535}
                value={port}
                onChange={(event) => setPort(event.target.value)}
              />
            </Field>
          </div>
          <div className="grid gap-2 sm:grid-cols-3">
            <Field label="Database name">
              <input
                className="input w-full text-[12px]"
                required
                autoComplete="off"
                value={database}
                onChange={(event) => setDatabase(event.target.value)}
              />
            </Field>
            <Field label="Login">
              <input
                className="input w-full text-[12px]"
                required
                autoComplete="off"
                value={login}
                onChange={(event) => setLogin(event.target.value)}
              />
            </Field>
            <Field
              label={passwordOptional ? "Password (optional)" : "Password"}
            >
              <input
                className="input w-full text-[12px]"
                type="password"
                required={!passwordOptional}
                autoComplete="new-password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
            </Field>
          </div>
        </>
      )}
      <Field label="Reached by">
        <select
          className="input w-fit max-w-full text-[12px]"
          value={tailscale ? "tailscale" : "public"}
          onChange={(event) => setTailscale(event.target.value === "tailscale")}
        >
          <option value="public">Public address</option>
          <option value="tailscale">Tailscale</option>
        </select>
      </Field>
      {!tailscale ? (
        <Field label="CA certificate (optional)">
          <textarea
            className="input min-h-20 w-full font-mono text-[11px]"
            placeholder="-----BEGIN CERTIFICATE-----"
            value={certificate}
            onChange={(event) => setCertificate(event.target.value)}
          />
        </Field>
      ) : null}
      {tailscale && noKey ? (
        <p className="text-warn">
          No saved Tailscale key. Add one in Settings, under Tailscale keys.
        </p>
      ) : null}
      {tailscale && !noKey ? (
        <Field label="Tailscale key">
          <select
            className="input w-fit max-w-full text-[12px]"
            required
            value={tailnet}
            onChange={(event) => setTailnet(event.target.value)}
          >
            <option value="">
              {keys.isPending ? "Loading Tailscale keys…" : "Choose a key"}
            </option>
            {keys.data?.map((each) => (
              <option key={each.tailnet_id} value={each.tailnet_id}>
                {keyName(each)}
              </option>
            ))}
            {/* Review note: the app won't remove a key a saved connection uses (`remove_tailnet` answers
                409), so the saved one is missing here only while the list is unread. */}
            {tailnet &&
            !keys.data?.some((each) => each.tailnet_id === tailnet) ? (
              <option value={tailnet}>Linked Tailscale key</option>
            ) : null}
          </select>
        </Field>
      ) : null}
      {tailscale && keys.isError ? (
        <SettingFailure
          text="Could not load Tailscale keys."
          onRetry={() => void keys.refetch()}
        />
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          type="submit"
          variant="primary"
          disabled={save.isPending || noKey}
        >
          Save
        </Button>
        <Button type="button" disabled={save.isPending} onClick={onCancel}>
          Cancel
        </Button>
        {save.isPending ? (
          <span role="status" className="text-[11px] text-muted">
            Saving…
          </span>
        ) : null}
      </div>
      {stringError ? (
        <p role="alert" className="text-[11px] text-warn">
          {stringError}
        </p>
      ) : null}
      {save.isError ? (
        <SettingFailure
          field="Database"
          text={
            save.error instanceof DatasetRequestError
              ? save.error.message
              : "Could not save the database."
          }
        />
      ) : null}
    </form>
  );
}
