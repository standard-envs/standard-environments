/** On run setup, a team seat or the benchmark launcher, pick a harness, then run in the browser console. */
(() => {
  const selects = Array.from(document.querySelectorAll('select')).filter(
    (select) => /^target-\d+-(route|model)$/.test(select.id) && select.getBoundingClientRect().width > 0,
  );
  if (!selects.length) throw new Error('Pick a harness whose card shows a route or model select first.');
  const edges = selects.map((select) => {
    let card = select.parentElement;
    while (card && !parseFloat(getComputedStyle(card).borderRightWidth)) card = card.parentElement;
    return {
      id: select.id,
      select: Math.round(select.getBoundingClientRect().right),
      card: Math.round(card ? card.getBoundingClientRect().right : innerWidth),
    };
  });
  const past = edges.filter((edge) => edge.select > edge.card);
  if (past.length) {
    const list = past.map((edge) => `${edge.id} ends at ${edge.select}, its card at ${edge.card}`).join('; ');
    throw new Error(`Agent selects run past their card at ${innerWidth}px: ${list}`);
  }
  return { width: innerWidth, edges };
})();
