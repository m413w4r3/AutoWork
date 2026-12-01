"""Capability passed to a service while the broker UoW holds lease locks.

The token carries the exact lease identity revalidated by the broker after it
acquired the investigation advisory lock and task row lock. Services may use it
to avoid taking those same locks from a second connection while still checking
the lease fields in their own persistence transaction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

_LOCKED_LEASE_PROOF = object()


@dataclass(frozen=True, slots=True)
class LockedLeaseAuthority:
    """The broker's already-locked task/session/fence authority."""

    investigation_id: UUID
    task_id: UUID
    session_id: UUID
    lease_fence: int
    _proof: object | None = field(default=None, repr=False, compare=False)

    @classmethod
    def _from_broker(
        cls,
        *,
        investigation_id: UUID,
        task_id: UUID,
        session_id: UUID,
        lease_fence: int,
    ) -> LockedLeaseAuthority:
        """Mint a token after the broker acquired its transaction locks."""
        return cls(
            investigation_id=investigation_id,
            task_id=task_id,
            session_id=session_id,
            lease_fence=lease_fence,
            _proof=_LOCKED_LEASE_PROOF,
        )

    def matches(
        self,
        *,
        investigation_id: UUID,
        task_id: UUID,
        session_id: UUID,
        lease_fence: int,
    ) -> bool:
        return (
            self._proof is _LOCKED_LEASE_PROOF
            and self.investigation_id == investigation_id
            and self.task_id == task_id
            and self.session_id == session_id
            and self.lease_fence == lease_fence
        )
