"""Bootstrap VT reads must use canonical documented-IOC provenance and replay safely.

Production symptom: the first ``vt.file_report`` of a bootstrap lot was refused
``policy_denied`` with ``_vt_external_effect_source_refs: []`` even though the
article snapshot cites the hash in a ``documented_ioc`` row. These tests pin the
provenance extension and the no-retry behaviour for unproven external failures;
the fake VT adapter below stands in for the provider and for the durable consume
resolver (no network, no live provider).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from cti_app.application.investigation_persistence import (
    InMemorySampleAssociationRepository,
)
from cti_app.application.investigation_tools import (
    ToolConfidentiality,
    ToolDefinition,
    ToolEffect,
    ToolResult,
    _authorize_framework_refusal_proof_adapter,
)
from cti_app.application.research_context_builder import ArticleSnapshot
from cti_app.domain.classification import TLP
from cti_app.domain.entities import SourceDocument
from cti_app.domain.external_effects import EvidenceReference
from cti_app.domain.investigation import (
    BudgetDimension,
    FrameworkPreSubmissionProof,
    ToolInvocationStatus,
    tool_operation_key,
)
from tests.test_investigation_service import (
    _DownloadSampleRepository,
    _Fixture,
    _SourceDocumentRepository,
)

_FILE_REPORT_SCHEMA = {
    "type": "object",
    "properties": {
        "file_hash": {"type": "string", "minLength": 32, "maxLength": 64},
    },
    "required": ["file_hash"],
    "additionalProperties": False,
}


class _SourceRefAwareVtFileReport:
    """Fake passive VT read that mirrors the durable consume resolver's contract.

    With no trusted source references the real resolver refuses
    ``source_references_mismatch`` before any send; this double returns the same
    typed pre-send refusal so the service's replay handling can be exercised
    offline. With references it records the call and succeeds.
    """

    name = "vt.file_report"

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.contexts: list[object] = []

    async def execute(self, arguments, context):
        self.calls.append(dict(arguments))
        self.contexts.append(context)
        if not context.external_effect_evidence_refs:
            return ToolResult(
                status=ToolInvocationStatus.POLICY_DENIED,
                error_code="source_references_mismatch",
                output={
                    "reason": "source_references_mismatch",
                    "detail_code": "source_references_mismatch",
                    "correction": (
                        "No VirusTotal request was sent. Refresh the current investigation's "
                        "canonical source references before retrying."
                    ),
                },
                message="The VirusTotal request was refused before a new send.",
                framework_pre_submission_proof=(
                    FrameworkPreSubmissionProof.EXTERNAL_EFFECT_PRE_SEND_REFUSAL
                ),
            )
        return ToolResult(
            status=ToolInvocationStatus.SUCCEEDED,
            output={"summary": "Synthetic offline VT file report."},
        )


def _file_report_fixture(*, external_allowed: bool = True) -> tuple[_Fixture, object]:
    fixture = _Fixture(
        responses=[],
        tools=(
            (
                "vt.file_report",
                "vt",
                ToolEffect.EXTERNAL_READ,
                "vt.file_report",
                {BudgetDimension.VT_UNITS: 1},
            ),
        ),
        external_allowed=external_allowed,
    )
    tool = _SourceRefAwareVtFileReport()
    fixture.registry.unregister("vt.file_report", "1")
    fixture.registry.register(
        ToolDefinition(
            name="vt.file_report",
            schema_version="1",
            input_schema=_FILE_REPORT_SCHEMA,
            effect=ToolEffect.EXTERNAL_READ,
            cost_model={BudgetDimension.VT_UNITS: 1},
            confidentiality=ToolConfidentiality.RESTRICTED,
            limitations=("Synthetic offline VT read double.",),
            capability_key="vt.file_report",
        ),
        tool,
    )
    _authorize_framework_refusal_proof_adapter(tool)
    fixture.tools["vt.file_report"] = tool
    fixture.service._sample_associations = InMemorySampleAssociationRepository()
    fixture.service._samples = _DownloadSampleRepository()
    fixture.service._source_documents = _SourceDocumentRepository()
    return fixture, tool


def _install_source_document(
    fixture: _Fixture,
    *,
    tlp: TLP = TLP.GREEN,
    license_restriction: str | None = None,
) -> UUID:
    document_id = uuid4()
    fixture.service._source_documents.documents[document_id] = SourceDocument(
        id=document_id,
        subject_id=fixture.subject_id,
        blob_id=uuid4(),
        original_name="synthetic-article.html",
        origin="synthetic-test",
        acquired_at=datetime.now(UTC),
        license_restriction=license_restriction,
        tlp=tlp,
        do_not_submit=True,
        external_llm_allowed=True,
    )
    return document_id


def _install_snapshot(
    fixture: _Fixture,
    *,
    documented: tuple[tuple[str, tuple[str, ...], str], ...] = (),
    external_llm_allowed: bool | None = None,
) -> ArticleSnapshot:
    """Add ``(value, source_refs, artifact_type)`` documented IOC rows to the article."""
    known_chain = (
        tuple(
            {
                "kind": "documented_ioc",
                "artifact_type": artifact_type,
                "value": value,
                "status": "confirmed_ioc",
                "source_refs": source_refs,
            }
            for value, source_refs, artifact_type in documented
        )
        + fixture.snapshot.article.known_chain
    )
    documented_samples = tuple(
        dict.fromkeys(
            (
                *(value for value, _refs, kind in documented if kind == "hash"),
                *fixture.snapshot.article.documented_samples,
            )
        )
    )
    article = fixture.snapshot.article.model_copy(
        update={"known_chain": known_chain, "documented_samples": documented_samples}
    )
    snapshot = replace(
        fixture.snapshot,
        article=article,
        external_llm_allowed=(
            fixture.snapshot.external_llm_allowed
            if external_llm_allowed is None
            else external_llm_allowed
        ),
    )
    fixture.snapshot = snapshot
    fixture.context_builder.article_snapshots.snapshot = snapshot
    return snapshot


async def _start_fixture(fixture: _Fixture) -> None:
    await fixture.start()


def _purpose() -> str:
    return "Bootstrap initial VT: vt.file_report pour un IOC synthétique."


async def _execute_file_report(
    fixture: _Fixture,
    file_hash: str,
    *,
    operation_key: str | None = None,
):
    investigation = await fixture.investigations.get(fixture.investigation_id)
    envelope = await fixture.envelopes.get(fixture.investigation_id)
    state = await fixture.states.get(fixture.investigation_id)
    assert investigation is not None
    assert envelope is not None
    assert state is not None
    arguments = {"file_hash": file_hash}
    purpose = _purpose()
    key = operation_key or tool_operation_key(
        investigation_id=investigation.id,
        tool_name="vt.file_report",
        schema_version="1",
        normalized_parameters=arguments,
        purpose=purpose,
    )
    outcome = await fixture.service.execute_tool_call(
        investigation=investigation,
        envelope=envelope,
        budget=envelope.budget,
        state=state,
        tool_name="vt.file_report",
        schema_version="1",
        arguments=arguments,
        purpose=purpose,
        operation_key=key,
    )
    return (*outcome, key)


@pytest.mark.asyncio
async def test_documented_ioc_provenance_admits_file_report() -> None:
    fixture, tool = _file_report_fixture()
    file_hash = "1" * 64
    document_id = _install_source_document(fixture)
    _install_snapshot(
        fixture,
        documented=((file_hash, (str(document_id),), "hash"),),
    )
    await _start_fixture(fixture)

    invocation, result, _refs, _external, operation_key = await _execute_file_report(
        fixture, file_hash
    )

    investigation = await fixture.investigations.get(fixture.investigation_id)
    assert investigation is not None
    trusted = await fixture.service._trusted_vt_source_references(
        investigation=investigation,
        tool_name="vt.file_report",
        arguments={"file_hash": file_hash},
        envelope=fixture.envelope,
    )
    expected_documents = (
        EvidenceReference(
            "sample_hash",
            file_hash,
            "sample-hash.v1",
            file_hash,
        ),
        EvidenceReference(
            "source_document",
            str(document_id),
            f"{fixture.snapshot.synthesis_artifact_id}@{fixture.snapshot.synthesis_version or 1}",
            fixture.snapshot.synthesis_sha256,
        ),
    )
    assert trusted == expected_documents
    assert invocation.status is ToolInvocationStatus.SUCCEEDED
    assert result.status is ToolInvocationStatus.SUCCEEDED
    assert invocation.operation_key == operation_key
    assert [
        dict(item) for item in invocation.normalized_parameters["_vt_external_effect_source_refs"]
    ] == [reference.to_json() for reference in trusted]
    assert [call["file_hash"] for call in tool.calls] == [file_hash]


@pytest.mark.asyncio
@pytest.mark.parametrize("restriction", ["tlp_red", "license", "external_llm"])
async def test_documented_ioc_provenance_does_not_weaken_disclosure_gate(
    restriction: str,
) -> None:
    fixture, tool = _file_report_fixture(external_allowed=restriction != "external_llm")
    file_hash = "2" * 64
    document_id = _install_source_document(
        fixture,
        tlp=TLP.RED if restriction == "tlp_red" else TLP.GREEN,
        license_restriction=("restricted synthetic license" if restriction == "license" else None),
    )
    _install_snapshot(
        fixture,
        documented=((file_hash, (str(document_id),), "hash"),),
        external_llm_allowed=False if restriction == "external_llm" else None,
    )
    await _start_fixture(fixture)

    invocation, result, _refs, _external, _key = await _execute_file_report(fixture, file_hash)

    assert invocation.status is ToolInvocationStatus.POLICY_DENIED
    assert result.framework_pre_submission_proof is (FrameworkPreSubmissionProof.DISCLOSURE_REVOKED)
    expected_code = (
        "vt_external_disclosure_not_allowed"
        if restriction == "external_llm"
        else "source_document_restricted"
    )
    assert result.error_code == expected_code
    assert result.output["reason"] == expected_code
    assert tool.calls == []


@pytest.mark.asyncio
async def test_hash_without_canonical_source_keeps_empty_refs_and_refusal() -> None:
    fixture, tool = _file_report_fixture()
    cited_hash = "3" * 64
    requested_hash = "4" * 64
    document_id = _install_source_document(fixture)
    _install_snapshot(
        fixture,
        documented=(
            (cited_hash, (str(document_id),), "hash"),
            # A non-hash row whose value happens to look like the requested
            # digest must never authorize a VT hash read.
            (requested_hash, (str(document_id),), "url"),
        ),
    )
    await _start_fixture(fixture)

    invocation, result, _refs, _external, _key = await _execute_file_report(fixture, requested_hash)

    investigation = await fixture.investigations.get(fixture.investigation_id)
    assert investigation is not None
    trusted = await fixture.service._trusted_vt_source_references(
        investigation=investigation,
        tool_name="vt.file_report",
        arguments={"file_hash": requested_hash},
        envelope=fixture.envelope,
    )
    assert trusted == ()
    assert invocation.status is ToolInvocationStatus.POLICY_DENIED
    assert result.error_code == "source_references_mismatch"
    assert invocation.normalized_parameters["_vt_external_effect_source_refs"] == ()
    assert [call["file_hash"] for call in tool.calls] == [requested_hash]


@pytest.mark.asyncio
async def test_unproven_external_failure_is_never_retried_automatically() -> None:
    fixture, tool = _file_report_fixture()

    async def _ambiguous_response(arguments, context):
        tool.calls.append(dict(arguments))
        tool.contexts.append(context)
        # A refusal after a possible send is not framework-proven; the service
        # must keep it ambiguous and must never redispatch it as pre-send.
        return ToolResult(
            status=ToolInvocationStatus.NEEDS_REVIEW,
            error_code="virustotal_external_effect_unconfirmed",
            output={"reason": "external_effect_unconfirmed"},
        )

    tool.execute = _ambiguous_response  # type: ignore[method-assign]
    _install_snapshot(fixture)
    await _start_fixture(fixture)

    first, first_result, _refs, _external, base_key = await _execute_file_report(fixture, "6" * 64)
    assert first.status is ToolInvocationStatus.NEEDS_REVIEW
    assert first_result.framework_pre_submission_proof is None
    assert len(tool.calls) == 1

    second, second_result, _refs, _external, _key = await _execute_file_report(
        fixture, "6" * 64, operation_key=base_key
    )
    assert second.status is ToolInvocationStatus.NEEDS_REVIEW
    assert second_result.idempotent_replay is True
    assert second.operation_key == base_key
    assert len(tool.calls) == 1
