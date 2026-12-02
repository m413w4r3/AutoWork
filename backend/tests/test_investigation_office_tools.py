from __future__ import annotations

import hashlib
import json
from contextlib import AbstractAsyncContextManager
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from cti_app.application.confined_analysis import (
    ConfinedAnalysisFamilyStatus,
    ConfinedAnalysisWorkerAttestation,
)
from cti_app.application.investigation_office_tools import (
    OFFICE_INSPECT_CAPABILITY,
    OFFICE_INSPECT_TOOL,
    office_tool_capabilities,
    register_office_tools,
)
from cti_app.application.investigation_tools import (
    InMemoryToolRegistry,
    ToolExecutionContext,
    validate_json_schema,
)
from cti_app.application.office_analysis import (
    OFFICE_INSPECTION_RESULT_SCHEMA,
    OFFICE_INSPECTION_VERSION,
)
from cti_app.config import Settings
from cti_app.domain.entities import SampleState
from cti_app.domain.investigation import EvidenceKind, InvestigationBudget, ToolInvocationStatus
from cti_app.infrastructure.confined_analysis_dispatch import _family_statuses

SAMPLE_SHA256 = "a" * 64


class _UowContext(AbstractAsyncContextManager):
    def __init__(self, uow: SimpleNamespace) -> None:
        self.uow = uow

    async def __aenter__(self) -> SimpleNamespace:
        return self.uow

    async def __aexit__(self, *_args: object) -> None:
        return None


class _Execution:
    available = True
    available_reason = None

    def __init__(self, *, available: bool = True) -> None:
        self.requests = []
        self._attestation = ConfinedAnalysisWorkerAttestation(
            reachable=True,
            confined=True,
            isolation_profile="analysis-worker-test-v1",
            versions={"office": OFFICE_INSPECTION_VERSION},
            families={
                "office": ConfinedAnalysisFamilyStatus(
                    "office",
                    available,
                    OFFICE_INSPECTION_VERSION if available else None,
                    None if available else "analysis_worker_isolation_unattested",
                )
            },
            dependencies_ready=True,
        )
        self.result = {
            "schema_version": OFFICE_INSPECTION_RESULT_SCHEMA,
            "status": "SUCCEEDED",
            "container_magic": "zip",
            "format": "docx",
            "vba_present": True,
            "module_names": ["Module1"],
            "autoexec_indicators": ["AutoOpen"],
            "suspicious_calls": ["CreateObject"],
            "external_relationships": [],
            "remote_templates": [],
            "embedded_objects": [],
            "properties": {},
            "dde_present": False,
            "includepicture_present": False,
            "encrypted_or_protected": False,
            "protection_indicators": [],
            "truncated": False,
            "sample_sha256": SAMPLE_SHA256,
            "engine": "autowork-office-inspect",
            "engine_version": OFFICE_INSPECTION_VERSION,
        }

    @property
    def family_statuses(self):
        return self._attestation.families

    @property
    def attestation(self):
        return self._attestation

    async def execute(self, request):
        self.requests.append(request)
        return SimpleNamespace(
            status=ToolInvocationStatus.SUCCEEDED,
            available_reason=None,
            payload={"result": self.result},
        )


class _Recorder:
    def __init__(self) -> None:
        self.calls = []

    async def record_json(self, **kwargs):
        self.calls.append(kwargs)
        encoded = json.dumps(
            kwargs["payload"],
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return SimpleNamespace(id=uuid4(), sha256=hashlib.sha256(encoded).hexdigest())


def _sample_fixture() -> tuple[SimpleNamespace, Any, Any]:
    investigation_id = uuid4()
    association_id = uuid4()
    sample_id = uuid4()
    blob_id = uuid4()
    subject_id = uuid4()
    association = SimpleNamespace(id=association_id, sample_sha256=SAMPLE_SHA256)

    async def list_associations(requested_id):
        return (association,) if requested_id == investigation_id else ()

    async def get_investigation(requested_id):
        return SimpleNamespace(subject_id=subject_id) if requested_id == investigation_id else None

    blob = SimpleNamespace(
        id=blob_id,
        descriptor=SimpleNamespace(sha256=SAMPLE_SHA256, size=4096),
    )
    sample = SimpleNamespace(
        id=sample_id,
        blob_id=blob_id,
        subject_id=subject_id,
        state=SampleState.QUARANTINED,
        tlp="green",
        do_not_submit=False,
        external_llm_allowed=True,
        license_restriction=None,
    )

    async def get_blob(_bucket, _sha):
        return blob

    async def get_sample(_subject, _blob):
        return sample

    uow = SimpleNamespace(
        analyst_investigations=SimpleNamespace(get=get_investigation),
        blobs=SimpleNamespace(get_by_address=get_blob),
        samples=SimpleNamespace(get_by_subject_and_blob=get_sample),
    )
    fixture = SimpleNamespace(
        investigation_id=investigation_id,
        association_id=association_id,
        sample_id=sample_id,
        blob_id=blob_id,
        sample=sample,
    )
    associations = SimpleNamespace(list_for_investigation=list_associations)
    return fixture, associations, uow


@pytest.mark.asyncio
async def test_office_inspect_registers_confined_tool_and_records_derived_observation() -> None:
    fixture, associations, uow = _sample_fixture()
    execution = _Execution()
    recorder = _Recorder()
    registry = InMemoryToolRegistry()
    register_office_tools(
        registry,
        execution=execution,
        sample_associations=associations,
        recorder=recorder,
        uow_factory=lambda: _UowContext(uow),
        settings=Settings(_env_file=None),
    )
    registered = registry.get(OFFICE_INSPECT_TOOL, "1")
    assert registered is not None
    definition, adapter = registered
    assert definition.capability_key == OFFICE_INSPECT_CAPABILITY
    assert definition.input_schema["additionalProperties"] is False
    validate_json_schema({"sample_sha256": SAMPLE_SHA256}, definition.input_schema)
    assert office_tool_capabilities(
        execution=execution,
        sample_associations=associations,
        recorder=recorder,
    ) == frozenset({OFFICE_INSPECT_CAPABILITY})

    context = ToolExecutionContext(
        investigation_id=fixture.investigation_id,
        envelope=None,
        budget=InvestigationBudget(),
        idempotency_key="office-tool-test-call",
        available_capabilities=frozenset({OFFICE_INSPECT_CAPABILITY}),
    )
    result = await adapter.execute({"sample_sha256": SAMPLE_SHA256}, context)

    assert result.status is ToolInvocationStatus.SUCCEEDED
    assert result.output["format"] == "docx"
    assert len(result.observation_refs) == 1
    assert execution.requests[0].association_id == fixture.association_id
    assert execution.requests[0].sample_id == fixture.sample_id
    assert execution.requests[0].tool.value == OFFICE_INSPECT_TOOL
    assert recorder.calls[0]["kind"] is EvidenceKind.BINARY_ANALYSIS
    assert recorder.calls[0]["payload"]["schema_version"] == "office-analysis-observation.v1"
    assert recorder.calls[0]["payload"]["result"]["module_names"] == ["Module1"]


@pytest.mark.asyncio
async def test_office_inspect_denies_restricted_sample_before_worker_dispatch() -> None:
    fixture, associations, uow = _sample_fixture()
    fixture.sample.external_llm_allowed = False
    execution = _Execution()
    recorder = _Recorder()
    registry = InMemoryToolRegistry()
    register_office_tools(
        registry,
        execution=execution,
        sample_associations=associations,
        recorder=recorder,
        uow_factory=lambda: _UowContext(uow),
        settings=Settings(_env_file=None),
    )
    registered = registry.get(OFFICE_INSPECT_TOOL, "1")
    assert registered is not None
    _definition, adapter = registered
    budget = InvestigationBudget()
    envelope = SimpleNamespace(
        investigation_id=fixture.investigation_id,
        budget=budget,
        disclosure=SimpleNamespace(tlp="green", external_llm_allowed=True),
    )
    context = ToolExecutionContext(
        investigation_id=fixture.investigation_id,
        envelope=envelope,
        budget=budget,
        idempotency_key="office-tool-restricted-sample",
        available_capabilities=frozenset({OFFICE_INSPECT_CAPABILITY}),
    )

    result = await adapter.execute({"sample_sha256": SAMPLE_SHA256}, context)

    assert result.status is ToolInvocationStatus.POLICY_DENIED
    assert result.output == {"reason": "sample_disclosure_restricted"}
    assert execution.requests == []
    assert recorder.calls == []


def test_office_inspect_does_not_publish_capability_without_attested_family() -> None:
    _fixture, associations, _uow = _sample_fixture()
    execution = _Execution(available=False)
    recorder = _Recorder()
    assert (
        office_tool_capabilities(
            execution=execution,
            sample_associations=associations,
            recorder=recorder,
        )
        == frozenset()
    )


def test_office_family_requires_supported_isolated_worker_and_version() -> None:
    settings = Settings(_env_file=None)
    available = _family_statuses(
        {"office": OFFICE_INSPECTION_VERSION},
        worker_confined=True,
        dependencies_ready=True,
        supported_families=frozenset({"office"}),
        settings=settings,
    )["office"]
    assert available.available is True
    stale = _family_statuses(
        {},
        worker_confined=True,
        dependencies_ready=True,
        supported_families=frozenset(),
        settings=settings,
    )["office"]
    assert stale.available is False
    assert stale.available_reason == "analysis_family_not_supported_by_worker"


def test_worker_probe_reports_office_family_and_parser_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cti_app.workers import confined_analysis as worker

    monkeypatch.setattr(worker.shutil, "which", lambda _name: None)
    monkeypatch.setattr(worker, "probe_ilspycmd", lambda _settings: (None, None))
    monkeypatch.setattr(worker, "jadx_provenance", lambda **_kwargs: None)
    monkeypatch.setattr(worker, "_distribution_version", lambda _name: None)
    monkeypatch.setattr(worker, "_read_marker", lambda _path: None)
    monkeypatch.setattr(worker, "_binary_version", lambda *_args: None)
    monkeypatch.setattr(worker, "_local_binary_version", lambda *_args: None)
    monkeypatch.setattr(worker, "_seven_zip_version", lambda: None)
    monkeypatch.setattr(worker, "_monodis_package_version", lambda: None)
    monkeypatch.setattr(worker, "_probe_suricata_version", lambda _binary: None)
    monkeypatch.setattr(worker, "_file_sha256", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(worker, "_registered_mwcp_parsers", lambda _path: frozenset())
    monkeypatch.setattr(worker, "_attested_script_sandbox_kind", lambda: None)
    monkeypatch.setattr(worker, "_proc_status", lambda: {"NoNewPrivs": "1"})
    monkeypatch.setattr(worker, "_root_mount_is_read_only", lambda: True)

    probe = worker.build_analysis_worker_probe_payload(Settings(_env_file=None))
    assert "office" in probe["supported_families"]
    assert probe["versions"]["office"] == OFFICE_INSPECTION_VERSION
