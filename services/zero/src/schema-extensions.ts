import {boolean, json, number, relationships, string, table} from '@rocicorp/zero';
import type {CoreSchemaTables} from './schema.ts';

// The owner's People rows. Email and links stay off `users`, which `people.names` sends whole.
const peopleDirectory = table('peopleDirectory').from('people_directory_rows').columns({
  userId: string().from('user_id'), displayName: string().from('display_name').optional(),
  email: string().optional(), githubUsername: string().from('github_username').optional(),
  linkedinUrl: string().from('linkedin_url').optional(), websiteUrl: string().from('website_url').optional(),
  role: string(), isActive: boolean().from('is_active'), createdAt: number().from('created_at'),
  hasIdentity: boolean().from('has_identity'), ownerKey: string().from('owner_key'),
}).primaryKey('userId');
const peopleInvitations = table('peopleInvitations').from('people_invitations').columns({
  invitationId: string().from('invitation_id'), email: string(), state: string(),
  expiresAt: number().from('expires_at'), createdAt: number().from('created_at'),
  ownerKey: string().from('owner_key'),
}).primaryKey('invitationId');
const peopleDirectoryState = table('peopleDirectoryState').from('people_directory_state').columns({
  stateId: string().from('state_id'), checkedAt: number().from('checked_at').optional(),
  intervalSeconds: number().from('interval_seconds'), configured: boolean(),
  invitationsAt: number().from('invitations_at').optional(), ownerKey: string().from('owner_key'),
}).primaryKey('stateId');
// The owner's stored compute usage books: the month index, each month's document before markup, and
// the markup rows; the two ask queues are read only to say whether a month's rebuild still waits.
const computeUsageViewState = table('computeUsageViewState').from('compute_usage_view_state').columns({
  id: string(), ready: boolean(), monthIndex: json().from('month_index'), ownerKey: string().from('owner_key'),
}).primaryKey('id');
const computeUsageMonthViews = table('computeUsageMonthViews').from('compute_usage_month_views').columns({
  month: string(), document: json(), ownerKey: string().from('owner_key'),
}).primaryKey('month');
const computeUsageMarkupViews = table('computeUsageMarkupViews').from('compute_usage_markup_views').columns({
  markupId: string().from('markup_id'), multiplier: string(), effectiveFrom: string().from('effective_from'),
  ownerKey: string().from('owner_key'),
}).primaryKey('markupId');
const computeUsageMonthAsks = table('computeUsageMonthAsks').from('compute_usage_month_asks').columns({
  askId: number().from('ask_id'), month: string(), ownerKey: string().from('owner_key'),
}).primaryKey('askId');
const computeUsageViewAsks = table('computeUsageViewAsks').from('compute_usage_view_asks').columns({
  askId: number().from('ask_id'), month: string().optional(), ownerKey: string().from('owner_key'),
}).primaryKey('askId');
const computeUsageAttemptViews = table('computeUsageAttemptViews').from('compute_usage_attempt_views').columns({
  attemptId: string().from('attempt_id'), month: string(), userId: string().from('user_id'), feature: string(),
  organizationId: string().from('organization_id').optional(),
  startedAtKey: string().from('started_at_key'), attemptKey: string().from('attempt_key'),
  hasEstimate: boolean().from('has_estimate'), estimateCents: number().from('estimate_cents'),
  hasBilled: boolean().from('has_billed'), billedCents: number().from('billed_cents'),
  outcome: string(), document: json(), ownerKey: string().from('owner_key'),
}).primaryKey('attemptId');
// What accounts are charged, the only usage rows they are sent: never what a run cost us, the markup or its machine (ADR-0020).
const computeChargeTotals = table('computeChargeTotals').from('compute_charge_totals').columns({
  month: string(), organizationId: string().from('organization_id'), userId: string().from('user_id'), feature: string(),
  chargeCents: number().from('charge_cents'), runs: number(), running: number(),
}).primaryKey('month', 'organizationId', 'userId', 'feature');
const computeCharges = table('computeCharges').from('compute_charges').columns({
  month: string(), organizationId: string().from('organization_id'), userId: string().from('user_id'), feature: string(),
  subjectKind: string().from('subject_kind'), subjectId: string().from('subject_id'), launchedAt: number().from('launched_at'),
  chargeCents: number().from('charge_cents'), state: string(),
}).primaryKey('month', 'organizationId', 'userId', 'feature', 'subjectKind', 'subjectId');
// One pending invitation and who sent it. Its email goes to the organization's members and the account that holds it.
const billingOrganizationInvitations = table('billingOrganizationInvitations').from('organization_invitations').columns({
  invitationId: string().from('invitation_id'), organizationId: string().from('organization_id'),
  email: string(), role: string(), invitedBy: string().from('invited_by'), createdAt: number().from('created_at'),
}).primaryKey('invitationId');
// An organization's plan and ledger-kept balance; Stripe ids, sessions and cost stay unpublished (ADR-0020, ADR-0043).
const organizationBilling = table('organizationBilling').from('organization_billing').columns({
  organizationId: string().from('organization_id'), plan: string(), balanceCents: number().from('balance_cents'),
}).primaryKey('organizationId');

/** The People, compute usage, charge and invitation tables composed into the single Zero schema; a hosted build may replace this file. */
export const extraTables = [peopleDirectory, peopleInvitations, peopleDirectoryState, computeUsageViewState, computeUsageMonthViews, computeUsageMarkupViews, computeUsageMonthAsks, computeUsageViewAsks, computeUsageAttemptViews, computeChargeTotals, computeCharges, billingOrganizationInvitations, organizationBilling] as const;

/** Build those tables' Zero relationships against core tables. */
export function createExtraRelationships(core: CoreSchemaTables) {
  const billingOrganizationInvitationRelations = relationships(billingOrganizationInvitations, /** The organization an invitation joins, and who sent it. */ ({one}) => ({
    organization: one({sourceField: ['organizationId'], destField: ['organizationId'], destSchema: core.billingOrganizations}),
    inviter: one({sourceField: ['invitedBy'], destField: ['userId'], destSchema: core.scrubOwners}),
  }));
  const organizationBillingRelations = relationships(organizationBilling, /** The organization a billing row belongs to. */ ({one}) => ({
    organization: one({sourceField: ['organizationId'], destField: ['organizationId'], destSchema: core.billingOrganizations}),
  }));
  const computeChargeTotalRelations = relationships(computeChargeTotals, /** The organization a total was charged in. */ ({one}) => ({
    organization: one({sourceField: ['organizationId'], destField: ['organizationId'], destSchema: core.billingOrganizations}),
  }));
  const computeChargeRelations = relationships(computeCharges, /** The organization a run was charged in. */ ({one}) => ({
    organization: one({sourceField: ['organizationId'], destField: ['organizationId'], destSchema: core.billingOrganizations}),
  }));
  return [billingOrganizationInvitationRelations, organizationBillingRelations, computeChargeTotalRelations, computeChargeRelations] as const;
}
