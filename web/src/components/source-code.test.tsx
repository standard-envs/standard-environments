import { render } from "@testing-library/react";
import { expect, it } from "vitest";
import { SourceCode } from "./source-code";

it("preserves Python source and multiline strings without interpreting HTML", () => {
  const content =
    'value = """first\n<script>alert(1)</script>\nlast"""\nprint(value)\n';
  const { container } = render(<SourceCode content={content} path="main.py" />);
  expect(container.querySelector("code")?.textContent).toBe(content);
  expect(container.querySelector("script")).toBeNull();
  expect(container.querySelector(".hljs-string")?.textContent).toContain(
    "first\n<script>",
  );
  expect(container.querySelector("#L5")).not.toBeNull();
});

it("renders unrecognized source extensions as plain text", () => {
  const content = "<img src=x onerror=alert(1)>";
  const { container } = render(
    <SourceCode content={content} path="README.custom" />,
  );
  expect(container.querySelector("code")?.textContent).toBe(content);
  expect(container.querySelector("img")).toBeNull();
});

it("renders shell scripts with shell syntax and preserves indentation", () => {
  const content = '#!/bin/sh\nif [ -n "$HOME" ]; then\n  echo "$HOME"\nfi\n';
  const { container } = render(
    <SourceCode content={content} path="setup.sh" />,
  );
  expect(container.querySelector("code")?.textContent).toBe(content);
  expect(container.querySelector(".hljs-keyword")?.textContent).toBe("if");
  expect(container.querySelector(".hljs-variable")).not.toBeNull();
});
