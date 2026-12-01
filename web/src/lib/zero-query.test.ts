import { expect, it } from "vitest";

import { zeroQueryStatus } from "./zero-query";

it("reports a loading state while the first Zero answer is on its way", /** The initial wait is loading. */ () => {
  const status = zeroQueryStatus(false, {
    isPending: true,
    isLoading: false,
    isError: false,
    error: null,
  }, true);
  expect(status).toMatchObject({ isPending: true, isLoading: true });
});
