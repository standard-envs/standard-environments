import type {ChildProcess} from 'node:child_process';

/** Await every child exit before its caller removes shared sockets or SQLite storage. */
export async function stopChildren(children: readonly ChildProcess[], graceMs = 10000): Promise<void> {
  const exits = children.map(child => child.exitCode !== null || child.signalCode !== null || !child.pid
    ? Promise.resolve() : new Promise<void>(resolve => child.once('exit', () => resolve())));
  for (const child of children) child.kill('SIGTERM');
  const force = setTimeout(() => {for (const child of children) child.kill('SIGKILL');}, graceMs).unref();
  try {await Promise.all(exits);} finally {clearTimeout(force);}
}
