/** Attempt every proof cleanup step and retain all failures. */
export async function cleanup(steps: readonly (() => void | Promise<void>)[]): Promise<void> {
  const errors: unknown[] = [];
  for (const step of steps) {
    try {await step();} catch (error) {errors.push(error);}
  }
  if (errors.length) throw new AggregateError(errors, 'Proof cleanup failed');
}
