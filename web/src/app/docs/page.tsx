import type { Metadata } from "next";

import { DEFAULT_APP_PATH } from "@/lib/app-path";
import { authConfiguration } from "@/lib/auth-config";
import { PUBLIC_SETUP_SLUG } from "@/lib/public-docs";
import { SITE_NAME } from "@/lib/site";
import { getRequestPublicDocsCatalog } from "./request-catalog";

const DOCS_INDEX_TITLE = `Documentation — ${SITE_NAME}`;
const DOCS_INDEX_DESCRIPTION = "Install the standardenvs CLI, author Harbor evaluations, configure agents and graders, run benchmarks, trace workflows, and manage billing.";

/** Emit canonical, search, and social metadata for the public `/docs` index. */
export function generateMetadata(): Metadata {
  const canonical = new URL("/docs", authConfiguration().origin).toString();
  return {
    title: DOCS_INDEX_TITLE,
    description: DOCS_INDEX_DESCRIPTION,
    alternates: { canonical },
    openGraph: {
      type: "website",
      siteName: SITE_NAME,
      title: DOCS_INDEX_TITLE,
      description: DOCS_INDEX_DESCRIPTION,
      url: canonical,
    },
    twitter: {
      card: "summary_large_image",
      title: DOCS_INDEX_TITLE,
      description: DOCS_INDEX_DESCRIPTION,
    },
  };
}

/** Public documentation index leading with the setup guide followed by all opted-in guides. */
export default function PublicDocsIndexPage() {
  const catalog = getRequestPublicDocsCatalog();
  const setupGuide = catalog.bySlug.get(PUBLIC_SETUP_SLUG);

  return (
    <div className="mx-auto max-w-3xl space-y-8">
      <header className="space-y-3 border-b border-[var(--border-soft)] pb-6">
        <div className="flex flex-wrap items-baseline justify-between gap-3">
          <h1 className="text-3xl font-semibold tracking-tight text-[var(--text)]">Documentation</h1>
          <a href={`${DEFAULT_APP_PATH}?docs=`} className="text-sm font-medium text-[var(--accent)] hover:underline">
            Open in the app
          </a>
        </div>
        <p className="text-base leading-relaxed text-[var(--muted)]">{DOCS_INDEX_DESCRIPTION}</p>
      </header>

      {setupGuide && (
        <section aria-labelledby="docs-start-here" className="rounded-xl border border-[var(--border)] bg-[var(--panel)] p-5">
          <p className="text-xs font-semibold uppercase tracking-wide text-[var(--accent)]">Start here</p>
          <h2 id="docs-start-here" className="mt-1 text-xl font-semibold text-[var(--text)]">
            <a href={`/docs/${setupGuide.slug}`} className="hover:text-[var(--accent)] hover:underline">
              {setupGuide.title}: install, connect, first run
            </a>
          </h2>
          <p className="mt-2 text-sm leading-relaxed text-[var(--muted)]">{setupGuide.description}</p>
          <div className="mt-4 flex flex-wrap items-center gap-4 text-sm">
            <a
              href={`/docs/${setupGuide.slug}`}
              className="rounded-md bg-[var(--accent)] px-3.5 py-2 font-medium text-[var(--accent-fg)] hover:opacity-95"
            >
              Read Quickstart
            </a>
            <a href={`${DEFAULT_APP_PATH}?docs=${setupGuide.slug}`} className="font-medium text-[var(--accent)] hover:underline">
              Open Quickstart in the app
            </a>
          </div>
        </section>
      )}

      <section aria-labelledby="docs-all-guides" className="space-y-4">
        <h2 id="docs-all-guides" className="text-lg font-semibold text-[var(--text)]">
          {`All guides (${catalog.guides.length})`}
        </h2>
        <div className="grid gap-4 sm:grid-cols-2">
          {catalog.tree.map(/** Render one top-level documentation section and its child guides. */ (node) => (
            <div key={node.guide.slug} className="flex flex-col rounded-lg border border-[var(--border-soft)] bg-[var(--bg)] p-4">
              <h3 className="text-base font-semibold text-[var(--text)]">
                <a href={`/docs/${encodeURIComponent(node.guide.slug)}`} className="hover:text-[var(--accent)] hover:underline">
                  {node.guide.title}
                </a>
              </h3>
              <p className="mt-1.5 text-sm leading-relaxed text-[var(--muted)]">{node.guide.description}</p>
              {node.children.length > 0 && (
                <ul className="mt-3 space-y-1 border-t border-[var(--border-soft)] pt-2.5 text-sm">
                  {node.children.map(/** Render one nested guide link inside its section card. */ (child) => (
                    <li key={child.guide.slug}>
                      <a href={`/docs/${encodeURIComponent(child.guide.slug)}`} className="text-[var(--accent)] hover:underline">
                        {child.guide.title}
                      </a>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
