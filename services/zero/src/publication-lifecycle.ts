import {dirname, join} from 'node:path';

export const FINGERPRINT_FILE = 'published.fingerprint';

export type ReplicaPlan = {remove: string[]; directory: string; marker: string; contents: string};
/** Plan the replica reset from the stored and current publication markers. */
export function planReplica(replica: string, recorded: string | undefined, current: string): ReplicaPlan | undefined {
  if (recorded === current) return undefined;
  const directory = dirname(replica);
  return {remove: [replica, replica + '-wal', replica + '-shm'], directory, marker: join(directory, FINGERPRINT_FILE), contents: current + '\n'};
}

export type StopOperations = {
  proxyShutdown(): void;
  closePublication(): Promise<void>;
  stopChildren(): Promise<void>;
  closeProxy(): void;
  closeConnector(): void;
  removeOperator(): Promise<unknown>;
  setExitCode(code: number): void;
};

/** Run shutdown at most once, preserving each synchronous and awaited step. */
export function createStopper(ops: StopOperations): {stop(code: number): Promise<void>; isStopping(): boolean} {
  let stopping = false;
  /** Run the configured cleanup in order and keep the first exit code. */
  async function stop(code: number): Promise<void> {
    if (stopping) return;
    stopping = true;
    ops.proxyShutdown();
    // Review finding shown invalid: postgres.end resolves and stopChildren waits on exits,
    // so the connector closes after these awaits without a try/finally.
    await ops.closePublication();
    await ops.stopChildren();
    ops.closeProxy();
    ops.closeConnector();
    await ops.removeOperator();
    ops.setExitCode(code);
  }
  /** Report whether cleanup has started. */
  function isStopping(): boolean {return stopping;}
  return {stop, isStopping};
}

/** Reconcile the replica before spawning unless shutdown has begun. */
export async function startReconciled<T>(isStopping: () => boolean, reconcile: () => Promise<T>, reconciled: (result: T) => void, spawn: () => void): Promise<void> {
  if (isStopping()) return;
  const result = await reconcile();
  reconciled(result);
  if (isStopping()) return;
  spawn();
}
