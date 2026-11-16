import { act, fireEvent, render, screen } from "@testing-library/react";
import { DocsProvider, useDocs } from "./docs-context";
import type { DocsTargetKey } from "./docs-targets";

/** One button that asks the docs provider to reveal a target. */
function RevealButton({ target }: { target: DocsTargetKey }) {
  const docs = useDocs();
  return <button onClick={/** Reveal the target in the app. */ () => docs.showInApp(target)}>Reveal in app</button>;
}

/** Reveal a target in the page already rendered, as the reader's Show in app does, and let a tab switch settle. */
export async function revealInApp(target: DocsTargetKey) {
  render(<DocsProvider><RevealButton target={target} /></DocsProvider>);
  await act(/** Click Reveal in app. */ async () => { fireEvent.click(screen.getByText("Reveal in app")); });
}
