"""Non-probative images supplied by verified human operators."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_WORKSPACE_ID = re.compile(r"^ws-[0-9a-f]{32}$")


class OperatorScreenshotProvenance(StrEnum):
    OPERATOR_SUPPLIED = "operator_supplied_screenshot"


@dataclass(frozen=True, slots=True)
class WorkspaceScreenshot:
    """A human upload linked to one workspace and one immutable media asset."""

    id: UUID
    investigation_id: UUID
    workspace_id: str
    path: str
    asset_id: UUID
    sha256: str
    mime_type: str
    byte_size: int
    author_id: str
    uploaded_at: datetime
    provenance: OperatorScreenshotProvenance = OperatorScreenshotProvenance.OPERATOR_SUPPLIED
    probative: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.id, UUID) or not isinstance(self.investigation_id, UUID):
            raise TypeError("Screenshot and investigation identifiers must be UUIDs")
        if not isinstance(self.asset_id, UUID):
            raise TypeError("Screenshot media asset identity must be a UUID")
        if _WORKSPACE_ID.fullmatch(self.workspace_id) is None:
            raise ValueError("Screenshot workspace identity is invalid")
        if _SHA256.fullmatch(self.sha256) is None:
            raise ValueError("Screenshot SHA-256 is invalid")
        extensions = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
        extension = extensions.get(self.mime_type)
        if extension is None:
            raise ValueError("Screenshot MIME type is unsupported")
        if self.path != f"images/{self.sha256}.{extension}":
            raise ValueError("Screenshot workspace path must be content-addressed")
        if type(self.byte_size) is not int or not 1 <= self.byte_size <= 5 * 1024 * 1024:
            raise ValueError("Screenshot byte size is outside the upload limit")
        if (
            not isinstance(self.author_id, str)
            or not self.author_id.strip()
            or self.author_id.strip().casefold().startswith(("agent:", "bridge:", "system:"))
        ):
            raise ValueError("Screenshot author must be a human operator")
        if (
            not isinstance(self.uploaded_at, datetime)
            or self.uploaded_at.tzinfo is None
            or self.uploaded_at.utcoffset() is None
        ):
            raise ValueError("Screenshot timestamp must be timezone-aware")
        if self.provenance is not OperatorScreenshotProvenance.OPERATOR_SUPPLIED:
            raise ValueError("Screenshot provenance is invalid")
        if self.probative is not False:
            raise ValueError("Operator screenshots are never probative evidence")
