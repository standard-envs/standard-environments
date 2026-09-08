# demo-computer

A local computer-use canary: navigate to the browser page, click its button,
and report the random confirmation code. The verifier compares the final answer
against the completed browser window title. This checks browser interaction and
vision/model routing; it does not exercise MCP or establish benchmark quality.

The desktop image and verifier are adapted from Harbor's
`examples/tasks/computer-1-click-calibration` at revision
`72b1ef55bd6bc82e03989b8b033f8cfccb4cb6ca`. The page is reduced to one button;
the original multi-stage calibration benchmark is unchanged.
