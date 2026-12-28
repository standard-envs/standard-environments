"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { Fragment, useMemo, useRef, useState, type ReactNode } from "react";

import { trimLane } from "@/app/(app)/tasks/workflows/workflow-lane-name";
import { SettingFailure } from "@/components/loop-settings-alert";
import { Button } from "@/components/ui/button";
import {
  DatabaseForm,
  keyName,
  useTailnetKeys,
  type DatabaseSavePayload,
} from "@/components/workflow-database";
import type { SavedTailnet } from "@/contracts";
import {
  fetchOwnedWorkflowDatabases,
  refinementKeys,
  removeWorkflowDatabase,
  saveWorkflowDatabase,
  type DatabaseWrite,
  type OwnedDatabase,
} from "@/data/refinement-client";
import { fetchTraceFolders, traceKeys, type TraceFolder } from "@/data/traces-client";
import { fetchWorkflowLanes, workflowKeys } from "@/data/workflow-runs-client";
import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { queryView, useMarkContent } from "@/lib/page-reads";

import { settingsSectionHref } from "./settings-sections";

const CUSTOM_LANE = "__custom__";

/** Format how a saved database is reached, using the saved key date when loaded. */
function reachabilityLabel(
  connection: OwnedDatabase,
  keys: readonly SavedTailnet[] | undefined,
): string {
  if (connection.tailnet_id) {
    const matched = keys?.find((each) => each.tailnet_id === connection.tailnet_id);
    if (matched) return `Tailscale · ${keyName(matched)}`;
    return connection.tailnet_label ? `Tailscale · ${connection.tailnet_label}` : "Tailscale";
  }
  return connection.ca_certificate ? "Public address, with your CA certificate" : "Public address";
}

/** One saved database connection row with inline Change and Remove controls. */
function DatabaseRow({
  connection,
  hasWorkflowDefault,
  userId,
  keys,
}: {
  readonly connection: OwnedDatabase;
  readonly hasWorkflowDefault: boolean;
  readonly userId: string;
  readonly keys: readonly SavedTailnet[] | undefined;
}) {
  const client = useQueryClient();
  const [step, setStep] = useState<"view" | "form" | "removal">("view");
  const unsent = useRef("");
  const { workflow_id: workflowId, lane } = connection;

  /** Invalidate both the Settings list and this workflow's Loop settings query. */
  const reread = () =>
    Promise.all([
      client.invalidateQueries({ queryKey: refinementKeys.databases(userId) }),
      client.invalidateQueries({ queryKey: refinementKeys.database(userId, workflowId) }),
    ]);

  const save = useMutation({
    /** Release the password ref as soon as the save request starts. */
    mutationFn: (payload: DatabaseSavePayload) => {
      const password = unsent.current;
      unsent.current = "";
      return saveWorkflowDatabase(workflowId, { ...payload, password }, lane);
    },
    /** Keep the form pending until both Settings and Loop settings queries refresh. */
    onSuccess: async () => {
      await reread();
      setStep("view");
    },
  });

  const remove = useMutation({
    /** Delete this workflow or lane database connection on the server. */
    mutationFn: () => removeWorkflowDatabase(workflowId, lane),
    /** Refresh both Settings and Loop settings views after removal. */
    onSuccess: async () => {
      await reread();
      setStep("view");
    },
  });

  /** Switch inline row mode while clearing earlier mutation errors. */
  const go = (next: typeof step) => {
    save.reset();
    remove.reset();
    setStep(next);
  };

  /** Submit edited connection details while keeping the password out of query cache. */
  const send = ({ password, ...payload }: DatabaseWrite, refused: () => void) => {
    unsent.current = password;
    save.mutate(payload, { onError: refused });
  };

  const rows = [
    ["Server", `${connection.host}:${connection.port}`],
    ["Database name", connection.database],
    ["Login", connection.login],
    ["Reached by", reachabilityLabel(connection, keys)],
  ];

  return (
    <li className="space-y-2 border-t border-border-soft px-4 py-3 text-[12px] first:border-t-0">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-mono text-[11px] font-medium text-text">
          {lane ? `Lane · ${lane}` : "Whole workflow"}
        </span>
        {step === "view" ? (
          <div className="flex flex-wrap gap-2">
            <Button size="sm" onClick={() => go("form")}>Change</Button>
            <Button size="sm" variant="danger" onClick={() => go("removal")}>Remove</Button>
          </div>
        ) : null}
      </div>

      {step === "form" ? (
        <DatabaseForm saved={connection} userId={userId} save={save} onSave={send} onCancel={() => go("view")} />
      ) : (
        <>
          <dl className="grid gap-x-3 sm:grid-cols-[11rem_minmax(0,1fr)]">
            {rows.map(([term, value]) => (
              <Fragment key={term}>
                <dt className="text-muted">{term}</dt>
                <dd className="mb-1 min-w-0 break-words">{value}</dd>
              </Fragment>
            ))}
          </dl>
          {step === "removal" ? (
            <div className="flex flex-wrap items-center gap-2">
              {lane && hasWorkflowDefault ? (
                <span className="text-muted">The lane goes back to the workflow&apos;s database.</span>
              ) : null}
              <Button size="sm" disabled={remove.isPending} onClick={() => go("view")}>Cancel</Button>
              <Button size="sm" variant="danger" disabled={remove.isPending} onClick={() => remove.mutate()}>
                Confirm removal
              </Button>
            </div>
          ) : null}
          {save.isSuccess ? <p role="status" className="text-[11px] text-ok">Saved.</p> : null}
          {remove.isError ? <SettingFailure text="Could not remove the database." /> : null}
        </>
      )}
    </li>
  );
}

/** Add or replace a database connection for a chosen owned workflow and optional lane. */
function ConnectDatabaseCard({
  userId,
  ownedWorkflows,
  connections,
  onDone,
}: {
  readonly userId: string;
  readonly ownedWorkflows: readonly TraceFolder[];
  readonly connections: readonly OwnedDatabase[];
  readonly onDone: () => void;
}) {
  const client = useQueryClient();
  const [workflowId, setWorkflowId] = useState(ownedWorkflows[0]?.folder_id ?? "");
  const activeWorkflowId = ownedWorkflows.some((folder) => folder.folder_id === workflowId)
    ? workflowId
    : (ownedWorkflows[0]?.folder_id ?? "");
  const [laneChoice, setLaneChoice] = useState("");
  const [customLane, setCustomLane] = useState("");
  const [laneError, setLaneError] = useState<string | null>(null);
  const unsent = useRef("");

  const lanesQuery = useQuery({
    queryKey: workflowKeys.lanes(userId, activeWorkflowId),
    queryFn: ({ signal }) => fetchWorkflowLanes(activeWorkflowId, signal),
    enabled: Boolean(activeWorkflowId),
  });

  const knownLanes = useMemo(() => {
    const names = new Set<string>();
    for (const lane of lanesQuery.data ?? []) names.add(lane.name);
    for (const conn of connections) {
      if (conn.workflow_id === activeWorkflowId && conn.lane) names.add(conn.lane);
    }
    return [...names].sort((left, right) => left.localeCompare(right));
  }, [activeWorkflowId, connections, lanesQuery.data]);

  const resolvedLane = laneChoice === CUSTOM_LANE ? trimLane(customLane) : laneChoice;
  const existing = connections.find(
    (each) => each.workflow_id === activeWorkflowId && each.lane === resolvedLane,
  );

  type ConnectSaveArgs = {
    readonly workflowId: string;
    readonly lane: string;
    readonly payload: DatabaseSavePayload;
  };

  const save = useMutation({
    /** Send the snapshotted workflow and lane connection, releasing the password ref immediately. */
    mutationFn: ({ workflowId: targetWorkflowId, lane: targetLane, payload }: ConnectSaveArgs) => {
      const password = unsent.current;
      unsent.current = "";
      return saveWorkflowDatabase(targetWorkflowId, { ...payload, password }, targetLane);
    },
    /** Refresh both Settings -> Databases and the saved workflow's Loop settings query. */
    onSuccess: async (_data, variables) => {
      await Promise.all([
        client.invalidateQueries({ queryKey: refinementKeys.databases(userId) }),
        client.invalidateQueries({ queryKey: refinementKeys.database(userId, variables.workflowId) }),
      ]);
      onDone();
    },
  });

  /** Save the form, or show an inline error when a custom lane name is blank. */
  const send = ({ password, ...payload }: DatabaseWrite, refused: () => void) => {
    if (!activeWorkflowId) return;
    if (laneChoice === CUSTOM_LANE && !resolvedLane) {
      setLaneError("Enter a lane name, or choose Whole workflow.");
      return;
    }
    setLaneError(null);
    unsent.current = password;
    save.mutate({ workflowId: activeWorkflowId, lane: resolvedLane, payload }, { onError: refused });
  };

  if (ownedWorkflows.length === 0) {
    return (
      <section aria-label="Connect a database" className="surface-card space-y-2 p-4 text-[12px]">
        <p className="text-muted">
          You don&apos;t own any workflows yet. Create one under{" "}
          <Link className="text-accent underline" href="/tasks?section=workflows">Evaluations → Workflows</Link>{" "}
          first.
        </p>
        <Button size="sm" onClick={onDone}>Close</Button>
      </section>
    );
  }

  return (
    <section aria-label="Connect a database" className="surface-card space-y-3 p-4 text-[12px]">
      <h2 className="text-[12.5px] font-medium">Connect a database</h2>
      <div className="grid gap-2 sm:grid-cols-2">
        <label className="grid min-w-0 content-start gap-1">
          <span className="font-mono text-[10.5px] text-faint">Workflow</span>
          <select
            className="input w-full text-[12px]"
            value={activeWorkflowId}
            onChange={(event) => {
              setWorkflowId(event.target.value);
              setLaneChoice("");
              setCustomLane("");
              setLaneError(null);
              save.reset();
            }}
          >
            {ownedWorkflows.map((folder) => (
              <option key={folder.folder_id} value={folder.folder_id}>{folder.name}</option>
            ))}
          </select>
        </label>
        <label className="grid min-w-0 content-start gap-1">
          <span className="font-mono text-[10.5px] text-faint">Lane (optional)</span>
          <select
            className="input w-full text-[12px]"
            value={laneChoice}
            onChange={(event) => {
              setLaneChoice(event.target.value);
              if (event.target.value !== CUSTOM_LANE) setCustomLane("");
              setLaneError(null);
              save.reset();
            }}
          >
            <option value="">Whole workflow</option>
            {knownLanes.map((name) => (
              <option key={name} value={name}>{name}</option>
            ))}
            <option value={CUSTOM_LANE}>Other lane…</option>
          </select>
        </label>
      </div>
      {laneChoice === CUSTOM_LANE ? (
        <label className="grid min-w-0 content-start gap-1">
          <span className="font-mono text-[10.5px] text-faint">Lane name</span>
          <input
            className="input w-full max-w-xs text-[12px]"
            required
            autoComplete="off"
            placeholder="mac"
            value={customLane}
            onChange={(event) => {
              setCustomLane(event.target.value);
              setLaneError(null);
            }}
          />
        </label>
      ) : null}
      {laneError ? <SettingFailure text={laneError} /> : null}
      {lanesQuery.isError ? (
        <SettingFailure text="Could not load workflow lanes." onRetry={() => void lanesQuery.refetch()} />
      ) : null}
      <DatabaseForm
        key={`${activeWorkflowId}:${laneChoice}`}
        saved={laneChoice === CUSTOM_LANE ? undefined : existing}
        userId={userId}
        save={save}
        onSave={send}
        onCancel={onDone}
      />
    </section>
  );
}

/** Settings -> Databases: view, add, update, and remove owned workflow and lane databases. */
export function Databases() {
  const { identity } = useIdentity();
  const userId = identity.userId;
  const [connecting, setConnecting] = useState(false);

  const databases = useQuery({
    queryKey: refinementKeys.databases(userId),
    queryFn: ({ signal }) => fetchOwnedWorkflowDatabases(signal),
  });
  const folders = useQuery({
    queryKey: traceKeys.folders(userId),
    queryFn: ({ signal }) => fetchTraceFolders(signal),
  });
  useLiveSubjects([liveSubject.traceFolders(userId)], refinementKeys.databases(userId));
  useLiveSubjects([liveSubject.traceFolders(userId)], traceKeys.folders(userId));
  useMarkContent(queryView(databases, { keepsData: true }) === "content");

  const hasTailnet = Boolean(databases.data?.some((each) => each.tailnet_id !== null));
  const tailnets = useTailnetKeys(userId, hasTailnet);

  const ownedWorkflows = useMemo(
    () =>
      (folders.data ?? [])
        .filter((folder) => folder.owner_id === userId)
        .sort((left, right) => left.name.localeCompare(right.name)),
    [folders.data, userId],
  );

  const grouped = useMemo(() => {
    const map = new Map<string, { name: string; items: OwnedDatabase[] }>();
    for (const conn of databases.data ?? []) {
      const group = map.get(conn.workflow_id) ?? { name: conn.workflow_name, items: [] };
      group.items.push(conn);
      map.set(conn.workflow_id, group);
    }
    return [...map.entries()];
  }, [databases.data]);

  let connectPanel: ReactNode = null;
  if (connecting) {
    if (folders.isError) {
      connectPanel = (
        <SettingFailure text="Could not load your workflows." onRetry={() => void folders.refetch()} />
      );
    } else if (folders.isPending) {
      connectPanel = <p role="status" className="font-mono text-[11.5px] text-faint">Loading workflows…</p>;
    } else {
      connectPanel = (
        <ConnectDatabaseCard
          userId={userId}
          ownedWorkflows={ownedWorkflows}
          connections={databases.data ?? []}
          onDone={() => setConnecting(false)}
        />
      );
    }
  }

  let listBody: ReactNode = null;
  if (databases.isPending) {
    listBody = <p role="status" className="font-mono text-[11.5px] text-faint">Loading databases…</p>;
  } else if (grouped.length > 0) {
    listBody = (
      <div className="space-y-3">
        {grouped.map(([wfId, group]) => {
          const hasWorkflowDefault = group.items.some((each) => each.lane === "");
          return (
            <section key={wfId} aria-label={group.name} className="surface-card">
              <header className="flex items-center justify-between gap-2 rounded-t-[inherit] border-b border-border-soft bg-elev/65 px-4 py-2.5">
                <Link
                  href={`/tasks/workflows/${encodeURIComponent(wfId)}`}
                  className="min-w-0 break-words font-mono text-[12px] font-medium text-text hover:text-accent hover:underline"
                >
                  {group.name}
                </Link>
              </header>
              <ul>
                {group.items.map((conn) => (
                  <DatabaseRow
                    key={`${conn.workflow_id}:${conn.lane}`}
                    connection={conn}
                    hasWorkflowDefault={hasWorkflowDefault}
                    userId={userId}
                    keys={tailnets.data}
                  />
                ))}
              </ul>
            </section>
          );
        })}
      </div>
    );
  } else if (!databases.isError) {
    listBody = (
      <p className="rounded-[var(--radius)] border border-border-soft bg-panel/50 p-4 text-[12.5px] text-muted">
        No database connections saved yet.
      </p>
    );
  }

  return (
    <div className="mx-auto max-w-4xl space-y-4 p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <p className="max-w-2xl text-[13px] leading-relaxed text-muted">
          Saved Postgres connections that refinement jobs read for your workflows and lanes.
          Passwords are stored encrypted and never shown again. For private <code>.ts.net</code>{" "}
          servers, manage your{" "}
          <Link className="text-accent underline" href={settingsSectionHref("credentials")}>
            Tailscale keys
          </Link>{" "}
          under Settings → Credentials.
        </p>
        {!connecting ? (
          <Button variant="primary" size="sm" onClick={() => setConnecting(true)}>
            Connect a database
          </Button>
        ) : null}
      </div>

      {connectPanel}

      {databases.isError ? (
        <SettingFailure text="Could not load saved databases." onRetry={() => void databases.refetch()} />
      ) : null}
      {hasTailnet && tailnets.isError ? (
        <SettingFailure text="Could not load Tailscale keys." onRetry={() => void tailnets.refetch()} />
      ) : null}

      {listBody}
    </div>
  );
}
