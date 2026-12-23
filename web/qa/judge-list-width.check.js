/** On a page with judge lists, or campaign start with a benchmark picked, run in the browser console. */
(() => {
  const lists = Array.from(
    document.querySelectorAll('[aria-label="Judge configuration"] select, [aria-label="Start A Campaign"] > fieldset label select'),
  ).filter((select) => select.getBoundingClientRect().width > 0);
  if (!lists.length) throw new Error('Open a page that shows the judge lists first.');
  // One list's right edge against the column that holds its label.
  const edges = lists.map((select) => {
    const label = select.closest('label');
    let box = label.parentElement;
    while (getComputedStyle(box).display === 'contents') box = box.parentElement;
    const style = getComputedStyle(box);
    const inner = box.getBoundingClientRect().right - parseFloat(style.paddingRight) - parseFloat(style.borderRightWidth);
    return {
      list: label.firstChild.textContent.trim(),
      picked: select.selectedOptions[0]?.textContent ?? '',
      select: Math.round(select.getBoundingClientRect().right),
      column: Math.round(Math.min(inner, label.getBoundingClientRect().right)),
    };
  });
  const past = edges.filter((edge) => edge.select > edge.column);
  if (past.length) {
    const list = past.map((edge) => `${edge.list} ends at ${edge.select}, its column at ${edge.column}`).join('; ');
    throw new Error(`Lists run past their column at ${innerWidth}px: ${list}`);
  }
  return { width: innerWidth, edges };
})();
