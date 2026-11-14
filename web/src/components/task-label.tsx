import type { ClipboardEvent } from "react";

import { UNNAMED } from "@/components/person-name";
import type { PersonName } from "@/data/person-names-client";

/**
 * An org as a screen shows it: a personal org (an account id) reads as that person, any other org as written.
 * `people` is undefined until the names are known, so every org reads as written until then.
 */
export function orgLabel(org: string, people: ReadonlyMap<string, PersonName> | undefined): string {
  const person = people?.get(org);
  return person ? (person.name ?? UNNAMED) : org;
}

/** The raw `org/name` for hover, only when the org is shown as a person; absent when it reads as written. */
export function rawTitle(
  org: string,
  name: string,
  people: ReadonlyMap<string, PersonName> | undefined,
): string | undefined {
  return orgLabel(org, people) === org ? undefined : `${org}/${name}`;
}

/** When the whole label is selected, copy the raw org/name instead, since `se push` takes that. */
function copyRaw(event: ClipboardEvent<HTMLElement>, raw: string) {
  const selected = window.getSelection()?.toString();
  if (selected && selected === event.currentTarget.textContent) {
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
  return (
    <span title={raw} onCopy={raw ? (event) => copyRaw(event, raw) : undefined}>
      <span className="font-mono text-[12px] text-faint">{orgLabel(org, people)}/</span>
      <span className="font-mono text-[12.5px] font-medium">{name}</span>
    </span>
  );
}
