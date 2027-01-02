import { render } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import hljs from "highlight.js/lib/core";
import { SourceCode } from "./source-code";

it("gives the named source scroller a keyboard stop", () => {
  const { getByRole } = render(<SourceCode content="first line" path="tests/run.py" />);
  expect(getByRole("region", { name: "Source of tests/run.py" })).toHaveAttribute("tabindex", "0");
});

it("keeps the sticky gutter on the source panel surface", () => {
  const { getByText } = render(<SourceCode content="first" path="example.txt" />);
  expect(getByText("1").parentElement).toHaveClass("sticky", "bg-panel", "border-r", "border-border");
});

it("shows line numbers without keyboard stops or fragment IDs in either preview", () => {
  const { container, getAllByText } = render(
    <>
      <SourceCode content={"first\nsecond"} path="example.txt" />
      <SourceCode content={"const a = 1;\nconst b = 2;"} path="example.js" />
    </>,
  );

  expect(getAllByText("2", { selector: '[aria-hidden="true"] > *' })).toHaveLength(2);
  expect(container.querySelector('[aria-hidden="true"] :is(a, button, [tabindex], [id])')).toBeNull();
});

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
    expect(container.querySelector('[aria-hidden="true"] > :last-child')).toHaveTextContent(/^5$/);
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

it.each(["constructor", "toString", "__proto__"])("renders prototype-like extension %s as plain text",
  /** A prototype property cannot become a language grammar. */
  (extension) => {
    const content = "<img src=x onerror=alert(1)>";
    const { container } = render(<SourceCode content={content} path={`file.${extension}`} />);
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
  /** Verify both renderers cap line numbers and disclose preview truncation. */
  (path) => {
    const content = "\n".repeat(2000) + "hidden tail";
    const { container, getByRole } = render(<SourceCode content={content} path={path} />);
    const numbers = container.querySelectorAll('[aria-hidden="true"] > *');
    expect(numbers).toHaveLength(2000);
    expect(numbers[1999]).toHaveTextContent(/^2000$/);
    expect(container.querySelector("code")?.textContent).not.toContain("hidden tail");
    expect(getByRole("status")).toHaveTextContent(
      "Preview limited to the first 2,000 lines. Use Raw / download for the full file.",
    );
  },
);


it.each(["main.js", "README.custom"])("bounds a single long line before highlighting in %s",
  /** Bound both highlighted and plain text previews without processing the hidden tail. */
  (path) => {
    const content = "a".repeat(100_001) + "hidden tail";
    const highlight = vi.spyOn(hljs, "highlight");
    try {
      const { container, getByRole } = render(<SourceCode content={content} path={path} />);
      expect(container.querySelector("code")?.textContent).toHaveLength(10_000);
      expect(container.querySelector("code")?.textContent).toBe(content.slice(0, 10_000));
      expect(container.querySelectorAll('[aria-hidden="true"] > *')).toHaveLength(1);
      expect(getByRole("status")).toHaveTextContent("10,000 characters");
      if (path.endsWith(".js")) {
        expect(highlight).toHaveBeenCalledWith(content.slice(0, 10_000), expect.any(Object));
      } else {
        expect(highlight).not.toHaveBeenCalled();
      }
    } finally {
      highlight.mockRestore();
    }
  },
);
