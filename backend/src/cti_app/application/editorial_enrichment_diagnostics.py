"""Resolve verified source-figure diagnostics across synthesis enrichment rebases."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from cti_app.application.production_editorial_enrichment import (
    SOURCE_FIGURE_INVENTORY_DIAGNOSTICS_VERSION,
    SOURCE_FIGURE_PROVENANCE_DIAGNOSTICS_VERSION,
)
from cti_app.domain.production import (
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionArtifactStatus,
)

SOURCE_FIGURE_DIAGNOSTIC_METADATA_KEYS = (
    "source_figure_provenance_version",
    "source_figure_provenance_diagnostics",
    "source_figure_inventory_diagnostics_version",
    "source_figure_inventory_diagnostics",
)


def has_valid_source_figure_diagnostics(metadata: Mapping[str, Any]) -> bool:
    provenance = metadata.get("source_figure_provenance_diagnostics")
    inventory = metadata.get("source_figure_inventory_diagnostics")
    return (
        all(key in metadata for key in SOURCE_FIGURE_DIAGNOSTIC_METADATA_KEYS)
        and metadata.get("source_figure_provenance_version")
        == SOURCE_FIGURE_PROVENANCE_DIAGNOSTICS_VERSION
        and isinstance(provenance, list)
        and metadata.get("source_figure_inventory_diagnostics_version")
        == SOURCE_FIGURE_INVENTORY_DIAGNOSTICS_VERSION
        and isinstance(inventory, dict)
        and inventory.get("version") == SOURCE_FIGURE_INVENTORY_DIAGNOSTICS_VERSION
    )


async def verified_source_figure_diagnostics_chain(
    *,
    uow: Any,
    base_artifact: ProductionArtifact,
    first_source_artifact: ProductionArtifact | None = None,
) -> tuple[ProductionArtifact, ...]:
    """Return the verified rebase ancestors through the first complete diagnostics record."""
    if any(key in base_artifact.metadata for key in SOURCE_FIGURE_DIAGNOSTIC_METADATA_KEYS):
        return ()

    chain: list[ProductionArtifact] = []
    current = base_artifact
    visited = {base_artifact.id}
    source = first_source_artifact
    for _ in range(32):
        marker = current.metadata.get("revision_rebase")
        if not isinstance(marker, Mapping):
            return ()
        try:
            source_id = UUID(str(marker.get("from_artifact_id")))
        except (TypeError, ValueError):
            return ()
        if source is None:
            source = await uow.production_artifacts.get(source_id)
        if (
            source is None
            or source.id != source_id
            or source.id in visited
            or source.production_run_id != base_artifact.production_run_id
            or source.stage is not ProductionArtifactStage.EDITORIAL_ENRICHMENT
            or source.status is not ProductionArtifactStatus.VERIFIED
            or source.version >= current.version
        ):
            return ()
        visited.add(source.id)
        chain.append(source)
        present_keys = {
            key for key in SOURCE_FIGURE_DIAGNOSTIC_METADATA_KEYS if key in source.metadata
        }
        if present_keys:
            return tuple(chain) if has_valid_source_figure_diagnostics(source.metadata) else ()
        current = source
        source = None
    return ()
