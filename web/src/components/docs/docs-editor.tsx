"use client";

import dynamic from "next/dynamic";

const VisualEditor = dynamic(/** Load the documentation editor on demand. */ () => import("./docs-editor-visual").then(/** Select the loaded editor component. */ (module) => module.DocsEditorVisual), { ssr: false, loading: /** Show the editor loading state. */ () => <p className="p-8 text-muted">Loading documentation editor…</p> });

/** Load the browser-only editor separately from published documentation. */
export function DocsEditor({ slug }: { slug: string }) {
  return <VisualEditor slug={slug} />;
}
