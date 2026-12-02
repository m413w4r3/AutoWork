from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from cti_app.application.investigation_contracts import ArticleClaimV1
from cti_app.application.investigation_findings import (
    OPERATOR_FINDING_SCHEMA_VERSION,
    register_operator_finding_tools,
)
from cti_app.application.investigation_persistence import (
    InMemoryEvidenceObservationRepository,
    InMemoryFindingRepository,
)
from cti_app.application.investigation_tools import (
    InMemoryToolRegistry,
    ToolExecutionContext,
)
from cti_app.domain.investigation import (
    EvidenceKind,
    EvidenceObservation,
    FindingAssessment,
    FindingKind,
    InvestigationBudget,
    InvestigationFinding,
)


class SnapshotPort:
    async def resolve(self, synthesis_artifact_id):
        raise AssertionError("finding tools validate claims by investigation id")

    async def get_claims(self, investigation_id, claim_ids=()):
        return tuple(
            ArticleClaimV1(id=item, statement="claim", source_refs=()) for item in claim_ids
        )


class InvestigationRepository:
    async def get(self, investigation_id):
        return object()


def make_observation(investigation_id, object_id="sample-a"):
    digest = hashlib.sha256(object_id.encode()).hexdigest()
    return EvidenceObservation(
        investigation_id=investigation_id,
        kind=EvidenceKind.BINARY_ANALYSIS,
        blob_id=uuid4(),
        sha256=digest,
        source="sample.analyze",
        source_version="analysis-v1",
        observed_at=datetime.now(UTC),
        object_type="sample",
        object_id=object_id,
    )


def make_adapter(investigation_id):
    observations = InMemoryEvidenceObservationRepository()
    findings = InMemoryFindingRepository()
    registry = InMemoryToolRegistry()
    register_operator_finding_tools(
        registry,
        findings=findings,
        observations=observations,
        investigations=InvestigationRepository(),
        article_snapshots=SnapshotPort(),
    )
    registered = registry.get("finding.propose", OPERATOR_FINDING_SCHEMA_VERSION)
    assert registered is not None
    return findings, observations, registered[1]


def context(investigation_id):
    return ToolExecutionContext(
        investigation_id=investigation_id,
        envelope=None,
        budget=InvestigationBudget(limits={}),
        idempotency_key="operator-write:test",
    )


def proposal(**overrides):
    return {
        "action": "propose",
        "kind": "capability",
        "assessment": "supported",
        "statement": "The measured sample exposes capability A.",
        "subject_ref": "sample-a",
        "observation_refs": [],
        "claim_refs": [],
        "novelty": None,
        "scope": "static analysis only",
        "limitations": [],
        **overrides,
    }


@pytest.mark.asyncio
async def test_supported_operator_finding_without_real_observation_is_downgraded() -> None:
    investigation_id = uuid4()
    findings, _observations, adapter = make_adapter(investigation_id)

    result = await adapter.execute(proposal(), context(investigation_id))

    persisted = await findings.list_for_investigation(investigation_id)
    assert result.status.value == "succeeded"
    assert len(persisted) == 1
    assert persisted[0].assessment is FindingAssessment.INCONCLUSIVE
    assert "Subject reference: sample-a" in persisted[0].scope
    assert result.output["assessment_requested"] == "supported"
    assert result.output["assessment_recorded"] == "inconclusive"
    assert result.output["assessment_downgrade_code"] == "downgraded_without_observation"
    assert "object_id matches subject_ref" in result.output["assessment_prewrite_message"]


@pytest.mark.asyncio
async def test_operator_finding_rejects_absent_and_cross_investigation_evidence() -> None:
    investigation_id = uuid4()
    foreign_id = uuid4()
    _findings, observations, adapter = make_adapter(investigation_id)
    absent = uuid4()
    missing = await adapter.execute(
        proposal(observation_refs=[str(absent)]), context(investigation_id)
    )
    foreign = make_observation(foreign_id)
    await observations.append_if_absent(foreign)
    mismatched = await adapter.execute(
        proposal(observation_refs=[str(foreign.id)]), context(investigation_id)
    )

    assert missing.error_code == "finding_observation_not_found"
    assert mismatched.error_code == "finding_observation_investigation_mismatch"


@pytest.mark.asyncio
async def test_finding_and_advisor_material_cannot_be_cited_as_finding_evidence() -> None:
    investigation_id = uuid4()
    findings, observations, adapter = make_adapter(investigation_id)
    bridge_finding = InvestigationFinding(
        investigation_id=investigation_id,
        kind=FindingKind.CAPABILITY,
        assessment=FindingAssessment.INCONCLUSIVE,
        statement="Bridge suggested an unverified capability.",
        observation_refs=(),
    )
    await findings.append_version(bridge_finding, expected_previous_id=None)
    colliding_observation = EvidenceObservation(
        id=bridge_finding.id,
        investigation_id=investigation_id,
        kind=EvidenceKind.OTHER,
        blob_id=uuid4(),
        sha256=hashlib.sha256(b"finding-id-collision").hexdigest(),
        source="synthetic-test",
        source_version="1",
        observed_at=datetime.now(UTC),
        object_type="test_observation",
        object_id=str(uuid4()),
    )
    await observations.append_if_absent(colliding_observation)
    advisor_observation = EvidenceObservation(
        investigation_id=investigation_id,
        kind=EvidenceKind.OTHER,
        blob_id=uuid4(),
        sha256=hashlib.sha256(b"advisor-result").hexdigest(),
        source="advisor.consult",
        source_version="advisor-consult.v1",
        observed_at=datetime.now(UTC),
        object_type="advisor_call",
        object_id=str(uuid4()),
    )
    await observations.append_if_absent(advisor_observation)

    cited_finding = await adapter.execute(
        proposal(observation_refs=[str(bridge_finding.id)]), context(investigation_id)
    )
    cited_advice = await adapter.execute(
        proposal(observation_refs=[str(advisor_observation.id)]), context(investigation_id)
    )

    assert cited_finding.error_code == "finding_observation_not_found"
    assert cited_advice.error_code == "advisory_observation_not_evidence"


@pytest.mark.asyncio
async def test_supported_finding_requires_matching_observation_and_deduplicates() -> None:
    investigation_id = uuid4()
    findings, observations, adapter = make_adapter(investigation_id)
    observation = make_observation(investigation_id)
    await observations.append_if_absent(observation)

    result = await adapter.execute(
        proposal(observation_refs=[str(observation.id)]), context(investigation_id)
    )
    duplicate = await adapter.execute(
        proposal(observation_refs=[str(observation.id)]), context(investigation_id)
    )
    downgraded = await adapter.execute(
        proposal(subject_ref="different-object", observation_refs=[str(observation.id)]),
        context(investigation_id),
    )
    nonmatching = make_observation(investigation_id, object_id="another-object")
    await observations.append_if_absent(nonmatching)
    revised = await adapter.execute(
        proposal(
            action="revise",
            finding_id=result.output["finding_id"],
            expected_finding_version=1,
            subject_ref=None,
            observation_refs=[str(nonmatching.id)],
            statement="The measured sample exposes an infection chain.",
        ),
        context(investigation_id),
    )

    persisted = await findings.list_for_investigation(investigation_id)
    assert result.status.value == "succeeded"
    assert duplicate.output["finding_id"] == result.output["finding_id"]
    assert len(persisted) == 3
    current = next(item for item in persisted if "different-object" in item.scope)
    assert downgraded.status.value == "succeeded"
    assert downgraded.output["assessment"] == "qualified"
    assert downgraded.output["assessment_requested"] == "supported"
    assert downgraded.output["assessment_recorded"] == "qualified"
    assert downgraded.output["assessment_downgrade_code"] == ("downgraded_no_matching_observation")
    assert revised.status.value == "succeeded"
    assert revised.output["assessment_requested"] == "supported"
    assert revised.output["assessment_recorded"] == "qualified"
    assert revised.output["assessment_downgrade_code"] == "downgraded_no_matching_observation"
    assert current.assessment is FindingAssessment.QUALIFIED


@pytest.mark.asyncio
async def test_supported_finding_without_subject_warns_before_append_and_records_reason() -> None:
    investigation_id = uuid4()
    findings, observations, adapter = make_adapter(investigation_id)
    observation = make_observation(investigation_id)
    await observations.append_if_absent(observation)

    result = await adapter.execute(
        proposal(
            kind="infection_chain",
            subject_ref=None,
            observation_refs=[str(observation.id)],
        ),
        context(investigation_id),
    )

    persisted = await findings.list_for_investigation(investigation_id)
    assert len(persisted) == 1
    assert persisted[0].assessment is FindingAssessment.INCONCLUSIVE
    assert result.output["assessment_requested"] == "supported"
    assert result.output["assessment_recorded"] == "inconclusive"
    assert result.output["assessment_downgrade_code"] == "downgraded_no_matching_subject"
    message = result.output["assessment_prewrite_message"]
    assert "Before saving" in message
    assert "subject_ref" in message
    assert "sample-a" not in message
