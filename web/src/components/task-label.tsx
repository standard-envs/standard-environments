import type { ClipboardEvent } from "react";

import { UNNAMED } from "@/components/person-name";
import type { PersonName } from "@/data/person-names-client";

/**
 * The slash and its lookalikes, tested after NFKC. A name that equals an org's slug still draws as a person:
 * the body font in `OrgSlot` sets a person apart, not filtering of bidi, zero-width or confusable characters.
 */
const SLASHLIKE = /[/⁄∕⧸／╱]/;

/**
 * The person a personal org (an account id) is drawn as, or null to draw the org as written: no account,
 * names not known yet, or a saved name holding a slash, which could pass for an org/name.
 */
function personOf(org: string, people: ReadonlyMap<string, PersonName> | undefined) {
  const person = people?.get(org);
  if (!person || (person.name && SLASHLIKE.test(person.name.normalize("NFKC")))) return null;
  return { name: person.name ?? UNNAMED, saved: person.name !== null };
}

// Review (PR 1880): the slot names the account the org is named for, not the task's author, who has their own column.
// In a claimed personal org only its owner, a member the owner added or an admin can publish (`_claim`, `org_refusal`).
/** An org as a screen draws it: a person's saved name in the body font, else the org as written. */
export function OrgSlot({
  org,
  people,
}: {
  org: string;
  people: ReadonlyMap<string, PersonName> | undefined;
}) {
  const person = personOf(org, people);
  if (!person) return <>{org}</>;
  return <span className={person.saved ? "font-sans font-medium text-text" : "font-sans text-faint"}>{person.name}</span>;
}

/** The raw `org/name` for hover, only when the org is drawn as a person; absent when it reads as written. */
export function rawTitle(
  org: string,
  name: string,
  people: ReadonlyMap<string, PersonName> | undefined,
): string | undefined {
  return personOf(org, people) ? `${org}/${name}` : undefined;
}

/** When the whole label is selected, copy the raw org/name instead, since `se push` takes that. */
function copyRaw(event: ClipboardEvent<HTMLElement>, raw: string) {
  const selected = window.getSelection()?.toString().trim();
  if (selected && selected === event.currentTarget.textContent?.trim()) {
    event.clipboardData.setData("text/plain", raw);
    event.preventDefault();
  }
}

/**
 * A task's `org/name` with a personal org read as the person, and the raw org/name on hover and copy.
 * Pass the names read for the page's orgs as `people`; an org that is no account stays as written.
 */
export function TaskLabel({
  org,
  name,
  people,
}: {
  org: string;
  name: string;
  people: ReadonlyMap<string, PersonName> | undefined;
}) {
  const raw = rawTitle(org, name, people);
  // Review (PR 1880) said a copy inside a link never reaches this span. Chrome 157 aims it at the element holding the
  // selection's start, not the focused link, so a whole-label selection reaches this handler (checked with the native copy
  // command; Firefox and Safari not checked). A wider selection misses it and copies as shown.
  return (
    <span title={raw} onCopy={raw ? (event) => copyRaw(event, raw) : undefined}>
      <span className="font-mono text-[12px] text-faint">
        <OrgSlot org={org} people={people} />/
      </span>
      <span className="font-mono text-[12.5px] font-medium">{name}</span>
    </span>
  );
}
