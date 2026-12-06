import { within } from "@testing-library/react";

/** The list beside `label` as one [text, count] pair per line. */
export function linesBeside(scope: HTMLElement, label: string): string[][] {
  const lines = within(scope).getByText(label).parentElement!.querySelectorAll("li");
  return Array.from(lines, /** One line's parts. */ (line) => Array.from(line.children, /** One part's text. */ (part) => part.textContent ?? ""));
}
