# LiteLLM gateway

The local gateway is the model route that runs on the owner's keys. It keeps upstream provider
credentials at the proxy and gives each run a budgeted virtual key.

Set `OPENROUTER_API_KEY`, `CI_API_KEY`, `LITELLM_MASTER_KEY`, and
`LITELLM_DATABASE_URL`, then run `mise run litellm`. That task puts
`callbacks/` on `PYTHONPATH` so the serving-provider callback loads; LiteLLM
would not find it beside the config file. The database URL uses
PostgreSQL's synchronous form, for example
`postgresql://ge:ge@localhost:5432/litellm`.

The task generates the pinned Prisma client before startup. LiteLLM owns and
migrates this separate database; do not point it at the GE application database.

`store_model_in_db` lets the platform register a user's self-hosted models
(LM Studio, Ollama, vLLM, LiteLLM) as deployments, each under a slash-free
`sh-…` alias pointing at the relay port or public URL. Registration is an
upsert: `POST /model/update` first, falling back to `/model/new` only when
the update is refused with a 400 or 404 and `GET /model/info` lists no row
with that id (1.109.0 changed the refusal's wording). A second `/model/new`
on an existing deployment id is a 500 on 1.97.0.

CheaperInference uses that same database-backed control plane. After the proxy
is ready, synchronize its current streaming text catalog from the repository
root:

```bash
uv run python infra/litellm/sync_cheaperinference.py
```

The rows retain `os.environ/CI_API_KEY`, never the key value. Catalog prices are
conservative LiteLLM budget inputs; provider-settled charges remain billing
truth and must be reconciled through CheaperInference's usage API by request ID.

The `openrouter/anthropic/*` entry sits ahead of the wildcard and adds prompt-cache
markers to Claude requests that carry none. Claude on OpenRouter reads its cache only
when marked, and other model families cache without markers.

The wildcard is an upstream route, not a compatibility claim. A Harbor harness
is connected only after its OpenAI or Anthropic protocol path passes an actual
run; subscription-native harnesses keep their existing route.
