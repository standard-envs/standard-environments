"use client";

import dynamic from "next/dynamic";

const VisualEditor = dynamic(() => import("./docs-editor-visual").then((module) => module.DocsEditorVisual), { ssr: false, loading: () => <p className="p-8 text-muted">Loading documentation editor…</p> });

/** Load the browser-only editor separately from published documentation. */
export function DocsEditor({ slug }: { slug: string }) {
  return <VisualEditor slug={slug} />;
}
