"""Durable Temporal orchestration for platform runs and dataset publication."""

from ge_core.grpc_logging import quiet_grpc_info_logs

# Before any submodule: temporalio and the Google clients import grpc.
quiet_grpc_info_logs()
