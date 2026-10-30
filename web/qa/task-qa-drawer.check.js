/** Run in the browser console with Task QA open and its selectors expanded at a narrow width. */
(() => {
  const workspace = document.querySelector('[data-aui-thread-root][data-compact="true"]');
  const selectors = workspace?.querySelector('aside[aria-label="Task QA controls"]');
  const composerSelector = 'textarea[aria-label="Message Task QA"]';
  const input = workspace?.querySelector(composerSelector);
  const action = Array.from(workspace?.querySelectorAll('button') ?? []).find(
    (button) => ['Send', 'Stop', 'Prepare proposal'].includes(button.textContent.trim()),
  );
  if (!workspace || !selectors || selectors.hidden || !input || !action) {
    throw new Error('Open Task QA at a narrow width, choose Show selection, and wait for it to load.');
  }
  const panel = workspace.getBoundingClientRect();
  const drawer = selectors.getBoundingClientRect();
  const textbox = input.getBoundingClientRect();
  const send = action.getBoundingClientRect();
  const checks = {
    drawerOverlays: getComputedStyle(selectors).position === 'absolute',
    drawerFullWidth: Math.abs(drawer.width - panel.width) <= 2,
    drawerBounded: drawer.height > 0 && drawer.height <= panel.height * 0.45 + 2,
    composerFullWidth: textbox.width >= panel.width * 0.8,
    inputInsidePanel: textbox.left >= panel.left && textbox.right <= panel.right,
    actionReachable: send.top >= panel.top && send.bottom <= Math.min(panel.bottom, innerHeight),
    drawerAboveInput: drawer.bottom <= textbox.top,
    oneComposer: workspace.querySelectorAll(composerSelector).length === 1,
  };
  const failed = Object.entries(checks).filter(([, passed]) => !passed).map(([name]) => name);
  if (failed.length) throw new Error(`Task QA drawer geometry failed: ${failed.join(', ')}`);
  return { checks, panel: panel.toJSON(), drawer: drawer.toJSON(), textbox: textbox.toJSON(), action: send.toJSON() };
})();
