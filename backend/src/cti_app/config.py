from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from cti_app.domain.investigation_task import TaskLimits

_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.ASCII)
VIRUSTOTAL_DOWNLOAD_REQUIRED_CDN_HOST = "vtsamples.commondatastorage.googleapis.com"
DOTNET_ANALYSIS_DEFAULT_ADDRESS_SPACE_LIMIT_BYTES = 8 * 1024**3
DOTNET_ANALYSIS_MIN_ADDRESS_SPACE_LIMIT_BYTES = 8 * 1024**3
DOTNET_ANALYSIS_MAX_ADDRESS_SPACE_LIMIT_BYTES = 32 * 1024**3
DOTNET_GC_HEAP_HARD_LIMIT = "0x10000000"
DOTNET_GC_CONCURRENT = "0"
APK_ANALYSIS_DEFAULT_ADDRESS_SPACE_LIMIT_BYTES = 8 * 1024**3
APK_ANALYSIS_MIN_ADDRESS_SPACE_LIMIT_BYTES = 8 * 1024**3
APK_ANALYSIS_MAX_ADDRESS_SPACE_LIMIT_BYTES = 32 * 1024**3


def _normalize_download_host_list(value: str) -> frozenset[str]:
    hosts: set[str] = set()
    for raw_host in value.split(","):
        host = raw_host.strip().lower()
        if not host:
            continue
        labels = host.split(".")
        if len(host) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in labels):
            raise ValueError(
                "virustotal_download_allowed_hosts must contain exact hostnames only "
                "(without scheme, path, port, wildcard, or userinfo)"
            )
        hosts.add(host)
    return frozenset(hosts)


def _normalize_download_port_list(value: str) -> frozenset[int]:
    ports: set[int] = set()
    for raw_port in value.split(","):
        candidate = raw_port.strip()
        if not candidate:
            continue
        if not candidate.isascii() or not candidate.isdecimal():
            raise ValueError("virustotal_download_allowed_ports must contain numeric TCP ports")
        port = int(candidate)
        if not 1 <= port <= 65535:
            raise ValueError("virustotal_download_allowed_ports contains an invalid TCP port")
        ports.add(port)
    return frozenset(ports)


class Settings(BaseSettings):
    """Runtime configuration loaded exclusively from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    app_env: str = "development"
    advisor_disclosure_profile: Literal["standard", "m14_research_permissive"] = "standard"
    api_bind_host: str = "127.0.0.1"
    operator_api_token: SecretStr | None = None
    operator_client_api_token: SecretStr | None = None
    # M24-05B1/D7: 32-byte server key that derives each agent-session secret
    # from the stored nonce.  Absent means agent sessions are fail-closed (503).
    m24_agent_session_key: SecretStr | None = None
    # M24 security boundary: in the local (loopback, unauthenticated) identity mode every
    # local process is "the human". An agent CLI is an untrusted local process, so agent
    # sessions are refused unless the API runs with token-authenticated identities.
    # Setting this to true is an explicit, unsafe opt-in for isolated development only.
    agent_sessions_allow_local_identity: bool = False
    # M24 security boundary (R03 B1): a real operator CLI runs in its own network
    # namespace whose egress is confined to the broker/provider path, so the host
    # loopback (Vite proxy, published PostgreSQL/MinIO) is unreachable even though
    # the model has a shell. The host supervisor attests the same mode at startup
    # and refuses a real session it cannot isolate. Isolation is the only supported
    # mode: the former ``host_network_unsafe`` development override was removed
    # (M24.1 CFG-1), and an old environment value fails startup explicitly.
    agent_sessions_cli_network_mode: Literal["isolated_egress"] = "isolated_egress"
    # M24.1 ID-2: the backend-owned instruction drain (F3-D §3.3). The loop is
    # disabled when no host session runtime is configured; the grace window is
    # how long a ``delivering`` reservation may stay unresolved before it is
    # treated as an ambiguous attempt.
    m24_instruction_drain_interval_seconds: float = Field(default=10.0, ge=2, le=300)
    m24_instruction_drain_batch_size: int = Field(default=50, ge=1, le=1000)
    m24_instruction_delivery_grace_seconds: int = Field(default=120, ge=1, le=86400)

    @field_validator("agent_sessions_cli_network_mode", mode="before")
    @classmethod
    def _validate_agent_sessions_cli_network_mode(cls, value: object) -> object:
        if isinstance(value, str) and value.strip() == "host_network_unsafe":
            raise ValueError(
                "AGENT_SESSIONS_CLI_NETWORK_MODE=host_network_unsafe is no longer supported: "
                "agent CLI sessions must run in an isolated network namespace "
                "(isolated_egress)"
            )
        return value

    @field_validator("m24_agent_session_key")
    @classmethod
    def _validate_m24_agent_session_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value()
        if len(raw.encode("utf-8")) != 32:
            raise ValueError("M24_AGENT_SESSION_KEY must be exactly 32 bytes (32 ASCII characters)")
        return value

    log_level: str = "INFO"
    postgres_dsn: str = "postgresql+asyncpg://cti_app:local-postgres-only@postgres:5432/cti_app"
    redis_url: str = "redis://redis:6379/0"
    s3_endpoint: str = "minio:9000"
    s3_access_key: str = "local-minio-user"
    s3_secret_key: str = "local-minio-password"
    s3_bucket: str = "cti-local"
    s3_secure: bool = False
    subject_workspace_root: Path = Path("var/workspaces/subjects")
    edition_workspace_root: Path = Path("var/workspaces/editions")
    goodware_cache_root: Path = Path("/var/cache/autowork/goodware")
    # Ephemeral PDF inspection projections (rasters, block locations). The API and the
    # worker must share this directory for locations computed at render time to be
    # visible to the inspection routes; None falls back to the process temp directory.
    pdf_inspection_cache_root: Path | None = None
    # Local development trail of model answers and parser decisions.
    # Empty disables it; never enable outside a local environment.
    diagnostics_log_root: Path | None = None
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    job_retry_base_seconds: float = Field(default=1.0, gt=0, le=3600)
    job_retry_max_seconds: float = Field(default=300.0, gt=0, le=86400)
    job_bridge_ui_retry_base_seconds: float = Field(default=300.0, gt=0, le=3600)
    job_bridge_ui_retry_max_seconds: float = Field(default=1800.0, gt=0, le=86400)
    job_heartbeat_timeout_seconds: float = Field(default=120.0, gt=1, le=86400)
    job_recovery_interval_seconds: float = Field(default=30.0, gt=1, le=3600)
    # Doit rester supérieur au BRIDGE_TOTAL_TIMEOUT du bridge : le worker attend
    # la fin de la génération, puis parse, persiste et regroupe.
    job_actor_time_limit_seconds: float = Field(default=4500.0, gt=600, le=86400)
    production_subject_jitter_min_seconds: float = Field(default=30.0, ge=0)
    production_subject_jitter_max_seconds: float = Field(default=90.0, ge=0)
    production_model_jitter_min_seconds: float = Field(default=8.0, ge=0)
    production_model_jitter_max_seconds: float = Field(default=20.0, ge=0)
    production_relevance_classifier_enabled: bool = True
    # The repository owner explicitly authorized fetching images referenced by
    # already archived source pages as part of the production pipeline.
    production_source_media_archive_enabled: bool = True
    production_source_media_max_images_per_subject: int = Field(default=200, ge=1, le=200)
    # External web search from Editorial Enrichment is an explicit operator opt-in.
    production_editorial_resource_search_enabled: bool = False
    editorial_proposal_accept_enabled: bool = True
    # Server-side editorial prose is noncanonical and must always have a
    # positive idle-retention period. Invalid environment values fail closed
    # at the draft write boundary instead of preventing application startup.
    editorial_draft_retention_days: int | None = 30
    # Palier de repos long inséré périodiquement pour laisser le bridge
    # ChatGPT récupérer. Zéro désactive le palier.
    production_cooldown_every_n_subjects: int = Field(default=3, ge=0)
    production_cooldown_min_seconds: float = Field(default=600.0, ge=0)
    production_cooldown_max_seconds: float = Field(default=1200.0, ge=0)
    openai_bridge_base_url: str = "http://127.0.0.1:8001/v1"
    openai_bridge_api_key: SecretStr | None = None
    openai_bridge_min_submission_interval_seconds: float = Field(default=20.0, ge=0, le=3600)
    openai_bridge_submission_jitter_fraction: float = Field(default=0.3, ge=0, le=0.3)
    operator_advisor_checkpoint_tool_threshold: int = Field(default=12, ge=1, le=1000)
    model_output_max_bytes: int = Field(default=512 * 1024 * 1024, gt=0, le=5 * 1024 * 1024 * 1024)
    openai_bridge_pre_submission_retry_base_seconds: float = Field(default=1.0, ge=0, le=300)
    openai_bridge_pre_submission_retry_max_seconds: float = Field(default=8.0, ge=0, le=3600)
    openai_bridge_connect_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    openai_bridge_capabilities_timeout_seconds: float = Field(default=2.0, gt=0, le=2)
    # Legacy/default synchronous request budget. Research has a separate longer
    # role budget below; the old OPENAI_BRIDGE_WAIT_TIMEOUT_SECONDS name remains valid.
    openai_bridge_wait_timeout_seconds: float = Field(default=3600.0, gt=0, le=86400)
    openai_bridge_wait_timeout_research_seconds: float = Field(default=7200.0, gt=0, le=86400)
    # Fermer un onglet exige un aller-retour WebSocket vers l'extension Chrome.
    # Le budget doit couvrir BRIDGE_UI_TIMEOUT (30 s) plus la fenêtre de
    # reconnexion BRIDGE_RECONNECT_GRACE (20 s) du service worker MV3.
    openai_bridge_archive_timeout_seconds: float = Field(default=60.0, gt=0, le=300)
    discovery_bridge_poll_interval_seconds: float = Field(default=5.0, ge=3.0, le=10.0)
    openai_research_model: str = "chatgpt-web"
    openai_structured_model: str = "chatgpt-web"
    openai_drafting_model: str = "chatgpt-web"
    openai_critic_model: str = "chatgpt-web"
    qwen_base_url: str = "http://127.0.0.1:8080/v1"
    qwen_api_key: SecretStr | None = None
    qwen_model: str = "Qwen3-32B"
    qwen_is_external: bool = False
    webai_base_url: str = "http://web_ai:6969/v1"
    webai_api_key: SecretStr | None = None
    webai_model: str = "gemini-3-flash"
    webai_is_external: bool = True
    model_force_adapter: Literal[
        "auto", "chatgpt_bridge", "gemini_webai", "qwen", "fake", "openai", "gemini"
    ] = "auto"
    model_route_web_research: Literal["chatgpt_bridge", "gemini_webai", "qwen", "fake"] = (
        "chatgpt_bridge"
    )
    model_route_bulk_extraction: Literal["chatgpt_bridge", "gemini_webai", "qwen", "fake"] = (
        "chatgpt_bridge"
    )
    model_route_ambiguous_clustering: Literal["chatgpt_bridge", "gemini_webai", "qwen", "fake"] = (
        "chatgpt_bridge"
    )
    model_route_standard_draft: Literal["chatgpt_bridge", "gemini_webai", "qwen", "fake"] = (
        "chatgpt_bridge"
    )
    model_route_premium_synthesis: Literal["chatgpt_bridge", "gemini_webai", "qwen", "fake"] = (
        "chatgpt_bridge"
    )
    # Gemini WebAI n'expose pas encore de contrat structured : il est exclu tant
    # que l'enrichissement éditorial exige une sortie structurée.
    model_route_editorial_enrichment: Literal["chatgpt_bridge", "qwen", "fake"] = "chatgpt_bridge"
    model_route_critique: Literal["chatgpt_bridge", "gemini_webai", "qwen", "fake"] = (
        "chatgpt_bridge"
    )
    model_route_discovery_merge: Literal["chatgpt_bridge", "gemini_webai", "qwen", "fake"] = (
        "chatgpt_bridge"
    )
    model_request_timeout_seconds: float = Field(default=300.0, gt=0, le=3600)
    model_request_timeout_research_seconds: float = Field(default=900.0, gt=0, le=3600)
    # This legacy setting is now the background safety ceiling, not a fixed
    # deadline that overrides bridge progress.
    model_background_wait_timeout_seconds: float = Field(default=5400.0, gt=0, le=86400)
    model_background_wait_timeout_research_seconds: float | None = Field(
        default=None, ge=5400, le=86400
    )
    model_background_idle_timeout_seconds: float = Field(default=1200.0, gt=0, le=86400)
    model_background_idle_timeout_research_seconds: float | None = Field(
        default=None, gt=0, le=86400
    )
    editorial_bridge_unknown_attention_timeout_seconds: int = Field(default=1800, ge=60, le=604800)
    code_version: str = "0.1.0"
    # OSINT_OPEN is opt-in. These are generous policy defaults; independent hard
    # maxima bound any activation or extension request.
    osint_open_default_vt_units: int = Field(default=10_000, ge=1)
    osint_open_default_downloads: int = Field(default=1_000, ge=1)
    osint_open_default_bridge_turns: int = Field(default=100, ge=1)
    osint_open_default_tool_seconds: int = Field(default=3_600, ge=1)
    # Legacy context-budget settings remain accepted; ADR-0012 makes them unbounded.
    osint_open_default_context_bytes: int = Field(default=16 * 1024 * 1024, ge=1)
    osint_open_default_context_tokens: int = Field(default=4_000_000, ge=1)
    osint_open_default_shodan_credits: int | None = Field(default=None, ge=1)
    osint_open_default_acquire_hits_allowed: bool = True
    osint_open_default_max_effect_claims: int = Field(default=500, ge=1)
    osint_open_max_vt_units: int = Field(default=100_000, ge=1)
    osint_open_max_downloads: int = Field(default=10_000, ge=1)
    osint_open_max_bridge_turns: int = Field(default=1_000, ge=1)
    osint_open_max_tool_seconds: int = Field(default=86_400, ge=1)
    # Legacy context maxima remain accepted for environment compatibility, ignored.
    osint_open_max_context_bytes: int = Field(default=128 * 1024 * 1024, ge=1)
    osint_open_max_context_tokens: int = Field(default=32_000_000, ge=1)
    osint_open_max_shodan_credits: int = Field(default=100_000, ge=1)
    osint_open_max_effect_claims: int = Field(default=10_000, ge=1)
    worker_code_version: str | None = None
    model_conversation_retention_days: int = Field(default=90, ge=1, le=3650)
    discovery_chatgpt_structuring_fallback: bool = False
    collection_max_redirects: int = Field(default=5, ge=0, le=10)
    collection_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    collection_max_download_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    collection_max_expanded_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    collection_max_decompression_ratio: float = Field(default=20.0, gt=1, le=1000)
    collection_allowed_domains: str = ""
    collection_blocked_domains: str = ""
    collection_fetch_lease_seconds: float = Field(default=120.0, gt=1, le=3600)
    collection_fallback_variants_enabled: bool = True
    collection_fallback_archive_enabled: bool = True
    collection_fallback_bridge_enabled: bool = True
    collection_fallback_max_variants: int = Field(default=4, ge=1, le=20)
    collection_fallback_min_text_chars: int = Field(default=200, ge=50, le=10000)
    collection_acquisition_deadline_seconds: float = Field(default=120.0, gt=0, le=900)
    collection_acquisition_max_attempts: int = Field(default=40, ge=1, le=200)
    collection_acquisition_per_domain_concurrency: int = Field(default=2, ge=1, le=8)
    collection_fallback_endpoint_enabled: bool = True
    collection_browser_navigation_enabled: bool = False
    collection_browser_control_socket: str = ""
    # Host workspace agent (M24-02): AF_UNIX socket and per-start bearer token
    # file mounted read-only into the backend container. Empty disables every
    # workspace action (fail closed); the status route reports "unconfigured".
    workspace_agent_socket: str = ""
    workspace_agent_token_file: str = ""
    # Investigation task engine (M24-04B2, ADR-0011 D3). Defaults mirror
    # domain.investigation_task.TaskLimits; the service enforces them.
    m24_task_max_depth: int = Field(default=3, ge=0)
    m24_task_max_children: int = Field(default=20, ge=0)
    m24_task_max_deps: int = Field(default=16, ge=0)
    m24_task_max_active_per_investigation: int = Field(default=8, ge=1)
    m24_task_max_running_per_session: int = Field(default=1, ge=1)
    m24_task_lease_seconds: int = Field(default=180, ge=30, le=3600)
    m24_max_contribution_bytes: int = Field(default=16 * 1024 * 1024, gt=0)
    # Lease sweep (ADR-0011 D3): the backend runs this interval because only it
    # mounts the workspace-agent socket. A batch bounds one run; a failed host
    # release is recorded for reconciliation, never retried as a relaunch.
    m24_task_sweep_interval_seconds: float = Field(default=30.0, gt=1, le=3600)
    m24_task_sweep_batch_size: int = Field(default=100, ge=1, le=1000)
    m24_host_release_wait_seconds: float = Field(default=5.0, ge=0, le=60)
    # A session left ``provisioning``/``ready`` without a task lease for longer
    # than this grace is unrecoverable (a crash between open_session phases):
    # the sweep marks it ``failed`` and stops its host process.  The default is
    # deliberately larger than any legitimate prepare/start/deliver window.
    m24_orphan_session_grace_seconds: int = Field(default=900, ge=30, le=86400)
    collection_syndication_domains: str = ""
    collection_exact_title_search_endpoint: str = ""
    collection_official_newsletter_archive_endpoint: str = ""
    collection_third_party_provider_url: str = ""
    collection_third_party_provider_token: str = ""
    collection_third_party_provider_enabled: bool = False
    collection_ocr_command: str = ""
    collection_acquisition_strategy_enabled: dict[str, bool] = Field(
        default_factory=lambda: {
            "http_plain": True,
            "http_standard_headers": True,
            "http_same_site_referer": True,
            "http_retry_after": True,
            "http2": True,
            "curl": True,
            "representations": True,
            "rss_atom_jsonfeed": True,
            "publisher_public_api": True,
            "embedded_structured_data": True,
            "playwright_chromium_dom": True,
            "playwright_network_response": True,
            "playwright_embedded_state": True,
            "playwright_firefox": False,
            "playwright_webkit": False,
            "wayback_snapshot": True,
            "archive_ph": True,
            "commoncrawl_warc": True,
            "memento_archive": True,
            "exact_title_search": True,
            "publisher_alternative_url": True,
            "authorized_syndication": True,
            "publisher_pdf": True,
            "visual_ocr": False,
            "official_newsletter_archive": False,
            "third_party_extraction": False,
            "bridge_source_discovery": False,
            "bridge_transcription": True,
        }
    )
    collection_acquisition_strategy_timeout_seconds: dict[str, float] = Field(
        default_factory=lambda: {
            "http_plain": 15.0,
            "http_standard_headers": 15.0,
            "http_same_site_referer": 15.0,
            "http_retry_after": 20.0,
            "http2": 1.0,
            "curl": 1.0,
            "representations": 20.0,
            "rss_atom_jsonfeed": 15.0,
            "publisher_public_api": 15.0,
            "embedded_structured_data": 15.0,
            "playwright_chromium_dom": 45.0,
            "playwright_network_response": 45.0,
            "playwright_embedded_state": 45.0,
            "playwright_firefox": 45.0,
            "playwright_webkit": 45.0,
            "wayback_snapshot": 20.0,
            "archive_ph": 15.0,
            "commoncrawl_warc": 25.0,
            "memento_archive": 15.0,
            "exact_title_search": 15.0,
            "publisher_alternative_url": 15.0,
            "authorized_syndication": 15.0,
            "publisher_pdf": 20.0,
            "visual_ocr": 20.0,
            "official_newsletter_archive": 15.0,
            "third_party_extraction": 20.0,
            "bridge_source_discovery": 1.0,
            "bridge_transcription": 90.0,
        }
    )
    collection_playwright_sidecar_url: str = ""
    pdf_max_document_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    pdf_max_pages: int = Field(default=200, gt=0, le=10_000)
    pdf_parse_timeout_seconds: float = Field(default=90.0, gt=0, le=300)
    pdf_max_text_chars: int = Field(default=2_000_000, gt=0)
    pdf_max_metadata_length: int = Field(default=16_384, gt=0)
    qwen_chunk_max_chars: int = Field(default=12_000, gt=100)
    qwen_chunk_overlap_chars: int = Field(default=500, ge=0)
    # VirusTotal is intentionally disabled unless a proxy and capabilities are
    # explicitly supplied by the composition root. `virustotal_api_key`, when
    # set, only makes the direct transport *available to be wired*; it never
    # authorizes an operation and never selects a route by itself. Which
    # transport an operation actually uses is a separate, explicit,
    # deny-by-default decision (see application.virustotal.VirusTotalRoutingPolicy
    # and the *_fallback_enabled flags below) — proxy stays the only transport
    # used unless a fallback is explicitly turned on.
    virustotal_proxy_url: str | None = None
    # The configured proxy appends its own apikey with a raw '&'. Keep at least
    # one harmless query parameter on otherwise queryless proxy-v3 requests.
    virustotal_proxy_query_sentinel_enabled: bool = True
    # Retrohunt is an explicit opt-in and uses the same VirusTotal API v3 base,
    # proxy transport, and API key as ordinary VirusTotal requests.
    virustotal_retrohunt_enabled: bool = False
    virustotal_retrohunt_max_result_pages: int = Field(default=20, ge=1, le=100)
    virustotal_retrohunt_max_results: int = Field(default=1000, ge=1, le=100_000)
    virustotal_file_report_enabled: bool = False
    virustotal_object_relationships_enabled: bool = False
    virustotal_intelligence_search_enabled: bool = False
    virustotal_behaviour_reports_enabled: bool = False
    virustotal_base_url: str = "http://www.virustotal.com/api/v3"
    virustotal_fallback_base_url: str | None = "http://www.virustotal.com/api/v3"
    virustotal_legacy_base_url: str | None = "https://www.virustotal.com/vtapi/v2"
    virustotal_api_key: SecretStr | None = None
    # Explicit opt-in for file_report's proxy fallback base URL (still proxy
    # transport, second v3 base) and its legacy v2 direct fallback. Both
    # default to disabled: neither the presence of `virustotal_fallback_base_url`
    # / `virustotal_legacy_base_url` nor of `virustotal_api_key` enables them.
    virustotal_file_report_proxy_fallback_enabled: bool = False
    virustotal_file_report_legacy_fallback_enabled: bool = False
    virustotal_proxy_insecure: bool = False
    virustotal_connect_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    virustotal_read_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    virustotal_max_response_bytes: int = Field(default=10 * 1024 * 1024, gt=0, le=100 * 1024 * 1024)
    virustotal_default_page_size: int = Field(default=40, ge=1, le=100)
    virustotal_max_page_size: int = Field(default=100, ge=1, le=100)
    virustotal_max_pages: int = Field(default=10, ge=1, le=100)
    virustotal_max_results: int = Field(default=1000, ge=1, le=100_000)
    # File bytes are never fetched unless this is explicitly turned on; the
    # capability flag alone does not enable the download route (see
    # application.virustotal.VirusTotalRoutingPolicy).
    virustotal_file_download_enabled: bool = False
    virustotal_file_download_legacy_fallback_enabled: bool = False
    virustotal_behaviour_pcap_enabled: bool = False
    virustotal_download_max_bytes: int = Field(
        default=200 * 1024 * 1024, gt=0, le=2 * 1024 * 1024 * 1024
    )
    virustotal_download_timeout_seconds: float = Field(default=120.0, gt=0, le=1800)
    virustotal_download_max_redirects: int = Field(default=3, ge=0, le=10)
    # Signed downloads currently use this exact VirusTotal CDN hostname.
    virustotal_download_allowed_hosts: str = VIRUSTOTAL_DOWNLOAD_REQUIRED_CDN_HOST
    # TCP ports are separately allowlisted; HTTPS's conventional port is the
    # only default. Redirects on a nonstandard port require an explicit opt-in.
    virustotal_download_allowed_ports: str = "443"

    @field_validator("virustotal_download_allowed_hosts")
    @classmethod
    def validate_download_allowed_hosts(cls, value: str) -> str:
        return ",".join(sorted(_normalize_download_host_list(value)))

    @field_validator("virustotal_download_allowed_ports")
    @classmethod
    def validate_download_allowed_ports(cls, value: str) -> str:
        return ",".join(str(port) for port in sorted(_normalize_download_port_list(value)))

    @field_validator("editorial_draft_retention_days", mode="before")
    @classmethod
    def parse_editorial_draft_retention_days(cls, value: object) -> int | None:
        if type(value) is int:
            return value
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            return int(value)
        return None

    @property
    def virustotal_retrohunt_proxy_enabled(self) -> bool:
        """Compatibility for the API/worker client lifecycle until their next lot."""
        return self.virustotal_retrohunt_enabled

    @property
    def virustotal_retrohunt_proxy_base_url(self) -> str:
        """Compatibility sentinel; Retrohunt routes use virustotal_base_url."""
        return self.virustotal_base_url

    @property
    def virustotal_retrohunt_proxy_allowed_hosts(self) -> str:
        """Compatibility sentinel; endpoint trust is validated by the v3 client."""
        return "www.virustotal.com"

    def task_limits(self) -> TaskLimits:
        """The M24 task-engine limits, read from their ADR-0011 D3 env names."""
        return TaskLimits(
            max_depth=self.m24_task_max_depth,
            max_children=self.m24_task_max_children,
            max_dependencies=self.m24_task_max_deps,
            max_active_per_investigation=self.m24_task_max_active_per_investigation,
            max_running_per_session=self.m24_task_max_running_per_session,
            lease_seconds=self.m24_task_lease_seconds,
            max_contribution_bytes=self.m24_max_contribution_bytes,
        )

    # Shodan exposes only passive, indexed observations through this port.
    # Each capability and the API key are opt-in; their presence never
    # authorizes active scans or selects any write endpoint.
    shodan_host_enabled: bool = False
    shodan_search_enabled: bool = False
    shodan_domain_enabled: bool = False
    shodan_count_enabled: bool = False
    shodan_base_url: str = "https://api.shodan.io"
    shodan_api_key: SecretStr | None = None
    shodan_connect_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    shodan_read_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    shodan_max_response_bytes: int = Field(default=10 * 1024 * 1024, gt=0, le=100 * 1024 * 1024)
    shodan_max_pages: int = Field(default=10, ge=1, le=100)
    shodan_max_results: int = Field(default=1000, ge=1, le=100_000)

    # Local analysis is an explicit opt-in. The runner keeps a typed command
    # catalogue, a minimal environment, resource limits, and network syscall
    # filtering; these settings only widen its bounded defaults.
    local_analysis_enabled: bool = False
    local_analysis_require_filesystem_confinement: bool = True
    local_analysis_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    local_analysis_max_output_bytes: int = Field(default=1_000_000, gt=0, le=20_000_000)
    local_analysis_cpu_limit_seconds: int = Field(default=30, ge=1, le=600)
    local_analysis_memory_limit_bytes: int = Field(
        default=512 * 1024 * 1024, ge=64 * 1024 * 1024, le=4 * 1024 * 1024 * 1024
    )
    # CoreCLR reserves virtual address space; this RLIMIT_AS ceiling is not an RSS bound.
    # The analysis-worker Compose cgroup remains the effective aggregate memory limit.
    dotnet_analysis_address_space_limit_bytes: int = Field(
        default=DOTNET_ANALYSIS_DEFAULT_ADDRESS_SPACE_LIMIT_BYTES,
        ge=DOTNET_ANALYSIS_MIN_ADDRESS_SPACE_LIMIT_BYTES,
        le=DOTNET_ANALYSIS_MAX_ADDRESS_SPACE_LIMIT_BYTES,
    )
    # HotSpot reserves substantial virtual address space. This 8 GiB RLIMIT_AS
    # ceiling is not an RSS limit; jadx's fixed 768 MiB heap and the worker's
    # 2 GiB Compose cgroup bound resident memory. The worker /tmp tmpfs is 512 MiB.
    apk_analysis_address_space_limit_bytes: int = Field(
        default=APK_ANALYSIS_DEFAULT_ADDRESS_SPACE_LIMIT_BYTES,
        ge=APK_ANALYSIS_MIN_ADDRESS_SPACE_LIMIT_BYTES,
        le=APK_ANALYSIS_MAX_ADDRESS_SPACE_LIMIT_BYTES,
    )
    analysis_apk_timeout_seconds: float = Field(default=90.0, gt=0, le=120)
    # Agent-authored scripts run only in the attested analysis worker. These are
    # the worker maxima a request may select from; the request always carries its
    # own lower-or-equal limits, which are part of the operation key.
    analysis_script_max_source_bytes: int = Field(default=256 * 1024, ge=1024, le=1024 * 1024)
    analysis_script_wall_timeout_seconds: float = Field(default=300.0, ge=60, le=300)
    analysis_script_cpu_seconds: int = Field(default=120, ge=30, le=120)
    analysis_script_memory_bytes: int = Field(
        default=1024 * 1024 * 1024, ge=256 * 1024 * 1024, le=1024 * 1024 * 1024
    )
    analysis_script_file_size_bytes: int = Field(
        default=16 * 1024 * 1024, ge=1024 * 1024, le=16 * 1024 * 1024
    )
    analysis_script_scratch_max_files: int = Field(default=512, ge=1, le=512)
    analysis_script_scratch_max_bytes: int = Field(
        default=64 * 1024 * 1024, ge=4096, le=64 * 1024 * 1024
    )
    analysis_script_stdout_max_bytes: int = Field(default=1024 * 1024, ge=1024, le=1024 * 1024)
    analysis_script_stderr_max_bytes: int = Field(default=1024 * 1024, ge=1024, le=1024 * 1024)
    analysis_script_max_processes: int = Field(default=64, ge=1, le=128)
    analysis_script_expected_python_version: str | None = Field(
        default=None, min_length=1, max_length=64
    )
    local_analysis_file_size_limit_bytes: int = Field(
        default=1 * 1024 * 1024, ge=4096, le=100 * 1024 * 1024
    )
    local_analysis_max_sample_bytes: int = Field(
        default=200 * 1024 * 1024, gt=0, le=2 * 1024 * 1024 * 1024
    )
    # The confined worker is a separate, non-root Compose service. It is probed
    # before its families become visible; the profile and version pins are not
    # secrets and must match the worker image at runtime.
    analysis_worker_enabled: bool = False
    analysis_worker_probe_timeout_seconds: float = Field(default=8.0, gt=0, le=30)
    analysis_worker_job_timeout_seconds: float = Field(default=120.0, gt=0, le=600)
    analysis_worker_poll_interval_seconds: float = Field(default=0.25, gt=0, le=5)
    analysis_worker_result_max_bytes: int = Field(default=1_000_000, gt=0, le=20_000_000)
    analysis_worker_expected_isolation_profile: str = Field(
        default="bookworm-internal-v1", min_length=1, max_length=128
    )
    analysis_local_file_expected_version: str = Field(default="5.44", min_length=1, max_length=64)
    analysis_local_binutils_expected_version: str = Field(
        default="2.40", min_length=1, max_length=64
    )
    analysis_local_xxd_expected_version: str = Field(
        default="2022-01-14", min_length=1, max_length=64
    )
    analysis_local_coreutils_expected_version: str = Field(
        default="9.1", min_length=1, max_length=64
    )
    analysis_local_7z_expected_version: str = Field(default="16.02", min_length=1, max_length=64)
    analysis_local_command_max_range_bytes: int = Field(default=1_048_576, gt=0, le=1_048_576)
    analysis_suricata_expected_version: str = Field(default="7.0.10", min_length=1, max_length=64)
    analysis_suricata_rules_path: Path = Path("/app/rules/suricata")
    analysis_suricata_ruleset_revision: str = Field(
        default="autowork-suricata-v1", min_length=1, max_length=128
    )
    analysis_suricata_ruleset_sha256: str = Field(
        default="66f69f0cf586a87f739d4f63c6bb9d23a7d303f8adf23c2773a31839ea7f9f59",
        pattern=r"^[0-9a-f]{64}$",
    )
    analysis_suricata_timeout_seconds: float = Field(default=60.0, gt=0, le=120)
    analysis_suricata_max_eve_bytes: int = Field(
        default=16 * 1024 * 1024, gt=0, le=16 * 1024 * 1024
    )
    analysis_suricata_max_events: int = Field(default=24, gt=0, le=100)

    # MWCP runs only parsers listed here (parser id -> pinned parser version);
    # an empty allowlist keeps configuration extraction unavailable.
    mwcp_parser_versions: dict[str, str] = Field(default_factory=dict)

    # Ghidra runs as the optional isolated headless service. The client admits
    # it only after the fixed service contract and both runtime versions attest.
    ghidra_enabled: bool = False
    ghidra_base_url: str = "http://ghidra:8787"
    ghidra_connect_timeout_seconds: float = Field(default=3.0, gt=0, le=60)
    ghidra_read_timeout_seconds: float = Field(default=150.0, gt=0, le=600)
    ghidra_max_sample_bytes: int = Field(default=200 * 1024 * 1024, gt=0, le=2 * 1024 * 1024 * 1024)
    ghidra_max_response_bytes: int = Field(default=2 * 1024 * 1024, gt=0, le=20 * 1024 * 1024)
    ghidra_expected_version: str = Field(default="12.1.4", min_length=1, max_length=64)
    ghidra_expected_java_version: str = Field(default="21.0.12.1", min_length=1, max_length=64)

    # Native inspection is opt-in and advertises one closed, read-only catalog.
    # The REA worker client is supplied by the deployment and must independently
    # report its confinement guarantees before the adapter becomes available.
    native_analysis_enabled: bool = False
    native_analysis_provider: Literal["rea", "ghidra_mcp", "none"] = "none"
    native_analysis_catalog_version: str = Field(
        default="autowork-native-read.v1", min_length=1, max_length=128
    )
    native_analysis_rea_expected_version: str | None = Field(
        default=None, min_length=1, max_length=128
    )
    native_analysis_timeout_seconds: float = Field(default=150.0, gt=0, le=600)
    native_analysis_max_response_bytes: int = Field(default=64 * 1024, ge=256, le=2 * 1024 * 1024)
    native_analysis_max_output_bytes: int = Field(default=32 * 1024, ge=256, le=64 * 1024)

    # Internal autonomous investigation cycles only. This does not cap
    # operator-led Bridge consultations or the human-approved G2 bridge_turns.
    investigation_max_cycles: int = Field(default=12, ge=1, le=100)
    investigation_max_pivot_runs: int = Field(default=0, ge=0)
    investigation_max_hits_acquired: int = Field(default=0, ge=0)
    investigation_max_new_samples: int = Field(default=0, ge=0)
    investigation_max_vt_read_units: int = Field(default=0, ge=0)
    investigation_max_shodan_credits: int = Field(default=0, ge=0)
    investigation_max_tool_seconds: int = Field(default=3600, ge=1)
    # Legacy G2 context-budget setting; retained for env compatibility, ignored.
    investigation_max_context_bytes: int = Field(default=4_000_000, ge=1)
    investigation_no_progress_limit: int = Field(default=3, ge=1, le=20)
    osint_open_vt_units: int = Field(default=10_000, ge=0)
    osint_open_downloads: int = Field(default=1_000, ge=0)
    osint_open_bridge_turns: int = Field(default=100, ge=0)
    osint_open_tool_seconds: int = Field(default=3_600, ge=1)
    # Legacy context limits are retained for environment compatibility and ignored by G2 admission.
    osint_open_context_bytes: int = Field(default=16_000_000, ge=1)
    osint_open_context_tokens: int = Field(default=4_000_000, ge=1)
    osint_open_shodan_credits: int | None = Field(default=None, ge=0)
    osint_open_default_tlp: Literal["white", "clear", "green", "amber", "red"] = "clear"
    osint_open_acquire_hits_allowed: bool = True
    osint_open_max_effect_claims_per_investigation: int | None = Field(default=500, ge=1)
    rule_workbench_enabled: bool = True
    analysis_string_min_length: int = Field(default=4, ge=1, le=1024)
    analysis_max_strings: int = Field(default=10_000, ge=1, le=1_000_000)
    analysis_max_sample_bytes: int = Field(default=200 * 1024 * 1024, gt=0)
    analysis_capa_rules_path: Path = Path("rules/capa")
    analysis_capa_expected_version: str = Field(default="9.4.0", min_length=1, max_length=64)
    analysis_smda_expected_version: str = Field(default="4.5.0", min_length=1, max_length=64)
    analysis_capa_ruleset_revision: str = Field(
        default="2af9fbfc1c9b4634dbeb76b5d34fca9389fa7f80", min_length=7, max_length=64
    )
    analysis_tshark_expected_version: str = Field(default="4.0.17", min_length=1, max_length=64)
    analysis_capinfos_expected_version: str = Field(default="4.0.17", min_length=1, max_length=64)
    analysis_capa_timeout_seconds: float = Field(default=60.0, gt=0, le=3600)
    analysis_capa_max_output_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    analysis_capa_max_memory_bytes: int = Field(default=512 * 1024 * 1024, gt=0)
    analysis_yara_timeout_seconds: float = Field(default=30.0, gt=0, le=30)
    analysis_yara_max_strings_per_rule: int = Field(default=10_000, gt=0, le=10_000)
    analysis_floss_max_output_bytes: int = Field(
        default=12 * 1024 * 1024, gt=0, le=16 * 1024 * 1024
    )
    analysis_local_monodis_expected_version: str = Field(
        default="6.8.0.105+dfsg-3.3+deb12u1", min_length=1, max_length=128
    )
    analysis_local_monodis_max_sample_bytes: int = Field(
        default=64 * 1024 * 1024, gt=0, le=200 * 1024 * 1024
    )
    analysis_local_monodis_max_output_bytes: int = Field(
        default=8 * 1024 * 1024, gt=0, le=32 * 1024 * 1024
    )
    analysis_local_monodis_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    goodware_suspicious_count: int = Field(default=3, ge=1)
    goodware_banal_count: int = Field(default=10, ge=1)
    invariant_max_pattern_chars: int = Field(default=96, ge=1)
    code_ngram_sizes: tuple[int, ...] = (4, 6, 8)
    code_ngram_max_per_sample: int = Field(default=100_000, gt=0)
    code_ngram_max_mask_ratio: float = Field(default=0.20, ge=0, le=1)
    code_ngram_min_contiguous_fixed_bytes: int = Field(default=6, ge=0)
    likely_packed_operator: Literal["ALL", "ANY"] = "ALL"
    likely_packed_max_executable_section_entropy_gte: float = Field(default=7.2, ge=0)
    likely_packed_executable_bytes_per_function_gte: int = Field(default=1200, ge=0)
    likely_packed_known_packer_marker_hit: bool = True
    smda_timeout_seconds: float = Field(default=120.0, gt=0, le=3600)
    smda_max_output_bytes: int = Field(default=32 * 1024 * 1024, gt=0)
    smda_max_memory_bytes: int = Field(default=1024 * 1024 * 1024, gt=0)
    rule_corpus_import_max_bytes: int = Field(default=64 * 1024 * 1024, gt=0)

    @model_validator(mode="after")
    def validate_production_jitter_bounds(self) -> Settings:
        if self.operator_api_token is not None:
            operator_token = self.operator_api_token.get_secret_value()
            if (
                len(operator_token) < 32
                or not operator_token.isascii()
                or any(character.isspace() for character in operator_token)
            ):
                raise ValueError(
                    "OPERATOR_API_TOKEN must contain at least 32 ASCII non-whitespace characters"
                )
        if self.operator_client_api_token is not None:
            client_token = self.operator_client_api_token.get_secret_value()
            if (
                len(client_token) < 32
                or not client_token.isascii()
                or any(character.isspace() for character in client_token)
            ):
                raise ValueError(
                    "OPERATOR_CLIENT_API_TOKEN must contain at least 32 ASCII "
                    "non-whitespace characters"
                )
            if (
                self.operator_api_token is not None
                and client_token == self.operator_api_token.get_secret_value()
            ):
                raise ValueError("OPERATOR_CLIENT_API_TOKEN must differ from OPERATOR_API_TOKEN")
        if self.production_subject_jitter_max_seconds < self.production_subject_jitter_min_seconds:
            raise ValueError("production subject jitter max must be >= min")
        if self.production_model_jitter_max_seconds < self.production_model_jitter_min_seconds:
            raise ValueError("production model jitter max must be >= min")
        if self.production_cooldown_max_seconds < self.production_cooldown_min_seconds:
            raise ValueError("production cooldown max must be >= min")
        if self.job_bridge_ui_retry_max_seconds < self.job_bridge_ui_retry_base_seconds:
            raise ValueError("bridge UI retry max must be >= base")
        if (
            self.openai_bridge_pre_submission_retry_max_seconds
            < self.openai_bridge_pre_submission_retry_base_seconds
        ):
            raise ValueError("Bridge pre-submission retry max must be >= base")
        # Preserve deployments using the former short total deadline, while
        # preventing it from cutting off active background work early.
        self.model_background_wait_timeout_seconds = max(
            5400.0, self.model_background_wait_timeout_seconds
        )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
