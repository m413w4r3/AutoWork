"""The workflow adapts canonical enrichment service outcomes to stage results."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

import cti_app.application.production_workflow as production_workflow_module
from cti_app.application.production_editorial_enrichment import (
    EditorialEnrichmentExecutionStatus,
)
from cti_app.application.production_workflow import ProductionWorkflowOrchestrator
from cti_app.domain.production import (
    ProductionArtifact,
    ProductionArtifactStage,
    ProductionRun,
    ProductionStage,
)
from cti_app.domain.production_extraction import production_extraction_to_json
from cti_app.domain.production_routing import RoutingStatus
from cti_app.domain.production_synthesis import production_synthesis_to_json
from tests.test_production_synthesis_storage import (
    MemoryStore,
    MemoryUow,
    canonical_pair,
    uow_factory,
)


@pytest.mark.asyncio
async def test_enrichment_without_canonical_service_is_blocked_without_empty_artifact() -> None:
    subject_id, run_id = uuid4(), uuid4()
    run = ProductionRun(
        id=run_id,
        subject_id=subject_id,
        edition_id=uuid4(),
        current_stage=ProductionStage.EDITORIAL_ENRICHMENT,
    )
    uow, store = MemoryUow(), MemoryStore()
    workflow = ProductionWorkflowOrchestrator(
        uow_factory(uow), model_gateway=None, artifact_store=store
    )

    result = await workflow._execute_editorial_enrichment_stage(
        run,
        snapshot=SimpleNamespace(subject_id=subject_id, input_hash="a" * 64),
    )

    assert result["status"] == "terminal_error"
    assert result["error_code"] == "editorial_enrichment_service_unavailable"
    assert (
        await uow.production_artifacts.get_current(
            run_id, ProductionArtifactStage.EDITORIAL_ENRICHMENT.value
        )
        is None
    )


@pytest.mark.asyncio
async def test_enrichment_workflow_maps_canonical_service_result() -> None:
    subject_id, run_id = uuid4(), uuid4()
    synthesis, extraction = canonical_pair(subject_id)
    store, uow = MemoryStore(), MemoryUow()
    _, extraction_blob, _ = await store.store_stage_payloads(
        canonical=production_extraction_to_json(extraction)
    )
    _, synthesis_blob, _ = await store.store_stage_payloads(
        canonical=production_synthesis_to_json(synthesis)
    )
    assert extraction_blob is not None and synthesis_blob is not None
    upstream = {}
    for stage, blob_id in (
        (ProductionArtifactStage.EXTRACTION, extraction_blob),
        (ProductionArtifactStage.SYNTHESIS, synthesis_blob),
    ):
        artifact = ProductionArtifact(
            production_run_id=run_id,
            subject_id=subject_id,
            stage=stage,
            version=1,
            input_hash="a" * 64,
            canonical_blob_id=blob_id,
        )
        upstream[stage] = artifact
        await uow.production_artifacts.append(artifact)
    projection_artifact = ProductionArtifact(
        production_run_id=run_id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.RELEVANCE_PROJECTION,
        version=1,
        input_hash="c" * 64,
    )
    upstream[ProductionArtifactStage.RELEVANCE_PROJECTION] = projection_artifact
    await uow.production_artifacts.append(projection_artifact)

    run = ProductionRun(
        id=run_id,
        subject_id=subject_id,
        edition_id=uuid4(),
        current_stage=ProductionStage.EDITORIAL_ENRICHMENT,
    )
    snapshot = SimpleNamespace(subject_id=subject_id, input_hash=extraction.production_input_hash)
    artifact = ProductionArtifact(
        production_run_id=run_id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
        version=1,
        input_hash="b" * 64,
    )
    model_run_id = uuid4()
    execution = SimpleNamespace(
        status=EditorialEnrichmentExecutionStatus.SUCCEEDED,
        input_hash="b" * 64,
        artifact=artifact,
        model_run_id=model_run_id,
        model_calls=1,
        table_count=2,
        chart_count=0,
        diagram_count=1,
        source_figure_count=0,
        warnings=("editorial_enrichment_diagram_render_failed:flow:diagram_compiler_timeout",),
        details={
            "diagram_rejections": [
                {
                    "diagram_key": "flow",
                    "reason_code": "editorial_enrichment_diagram_render_failed",
                    "compiler_error_code": "diagram_compiler_timeout",
                }
            ]
        },
    )
    calls = []

    class Service:
        async def execute(self, *args, **kwargs):
            calls.append((args, kwargs))
            return execution

    workflow = ProductionWorkflowOrchestrator(
        uow_factory(uow), model_gateway=None, artifact_store=store
    )
    workflow._canonical_editorial_enrichment = Service()
    ensured: list[object] = []
    readopted_route_id = uuid4()

    async def ensure_route(candidate):
        ensured.append(candidate)
        return SimpleNamespace(decision_id=readopted_route_id, status=RoutingStatus.DECIDED)

    workflow._ensure_current_routing_decision = ensure_route

    result = await workflow._execute_editorial_enrichment_stage(run, snapshot=snapshot)

    assert ensured == [run]

    call_args, call_kwargs = calls[0]
    assert call_args == (
        replace(run, routing_decision_id=readopted_route_id),
        snapshot,
        upstream[ProductionArtifactStage.EXTRACTION],
        upstream[ProductionArtifactStage.SYNTHESIS],
        upstream[ProductionArtifactStage.RELEVANCE_PROJECTION],
    )
    assert callable(call_kwargs["cancellation_check"])
    assert result == {
        "stage": "editorial_enrichment",
        "input_hash": "b" * 64,
        "tables": 2,
        "charts": 0,
        "diagrams": 1,
        "source_figures": 0,
        "model_calls": 1,
        "model_run_id": str(model_run_id),
        "status": "success",
        "artifact_id": str(artifact.id),
        "reused": False,
        "warnings": ["editorial_enrichment_diagram_render_failed:flow:diagram_compiler_timeout"],
        "details": {
            "diagram_rejections": [
                {
                    "diagram_key": "flow",
                    "reason_code": "editorial_enrichment_diagram_render_failed",
                    "compiler_error_code": "diagram_compiler_timeout",
                }
            ]
        },
    }


@pytest.mark.parametrize("enabled", [True, False])
def test_production_workflow_uses_source_media_archive_setting(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    media_archiver = object()
    settings = SimpleNamespace(
        production_relevance_classifier_enabled=True,
        production_editorial_resource_search_enabled=False,
        production_source_media_archive_enabled=enabled,
    )
    monkeypatch.setattr(production_workflow_module, "get_settings", lambda: settings)
    uow = MemoryUow()
    workflow = ProductionWorkflowOrchestrator(
        uow_factory(uow),
        model_gateway=object(),  # type: ignore[arg-type]
        collection_service=SimpleNamespace(source_media_archiver=media_archiver),  # type: ignore[arg-type]
        artifact_store=MemoryStore(),  # type: ignore[arg-type]
    )

    assert workflow._canonical_editorial_enrichment is not None
    assert workflow._canonical_editorial_enrichment._source_media_archive_enabled is enabled
    assert workflow._canonical_editorial_enrichment._source_media_archiver is media_archiver


def test_empty_successful_enrichment_is_a_successful_workflow_stage() -> None:
    run_id, subject_id = uuid4(), uuid4()
    input_hash = "b" * 64
    artifact = ProductionArtifact(
        production_run_id=run_id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
        version=1,
        input_hash=input_hash,
        canonical_blob_id=uuid4(),
    )
    execution = SimpleNamespace(
        status=EditorialEnrichmentExecutionStatus.SUCCEEDED,
        input_hash=input_hash,
        artifact=artifact,
        model_run_id=None,
        model_calls=2,
        table_count=0,
        chart_count=0,
        diagram_count=0,
        source_figure_count=0,
        warnings=(),
        details={},
    )

    result = ProductionWorkflowOrchestrator._editorial_enrichment_execution_result(execution)

    assert result["status"] == "success"
    assert result["artifact_id"] == str(artifact.id)
    assert (result["tables"], result["charts"], result["diagrams"], result["source_figures"]) == (
        0,
        0,
        0,
        0,
    )
    assert "error" not in result


def test_editorial_enrichment_cross_run_reuse_is_exposed_as_success() -> None:
    run_id, subject_id = uuid4(), uuid4()
    source_artifact_id = uuid4()
    artifact = ProductionArtifact(
        production_run_id=run_id,
        subject_id=subject_id,
        stage=ProductionArtifactStage.EDITORIAL_ENRICHMENT,
        version=1,
        input_hash="c" * 64,
        reused_from_artifact_id=source_artifact_id,
    )
    execution = SimpleNamespace(
        status=EditorialEnrichmentExecutionStatus.REUSED,
        input_hash="c" * 64,
        artifact=artifact,
        model_run_id=None,
        model_calls=0,
        table_count=1,
        chart_count=0,
        diagram_count=2,
        source_figure_count=0,
        warnings=(),
        details={"reused": True},
    )

    result = ProductionWorkflowOrchestrator._editorial_enrichment_execution_result(execution)

    assert result["status"] == "success"
    assert result["reused"] is True
    assert result["model_calls"] == 0
    assert result["reused_from_artifact_id"] == str(source_artifact_id)
