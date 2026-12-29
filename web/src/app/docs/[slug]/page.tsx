/* eslint-disable @next/next/no-html-link-for-pages -- Public docs use plain anchors for full page loads so GTM stays isolated from (app). */
import type { Metadata } from "next";
import { redirect } from "next/navigation";

import { DocsBlocks } from "@/components/docs/docs-blocks";
import { PublicDocsBlockScroll } from "@/components/docs/public-docs-block-scroll";
import { DEFAULT_APP_PATH } from "@/lib/app-path";
import { authConfiguration } from "@/lib/auth-config";
import { guideHref } from "@/lib/guide-links";
import { extractGuideHeadings, isValidPublicSlug, lookupPublicGuide, type PublicDocsGuide, type PublicDocsTreeNode } from "@/lib/public-docs";
import { SITE_NAME } from "@/lib/site";
import { getRequestPublicDocsCatalog, getRequestPublicGuide } from "../request-catalog";

/** Build the identical in-app redirect used for unlisted, private, or unknown guide slugs. */
function unlistedGuideRedirect(slug: string, rawBlock?: string | string[]): string {
  const query = new URLSearchParams({ docs: slug });
  if (typeof rawBlock === "string" && rawBlock) query.set("docsBlock", rawBlock);
  return `${DEFAULT_APP_PATH}?${query}`;
}

/** Flatten the public navigation tree in reading order for previous/next links. */
function flattenTree(nodes: PublicDocsTreeNode[]): PublicDocsGuide[] {
  return nodes.flatMap(/** Include a section guide followed by its children. */ (node) => [node.guide, ...flattenTree(node.children)]);
}

/** Emit canonical, search, and social metadata for opted-in public guides only. */
export async function generateMetadata({ params }: { params: Promise<{ slug: string }> }): Promise<Metadata> {
  const { slug } = await params;
  const guide = getRequestPublicGuide(slug);
  if (!guide) return {};
  const canonical = new URL(`/docs/${guide.slug}`, authConfiguration().origin).toString();
  const title = `${guide.seoTitle} — ${SITE_NAME}`;
  return {
    title,
    description: guide.description,
    alternates: { canonical },
    openGraph: {
      type: "article",
      siteName: SITE_NAME,
      title,
      description: guide.description,
      url: canonical,
    },
    twitter: {
      card: "summary_large_image",
      title,
      description: guide.description,
    },
  };
}

/** Serve one opted-in guide as SSR HTML, or redirect unlisted slugs identically into the app. */
export default async function PublicGuidePage({
  params,
  searchParams,
}: {
  params: Promise<{ slug: string }>;
  searchParams?: Promise<{ docsBlock?: string | string[] }>;
}) {
  const { slug } = await params;
  const rawBlock = (await searchParams)?.docsBlock;
  const docsBlock = typeof rawBlock === "string" && rawBlock ? rawBlock : undefined;

  if (!isValidPublicSlug(slug)) redirect(unlistedGuideRedirect(slug, rawBlock));
  const catalog = getRequestPublicDocsCatalog();
  const guide = lookupPublicGuide(catalog, slug);
  if (!guide) redirect(unlistedGuideRedirect(slug, rawBlock));

  const parent = guide.parentSlug ? catalog.bySlug.get(guide.parentSlug) : undefined;
  const ordered = flattenTree(catalog.tree);
  const currentIndex = ordered.findIndex(/** Locate this guide in reading order. */ (item) => item.slug === guide.slug);
  const previous = currentIndex > 0 ? ordered[currentIndex - 1] : undefined;
  const next = currentIndex >= 0 && currentIndex + 1 < ordered.length ? ordered[currentIndex + 1] : undefined;
  const headings = extractGuideHeadings(guide.blocks);
  const appHref = guideHref(DEFAULT_APP_PATH, guide.slug, docsBlock);

  return (
    <article className="mx-auto max-w-[72ch] space-y-6">
      <header className="space-y-3 border-b border-[var(--border-soft)] pb-5">
        <nav aria-label="Breadcrumb" className="flex flex-wrap items-center gap-1.5 text-xs text-[var(--muted)]">
          <a href="/docs" className="hover:text-[var(--accent)] hover:underline">Docs</a>
          {parent && (
            <>
              <span aria-hidden="true">/</span>
              <a href={`/docs/${encodeURIComponent(parent.slug)}`} className="hover:text-[var(--accent)] hover:underline">
                {parent.title}
              </a>
            </>
          )}
          <span aria-hidden="true">/</span>
          <span className="text-[var(--text)]">{guide.title}</span>
        </nav>

        <div className="flex flex-wrap items-baseline justify-between gap-3">
          <h1 className="text-3xl font-semibold tracking-tight text-[var(--text)]">{guide.title}</h1>
          <a href={appHref} className="shrink-0 text-sm font-medium text-[var(--accent)] hover:underline">
            Open in the app
          </a>
        </div>
        <p className="text-sm leading-relaxed text-[var(--muted)]">{guide.description}</p>
      </header>

      {headings.length > 1 && (
        <nav aria-label="On this page" className="rounded-lg border border-[var(--border-soft)] bg-[var(--panel)] p-3.5 text-sm">
          <p className="text-xs font-semibold uppercase tracking-wide text-[var(--muted)]">On this page</p>
          <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1.5">
            {headings.map(/** Link one section heading anchor within the rendered guide. */ (heading) => (
              <li key={heading.id}>
                <a href={`#${encodeURIComponent(heading.id)}`} className="text-[var(--accent)] hover:underline">
                  {heading.text}
                </a>
              </li>
            ))}
          </ul>
        </nav>
      )}

      <PublicDocsBlockScroll blockId={docsBlock} />
      <DocsBlocks blocks={guide.blocks} selectedBlockId={docsBlock} revealBlockId={docsBlock} />

      {(previous || next) && (
        <nav aria-label="Adjacent guides" className="flex flex-wrap items-center justify-between gap-4 border-t border-[var(--border-soft)] pt-6 text-sm">
          {previous ? (
            <a href={`/docs/${encodeURIComponent(previous.slug)}`} className="text-[var(--accent)] hover:underline">
              ← {previous.title}
            </a>
          ) : <span />}
          {next && (
            <a href={`/docs/${encodeURIComponent(next.slug)}`} className="ml-auto text-[var(--accent)] hover:underline">
              {next.title} →
            </a>
          )}
        </nav>
      )}
    </article>
  );
}
