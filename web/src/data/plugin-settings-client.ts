/** Settings for the in-app plugins: who may launch each, and how its runs are made. */
import { z } from "zod";

import type { LaunchOptions, RunTargetSelection } from "@/contracts";
import {
  analysisStatusSchema,
  analysisTargetKindSchema,
  type AnalysisStatus,
  type AnalysisTargetKind,
} from "@/data/analyses-client";
import { ApiRequestError } from "@/data/client";
import type { RunLaunchRequest } from "@/data/run-setup";
import { API_BASE_URL } from "@/lib/api-base";

export { PLUGIN_HISTORY_PAGE_SIZE } from "../../../services/zero/src/plugin-history-page";

/** Everyone may launch, admins only, or nobody. */
export type PluginLaunch = "everyone" | "admins" | "off";

export interface PluginSettings extends PluginPick {
  readonly conversational?: boolean;
  /** The plugin runs outside the app: a workflow asks for this card's pick. */
  readonly external?: boolean;
  /** Each person picks for themselves at every launch level; no pick runs on their defaults. */
  readonly ownPicks?: boolean;
  /** The launch values this card offers; all three when the API names none. */
  readonly launchLevels?: readonly PluginLaunch[];
  readonly plugin: string;
  readonly title: string;
  readonly version: string;
  readonly description: string;
  readonly launch: PluginLaunch;
  /** The CLIs that can run a plugin; the picker offers only these. */
  readonly clis: readonly string[];
  readonly updatedAt: string | null;
  /** Set when the saved pick is a gateway route, so the picker reopens on it. */
  readonly gateway?: "litellm" | null;
  /** The plugin's declared roles, each picked on its own; none for a plugin with one pick. */
  readonly roles?: readonly PluginRole[];
  readonly serviceCredentials?: readonly PluginServiceCredential[];
  readonly serviceCredentialPicks?: Readonly<Record<string, string | null>>;
  /** The plugin's editable sources, when its manifest declares them. */
  readonly sources?: PluginSources | null;
  /** Sign-ins an admin makes or replaces from the card (`[[sign_ins]]`). */
  readonly signIns?: readonly PluginSignIn[];
}

/** A service slot and the owner's vault entries it can use. */
export interface PluginServiceCredential {
  readonly name: string;
  readonly title: string;
  readonly provider: string;
  readonly kinds: readonly string[];
}

/** One sign-in: its path name and the button's words. */
export interface PluginSignIn {
  readonly name: string;
  readonly title: string;
}

/** One field of a source as the Settings form shows it. */
export interface PluginSourceField {
  readonly name: string;
  readonly label: string;
  readonly kind: "text" | "list" | "flag";
  readonly required: boolean;
  readonly help: string;
}

/** A plugin's `[sources]` table: the section title, the field naming a source, the fields. */
export interface PluginSources {
  readonly title: string;
  readonly key: string;
  readonly fields: readonly PluginSourceField[];
}

/** One declared role of a plugin: its saved pick and the CLIs it may run on. */
export interface PluginRole extends PluginPick {
  readonly role: string;
  readonly clis: readonly string[];
  readonly gateway?: "litellm" | null;
}

/** The CLI, model id, credential and options a plugin's runs use. */
export interface PluginPick {
  readonly agent: string | null;
  readonly model: string | null;
  /** One of the saver's own sign-ins or API keys for the CLI's provider. */
  readonly credentialId: string | null;
  readonly agentOptions: LaunchOptions;
  /** The picker's own model id, so the page reopens on the pick. */
  readonly pickedModel: string | null;
}

/** A person's own pick for a plugin open to everyone. */
export type PluginPickWrite = (PluginPick | { readonly serviceCredentialPicks: Readonly<Record<string, string | null>> }) & {
  /** The pick of each named role. */
  readonly rolePicks?: Readonly<Record<string, PluginPick>>;
};

export type PluginSettingsWrite = PluginPickWrite & Partial<Pick<PluginSettings, "launch">>;

/** Why a plugin cannot run on *request*'s route; null when it can. Only a pick with no
 * credential of the viewer's own (a platform-funded route) is refused. */
export function routeRefusal(request: RunLaunchRequest): string | null {
  if (!request.credentialId) {
    return "Plugins run on your own sign-in or API key; routes on the owner's keys are not offered.";
  }
  return null;
}

/** The saved pick for the request the run form would send for *target*. */
export function pickFromRequest(request: RunLaunchRequest, target: RunTargetSelection): PluginPick {
  return {
    agent: target.harness,
    model: request.model ?? target.providerModelId ?? null,
    credentialId: request.credentialId ?? null,
    agentOptions: request.agentOptions ?? {},
    pickedModel: target.providerModelId ?? null,
  };
}

/** The picker selection a saved pick reopens on; none when nothing was picked. */
export function selectionOf(
  saved: PluginPick & Pick<PluginSettings, "gateway">,
): RunTargetSelection | null {
  if (!saved.agent || !saved.pickedModel) return null;
  return {
    harness: saved.agent,
    providerModelId: saved.pickedModel,
    ...(saved.gateway ? { gateway: saved.gateway } : {}),
    ...(saved.credentialId ? { credentialId: saved.credentialId } : {}),
    ...(Object.keys(saved.agentOptions).length > 0 ? { options: saved.agentOptions } : {}),
  };
}

const pickWire = {
  agent: z.string().nullable(),
  model: z.string().nullable(),
  credential_id: z.string().uuid().nullable(),
  agent_options: z.record(z.string(), z.union([z.string(), z.number(), z.boolean()])),
  picked_model: z.string().nullable(),
};

const roleWireSchema = z.object({
  role: z.string(),
  clis: z.array(z.string()),
  gateway: z.literal("litellm").nullish(),
  ...pickWire,
});

export const pluginServiceCredentialSchema = z.object({
  name: z.string(),
  title: z.string(),
  provider: z.string(),
  kinds: z.array(z.string()),
});

const launchWire = z.enum(["everyone", "admins", "off"]);

const pluginWireSchema = z.object({
  conversational: z.boolean().default(false),
  external: z.boolean().default(false),
  own_picks: z.boolean().default(false),
  launch_levels: z.array(launchWire).default(["everyone", "admins", "off"]),
  plugin: z.string(),
  title: z.string(),
  version: z.string(),
  description: z.string(),
  targets: z.array(z.string()),
  launch: launchWire,
  ...pickWire,
  clis: z.array(z.string()),
  updated_at: z.string().nullable(),
  gateway: z.literal("litellm").nullish(),
  roles: z.array(roleWireSchema).default([]),
  service_credentials: z.array(pluginServiceCredentialSchema).optional(),
  service_credential_picks: z.record(z.string(), z.string().uuid().nullable()).optional(),
  sign_ins: z.array(z.object({ name: z.string(), title: z.string() })).default([]),
  sources: z
    .object({
      title: z.string(),
      key: z.string(),
      fields: z.array(
        z.object({
          name: z.string(),
          label: z.string(),
          kind: z.enum(["text", "list", "flag"]),
          required: z.boolean(),
          help: z.string(),
        }),
      ),
    })
    .nullish(),
});

/** One plugin's wire form, mapped to the client's names. */
function fromWire(wire: z.infer<typeof pluginWireSchema>): PluginSettings {
  return {
    plugin: wire.plugin,
    conversational: wire.conversational,
    external: wire.external,
    ownPicks: wire.own_picks,
    launchLevels: wire.launch_levels,
    title: wire.title,
    version: wire.version,
    description: wire.description,
    launch: wire.launch,
    agent: wire.agent,
    model: wire.model,
    credentialId: wire.credential_id,
    agentOptions: wire.agent_options,
    pickedModel: wire.picked_model,
    clis: wire.clis,
    updatedAt: wire.updated_at,
    gateway: wire.gateway,
    roles: wire.roles.map((role) => ({
      role: role.role,
      clis: role.clis,
      agent: role.agent,
      model: role.model,
      credentialId: role.credential_id,
      agentOptions: role.agent_options,
      pickedModel: role.picked_model,
      gateway: role.gateway,
    })),
    ...(wire.service_credentials?.length
      ? { serviceCredentials: wire.service_credentials, serviceCredentialPicks: wire.service_credential_picks ?? {} }
      : {}),
    sources: wire.sources ?? null,
    signIns: wire.sign_ins,
  };
}

/** Plugin cards built outside REST, in its wire shape; none when one will not parse. */
export function pluginsFromWire(value: unknown): PluginSettings[] | undefined {
  const read = z.array(pluginWireSchema).safeParse(value);
  return read.success ? read.data.map(fromWire) : undefined;
}

/** One pick as the API takes it; nothing picked is null, not an empty string. */
function pickWrite(pick: PluginPick) {
  return {
    agent: pick.agent || null,
    model: pick.model || null,
    credential_id: pick.credentialId || null,
    agent_options: pick.agentOptions,
    picked_model: pick.pickedModel,
  };
}

/** The response's JSON, or an error carrying the API's message. */
async function parsed(response: Response): Promise<unknown> {
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = (payload as { detail?: unknown } | null)?.detail;
    throw new ApiRequestError(typeof detail === "string" ? detail : `Plugin settings request failed (${response.status}).`, response.status);
  }
  return payload;
}

/** Every shipped plugin with its settings; admins only. */
export async function fetchPluginSettings(signal?: AbortSignal): Promise<PluginSettings[]> {
  const response = await fetch(`${API_BASE_URL}/settings/plugins`, { cache: "no-store", signal });
  return z.array(pluginWireSchema).parse(await parsed(response)).map(fromWire);
}

/** The plugins open to everyone, each with the caller's own pick. */
export async function fetchOwnPluginPicks(signal?: AbortSignal): Promise<PluginSettings[]> {
  const response = await fetch(`${API_BASE_URL}/settings/plugins/mine`, { cache: "no-store", signal });
  return z.array(pluginWireSchema).parse(await parsed(response)).map(fromWire);
}

/** A write's pick, and each declared role's when it names them, as the API takes it. */
function picksWrite(write: PluginPickWrite) {
  return {
    ...("serviceCredentialPicks" in write
      ? { service_credential_picks: write.serviceCredentialPicks }
      : pickWrite(write)),
    ...(write.rolePicks
      ? { roles: Object.fromEntries(Object.entries(write.rolePicks).map(([role, pick]) => [role, pickWrite(pick)])) }
      : {}),
  };
}

/** Save one plugin's settings: who may launch it and its saved pick. */
export async function savePluginSettings(plugin: string, write: PluginSettingsWrite): Promise<PluginSettings> {
  const response = await fetch(`${API_BASE_URL}/settings/plugins/${encodeURIComponent(plugin)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ launch: write.launch, ...picksWrite(write) }),
  });
  return fromWire(pluginWireSchema.parse(await parsed(response)));
}

/** Save the caller's own pick for a plugin open to everyone. */
export async function saveOwnPluginPick(plugin: string, write: PluginPickWrite): Promise<PluginSettings> {
  const response = await fetch(`${API_BASE_URL}/settings/plugins/mine/${encodeURIComponent(plugin)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(picksWrite(write)),
  });
  return fromWire(pluginWireSchema.parse(await parsed(response)));
}

/** The caller's own Harbor checks pick and the CLIs Harbor's checker can drive; with no
 *  pick, a press is refused (nothing runs on a platform default). */
export type HarborChecksPick = PluginPick & Pick<PluginSettings, "clis" | "gateway" | "launch">;

const harborChecksPickWire = z.object({
  ...pickWire,
  clis: z.array(z.string()),
  gateway: z.literal("litellm").nullish(),
  launch: z.enum(["everyone", "admins", "off"]).default("everyone"),
});

/** A Harbor checks pick from its wire shape. */
function harborChecksPickFromWire(wire: z.infer<typeof harborChecksPickWire>): HarborChecksPick {
  return {
    agent: wire.agent,
    model: wire.model,
    credentialId: wire.credential_id,
    agentOptions: wire.agent_options,
    pickedModel: wire.picked_model,
    clis: wire.clis,
    gateway: wire.gateway,
    launch: wire.launch,
  };
}

/** A Harbor checks pick built outside REST, in its wire shape; none when it will not parse. */
export function harborPickFromReplica(value: unknown): HarborChecksPick | undefined {
  const read = harborChecksPickWire.safeParse(value);
  return read.success ? harborChecksPickFromWire(read.data) : undefined;
}

/** Who may press Harbor checks, and the pick the caller's settings show: an admin's is the shared one when the switch is not Everyone. */
export async function fetchHarborChecksPick(signal?: AbortSignal): Promise<HarborChecksPick> {
  const response = await fetch(`${API_BASE_URL}/settings/harbor-checks`, { cache: "no-store", signal });
  return harborChecksPickFromWire(harborChecksPickWire.parse(await parsed(response)));
}

/** Save the caller's own Harbor checks pick. */
export async function saveHarborChecksPick(pick: PluginPick): Promise<HarborChecksPick> {
  const response = await fetch(`${API_BASE_URL}/settings/harbor-checks`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(pickWrite(pick)),
  });
  return harborChecksPickFromWire(harborChecksPickWire.parse(await parsed(response)));
}

/** An admin's Harbor checks switch, with the pick admins' presses run on when it is not Everyone. */
export async function saveHarborChecksSettings(launch: PluginLaunch, pick: PluginPick): Promise<HarborChecksPick> {
  const response = await fetch(`${API_BASE_URL}/settings/harbor-checks/admin`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ launch, ...pickWrite(pick) }),
  });
  return harborChecksPickFromWire(harborChecksPickWire.parse(await parsed(response)));
}

/** One launched run of a plugin, as the admin's list of recent runs shows it. */
export interface PluginRun {
  readonly analysisId: string;
  readonly targetKind: AnalysisTargetKind;
  readonly status: AnalysisStatus;
  readonly producer: string;
  readonly model: string | null;
  readonly error: string | null;
  readonly createdAt: string;
}

export const pluginRunWireSchema = z.object({
  analysis_id: z.string(),
  target_kind: analysisTargetKindSchema,
  status: analysisStatusSchema,
  producer: z.string(),
  model: z.string().nullable(),
  error: z.string().nullable(),
  created_at: z.string(),
});

/** A validated plugin run summary row in the page's field names. */
export function pluginRunFromWire(run: z.infer<typeof pluginRunWireSchema>): PluginRun {
  return {
    analysisId: run.analysis_id,
    targetKind: run.target_kind,
    status: run.status,
    producer: run.producer,
    model: run.model,
    error: run.error,
    createdAt: run.created_at,
  };
}

/** Keyset cursor from the last item of a previous plugin runs or conversations page. */
export function pluginCursor(createdAt: string, id: string): string {
  return `${createdAt}|${id}`;
}

/** Query parameters for a cursor-paged plugin runs or conversations read. */
export interface PluginListPageOptions {
  readonly limit?: number;
  readonly cursor?: string;
}

/** Format optional pagination parameters for plugin runs and conversations endpoints. */
function pageQuery(options?: PluginListPageOptions): string {
  if (!options) return "";
  const query = new URLSearchParams();
  if (options.limit !== undefined) query.set("limit", String(options.limit));
  if (options.cursor) query.set("cursor", options.cursor);
  const encoded = query.toString();
  return encoded ? `?${encoded}` : "";
}

/** A plugin's recent runs, newest first; admins only. */
export async function fetchPluginRuns(
  plugin: string,
  options?: PluginListPageOptions,
  signal?: AbortSignal,
): Promise<PluginRun[]> {
  const response = await fetch(
    `${API_BASE_URL}/settings/plugins/${encodeURIComponent(plugin)}/runs${pageQuery(options)}`,
    { cache: "no-store", signal },
  );
  return z.array(pluginRunWireSchema).parse(await parsed(response)).map(pluginRunFromWire);
}

/** The API path of the folder a run's kept files sit in. */
function runFilesPath(analysisId: string): string {
  return `${API_BASE_URL}/settings/plugins/runs/${encodeURIComponent(analysisId)}/files`;
}

/** The files a run kept, its result and every trace, as paths in its folder; admins only. */
export async function fetchPluginRunFiles(analysisId: string, signal?: AbortSignal): Promise<string[]> {
  const response = await fetch(runFilesPath(analysisId), { cache: "no-store", signal });
  return z.array(z.string()).parse(await parsed(response));
}

/** One kept file's bytes and the name to save it under. */
// Fetched, not linked (Gitar, PR 883, edge case): a plain link cannot carry the switcher's
// identity header (lib/download.ts), trial trace downloads do the same, and Chrome keeps
// a large Blob on disk rather than in the tab's memory.
export async function fetchPluginRunFile(
  analysisId: string,
  path: string,
): Promise<{ readonly filename: string; readonly blob: Blob }> {
  const encoded = path.split("/").map(encodeURIComponent).join("/");
  const response = await fetch(`${runFilesPath(analysisId)}/${encoded}`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Download failed (${response.status}).`);
  return { filename: `${analysisId}-${path.split("/").pop() ?? "file"}`, blob: await response.blob() };
}

/** Every file the run kept, as one `.zip` named for the run; fetched like one file. */
export async function fetchPluginRunArchive(
  analysisId: string,
): Promise<{ readonly filename: string; readonly blob: Blob }> {
  const response = await fetch(`${API_BASE_URL}/settings/plugins/runs/${encodeURIComponent(analysisId)}/archive`, {
    cache: "no-store",
  });
  if (!response.ok) throw new Error(`Download failed (${response.status}).`);
  return { filename: `plugin-run-${analysisId}.zip`, blob: await response.blob() };
}

/** One trace a conversation kept: its masked native log, or the ATIF made from it. */
export interface PluginConversationFile {
  readonly index: number;
  readonly path: string;
  readonly format: string;
  /** On a native log: whether its ATIF was converted, failed, or is unavailable. */
  readonly atifStatus: string | null;
  readonly sizeBytes: number;
}

/** One conversation of a chat plugin, as the admin's list of recent ones shows it. */
export interface PluginConversation {
  readonly sessionId: string;
  readonly ownerId: string;
  readonly status: string;
  readonly agent: string;
  readonly model: string;
  readonly error: string | null;
  readonly createdAt: string;
  readonly files: readonly PluginConversationFile[];
}

export const pluginConversationWireSchema = z.object({
  session_id: z.string(),
  owner_id: z.string(),
  status: z.string(),
  agent: z.string(),
  model: z.string(),
  error: z.string().nullable(),
  created_at: z.string(),
  files: z.array(z.object({
    index: z.number(),
    path: z.string(),
    format: z.string(),
    atif_status: z.string().nullable(),
    size_bytes: z.number(),
  })),
});

/** A validated conversation index row in the page's field names. */
export function pluginConversationFromWire(row: z.infer<typeof pluginConversationWireSchema>): PluginConversation {
  return {
    sessionId: row.session_id, ownerId: row.owner_id, status: row.status, agent: row.agent, model: row.model,
    error: row.error, createdAt: row.created_at,
    files: row.files.map(/** Keep the trace index in the download action's fields. */ (file) => ({
      index: file.index, path: file.path, format: file.format, atifStatus: file.atif_status, sizeBytes: file.size_bytes,
    })),
  };
}

/** The API path of one conversation's kept traces. */
function conversationPath(sessionId: string): string {
  return `${API_BASE_URL}/settings/plugins/conversations/${encodeURIComponent(sessionId)}`;
}

/** A chat plugin's recent conversations, every user's, newest first; admins only. */
export async function fetchPluginConversations(
  plugin: string,
  options?: PluginListPageOptions,
  signal?: AbortSignal,
): Promise<PluginConversation[]> {
  const response = await fetch(
    `${API_BASE_URL}/settings/plugins/${encodeURIComponent(plugin)}/conversations${pageQuery(options)}`,
    { cache: "no-store", signal },
  );
  return z
    .array(pluginConversationWireSchema)
    .parse(await parsed(response))
    .map(pluginConversationFromWire);
}

/** One kept trace's bytes and the name to save it under; fetched like a run's file. */
export async function fetchPluginConversationFile(
  sessionId: string,
  file: PluginConversationFile,
): Promise<{ readonly filename: string; readonly blob: Blob }> {
  const response = await fetch(`${conversationPath(sessionId)}/files/${file.index}`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Download failed (${response.status}).`);
  return { filename: `${sessionId}-${file.path.split("/").pop() ?? "trace"}`, blob: await response.blob() };
}

/** Every trace the conversation kept, as one `.zip` named for it. */
export async function fetchPluginConversationArchive(
  sessionId: string,
): Promise<{ readonly filename: string; readonly blob: Blob }> {
  const response = await fetch(`${conversationPath(sessionId)}/archive`, { cache: "no-store" });
  if (!response.ok) throw new Error(`Download failed (${response.status}).`);
  return { filename: `conversation-${sessionId}.zip`, blob: await response.blob() };
}
