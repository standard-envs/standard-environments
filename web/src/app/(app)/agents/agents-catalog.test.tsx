import { expect, it, vi } from "vitest";
import AgentsPage from "./page";

vi.mock("next/navigation", () => ({ redirect: vi.fn() }));
import { redirect } from "next/navigation";

it("keeps old catalog links working through the harness route", () => {
  AgentsPage();
  expect(redirect).toHaveBeenCalledWith("/harnesses");
});
