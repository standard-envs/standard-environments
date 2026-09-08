import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { IdentityProvider, useIdentity } from "./identity";

function Consumer() {
  const { identity, isDevelopment, setRole, setCanReview } = useIdentity();
  return <><span>{identity.userId}:{identity.role}:{String(identity.canReview)}:{String(isDevelopment)}</span>
    <button onClick={() => { setRole("admin"); setCanReview(true); }}>Try changing role</button></>;
}

it("verified identity ignores dev localStorage and role mutation callbacks", () => {
  localStorage.setItem("ge.dev-identity", JSON.stringify({ userId: "dev-admin", role: "admin" }));
  render(<IdentityProvider initialIdentity={{ userId: "ge-alice", displayName: "Alice", role: "contributor", canReview: false }}><Consumer /></IdentityProvider>);
  fireEvent.click(screen.getByText("Try changing role"));
  expect(screen.getByText("ge-alice:contributor:false:false")).toBeInTheDocument();
});
