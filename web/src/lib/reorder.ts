/** The order with `id` moved to `toIndex`, clamped to the list; the same array when nothing moves. */
export function moveTo(order: readonly string[], id: string, toIndex: number): readonly string[] {
  const from = order.indexOf(id);
  const to = Math.max(0, Math.min(order.length - 1, toIndex));
  if (from < 0 || to === from) return order;
  const next = order.filter((other) => other !== id);
  next.splice(to, 0, id);
  return next;
}

/** The index `id` ends at when dropped before or after `targetId`; its own index when the target is absent. */
export function dropIndex(order: readonly string[], id: string, targetId: string, after: boolean): number {
  const from = order.indexOf(id);
  const target = order.indexOf(targetId);
  if (target < 0) return from;
  const slot = target + (after ? 1 : 0);
  return slot > from ? slot - 1 : slot;
}
