import { expect, it, vi } from "vitest";

import { renderedOutputDocument } from "./rendered-output";

it("preserves static visuals, tables, inline CSS and native fragment anchors", () => {
  const result = renderedOutputDocument('<style>p{color:red}</style><h1 id="change-1">Title</h1><svg><path d="M0 0L1 1"/></svg><table><tr><td>Data</td></tr></table><button>Start</button><img src="data:image/png;base64,aGVsbG8=">', "change-1");
  const doc = new DOMParser().parseFromString(result, "text/html");
  expect(doc.querySelector("svg path")).not.toBeNull();
  expect(doc.querySelector("table td")?.textContent).toBe("Data");
  expect(doc.querySelector("button")?.getAttribute("type")).toBe("button");
  expect(doc.querySelector("img")?.getAttribute("src")).toBe("data:image/png;base64,aGVsbG8=");
  expect(doc.querySelector("a")?.getAttribute("href")).toBe("about:srcdoc#change-1");
  expect(doc.querySelector("style")?.textContent).toContain("color:red");
});

it("removes executable HTML/SVG, navigation, forms and network attributes under a deny CSP", () => {
  const result = renderedOutputDocument('<base href="https://evil.test"><meta http-equiv="refresh" content="0;url=https://evil.test"><script>alert(1)</script><iframe src="https://evil.test"></iframe><form action="https://evil.test"><input></form><svg onload="alert(1)"><foreignObject><script>x</script></foreignObject><animate attributeName="href" values="https://evil.test"/><a xlink:href="javascript:alert(1)">bad</a></svg><a href="https://evil.test" ping="https://evil.test" target="_top">bad</a><img src="https://evil.test" srcset="https://evil.test 2x" onerror="alert(1)">');
  const doc = new DOMParser().parseFromString(result, "text/html");
  expect(doc.querySelector("script,iframe,form,input,base,foreignObject,animate")).toBeNull();
  expect(doc.querySelector("[onload],[onerror],[srcset],[ping],[target],[href],[src],[xlink\\:href]")).toBeNull();
  expect(doc.head.firstElementChild?.getAttribute("http-equiv")).toBe("Content-Security-Policy");
  expect(doc.head.firstElementChild?.getAttribute("content")).toContain("script-src 'none'");
  expect(doc.querySelectorAll("meta")).toHaveLength(1);
});


it("parses hostile resource markup only inside an inert template and preserves document styling", () => {
  const parser = vi.spyOn(DOMParser.prototype, "parseFromString").mockImplementation(() => { throw new Error("Resource-capable parser must not receive untrusted markup"); });
  let result: string;
  try {
    result = renderedOutputDocument('<html class="theme" lang="en"><head><style>@import "https://evil.test/font.css";body{background:url(https://evil.test/track)}</style></head><body class="article"><img src="https://evil.test/pixel"><iframe src="https://evil.test/frame"></iframe><p>Copy</p></body></html>');
    expect(parser).not.toHaveBeenCalled();
  } finally { parser.mockRestore(); }
  const doc = new DOMParser().parseFromString(result!, "text/html");
  expect(doc.documentElement.className).toBe("theme");
  expect(doc.body.className).toBe("article");
  expect(doc.body.textContent).toBe("Copy");
  expect(doc.querySelector("img")?.getAttribute("src")).toBeNull();
  expect(doc.querySelector("iframe")).toBeNull();
  expect(doc.head.firstElementChild?.getAttribute("http-equiv")).toBe("Content-Security-Policy");
});
