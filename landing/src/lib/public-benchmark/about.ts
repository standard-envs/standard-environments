// The (i) after an Analysis tile's title: what its measure is and why it matters, in the app card's own words.
import { button, el } from "./dom.ts";

/** A key's "What it is" and "Why it matters"; either is left out where the app has none. */
export interface About { what?: string; why?: string }

/** Each tile key's (i) text, the app card's words copied here since the landing cannot import the app's data layer; the
 *  (i) test in public-analysis-more.test.mjs holds every row but Score per $100 equal to metric_registry.py and board-model.ts. */
export const ABOUT: Record<string, About> = {
  reward: { what: "The grader's 0 to 1 score, averaged over attempts on a task and then over tasks.", why: "The headline: how much of each task the model group gets right." },
  round_total: { what: "Each task's mean usage over its counted attempts, summed over the tasks a model group covered: what one pass over the benchmark used. Retried attempts are left out.", why: "What one pass over the benchmark costs each model group, in money and in tokens." },
  wall_seconds: { what: "Trial finish minus trial start.", why: "How long a person or pipeline waits for one trial." },
  input_tokens: { what: "Total input tokens including cached ones, as Harbor reports them.", why: "Context the agent reads each turn; the main driver of price for long agentic runs." },
  output_tokens: { what: "Total output tokens, as Harbor reports them.", why: "What the model writes, reasoning included; output is the most expensive token class." },
  cached_tokens: { what: "Input tokens served from the provider's cache.", why: "Cached input is billed at a fraction of the price; more caching means cheaper long runs." },
  reasoning_tokens: { what: "Output tokens spent on reasoning, summed over the turns that recorded them (Claude Code thinking, Codex and OpenCode reasoning).", why: "Thinking spent before acting; shows how much of the output budget goes to reasoning." },
  cache_write_tokens: { what: "Input tokens written to the provider's cache, summed over the turns that recorded them; priced apart from cache reads.", why: "Writes are priced apart from reads; heavy writing with few reads wastes money." },
  uncached_input_tokens: { what: "Input tokens minus cached tokens: the input the provider processed at the full rate.", why: "Uncached input is billed at full price; it explains most cost gaps between model groups with similar totals." },
  thinking_share: { what: "Reasoning tokens divided by output tokens, where the harness records reasoning per turn.", why: "Whether a higher effort setting actually buys more thinking, and how much of the bill it is." },
  cache_hit_rate: { what: "Cached tokens divided by input tokens.", why: "High hit rates keep long runs affordable; a drop often means the agent rewrites its context." },
  cost_usd: { what: "Cost of the trial in US dollars, as recorded with its measurement source.", why: "What a run costs; read against reward to get cost per point of quality." },
  score_per_100: { what: "Mean score divided by the cost of one pass over the benchmark, times 100. Higher means more score for the money." },
};

/** How many (i) cards this module has made, so each card's id is its own. */
let made = 0;

/** An (i) button and its card, to sit inside a title: it opens on hover, focus or a tap and closes on Escape, blur or
 *  the pointer leaving; `show` fills it for a key, and a key with no text hides it. */
export function aboutInfo(doc: Document) {
  const card = el(doc, "span", "aboutCard");
  card.id = `about-${++made}`;
  card.setAttribute("role", "tooltip");
  card.hidden = true;
  // Review finding (#2007 follow-up, a removed tile keeps the listener) does not hold: each (i) is built once per mount,
  // never per redraw, so a teardown leaves at most one listener per open card, and the next Escape removes it.
  /** Close the card on Escape, wherever focus is. */
  const escape = (event: KeyboardEvent) => { if (event.key === "Escape") open(false); };
  /** Open or close the card; Escape is heard on the document only while it is open, so a hover-opened card closes too. */
  const open = (shown: boolean) => {
    card.hidden = !shown;
    if (shown) doc.addEventListener("keydown", escape);
    else doc.removeEventListener("keydown", escape);
  };
  const info = button(doc, "aboutButton", "i", () => open(true));
  info.setAttribute("aria-describedby", card.id);
  info.addEventListener("focus", () => open(true));
  info.addEventListener("blur", () => open(false));
  const node = el(doc, "span", "about", info, card);
  node.addEventListener("pointerenter", () => open(true));
  node.addEventListener("pointerleave", () => { if (doc.activeElement !== info) open(false); });
  return {
    node,
    /** Fill the card with *key*'s text, the button named for *label*; a key with no text hides the (i). */
    show(key: string, label: string): void {
      const about = ABOUT[key] ?? {};
      card.replaceChildren(...(about.what ? [el(doc, "strong", "tipTitle", "What it is"), el(doc, "span", "tipText", about.what)] : []),
        ...(about.why ? [el(doc, "strong", "tipTitle", "Why it matters"), el(doc, "span", "tipText", about.why)] : []));
      info.setAttribute("aria-label", `About ${label}`);
      node.hidden = !about.what && !about.why;
    },
  };
}
