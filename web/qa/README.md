# Browser acceptance checks

These checks run against the actual app in a browser console or a browser automation tool's page-evaluation API; Vitest/jsdom does not execute them.

## Task QA drawer

Open a saved Task QA conversation at a 390 × 844 viewport, choose **Edit selection**, and run the contents of `task-qa-drawer.check.js` in the console. It throws if the drawer loses its overlay positioning or bounds, the composer becomes narrow, Send moves outside the visible panel, or a second composer appears. It reads layout only and sends no request.

Repeat after layout changes. The focused jsdom suite covers selection, focus and draft persistence separately.
