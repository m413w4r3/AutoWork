"""Project review status from a human decision and machine verification."""

from __future__ import annotations

from cti_app.domain.collection import ReviewStatus


def project_review_status(
    human_status: ReviewStatus | None,
    *,
    machine_verified: bool,
) -> ReviewStatus:
    """Combine a human decision with machine verification.

    A human decision always wins. Without one, machine verification lifts the
    item out of the raw `extracted` state.
    """
    if human_status is not None and human_status is not ReviewStatus.EXTRACTED:
        return human_status
    return ReviewStatus.MACHINE_VERIFIED if machine_verified else ReviewStatus.EXTRACTED
