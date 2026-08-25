# Curation files

A curation file is the half of an unknown app that no dataset on disk carries.

Harbor's `[[environment.mcp_servers]]` declares four fields — `name`,
`transport`, `command`, `args`. A V1 `AppDefinition` needs a dozen more:
`source_repo_url`, `source_commit`, `license_expression`, `install_lines`, the
tool list with a destructive flag per tool, the credential names, whether the
app keeps state and how that state is dumped. Those are not hiding in the
corpus. They are things a human has to find out and write down, and this
directory is where they write them down.

`ge-ingest dataset-curate` reads one of these beside the dataset tree and
refuses to emit an envelope until it is complete.

## Two origins, two sets of questions

Every app declares an `origin`, and it decides what the app owes.

`user_published` is an MCP somebody adds from a git repository. It owes the
full four — `source_repo_url` (https only, because that is what V1 accepts and
what a reviewer can open), `source_commit`, `license_expression`,
`install_lines` — plus a destructive-tool review signed with `reviewed_by` and
dated with `reviewed_at`. Nothing about that gate has changed.

`vendored` is an app that ships inside the dataset, as APEX's eleven do under
`environment/mcps/`. Its provenance is the release that vendored it, and its
identity is `source_tree_digest` — the digest of the tree the curator actually
shipped, which is a stronger claim than a commit because it is computed from
the bytes rather than pointed at them. A vendored app therefore owes no
upstream commit, and its `is_destructive` proposals are recorded with
`review = "pending"` rather than holding the envelope while a human confirms
them. Both origins still owe a dump contract when they are stateful: that
requirement is about what the app does, not about where it came from.

Where a vendored app has no recorded upstream commit, the curator publishes
git's null object id (forty zeroes) into V1's mandatory `source_commit`. It is
the one value of that shape that cannot be mistaken for a revision — `git
checkout 000…0` fails loudly, where a release revision borrowed from somewhere
nearby would resolve to a real and wrong tree.

## The three rules

**Refuse, never synthesize.** A field that is neither observed in the corpus nor
declared here is a gap somebody has to close. The curator names the field and
exits; it does not default, infer, or copy a plausible value in from somewhere
adjacent. An envelope that papered over the gap would still be refused — by M3's
completeness gate, one milestone later, with a worse diagnostic and after the
upload.

So an empty value is not an oversight in these files. It is the file saying
"nobody has established this yet", and the refusal it causes is the intended
behaviour. Fill it in when someone actually knows; leave it empty when they
don't. Lists say it by omission rather than by being empty, because for `tools`
the empty list is a real answer — "this server exposes no tools" — and a file
must be able to state that as a fact. `install_lines` is the exception: V1
refuses an app with none, so an empty list is refused here rather than one
milestone later. For a vendored app the answer is the build step that installs
it into the image.

**The destructive review is manual.** Every `tools[].is_destructive` starts as a
proposal with `review = "pending"` and a one-line `rationale` saying what the
proposer read. No heuristic here may promote a proposal: the verdict is a
human's. Confirming means reading the rationale, flipping `review` to
`"confirmed"`, and signing the app with `reviewed_by` **and** `reviewed_at` —
an unsigned or undated review is not a review. For a `user_published` app that
signature is a gate, and an app with tools and no recorded review is refused
with `tools_reviewed_by`. For a `vendored` app the proposals travel with the
envelope unconfirmed, so confirming them reviews what was published rather than
gating it.

**`source_commit` is used as-is.** Nothing resolves a tag, a branch, or a short
hash against a remote. What is written here is what gets published, so a commit
nobody verified is a claim nobody verified — which is the reason to leave it
empty rather than to fill it with the nearest revision that happens to be
recorded somewhere in the corpus.

## What the machine checks, and what it takes your word for

Two of the declarations here are cross-checked against the dataset tree, because
the tree has something to say about them:

- `component_path` must contain `mcp_servers/<server name>`. Ten of APEX's
  eleven trees hold exactly one server directory, so the mapping looks
  derivable — and `environment/mcps/fmp` holds `fmp_server` *and* an undeclared
  `auth_server`, so deriving it means picking one of two at random for the app
  that carries the API key. A human states it; the machine verifies it.
- `is_stateful` is checked one way. `environment/runtime/apex-mcp` exports
  `HAS_STATE` / `STATE_LOCATION` per server; a server it gives one to cannot be
  declared stateless. The reverse is not a claim: a server the shim says
  nothing about may be declared stateful, and then owes a dump contract like
  any other. Reading silence as "not stateful" let the corpus override a human
  toward the laxer value — which is how `mail_server` and `calendar_server`,
  both of which keep their data under the same `/.apps_data` as the three the
  shim names, were exempted from the dump contract they owe.

Everything else is taken at its word, which is why the review matters.

## Credentials are names, not values

`credentials[]` carries `env_var`, a description, and two booleans. There is
nowhere in the schema to put a secret, and the parser rejects any unknown key
inside a credential — including `value`, `secret`, and `token` — reporting the
offending key without echoing what was in it. A curation file belongs in git;
treat it accordingly.

## Files

| file | what it is |
|---|---|
| `apex-agents.curation.toml` | the eleven APEX MCP servers as unknown-app definitions |
