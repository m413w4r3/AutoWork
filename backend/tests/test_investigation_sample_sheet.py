from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

from cti_app.application.investigation_sample_sheet import build_investigation_sample_sheet
from cti_app.domain.classification import TLP
from cti_app.domain.entities import Sample, SampleState
from cti_app.domain.investigation import (
    EvidenceKind,
    EvidenceObservation,
    FindingAssessment,
    FindingKind,
    InvestigationFinding,
    QualificationActorKind,
    QualificationChange,
    SampleAssociation,
    SampleOrigin,
    SampleQualification,
    ToolInvocation,
    ToolInvocationStatus,
)

_NOW = datetime(2026, 12, 2, tzinfo=UTC)
_SHA256 = "a" * 64
_MD5 = "b" * 32


def _association(
    *,
    sample_id,
    qualification: SampleQualification = SampleQualification.CONFIRMED,
) -> SampleAssociation:
    changes = ()
    if qualification is SampleQualification.CONFIRMED:
        changes = (
            QualificationChange(
                from_qualification=SampleQualification.CANDIDATE,
                to_qualification=SampleQualification.CONFIRMED,
                actor_kind=QualificationActorKind.HUMAN,
                actor_id="analyst:test",
                reason="fixture",
                changed_at=_NOW,
            ),
        )
    return SampleAssociation(
        investigation_id=uuid4(),
        sample_sha256=_SHA256,
        origin=SampleOrigin.SEED,
        qualification=qualification,
        changes=changes,
        sample_id=sample_id,
        version=len(changes) + 1,
    )


def _sample(*, tlp: TLP = TLP.GREEN) -> Sample:
    return Sample(
        id=uuid4(),
        subject_id=uuid4(),
        blob_id=uuid4(),
        original_name="loader.exe",
        origin="test fixture",
        acquired_at=_NOW,
        license_restriction=None,
        tlp=tlp,
        do_not_submit=False,
        external_llm_allowed=True,
        state=SampleState.VALIDATED,
        expected_hash=_MD5,
    )


def test_sample_sheet_projects_results_and_only_verified_identity_metadata() -> None:
    sample = _sample()
    association = _association(sample_id=sample.id)
    static = EvidenceObservation(
        investigation_id=association.investigation_id,
        kind=EvidenceKind.BINARY_ANALYSIS,
        blob_id=uuid4(),
        sha256="c" * 64,
        source="local.analyze",
        source_version="1",
        observed_at=_NOW,
        object_type="file",
        object_id=_SHA256,
    )
    yara = EvidenceObservation(
        investigation_id=association.investigation_id,
        kind=EvidenceKind.YARA_MATCH,
        blob_id=uuid4(),
        sha256="d" * 64,
        source="yara.scan",
        source_version="1",
        observed_at=_NOW,
        object_type="file",
        object_id=_SHA256,
    )
    vt = EvidenceObservation(
        investigation_id=association.investigation_id,
        kind=EvidenceKind.VT_BEHAVIOUR,
        blob_id=uuid4(),
        sha256="e" * 64,
        source="VirusTotal",
        source_version="2026-12",
        observed_at=_NOW,
        object_type="file",
        object_id=_SHA256,
    )
    finding = InvestigationFinding(
        investigation_id=association.investigation_id,
        kind=FindingKind.CAPABILITY,
        assessment=FindingAssessment.SUPPORTED,
        statement="fixture statement must not enter the sheet",
        observation_refs=(yara.id,),
    )
    pcap = ToolInvocation(
        investigation_id=association.investigation_id,
        operation_key="pcap-operation",
        tool_name="vt.behaviour_pcap",
        schema_version="1",
        normalized_parameters={"file_hash": _SHA256, "sandbox_id": "private-sandbox"},
        purpose="fixture",
        status=ToolInvocationStatus.SUCCEEDED,
        response_refs=(uuid4(),),
        updated_at=_NOW,
    )

    result = build_investigation_sample_sheet(
        associations=(association,),
        samples=(sample,),
        observations=(static, yara, vt),
        findings=(finding,),
        invocations=(pcap,),
        g2_authorized=True,
    )

    assert len(result) == 1
    entry = result[0]
    assert entry.sample_sha256 == _SHA256
    assert entry.display_name == "loader.exe"
    assert entry.file_extension == ".exe"
    assert [(alias.hash_type, alias.value) for alias in entry.hash_aliases] == [("md5", _MD5)]
    assert entry.acquisition_status == "archived"
    assert entry.archive_status == SampleState.VALIDATED.value
    assert [item.observation_id for item in entry.static_observations] == [static.id]
    assert [item.observation_id for item in entry.yara_observations] == [yara.id]
    assert [item.observation_id for item in entry.vt_observations] == [vt.id]
    assert [item.finding_id for item in entry.findings] == [finding.id]
    assert entry.pcap_status == "completed"
    serialized = json.dumps(entry.model_dump(mode="json"))
    assert "private-sandbox" not in serialized
    assert "fixture statement" not in serialized


def test_sample_sheet_hides_alias_and_name_without_current_g2_and_verified_g3() -> None:
    sample = _sample(tlp=TLP.RED)
    association = _association(
        sample_id=sample.id,
        qualification=SampleQualification.CANDIDATE,
    )

    result = build_investigation_sample_sheet(
        associations=(association,),
        samples=(sample,),
        observations=(),
        findings=(),
        invocations=(),
        g2_authorized=False,
    )

    assert len(result) == 1
    entry = result[0]
    assert entry.identity_details_visible is False
    assert entry.sample_sha256 == _SHA256
    assert entry.display_name is None
    assert entry.file_extension is None
    assert entry.hash_aliases == ()
    assert entry.acquisition_status == "archived"
    assert entry.archive_status == SampleState.VALIDATED.value
    assert entry.pcap_status == "no_sample_operation"


def test_sample_sheet_records_download_without_claiming_archive_or_pcap_absence() -> None:
    association = _association(sample_id=None)
    download = ToolInvocation(
        investigation_id=association.investigation_id,
        operation_key="download-operation",
        tool_name="vt.download_sample",
        schema_version="1",
        normalized_parameters={"file_hash": _SHA256},
        purpose="fixture",
        status=ToolInvocationStatus.FAILED,
        updated_at=_NOW,
    )

    result = build_investigation_sample_sheet(
        associations=(association,),
        samples=(),
        observations=(),
        findings=(),
        invocations=(download,),
        g2_authorized=True,
    )

    assert result[0].acquisition_status == "failed"
    assert result[0].archive_status == "not_archived"
    assert result[0].pcap_status == "no_sample_operation"


def test_sample_sheet_keeps_failed_pcap_read_visible_alongside_success() -> None:
    association = _association(sample_id=None)
    operations = tuple(
        ToolInvocation(
            investigation_id=association.investigation_id,
            operation_key=f"pcap-operation-{status.value}",
            tool_name="vt.behaviour_pcap",
            schema_version="1",
            normalized_parameters={"file_hash": _SHA256, "sandbox_id": status.value},
            purpose="fixture",
            status=status,
            updated_at=_NOW,
        )
        for status in (ToolInvocationStatus.SUCCEEDED, ToolInvocationStatus.FAILED)
    )

    result = build_investigation_sample_sheet(
        associations=(association,),
        samples=(),
        observations=(),
        findings=(),
        invocations=operations,
        g2_authorized=True,
    )

    assert result[0].pcap_status == "attention_required"


def test_sample_sheet_projects_unassociated_vt_hash_with_observations_and_pcap_status() -> None:
    observation = EvidenceObservation(
        investigation_id=uuid4(),
        kind=EvidenceKind.VT_BEHAVIOUR,
        blob_id=uuid4(),
        sha256="e" * 64,
        source="VirusTotal",
        source_version="2026-12",
        observed_at=_NOW,
        object_type="file",
        object_id=_SHA256,
    )
    pcap = ToolInvocation(
        investigation_id=observation.investigation_id,
        operation_key="bootstrap-pcap",
        tool_name="vt.behaviour_pcap",
        schema_version="1",
        normalized_parameters={"file_hash": _SHA256},
        purpose="fixture",
        status=ToolInvocationStatus.FAILED,
        updated_at=_NOW,
    )

    result = build_investigation_sample_sheet(
        associations=(),
        samples=(),
        observations=(observation,),
        findings=(),
        invocations=(pcap,),
        g2_authorized=True,
    )

    assert len(result) == 1
    entry = result[0]
    assert entry.sample_sha256 == _SHA256
    assert entry.associations == ()
    assert entry.identity_details_visible is False
    assert entry.vt_observations[0].observation_id == observation.id
    assert entry.pcap_status == "attention_required"
    assert entry.pcap_operations[0].invocation_id == pcap.id


def test_sample_sheet_suppresses_restricted_unassociated_hash_without_g2() -> None:
    observation = EvidenceObservation(
        investigation_id=uuid4(),
        kind=EvidenceKind.VT_BEHAVIOUR,
        blob_id=uuid4(),
        sha256="e" * 64,
        source="VirusTotal",
        source_version="2026-12",
        observed_at=_NOW,
        object_type="file",
        object_id=_SHA256,
    )

    result = build_investigation_sample_sheet(
        associations=(),
        samples=(),
        observations=(observation,),
        findings=(),
        invocations=(),
        g2_authorized=False,
        restricted_sample_identifiers=(_SHA256,),
    )

    assert result == ()


def test_sample_sheet_omits_unassociated_hash_when_restriction_inventory_is_incomplete() -> None:
    observation = EvidenceObservation(
        investigation_id=uuid4(),
        kind=EvidenceKind.VT_BEHAVIOUR,
        blob_id=uuid4(),
        sha256="e" * 64,
        source="VirusTotal",
        source_version="2026-12",
        observed_at=_NOW,
        object_type="file",
        object_id=_SHA256,
    )

    result = build_investigation_sample_sheet(
        associations=(),
        samples=(),
        observations=(observation,),
        findings=(),
        invocations=(),
        g2_authorized=True,
        restricted_inventory_complete=False,
    )

    assert result == ()


def test_sample_sheet_omits_associated_hash_without_g2_when_restriction_state_is_incomplete() -> None:
    association = _association(sample_id=None)

    result = build_investigation_sample_sheet(
        associations=(association,),
        samples=(),
        observations=(),
        findings=(),
        invocations=(),
        g2_authorized=False,
        restricted_inventory_complete=False,
    )

    assert result == ()
