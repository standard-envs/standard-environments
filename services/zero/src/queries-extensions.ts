import type {CoreQueryHelpers, ValidatedQueryNamespaces} from './queries.ts';

/** Build the People, charge, compute usage and invitation queries with bound Zod validators; a hosted build may replace this file. */
export function createExtraQueries(helpers: CoreQueryHelpers) {
  const {defineValidatedQuery, viewerArgs, billingOrganizationArgs, usageMonthArgs, ownedBy, billingOwnedBy, ORGANIZATION_INVITATION_MS} = helpers;
  return {
    billingOrganizations: {
      // Review finding (a wrong browser clock shows or hides an invitation in either query), left as is: the server applies its own clock before it
      // sends a row, so a slow one shows nothing extra; a fast one hides it early, as it does a GitHub grant, and the API decides Accept.
      invitations: defineValidatedQuery(
        billingOrganizationArgs,
        /** One organization's open invitations, oldest first. */
        ({args}) => helpers.zql.billingOrganizationInvitations.where('organizationId', args.organizationId)
          .where('createdAt', '>', Date.now() - ORGANIZATION_INVITATION_MS)
          .orderBy('createdAt', 'asc').orderBy('invitationId', 'asc'),
        /** For its members alone, and never the internal one's. */
        (rows, ctx) => rows.whereExists('organization', /** Never the internal one. */ organization => organization.where('kind', '!=', 'internal')
          .whereExists('members', /** The viewer's own row. */ member => member.where('userId', ctx.userId))),
      ),
      received: defineValidatedQuery(
        viewerArgs,
        /** Open invitations, oldest first, each with its organization and sender's name. */
        () => helpers.zql.billingOrganizationInvitations
          .where('createdAt', '>', Date.now() - ORGANIZATION_INVITATION_MS).related('organization').related('inviter')
          .orderBy('createdAt', 'asc').orderBy('invitationId', 'asc'),
        /** Only those to the viewer's own email; a viewer with none matches no row, as no invitation's email is empty. */
        (rows, ctx) => rows.where('email', ctx.email ?? ''),
      ),
    },
    // The owner key is `people_owner`'s grant. A client has no keys and keeps the rows the server synced.
    people: {
      accounts: defineValidatedQuery(
        viewerArgs,
        /** Every account's People row, oldest first. */
        () => helpers.zql.peopleDirectory.orderBy('createdAt', 'asc').orderBy('userId', 'asc'),
        /** Kept when the viewer holds the owner key. */
        (rows, ctx) => ctx.keys ? rows.where('ownerKey', 'IN', ctx.keys) : rows,
      ),
      invitations: defineValidatedQuery(
        viewerArgs,
        /** The pending sign-up invitations, newest first. */
        () => helpers.zql.peopleInvitations.orderBy('createdAt', 'desc'),
        /** Kept when the viewer holds the owner key. */
        (rows, ctx) => ctx.keys ? rows.where('ownerKey', 'IN', ctx.keys) : rows,
      ),
      state: defineValidatedQuery(
        viewerArgs,
        /** The deletion-sync row. */
        () => helpers.zql.peopleDirectoryState,
        /** Kept when the viewer holds the owner key. */
        (rows, ctx) => ctx.keys ? rows.where('ownerKey', 'IN', ctx.keys) : rows,
      ),
    },
    // By account and current ownership, never by a key, so removing an owner takes the rows away as the change replicates.
    charges: {
      mine: defineValidatedQuery(
        viewerArgs,
        /** Charge totals, newest month first. */
        () => helpers.zql.computeChargeTotals
          .orderBy('month', 'desc').orderBy('organizationId', 'asc').orderBy('feature', 'asc'),
        /** The viewer's own. */
        (rows, ctx) => rows.where('userId', ctx.userId),
      ),
      organization: defineValidatedQuery(
        billingOrganizationArgs,
        /** A shared organization's totals by person. */
        ({args}) => helpers.zql.computeChargeTotals.where('organizationId', args.organizationId)
          .orderBy('month', 'desc').orderBy('userId', 'asc').orderBy('feature', 'asc'),
        /** For its owners. */
        (rows, ctx) => rows.whereExists('organization', ownedBy(ctx.userId)),
      ),
      balance: defineValidatedQuery(
        billingOrganizationArgs,
        /** A personal or shared organization's plan and balance. */
        ({args}) => helpers.zql.organizationBilling.where('organizationId', args.organizationId).one(),
        /** For its current owners. */
        (rows, ctx) => rows.whereExists('organization', billingOwnedBy(ctx.userId)),
      ),
      runs: defineValidatedQuery(
        helpers.chargeRunsArgs,
        /** A month's runs, newest first, within the requested page window: the viewer's own, or an organization's for its owners. */
        ({args, ctx}) => {
          let rows = helpers.zql.computeCharges.where('month', args.month);
          rows = args.organizationId === undefined
            ? rows.where('userId', ctx.userId)
            : rows.where('organizationId', args.organizationId).whereExists('organization', ownedBy(ctx.userId));
          if (args.userId !== undefined) rows = rows.where('userId', args.userId);
          if (args.feature !== undefined) rows = rows.where('feature', args.feature);
          // Review finding (add tie-breakers before the limit) shown invalid: Zero ends every sort with the rest of the primary key.
          return rows.orderBy('launchedAt', 'desc').orderBy('subjectId', 'asc').limit(args.limit);
        },
        /** The rule above depends on the organization asked for, which a policy is not given, so nothing is left to add. */
        rows => rows,
      ),
    },
    // Every row carries the owner key, so a dev or a revoked owner is sent none of the books.
    computeUsage: {
      index: defineValidatedQuery(
        viewerArgs,
        /** The month index and whether its backfill finished. */
        () => helpers.zql.computeUsageViewState,
        /** Kept when the viewer holds the owner key. */
        (rows, ctx) => ctx.keys ? rows.where('ownerKey', 'IN', ctx.keys) : rows,
      ),
      month: defineValidatedQuery(
        usageMonthArgs,
        /** One month's stored document, before markup. */
        ({args}) => helpers.zql.computeUsageMonthViews.where('month', args.month),
        /** Kept when the viewer holds the owner key. */
        (rows, ctx) => ctx.keys ? rows.where('ownerKey', 'IN', ctx.keys) : rows,
      ),
      markups: defineValidatedQuery(
        viewerArgs,
        /** Every markup row, future effective dates included. */
        () => helpers.zql.computeUsageMarkupViews,
        /** Kept when the viewer holds the owner key. */
        (rows, ctx) => ctx.keys ? rows.where('ownerKey', 'IN', ctx.keys) : rows,
      ),
      // Review finding (rule 12 cap) does not hold for either probe: `limit(1)` asks whether any
      // ask waits, which one row answers; it hides no row a viewer sees and never copies the queue.
      pendingMonths: defineValidatedQuery(
        usageMonthArgs,
        /** One waiting rewrite of the month's lines, if any. */
        ({args}) => helpers.zql.computeUsageMonthAsks.where('month', args.month).limit(1),
        /** Kept when the viewer holds the owner key. */
        (rows, ctx) => ctx.keys ? rows.where('ownerKey', 'IN', ctx.keys) : rows,
      ),
      pendingViews: defineValidatedQuery(
        usageMonthArgs,
        /** One waiting rebuild of the month's view, or of every month's. */
        ({args}) => helpers.zql.computeUsageViewAsks
          .where(({cmp, or}) => or(cmp('month', args.month), cmp('month', 'IS', null))).limit(1),
        /** Kept when the viewer holds the owner key. */
        (rows, ctx) => ctx.keys ? rows.where('ownerKey', 'IN', ctx.keys) : rows,
      ),
      attempts: defineValidatedQuery(
        helpers.usageAttemptsArgs,
        /** One user-month's attempts in REST's sort order, bounded to the requested page window. */
        ({args}) => {
          let rows = helpers.zql.computeUsageAttemptViews.where('month', args.month).where('userId', args.userId);
          if (args.organizationId !== undefined) rows = rows.where('organizationId', args.organizationId);
          if (args.feature !== undefined) rows = rows.where('feature', args.feature);
          if (args.sort === 'estimate') rows = rows.orderBy('hasEstimate', 'desc').orderBy('estimateCents', 'desc');
          else if (args.sort === 'billed') rows = rows.orderBy('hasBilled', 'desc').orderBy('billedCents', 'desc');
          else if (args.sort === 'outcome') rows = rows.orderBy('outcome', 'desc');
          return rows.orderBy('startedAtKey', 'desc').orderBy('attemptKey', 'asc').orderBy('attemptId', 'asc').limit(args.limit);
        },
        /** Kept when the viewer holds the owner key. */
        (rows, ctx) => ctx.keys ? rows.where('ownerKey', 'IN', ctx.keys) : rows,
      ),
    },
  } as const satisfies ValidatedQueryNamespaces;
}
