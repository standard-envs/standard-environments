import type { AgentRosterEntry, RunTargetSelection } from "@/contracts";
import type { HarnessVersionRefusal, StoredPickCard } from "@/data/client";

/** Versions one comparison holds; POST /run-groups/comparisons refuses more. */
export const MAX_COMPARED_VERSIONS = 4;

/** How long a card waits before it says the main VM has not listed it yet. */
export const LISTING_DEADLINE_MS = 120_000;

/** What a card reads its full row by: its harness, its release and the credential
 *  whose list it shows. */
export type CardPick = Pick<
  RunTargetSelection,
  "harness" | "harnessVersion" | "credentialId" | "gateway" | "credentialSource"
>;

/** A card's row key; a picked release reads and holds its own model list. */
export function cardRowKey(pick: CardPick): string {
  return pick.harnessVersion ? `${pick.harness}@${pick.harnessVersion}` : pick.harness;
}

/** The credential whose model list a card's read names: its native sign-in or its own
 *  API key, never a key that only funds the gateway (#1784). */
export function listedCredential(pick: CardPick): string | undefined {
  return !pick.gateway || pick.credentialSource === "byo_api_key"
    ? pick.credentialId
    : undefined;
}

/** The credentials whose model lists the row under `key` reads, one per card,
 *  sorted and comma-joined so it can key the read (#1784). */
export function rowCredentials(picks: readonly CardPick[], key: string): string {
  const ids = new Set(
    picks.flatMap((pick) => {
      const credentialId = cardRowKey(pick) === key ? listedCredential(pick) : undefined;
      return credentialId ? [credentialId] : [];
    }),
  );
  return [...ids].sort().join(",");
}

/** Whether a stored card holds the model list of each key in `credentials` (`rowCredentials`).
 *  A key it offers nowhere is another account's, and a GET would add nothing for it. */
export function cardCovers({ row, credentialIds }: StoredPickCard, credentials: string): boolean {
  const offered = new Set<string | undefined>(
    [...(row.credentialChoices ?? []), ...(row.modelRoutes ?? [])].map((own) => own.credentialId),
  );
  return credentials.split(",").every((id) => credentialIds.includes(id) || !offered.has(id));
}

/** The key a full row is held under: the release it was read at. */
export function rowKeyOf(row: AgentRosterEntry): string {
  return cardRowKey({ harness: row.name, harnessVersion: row.listedVersion });
}

/** The row a card shows and is judged against: the one read at its own release,
 *  so a sibling card's list never stands in while it loads. */
export function cardRow(
  roster: readonly AgentRosterEntry[],
  pick: CardPick,
): AgentRosterEntry | undefined {
  return roster.find(
    (entry) => entry.name === pick.harness && entry.listedVersion === pick.harnessVersion,
  );
}

/** Any full row of `name`, for what every release shares (versions, credentials). */
export function rowNamed(
  rows: ReadonlyMap<string, AgentRosterEntry>,
  name: string,
): AgentRosterEntry | undefined {
  return rows.get(name) ?? [...rows.values()].find((row) => row.name === name);
}

/** The row with no wait; the next listing read then starts a fresh one. */
export function withoutListingWait(row: AgentRosterEntry): AgentRosterEntry {
  if (!row.listingWait) return row;
  const next: { -readonly [K in keyof AgentRosterEntry]: AgentRosterEntry[K] } = { ...row };
  delete next.listingWait;
  return next;
}

/** A row whose own stored list the main VM is still producing: nothing to pick yet. */
export function catalogIsListing(row: AgentRosterEntry): boolean {
  return Boolean(row.modelCatalog.userListed) && row.modelCatalog.reason === "listing";
}

/** What a card or pick says once its wait on the main VM runs out. */
export function listingStalledMessage(harness: string): string {
  return `The main VM has not listed this credential's ${harness} models yet.`;
}

/** True when the row's own catalog or any credential choice's is still being listed. */
export function rowIsListing(row: AgentRosterEntry): boolean {
  return (
    row.modelCatalog.reason === "listing" ||
    (row.credentialChoices ?? []).some((choice) => choice.modelCatalog.reason === "listing")
  );
}

/** Stamps a fresh read with how long its card has waited on the main VM, from
 *  the first read that saw `listing`; a row that is not listing carries none. */
export function withListingWait(
  row: AgentRosterEntry,
  previous: AgentRosterEntry | undefined,
  now: number,
): AgentRosterEntry {
  const bare = withoutListingWait(row);
  if (!rowIsListing(row)) return bare;
  const since = previous?.listingWait?.since ?? now;
  return { ...bare, listingWait: { since, stalled: now - since >= LISTING_DEADLINE_MS } };
}

/** The wait marked stalled once its deadline has passed, for a read that failed. */
export function stalledIfOverdue(
  row: AgentRosterEntry | undefined,
  now: number,
): AgentRosterEntry | undefined {
  const wait = row?.listingWait;
  if (!row || !wait || wait.stalled || now - wait.since < LISTING_DEADLINE_MS) return undefined;
  return { ...row, listingWait: { since: wait.since, stalled: true } };
}

/** Group i takes each harness's i-th card: one run group never holds two
 *  versions of one harness, so an A/B launches as linked sibling groups. */
export function siblingRunGroups(
  targets: readonly RunTargetSelection[],
): RunTargetSelection[][] {
  const groups: RunTargetSelection[][] = [];
  const seen = new Map<string, number>();
  for (const target of targets) {
    const occurrence = seen.get(target.harness) ?? 0;
    seen.set(target.harness, occurrence + 1);
    (groups[occurrence] ??= []).push(target);
  }
  return groups;
}

/** A card's pick while the roster can version its harness; the API checks
 *  the catalog, including recorded picks outside the live suggestions. */
function livePick(
  roster: readonly AgentRosterEntry[],
  target: RunTargetSelection,
): string | undefined {
  const entry = roster.find((candidate) => candidate.name === target.harness);
  const pick = target.harnessVersion;
  return pick && entry?.harnessVersions ? pick : undefined;
}

/** The release a card shows and runs: its pick, else the newest the picker loaded. */
export function resolvedHarnessVersion(
  roster: readonly AgentRosterEntry[],
  target: RunTargetSelection,
): string | undefined {
  const pick = livePick(roster, target);
  if (pick) return pick;
  const entry = roster.find((candidate) => candidate.name === target.harness);
  return entry?.harnessVersions?.newestVersion ?? entry?.harnessVersions?.versions[0];
}

/** Locate the target named by a launch's catalog refusal. */
export function harnessVersionRefusalIndex(
  { harness, version, comparisonRun }: HarnessVersionRefusal,
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
  runsPerGroup = 1,
): number {
  const attemptedGroup = comparisonRun !== undefined
    ? siblingRunGroups(targets)[Math.floor((comparisonRun - 1) / runsPerGroup)]
    : targets;
  if (!attemptedGroup) return -1;
  return targets.findIndex((target) =>
    attemptedGroup.includes(target) && target.harness === harness &&
    resolvedHarnessVersion(roster, target) === version);
}

/** Refuse two cards that would run the same harness, route, model and release. */
export function siblingDuplicateRefusal(
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
): string | null {
  const seen = new Set<string>();
  const pinnedByHarness = new Map<string, boolean>();
  for (const target of targets) {
    const version = resolvedHarnessVersion(roster, target);
    const pinned = version !== undefined;
    const previousPin = pinnedByHarness.get(target.harness);
    if (previousPin !== undefined && (!previousPin || !pinned)) {
      if (roster.some((entry) => entry.name === target.harness && entry.harnessVersions)) {
        return `Choose a cataloged release on each ${target.harness} comparison card.`;
      }
      return `${target.harness} cannot pick a version, so a second card would repeat the first.`;
    }
    pinnedByHarness.set(target.harness, pinned);
    const key = [
      target.harness,
      target.gateway ?? "",
      target.credentialId ?? "",
      target.providerModelId ?? "",
      version ?? "",
    ].join("\u0000");
    if (seen.has(key)) {
      return `Two cards run ${target.harness} ${version ?? "unpinned"} on the same route and model; pick a different version.`;
    }
    seen.add(key);
  }
  const groups = siblingRunGroups(targets);
  if (groups.length > MAX_COMPARED_VERSIONS) {
    return `Compare at most ${MAX_COMPARED_VERSIONS} versions at once.`;
  }
  // The server refuses a version whose frozen releases repeat an earlier one's.
  const releases = groups.map((group) =>
    group
      .flatMap((card) => {
        const version = resolvedHarnessVersion(roster, card);
        return version ? [`${card.harness} ${version}`] : [];
      })
      .sort()
      .join(", "),
  );
  for (let later = 1; later < releases.length; later += 1) {
    const earlier = releases.indexOf(releases[later]!);
    if (earlier < later) {
      return `Compared versions ${earlier + 1} and ${later + 1} run the same releases (${releases[later] || "unpinned"}); pick a different version.`;
    }
  }
  return null;
}

/** Each card's shown release as a pin, untouched ones included, so a catalog sync
 *  between render and launch cannot run a release the picker never showed. */
export function harnessVersionsFor(
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
): Record<string, string> {
  return Object.fromEntries(
    targets.flatMap((target) => {
      const version = resolvedHarnessVersion(roster, target);
      return version ? [[target.harness, version]] : [];
    }),
  );
}

/** Keep each card's pick when a route or model control rebuilds the targets;
 *  an add or remove shifts the cards, so it carries nothing. */
export function carryHarnessVersions(
  previous: readonly RunTargetSelection[],
  next: readonly RunTargetSelection[],
): RunTargetSelection[] {
  if (previous.length !== next.length) return [...next];
  return next.map((target, index) => {
    const prior = previous[index];
    return prior?.harness === target.harness &&
      prior.harnessVersion &&
      target.harnessVersion === undefined
      ? { ...target, harnessVersion: prior.harnessVersion }
      : target;
  });
}

/** The same card on a different release; no version shows the newest the picker loaded. */
export function withHarnessVersion(
  target: RunTargetSelection,
  version: string | undefined,
): RunTargetSelection {
  const next: { -readonly [K in keyof RunTargetSelection]: RunTargetSelection[K] } = {
    ...target,
  };
  delete next.harnessVersion;
  return version ? { ...next, harnessVersion: version } : next;
}
