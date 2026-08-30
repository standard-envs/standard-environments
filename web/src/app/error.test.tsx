import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

import ErrorBoundary from "./error";
import GlobalError from "./global-error";

const failure = Object.assign(new Error("private failure detail"), {
  digest: "digest-123",
});

it("offers an accessible retry without exposing exception detail", async () => {
  const reset = vi.fn();
  const user = userEvent.setup();
  render(<ErrorBoundary error={failure} reset={reset} />);

  expect(screen.getByRole("alert")).toHaveTextContent("Something went wrong");
  expect(screen.queryByText("private failure detail")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Try again" }));
  expect(reset).toHaveBeenCalledOnce();
});

it("keeps the global fallback inside an html and body document", () => {
  const fallback = GlobalError({ error: failure, reset: vi.fn() });

  expect(fallback.type).toBe("html");
  expect(fallback.props.children.type).toBe("body");
});
