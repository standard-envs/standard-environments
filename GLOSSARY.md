# Standard Environments

The words this platform uses for what users build, run and pay for.

## Model gateway

**SE key**:
The key a person makes in Settings > API keys; it acts as its owner, and one SE key reaches every saved key that person holds.
_Avoid_: API token, gateway key, virtual key

**Saved key**:
A provider API key a person stores in Settings, known by its nickname (for example `anthro_4_2`), which picks it in the gateway address.
_Avoid_: token, credential name, stored credential

## Organizations and namespaces

**Organization**:
A billing unit (`personal`, `shared`, or `internal`) that groups compute usage and memberships (`organizations`, `organization_members`). Every user gets a personal organization on first sign-in; multi-user organizations itemize invoices by user name.
_Avoid_: team, billing org, task org

**Task org**:
The publishing namespace `org` in a task's `org/name` identity (`orgs`, `org_members`, `/orgs`), which controls who may publish new versions under that name. Separate from a billing organization.
_Avoid_: organization (when referring to the task namespace)
