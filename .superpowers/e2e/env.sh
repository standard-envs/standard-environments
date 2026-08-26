export GE_API_DATABASE_URL='postgresql+asyncpg://ge:ge@localhost:5432/ge_accept_p116_m4_t6_171809'
export GE_DATA_DIR='/Users/djb/Projects/general-environments/.worktrees/wire-agy/.ge-data/agy-e2e'
export GE_API_S3_ENDPOINT_URL=''
export GE_STORAGE__BACKEND=gcs
export GE_STORAGE__BUCKET=general-envs-poc-20260824-cas
export GE_STORAGE__PROJECT=general-envs-poc-20260824
export GE_STORAGE__SIGNING_SERVICE_ACCOUNT='ge-poc-storage@general-envs-poc-20260824.iam.gserviceaccount.com'
export GE_METER__DEFAULT_MAX_JOB_USD=5.00
export GE_METER__DEFAULT_BALANCE_USD=5.00
# Reuse run-104's secret store so its already-vaulted OpenRouter credential
# resolves. secrets.root is independent of data_dir by design
# (config.py:280), so bundles/runs stay in this run's own tree and no new
# secret is written and no credential row is mutated.
export GE_SECRETS__ROOT='/Users/djb/Projects/general-environments/.worktrees/run-104/.ge-data/run-104/secrets'
# The runner shells out to `harbor` on PATH by default, which on this machine is
# a `uv tool` PyPI install of upstream 0.21.0 (direct_url: None) -- NOT the fork
# in this worktree's venv. The first agy trial ran against upstream because of
# it. Point the runner at the venv binary so the pin under test is the pin that
# executes.
export GE_RUNNER__HARBOR_BIN='/Users/djb/Projects/general-environments/.worktrees/wire-agy/.venv/bin/harbor'
