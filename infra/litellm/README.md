# LiteLLM gateway

The local gateway is the platform-funded model route. It keeps upstream provider
credentials at the proxy and gives each run a budgeted virtual key.

Set `OPENROUTER_API_KEY`, `LITELLM_MASTER_KEY`, and `LITELLM_DATABASE_URL`, then
run `mise run litellm`. The database URL uses PostgreSQL's synchronous form,
for example `postgresql://ge:ge@localhost:5432/litellm`.

The task generates the pinned Prisma client before startup. LiteLLM owns and
migrates this separate database; do not point it at the GE application database.

`store_model_in_db` lets the platform register a user's self-hosted models
(LM Studio, Ollama, vLLM, LiteLLM) as deployments through `/model/new`, each
under a slash-free `sh-…` alias pointing at the relay port or public URL.

The wildcard is an upstream route, not a compatibility claim. A Harbor harness
is connected only after its OpenAI or Anthropic protocol path passes an actual
run; subscription-native harnesses keep their existing route.
