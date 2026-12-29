/* eslint-disable @next/next/no-html-link-for-pages -- Public docs use plain anchors for full page loads so GTM stays isolated from (app). */
import type { ReactNode } from "react";

import { AnalyticsChoicesButton } from "@/components/analytics-consent";
import surfaceStyles from "@/components/docs/docs-surface.module.css";
import { DEFAULT_APP_PATH } from "@/lib/app-path";
import { loadPublicDocsCatalog, PUBLIC_SETUP_SLUG, type PublicDocsTreeNode } from "@/lib/public-docs";
import { LANDING_ORIGIN, PRIVACY_URL, SITE_NAME, TERMS_URL } from "@/lib/site";

const APP_DOCS_HREF = `${DEFAULT_APP_PATH}?docs=`;

/** Render one level of the public documentation sidebar navigation tree. */
function GuideNavList({ nodes, depth = 0 }: { nodes: PublicDocsTreeNode[]; depth?: number }) {
  return (
    <ul className={depth === 0 ? "space-y-1" : "mt-1 space-y-0.5 border-l border-[var(--border-soft)] pl-3"}>
      {nodes.map(/** Render one public guide navigation item and any child guides. */ (node) => (
        <li key={node.guide.slug}>
          <a
            href={`/docs/${encodeURIComponent(node.guide.slug)}`}
            className={`block rounded px-2 py-1 text-sm hover:bg-[var(--elev)] hover:text-[var(--accent)] ${depth === 0 ? "font-medium text-[var(--text)]" : "text-[var(--muted)]"}`}
          >
            {node.guide.title}
          </a>
          {node.children.length > 0 && <GuideNavList nodes={node.children} depth={depth + 1} />}
        </li>
      ))}
    </ul>
  );
}

/** Public documentation shell outside `(app)`, with plain full-load links back into the app. */
export default function PublicDocsLayout({ children }: { children: ReactNode }) {
  const catalog = loadPublicDocsCatalog();
  const setupGuide = catalog.bySlug.get(PUBLIC_SETUP_SLUG);

  return (
    <div data-public-guide="" className={`${surfaceStyles.docsSurface} flex min-h-dvh flex-col`}>
      <header className="sticky top-0 z-20 border-b border-[var(--border-soft)] bg-[var(--bg)]/95 backdrop-blur">
        <div className="mx-auto flex max-w-6xl items-center justify-between gap-4 px-4 py-3 sm:px-6">
          <div className="flex min-w-0 items-center gap-2 text-sm">
            <a href={LANDING_ORIGIN} className="truncate font-semibold text-[var(--text)] hover:text-[var(--accent)]">
              {SITE_NAME}
            </a>
            <span aria-hidden="true" className="text-[var(--faint)]">/</span>
            <a href="/docs" className="font-medium text-[var(--muted)] hover:text-[var(--accent)]">
              Docs
            </a>
          </div>
          <nav aria-label="Documentation actions" className="flex shrink-0 items-center gap-4 text-sm">
            {setupGuide && (
              <a href={`/docs/${setupGuide.slug}`} className="hidden text-[var(--muted)] hover:text-[var(--accent)] sm:inline">
                Quickstart
              </a>
            )}
            <a
              href={APP_DOCS_HREF}
              className="rounded-md border border-[var(--border)] bg-[var(--panel)] px-3 py-1.5 font-medium text-[var(--text)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
            >
              Open in the app
            </a>
          </nav>
        </div>
      </header>

      <div className="mx-auto flex w-full max-w-6xl flex-1 flex-col gap-6 px-4 py-6 sm:px-6 lg:grid lg:grid-cols-[16rem_minmax(0,1fr)] lg:gap-10 lg:py-8">
        <aside aria-label="Documentation guides" className="lg:sticky lg:top-16 lg:max-h-[calc(100dvh-5rem)] lg:self-start lg:overflow-y-auto lg:pr-2">
          <details className="rounded-lg border border-[var(--border-soft)] bg-[var(--panel)] p-3 lg:hidden">
            <summary className="cursor-pointer text-sm font-medium text-[var(--text)]">{`Browse all ${catalog.guides.length} guides`}</summary>
            <nav aria-label="Guide directory (mobile)" className="mt-3 space-y-2">
              <a href="/docs" className="block rounded px-2 py-1 text-sm font-medium text-[var(--accent)] hover:bg-[var(--elev)]">
                All documentation
              </a>
              <GuideNavList nodes={catalog.tree} />
            </nav>
          </details>

          <nav aria-label="Guide directory" className="hidden space-y-3 lg:block">
            <div className="space-y-1 border-b border-[var(--border-soft)] pb-3">
              <a href="/docs" className="block rounded px-2 py-1 text-sm font-semibold text-[var(--text)] hover:bg-[var(--elev)] hover:text-[var(--accent)]">
                Overview
              </a>
              {setupGuide && (
                <a href={`/docs/${setupGuide.slug}`} className="block rounded px-2 py-1 text-sm font-medium text-[var(--accent)] hover:bg-[var(--elev)]">
                  Quickstart (setup)
                </a>
              )}
            </div>
            <GuideNavList nodes={catalog.tree} />
          </nav>
        </aside>

        <main className="min-w-0 flex-1">{children}</main>
      </div>

      <footer className="border-t border-[var(--border-soft)] bg-[var(--panel)]">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-4 px-4 py-5 text-xs text-[var(--muted)] sm:px-6">
          <span>{SITE_NAME} documentation</span>
          <div className="flex flex-wrap items-center gap-4">
            <a href={LANDING_ORIGIN} className="hover:text-[var(--accent)] hover:underline">Home</a>
            <a href={TERMS_URL} className="hover:text-[var(--accent)] hover:underline">Terms</a>
            <a href={PRIVACY_URL} className="hover:text-[var(--accent)] hover:underline">Privacy</a>
            <AnalyticsChoicesButton className="text-[var(--muted)] hover:text-[var(--accent)]" />
            <a href={APP_DOCS_HREF} className="hover:text-[var(--accent)] hover:underline">Open in the app</a>
          </div>
        </div>
      </footer>
    </div>
  );
}
