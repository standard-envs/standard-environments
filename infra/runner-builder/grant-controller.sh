#!/usr/bin/env bash
# Grant existing VM and controller identities access to the existing signer secrets.
set -euo pipefail
: "${PROJECT:?set the existing GCP project}"
: "${HOST_SERVICE_ACCOUNT:?set the existing Temporal VM service account}"
: "${CONTROLLER_SERVICE_ACCOUNT:?set the existing restricted controller account}"
gcloud iam service-accounts add-iam-policy-binding "${CONTROLLER_SERVICE_ACCOUNT}" \
  --project "${PROJECT}" --member "serviceAccount:${HOST_SERVICE_ACCOUNT}" \
  --role roles/iam.serviceAccountTokenCreator --quiet >/dev/null
for secret in ge-runner-publication-private ge-runner-admission-public; do
  gcloud secrets add-iam-policy-binding "${secret}" --project "${PROJECT}" \
    --member "serviceAccount:${CONTROLLER_SERVICE_ACCOUNT}" \
    --role roles/secretmanager.secretAccessor --quiet >/dev/null
done
