import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import { RouteStub } from "@/components/route-stub";
import * as identityStore from "@/lib/identity-store";

describe("RouteStub", /** The review route is refused for every identity. */ () => {
  beforeEach(/** Start as the identity that used to be allowed in. */ () => {
    identityStore.setIdentity(identityStore.PRESETS.admin);
  });

  it("does not tell a refused visitor to switch identity", /** Switching cannot unlock a row that is never shown (#2475). */ () => {
    render(<RouteStub href="/review" title="Review queue" summary="A future queue." />);
    expect(screen.queryByText(/Switch identity/)).not.toBeInTheDocument();
    expect(screen.queryByText(/this identity/)).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Not available" })).toBeInTheDocument();
    expect(screen.getByText(/hidden for every identity/)).toBeInTheDocument();
  });
});
