// Pure renderer and build-time benchmark-count reader for /llms.txt (ADR-0113).
import type { PublicDocsEntry } from "../../../web/src/lib/public-docs.ts";

/** Inputs required to render the short public `/llms.txt` document. */
export interface LlmsTxtInput {
  siteName: string;
  siteOrigin: string;
  appOrigin: string;
  entries: readonly PublicDocsEntry[];
  setupSlug: string;
  hasBlog: boolean;
  benchmarkCount?: number | null;
}

const BENCHMARKS_COUNT_SLOT = /<strong\b[^>]*\bdata-count="benchmarks"[^>]*>\s*([\d,]+)\s*<\/strong>/i;
const VALID_COUNT = /^(?:\d{1,3}(?:,\d{3})+|\d+)$/;
const FETCH_TIMEOUT_MS = 5000;

/** Parse a non-negative integer from the homepage `data-count="benchmarks"` slot, or null when missing or malformed. */
export function parseBenchmarkCount(html: string): number | null {
  const raw = BENCHMARKS_COUNT_SLOT.exec(html)?.[1]?.trim();
  if (!raw || !VALID_COUNT.test(raw)) return null;
  const count = Number(raw.replaceAll(",", ""));
  return Number.isSafeInteger(count) && count >= 0 ? count : null;
}

/** Read the live open-benchmark count from `${origin}/`, returning null on any failure so the build omits the line. */
export async function fetchBenchmarkCount(origin: string, fetchImpl: typeof fetch = fetch): Promise<number | null> {
  try {
    const response = await fetchImpl(`${origin}/`, {
      headers: { Accept: "text/html" },
      signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
    });
    if (response.status !== 200 || !(response.headers.get("content-type") ?? "").toLowerCase().includes("text/html")) return null;
    return parseBenchmarkCount(await response.text());
  } catch {
    return null;
  }
}

/** Format one public documentation entry as a Markdown bullet pointing at the app's public docs route. */
function formatGuideBullet(appOrigin: string, entry: PublicDocsEntry): string {
  return `- [${entry.title}](${appOrigin}/docs/${entry.slug}): ${entry.description}`;
}

/** Render the short `/llms.txt` Markdown from `docs_public.json`, origins, blog visibility, and an optional live count. */
export function renderLlmsTxt({
  siteName,
  siteOrigin,
  appOrigin,
  entries,
  setupSlug,
  hasBlog,
  benchmarkCount = null,
}: LlmsTxtInput): string {
  const setupEntry = entries.find(/** Locate the featured setup guide. */ (entry) => entry.slug === setupSlug);
  const guideEntries = entries.filter(/** Keep the setup guide only under Setup. */ (entry) => entry.slug !== setupSlug);
  const billingEntry = entries.find(/** Reuse the billing guide's title from docs_public.json when present. */ (entry) => entry.slug === "billing");
  const billingTitle = billingEntry?.title ?? "Billing";
  // Review note: STA-1811 and ADR-0113 fetch this count at build time and serve /llms.txt statically outside
  // run_worker_first, so the text frames it as a build-time snapshot instead of claiming live state.
  const countLine = typeof benchmarkCount === "number" && Number.isSafeInteger(benchmarkCount) && benchmarkCount >= 0
    ? `The catalog lists ${benchmarkCount.toLocaleString("en-US")} ${benchmarkCount === 1 ? "open benchmark" : "open benchmarks"} (as of the latest site build).`
    : null;

  const publicPages = [
    `- [Home](${siteOrigin}/): What the platform does and the early-access form`,
    `- [Benchmarks](${siteOrigin}/benchmarks/): Listed benchmarks with leaderboards, task lists, and graded runs`,
    `- [About](${siteOrigin}/about/): How the platform works and how to reach the team`,
    `- [CLI reference](${siteOrigin}/docs/cli/): Install and use the standardenvs command-line tool`,
    ...(hasBlog
      ? [
          `- [Blog](${siteOrigin}/blog/): Posts from the team`,
          `- [Blog RSS feed](${siteOrigin}/blog/rss.xml): The same posts as a feed`,
        ]
      : []),
    `- [Contact](${siteOrigin}/contact/): Access requests, questions, and workflow builds`,
    `- [Security policy](${siteOrigin}/security-policy/): Vulnerability reporting and credential protection scope`,
    `- [Terms](${siteOrigin}/terms/): Terms of service`,
    `- [Privacy](${siteOrigin}/privacy/): Privacy policy`,
  ];

  const sections = [
    `# ${siteName}`,
    "",
    `> ${siteName} is a platform for evaluating and refining agentic workflows. It runs AI agents—each a harness paired with a model—against repeatable Harbor tasks that are graded automatically, using your own subscriptions, API keys, or hardware.`,
    "",
    `Access is invite-only early access while compute grows. Request access at ${siteOrigin}/#access or on the contact page. Browse signed-out benchmark results at ${siteOrigin}/benchmarks/, and read the public guides at ${appOrigin}/docs.`,
    "",
    "Every task is a container in Harbor's task format (https://harborframework.com/docs). Harbor runs and grades the tasks. A task built here also runs under stock `harbor run`, unless it relies on a change the platform has made to Harbor.",
    ...(countLine ? ["", countLine] : []),
    "",
    "## Main features",
    "",
    "- **Workspace and custom benchmarks:** Create tasks locally, import from connected GitHub repositories, or edit existing tasks in the browser. Use My benchmarks to create a private suite or build one with an agent. Compare models and filter team lineups by their roster attributes.",
    "- **Harnesses, models, and credentials:** Pick pinned harness releases or bring your own, and run with saved provider API keys, CLI sign-ins, CLI API proxies, or self-hosted OpenAI-compatible servers.",
    "- **Grading and trials:** Score work with programmatic checks or rubric judges, validate tasks before they count, and inspect transcripts, logs, outputs, and grades for every trial. Team graders can optionally declare individual seat scores alongside the team's net reward. The trial's Team table and Analyze's Member Breakdown and By Role show seat scores. Inactive seats show not used, and all-inactive aggregates show not used rather than 0. Leaderboards rank teams by net score, not individual agents.",
    "- **Analyze and comparisons:** Compare run groups and team lineups across cost, tokens, time to first token, consistency, tool behavior, significance, and grader agreement. Inspect stored role, seat, and step metrics. Each team earns one net reward per trial. Package teams launched with start.sh count on private custom benchmarks with any login, even when the judge shares a login or the package grades its own run. Dataset boards, live published benchmarks, and campaigns require model-locked seat grants and a separate grader. Package teams also need matching gateway routes, no saved launcher logins, and no nonempty launcher values outside reviewed judge selectors. Neither the original nor replacement judge may share a seat's login. Public benchmark histories show team grades without that proof individually, outside group totals and pass@k. In task histories, this also applies to other people's public team trials.",
    "- **Campaigns:** Split a public benchmark across contributors on one locked setup, with each contributor running a slice on their own credentials.",
    "- **Repositories and prompts:** Sync committed evaluations and skills from GitHub, test edited prompts against committed ones, and open a pull request with the winner.",
    "- **Built-in plugins:** Run SE Analyze, Task QA, Benchmark builder, Skill refinement, Workflow refinement, and Eval creator with your chosen harness, model, and credential.",
    "- **MCP server catalog:** Browse vendored Model Context Protocol servers and attach them to evaluation containers.",
    "- **Agent control plane:** Launch, attach, snapshot, schedule, and trigger hosted agent sandboxes from the CLI, browser terminal, SSH, webhooks, GitHub, or Linear.",
    "- **Organizations and task orgs:** Collaborate inside a shared organization while publishing and versioning evaluations under shared task org namespaces; create an explicit task org under Settings → Task orgs before uploading a new task under another `org/name`, or omit the org to publish under your own user ID.",
    "",
    "## Billing",
    "",
    "- **Model calls** are billed by the provider behind the sign-in or API key a run uses (or $0 on a self-hosted server).",
    "- **Platform compute and sandbox outbound data** are metered separately and paid from the launching organization's prepaid credit balance (Personal or shared organization). When payments are available, an owner can select Pay with a credit card to top up in a card popup; some configurations use Stripe Checkout instead.",
    `- See [${billingTitle}](${appOrigin}/docs/billing) for details on in-flight charges, low-balance checks, and paid downloads.`,
    ...(setupEntry ? ["", "## Setup", "", formatGuideBullet(appOrigin, setupEntry)] : []),
    "",
    "## Public guides",
    "",
    ...guideEntries.map(/** Render one public guide bullet. */ (entry) => formatGuideBullet(appOrigin, entry)),
    "",
    "## Public pages",
    "",
    ...publicPages,
    "",
    "## External references",
    "",
    "- [Harbor documentation](https://harborframework.com/docs): The task format and runner every Standard Environments task uses",
  ];

  return `${sections.join("\n")}\n`;
}
