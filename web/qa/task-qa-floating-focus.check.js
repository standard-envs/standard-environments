/** Open floating Task QA on a finished answer, press Shift+Tab, then run through page evaluation. */
(() => {
  const drawer = document.querySelector('aside[role="dialog"]');
  const history = drawer?.querySelector('select[aria-label="Conversation history"]');
  const feedback = Array.from(drawer?.querySelectorAll('button') ?? []).filter(
    (button) => ['Useful', 'Needs work'].includes(button.textContent.trim()),
  );
  if (!history || feedback.length < 2) throw new Error('Open floating Task QA on a conversation with a finished answer first.');
  const active = document.activeElement;
  const box = active.getBoundingClientRect();
  const top = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
  const checks = {
    focusMovedInsideDrawer: active !== drawer && drawer.contains(active),
    focusNotCovered: active.contains(top),
    historyReadable: history.getBoundingClientRect().width >= 120,
    feedbackTall: feedback.every((button) => button.getBoundingClientRect().height >= 24),
  };
  const failed = Object.entries(checks).filter(([, passed]) => !passed).map(([name]) => name);
  if (failed.length) throw new Error(`Floating Task QA check failed: ${failed.join(', ')}`);
  return { checks, history: history.getBoundingClientRect().width, feedback: feedback.map((button) => button.getBoundingClientRect().height) };
})();
