#!/usr/bin/env bash
# One operator-run Cloud SQL export per application database; no cloud setup here.

set -euo pipefail
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

die() {
  # Fail the run without reporting an unverified backup.
  printf 'cloud-sql-export: %s\n' "$*" >&2
  exit 1
}

[[ $# == 5 ]] || die "usage: $0 SOURCE_PROJECT BACKUP_PROJECT BUCKET EXPORT_ACCOUNT READER_ACCOUNT"
source_project=$1
backup_project=$2
bucket=$3
export_account=$4
reader_account=$5

project_id='^[a-z][a-z0-9-]{4,28}[a-z0-9]$'
[[ $source_project =~ $project_id && $backup_project =~ $project_id ]] ||
  die "pass canonical Google Cloud project IDs (not project numbers)"
[[ $source_project != "$backup_project" ]] || die "backup must be in a separate project"
[[ $bucket =~ ^[a-z0-9][a-z0-9._-]*[a-z0-9]$ ]] || die "pass a bare bucket name"
account='^[^[:space:]@]+@[^[:space:]@]+$'
[[ $export_account =~ $account && $reader_account =~ $account && $export_account != "$reader_account" ]] ||
  die "pass two distinct account email addresses"

source_flags=("--project=$source_project" "--account=$export_account")
reader_flags=("--project=$backup_project" "--account=$reader_account")
expected_project=$(gcloud projects describe "$backup_project" "--account=$reader_account" "--project=$backup_project" '--format=value(projectNumber)')
[[ $expected_project =~ ^[0-9]+$ ]] || die "backup project number was not verified"
bucket_metadata=$(gcloud storage buckets describe "gs://$bucket" "${reader_flags[@]}" --raw '--format=value(projectNumber,iamConfiguration.publicAccessPrevention,iamConfiguration.uniformBucketLevelAccess.enabled)')
IFS=$'\t' read -r actual_project public_access uniform_access <<< "$bucket_metadata"
[[ $actual_project == "$expected_project" ]] || die "bucket is not owned by the backup project"
[[ $public_access == enforced && ( $uniform_access == true || $uniform_access == True ) ]] ||
  die "bucket must enforce public access prevention and uniform bucket access"

stamp=$(date -u +%Y%m%dT%H%M%SZ)
nonce=$(python3 -c 'from uuid import uuid4; print(uuid4().hex)')

export_database() {
  # Submit one native export, wait for completion, then check immutable object metadata.
  local instance=$1 database=$2 uri operation state status errors metadata generation bytes checksum
  uri="gs://$bucket/$instance/$database/$stamp-$nonce.sql.gz"
  operation=$(gcloud sql export sql "$instance" "$uri" "--database=$database" "${source_flags[@]}" --async --quiet '--format=value(name)')
  [[ $operation =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || die "no valid operation ID for $instance/$database"
  printf 'Submitted %s operation=%s\n' "$uri" "$operation"
  gcloud sql operations wait "$operation" --timeout=unlimited "${source_flags[@]}" >/dev/null
  state=$(gcloud sql operations describe "$operation" "${source_flags[@]}" '--format=value(status,error.errors)')
  IFS=$'\t' read -r status errors <<< "$state"
  [[ $status == DONE && -z $errors ]] || die "export did not complete successfully for $instance/$database"
  metadata=$(gcloud storage objects describe "$uri" "${reader_flags[@]}" --raw '--format=value(generation,size,crc32c)')
  IFS=$'\t' read -r generation bytes checksum <<< "$metadata"
  [[ $generation =~ ^[1-9][0-9]*$ && $bytes =~ ^[1-9][0-9]*$ && $checksum =~ ^[A-Za-z0-9+/]{6}==$ ]] ||
    die "missing or invalid object metadata for $instance/$database"
  printf 'Verified %s generation=%s bytes=%s crc32c=%s\n' "$uri" "$generation" "$bytes" "$checksum"
}

export_database ge-dev-pg ge
export_database ge-litellm-poc-pg litellm
printf 'All exports verified\n'
