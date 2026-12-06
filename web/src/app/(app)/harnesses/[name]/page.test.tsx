import { expect, it, vi } from "vitest";
import HarnessPage from "./page";

vi.mock("../source", /** Keep route tests independent of browser source requests. */ () => ({ HarnessSource: /** Supply the page's source component boundary. */ () => null }));

it.each([
  [undefined, undefined],
  ["original", "original"],
  ["adapter", "adapter"],
  ["unknown", undefined],
])("preserves explicit source view %s without manufacturing a default", /** Leave automatic source selection to settled catalog metadata. */ async (view, expected) => {
  const page = await HarnessPage({
    params: Promise.resolve({ name: "codex" }),
    searchParams: Promise.resolve({ view, revision: "a".repeat(40), path: "src/main.py" }),
  });
  expect(page.props.initialView).toBe(expected);
  expect(page.props.name).toBe("codex");
  expect(page.props.initialRevision).toBe("a".repeat(40));
  expect(page.props.initialPath).toBe("src/main.py");
});
