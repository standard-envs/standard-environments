#!/usr/bin/env bash
# Submit three independent SQL exports; verify once at the operator's completion checkpoint.

set -euo pipefail
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

die() {
  # Fail the run without reporting an unverified backup.
  printf 'cloud-sql-export: %s\n' "$*" >&2
  exit 1
}

mode=${1-}
case "$mode:$#" in
  submit:6|verify:10) shift ;;
  *) die "usage: $0 submit SOURCE_PROJECT BACKUP_PROJECT BUCKET EXPORT_ACCOUNT READER_ACCOUNT
       $0 verify SOURCE_PROJECT BACKUP_PROJECT BUCKET EXPORT_ACCOUNT READER_ACCOUNT RUN_ID GE_OPERATION GATEWAY_OPERATION REFINEMENT_OPERATION" ;;
esac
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
shopt -s nocasematch
[[ $export_account =~ $account && $reader_account =~ $account && $export_account != "$reader_account" ]] ||
  die "pass two distinct account email addresses"
shopt -u nocasematch
operation_id='^[A-Za-z0-9][A-Za-z0-9_-]*$'
if [[ $mode == verify ]]; then
  run_id=$6
  ge_operation=$7
  gateway_operation=$8
  refinement_operation=$9
  [[ $run_id =~ ^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}$ ]] || die "invalid export run ID"
  [[ $ge_operation =~ $operation_id && $gateway_operation =~ $operation_id && $refinement_operation =~ $operation_id &&
    $ge_operation != "$gateway_operation" && $ge_operation != "$refinement_operation" && $gateway_operation != "$refinement_operation" ]] ||
    die "pass the three distinct operation IDs from submission"
fi

source_flags=("--project=$source_project" "--account=$export_account")
reader_flags=("--project=$backup_project" "--account=$reader_account")
expected_project=$(gcloud projects describe "$backup_project" "${reader_flags[@]}" '--format=value(projectNumber)')
[[ $expected_project =~ ^[0-9]+$ ]] || die "backup project number was not verified"
bucket_metadata=$(gcloud storage buckets describe "gs://$bucket" "${reader_flags[@]}" --raw '--format=value(projectNumber,iamConfiguration.publicAccessPrevention,iamConfiguration.uniformBucketLevelAccess.enabled)')
IFS=$'\t' read -r actual_project public_access uniform_access <<< "$bucket_metadata"
[[ $actual_project == "$expected_project" ]] || die "bucket is not owned by the backup project"
[[ $public_access == enforced && ( $uniform_access == true || $uniform_access == True ) ]] ||
  die "bucket must enforce public access prevention and uniform bucket access"

submit_database() {
  # Start one native export and record its operation ID without waiting.
  local instance=$1 database=$2 uri operation
  uri="gs://$bucket/$instance/$database/$run_id.sql.gz"
  operation=$(gcloud sql export sql "$instance" "$uri" "--database=$database" "${source_flags[@]}" --async --quiet '--format=value(name)')
  [[ $operation =~ $operation_id ]] || die "no valid operation ID for $instance/$database"
  printf 'Submitted %s operation=%s\n' "$uri" "$operation"
}

verify_database() {
  # Read one completed operation, bind it to the exact export, then verify object metadata.
  local instance=$1 database=$2 operation=$3 uri state metadata generation bytes checksum
  uri="gs://$bucket/$instance/$database/$run_id.sql.gz"
  state=$(gcloud sql operations describe "$operation" "${source_flags[@]}" '--format=json(name,status,error,operationType,targetId,targetProject,exportContext)')
  python3 -c '
import json, sys
operation, project, instance, database, uri = sys.argv[1:]
try:
    state = json.load(sys.stdin)
    context = state["exportContext"]
    options = context.get("sqlExportOptions") or {}
    valid = (
        state["name"] == operation and state["status"] == "DONE"
        and not (state.get("error") or {}).get("errors")
        and state["operationType"] == "EXPORT"
        and state["targetProject"] == project and state["targetId"] == instance
        and context["uri"] == uri and context["databases"] == [database]
        and context["fileType"] == "SQL"
        and not options.get("schemaOnly") and not options.get("tables")
        and not options.get("parallel")
    )
except (AttributeError, KeyError, TypeError, ValueError):
    valid = False
sys.exit(0 if valid else 1)
' "$operation" "$source_project" "$instance" "$database" "$uri" <<< "$state" ||
    die "operation is incomplete, failed, or does not match $instance/$database"
  metadata=$(gcloud storage objects describe "$uri" "${reader_flags[@]}" --raw '--format=value(generation,size,crc32c)')
  IFS=$'\t' read -r generation bytes checksum <<< "$metadata"
  [[ $generation =~ ^[1-9][0-9]*$ && $bytes =~ ^[1-9][0-9]*$ && $checksum =~ ^[A-Za-z0-9+/]{6}==$ ]] ||
    die "missing or invalid object metadata for $instance/$database"
  printf 'Verified %s generation=%s bytes=%s crc32c=%s\n' "$uri" "$generation" "$bytes" "$checksum"
}

if [[ $mode == submit ]]; then
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  nonce=$(python3 -c 'from uuid import uuid4; print(uuid4().hex)')
  run_id="$stamp-$nonce"
  printf 'run_id=%s\n' "$run_id"
  submit_database ge-dev-pg ge
  submit_database ge-litellm-poc-pg litellm
  # Last: each person's schema there is closed to other logins, so this export may fail alone.
  submit_database ge-refinement-pg refinement
  printf 'All exports submitted; verify after completion.\n'
else
  verify_database ge-dev-pg ge "$ge_operation"
  verify_database ge-litellm-poc-pg litellm "$gateway_operation"
  verify_database ge-refinement-pg refinement "$refinement_operation"
  printf 'All exports verified\n'
fi
