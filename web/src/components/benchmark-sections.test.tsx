import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { BenchmarkSections, BenchmarkSectionSwitch } from "./benchmark-sections";

afterEach(cleanup);

it.each([
  ["page links", "link", <BenchmarkSections key="nav" current="library" />],
  ["in-place switch", "button", <BenchmarkSectionSwitch key="switch" current="library" onChange={vi.fn()} />],
])("draws the section %s bold sans 13px, picked or not", (_name, role, sections) => {
  render(sections);
  const picked = screen.getByRole(role, { name: "Library" });
  const idle = screen.getByRole(role, { name: "Community" });
  for (const item of [picked, idle]) {
    expect(item).toHaveClass("font-sans", "text-[13px]", "font-bold");
    expect(item).not.toHaveClass("font-mono");
  }
  expect(picked).toHaveClass("bg-accent-dim", "text-accent");
  expect(idle).toHaveClass("text-muted");
});
