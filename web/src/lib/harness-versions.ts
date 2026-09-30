import type { AgentRosterEntry, RunTargetSelection } from "@/contracts";

/** Versions one comparison holds; POST /run-groups/comparisons refuses more. */
export const MAX_COMPARED_VERSIONS = 4;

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

/** A card's pick while the roster can version its harness; the API checks the
 *  catalog, so a pick older than the roster's window is still sent. */
function livePick(
  roster: readonly AgentRosterEntry[],
  target: RunTargetSelection,
): string | undefined {
  const entry = roster.find((candidate) => candidate.name === target.harness);
  const pick = target.harnessVersion;
  return pick && entry?.harnessVersions?.versions.length ? pick : undefined;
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

/** Refuse two cards that would run the same harness, route, model and release. */
export function siblingDuplicateRefusal(
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
): string | null {
  const seen = new Set<string>();
  for (const target of targets) {
    const version = resolvedHarnessVersion(roster, target);
    const entry = roster.find((candidate) => candidate.name === target.harness);
    if (!entry?.harnessVersions?.versions.length && seen.has(`harness:${target.harness}`)) {
      return `${target.harness} cannot pick a version, so a second card would repeat the first.`;
    }
    seen.add(`harness:${target.harness}`);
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
