import { render } from "@testing-library/react";
import { expect, it } from "vitest";
import { SourceCode } from "./source-code";

it("preserves Python source and multiline strings without interpreting HTML",
  /** Verify Python highlighting escapes HTML and retains multiline strings. */
  () => {
    const content =
      'value = """first\n<script>alert(1)</script>\nlast"""\nprint(value)\n';
    const { container } = render(<SourceCode content={content} path="main.py" />);
    expect(container.querySelector("code")?.textContent).toBe(content);
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector(".hljs-string")?.textContent).toContain(
      "first\n<script>",
    );
    expect(container.querySelector("#L5")).not.toBeNull();
  },
);

it("renders unrecognized source extensions as plain text",
  /** Verify unknown extensions render markup as literal source text. */
  () => {
    const content = "<img src=x onerror=alert(1)>";
    const { container } = render(
      <SourceCode content={content} path="README.custom" />,
    );
    expect(container.querySelector("code")?.textContent).toBe(content);
    expect(container.querySelector("img")).toBeNull();
  },
);

it("renders shell scripts with shell syntax and preserves indentation",
  /** Verify shell tokens receive highlighting without changing source bytes. */
  () => {
    const content = '#!/bin/sh\nif [ -n "$HOME" ]; then\n  echo "$HOME"\nfi\n';
    const { container } = render(
      <SourceCode content={content} path="setup.sh" />,
    );
    expect(container.querySelector("code")?.textContent).toBe(content);
    expect(container.querySelector(".hljs-keyword")?.textContent).toBe("if");
    expect(container.querySelector(".hljs-variable")).not.toBeNull();
  },
);

it.each(["main.py", "README.custom"])("bounds newline-heavy previews in %s",
  /** Verify both renderers cap line anchors and disclose preview truncation. */
  (path) => {
    const content = "\n".repeat(2000) + "hidden tail";
    const { container, getByRole } = render(<SourceCode content={content} path={path} />);
    expect(container.querySelectorAll('a[href^="#L"]')).toHaveLength(2000);
    expect(container.querySelector("#L2000")).not.toBeNull();
    expect(container.querySelector("#L2001")).toBeNull();
    expect(container.querySelector("code")?.textContent).not.toContain("hidden tail");
    expect(getByRole("status")).toHaveTextContent(
      "Preview limited to the first 2,000 lines. Use Raw / download for the full file.",
    );
  },
);
