from typing import cast

from minio import Minio

from cti_app.application.blobs import BlobCatalogService
from cti_app.application.diagnostics import DiagnosticsLog
from cti_app.application.external_effects import ExternalEffectCoordinator
from cti_app.application.model_gateway import (
    ModelGateway,
    ModelRouter,
    ModelRoutingHint,
    ModelRunUnitOfWorkFactory,
)
from cti_app.application.persistence import UnitOfWorkFactory
from cti_app.config import Settings
from cti_app.domain.model_runs import ModelBackend, ModelProvider, ModelRole
from cti_app.infrastructure.blob_storage.minio import MinioBlobStore
from cti_app.integrations.models import (
    BlobModelOutputStore,
    ChatGPTBridgeClient,
    FakeModelAdapter,
    HttpChatCompletionsTransport,
    OpenAIBridgeAttachmentAdapter,
    OpenAICompatibleChatAdapter,
    OpenAIResearchAdapter,
    OpenAIStructuredAdapter,
    QwenAdapter,
    create_coordinated_http_responses_transport,
)


def create_model_gateway(
    settings: Settings,
    uow_factory: UnitOfWorkFactory,
    *,
    external_effect_coordinator: ExternalEffectCoordinator | None = None,
) -> ModelGateway:
    if settings.model_force_adapter != "auto" and settings.app_env != "development":
        raise ValueError("A forced model adapter is allowed only in development")
    bridge_api_key = _secret_value(settings.openai_bridge_api_key)
    bridge_timeout_seconds = max(
        settings.openai_bridge_wait_timeout_seconds,
        settings.openai_bridge_wait_timeout_research_seconds,
    )
    bridge_connect_timeout_seconds = settings.openai_bridge_connect_timeout_seconds
    bridge_capabilities_timeout_seconds = settings.openai_bridge_capabilities_timeout_seconds
    if external_effect_coordinator is None:
        bridge_transport = ChatGPTBridgeClient(
            settings.openai_bridge_base_url,
            api_key=bridge_api_key,
            timeout_seconds=bridge_timeout_seconds,
            connect_timeout_seconds=bridge_connect_timeout_seconds,
            capabilities_timeout_seconds=bridge_capabilities_timeout_seconds,
        )
    else:
        bridge_transport = create_coordinated_http_responses_transport(
            settings.openai_bridge_base_url,
            coordinator=external_effect_coordinator,
            api_key=bridge_api_key,
            timeout_seconds=bridge_timeout_seconds,
            connect_timeout_seconds=bridge_connect_timeout_seconds,
            capabilities_timeout_seconds=bridge_capabilities_timeout_seconds,
        )
    qwen_transport = HttpChatCompletionsTransport(
        settings.qwen_base_url,
        api_key=_secret_value(settings.qwen_api_key),
        timeout_seconds=max(
            settings.model_request_timeout_seconds,
            settings.model_request_timeout_research_seconds,
        ),
        provider="qwen",
    )
    webai_transport = HttpChatCompletionsTransport(
        settings.webai_base_url,
        api_key=_secret_value(settings.webai_api_key),
        timeout_seconds=max(
            settings.model_request_timeout_seconds,
            settings.model_request_timeout_research_seconds,
        ),
        provider="gemini",
    )
    openai_research = OpenAIResearchAdapter(bridge_transport, model=settings.openai_research_model)
    openai_structured = OpenAIStructuredAdapter(
        bridge_transport, model=settings.openai_structured_model
    )
    openai_drafting = OpenAIResearchAdapter(bridge_transport, model=settings.openai_drafting_model)
    openai_attachments = OpenAIBridgeAttachmentAdapter(
        bridge_transport, model=settings.openai_drafting_model
    )
    # Drafting structuré : même modèle que le drafting textuel, mais un transport
    # qui porte le contrat JSON (le bridge valide côté client, pas nativement).
    openai_structured_drafting = OpenAIStructuredAdapter(
        bridge_transport, model=settings.openai_drafting_model
    )
    openai_critic = OpenAIResearchAdapter(bridge_transport, model=settings.openai_critic_model)
    qwen = QwenAdapter(
        qwen_transport,
        model=settings.qwen_model,
        is_external=settings.qwen_is_external,
    )
    gemini = OpenAICompatibleChatAdapter(
        webai_transport,
        provider=ModelProvider.GEMINI,
        backend=ModelBackend.GEMINI_WEBAI,
        model=settings.webai_model,
        is_external=settings.webai_is_external,
        # Fail-closed: no structured contract is defined for Gemini WebAI yet,
        # so STRUCTURED_EXTRACTION routed here fails before any network call.
    )
    fake = FakeModelAdapter()
    force_aliases = {"openai": "chatgpt_bridge", "gemini": "gemini_webai"}
    forced = (
        ModelBackend(force_aliases.get(settings.model_force_adapter, settings.model_force_adapter))
        if settings.model_force_adapter != "auto"
        else None
    )
    routing = {
        hint: ModelBackend(value)
        for hint, value in {
            ModelRoutingHint.WEB_RESEARCH: settings.model_route_web_research,
            ModelRoutingHint.BULK_EXTRACTION: settings.model_route_bulk_extraction,
            ModelRoutingHint.AMBIGUOUS_CLUSTERING: settings.model_route_ambiguous_clustering,
            ModelRoutingHint.STANDARD_DRAFT: settings.model_route_standard_draft,
            ModelRoutingHint.PREMIUM_SYNTHESIS: settings.model_route_premium_synthesis,
            ModelRoutingHint.EDITORIAL_ENRICHMENT: settings.model_route_editorial_enrichment,
            ModelRoutingHint.CRITIQUE: settings.model_route_critique,
            ModelRoutingHint.DISCOVERY_MERGE: settings.model_route_discovery_merge,
        }.items()
    }
    router = ModelRouter(
        openai_research=openai_research,
        openai_structured=openai_structured,
        openai_drafting=openai_drafting,
        openai_attachments=openai_attachments,
        openai_structured_drafting=openai_structured_drafting,
        openai_critic=openai_critic,
        qwen=qwen,
        gemini=gemini,
        fake=fake,
        forced_backend=forced,
        routing=routing,
    )
    minio_client = Minio(
        settings.s3_endpoint,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        secure=settings.s3_secure,
    )
    blob_store = MinioBlobStore(minio_client, physical_bucket=settings.s3_bucket)
    output_store = BlobModelOutputStore(BlobCatalogService(blob_store, uow_factory))
    return ModelGateway(
        router,
        cast(ModelRunUnitOfWorkFactory, uow_factory),
        output_store,
        diagnostics=DiagnosticsLog.from_env(settings.diagnostics_log_root),
        background_wait_timeout_seconds=settings.model_background_wait_timeout_seconds,
        background_idle_timeout_seconds=settings.model_background_idle_timeout_seconds,
        background_wait_timeout_seconds_by_role={
            ModelRole.RESEARCH: (
                settings.model_background_wait_timeout_research_seconds
                or settings.model_background_wait_timeout_seconds
            ),
        },
        background_idle_timeout_seconds_by_role={
            ModelRole.RESEARCH: (
                settings.model_background_idle_timeout_research_seconds
                or settings.model_background_idle_timeout_seconds
            ),
        },
        request_timeout_seconds_by_role={
            ModelRole.RESEARCH: settings.model_request_timeout_research_seconds,
            ModelRole.DRAFTING: settings.model_request_timeout_seconds,
            ModelRole.STRUCTURED_EXTRACTION: settings.model_request_timeout_seconds,
            ModelRole.CRITIC: settings.model_request_timeout_seconds,
        },
        bridge_wait_timeout_seconds_by_role={
            ModelRole.RESEARCH: settings.openai_bridge_wait_timeout_research_seconds,
            ModelRole.DRAFTING: settings.openai_bridge_wait_timeout_seconds,
            ModelRole.STRUCTURED_EXTRACTION: settings.openai_bridge_wait_timeout_seconds,
            ModelRole.CRITIC: settings.openai_bridge_wait_timeout_seconds,
        },
        model_output_max_bytes=settings.model_output_max_bytes,
    )


def create_bridge_capabilities_provider(settings: Settings) -> ChatGPTBridgeClient:
    # Cette instance sert deux usages aux budgets opposés : la sonde
    # `/bridge/capabilities`, qui doit rester quasi instantanée et sans rejeu,
    # et la fermeture de session, qui pilote le navigateur. Chaque appel porte
    # désormais son propre budget ; `timeout_seconds` n'est plus qu'un
    # défaut de sécurité.
    return ChatGPTBridgeClient(
        settings.openai_bridge_base_url,
        api_key=_secret_value(settings.openai_bridge_api_key),
        timeout_seconds=settings.openai_bridge_archive_timeout_seconds,
        connect_timeout_seconds=settings.openai_bridge_connect_timeout_seconds,
        capabilities_timeout_seconds=settings.openai_bridge_capabilities_timeout_seconds,
        archive_timeout_seconds=settings.openai_bridge_archive_timeout_seconds,
    )


def _secret_value(secret: object | None) -> str | None:
    if secret is None:
        return None
    getter = getattr(secret, "get_secret_value", None)
    if not callable(getter):
        return None
    value = getter()
    return value or None
