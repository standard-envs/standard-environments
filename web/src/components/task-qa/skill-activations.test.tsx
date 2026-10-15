import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { qaRequest } from "@/data/task-qa-client";
import { SkillActivations } from "./skill-activations";

vi.mock("@/data/task-qa-client", () => ({ qaRequest: vi.fn() }));

it("resets a stale private revision without fetching its source conversation", async () => {
  let reset = false;
  vi.mocked(qaRequest).mockImplementation(async (path, method) => {
    if (method === "POST") {
      reset = true;
      return { saved: true };
    }
    return reset
      ? []
      : [
          {
            target_key: "plugin:run-analysis",
            refinement_id: "private-revision",
            compatible: false,
          },
        ];
  });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <SkillActivations />
    </QueryClientProvider>,
  );
  expect(
    await screen.findByText(/plugin updated; shipped skill is in use/),
  ).toBeInTheDocument();
  await userEvent.click(
    screen.getByRole("button", { name: "Reset to shipped skill" }),
  );
  await waitFor(() =>
    expect(screen.getByText("No active revisions.")).toBeInTheDocument(),
  );
  expect(qaRequest).toHaveBeenCalledWith("/skill-activations/reset", "POST", {
    target_key: "plugin:run-analysis",
    expected_active_id: "private-revision",
  });
  expect(
    vi
      .mocked(qaRequest)
      .mock.calls.every(([path]) => path.startsWith("/skill-activations")),
  ).toBe(true);
});
