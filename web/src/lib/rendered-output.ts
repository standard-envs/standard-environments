const STATIC_TAGS = new Set("html head body title style main header footer nav section article aside div span p h1 h2 h3 h4 h5 h6 a button label img picture figure figcaption ul ol li dl dt dd table caption thead tbody tfoot tr th td colgroup col br hr strong em b i u s small sub sup blockquote pre code mark time details summary svg image g path rect circle ellipse line polyline polygon text tspan defs clippath mask lineargradient radialgradient stop pattern use symbol marker desc ge-review-html ge-review-head ge-review-body".split(" "));
const STATIC_ATTRIBUTES = new Set("id class style title lang dir role hidden tabindex alt width height loading decoding colspan rowspan scope headers align valign span start reversed type value open datetime viewbox preserveaspectratio d fill fill-rule fill-opacity stroke stroke-width stroke-linecap stroke-linejoin stroke-dasharray stroke-dashoffset stroke-opacity opacity transform x y x1 y1 x2 y2 cx cy r rx ry points text-anchor font-family font-size font-weight font-style dominant-baseline dy dx clip-path clip-rule mask gradientunits gradienttransform offset stop-color stop-opacity patternunits patterncontentunits patterntransform vector-effect marker-start marker-end marker-mid xmlns xmlns:xlink href xlink:href src".split(" "));

/** Copy only attributes already admitted while their source was inert. */
function copyAttributes(source: Element | null, target: Element): void {
  for (const attribute of Array.from(source?.attributes ?? [])) target.setAttribute(attribute.name, attribute.value);
}

/** Parse in a template's inert document; CSP precedes all active-frame style evaluation. */
export function renderedOutputDocument(html: string, anchor?: string): string {
  const template = document.createElement("template");
  template.innerHTML = html.replace(/<(\/?)(html|head|body)(?=[\s>])/gi, "<$1ge-review-$2");
  for (const element of Array.from(template.content.querySelectorAll("*"))) {
    if (!STATIC_TAGS.has(element.localName.toLowerCase())) {
      element.remove();
      continue;
    }
    for (const attribute of Array.from(element.attributes)) {
      const name = attribute.name.toLowerCase();
      const value = attribute.value.trim();
      if (!STATIC_ATTRIBUTES.has(name) && !name.startsWith("aria-") && !name.startsWith("data-")) {
        element.removeAttribute(attribute.name);
      } else if (["href", "xlink:href", "src"].includes(name)) {
        const raster = /^data:image\/(?:png|jpeg|gif|webp);base64,[a-z0-9+/=\s]+$/i.test(value);
        if (!(value.startsWith("#") && name !== "src") && !((element.localName === "img" || element.localName === "image") && raster)) element.removeAttribute(attribute.name);
        else if (element.localName === "a" && value.startsWith("#")) element.setAttribute(attribute.name, `about:srcdoc${value}`);
      }
    }
    if (element.localName === "button") element.setAttribute("type", "button");
  }
  const output = document.createElement("template");
  const inert = output.content.ownerDocument;
  const htmlElement = inert.createElement("html");
  const headElement = inert.createElement("head");
  const bodyElement = inert.createElement("body");
  output.content.append(htmlElement);
  htmlElement.append(headElement, bodyElement);
  const root = template.content.querySelector("ge-review-html");
  const head = (root ?? template.content).querySelector("ge-review-head");
  const body = (root ?? template.content).querySelector("ge-review-body");
  copyAttributes(root, htmlElement);
  copyAttributes(head, headElement);
  copyAttributes(body, bodyElement);
  const policy = inert.createElement("meta");
  policy.httpEquiv = "Content-Security-Policy";
  policy.content = "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src 'none'; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; navigate-to 'none'";
  headElement.prepend(policy);
  if (head) headElement.append(...Array.from(head.childNodes));
  bodyElement.append(...Array.from((body ?? root ?? template.content).childNodes).filter((node) => node !== head));
  if (anchor && Array.from(bodyElement.querySelectorAll("[id]")).some((element) => element.id === anchor)) {
    const jump = inert.createElement("a");
    jump.setAttribute("href", `about:srcdoc#${encodeURIComponent(anchor)}`);
    jump.textContent = "Jump to selected change";
    jump.setAttribute("style", "display:block;padding:12px;background:#fff;color:#111;font:14px sans-serif");
    bodyElement.prepend(jump);
  }
  return `<!doctype html>${htmlElement.outerHTML}`;
}
