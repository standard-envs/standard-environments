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
don't. Lists say it by omission rather than by being empty, because for
`install_lines` and `tools` the empty list is a real answer — "there is nothing
to install", "this server exposes no tools" — and a file must be able to state
that as a fact.

**The destructive review is manual.** Every `tools[].is_destructive` starts as a
proposal with `review = "pending"` and a one-line `rationale` saying what the
proposer read. No heuristic here may promote a proposal: the gate is on a human
having reviewed, not on the verdict. Confirming means reading the rationale,
flipping `review` to `"confirmed"`, and signing the app with `reviewed_by` and
`reviewed_at`. An app with tools and no recorded review is refused with
`tools_reviewed_by`.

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
- `is_stateful` must agree with `environment/runtime/apex-mcp`, which exports
  `HAS_STATE` / `STATE_LOCATION` per server. Where the corpus says something, a
  curation file that says the opposite is a mistake worth catching before the
  upload rather than after.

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
