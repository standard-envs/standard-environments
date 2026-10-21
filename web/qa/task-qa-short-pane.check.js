/** Shrink Task QA, scroll its conversation column to the bottom, then run in the browser console. */
(() => {
  const input = document.querySelector('textarea[aria-label="Message Task QA"]');
  const footer = input?.closest('footer');
  const column = footer?.parentElement;
  const action = Array.from(footer?.querySelectorAll('button') ?? []).find(
    (button) => ['Send', 'Stop', 'Prepare proposal'].includes(button.textContent.trim()) && button.getBoundingClientRect().height > 0,
  );
  if (!column || !action) throw new Error('Open a saved Task QA conversation before checking its short-pane layout.');
  const pane = column.getBoundingClientRect();
  const control = action.getBoundingClientRect();
  const transcript = footer.previousElementSibling;
  const maxScroll = column.scrollHeight - column.clientHeight;
  const checks = {
    overflowingColumn: maxScroll > 0,
    scrolledToBottom: column.scrollTop > 0 && Math.abs(column.scrollTop - maxScroll) <= 1,
    outerVerticalFallback: ['auto', 'scroll'].includes(getComputedStyle(column).overflowY),
    actionReachable: control.top >= pane.top && control.bottom <= Math.min(pane.bottom, innerHeight),
    independentTranscriptScroll: transcript && ['auto', 'scroll'].includes(getComputedStyle(transcript).overflowY),
  };
  const failed = Object.entries(checks).filter(([, passed]) => !passed).map(([name]) => name);
  if (failed.length) throw new Error(`Task QA short-pane geometry failed: ${failed.join(', ')}`);
  return { checks, pane: pane.toJSON(), action: control.toJSON(), clientHeight: column.clientHeight, contentHeight: column.scrollHeight, scrollTop: column.scrollTop, maxScroll };
})();
