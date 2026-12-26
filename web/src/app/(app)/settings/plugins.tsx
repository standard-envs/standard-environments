"use client";

import { queryView, useMarkContent } from "@/lib/page-reads";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useLayoutEffect, useMemo, useState, type ReactNode } from "react";

import { AgentSelector } from "@/components/agent-selector";
import { FourRowScroll, listedHeight, rowGapBefore } from "@/components/four-row-scroll";
import { PersonName } from "@/components/person-name";
import { RefinementSessions } from "@/components/refinement-sessions";
import { NO_MODEL_REFUSAL, useTargetPick } from "@/components/run-setup";
import { Button, buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { paletteForEntity } from "@/components/ui/entity-chip";
import type { RunTargetSelection } from "@/contracts";
import type { CredentialModelListing } from "@/data/client";
import { useAgentRoster, useRemovedCredential, useVault } from "@/data/hooks";
import { usePersonNames } from "@/data/person-names-hooks";
import { harborChecksPickKey, holdHarborSave, holdPluginSave, pluginCardsKey, PLUGINS_KEY, rereadPluginAnswers, useHarborChecksPick, usePluginCards, withSavedCard } from "@/data/plugin-cards-hooks";
import {
  fetchPluginRunArchive,
  fetchPluginRunFile,
  fetchPluginRunFiles,
  fetchPluginConversationArchive,
  fetchPluginConversationFile,
  pickFromRequest,
  pluginCursor,
  PLUGIN_HISTORY_PAGE_SIZE,
  routeRefusal,
  saveHarborChecksPick,
  saveHarborChecksSettings,
  saveOwnPluginPick,
  savePluginSettings,
  selectionOf,
  type HarborChecksPick,
  type PluginConversation,
  type PluginConversationFile,
  type PluginLaunch,
  type PluginPick,
  type PluginRole,
  type PluginRun,
  type PluginServiceCredential,
  type PluginSettings,
  type PluginSettingsWrite,
  type PluginSignIn,
} from "@/data/plugin-settings-client";
import { API_BASE_URL } from "@/lib/api-base";
import { usePluginConversationsPage } from "@/data/plugin-conversations-hooks";
import { usePluginRunsPage } from "@/data/plugin-runs-hooks";
import type { PluginHistoryAfter } from "@/lib/zero-reads";
import { configuredRunRequest } from "@/data/run-setup";
import { saveBlob } from "@/lib/download";
import { displayModelName } from "@/lib/self-hosted";
import { useIdentity } from "@/lib/identity";
import { nextWriteSequence } from "@/lib/pending-writes";
import { cn, formatViewerDate } from "@/lib/utils";

import { pluginSettingsHref, settingsSectionHref } from "./settings-sections";

import { PluginSourcesSection } from "./plugin-sources";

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

/** A run's status color in recent runs; a status not listed stays muted. */
const RUN_STATUS_TONE: Readonly<Record<string, string>> = {
  ready: "text-ok",
  failed: "text-err",
  cancelled: "text-faint",
};

/** The in-app plugins as tiles: an admin sees every one, anyone else those open to
 *  everyone. A tile opens its plugin's own page, kept in the URL as `plugin`. */
export function Plugins() {
  const { identity, capabilities } = useIdentity();
  const params = useSearchParams();
  const router = useRouter();
  const plugins = usePluginCards();
  // Every form needs the vault and the verdicts, so both start with the list rather than after it.
  useVault(identity.userId);
  useAgentRoster(identity.userId, true);
  const harborView = params.get("plugin") === HARBOR_CHECKS.plugin;
  // The Harbor checks view shows only its saved pick, which times it; the plugin list does not.
  // A failed reread keeps the tiles beside its alert, so they are on screen and the page marks.
  useMarkContent(!harborView && queryView(plugins, { keepsData: true }) === "content");
  // A name the viewer's list lacks, or one not loaded yet, shows the tiles by design
  // ("shows the tiles when the URL names a plugin the viewer cannot see").
  if (harborView) {
    return (
      <div className="mx-auto max-w-6xl space-y-4 p-4">
        <Link href={pluginSettingsHref()} className={buttonVariants({ size: "sm" })}>
          ← All plugins
        </Link>
        <header className="flex items-start gap-3">
          <PluginBadge plugin={HARBOR_CHECKS} large />
          <div className="min-w-0 space-y-1">
            <h2 className="text-[15px] font-medium">{HARBOR_CHECKS.title}</h2>
            <p className="max-w-3xl text-[12.5px] text-muted">{HARBOR_CHECKS.description}</p>
          </div>
        </header>
        {/* Keyed by person: a cached pick swaps in place, and the form's choice must not carry over. */}
        <HarborChecksPickForm key={identity.userId} />
      </div>
    );
  }
  const opened = plugins.data?.find((plugin) => plugin.plugin === params.get("plugin"));
  if (opened) {
    return (
      <div className="mx-auto max-w-6xl space-y-4 p-4">
        <button type="button" className="font-mono text-[11px] text-accent hover:underline" onClick={() => router.push(pluginSettingsHref())}>
          ← All plugins
        </button>
        {plugins.isError ? <p role="alert" className="text-err">Could not read the plugins.</p> : null}
        <header className="flex items-start gap-3">
          <PluginBadge plugin={opened} large />
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-baseline gap-2">
              <h2 className="text-[15px] font-medium">{opened.title}</h2>
              <span className="font-mono text-[11px] text-faint">
                {opened.plugin} {opened.version}
              </span>
              <PluginChips plugin={opened} admin={capabilities.isAdmin} />
            </div>
            <p className="max-w-3xl text-[12.5px] text-muted">{opened.description}</p>
          </div>
        </header>
        <PluginForm
          key={JSON.stringify([identity.userId, opened.plugin])}
          plugin={opened}
          cards={plugins.data}
          admin={capabilities.isAdmin}
          owner={capabilities.isOwner}
        />
      </div>
    );
  }
  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <h2 className="text-[15px] font-medium">Plugins</h2>
      {plugins.isError ? <p role="alert" className="text-err">Could not read the plugins.</p> : null}
      {plugins.data?.length === 0 ? (
        <p className="text-[13px] text-muted">No plugins are open to everyone right now.</p>
      ) : null}
      {plugins.data?.length ? (
        <ul className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
          {plugins.data.map((plugin) => (
            <li key={plugin.plugin} className="min-w-0">
              <button
                type="button"
                className="surface-card flex h-full w-full flex-col gap-3 p-4 text-left transition-colors hover:border-accent hover:bg-elev"
                onClick={() => router.push(pluginSettingsHref(plugin.plugin))}
              >
                <span className="flex min-w-0 items-start gap-3">
                  <PluginBadge plugin={plugin} />
                  <span className="min-w-0">
                    <span className="block truncate text-[13px] font-medium text-text">{plugin.title}</span>
                    <span className="block font-mono text-[11px] text-faint">{plugin.version}</span>
                  </span>
                </span>
                <span className="line-clamp-2 text-[12.5px] text-muted">{plugin.description}</span>
                <span className="mt-auto flex flex-wrap gap-1.5">
                  <PluginChips plugin={plugin} admin={capabilities.isAdmin} />
                </span>
              </button>
            </li>
          ))}
        </ul>
      ) : null}
      <HarborChecksTile />
    </div>
  );
}

/** Harbor checks' entry beside the plugins: not a shipped plugin, but switched and picked the same way. */
const HARBOR_CHECKS = {
  plugin: "harbor-checks",
  title: "Harbor checks",
  description:
    "The CLI, model and key Harbor checks' analyze and check steps run on, which also judge the task when its grader " +
    "calls an AI judge. On Everyone each person runs on their own sign-in or API key; on Admins only, the pick an admin saved pays.",
} as const;

/** The tile linking to Harbor checks' settings: its switch, and whether the pick it runs on is saved. */
function HarborChecksTile() {
  const { capabilities } = useIdentity();
  const saved = useHarborChecksPick();
  const launch = saved.data?.launch;
  const setUp = saved.data ? isSet(saved.data) : false;
  return (
    <ul className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
      <li className="min-w-0">
        <Link
          href={pluginSettingsHref(HARBOR_CHECKS.plugin)}
          className="surface-card flex h-full w-full flex-col gap-3 p-4 text-left transition-colors hover:border-accent hover:bg-elev"
        >
          <span className="flex min-w-0 items-start gap-3">
            <PluginBadge plugin={HARBOR_CHECKS} />
            <span className="block truncate text-[13px] font-medium text-text">{HARBOR_CHECKS.title}</span>
          </span>
          <span className="line-clamp-2 text-[12.5px] text-muted">{HARBOR_CHECKS.description}</span>
          <span className="mt-auto flex flex-wrap gap-1.5">
            {launch && (capabilities.isAdmin || launch !== "everyone") ? (
              <Chip tone={launch === "off" ? "neutral" : "accent"}>{LAUNCH_LABEL[launch]}</Chip>
            ) : null}
            {launch && (capabilities.isAdmin || launch === "everyone") ? (
              <Chip tone={setUp ? "ok" : "warn"}>{setUp ? "Set up" : "Needs setup"}</Chip>
            ) : null}
          </span>
        </Link>
      </li>
    </ul>
  );
}

/** Harbor checks' settings once read, keyed by the saved switch so the picker reopens on
 *  the pick that switch runs: the viewer's own on Everyone, the admins' shared one otherwise. */
function HarborChecksPickForm() {
  const { capabilities } = useIdentity();
  const saved = useHarborChecksPick();
  useMarkContent(queryView(saved, { keepsData: true }) === "content");
  return (
    <>
      {saved.isError ? <p role="alert" className="text-err">Could not read your Harbor checks settings.</p> : null}
      {saved.data ? <HarborChecksSettingsForm key={saved.data.launch} saved={saved.data} admin={capabilities.isAdmin} /> : null}
    </>
  );
}

/** An admin's switch for Harbor checks and the pick presses run on; anyone else reads
 *  why they cannot press when the switch is not Everyone. */
function HarborChecksSettingsForm({ saved, admin }: { saved: HarborChecksPick; admin: boolean }) {
  const queryClient = useQueryClient();
  const { identity } = useIdentity();
  const [launch, setLaunch] = useState<PluginLaunch>(saved.launch);
  // Review findings shown invalid: React flushes a click's or change's effects before
  // the next event, so Save sends the current report; an emptied selection blocks Save
  // in every plugin form through the shared PickSelector, and this form keeps that.
  const [report, setReport] = useState<RoleReport | null>(null);
  const save = useMutation({
    mutationFn: () => {
      const pick = report?.pick ?? UNSET;
      return admin ? saveHarborChecksSettings(launch, pick) : saveHarborChecksPick(pick);
    },
    onMutate: /** The request's start order, so a late answer cannot win. */ () => ({ sequence: nextWriteSequence() }),
    // The answer stays shown until the replica shows it; the cached copy is REST's.
    onSuccess: (next, _write, context) => {
      if (holdHarborSave(identity.userId, next, context?.sequence)) queryClient.setQueryData(harborChecksPickKey(identity.userId), next);
    },
  });
  if (!admin && saved.launch !== "everyone") {
    return (
      <p role="status" className="font-mono text-[11px] text-warn">
        {saved.launch === "off"
          ? "An admin has switched Harbor checks off."
          : "An admin has limited Harbor checks to admins, so the pick an admin saved runs every press."}
      </p>
    );
  }
  return (
    <form
      aria-label="Harbor checks settings"
      className="flex min-w-0 flex-col gap-4 text-[12px]"
      onSubmit={(event) => {
        event.preventDefault();
        save.mutate();
      }}
    >
      {admin ? (
        <Panel title="Access">
          <label className="grid max-w-[340px] gap-1 text-[12px] text-muted">
            Who can press Harbor checks
            <select className="input" value={launch} onChange={(event) => setLaunch(event.target.value as PluginLaunch)}>
              {(Object.keys(LAUNCH_LABEL) as PluginLaunch[]).map((value) => (
                <option key={value} value={value}>
                  {LAUNCH_LABEL[value]}
                </option>
              ))}
            </select>
          </label>
        </Panel>
      ) : null}
      <Panel title="How it runs">
        <PickSelector
          label={saved.launch === "everyone" ? "How your Harbor checks run" : "How admins' Harbor checks run"}
          saved={saved}
          clis={saved.clis}
          onReport={setReport}
        />
      </Panel>
      <div className="flex flex-wrap items-center gap-3">
        {/* Off saves even when the saved pick went bad, as a plugin's form does. */}
        <Button type="submit" variant="primary" disabled={save.isPending || (Boolean(report?.block) && launch !== "off")}>
          {save.isPending ? "Saving…" : "Save"}
        </Button>
        {!isSet(saved) ? (
          <span className="font-mono text-[11px] text-warn">Harbor checks wait until a CLI, model and key are picked.</span>
        ) : null}
        {save.isSuccess ? <span role="status" className="font-mono text-[11px] text-faint">Saved.</span> : null}
        {save.error ? <span role="alert" className="font-mono text-[11px] text-err">{save.error.message}</span> : null}
      </div>
    </form>
  );
}

/** A plugin's square badge: its title's first letter in the app's entity color for its name. */
function PluginBadge({ plugin, large = false }: { plugin: Pick<PluginSettings, "plugin" | "title">; large?: boolean }) {
  const palette = paletteForEntity("plugin", plugin.plugin);
  return (
    <span
      aria-hidden
      data-palette={palette}
      className={cn(
        "grid shrink-0 place-items-center rounded-md font-mono font-bold",
        large ? "h-10 w-10 text-[16px]" : "h-8 w-8 text-[13px]",
      )}
      style={{
        color: `var(--entity-${palette})`,
        background: `color-mix(in oklab, var(--entity-${palette}) 16%, transparent)`,
      }}
    >
      {plugin.title.charAt(0).toUpperCase()}
    </span>
  );
}

/** A plugin's chips: for an admin, who may launch it; for everyone, whether a CLI, model
 *  and credential are saved for its runs (not whether that CLI can run now). A plugin of
 *  own picks also runs with none saved. */
function PluginChips({ plugin, admin }: { plugin: PluginSettings; admin: boolean }) {
  const setUp = isSetUp(plugin);
  const launch = plugin.launch;
  return (
    <>
      {admin ? <Chip tone={launch === "off" ? "neutral" : "accent"}>{LAUNCH_LABEL[launch]}</Chip> : null}
      {plugin.ownPicks && !plugin.roles?.some(isSet) ? (
        <Chip tone="neutral">Uses your defaults</Chip>
      ) : (
        <Chip tone={setUp || plugin.ownPicks ? "ok" : "warn"}>{setUp || plugin.ownPicks ? "Set up" : "Needs setup"}</Chip>
      )}
    </>
  );
}

/** A titled block of a plugin's page. */
function Panel({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section aria-label={title} className="surface-card min-w-0 space-y-3 p-4">
      <h3 className="text-[11px] font-medium uppercase tracking-[0.06em] text-muted">{title}</h3>
      {children}
    </section>
  );
}

/** What one role's picker reports upward: the pick to save, or why it cannot be saved. */
interface RoleReport {
  readonly pick: PluginPick | null;
  /** Why the pick is currently unsavable, if anything. */
  readonly block: "loading" | "invalid" | null;
}

/** The key a plugin with one pick reports under. */
const SINGLE = "";

/** What a pick with no credential of the viewer's own needs before it can be saved. */
const NO_OWN_KEY = "Choose one of your own sign-ins or API keys.";

/** The run picker's missing-model words speak of a run; a card only saves. */
const NO_MODEL_TO_SAVE = "Pick a model to save this pick.";

/** One pick's run-form picker: the roster the plugin's CLIs (or a role's) draw on, the
 *  saved pick it reopens on, and the pick it reports as the viewer changes it. */
function PickSelector({
  label,
  saved,
  clis,
  onReport,
  onEdit,
  external = false,
  ownLevels = false,
  ownPicks = false,
}: {
  label: string;
  saved: PluginPick & Pick<PluginSettings, "gateway">;
  clis: readonly string[];
  onReport: (report: RoleReport) => void;
  onEdit?: () => void;
  external?: boolean;
  ownLevels?: boolean;
  ownPicks?: boolean;
}) {
  const { identity } = useIdentity();
  const vault = useVault(identity.userId);
  const [chosen, setChosen] = useState<readonly RunTargetSelection[] | null>(() => {
    const reopened = selectionOf(saved);
    return reopened ? [reopened] : null;
  });
  const [listings, setListings] = useState<ReadonlyMap<string, CredentialModelListing>>(new Map());
  const [harnessLoading, setHarnessLoading] = useState(false);
  const removed = useRemovedCredential(identity.userId, chosen?.[0]?.credentialId, vault.resources.credentials);
  // Every pick on this page is a plugin's (Harbor checks' too), so it reads the roster
  // a plugin run is judged by.
  const pick = useTargetPick(identity.userId, chosen, listings, vault.resources.credentials, true, !external, ownLevels);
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
  const routeRefused = pick.pickRefusal ?? (request ? routeRefusal(request) : null);
  const routed = request && first && !routeRefused ? pickFromRequest(request, first) : null;
  // A CLI with no credential is the platform key's route, which runs no plugin.
  const keyless = Boolean(routed?.agent && !routed.credentialId);
  const refusal = routeRefused === NO_MODEL_REFUSAL ? NO_MODEL_TO_SAVE : routeRefused ?? (keyless ? NO_OWN_KEY : null);
  const picked = keyless ? null : routed;
  const agents = pick.picker.agents.filter((agent) => clis.includes(agent.name));
  // Until a picked harness is read, `chosen` still holds the one before it, which Save would store.
  const block = harnessLoading ? "loading" : chosen !== null && !picked ? "invalid" : null;
  const reported = JSON.stringify([picked, block]);
  useEffect(() => {
    onReport({ pick: picked, block });
    // The report is the pick's content, so it repeats only when that changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reported]);
  /** The harness box's one card. Emptying it goes back to the default where picks are one's own. */
  const choose = (next: readonly RunTargetSelection[]) => {
    onEdit?.();
    if (next.length > 0) setChosen([next[0]]);
    else setChosen(ownPicks ? null : []);
  };

  return (
    <div className="min-w-0 rounded-md border border-border-soft bg-bg p-3">
      <fieldset className="grid min-w-0 gap-3">
        <legend className="text-[13px] font-medium text-text">{label}</legend>
        <span className="font-mono text-[11px] text-faint">Supported harnesses: {clis.join(", ")}.</span>
        <AgentSelector
          agents={agents}
          rows={pick.picker.rows}
          rowErrors={pick.picker.rowErrors}
          unreadable={pick.picker.unreadable}
          targets={chosen ?? []}
          onTargetsChange={choose}
          isLoading={pick.agents.isPending}
          devUserId={identity.userId}
          credentials={vault.resources.credentials}
          removedCredential={removed}
          endpoints={vault.resources.endpoints}
          maxTargets={1}
          dropdown
          ownRoutesOnly
          onDemandReads
          storedListings={pick.picker.storedListings}
          onCredentialListingsChange={setListings}
          onHarnessLoading={setHarnessLoading}
          onLoadAgentModels={pick.agents.loadAgentModels}
          heldAgentModels={pick.agents.heldAgentModels}
        />
        {/* A chosen pick the refusal drops from the resolved targets still names why (PR 2688 r1). */}
        {refusal && chosen?.length ? (
          <span role="alert" className="font-mono text-[11px] text-warn">{refusal}</span>
        ) : null}
        {ownPicks && chosen === null ? (
          <span className="text-[12px] text-muted">Uses your default</span>
        ) : null}
        {ownPicks && chosen !== null ? (
          <Button type="button" size="sm" className="justify-self-start" onClick={() => choose([])}>
            Use my default
          </Button>
        ) : null}
      </fieldset>
    </div>
  );
}

/** Whether a plugin's runs are picked: every declared role's, or its one pick. */
function isSetUp(plugin: PluginSettings): boolean {
  return plugin.roles?.length ? plugin.roles.every(isSet) : isSet(plugin);
}

/** Whether a saved pick names a CLI, a model and a credential. */
function isSet(pick: PluginPick): boolean {
  return Boolean(pick.agent && pick.model && pick.credentialId);
}

/** The heading over a picker: the viewer's own runs on Everyone and for own picks, otherwise the plugin's. */
function pickLegend(plugin: PluginSettings, launch: PluginLaunch, role: string | null): string {
  const own = launch === "everyone" || plugin.ownPicks;
  return role ? `How ${own ? "your" : "the"} ${role} role runs` : `How ${own ? "your" : "its"} runs are made`;
}

/** What the Access setting decides for this plugin. */
function accessLabel(plugin: PluginSettings): string {
  if (plugin.ownPicks) return "Who can use it";
  return plugin.external ? "Who its runner may ask as" : "Who can launch it";
}

/** One service credential choice from the current account's live vault. */
function PluginServiceCredentialField({
  slot,
  selected,
  disabled,
  choose,
}: {
  slot: PluginServiceCredential;
  selected: string | null | undefined;
  disabled: boolean;
  choose: (next: string | null) => void;
}) {
  const { identity } = useIdentity();
  const vault = useVault(identity.userId);
  const credentials = vault.resources.credentials?.filter(
    (row) => row.provider === slot.provider && slot.kinds.includes(row.kind) && row.usable && !row.revokedAt,
  ) ?? [];
  const present = credentials.some((row) => row.id === selected);
  const unavailable = selected !== undefined && !present;
  const known = selected === null || (!vault.isLoading && !vault.error);
  return (
    <div className="grid max-w-[340px] gap-1">
      <label className="grid gap-1 text-[12px] text-muted">
        {slot.title}
        <select
          className="input"
          value={unavailable ? "unavailable" : selected ?? ""}
          disabled={disabled}
          onChange={(event) => choose(event.target.value || null)}
        >
          <option value="">None</option>
          {unavailable ? <option value="unavailable" disabled>{known ? "Unavailable key" : "Saved key"}</option> : null}
          {credentials.map((row) => <option key={row.id} value={row.id}>{row.label}</option>)}
        </select>
      </label>
      {unavailable && known ? <p className="text-warn">Choose another key or select None to clear it.</p> : null}
      {!vault.isLoading && !vault.error && credentials.length === 0 ? (
        <Link className="text-accent hover:underline" href={settingsSectionHref("credentials")}>Add a key in Credentials</Link>
      ) : null}
    </div>
  );
}

/** Edit a plugin's own card and save the fields the viewer changed. */
function PluginForm({
  plugin,
  cards,
  admin,
  owner,
}: {
  plugin: PluginSettings;
  cards: readonly PluginSettings[] | undefined;
  admin: boolean;
  owner: boolean;
}) {
  const { identity } = useIdentity();
  const queryClient = useQueryClient();
  const [launch, setLaunch] = useState<PluginLaunch>(plugin.launch);
  // A changed saved switch remounts the pickers below, so the select follows it: another admin's arrives live.
  // Review finding (a pick-only save elsewhere leaves an open picker as it was), kept: saves stay last-write-wins.
  const [savedLaunch, setSavedLaunch] = useState(plugin.launch);
  if (savedLaunch !== plugin.launch) {
    setSavedLaunch(plugin.launch);
    setLaunch(plugin.launch);
  }
  const roles: readonly PluginRole[] = plugin.roles ?? [];
  const serviceSlots = plugin.serviceCredentials ?? [];
  const targeted = serviceSlots.length > 0;
  const [editedRoles, setEditedRoles] = useState<ReadonlySet<string>>(() => new Set());
  const [serviceEdits, setServiceEdits] = useState<Readonly<Record<string, string | null>>>({});
  const [reports, setReports] = useState<Readonly<Record<string, RoleReport>>>({});
  const report = useCallback(
    (key: string) => (next: RoleReport) => setReports((current) => ({ ...current, [key]: next })),
    [],
  );
  const keys = roles.length > 0 ? roles.map((role) => role.role) : [SINGLE];
  const blocked = keys.some((key) => {
    const block = reports[key]?.block;
    return block === "loading" || (block === "invalid" && (!targeted || editedRoles.has(key)));
  });
  const switchEdited = admin && launch !== plugin.launch;
  const hasEdits = switchEdited || editedRoles.size > 0 || Object.keys(serviceEdits).length > 0;
  const save = useMutation({
    mutationFn: () => {
      if (targeted) {
        const changes: PluginSettingsWrite = {
          serviceCredentialPicks: serviceEdits,
          ...(switchEdited ? { launch } : {}),
          ...(editedRoles.size
            ? { rolePicks: Object.fromEntries(roles.filter((role) => editedRoles.has(role.role))
                .map((role) => [role.role, reports[role.role]?.pick ?? UNSET])) }
            : {}),
        };
        return admin ? savePluginSettings(plugin.plugin, changes) : saveOwnPluginPick(plugin.plugin, changes);
      }
      const picks =
        roles.length > 0
          ? {
              ...UNSET,
              rolePicks: Object.fromEntries(roles.map((role) => [role.role, reports[role.role]?.pick ?? UNSET])),
            }
          : (reports[SINGLE]?.pick ?? UNSET);
      return admin ? savePluginSettings(plugin.plugin, { launch, ...picks }) : saveOwnPluginPick(plugin.plugin, picks);
    },
    onMutate: /** Capture the displayed draft and the request's start order. */ () => ({
      sequence: nextWriteSequence(), editedRoles, serviceEdits,
    }),
    onSuccess: /** Keep the answer shown during replica lag and discard the submitted draft. */ (saved, _write, context) => {
      setEditedRoles((current) => current === context?.editedRoles ? new Set() : current);
      setServiceEdits((current) => current === context?.serviceEdits ? {} : current);
      if (holdPluginSave(identity.userId, saved, context?.sequence)) {
        queryClient.setQueryData(pluginCardsKey(identity.userId, admin), withSavedCard(cards, saved));
      }
      void queryClient.invalidateQueries({ queryKey: PLUGINS_KEY });
      rereadPluginAnswers(queryClient, identity.userId, identity.role);
    },
  });
  const setUp = isSetUp(plugin);
  // Legacy cards let admins save Off over a bad pick.
  const canSave = !save.isPending && (targeted ? hasEdits && !blocked : !blocked || launch === "off");

  return (
    <>
      <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)]">
        <form
          aria-label={`${plugin.title} settings`}
          className="flex min-w-0 flex-col gap-4 text-[12px]"
          onSubmit={(event) => {
            event.preventDefault();
            if (canSave) save.mutate();
          }}
        >
          {admin ? (
            <Panel title="Access">
              <label className="grid max-w-[340px] gap-1 text-[12px] text-muted">
                {accessLabel(plugin)}
                <select className="input" value={launch} onChange={(event) => setLaunch(event.target.value as PluginLaunch)}>
                  {(plugin.launchLevels ?? (Object.keys(LAUNCH_LABEL) as PluginLaunch[])).map((value) => (
                    <option key={value} value={value}>
                      {LAUNCH_LABEL[value]}
                    </option>
                  ))}
                </select>
              </label>
              {plugin.external && !plugin.ownPicks ? (
                <p className="mt-2 max-w-[520px] text-[12px] text-muted">
                  This plugin runs outside the app. Its runner asks for the pick below with the SE key of the admin who saved it, and Off stops it.
                </p>
              ) : null}
            </Panel>
          ) : null}
          <Panel title="How it runs">
            {roles.length > 0 ? (
              roles.map((role) => (
                <PickSelector key={`${plugin.launch}:${role.role}`} label={pickLegend(plugin, launch, role.role)} saved={role} clis={role.clis} onReport={report(role.role)} external={plugin.external} ownLevels ownPicks={plugin.ownPicks}
                  onEdit={targeted ? () => setEditedRoles((current) => new Set(current).add(role.role)) : undefined}
                />
              ))
            ) : (
              <PickSelector key={plugin.launch} label={pickLegend(plugin, launch, null)} saved={plugin} clis={plugin.clis} onReport={report(SINGLE)} external={plugin.external} ownLevels />
            )}
          </Panel>
          {serviceSlots.length ? (
            <Panel title="Service credentials">
              {serviceSlots.map((slot) => (
                <PluginServiceCredentialField
                  key={slot.name}
                  slot={slot}
                  selected={Object.hasOwn(serviceEdits, slot.name)
                    ? serviceEdits[slot.name] ?? undefined
                    : plugin.serviceCredentialPicks?.[slot.name]}
                  disabled={save.isPending}
                  choose={(next) => setServiceEdits((current) => ({ ...current, [slot.name]: next }))}
                />
              ))}
            </Panel>
          ) : null}
          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" variant="primary" disabled={!canSave}>
              {save.isPending ? "Saving…" : "Save"}
            </Button>
            {!setUp && !plugin.ownPicks ? (
              <span className="font-mono text-[11px] text-warn">
                {plugin.external
                  ? "Its runner is refused until a CLI, model and credential are picked."
                  : "Launches wait until a CLI, model and credential are picked."}
              </span>
            ) : null}
            {save.isSuccess ? <span role="status" className="font-mono text-[11px] text-faint">Saved.</span> : null}
            {save.error ? <span role="alert" className="font-mono text-[11px] text-err">{save.error.message}</span> : null}
            {plugin.updatedAt ? (
              <span className="ml-auto font-mono text-[11px] text-faint">updated {formatViewerDate(plugin.updatedAt)}</span>
            ) : null}
          </div>
        </form>
        {/* An external plugin's runs happen outside the app, so it has none to list. */}
        {admin && !plugin.external ? <PluginRuns plugin={plugin.plugin} conversational={Boolean(plugin.conversational)} /> : null}
      </div>
      {admin && plugin.signIns?.length ? <PluginSignIns plugin={plugin.plugin} signIns={plugin.signIns} /> : null}
      {admin && plugin.sources ? <PluginSourcesSection plugin={plugin.plugin} spec={plugin.sources} /> : null}
      {owner && plugin.plugin === "workflow-refinement" ? <RefinementSessions userId={identity.userId} /> : null}
    </>
  );
}

/** A plugin's sign-ins, one button each: the provider's consent page, then back to a
 *  page saying it finished. Making one again replaces the stored token. */
function PluginSignIns({ plugin, signIns }: { plugin: string; signIns: readonly PluginSignIn[] }) {
  return (
    <div className="flex flex-wrap items-center gap-2 border-t border-border px-4 py-3">
      <span className="font-mono text-[11px] uppercase tracking-wide text-faint">Sign-ins</span>
      {signIns.map((signIn) => (
        <a
          key={signIn.name}
          className={buttonVariants({ variant: "default", size: "sm" })}
          href={`${API_BASE_URL}/plugin-events/${encodeURIComponent(plugin)}/sign-in/${encodeURIComponent(signIn.name)}`}
        >
          {signIn.title}
        </a>
      ))}
    </div>
  );
}

/** One file a row kept: what to show for it and, when it needs one, a note beside it. */
interface KeptFile {
  readonly key: string;
  readonly label: string;
  readonly note?: string;
}

/** One row of a plugin's recent work, a run or a conversation: its line, its files (listed
 *  on opening, or already in hand), and how one of them (or all, for null) is downloaded. */
interface KeptRow {
  readonly id: string;
  readonly createdAt: string;
  /** What the row is, or the account it belongs to, which the line names by `PersonName`.
   *  Review note: one union, not an optional owner field, so no row carries both or neither. */
  readonly what: string | { readonly userId: string };
  readonly detail: string;
  readonly status: string;
  readonly reportHref?: string;
  readonly empty: string;
  readonly files: readonly KeptFile[] | ((signal: AbortSignal) => Promise<readonly KeptFile[]>);
  readonly download: (key: string | null) => Promise<{ readonly filename: string; readonly blob: Blob }>;
}

/** A one-shot run as a row: its files are listed from its folder when it opens. */
function runRow(run: PluginRun): KeptRow {
  return {
    id: run.analysisId,
    createdAt: run.createdAt,
    what: run.targetKind.replace("_", " "),
    detail: displayModelName(run.model) ?? run.producer,
    status: run.status,
    reportHref: `/benchmarks/analyses/${run.analysisId}`,
    empty: "Nothing kept yet; files appear when the run ends.",
    files: async (signal) => (await fetchPluginRunFiles(run.analysisId, signal)).map((path) => ({ key: path, label: path })),
    download: (key) => (key === null ? fetchPluginRunArchive(run.analysisId) : fetchPluginRunFile(run.analysisId, key)),
  };
}

/** What a kept trace says about its ATIF: the ATIF itself, or why a native log has none. */
function atifNote(file: PluginConversationFile): string | undefined {
  if (file.format === "atif") return "ATIF";
  if (file.atifStatus === "failed") return "ATIF conversion failed";
  if (file.atifStatus === "unavailable") return "no ATIF for this file";
  return undefined;
}

/** A conversation as a row: its traces came with it, so opening it reads nothing more and caches none. */
function conversationRow(row: PluginConversation): KeptRow {
  return {
    id: row.sessionId,
    createdAt: row.createdAt,
    what: { userId: row.ownerId },
    detail: displayModelName(row.model) ?? row.agent,
    status: row.status,
    empty: "Nothing kept yet; traces appear after the first answer.",
    files: row.files.map((file) => ({ key: String(file.index), label: file.path, note: atifNote(file) })),
    download: (key) => {
      const file = row.files.find((item) => String(item.index) === key);
      return file ? fetchPluginConversationFile(row.sessionId, file) : fetchPluginConversationArchive(row.sessionId);
    },
  };
}

/** Stable id extractor for one-shot plugin runs. */
const runRowId = (row: PluginRun) => row.analysisId;
/** Stable id extractor for chat plugin conversations. */
const conversationRowId = (row: PluginConversation) => row.sessionId;

/** A plugin's recent work, each row opening to the files it kept, downloadable one by
 *  one or together: a one-shot plugin's runs, or a chat plugin's conversations. */
function PluginRuns({ plugin, conversational }: { plugin: string; conversational: boolean }) {
  const { identity } = useIdentity();
  const historyKey = `${identity.userId}:${plugin}`;
  return conversational
    ? <PluginConversationHistory key={historyKey} plugin={plugin} />
    : <PluginRunHistory key={historyKey} plugin={plugin} />;
}

/** The live Zero-backed reader (with REST fallback) for one-shot plugin runs. */
function PluginRunHistory({ plugin }: { plugin: string }) {
  return <PluginLiveHistory plugin={plugin} noun="runs" usePage={usePluginRunsPage} rowId={runRowId} toRow={runRow} />;
}

/** The live Zero-backed reader (with REST fallback) for chat plugin conversations. */
function PluginConversationHistory({ plugin }: { plugin: string }) {
  return <PluginLiveHistory plugin={plugin} noun="conversations" usePage={usePluginConversationsPage} rowId={conversationRowId} toRow={conversationRow} />;
}

/** The shared list state for runs and conversation pages. */
interface PluginHistoryState {
  readonly items: readonly KeptRow[];
  readonly isError: boolean;
  readonly isSuccess: boolean;
  readonly isFetching: boolean;
  readonly isFetchingNextPage: boolean;
  readonly hasNextPage: boolean;
  readonly fetchNextPage: () => unknown;
}

/** One page result from a live Zero-backed plugin history hook. */
interface PluginHistoryPageResult<Row> {
  readonly data: readonly Row[] | undefined;
  readonly authority: string;
  readonly zeroPending: boolean;
  readonly isError: boolean;
  readonly isSuccess: boolean;
  readonly isFetching: boolean;
  readonly refetch: () => unknown;
}

const EMPTY_HISTORY: PluginHistoryState = { items: [], isError: false, isSuccess: false, isFetching: true,
  isFetchingNextPage: false, hasNextPage: false, fetchNextPage: /** Nothing is ready to page yet. */ () => {} };

/** Displayed tail boundary kept within one read authority so live insertions do not drop rows. */
interface HistoryTail {
  readonly authority: string;
  readonly floor: PluginHistoryAfter;
  readonly items: readonly KeptRow[];
  readonly revoked?: boolean;
}

/** Check whether two kept-row owners refer to the same kind or user id. */
function sameKeptWhat(left: KeptRow["what"], right: KeptRow["what"]): boolean {
  if (left === right) return true;
  return typeof left === "object" && typeof right === "object" && left.userId === right.userId;
}

/** Check whether two kept-row file lists expose the same keys, labels, and notes (or both load lazily). */
function sameKeptFiles(left: KeptRow["files"], right: KeptRow["files"]): boolean {
  if (left === right) return true;
  if (typeof left === "function" && typeof right === "function") return true;
  if (!Array.isArray(left) || !Array.isArray(right) || left.length !== right.length) return false;
  return left.every(/** Compare file identity, label, and conversion note. */ (file, index) => {
    const other = right[index];
    return file.key === other.key && file.label === other.label && file.note === other.note;
  });
}

/** Check whether two rendered kept rows carry identical display and download metadata. */
function sameKeptRow(left: KeptRow, right: KeptRow): boolean {
  return left.id === right.id
    && left.createdAt === right.createdAt
    && left.status === right.status
    && left.detail === right.detail
    && left.reportHref === right.reportHref
    && left.empty === right.empty
    && sameKeptWhat(left.what, right.what)
    && sameKeptFiles(left.files, right.files);
}

/** Check whether two tail snapshots describe the same authority, floor, and rendered rows. */
function sameHistoryTail(left: HistoryTail | undefined, right: HistoryTail): boolean {
  return !!left && left.authority === right.authority && !left.revoked === !right.revoked
    && left.floor.createdAt === right.floor.createdAt && left.floor.id === right.floor.id
    && left.items.length === right.items.length
    && left.items.every(/** Same row identity and rendered/download metadata. */ (row, index) =>
      sameKeptRow(row, right.items[index]));
}

/** Keep the rendered list mounted while its live cursor subscriptions change. */
function PluginLiveHistory<Row extends { readonly createdAt: string }>({ plugin, noun, usePage, rowId, toRow }: {
  plugin: string; noun: string; usePage: (plugin: string, after?: PluginHistoryAfter) => PluginHistoryPageResult<Row>; rowId: (row: Row) => string; toRow: (row: Row) => KeptRow;
}) {
  const [history, setHistory] = useState(EMPTY_HISTORY);
  const [pages, setPages] = useState(1);
  const [tail, setTail] = useState<HistoryTail | undefined>(undefined);
  const loadMore = useCallback(/** Expand past any live overflow tail without reloading 0 new rows. */ (depth: number, pageFull: boolean) =>
    setPages(/** Advance the visible page window when overflow or scrolling needs more rows. */ (count) => Math.max(count + 1, pageFull ? depth + 1 : depth)), []);
  const report = useCallback(/** Publish history state and update the displayed tail boundary on settle. */ (nextHistory: PluginHistoryState, rootAuthority: string, chainAuthority?: string, nextTail?: HistoryTail) => {
    setHistory(nextHistory);
    setTail(/** Keep tail revocation across fetches and accept a settled tail matching the current authority. */ (current) => {
      if (current && rootAuthority !== current.authority) {
        if (nextTail?.authority === rootAuthority) return nextTail;
        return (nextHistory.isError || nextHistory.isFetching) && current.revoked ? { ...current, items: EMPTY_HISTORY.items, revoked: true } : undefined;
      }
      if (nextHistory.isError) return current ? { ...current, items: EMPTY_HISTORY.items, revoked: true } : undefined;
      if (nextHistory.isFetching) {
        if (!current) return undefined;
        return chainAuthority === current.authority ? current : { ...current, items: EMPTY_HISTORY.items, revoked: true };
      }
      if (!nextTail) return undefined;
      return sameHistoryTail(current, nextTail) ? current : nextTail;
    });
  }, []);
  return <>
    <LiveHistoryPages plugin={plugin} usePage={usePage} rowId={rowId} toRow={toRow} pages={pages} depth={1} tail={tail} loadMore={loadMore} report={report} />
    <PluginHistory plugin={plugin} noun={noun} {...history} />
  </>;
}

/** One live page linked to its preceding pages. */
interface HistoryPageNode {
  readonly previous?: HistoryPageNode;
  readonly items: readonly KeptRow[];
  readonly carried: readonly KeptRow[];
}

/** Compare two ASCII cursor tokens ordinally without locale collation rules. */
function compareOrdinal(left: string, right: string): number {
  return left < right ? -1 : left > right ? 1 : 0;
}

/** Compare an exclusive cursor without dropping its submillisecond timestamp precision. */
function beforeHistoryCursor(row: { createdAt: string; id: string }, after: PluginHistoryAfter): boolean {
  const milliseconds = Date.parse(row.createdAt) - Date.parse(after.createdAt);
  if (milliseconds) return milliseconds < 0;
  const left = (/\.(\d+)/.exec(row.createdAt)?.[1] ?? "").padEnd(6, "0").slice(3);
  const right = (/\.(\d+)/.exec(after.createdAt)?.[1] ?? "").padEnd(6, "0").slice(3);
  const fraction = compareOrdinal(left, right);
  return (fraction || compareOrdinal(row.id.toLowerCase(), after.id.toLowerCase())) < 0;
}

/** Compute visible page rows, overflow cursor boundary, and paging flags for `LiveHistoryPages`. */
function overflowWindow<Row extends { readonly createdAt: string }>(
  data: readonly Row[] | undefined,
  rowId: (row: Row) => string,
  toRow: (row: Row) => KeptRow,
  pages: number,
  zeroPending: boolean,
  after: PluginHistoryAfter | undefined,
  activeTail: HistoryTail | undefined,
  tailBoundary: PluginHistoryAfter | undefined,
  floorCreatedAt: string | undefined,
  floorId: string | undefined,
) {
  const retainingOverflow = pages <= 0 && zeroPending && data === undefined && !!after && !!activeTail;
  const retainedOverflowItems = retainingOverflow && after && activeTail
    ? activeTail.items.filter(/** Only rows behind the overflow cursor down to the floor. */ (row) =>
        beforeHistoryCursor(row, after) && !beforeHistoryCursor(row, activeTail.floor))
    : undefined;
  const base = data ?? [];
  let windowRows: readonly Row[] = [];
  if (pages > 0) {
    windowRows = base.slice(0, PLUGIN_HISTORY_PAGE_SIZE);
  } else if (floorCreatedAt !== undefined && floorId !== undefined) {
    windowRows = base.slice(0, PLUGIN_HISTORY_PAGE_SIZE).filter(/** Keep overflow rows down to the displayed floor. */ (row) =>
      !beforeHistoryCursor({ createdAt: row.createdAt, id: rowId(row) }, { createdAt: floorCreatedAt, id: floorId }));
  }
  const local = retainedOverflowItems ?? windowRows.map(toRow);
  const fullWindow = !retainedOverflowItems && windowRows.length === PLUGIN_HISTORY_PAGE_SIZE;
  const boundaryRow = data && data.length > PLUGIN_HISTORY_PAGE_SIZE && fullWindow ? data[PLUGIN_HISTORY_PAGE_SIZE - 1] : undefined;
  const next = boundaryRow ? { createdAt: boundaryRow.createdAt, id: rowId(boundaryRow) } : undefined;
  const extendTail = !!next && !!tailBoundary && beforeHistoryCursor(tailBoundary, next);
  const nested = !!next && (pages > 1 || extendTail);
  const hasMore = pages > 0 ? !!boundaryRow : !!data && data.length > windowRows.length;
  return { local, fullWindow, next, nested, hasMore };
}

/** Keep every loaded cursor subscribed so updates and withdrawals reach earlier pages. */
function LiveHistoryPages<Row extends { readonly createdAt: string }>({ plugin, usePage, rowId, toRow, after, previous, pages, depth, tail, previousAuthority, loadMore, report, previousError = false, previousFetching = false }: {
  plugin: string; usePage: (plugin: string, after?: PluginHistoryAfter) => PluginHistoryPageResult<Row>; rowId: (row: Row) => string; toRow: (row: Row) => KeptRow; after?: PluginHistoryAfter; previous?: HistoryPageNode; pages: number; depth: number; tail?: HistoryTail; previousAuthority?: string; loadMore: (depth: number, pageFull: boolean) => void; previousError?: boolean; previousFetching?: boolean; report: (history: PluginHistoryState, rootAuthority: string, chainAuthority?: string, nextTail?: HistoryTail) => void;
}) {
  const page = usePage(plugin, after);
  const cursor = after ? pluginCursor(after.createdAt, after.id) : undefined;
  const rootAuthority = previousAuthority ?? page.authority;
  const chainAuthority = previousAuthority === undefined || previousAuthority === page.authority ? page.authority : undefined;
  const [last, setLast] = useState({ authority: page.authority, cursor, data: page.data, previous: previous?.items });
  if ((page.data !== undefined || !page.zeroPending || last.authority !== page.authority)
    && (last.authority !== page.authority || last.cursor !== cursor || last.data !== page.data || last.previous !== previous?.items)) {
    setLast({ authority: page.authority, cursor, data: page.data, previous: previous?.items });
  }
  const anyError = previousError || page.isError;
  const anyFetching = previousFetching || page.isFetching;
  const activeTail = !anyError && tail && !tail.revoked && chainAuthority === tail.authority ? tail : undefined;
  const tailBoundary = !previousError && !page.isError && tail && chainAuthority === tail.authority ? tail.floor : undefined;
  const retaining = page.zeroPending && !!after && last.cursor !== cursor && last.authority === page.authority;
  const data = page.data ?? (retaining ? last.data : undefined);
  const carried = useMemo(/** Keep displayed predecessor rows that moved behind the replacement cursor. */ () =>
    retaining && after ? (last.previous ?? []).filter(/** Only rows now belonging to this older page. */ (row) => beforeHistoryCursor(row, after)) : EMPTY_HISTORY.items,
  [retaining, after, last.previous]);
  const floorCreatedAt = activeTail?.floor.createdAt;
  const floorId = activeTail?.floor.id;
  const { local, fullWindow, next, nested, hasMore } = useMemo(/** Resolve this page's visible rows and next boundary. */ () =>
    overflowWindow(data, rowId, toRow, pages, page.zeroPending, after, activeTail, tailBoundary, floorCreatedAt, floorId),
  [data, rowId, toRow, pages, page.zeroPending, after, activeTail, tailBoundary, floorCreatedAt, floorId]);
  const node = useMemo(/** Link page-local rows to earlier live pages. */ () => ({ previous, items: local, carried }), [previous, local, carried]);
  const items = useMemo(/** Flatten and deduplicate once at the loaded leaf. */ () => {
    if (nested) return EMPTY_HISTORY.items;
    const chain: HistoryPageNode[] = [];
    for (let current: HistoryPageNode | undefined = node; current; current = current.previous) chain.push(current);
    const seen = new Set<string>();
    const combined: KeptRow[] = [];
    for (const part of chain.reverse()) {
      for (const rows of [part.carried, part.items]) {
        for (const row of rows) {
          if (seen.has(row.id)) continue;
          seen.add(row.id);
          combined.push(row);
        }
      }
    }
    return combined;
  }, [nested, node]);
  const { isSuccess, isFetching, refetch } = page;
  useLayoutEffect(/** Publish before paint without moving the rendered list under a new cursor component. */ () => {
    if (nested) return;
    const lastDisplayed = items.length ? items[items.length - 1] : undefined;
    const nextTail = !anyError && !anyFetching && chainAuthority && lastDisplayed
      ? { authority: chainAuthority, floor: { createdAt: lastDisplayed.createdAt, id: lastDisplayed.id }, items } : undefined;
    report({ items, isError: anyError, isSuccess, isFetching: anyFetching, isFetchingNextPage: !!after && isFetching,
      hasNextPage: hasMore || (!!after && !page.data),
      fetchNextPage: /** Load another live page, or retry the failed page. */ () => hasMore ? loadMore(depth, fullWindow) : void refetch() },
    rootAuthority, chainAuthority, nextTail);
  }, [nested, items, anyError, anyFetching, isSuccess, isFetching, after, hasMore, fullWindow, depth, page.data, refetch, loadMore, rootAuthority, chainAuthority, report]);
  return nested && next ? <LiveHistoryPages plugin={plugin} usePage={usePage} rowId={rowId} toRow={toRow} after={next} previous={node} pages={pages - 1} depth={depth + 1} tail={tail} previousAuthority={chainAuthority ?? ""} loadMore={loadMore} previousError={anyError} previousFetching={anyFetching} report={report} /> : null;
}

/** The existing expandable rows and download actions for either history reader. */
function PluginHistory({ plugin, noun, items, ...rows }: PluginHistoryState & { plugin: string; noun: string }) {
  const owners = usePersonNames(items.flatMap(/** The row's owner id, or none for a row that names no owner. */ (row) => (typeof row.what === "string" ? [] : [row.what.userId])));
  return (
    <Panel title={`Recent ${noun}`}>
      {rows.isError ? <p role="alert" className="text-[12px] text-err">Could not read the {noun}.</p> : null}
      {rows.isSuccess && items.length === 0 ? <p className="text-[12px] text-muted">No {noun} yet.</p> : null}
      {items.length ? (
        <FourRowScroll label={`Recent plugin ${noun} for ${plugin}`} rowSelector="li[data-plugin-run-row]" rowHeight={collapsedPluginRunHeight}>
          <ul className="min-w-0 flex flex-col gap-1">
            {items.map((row) => (
              <RunFiles key={row.id} row={row} owners={owners} />
            ))}
          </ul>
        </FourRowScroll>
      ) : null}
      {rows.hasNextPage ? (
        <div className="mt-2">
          <Button size="sm" disabled={rows.isFetching} onClick={() => void rows.fetchNextPage()}>
            {rows.isFetchingNextPage ? "Loading…" : "Load more"}
          </Button>
        </div>
      ) : null}
    </Panel>
  );
}

/** One row's line; opening it lists the files it kept, each downloadable, and all of
 *  them as one `.zip`. */
function RunFiles({ row, owners }: { row: KeptRow; owners: ReturnType<typeof usePersonNames> }) {
  const [open, setOpen] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const listed = typeof row.files === "function" ? row.files : undefined;
  const read = useQuery({
    queryKey: [...PLUGINS_KEY, "run-files", row.id],
    queryFn: ({ signal }) => listed!(signal),
    enabled: open && listed !== undefined,
  });
  // Files that came with the row are shown as they are, so a newer list is never hidden by a cached copy.
  const kept = listed ? read.data : (row.files as readonly KeptFile[]);
  /** Save one kept file, or everything as a `.zip` when *key* is null. */
  const download = async (key: string | null) => {
    setFailed(null);
    try {
      const { filename, blob } = await row.download(key);
      saveBlob(filename, blob);
    } catch (error) {
      setFailed(error instanceof Error ? error.message : "Download failed.");
    }
  };
  return (
    <li data-plugin-run-row data-analysis-id={row.id} className="min-w-0 rounded border border-border px-2 py-1.5 text-[12px]">
      <button type="button" data-run-summary className="min-w-0 flex w-full flex-wrap items-baseline gap-2 text-left" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="font-mono text-[11px] text-faint">{formatViewerDate(row.createdAt)}</span>
        <span>{typeof row.what === "string" ? row.what : <PersonName person={owners.data?.get(row.what.userId)} settled={owners.isSuccess || Boolean(owners.data?.has(row.what.userId))} />}</span>
        <span className="min-w-0 break-all font-mono text-[11px] text-muted">{row.detail}</span>
        <span className={cn("ml-auto font-mono text-[11px]", RUN_STATUS_TONE[row.status] ?? "text-muted")}>{row.status}</span>
      </button>
      {open ? (
        <div className="mt-1.5 space-y-1">
          <div className="flex flex-wrap gap-3">
            {row.reportHref ? (
              <a className="font-mono text-[11px] text-accent hover:underline" href={row.reportHref}>
                open the report
              </a>
            ) : null}
            {kept?.length ? (
              <button type="button" className="font-mono text-[11px] text-accent hover:underline" onClick={() => void download(null)}>
                download all (.zip)
              </button>
            ) : null}
          </div>
          {listed && read.isPending ? <p className="font-mono text-[11px] text-faint">Reading files…</p> : null}
          {listed && read.isError ? <p role="alert" className="text-err">Could not list the files.</p> : null}
          {kept?.length === 0 ? <p className="font-mono text-[11px] text-faint">{row.empty}</p> : null}
          <ul className="space-y-0.5">
            {kept?.map((file) => (
              <li key={file.key} className="flex flex-wrap items-baseline gap-2">
                <button type="button" className="break-all text-left font-mono text-[11px] text-accent hover:underline" onClick={() => void download(file.key)}>
                  {file.label}
                </button>
                {file.note ? <span className="font-mono text-[11px] text-faint">{file.note}</span> : null}
              </li>
            ))}
          </ul>
          {failed ? <p role="alert" className="text-err">{failed}</p> : null}
        </div>
      ) : null}
    </li>
  );
}
