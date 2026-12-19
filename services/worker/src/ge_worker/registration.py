"""Explicit additions to one worker process, built from its startup dependencies."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.client import Client

from ge_core.adapters.factory import Services
from ge_worker.settings import WorkerSettings

if TYPE_CHECKING:
    from ge_api.main import OidcFactory
    from ge_api.services.compute_accounting import ComputeAccounting
    from ge_api.services.launch_admission import LaunchAdmission
    from ge_api.services.transfer_accounting import TransferAccounting


@dataclass(frozen=True)
class WorkerContext:
    """Borrowed until shutdown. A scores-only worker builds no runner services."""

    settings: WorkerSettings
    sessions: async_sessionmaker[AsyncSession]
    client: Client
    services: Services | None = None


@dataclass(frozen=True)
class QueueRegistration:
    """Temporal definitions to append to one scope. Finish runs activities alone."""

    activities: tuple[Callable[..., Any], ...] = ()
    workflows: tuple[type, ...] = ()


type RecoveryStep = tuple[str, Callable[[], Awaitable[int | None]]]


@dataclass(frozen=True)
class WorkerRegistration:
    """Bind queues by scope. Consumers, startup passes and recovery run on control."""

    queues: Mapping[str, QueueRegistration] = field(default_factory=dict)
    consumers: tuple[tuple[str, Callable[[asyncio.Event], Awaitable[None]]], ...] = ()
    startup: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = ()
    recovery: tuple[RecoveryStep, ...] = ()
    #: None keeps the built-in identity startup; a tuple, including (), replaces it.
    identity_startup: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] | None = (
        None
    )
    #: None keeps the built-in identity recovery; a tuple, including (), replaces it.
    identity_recovery: tuple[RecoveryStep, ...] | None = None
    #: None keeps the built-in expiry consumer; a tuple, including (), replaces it.
    invitation_expiries: (
        tuple[tuple[str, Callable[[asyncio.Event], Awaitable[None]]], ...] | None
    ) = None
    #: None keeps the built-in usage drain; a tuple, including (), replaces it.
    usage_delivery_consumers: (
        tuple[tuple[str, Callable[[asyncio.Event], Awaitable[None]]], ...] | None
    ) = None
    #: None keeps the built-in usage wake; a tuple, including (), replaces it.
    usage_delivery_recovery: tuple[RecoveryStep, ...] | None = None
    #: None keeps the built-in stored views loop; a tuple, including (), replaces it.
    compute_usage_stored: (
        tuple[tuple[str, Callable[[asyncio.Event], Awaitable[None]]], ...] | None
    ) = None


type WorkerFactory = Callable[
    [WorkerContext], AbstractAsyncContextManager[WorkerRegistration]
]


class WorkerOptions(TypedDict, total=False):
    """Optional bindings passed unchanged from the process entry point to serve."""

    factory: WorkerFactory
    oidc_factory: OidcFactory
    launch_admission: LaunchAdmission
    compute_accounting: ComputeAccounting
    transfer_accounting: TransferAccounting
