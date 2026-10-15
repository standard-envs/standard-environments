import { expect, it, vi } from "vitest";
import AgentsPage from "./page";

vi.mock("next/navigation", /** Replace navigation with an observable redirect stub. */ () => ({ redirect: vi.fn() }));
import { redirect } from "next/navigation";

it("keeps old catalog links working through the harness route", /** Check the legacy page dispatches to the harness library. */ () => {
  AgentsPage();
  expect(redirect).toHaveBeenCalledWith("/harnesses");
});
