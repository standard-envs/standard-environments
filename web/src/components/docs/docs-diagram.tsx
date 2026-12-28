"use client";

import { useEffect, useId, useState } from "react";
import Image from "next/image";

type DiagramRuntime = { mermaid: typeof import("mermaid").default; purify: typeof import("dompurify").default };
let runtime: Promise<DiagramRuntime> | undefined;

/** Load diagram code only when a document actually contains a diagram. */
function diagramRuntime(): Promise<DiagramRuntime> {
  runtime ??= Promise.all([import("mermaid"), import("dompurify")]).then(/** Configure the loaded renderer and sanitizer. */ ([module, sanitizer]) => {
    const mermaid = module.default;
    mermaid.initialize({
      startOnLoad: false, securityLevel: "strict", htmlLabels: false,
      suppressErrorRendering: true, maxTextSize: 20_000, maxEdges: 200,
      theme: "base", fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI, Inter, sans-serif",
      themeVariables: { background: "#ffffff", primaryColor: "#f6f8fa", primaryBorderColor: "#d5dbe1", primaryTextColor: "#10151b", secondaryColor: "#f6f8fa", tertiaryColor: "#ffffff", lineColor: "#7a8590", fontSize: "14px" },
      flowchart: { htmlLabels: false, nodeSpacing: 28, rankSpacing: 32, padding: 12 },
      secure: ["secure", "securityLevel", "htmlLabels", "startOnLoad", "maxTextSize", "maxEdges", "suppressErrorRendering", "themeCSS", "themeVariables", "fontFamily", "flowchart"],
    });
    return { mermaid, purify: sanitizer.default };
  }).catch(/** Allow a later diagram to retry a failed runtime load. */ (error: unknown) => {
    runtime = undefined;
    throw error;
  });
  return runtime;
}

/** Reject CSS capable of importing resources while preserving local SVG marker references. */
function unsafeDiagramCss(value: string): boolean {
  if (/[\\]|@import|@font-face|expression\s*\(|image-set\s*\(|-moz-binding|behavior\s*:/i.test(value)) return true;
  return [...value.matchAll(/url\(([^)]*)\)/gi)].some(/** Reject any nonlocal URL in the CSS value. */ (match) => !/^#[\w:-]+$/.test(match[1]!.trim().replace(/^["']|["']$/g, "")));
}

/** Omit plain labels from scheme checks without masking HTML or directive syntax. */
function diagramResourceText(code: string): string {
  return code.split("\n").map(/** Keep resource-bearing syntax and mask only plain labels. */ (line) => {
    if (/^\s*(?:style|classDef|linkStyle|click)\b/i.test(line) || /@\s*\{/.test(line)) return line;
    if (/^\s*acc(?:Title|Descr)\s*:/i.test(line) && !/[<>\[\]\\]/.test(line)) return "";
    // These Mermaid grammar positions contain plain labels, not resource URLs.
    if (/^\s*(?:[\w.-]+\s*(?:--?>>?|--?x|--?\))\s*[\w.-]+|note\s+(?:over|left of|right of)\s+[\w., -]+)\s*:[^<>\[\]\\;]*$/i.test(line)) return "";
    if (/^\s*(?:state\s+"[^"<>\[\]{}\\;]*"\s+as\s+[\w.-]+|"[^"<>\[\]{}\\;]*"\s*:\s*\d+(?:\.\d+)?)\s*$/i.test(line)) return "";
    return line.replace(/\[(?:"[^"<>\[\]\\]*"|[^"<>\[\]\\]*)\]/g, "[]")
      .replace(/\{(?:"[^"<>\[\]{}\\]*"|[^"<>\[\]{}\\]*)\}/g, "{}")
      .replace(/\((?:"[^"<>\[\]()\\]*"|[^"<>\[\]()\\]*)\)/g, "()");
  }).join("\n");
}

/** Render strict Mermaid into a sanitized SVG image, never executable page markup. */
export async function renderDocsDiagram(code: string, id: string) {
  if (!code.trim() || code.length > 20_000) throw new Error("Use a diagram between 1 and 20,000 characters.");
  if (/%%\s*\{|^\s*---/.test(code)) throw new Error("Remove diagram configuration directives; the app manages diagram settings.");
  const resourceSchemes = /\b(?:https?|ftp):\/\/|\b(?:file|data):(?=\S)|\b(?:javascript|vbscript):\s*\S/i;
  const resourceSyntax = /@import|@font-face|!\[|\bimg\s*:|(?:^|;)\s*click\b|(?:^|;)\s*(?:style|classDef|linkStyle)\b.*(?:\\|\b(?:url|image-set)\s*\()/im;
  if (resourceSchemes.test(diagramResourceText(code)) || resourceSyntax.test(code)) throw new Error("Use text and shapes in diagrams; remove embedded images, links, and external resources.");
  const { mermaid, purify } = await diagramRuntime();
  const scratch = document.createElement("div");
  scratch.setAttribute("aria-hidden", "true");
  scratch.style.cssText = "position:absolute;left:-100000px;top:0;visibility:hidden";
  document.body.append(scratch);
  try {
    const { svg } = await mermaid.render(id, code, scratch);
    const fragment = purify.sanitize(svg, { USE_PROFILES: { svg: true, svgFilters: true }, RETURN_DOM_FRAGMENT: true, FORBID_TAGS: ["script", "foreignObject", "a", "iframe", "image", "use", "feImage", "animate", "animateMotion", "animateTransform", "set"], FORBID_ATTR: ["href", "xlink:href"], ALLOW_DATA_ATTR: false });
    const diagram = fragment?.querySelector("svg");
    if (!diagram) throw new Error("The diagram did not produce an image.");
    for (const style of diagram.querySelectorAll("style")) if (unsafeDiagramCss(style.textContent ?? "")) style.remove();
    // Remove a mixed local/external URL attribute whole; local-only references stay.
    for (const element of [diagram, ...diagram.querySelectorAll("*")]) for (const attribute of [...element.attributes]) {
      if (unsafeDiagramCss(attribute.value)) element.removeAttribute(attribute.name);
    }
    const title = diagram.querySelector("title")?.textContent?.trim();
    const description = diagram.querySelector("desc")?.textContent?.trim();
    const viewBox = diagram.getAttribute("viewBox")?.split(/[\s,]+/).map(Number);
    const width = viewBox?.[2] && Number.isFinite(viewBox[2]) && viewBox[2] > 0 ? viewBox[2] : 1200;
    const height = viewBox?.[3] && Number.isFinite(viewBox[3]) && viewBox[3] > 0 ? viewBox[3] : 800;
    diagram.setAttribute("width", String(width)); diagram.setAttribute("height", String(height));
    diagram.style.backgroundColor = "#fff";
    return { svg: new XMLSerializer().serializeToString(diagram), title: title ?? "", description: [title, description].filter(Boolean).join(". ").slice(0, 2000) || "Documentation diagram. A text version is available in the diagram source below.", width, height };
  } finally { scratch.remove(); }
}

/** Display a local diagram image with an accessible description and a safe syntax fallback. */
export function DocsDiagram({ code }: { code: string }) {
  const id = `docs-diagram-${useId().replace(/[^\w-]/g, "")}`;
  const [result, setResult] = useState<{ code: string; image?: Awaited<ReturnType<typeof renderDocsDiagram>> & { url: string }; error?: string } | null>(null);
  useEffect(/** Render the current source and release its blob on cleanup. */ () => {
    let cancelled = false;
    let url: string | undefined;
    void renderDocsDiagram(code, id).then(/** Publish the image only while this effect is active. */ (image) => {
      if (cancelled) return;
      url = URL.createObjectURL(new Blob([image.svg], { type: "image/svg+xml" }));
      setResult({ code, image: { ...image, url } });
    }).catch(/** Show a readable fallback when rendering fails. */ (error: unknown) => {
      if (!cancelled) setResult({ code, error: error instanceof Error && /20,000|configuration directives|text and shapes/.test(error.message) ? error.message : "This diagram could not be rendered. Check its Mermaid syntax." });
    });
    return /** Cancel this render and release its image URL. */ () => { cancelled = true; if (url) URL.revokeObjectURL(url); };
  }, [code, id]);
  const current = result?.code === code ? result : null;
  return <figure className="my-2 overflow-hidden rounded-xl border border-border-soft">
    <div className="overflow-x-auto p-3">{current?.image ? <Image unoptimized src={current.image.url} width={current.image.width} height={current.image.height} alt={current.image.description} className="mx-auto h-auto max-w-full" /> : <p className="text-sm text-muted" role="status">{current?.error ?? "Rendering diagram…"}</p>}</div>
    <figcaption className="border-t border-border-soft px-3 py-2">{current?.image?.title && <span className="mb-1 block text-sm font-medium">{current.image.title}</span>}<details className="text-xs text-muted"><summary className="cursor-pointer">View diagram source</summary><pre className="mt-3 overflow-x-auto whitespace-pre-wrap font-mono">{code}</pre></details></figcaption>
  </figure>;
}
