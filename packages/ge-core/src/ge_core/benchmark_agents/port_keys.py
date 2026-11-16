"""Names a direct port shares with the runner that sets its environment and the
recorder that reads its metadata, kept in a file every port's source hash covers."""

#: Trial metadata key for the calls per serving provider a port counted.
SERVED_BY_CALLS_KEY = "served_by_calls"
# Review finding shown invalid: provider_upstreams no longer re-exports this.
# Nothing imports it from there, runners install the launching worker's own
# ge-core build, and a re-export would sit outside every port's source hash.
#: Direct-lane agent env: JSON `{harbor_model_name: injection_points}`.
PROMPT_CACHE_MODELS_ENV = "GE_PROMPT_CACHE_MODELS"
