"""Backend-owned database wiring for the investigation lease/session sweep.

This runs only in the backend process because that process owns the read-only
workspace-agent socket mount. Worker containers must never construct host
session ports or attempt host teardown.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cti_app.application.agentic_host_sessions import HostSessionsPort
from cti_app.application.agentic_sessions import HostSessionReleaseService, SessionUnitOfWork
from cti_app.application.investigation_task_sweep import (
    AgentSessionRecoverySource,
    ExpiredLeaseSource,
    recover_orphan_agent_sessions,
    run_expired_lease_sweep,
)
from cti_app.config import Settings
from cti_app.domain.agentic_operator import AgentSessionV1
from cti_app.infrastructure.database.uow import SqlAlchemyUnitOfWork


class _SqlExpiredLeaseSource:
    """Open one short session per enumeration; the repository owns no state."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def list_expired_lease_investigation_ids(self, *, limit: int) -> tuple[UUID, ...]:
        async with SqlAlchemyUnitOfWork(self._session_factory) as uow:
            return await cast(
                ExpiredLeaseSource, uow.investigation_tasks
            ).list_expired_lease_investigation_ids(limit=limit)


class _SqlAgentSessionRecoverySource:
    """The two bounded global recovery reads, evaluated against the DB clock."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def list_orphan_sessions(
        self, *, grace_seconds: int, limit: int
    ) -> tuple[AgentSessionV1, ...]:
        async with SqlAlchemyUnitOfWork(self._session_factory) as uow:
            return await cast(
                AgentSessionRecoverySource, uow.agent_sessions
            ).list_orphan_sessions(grace_seconds=grace_seconds, limit=limit)

    async def list_pending_host_release_sessions(
        self, *, grace_seconds: int, limit: int
    ) -> tuple[AgentSessionV1, ...]:
        async with SqlAlchemyUnitOfWork(self._session_factory) as uow:
            return await cast(
                AgentSessionRecoverySource, uow.agent_sessions
            ).list_pending_host_release_sessions(grace_seconds=grace_seconds, limit=limit)


async def run_investigation_task_sweep(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    host: HostSessionsPort | None,
    settings: Settings,
) -> int:
    """Sweep expired leases and recover orphan sessions from the backend."""
    uow_factory = cast(
        Callable[[], SessionUnitOfWork],
        lambda: SqlAlchemyUnitOfWork(session_factory),
    )
    release_service = HostSessionReleaseService(
        uow_factory=uow_factory,
        host=host,
        wait_seconds=settings.m24_host_release_wait_seconds,
    )
    swept = await run_expired_lease_sweep(
        source=_SqlExpiredLeaseSource(session_factory),
        uow_factory=uow_factory,
        flush_releases=release_service.flush,
        batch_size=settings.m24_task_sweep_batch_size,
    )
    await recover_orphan_agent_sessions(
        source=_SqlAgentSessionRecoverySource(session_factory),
        uow_factory=uow_factory,
        flush_releases=release_service.flush,
        grace_seconds=settings.m24_orphan_session_grace_seconds,
        batch_size=settings.m24_task_sweep_batch_size,
    )
    return swept
