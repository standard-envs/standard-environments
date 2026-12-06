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

type StopStep = 'proxy-shutdown' | 'listener' | 'children' | 'proxy-close' | 'connector-close' | 'operator' | 'exit';

/** Return the launcher's shutdown actions in their execution order. */
export function planStop(): StopStep[] {
  return ['proxy-shutdown', 'listener', 'children', 'proxy-close', 'connector-close', 'operator', 'exit'];
}

/** Run the shutdown plan at most once, preserving each synchronous and awaited step. */
export function createStopper(ops: StopOperations): {stop(code: number): Promise<void>; isStopping(): boolean} {
  let stopping = false;
  /** Run the configured cleanup in order and keep the first exit code. */
  async function stop(code: number): Promise<void> {
    if (stopping) return;
    stopping = true;
    for (const step of planStop()) {
      switch (step) {
        case 'proxy-shutdown': ops.proxyShutdown(); break;
        // Review finding shown invalid: postgres.end resolves and stopChildren waits on exits,
        // so the connector closes after these awaits without a try/finally.
        case 'listener': await ops.closePublication(); break;
        case 'children': await ops.stopChildren(); break;
        case 'proxy-close': ops.closeProxy(); break;
        case 'connector-close': ops.closeConnector(); break;
        case 'operator': await ops.removeOperator(); break;
        case 'exit': ops.setExitCode(code); break;
      }
    }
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
