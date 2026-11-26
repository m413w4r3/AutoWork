"""Canonical repair identities for source-local production losses."""

from __future__ import annotations

import hashlib
import json
from uuid import UUID

from cti_app.domain.discovery import canonicalize_http_url
from cti_app.domain.production import ProductionRepairIssueKind
from cti_app.domain.production_references import PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION


def repair_key_for_supplemental_source(
    *, edition_id: UUID, subject_id: UUID, source_url: str
) -> str:
    """Return the stable identity reserved for a current unarchived source issue."""
    payload = {
        "version": "1",
        "edition_id": str(edition_id),
        "subject_id": str(subject_id),
        "kind": ProductionRepairIssueKind.SUPPLEMENTAL_SOURCE_UNARCHIVED.value,
        "source_url": canonicalize_http_url(source_url),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def repair_key_for_source_extraction_failure(
    *,
    edition_id: UUID,
    subject_id: UUID,
    source_url: str,
    observed_artifact_id: UUID,
    observed_references_artifact_id: UUID | None,
    failure_code: str,
) -> str:
    """Return the versioned identity of one exact extraction loss observation."""
    payload = {
        "version": "1",
        "edition_id": str(edition_id),
        "subject_id": str(subject_id),
        "kind": ProductionRepairIssueKind.SOURCE_EXTRACTION_FAILED.value,
        "source_url": canonicalize_http_url(source_url),
        "observed_artifact_id": str(observed_artifact_id),
        "observed_references_artifact_id": (
            str(observed_references_artifact_id)
            if observed_references_artifact_id is not None
            else None
        ),
        "failure_code": failure_code,
        "criticality_policy_version": PRODUCTION_SOURCE_CRITICALITY_POLICY_VERSION,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
