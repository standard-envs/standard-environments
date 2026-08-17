---
id: 309
title: Third-party UI modules — the same manifest, loaded from outside the tree
spec: "§6.3 rules 1-4, §8.4, §1 finding 2"
depends_on: [307]
estimate: M
---

## Context
§6.3 rule 3 puts the third-party path in the module system from day one: "First-party modules
live in `modules/`; the manifest format is the same one third-party modules will use later, so
the marketplace-for-UI-modules path exists from day one." The code says the same thing —
`web/src/modules/registry.ts` notes that "third-party modules will register through the same
shape (SPEC §6.3.3): the only thing first-party about these entries is that their `load` thunk
happens to resolve to a local file."

That sentence is the whole remaining gap. Four first-party modules are registered by static
manifest import; nothing loads a manifest that did not ship in the bundle. This ticket makes
"happens to resolve to a local file" false.

The reason to be careful is the autopsy in §1 finding 2 and in `web/src/modules/types.ts`:
rl-studio's 93 annotation views shared a 75-field context and 87 of them bypassed it to call the
API directly, producing 401k lines that could never be refactored together. The module contract
exists to make that impossible. A third-party loader that reintroduces an ambient channel undoes
the one architectural decision this frontend is built on.

## Scope
In:
- **A remote module manifest** — same shape as the local one (`web/src/modules/types.ts`): id,
  name, zod config schema, declared resources, declared actions, load thunk. The declared-
  resource list is the contract; the host projects exactly those keys and nothing wider.
- **Resolution and integrity.** A layout instance names `org/name@version`; the host resolves
  the component (307), verifies its content digest, and loads it. A digest mismatch renders an
  error slot, never the module.
- **Execution boundary.** A third-party module is untrusted code in the user's browser session.
  It must not reach the API client, the auth context, or the router. §6.3 rule 1 forbids this
  for first-party modules and enforces it with lint plus package boundaries — build-time
  mechanisms that do not bind code we did not build. Decide and implement the runtime boundary
  (see the spec gap) rather than assuming the lint rule generalizes.
- **Capability gating survives the boundary.** §6.3 rule 2: the host strips write callbacks to
  no-ops for read-only viewers. That must hold with no cooperation from the module — one that
  "forgets" to check `capabilities` still cannot write.
- **Lazy by construction** (§6.3 rule 3). Listing available modules costs nothing; rendering one
  costs one chunk. A remote module must not be fetched in order to be enumerated, which means
  the manifest is registry metadata, not a JS import.
- **Config validated at the boundary**, against the module's declared schema, before render — a
  bad config is a legible error rather than a crash inside a slot.
- **Its own review path.** UI modules go through 307's publish flow and 301's visibility, but
  their risk is browser-side and 303's container scan does not address it. A separate checklist
  — declared resources versus actual imports, no network calls, no dynamic code evaluation —
  and an explicit statement that a passing container scan is not a passing module review.

Not in:
- A visual layout builder. Layout config exists (`web/src/modules/layout.ts`); this is about
  what may appear in a slot, not about drag-and-drop.
- Paid module mechanics (310).
- Server-rendered third-party modules. Client-only, so the boundary has exactly one place to
  live.

## Acceptance
```
cd web && pnpm test
```
includes, passing:
- a remote manifest with an unknown resource key is rejected at registration, naming the key;
- a module rendered with `capabilities` lacking write access receives no-op actions and its
  attempted write does not reach the host;
- a config failing the module's zod schema renders an error slot and does not mount the module;
- enumerating twenty registered remote modules performs zero module fetches;
- a digest mismatch renders the error slot and never evaluates the module code.

```
cd web && pnpm lint && pnpm type-check
```
passes, with the package-boundary rule still failing a first-party module that imports the API
client — the existing rule must not be loosened to accommodate remote loading.

End to end: publish a trivial UI module through 307, add it to a project layout, and see it
render in `/tasks/[id]` reading only its declared resources.

## Spec gap
**§6.3 describes the contract and not the trust boundary.** Its four rules are enforced by lint
and package boundaries, which apply to code in our repo; a third-party module is by definition
not in our repo, so the entire enforcement story has to be different and the spec never says
what it is. The options differ enormously: an iframe with postMessage (strong isolation,
awkward for a dense authoring UI), a compartment or realm-style sandbox (weaker, less awkward),
or trusting reviewed modules and leaning on 301's gate (cheapest, and honest only if the review
is real). Pick one in §6.3 and say so. This is the same class of decision as 302's container
question and should not be settled by whoever writes the loader.

## Notes
- `web/src/modules/types.ts` is the contract and its header comment is the reasoning; read it
  before changing anything. `ResourceMap` is a *type-level* registry with no runtime object
  precisely so there is nothing to reach past.
- `web/src/modules/host.tsx` is where capability stripping lives today — the natural place for
  the boundary and the natural place to get it wrong.
- Commercially this is the lowest-risk component kind and technically the highest-risk. If the
  wave has to drop one ticket, this is the candidate — with the caveat that dropping it leaves
  "marketplace for UI modules" a claim rather than a surface.
