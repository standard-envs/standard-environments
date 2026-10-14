import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { Bars } from "./observability-charts";

afterEach(cleanup);

const label = "Model · Harness version · high reasoning";

it("keeps static bars out of button navigation while retaining keyboard access to full labels", async () => {
  const user = userEvent.setup();
  render(<><Bars rows={[{ label, value: 2 }]} /><button>Next control</button></>);

  const row = screen.getByRole("group", { name: `${label} 2` });
  expect(within(row).queryByRole("button")).not.toBeInTheDocument();
  expect(row).not.toHaveAttribute("tabindex");
  await user.tab();
  const tooltip = within(row).getByRole("tooltip");
  expect(document.activeElement).toHaveAttribute("aria-describedby", tooltip.id);
  expect(tooltip).toHaveTextContent(label);
  expect(tooltip).toHaveClass("group-focus-within:block");
  await user.tab();
  expect(screen.getByRole("button", { name: "Next control" })).toHaveFocus();
});

it("keeps selectable bars as a single keyboard stop with working Enter and Space actions", async () => {
  const user = userEvent.setup();
  const onSelect = vi.fn();
  render(<><Bars rows={[{ label, value: 2 }]} onSelect={onSelect} /><button>Next control</button></>);

  const row = screen.getByRole("button", { name: `${label} 2` });
  expect(row.querySelector("[tabindex]")).not.toBeInTheDocument();
  await user.tab();
  expect(row).toHaveFocus();
  expect(row).toHaveClass("group");
  expect(within(row).getByRole("tooltip")).toHaveClass("group-focus-within:block");
  expect(within(row).getByRole("tooltip")).toHaveTextContent(label);
  await user.keyboard("{Enter}");
  await user.keyboard(" ");
  expect(onSelect).toHaveBeenCalledTimes(2);
  expect(onSelect).toHaveBeenNthCalledWith(1, label);
  expect(onSelect).toHaveBeenNthCalledWith(2, label);
  await user.tab();
  expect(screen.getByRole("button", { name: "Next control" })).toHaveFocus();
});
