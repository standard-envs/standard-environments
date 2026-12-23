# Browser acceptance checks

These checks run against the actual app in a browser console or a browser automation tool's page-evaluation API; Vitest/jsdom does not execute them.

## Task QA drawer

Open a saved Task QA conversation at a 390 × 844 viewport, choose **Show selection**, and run the contents of `task-qa-drawer.check.js` in the console. It throws if the drawer loses its overlay positioning or bounds, the composer becomes narrow, Send moves outside the visible panel, or a second composer appears. It reads layout only and sends no request.

Repeat after layout changes. The focused jsdom suite covers selection, focus and draft persistence separately.

## Agent picker width

On run setup, a team seat and the benchmark launcher, pick a harness whose card shows a route or model select, with a saved sign-in whose name is long. Run `agent-picker-width.check.js` in the console at 390 × 844 on all three, and at 1440 × 900 on run setup. It throws if a select ends right of its card. It reads layout only and sends no request.

jsdom has no layout, so CI does not run this check. Repeat it after changes to the picker cards.

## Judge list width

On campaign start with a benchmark picked, run setup, the team planner, round completion and the grading retry, pick a judge and a judge model with a long name. Run `judge-list-width.check.js` in the console at 390 × 844 and 1440 × 900. It throws if a judge list, or campaign start's benchmark list, ends right of its column. It reads layout only and sends no request.

jsdom has no layout, so CI does not run this check. Repeat it after changes to `JudgeControls` or a form that holds it.
