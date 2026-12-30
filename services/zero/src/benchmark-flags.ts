/** Closed set of stored custom benchmark visibility states. */
export type BenchmarkVisibility = 'private' | 'public';

/** Closed set of caller roles accepted by `benchmarkFlags`. */
export type BenchmarkViewerRole = 'public' | 'lab' | 'contributor' | 'admin' | 'dev';

/** Starts the key a shared organization's members and its private rows hold (`MEMBER_KEY` in `run_visibility.py`). */
export const MEMBER_KEY = 'org_member:';

/** The keys that open a benchmark's Run scores answers, beside a member key: the viewer's or operators' own, and its share (`benchmark_audiences`). */
export const roundKeys = (userId: string, benchmarkId: string) =>
  ({own: [`user:${userId}`, 'audience:evidence'], share: `bench:${benchmarkId}`});

/** Input fields needed to compute a benchmark's viewer-scoped capability flags. */
export interface BenchmarkFlagInput {
  readonly ownerId: string;
  readonly visibility: BenchmarkVisibility;
  readonly archivedAt: number | null | undefined;
  readonly deletionStartedAt: number | null | undefined;
  readonly viewerUserId: string;
  readonly viewerRole: BenchmarkViewerRole;
  readonly shareCanEdit: boolean;
  /** Whether the viewer is in the benchmark's shared organization. */
  readonly member: boolean;
}

/** Derived capability and lock flags matching `custom_benchmark_reads.benchmark_read`. */
export interface BenchmarkFlags {
  readonly canEdit: boolean;
  readonly canShare: boolean;
  readonly canLaunch: boolean;
  readonly canPublish: boolean;
  readonly locked: boolean;
}

/** Check whether a caller role carries admin-wide benchmark capabilities. */
export function isAdminRole(role: string): boolean {
  return role === 'admin' || role === 'dev';
}

/** Derive caller edit/share/launch/publish/lock flags from replicated benchmark state. */
export function benchmarkFlags(input: BenchmarkFlagInput): BenchmarkFlags {
  const isAdmin = isAdminRole(input.viewerRole);
  const canContribute = isAdmin || input.viewerRole === 'contributor';
  const canShare = isAdmin || input.ownerId === input.viewerUserId;
  const live =
    (input.archivedAt === null || input.archivedAt === undefined) &&
    (input.deletionStartedAt === null || input.deletionStartedAt === undefined);
  const published = input.visibility === 'public';
  const canEdit = canContribute && live && (canShare || input.shareCanEdit);
  return {
    canEdit,
    canShare,
    canLaunch: live && (canShare || canEdit || input.member || published),
    canPublish: isAdmin && (live || published),
    locked: published && !isAdmin,
  };
}
