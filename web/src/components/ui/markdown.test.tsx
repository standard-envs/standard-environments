import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { Markdown } from "./markdown";

it("can resolve a relative document link onto an in-page output", () => {
  render(
    <Markdown resolveHref={(href) => (href === "answer.md" ? "#retained" : href)}>
      Completed the analysis in [answer.md](answer.md).
    </Markdown>,
  );

  const link = screen.getByRole("link", { name: "answer.md" });
  expect(link).toHaveAttribute("href", "#retained");
  expect(link).not.toHaveAttribute("target");
});
