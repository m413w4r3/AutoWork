import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from typing import cast
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from minio import Minio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from cti_app.api import publication_runtime
from cti_app.api.agent_sessions import router as agent_sessions_router
from cti_app.api.agentic_tools import router as agentic_tools_router
from cti_app.api.analyst_opinion import router as analyst_opinion_router
from cti_app.api.collection import router as collection_router
from cti_app.api.detection import router as detection_router
from cti_app.api.discovery import candidate_router as discovery_candidate_router
from cti_app.api.discovery import router as discovery_router
from cti_app.api.discovery_merge import merge_runs_router
from cti_app.api.discovery_recovery import router as discovery_recovery_router
from cti_app.api.editions import router as editions_router
from cti_app.api.editorial_workspace import router as editorial_workspace_router
from cti_app.api.fusion import fusion_router
from cti_app.api.health import router as health_router
from cti_app.api.investigation import router as investigation_router
from cti_app.api.investigation_article import router as investigation_article_router
from cti_app.api.investigation_bootstrap import router as investigation_bootstrap_router
from cti_app.api.investigation_bootstrap_envelope import (
    router as investigation_bootstrap_envelope_router,
)
from cti_app.api.investigation_captures import (
    legacy_router as investigation_captures_legacy_router,
)
from cti_app.api.investigation_captures import (
    router as investigation_captures_router,
)
from cti_app.api.investigation_contributions import router as investigation_contributions_router
from cti_app.api.investigation_handoffs import router as investigation_handoffs_router
from cti_app.api.investigation_observation_excerpts import (
    router as investigation_observation_excerpts_router,
)
from cti_app.api.investigation_plans import router as investigation_plans_router
from cti_app.api.investigation_rule_corpus import router as investigation_rule_corpus_router
from cti_app.api.investigation_task_consultations import (
    router as investigation_task_consultations_router,
)
from cti_app.api.investigation_tasks import router as investigation_tasks_router
from cti_app.api.investigation_transfers import router as investigation_transfers_router
from cti_app.api.investigation_workspace import router as investigation_workspace_router
from cti_app.api.investigation_workspace_notes import (
    router as investigation_workspace_notes_router,
)
from cti_app.api.jobs import router as jobs_router
from cti_app.api.model_conversations import router as model_conversations_router
from cti_app.api.opinion_note_proposals import router as opinion_note_proposals_router
from cti_app.api.osint_policy import router as osint_policy_router
from cti_app.api.pdf_inspection import router as pdf_inspection_router
from cti_app.api.production import router as production_router
from cti_app.api.production_control import router as production_control_router
from cti_app.api.publication import router as publication_router
from cti_app.api.selection import selection_router
from cti_app.api.subject_content import router as subject_content_router
from cti_app.api.subjects import router as subjects_router
from cti_app.api.typst_input_inspection import router as typst_input_inspection_router
from cti_app.api.workspace_agent import router as workspace_agent_router
from cti_app.application.agent_session_disclosure import (
    SessionDisclosureUnitOfWork,
    build_session_disclosure_checker,
)
from cti_app.application.agentic_host_sessions import HostSessionsPort
from cti_app.application.blobs import BlobCatalogService
from cti_app.application.collection_review import CollectionReviewService
from cti_app.application.diagnostics import DiagnosticsLog
from cti_app.application.discovery.cumulative.chatgpt_planner import ChatGptMergePlanner
from cti_app.application.discovery.cumulative.contracts import ReconcileDiscoveryParameters
from cti_app.application.discovery.cumulative.jobs import (
    RECONCILE_DISCOVERY_JOB_KIND,
    ensure_discovery_reconciliation_job,
)
from cti_app.application.discovery.cumulative.service import CumulativeDiscoveryService
from cti_app.application.discovery.fusion import FusionService
from cti_app.application.discovery.manual_source_edits import ManualSourceEditService
from cti_app.application.discovery.runs import DiscoveryRunService
from cti_app.application.discovery.service import DiscoveryService
from cti_app.application.edition_composition import EditionCompositionService
from cti_app.application.edition_preview import EditionPreviewPdfRenderer, EditionPreviewService
from cti_app.application.edition_publication import (
    EditionAssemblyService,
    EditionPublicationService,
)
from cti_app.application.edition_release_materialization import (
    EditionReleaseRematerializationService,
)
from cti_app.application.edition_rendering import EditionRenderService
from cti_app.application.edition_review import EditionRepairReadService, EditionReviewService
from cti_app.application.edition_rule_archive import EditionRuleArchiveService
from cti_app.application.edition_typst_rendering import EditionTypstRenderer
from cti_app.application.edition_workspace import (
    EditionProductionCheckpointService,
    EditionWorkspaceMaterializer,
)
from cti_app.application.editions import EditionService
from cti_app.application.goodware import GoodwareService
from cti_app.application.identity import (
    PROTECTED_APP_ENVIRONMENTS,
    Identity,
    IdentityScope,
    LocalIdentityProvider,
    StaticTokenIdentityProvider,
    is_human_actor_id,
    is_loopback_bind_host,
    validate_local_identity_bind,
)
from cti_app.application.instruction_delivery import (
    INSTRUCTION_DRAIN_LOCK_KEY,
    InstructionDeliveryService,
    InstructionDeliveryUnitOfWork,
)
from cti_app.application.investigation_jobs import make_investigation_runner
from cti_app.application.investigation_transfers import (
    TransferUnitOfWork,
    WorkspaceNoteCatalog,
)
from cti_app.application.jobs import DuplicateJobError, JobService, create_job_registry
from cti_app.application.media_assets import MediaAssetStore
from cti_app.application.model_conversations import ModelConversationService
from cti_app.application.network_capture_import import NetworkCaptureImportService
from cti_app.application.pdf_inspection import PdfInspectionService
from cti_app.application.persistence import UnitOfWork
from cti_app.application.production_control_view import ProductionControlViewService
from cti_app.application.production_jobs import ProductionStageChain
from cti_app.application.production_pacing import ProductionPacingPolicy
from cti_app.application.production_repair_factory import (
    create_production_repair_materialization_service,
)
from cti_app.application.production_repair_payloads import ProductionRepairPayloadResolver
from cti_app.application.production_repairs import (
    ProductionReferenceRepairService,
    ProductionRepairAdjudicationService,
    ProductionRepairDecisionService,
    ProductionRepairIssueService,
    ProductionRepairProjectionService,
)
from cti_app.application.rule_corpus_import import ManualRuleCorpusImportService
from cti_app.application.selection import SelectionService
from cti_app.application.subjects import SubjectService
from cti_app.application.typst_input_inspection import RenderInputInspectionService
from cti_app.application.virustotal import VirusTotalCapabilities, VirusTotalRoutingPolicy
from cti_app.application.virustotal_persistence import VirusTotalObservationService
from cti_app.application.workspace import SubjectWorkspaceMaterializer
from cti_app.config import Settings, get_settings
from cti_app.infrastructure.agentic.session_sweeper import run_investigation_task_sweep
from cti_app.infrastructure.agentic.wiring import build_session_runtime
from cti_app.infrastructure.analytic_chart_renderer import AnalyticChartRenderer
from cti_app.infrastructure.blob_storage.minio import MinioBlobStore
from cti_app.infrastructure.collection_runtime import create_subject_collection_service
from cti_app.infrastructure.d2_diagram_compiler import D2DiagramCompiler
from cti_app.infrastructure.database.repositories.pdf_inspection import (
    SqlAlchemyPdfInspectionSourceRepository,
)
from cti_app.infrastructure.database.session import create_postgres_engine, create_session_factory
from cti_app.infrastructure.database.uow import SqlAlchemyUnitOfWork
from cti_app.infrastructure.ghidra_mcp import create_ghidra_mcp_http_adapter
from cti_app.infrastructure.health import InfrastructureReadinessChecker
from cti_app.infrastructure.investigation_runtime_ports import (
    build_investigation_runtime_composition_factory,
    create_external_effect_coordinator,
    describe_tool_inventory,
)
from cti_app.infrastructure.jobs import DramatiqJobDispatcher
from cti_app.infrastructure.pdf_inspection import PdfInspectionCache, PopplerSubprocess
from cti_app.infrastructure.quarantined_capture_source import ProductionQuarantinedCaptureSource
from cti_app.infrastructure.shodan import create_shodan_http_adapter, create_shodan_http_client
from cti_app.infrastructure.typst_compiler import TypstSubprocessCompiler
from cti_app.infrastructure.virustotal import (
    create_virustotal_direct_http_client,
    create_virustotal_http_adapter,
    create_virustotal_http_client,
)
from cti_app.integrations.model_factory import (
    create_bridge_capabilities_provider,
    create_model_gateway,
)
from cti_app.logging import (
    CorrelationIdMiddleware,
    configure_logging,
    get_correlation_id,
    request_query_parameter_names,
)

settings = get_settings()
configure_logging(settings.log_level)


logger = logging.getLogger(__name__)
INVESTIGATION_TASK_SWEEP_LOCK_KEY = "autowork:m24:investigation-task-sweep"
_AUTH_EXEMPT_PATHS = frozenset(
    {
        "/api/identity/status",
        "/api/health/live",
        "/api/health/ready",
    }
)


@asynccontextmanager
async def _instruction_drain_tick_lock(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[bool]:
    """One session-level advisory lock per drain tick (F3-D §3.3).

    The lock only serialises drainers across backend replicas; it protects no
    row another backend path writes, so holding it for the tick is a pure
    coordination choice and cannot block business transactions.  The CAS
    reservation remains the authority: even a lockless second drainer can never
    deliver the same instruction twice.

    The lock lives on one dedicated connection and is released explicitly, so
    the drain tick never leaves an ``idle in transaction`` session open across
    the host I/O of the batch.  That connection is the only owner of the lock:
    an unlock failure invalidates it, because returning it to the pool with the
    lock still held would leak the lock to an unrelated reader.
    """
    engine = session_factory.kw["bind"]
    lock_statement = text(
        "SELECT pg_try_advisory_lock(hashtextextended(CAST(:lock_key AS text), 0))"
    )
    unlock_statement = text(
        "SELECT pg_advisory_unlock(hashtextextended(CAST(:lock_key AS text), 0))"
    )
    lock_parameters = {"lock_key": INSTRUCTION_DRAIN_LOCK_KEY}
    async with engine.connect() as connection:
        granted = bool(await connection.scalar(lock_statement, lock_parameters))
        # End the acquisition transaction; the session lock stays on this
        # connection and is not released by commit.
        await connection.commit()
        try:
            yield granted
        finally:
            if granted:
                try:
                    await connection.scalar(unlock_statement, lock_parameters)
                    await connection.commit()
                except BaseException:
                    with suppress(Exception):
                        await connection.invalidate()
                    raise


async def _instruction_drain_loop(
    service: InstructionDeliveryService,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Drain the instruction queue until shutdown; a bad tick is never fatal."""
    while True:
        try:
            async with _instruction_drain_tick_lock(session_factory) as granted:
                if granted:
                    report = await service.drain_once(
                        limit=settings.m24_instruction_drain_batch_size
                    )
                    if report.delivered or report.refused or report.unknown:
                        logger.info(
                            "instruction drain tick",
                            extra={"event": "m24.instruction_drain.tick", **report.to_payload()},
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # boundary: one failed tick never stops delivery
            logger.warning(
                "instruction drain tick failed",
                extra={"event": "m24.instruction_drain.failed", "error_type": type(exc).__name__},
            )
        await asyncio.sleep(settings.m24_instruction_drain_interval_seconds)


@asynccontextmanager
async def _investigation_task_sweep_tick_lock(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[bool]:
    """Keep multiple backend replicas from issuing the same host teardown."""
    engine = session_factory.kw["bind"]
    statement = text(
        "SELECT pg_try_advisory_lock(hashtextextended(CAST(:lock_key AS text), 0))"
    )
    unlock_statement = text(
        "SELECT pg_advisory_unlock(hashtextextended(CAST(:lock_key AS text), 0))"
    )
    parameters = {"lock_key": INVESTIGATION_TASK_SWEEP_LOCK_KEY}
    async with engine.connect() as connection:
        granted = bool(await connection.scalar(statement, parameters))
        await connection.commit()
        try:
            yield granted
        finally:
            if granted:
                try:
                    await connection.scalar(unlock_statement, parameters)
                    await connection.commit()
                except BaseException:
                    with suppress(Exception):
                        await connection.invalidate()
                    raise


async def _investigation_task_sweep_loop(
    session_factory: async_sessionmaker[AsyncSession],
    host_sessions: HostSessionsPort | None,
    settings: Settings,
) -> None:
    """Run the CAS-protected task/session recovery in the socket-owning backend."""
    while True:
        try:
            async with _investigation_task_sweep_tick_lock(session_factory) as granted:
                if granted:
                    await run_investigation_task_sweep(
                        session_factory,
                        host=host_sessions,
                        settings=settings,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "investigation task sweep failed",
                extra={"event": "m24.task_sweep.failed", "error_type": type(exc).__name__},
            )
        await asyncio.sleep(settings.m24_task_sweep_interval_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    readiness = InfrastructureReadinessChecker(settings)
    production_pacing = ProductionPacingPolicy.from_settings(settings)
    job_engine = create_postgres_engine(settings.postgres_dsn)
    session_factory = create_session_factory(job_engine)

    def uow_factory() -> UnitOfWork:
        return SqlAlchemyUnitOfWork(session_factory)

    model_gateway = create_model_gateway(settings, uow_factory)
    vt_proxy_client: httpx.AsyncClient | None = None
    vt_direct_client: httpx.AsyncClient | None = None
    retrohunt_http_client: httpx.AsyncClient | None = None
    shodan_client: httpx.AsyncClient | None = None
    ghidra_adapter = None
    vt_capabilities = VirusTotalCapabilities(
        file_report=settings.virustotal_file_report_enabled,
        file_relationships=settings.virustotal_object_relationships_enabled,
        intelligence_search=settings.virustotal_intelligence_search_enabled,
        file_download=settings.virustotal_file_download_enabled,
        behaviour_reports=settings.virustotal_behaviour_reports_enabled,
        retrohunt=settings.virustotal_retrohunt_proxy_enabled,
    )
    if (
        settings.virustotal_retrohunt_proxy_enabled
        and settings.virustotal_retrohunt_proxy_base_url
        and settings.virustotal_retrohunt_proxy_allowed_hosts.strip()
    ):
        retrohunt_http_client = httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
        )
    vt_enabled = any(
        (
            settings.virustotal_file_report_enabled,
            settings.virustotal_object_relationships_enabled,
            settings.virustotal_intelligence_search_enabled,
            settings.virustotal_behaviour_reports_enabled,
            settings.virustotal_file_download_enabled,
        )
    )
    vt_adapter = None
    if vt_enabled:
        vt_proxy_client = (
            create_virustotal_http_client(settings)
            if settings.virustotal_proxy_url
            else httpx.AsyncClient()
        )
        if settings.virustotal_api_key and settings.virustotal_file_report_legacy_fallback_enabled:
            vt_direct_client = create_virustotal_direct_http_client(settings)
        vt_adapter = create_virustotal_http_adapter(
            client=vt_proxy_client,
            settings=settings,
            capabilities=vt_capabilities,
            direct_client=vt_direct_client,
            routing_policy=(
                None if settings.virustotal_proxy_url else VirusTotalRoutingPolicy(routes={})
            ),
        )
    shodan_enabled = settings.shodan_api_key is not None and any(
        (
            settings.shodan_host_enabled,
            settings.shodan_search_enabled,
            settings.shodan_domain_enabled,
            settings.shodan_count_enabled,
        )
    )
    shodan_adapter = None
    if shodan_enabled:
        shodan_client = create_shodan_http_client(settings)
        shodan_adapter = create_shodan_http_adapter(client=shodan_client, settings=settings)
    if settings.ghidra_enabled:
        ghidra_adapter = create_ghidra_mcp_http_adapter(settings)
        await ghidra_adapter.probe()
    blob_store = MinioBlobStore(
        Minio(
            settings.s3_endpoint,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            secure=settings.s3_secure,
        ),
        physical_bucket=settings.s3_bucket,
    )
    external_effect_coordinator = create_external_effect_coordinator(
        session_factory, blob_store=blob_store
    )
    selection_service = SelectionService(
        uow_factory,
        materializer=SubjectWorkspaceMaterializer(blob_store),
        workspace_root=settings.subject_workspace_root,
    )
    production_diagnostics = DiagnosticsLog.from_env(settings.diagnostics_log_root)
    # Exactly one bridge capabilities provider for this process: it also
    # doubles as the ConversationSessionCloser (archive_conversation) that
    # closes the exact live Temporary Chat browser session — construct it
    # once and inject the same instance everywhere it's needed.
    bridge_provider = create_bridge_capabilities_provider(settings)
    cumulative_discovery_service = CumulativeDiscoveryService(
        uow_factory,
        planner=ChatGptMergePlanner(
            model_gateway,
            bridge_capabilities_provider=bridge_provider,
        ),
        diagnostics=production_diagnostics,
    )
    job_service: JobService
    job_dispatcher: DramatiqJobDispatcher

    async def enqueue_discovery_reconciliation(
        batch: object, input_mode: object, actor_id: str
    ) -> object:
        from cti_app.domain.discovery import DiscoveryBatch
        from cti_app.domain.discovery_cumulative import DiscoveryInputMode

        if not isinstance(batch, DiscoveryBatch) or not isinstance(input_mode, DiscoveryInputMode):
            raise TypeError("Invalid discovery reconciliation request")
        return await ensure_discovery_reconciliation_job(
            batch,
            input_mode=input_mode,
            actor_id=actor_id,
            cumulative_discovery_service=cumulative_discovery_service,
            job_service=job_service,
            job_dispatcher=job_dispatcher,
            correlation_id=get_correlation_id(),
        )

    async def replan_discovery_intake(parameters: ReconcileDiscoveryParameters) -> object:
        # Parent snapshot is part of the key: the bare key was already claimed by this
        # intake's first reconciliation, so a retry against a moved-on state needs a new one.
        parent = parameters.expected_parent_snapshot_id
        key = f"reconcile-discovery:{parameters.intake_id}:{parent or 'root'}"
        try:
            job = await job_service.submit(
                kind=RECONCILE_DISCOVERY_JOB_KIND,
                aggregate_type="edition",
                aggregate_id=parameters.edition_id,
                idempotency_key=key,
                correlation_id=get_correlation_id(),
                input_parameters=parameters.model_dump(mode="json"),
                max_attempts=3,
                actor_id=parameters.actor_id,
            )
            await job_dispatcher.dispatch(job.id)
            return job
        except DuplicateJobError as exc:
            return await job_service.get(exc.existing_job_id)

    cumulative_discovery_service.set_replan_intake(replan_discovery_intake)
    fusion_service = FusionService(
        uow_factory,
        replan_intake=replan_discovery_intake,
    )

    discovery_service = DiscoveryService(
        uow_factory,
        model_gateway,
        archive=model_gateway,
        bridge_capabilities_provider=bridge_provider,
        after_persisted_batch=enqueue_discovery_reconciliation,
        background_poll_interval_seconds=settings.discovery_bridge_poll_interval_seconds,
    )
    manual_source_edit_service = ManualSourceEditService(
        uow_factory, model_gateway, cumulative_discovery_service
    )
    collection_service = create_subject_collection_service(
        settings=settings,
        uow_factory=uow_factory,
        blob_store=blob_store,
        model_gateway=model_gateway,
    )
    collection_review_service = CollectionReviewService(
        uow_factory,
        blob_store,
    )
    model_conversation_service = ModelConversationService(
        uow_factory,
        model_gateway,
        blob_store,
        retention_days=settings.model_conversation_retention_days,
        conversation_session_closer=bridge_provider,
        visible_recovery_transport=bridge_provider,
    )
    investigation_model_gateway = create_model_gateway(
        settings,
        uow_factory,
        external_effect_coordinator=external_effect_coordinator,
    )
    investigation_model_conversation_service = ModelConversationService(
        uow_factory,
        investigation_model_gateway,
        blob_store,
        retention_days=settings.model_conversation_retention_days,
        conversation_session_closer=bridge_provider,
        visible_recovery_transport=bridge_provider,
    )

    blob_catalog = BlobCatalogService(blob_store, uow_factory)
    goodware_service = GoodwareService(blob_catalog, uow_factory)
    await goodware_service.check_startup()
    production_artifact_store = publication_runtime.build_production_artifact_store(blob_catalog)
    network_capture_import_service = NetworkCaptureImportService(
        uow_factory=uow_factory,
        blob_catalog=blob_catalog,
        settings=settings,
    )
    rule_corpus_import_service = ManualRuleCorpusImportService(
        uow_factory=uow_factory,
        blob_catalog=blob_catalog,
        artifact_store=production_artifact_store,
        settings=settings,
    )
    vt_observations = (
        VirusTotalObservationService(blob_catalog, uow_factory) if vt_adapter is not None else None
    )
    investigation_runtime_composition = build_investigation_runtime_composition_factory(
        settings,
        uow_factory=uow_factory,
        session_factory=session_factory,
        external_effect_coordinator=external_effect_coordinator,
        blob_store=blob_store,
        blob_catalog=blob_catalog,
        artifact_store=production_artifact_store,
        model_conversations=investigation_model_conversation_service,
        vt_adapter=vt_adapter,
        vt_capabilities=vt_capabilities,
        vt_observations=vt_observations,
        shodan_adapter=shodan_adapter,
        ghidra_adapter=ghidra_adapter,
        network_quarantine_factory=lambda investigation_id: ProductionQuarantinedCaptureSource(
            uow_factory=uow_factory,
            blob_catalog=blob_catalog,
            settings=settings,
            investigation_id=investigation_id,
        ),
        retrohunt_http_client=retrohunt_http_client,
    )
    investigation_composition_factory = investigation_runtime_composition.composition_factory
    investigation_runner = make_investigation_runner(
        uow_factory,
        investigation_composition_factory,
    )
    pdf_inspection_cache = PdfInspectionCache(settings.pdf_inspection_cache_root)
    pdf_inspection_source_repository = SqlAlchemyPdfInspectionSourceRepository(session_factory)
    pdf_inspection_service = PdfInspectionService(
        pdf_inspection_source_repository,
        production_artifact_store,
        PopplerSubprocess(),
        pdf_inspection_cache,
    )
    render_input_inspection_service = RenderInputInspectionService(
        pdf_inspection_source_repository,
        production_artifact_store,
        pdf_inspection_service,
        pdf_inspection_cache,
    )
    production_checkpoint = EditionProductionCheckpointService(
        uow_factory,
        production_artifact_store,
        settings.edition_workspace_root,
        diagnostics=production_diagnostics,
    )
    edition_workspace_materializer = EditionWorkspaceMaterializer(settings.edition_workspace_root)
    edition_release_rematerializer = EditionReleaseRematerializationService(
        uow_factory,
        production_artifact_store,
        edition_workspace_materializer,
    )
    publication_assembly = EditionAssemblyService(
        uow_factory,
        production_artifact_store,
    )
    typst_paths = publication_runtime.resolve_typst_bundle_paths()
    chp_typst_root, font_bundle_root, typst_fonts_lock_path = typst_paths
    typst_compiler = TypstSubprocessCompiler()
    media_asset_store = MediaAssetStore(production_artifact_store, uow_factory)
    edition_typst_renderer = EditionTypstRenderer()
    edition_render_service = EditionRenderService(
        uow_factory=uow_factory,
        artifact_store=production_artifact_store,
        media_asset_store=media_asset_store,
        renderer=edition_typst_renderer,
        compiler=typst_compiler,
        chp_typst_root=chp_typst_root,
        font_bundle_root=font_bundle_root,
        typst_fonts_lock_path=typst_fonts_lock_path,
        mapping_cache=pdf_inspection_cache,
    )
    edition_preview_pdf_renderer = EditionPreviewPdfRenderer(
        renderer=edition_typst_renderer,
        media_asset_store=media_asset_store,
        compiler=typst_compiler,
        chp_typst_root=chp_typst_root,
        font_bundle_root=font_bundle_root,
        typst_fonts_lock_path=typst_fonts_lock_path,
        mapping_cache=pdf_inspection_cache,
    )
    publication_runtime_services = publication_runtime.build_publication_runtime_services(
        uow_factory=uow_factory,
        artifact_store=production_artifact_store,
        settings=settings,
        media_asset_store=media_asset_store,
        typst_compiler=typst_compiler,
        typst_paths=typst_paths,
        mapping_cache=pdf_inspection_cache,
    )
    publication_render_service = publication_runtime_services.render_service
    subject_content_service = publication_runtime_services.subject_content_service
    production_chain = ProductionStageChain(production_pacing)
    job_dispatcher = DramatiqJobDispatcher()
    registry = create_job_registry(
        model_gateway,
        discovery_service,
        collection_service,
        uow_factory,
        production_chain=production_chain,
        production_artifact_store=production_artifact_store,
        production_diagnostics=production_diagnostics,
        cumulative_discovery_service=cumulative_discovery_service,
        production_checkpoint=production_checkpoint,
        publication_assembly=publication_assembly,
        edition_render_service=edition_render_service,
        job_dispatcher=job_dispatcher,
        bridge_transport=bridge_provider,
        production_diagram_compiler=D2DiagramCompiler(),
        production_chart_compiler=AnalyticChartRenderer(),
        edition_release_rematerializer=edition_release_rematerializer,
        investigation_runner=investigation_runner,
    )
    app.state.readiness = readiness
    app.state.uow_factory = uow_factory
    app.state.goodware_service = goodware_service
    app.state.blob_store = blob_store
    app.state.production_artifact_store = production_artifact_store
    app.state.pdf_inspection_service = pdf_inspection_service
    app.state.pdf_inspection_cache = publication_runtime_services.mapping_cache
    app.state.typst_compiler = publication_runtime_services.typst_compiler
    app.state.render_input_inspection_service = render_input_inspection_service
    app.state.media_asset_store = media_asset_store
    app.state.subject_content_service = subject_content_service
    app.state.publication_render_service = publication_render_service
    app.state.production_diagnostics = production_diagnostics
    app.state.production_pacing = production_pacing
    job_service = JobService(uow_factory, registry)
    discovery_run_service = DiscoveryRunService(uow_factory, job_service, job_dispatcher)
    # Registry must exist before the service consuming it, so bind only once both are ready.
    production_chain.bind(job_service, job_dispatcher)
    app.state.job_service = job_service
    app.state.job_dispatcher = job_dispatcher
    app.state.edition_service = EditionService(uow_factory)
    app.state.subject_service = SubjectService(uow_factory)
    app.state.network_capture_import_service = network_capture_import_service
    app.state.rule_corpus_import_service = rule_corpus_import_service
    app.state.model_gateway = model_gateway
    app.state.external_effect_coordinator = external_effect_coordinator
    app.state.bridge_capabilities_provider = bridge_provider
    app.state.model_conversation_service = model_conversation_service
    app.state.investigation_composition_factory = investigation_composition_factory
    app.state.investigation_runtime_composition = investigation_runtime_composition
    app.state.investigation_tool_inventory = describe_tool_inventory(
        investigation_runtime_composition
    )
    app.state.discovery_service = discovery_service
    app.state.discovery_run_service = discovery_run_service
    app.state.cumulative_discovery_service = cumulative_discovery_service
    app.state.fusion_service = fusion_service
    app.state.selection_service = selection_service
    app.state.manual_source_edit_service = manual_source_edit_service
    app.state.collection_service = collection_service
    app.state.collection_review_service = collection_review_service
    # One resolver for the detail, the adjudication and the projection: an
    # analyst can only include a value the projection will find again.
    repair_payload_resolver = ProductionRepairPayloadResolver(model_gateway)
    app.state.production_repair_payload_resolver = repair_payload_resolver
    production_repair_issue_service = ProductionRepairIssueService(
        uow_factory, production_artifact_store, repair_payload_resolver
    )
    app.state.production_repair_issue_service = production_repair_issue_service
    app.state.edition_composition_service = EditionCompositionService(
        uow_factory, repair_issue_reader=production_repair_issue_service
    )
    app.state.edition_review_service = EditionReviewService(
        uow_factory, production_repair_issue_service
    )
    app.state.edition_repair_read_service = EditionRepairReadService(
        uow_factory, production_repair_issue_service
    )
    app.state.production_repair_decision_service = ProductionRepairDecisionService(uow_factory)
    app.state.production_reference_repair_service = ProductionReferenceRepairService(
        uow_factory, production_artifact_store
    )
    app.state.production_repair_projection_service = ProductionRepairProjectionService(
        uow_factory, production_artifact_store, payload_resolver=repair_payload_resolver
    )
    app.state.production_checkpoint = production_checkpoint
    app.state.production_repair_materialization_service = (
        create_production_repair_materialization_service(
            uow_factory,
            projection_service=app.state.production_repair_projection_service,
            checkpoint_service=production_checkpoint,
            artifact_store=production_artifact_store,
            diagnostics=production_diagnostics,
        )
    )
    app.state.production_repair_adjudication_service = ProductionRepairAdjudicationService(
        uow_factory,
        production_repair_issue_service,
        app.state.production_repair_decision_service,
        production_artifact_store,
    )
    app.state.edition_publication_service = EditionPublicationService(
        uow_factory,
        production_artifact_store,
        job_service=job_service,
        job_dispatcher=job_dispatcher,
        repair_issue_reader=production_repair_issue_service,
    )
    app.state.production_control_view_service = ProductionControlViewService(
        uow_factory,
        repair_issue_service=production_repair_issue_service,
        review_service=app.state.edition_review_service,
        publication_service=app.state.edition_publication_service,
    )
    app.state.edition_preview_service = EditionPreviewService(
        uow_factory,
        production_artifact_store,
        repair_issue_reader=production_repair_issue_service,
        pdf_renderer=edition_preview_pdf_renderer,
    )
    app.state.edition_rule_archive_service = EditionRuleArchiveService(
        uow_factory,
        production_artifact_store,
    )
    app.state.edition_release_rematerializer = edition_release_rematerializer
    # M24: host session runtime (fail closed when the workspace agent is unconfigured).
    agent_session_runtime = build_session_runtime(app.state, settings)
    app.state.agent_session_runtime = agent_session_runtime
    app.state.agentic_operator_port = agent_session_runtime.operator
    app.state.agent_session_secret_delivery = agent_session_runtime.secret_delivery
    app.state.host_sessions = agent_session_runtime.host_sessions
    # M24.1 ID-2: the backend-owned instruction drain (D3). Only a configured
    # host runtime can deliver, so the loop does not exist otherwise; the
    # service is mounted for the routes that compose a SessionService.
    instruction_delivery: InstructionDeliveryService | None = None
    instruction_drain_task: asyncio.Task[None] | None = None
    if agent_session_runtime.host_sessions is not None:
        instruction_delivery = InstructionDeliveryService(
            uow_factory=cast(
                Callable[[], InstructionDeliveryUnitOfWork],
                uow_factory,
            ),
            host=agent_session_runtime.host_sessions,
            notes=WorkspaceNoteCatalog(
                uow_factory=cast(Callable[[], TransferUnitOfWork], uow_factory)
            ),
            disclosure=build_session_disclosure_checker(
                uow_factory=cast(Callable[[], SessionDisclosureUnitOfWork], uow_factory),
                article_snapshots=investigation_composition_factory.article_snapshots,
                settings=settings,
                effective_policy_for=(
                    investigation_composition_factory.osint_open_policy_service.effective_for_investigation
                ),
            ),
            grace_seconds=settings.m24_instruction_delivery_grace_seconds,
            batch_size=settings.m24_instruction_drain_batch_size,
        )
        instruction_drain_task = asyncio.create_task(
            _instruction_drain_loop(instruction_delivery, settings, session_factory),
            name="m24-instruction-drain",
        )
    app.state.instruction_delivery_service = instruction_delivery
    investigation_task_sweep_task = asyncio.create_task(
        _investigation_task_sweep_loop(
            session_factory,
            agent_session_runtime.host_sessions,
            settings,
        ),
        name="m24-investigation-task-sweep",
    )
    yield
    investigation_task_sweep_task.cancel()
    with suppress(asyncio.CancelledError):
        await investigation_task_sweep_task
    if instruction_drain_task is not None:
        instruction_drain_task.cancel()
        with suppress(asyncio.CancelledError):
            await instruction_drain_task
    await agent_session_runtime.aclose()
    await readiness.close()
    if vt_direct_client is not None:
        await vt_direct_client.aclose()
    if vt_proxy_client is not None:
        await vt_proxy_client.aclose()
    if retrohunt_http_client is not None:
        await retrohunt_http_client.aclose()
    if shodan_client is not None:
        await shodan_client.aclose()
    if ghidra_adapter is not None:
        await ghidra_adapter.aclose()
    await job_engine.dispose()


def create_app() -> FastAPI:
    application = FastAPI(title="CTI Bulletin API", version="0.1.0", lifespan=lifespan)
    settings = get_settings()
    identity_provider = (
        StaticTokenIdentityProvider(
            settings.operator_api_token.get_secret_value()
            if settings.operator_api_token is not None
            else None,
            operator_client_token=(
                settings.operator_client_api_token.get_secret_value()
                if settings.operator_client_api_token is not None
                else None
            ),
        )
        if settings.operator_api_token is not None or settings.operator_client_api_token is not None
        else LocalIdentityProvider()
    )
    if identity_provider.mode == "local":
        validate_local_identity_bind(app_env=settings.app_env, bind_host=settings.api_bind_host)
    application.state.identity_provider = identity_provider
    application.state.settings = settings
    request_failures = DiagnosticsLog.from_env(settings.diagnostics_log_root)

    environment_is_protected = settings.app_env.strip().casefold() in PROTECTED_APP_ENVIRONMENTS

    @application.middleware("http")
    async def identity_safety_guard(
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        if not request.url.path.startswith("/api/") or request.url.path in _AUTH_EXEMPT_PATHS:
            return await call_next(request)

        provider = request.app.state.identity_provider
        if isinstance(provider, StaticTokenIdentityProvider):
            identity = provider.identity_for_authorization(request.headers.get("authorization"))
            if identity is None and _agent_signed_route(
                request.method, request.url.path, request.headers
            ):
                # ADR-0011 D7: the host tool shim holds no operator token. The route
                # itself verifies the per-session HMAC; this request carries no human
                # and no operator-client authority.
                request.state.identity = Identity(
                    actor_id="agent-session-unverified", scopes=frozenset()
                )
                return await call_next(request)
            if identity is None:
                return JSONResponse(
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                    content={"detail": {"code": "operator_token_required"}},
                )
        else:
            identity = await provider.current()
        request.state.identity = identity
        if identity.has_scope(IdentityScope.OPERATOR_CLIENT) and not _operator_client_route_allowed(
            request.method, request.url.path
        ):
            return JSONResponse(
                status_code=403,
                content={"detail": {"code": "operator_client_scope_denied"}},
            )
        provider_mode = getattr(provider, "mode", "custom")
        if environment_is_protected and provider_mode == "local":
            server = request.scope.get("server")
            server_host = server[0] if isinstance(server, tuple) and server else None
            if not isinstance(server_host, str) or not is_loopback_bind_host(server_host):
                logger.error(
                    "operator_identity_refused_exposed_bind",
                    extra={
                        "event": "operator_identity.exposed_bind_refused",
                        "identity_mode": "local",
                        "identity_verified": False,
                    },
                )
                return JSONResponse(
                    status_code=503,
                    content={"detail": {"code": "local_identity_requires_loopback_bind"}},
                )
        if not identity.has_scope(IdentityScope.OPERATOR_CLIENT) and not is_human_actor_id(
            identity.actor_id
        ):
            return JSONResponse(
                status_code=403,
                content={"detail": {"code": "human_operator_identity_required"}},
            )

        return await call_next(request)

    @application.get("/api/identity/status")
    async def operator_identity_status(request: Request) -> dict[str, object]:
        provider = request.app.state.identity_provider
        identity = getattr(request.state, "identity", None)
        if identity is None and isinstance(provider, StaticTokenIdentityProvider):
            identity = provider.identity_for_authorization(request.headers.get("authorization"))
        if identity is None:
            identity = await provider.current()
        mode_value = getattr(provider, "mode", "custom")
        mode = (
            mode_value
            if isinstance(mode_value, str) and mode_value in {"local", "authenticated", "custom"}
            else "custom"
        )
        verified = bool(getattr(provider, "verified", False))
        human_identity = (
            not identity.has_scope(IdentityScope.OPERATOR_CLIENT)
            and identity.has_scope(IdentityScope.HUMAN_OPERATOR)
            and is_human_actor_id(identity.actor_id)
        )
        server = request.scope.get("server")
        server_host = server[0] if isinstance(server, tuple) and server else None
        bind_host = server_host if isinstance(server_host, str) else settings.api_bind_host
        loopback = is_loopback_bind_host(bind_host)
        authenticated = mode == "authenticated" and verified
        local_approvals_allowed = mode == "local" and not environment_is_protected and loopback
        if mode == "local":
            identity_scope = "local-isolated" if loopback else "local-unverified"
        else:
            identity_scope = mode
        return {
            "schema_version": "operator-identity-status.v1",
            "mode": mode,
            "verified": verified,
            "identity_scope": identity_scope,
            "human_identity": human_identity,
            "approvals_allowed": human_identity and (authenticated or local_approvals_allowed),
            "bind_scope": "loopback" if loopback else "exposed",
            "warning": (
                "Identité locale non vérifiée; accès local isolé uniquement sur loopback."
                if mode == "local"
                else None
            ),
        }

    if identity_provider.mode == "local":
        logger.warning(
            "operator_identity_local_unverified",
            extra={
                "event": "operator_identity.local_unverified",
                "identity_mode": identity_provider.mode,
                "identity_verified": identity_provider.verified,
                "bind_scope": (
                    "loopback" if is_loopback_bind_host(settings.api_bind_host) else "exposed"
                ),
            },
        )

    def record_request_failure(request: Request, error: BaseException) -> None:
        # Keyed by correlation id, not a domain id: at this level that's all we know, and
        # it's what the browser traces back through. The endpoint's own event carries the rest.
        request_failures.record_failure(
            event="http.request_failed",
            run_id=uuid5(NAMESPACE_URL, f"http-request:{get_correlation_id()}"),
            stage="http",
            correlation_id=get_correlation_id(),
            error=error,
            http_method=request.method,
            http_path=request.url.path,
            http_query=request_query_parameter_names(request),
        )

    application.add_middleware(CorrelationIdMiddleware, on_failure=record_request_failure)
    application.include_router(health_router)
    application.include_router(editions_router)
    application.include_router(discovery_router)
    application.include_router(discovery_candidate_router)
    application.include_router(discovery_recovery_router)
    application.include_router(merge_runs_router)
    application.include_router(fusion_router)
    application.include_router(jobs_router)
    application.include_router(collection_router)
    application.include_router(model_conversations_router)
    application.include_router(investigation_router)
    application.include_router(investigation_bootstrap_router)
    application.include_router(investigation_bootstrap_envelope_router)
    application.include_router(investigation_plans_router)
    application.include_router(investigation_handoffs_router)
    application.include_router(investigation_contributions_router)
    application.include_router(investigation_tasks_router)
    application.include_router(investigation_task_consultations_router)
    application.include_router(investigation_article_router)
    application.include_router(investigation_observation_excerpts_router)
    application.include_router(investigation_transfers_router)
    application.include_router(agent_sessions_router)
    application.include_router(agentic_tools_router)
    application.include_router(opinion_note_proposals_router)
    application.include_router(investigation_workspace_router)
    application.include_router(investigation_workspace_notes_router)
    application.include_router(osint_policy_router)
    application.include_router(investigation_captures_router)
    application.include_router(investigation_captures_legacy_router)
    application.include_router(investigation_rule_corpus_router)
    application.include_router(production_router)
    application.include_router(production_control_router)
    application.include_router(publication_router)
    application.include_router(pdf_inspection_router)
    application.include_router(typst_input_inspection_router)
    application.include_router(selection_router)
    application.include_router(subjects_router)
    application.include_router(editorial_workspace_router)
    application.include_router(subject_content_router)
    application.include_router(detection_router)
    application.include_router(analyst_opinion_router)
    application.include_router(workspace_agent_router)
    return application


def _agent_signed_route(method: str, path: str, headers: Mapping[str, str]) -> bool:
    """True for the exact POST routes the per-session tool shim signs (ADR-0011 D7)."""
    if not headers.get("x-autowork-agent-session") or not headers.get("x-autowork-agent-signature"):
        return False
    parts = path.strip("/").split("/")
    if len(parts) < 4 or parts[:2] != ["api", "investigations"]:
        return False
    try:
        UUID(parts[2])
    except ValueError:
        return False
    rest = parts[3:]
    if method == "POST" and rest == ["handoffs"]:
        return True
    if (
        method == "POST"
        and len(rest) == 3
        and rest[0] == "agent-sessions"
        # collect and reconcile are D7 host-shim actions too: the supervisor
        # calls them with the per-session HMAC and no operator token.
        and rest[2] in {"tool-calls", "instructions", "collect", "reconcile"}
    ):
        return _is_uuid(rest[1])
    if method == "POST" and len(rest) == 3 and rest[0] == "tasks" and rest[2] == "commands":
        return _is_uuid(rest[1])
    return False


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def _operator_client_route_allowed(method: str, path: str) -> bool:
    parts = path.strip("/").split("/")
    if method == "GET" and parts == ["api", "v1", "network-captures", "capabilities"]:
        return True
    if (
        method == "GET"
        and len(parts) == 5
        and parts[:3] == ["api", "v1", "investigations"]
        and parts[4] == "network-captures"
    ):
        try:
            UUID(parts[3])
        except ValueError:
            return False
        return True
    if len(parts) < 3 or parts[:2] != ["api", "investigations"]:
        return False
    try:
        UUID(parts[2])
    except ValueError:
        return False
    if method == "GET" and len(parts) == 4 and parts[3] == "operator-status":
        return True
    if (
        method == "POST"
        and len(parts) == 7
        and parts[3:5] == ["operator", "invocations"]
        and parts[6] == "reconcile"
    ):
        try:
            UUID(parts[5])
        except ValueError:
            return False
        return True
    if method == "GET" and len(parts) == 3:
        return True
    if method == "GET" and len(parts) == 5 and parts[3:] == ["operator", "context"]:
        return True
    if (
        method == "GET"
        and len(parts) == 4
        and parts[3]
        in {
            "pivots",
            "experiments",
            "envelope",
            "samples",
            "opinion",
            "detections",
            "network-captures",
        }
    ):
        return True
    if method == "GET" and len(parts) == 5 and parts[3:] == ["rule-corpus", "imports"]:
        return True
    if (
        method == "POST"
        and len(parts) == 5
        and tuple(parts[3:])
        in {
            ("rule-corpus", "imports"),
            ("rule-corpus", "roles"),
            ("rule-corpus", "holdout-designations"),
        }
    ):
        return True
    if (
        method == "GET"
        and len(parts) == 7
        and parts[3:6] == ["operator", "context", "section"]
        and parts[6]
    ):
        return True
    if (
        method == "GET"
        and len(parts) == 6
        and parts[3:5] == ["operator", "observations"]
        and parts[5]
    ):
        return True
    return bool(
        method == "POST"
        and len(parts) == 6
        and parts[3:5] == ["operator", "tools"]
        and parts[5]
        and parts[5] != "sample.set_qualification"
    )


app = create_app()
