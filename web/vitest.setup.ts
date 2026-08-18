import "@testing-library/jest-dom/vitest";

import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

// Testing Library does not auto-clean without globals; unmounting between
// tests keeps `screen` queries from matching a previous test's tree.
afterEach(() => {
  cleanup();
});
