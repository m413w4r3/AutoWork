from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from cti_app.application.invariants import InvariantProposalResult, InvariantRegistryService
from cti_app.application.investigation_composition import RepositorySampleFeaturePackReader
from cti_app.application.investigation_rule_tools import register_rule_tools
from cti_app.application.investigation_signature_bridge_tools import (
    register_signature_bridge_tools,
    signature_bridge_tool_capabilities,
)
from cti_app.application.investigation_tools import (
    InMemoryToolRegistry,
    ToolExecutionContext,
)
from cti_app.application.production_artifact_store import (
    MAX_ARTIFACT_BYTES,
    ProductionArtifactStore,
)
from cti_app.application.rule_workbench import (
    RuleCorpusBytesUnavailable,
    RuleWorkbench,
)
from cti_app.application.sample_similarity import (
    SampleSimilarityService,
    StoredFamilyFeatureComparison,
)
from cti_app.domain.analysis import SampleFeatureSetV1, SampleFormat
from cti_app.domain.blobs import BlobDescriptor, BlobRecord
from cti_app.domain.classification import TLP
from cti_app.domain.goodware import NonDiscriminantPatternRegistry
from cti_app.domain.invariants import (
    CandidateInvariant,
    FeatureMeasurements,
    ResolvedFeature,
    SampleFeatureProvenance,
)
from cti_app.domain.investigation import (
    BudgetDimension,
    DetectionCandidateStatus,
    DetectionCandidateVersion,
    InvestigationBudget,
    SampleAssociation,
    SampleOrigin,
    SampleQualification,
    ToolInvocationStatus,
)
from cti_app.domain.legitimate_services import LegitimateServiceRegistry
from cti_app.domain.rule_workbench import (
    RuleConditionStrategy,
    RuleCorpusInventoryItem,
    RuleMotif,
    RuleMotifIssueCode,
    RuleMotifKind,
    RuleMotifProvenanceKind,
    RuleSampleProvenance,
    RuleTestCase,
    RuleTestCorpusRole,
)
from cti_app.domain.sample_similarity import (
    CorpusMember,
    CorpusSnapshot,
    FamilyFeatureClass,
    FamilyFeatureComparisonV1,
    FeatureComparison,
    FeatureRejectionReason,
    FeatureSource,
    SampleFeaturePresence,
    SignatureCandidate,
    SignatureMotifKind,
    SimilarityFeatureKind,
    SimilarityLimits,
    SimilarityPolicy,
    SimilarityStatus,
)
from cti_app.infrastructure.yara_runner import IsolatedYaraRunner

_INVESTIGATION_ID = UUID("1a602d9c-f9a8-45a8-94c7-0a99df1c79e1")
_A = hashlib.sha256(b"sample-a").hexdigest()
_B = hashlib.sha256(b"sample-b").hexdigest()
_C = hashlib.sha256(b"sample-c").hexdigest()
_FEATURE_KEY = hashlib.sha256(b"signature feature").hexdigest()


class _FakeSimilarity:
    def __init__(self, comparison: FamilyFeatureComparisonV1) -> None:
        self.comparison = comparison

    async def compare(
        self, *, investigation_id: UUID, sample_sha256s: Sequence[str]
    ) -> StoredFamilyFeatureComparison:
        assert investigation_id == _INVESTIGATION_ID
        assert set(sample_sha256s) == set(self.comparison.comparison_sample_sha256s)
        return StoredFamilyFeatureComparison(
            comparison=self.comparison,
            artifact_blob_id=uuid4(),
            artifact_sha256=self.comparison.sha256,
            artifact_size=len(self.comparison.canonical_bytes),
        )


class _FakeAssociations:
    def __init__(self, sample_hashes: Sequence[str]) -> None:
        self.sample_hashes = tuple(sample_hashes)

    async def list_for_investigation(self, investigation_id: UUID) -> tuple[Any, ...]:
        assert investigation_id == _INVESTIGATION_ID
        return tuple(SimpleNamespace(sample_sha256=item) for item in self.sample_hashes)


class _FakeRecorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.observation_id = uuid4()
        self.json_observations: dict[str, Any] = {}
        self.payloads: dict[UUID, Mapping[str, Any]] = {}
        self.observations: list[Any] = []

    async def record_existing_blob(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(id=self.observation_id)

    async def record_json(self, **kwargs: Any) -> Any:
        key = str(kwargs.get("idempotency_key") or uuid4())
        if key not in self.json_observations:
            blob_id = uuid4()
            digest = hashlib.sha256(
                ProductionArtifactStore.canonical_json_bytes(kwargs["payload"])
            ).hexdigest()
            observation = SimpleNamespace(
                id=uuid4(),
                investigation_id=kwargs["investigation_id"],
                kind=kwargs["kind"],
                object_type=kwargs["object_type"],
                object_id=kwargs["object_id"],
                blob_id=blob_id,
                sha256=digest,
                observed_at=datetime.now(UTC),
            )
            self.json_observations[key] = observation
            self.payloads[blob_id] = kwargs["payload"]
            self.observations.append(observation)
        return self.json_observations[key]

    async def list_for_investigation(self, investigation_id: UUID) -> tuple[Any, ...]:
        return tuple(
            item for item in self.observations if item.investigation_id == investigation_id
        )

    async def read_json(
        self, blob_id: UUID, *, max_bytes: int | None = MAX_ARTIFACT_BYTES
    ) -> Mapping[str, Any]:
        return self.payloads[blob_id]


class _FakeUow:
    def __init__(self, sample_hashes: Sequence[str]) -> None:
        self.analyst_investigations = SimpleNamespace(
            get=self._investigation,
        )
        self.investigation_goodware_baselines = SimpleNamespace(get=self._no_baseline)
        self.samples = SimpleNamespace(list_for_subject=self._samples)
        self.blobs = SimpleNamespace(get=self._blob)
        self.invariants: Any = None
        self.subject_id = uuid4()
        self.samples_by_blob = {uuid4(): sample_hash for sample_hash in sample_hashes}
        self.sample_rows = [
            SimpleNamespace(id=uuid4(), blob_id=blob_id) for blob_id in self.samples_by_blob
        ]

    async def _investigation(self, investigation_id: UUID) -> Any:
        assert investigation_id == _INVESTIGATION_ID
        return SimpleNamespace(subject_id=self.subject_id, cycle_number=1)

    async def _no_baseline(self, investigation_id: UUID) -> None:
        assert investigation_id == _INVESTIGATION_ID
        return None

    async def _samples(self, subject_id: UUID) -> Sequence[Any]:
        assert subject_id == self.subject_id
        return tuple(self.sample_rows)

    async def _blob(self, blob_id: UUID) -> Any:
        sample_hash = self.samples_by_blob[blob_id]
        return SimpleNamespace(descriptor=SimpleNamespace(sha256=sample_hash))

    async def commit(self) -> None:
        return None

    async def __aenter__(self) -> _FakeUow:
        return self

    async def __aexit__(self, *args: Any) -> None:
        del args


class _FakeUowFactory:
    def __init__(self, sample_hashes: Sequence[str]) -> None:
        self.uow = _FakeUow(sample_hashes)

    def __call__(self) -> AbstractAsyncContextManager[Any]:
        return self.uow


class _PersistedSampleFeatureSets:
    """In-memory repository with the persisted row shape consumed by the reader."""

    def __init__(self, *, include_id: bool) -> None:
        self.include_id = include_id
        self.rows: list[dict[str, Any]] = []

    async def add_if_absent(self, feature_set: SampleFeatureSetV1, feature_blob_id: UUID) -> bool:
        self.rows.append(
            {
                "id": str(uuid4()),
                "sample_id": str(feature_set.sample_id),
                "blob_id": str(feature_set.blob_id),
                "feature_blob_id": str(feature_blob_id),
                "blob_sha256": feature_set.sha256,
                "extractor_version": feature_set.extractor_version,
                "parameters_sha256": feature_set.parameters_sha256,
                "payload": feature_set.as_json(),
            }
        )
        return True

    async def index(self, feature_set: SampleFeatureSetV1) -> None:
        del feature_set

    async def list_for_samples(self, sample_ids: Sequence[UUID]) -> list[dict[str, Any]]:
        requested = {str(sample_id) for sample_id in sample_ids}
        result = [
            dict(row)
            for row in self.rows
            if row["sample_id"] in requested
        ]
        if not self.include_id:
            for row in result:
                row.pop("id", None)
        return result

    def id_for_sample(self, sample_id: UUID) -> str:
        return next(row["id"] for row in self.rows if row["sample_id"] == str(sample_id))


class _FixedCorpusSnapshots:
    def __init__(self, snapshot: CorpusSnapshot) -> None:
        self.snapshot = snapshot

    async def get_snapshot(self, investigation_id: UUID) -> CorpusSnapshot:
        assert investigation_id == self.snapshot.investigation_id
        return self.snapshot


class _SimilarityArtifactStore:
    async def ingest(self, source: Any, *, logical_bucket: str, mime_type: str) -> BlobRecord:
        payload = source.read()
        return BlobRecord(
            id=uuid4(),
            descriptor=BlobDescriptor(
                sha256=hashlib.sha256(payload).hexdigest(),
                size=len(payload),
                mime_type=mime_type,
                logical_bucket=logical_bucket,
            ),
        )


async def _persisted_similarity_service(
    *, include_pack_id: bool
) -> tuple[SampleSimilarityService, _FakeUowFactory, _PersistedSampleFeatureSets, dict[str, str]]:
    sample_hashes = (_A, _B, _C)
    uow_factory = _FakeUowFactory(sample_hashes)
    repository = _PersistedSampleFeatureSets(include_id=include_pack_id)
    uow_factory.uow.sample_feature_sets = repository
    sample_by_hash = {
        uow_factory.uow.samples_by_blob[row.blob_id]: row
        for row in uow_factory.uow.sample_rows
    }
    pack_ids: dict[str, str] = {}
    for sample_hash, value, offset in (
        (_A, "PersistedFeatureProvenanceMarker", 16),
        (_B, "PersistedFeatureProvenanceMarker", 24),
        (_C, "DifferentContextFeatureMarker", 40),
    ):
        sample = sample_by_hash[sample_hash]
        feature_set = SampleFeatureSetV1(
            sample_id=sample.id,
            blob_id=sample.blob_id,
            extractor_version="static-v1",
            parameters_sha256="c" * 64,
            format=SampleFormat.UNKNOWN,
            size=128,
            md5="a" * 32,
            sha1="b" * 40,
            sha256=sample_hash,
            strings=(
                {"value": value, "encoding": "ascii", "offset": offset, "occurrence_count": 1},
            ),
            sections=(),
            imports=(),
            exports=(),
            resources=(),
            signature=None,
            imphash=None,
            ssdeep=None,
            tlsh=None,
            rich_header_hash=None,
            opcode_fragment16=(),
            partial_errors=(),
            tlp=TLP.CLEAR,
            do_not_submit=False,
            external_llm_allowed=False,
        )
        assert await repository.add_if_absent(feature_set, uuid4())
        await repository.index(feature_set)
        pack_ids[sample_hash] = repository.id_for_sample(sample.id)

    reader = RepositorySampleFeaturePackReader(uow_factory.uow, _INVESTIGATION_ID)
    snapshot = CorpusSnapshot(
        investigation_id=_INVESTIGATION_ID,
        members=tuple(
            CorpusMember(sample_sha256=sample_hash, qualification="candidate", origin="seed")
            for sample_hash in sample_hashes
        ),
    )
    service = SampleSimilarityService(
        feature_packs=reader,
        corpus_snapshots=_FixedCorpusSnapshots(snapshot),  # type: ignore[arg-type]
        artifacts=_SimilarityArtifactStore(),
    )
    return service, uow_factory, repository, pack_ids


class _FakeInvariantRegistry:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def propose(self, **kwargs: Any) -> InvariantProposalResult:
        self.calls.append(kwargs)
        invariant = CandidateInvariant(
            investigation_id=kwargs["investigation_id"],
            type=kwargs["type"],
            category=kwargs["category"],
            pattern=kwargs["pattern"],
            proposal_key=hashlib.sha256(kwargs["pattern"].encode()).hexdigest(),
            provenances=tuple(kwargs["provenances"]),
            positive_support=len(kwargs["sample_ids"]),
        )
        return InvariantProposalResult(invariant=invariant, rejection=None)


class _FakeRuleTools:
    signature_bridge_available = True

    def __init__(
        self, *, comparison_status: ToolInvocationStatus = ToolInvocationStatus.SUCCEEDED
    ) -> None:
        self.calls: list[tuple[str, Mapping[str, Any]]] = []
        self.candidate_id = uuid4()
        self.comparison_status = comparison_status

    async def execute(
        self,
        name: str,
        arguments: Mapping[str, Any],
        context: ToolExecutionContext,
    ) -> tuple[Mapping[str, Any], ToolInvocationStatus, tuple[UUID, ...]]:
        del context
        self.calls.append((name, arguments))
        if name == "rule.propose":
            return (
                {
                    "candidate_id": str(self.candidate_id),
                    "version": "v1",
                    "candidate_status": "tested",
                    "observation_refs": [str(uuid4())],
                },
                ToolInvocationStatus.SUCCEEDED,
                (uuid4(),),
            )
        return (
            {"version_a": "v1", "version_b": "v2", "false_positives_added": []},
            self.comparison_status,
            (uuid4(),),
        )

    async def revise_with_added_motifs(
        self,
        arguments: Mapping[str, Any],
        context: ToolExecutionContext,
    ) -> tuple[Mapping[str, Any], ToolInvocationStatus, tuple[UUID, ...]]:
        del context
        self.calls.append(("rule.revise", arguments))
        return (
            {
                "candidate_id": arguments["candidate_id"],
                "version": f"v{arguments['parent_version'] + 1}",
                "candidate_status": "tested",
            },
            ToolInvocationStatus.SUCCEEDED,
            (uuid4(),),
        )


def _comparison(
    *,
    sample_hashes: Sequence[str],
    positive_hashes: Sequence[str],
    qualified: bool,
    rejection_reasons: tuple[FeatureRejectionReason, ...] = (),
    pattern: str = "Qz9Vn5Hs",
) -> FamilyFeatureComparisonV1:
    feature_set_ids = {sample_hash: uuid4() for sample_hash in positive_hashes}
    presences = tuple(
        SampleFeaturePresence(
            sample_sha256=sample_hash,
            present=sample_hash in positive_hashes,
            measured=True,
            selected=True,
            qualification="candidate",
            offsets=(16 + index,) if sample_hash in positive_hashes else (),
            sources=(
                FeatureSource(
                    source_kind="sample_feature_pack",
                    source_id=str(feature_set_ids[sample_hash]),
                    extractor_version="strings-v1",
                    offset=16 + index,
                ),
            )
            if sample_hash in positive_hashes
            else (),
        )
        for index, sample_hash in enumerate(sample_hashes)
    )
    candidate = SignatureCandidate(
        feature_key=_FEATURE_KEY,
        motif_kind=SignatureMotifKind.ASCII,
        pattern=pattern,
        qualified=qualified,
        positive_support=len(positive_hashes),
        positive_sample_sha256s=tuple(positive_hashes),
        source_offsets=tuple(item for item in presences if item.present),
        rejection_reasons=rejection_reasons,
    )
    feature = FeatureComparison(
        feature_key=_FEATURE_KEY,
        kind=SimilarityFeatureKind.STRING,
        value=pattern,
        encoding="ascii",
        feature_class=FamilyFeatureClass.CORE_STRONGLY_SHARED,
        rank=1,
        positive_support=len(positive_hashes),
        positive_sample_count=len(sample_hashes),
        corpus_support=len(positive_hashes),
        corpus_sample_count=len(sample_hashes),
        goodware_occurrence_count=0,
        comparison_exclusive=True,
        rejection_reasons=rejection_reasons,
        rationale=(),
        sample_presence=presences,
        signature_candidates=(candidate,),
    )
    return FamilyFeatureComparisonV1(
        investigation_id=_INVESTIGATION_ID,
        corpus_snapshot_sha256=hashlib.sha256(b"corpus").hexdigest(),
        comparison_sample_sha256s=tuple(sample_hashes),
        corpus_sample_sha256s=tuple(sample_hashes),
        status=SimilarityStatus.COMPLETE,
        policy=SimilarityPolicy(),
        limits=SimilarityLimits(
            selected_samples=len(sample_hashes),
            corpus_samples=len(sample_hashes),
            features=1,
        ),
        extractor_versions=(),
        features=(feature,),
        recommended_next_tests=(),
    )


def _bridge_context() -> ToolExecutionContext:
    budget = InvestigationBudget(limits={BudgetDimension.TOOL_SECONDS: 600})
    return ToolExecutionContext(
        investigation_id=_INVESTIGATION_ID,
        envelope=None,
        budget=budget,
        idempotency_key="signature-bridge-test",
        available_capabilities=frozenset({"rule.propose_from_candidates"}),
    )


def _bridge_harness(
    comparison: FamilyFeatureComparisonV1,
    *,
    service: Any | None = None,
    sample_hashes: Sequence[str] | None = None,
    uow_factory: Any | None = None,
    invariant_registry: Any | None = None,
) -> tuple[InMemoryToolRegistry, dict[str, Any]]:
    service = service or _FakeSimilarity(comparison)
    associations = _FakeAssociations(sample_hashes or comparison.comparison_sample_sha256s)
    recorder = _FakeRecorder()
    uow_factory = uow_factory or _FakeUowFactory(comparison.comparison_sample_sha256s)
    invariant_registry = invariant_registry or _FakeInvariantRegistry()
    rule_tools = _FakeRuleTools()
    registry = InMemoryToolRegistry()
    register_signature_bridge_tools(
        registry,
        service=service,  # type: ignore[arg-type]
        sample_associations=associations,  # type: ignore[arg-type]
        recorder=recorder,  # type: ignore[arg-type]
        uow_factory=uow_factory,  # type: ignore[arg-type]
        invariant_registry=invariant_registry,  # type: ignore[arg-type]
        rule_tools=rule_tools,  # type: ignore[arg-type]
    )
    dependencies = {
        "service": service,
        "associations": associations,
        "recorder": recorder,
        "uow_factory": uow_factory,
        "invariant_registry": invariant_registry,
        "rule_tools": rule_tools,
    }
    return registry, dependencies


@pytest.mark.asyncio
async def test_bridge_records_p09_provenance_and_proposes_rule_v1() -> None:
    comparison = _comparison(sample_hashes=(_A, _B), positive_hashes=(_A, _B), qualified=True)
    registry, dependencies = _bridge_harness(comparison)
    assert signature_bridge_tool_capabilities(
        service=dependencies["service"],
        sample_associations=dependencies["associations"],
        recorder=dependencies["recorder"],
        uow_factory=dependencies["uow_factory"],
        invariant_registry=dependencies["invariant_registry"],
        rule_tools=dependencies["rule_tools"],
    ) == frozenset({"rule.propose_from_candidates"})
    registration = registry.get("rule.propose_from_candidates", "1")
    assert registration is not None
    _definition, adapter = registration

    result = await adapter.execute(
        {
            "sample_sha256s": [_A, _B],
            "feature_keys": [_FEATURE_KEY],
            "condition": "any",
        },
        _bridge_context(),
    )

    assert result.status is ToolInvocationStatus.SUCCEEDED
    assert result.output["sample_membership_changed"] is False
    assert result.output["p10_status"] == "not_invoked"
    assert "P10 n'est pas invoqué" in result.output["limitations"][0]
    assert "p10_input_invariant_ids" not in result.output
    invariant_call = dependencies["invariant_registry"].calls[0]
    assert invariant_call["positive_sample_confirmed"] is False
    assert len(invariant_call["provenances"]) == 2
    assert all(isinstance(item, SampleFeatureProvenance) for item in invariant_call["provenances"])
    rule_name, rule_arguments = dependencies["rule_tools"].calls[0]
    assert rule_name == "rule.propose"
    motif = rule_arguments["motifs"][0]
    assert motif["provenance_kind"] == RuleMotifProvenanceKind.P09_INVARIANT.value
    assert motif["observation_refs"] == [str(dependencies["recorder"].observation_id)]
    assert _FEATURE_KEY in motif["rationale"]
    assert len(result.observation_refs) == 2


@pytest.mark.asyncio
async def test_persisted_feature_set_ids_resolve_through_similarity_and_signature_bridge() -> None:
    service, uow_factory, _feature_sets, pack_ids = await _persisted_similarity_service(
        include_pack_id=True
    )
    stored = await service.compare(
        investigation_id=_INVESTIGATION_ID,
        sample_sha256s=(_A, _B),
    )
    feature = next(
        item for item in stored.comparison.features
        if item.value == "PersistedFeatureProvenanceMarker"
    )
    candidate = feature.signature_candidates[0]
    measured_sources = {
        presence.sample_sha256: presence.sources[0]
        for presence in candidate.source_offsets
    }
    assert measured_sources[_A].source_id == pack_ids[_A]
    assert measured_sources[_B].source_id == pack_ids[_B]
    assert measured_sources[_A].extractor_version == "static-v1"
    assert measured_sources[_A].parameters_sha256 == "c" * 64
    assert measured_sources[_A].offset == 16
    assert measured_sources[_B].offset == 24

    sample_hash_by_id = {
        sample.id: uow_factory.uow.samples_by_blob[sample.blob_id]
        for sample in uow_factory.uow.sample_rows
    }
    invariant_repository = _MemoryInvariantRepository(
        sample_hash_by_id=sample_hash_by_id,
        positive_hashes_by_value={
            "persistedfeatureprovenancemarker": {_A, _B},
        },
        feature_set_ids_by_hash=pack_ids,
        feature_offsets_by_hash={_A: (16,), _B: (24,)},
    )
    uow_factory.uow.invariants = invariant_repository
    invariant_registry = InvariantRegistryService(uow_factory)  # type: ignore[arg-type]
    registry, dependencies = _bridge_harness(
        stored.comparison,
        service=service,
        sample_hashes=(_A, _B, _C),
        uow_factory=uow_factory,
        invariant_registry=invariant_registry,
    )
    registration = registry.get("rule.propose_from_candidates", "1")
    assert registration is not None
    _definition, adapter = registration
    result = await adapter.execute(
        {
            "sample_sha256s": [_A, _B],
            "feature_keys": [candidate.feature_key],
            "condition": "any",
        },
        _bridge_context(),
    )

    assert result.status is ToolInvocationStatus.SUCCEEDED
    assert result.output["candidates"][0]["status"] == "p09_proposed"
    assert dependencies["rule_tools"].calls[0][0] == "rule.propose"
    proposed = next(iter(invariant_repository.invariants_by_key.values()))
    assert {item.sample_sha256: item.feature_id for item in proposed.provenances} == {
        _A: pack_ids[_A],
        _B: pack_ids[_B],
    }


@pytest.mark.asyncio
async def test_missing_persisted_feature_pack_id_is_reported_without_inventing_provenance() -> None:
    service, uow_factory, _feature_sets, _pack_ids = await _persisted_similarity_service(
        include_pack_id=False
    )
    stored = await service.compare(
        investigation_id=_INVESTIGATION_ID,
        sample_sha256s=(_A, _B),
    )
    feature = next(
        item for item in stored.comparison.features
        if item.value == "PersistedFeatureProvenanceMarker"
    )
    candidate = feature.signature_candidates[0]
    assert all(
        source.source_id is None
        for presence in candidate.source_offsets
        for source in presence.sources
    )
    registry, dependencies = _bridge_harness(
        stored.comparison,
        service=service,
        sample_hashes=(_A, _B, _C),
        uow_factory=uow_factory,
    )
    registration = registry.get("rule.propose_from_candidates", "1")
    assert registration is not None
    _definition, adapter = registration
    result = await adapter.execute(
        {
            "sample_sha256s": [_A, _B],
            "feature_keys": [candidate.feature_key],
            "condition": "any",
        },
        _bridge_context(),
    )

    decision = result.output["candidates"][0]
    assert result.status is ToolInvocationStatus.EMPTY
    assert decision["status"] == "not_proposed"
    assert "p09_source_provenance_unresolvable" in decision["reasons"]
    assert list(decision["reason_codes"]) == ["p09_feature_pack_id_missing"]
    assert "Re-run sample analysis to refresh the feature pack" in decision["message"]
    assert dependencies["invariant_registry"].calls == []
    assert dependencies["rule_tools"].calls == []


@pytest.mark.asyncio
async def test_new_sample_proposes_v2_and_runs_existing_before_after_compare() -> None:
    comparison = _comparison(
        sample_hashes=(_A, _B, _C),
        positive_hashes=(_C,),
        qualified=False,
        rejection_reasons=(FeatureRejectionReason.INSUFFICIENT_POSITIVE_SUPPORT,),
        pattern="Ty7Kp3Wq",
    )
    registry, dependencies = _bridge_harness(comparison)
    registration = registry.get("rule.propose_from_candidates", "1")
    assert registration is not None
    _definition, adapter = registration

    result = await adapter.execute(
        {
            "sample_sha256s": [_A, _B, _C],
            "feature_keys": [_FEATURE_KEY],
            "condition": "any",
            "candidate_id": str(dependencies["rule_tools"].candidate_id),
            "parent_version": 1,
        },
        _bridge_context(),
    )

    assert result.status is ToolInvocationStatus.SUCCEEDED
    assert result.output["rule"]["version"] == "v2"
    assert result.output["before_after"]["version_a"] == "v1"
    assert result.output["before_after"]["version_b"] == "v2"
    assert result.output["sample_membership_changed"] is False
    names = [name for name, _arguments in dependencies["rule_tools"].calls]
    assert names == ["rule.revise", "rule.compare"]
    revise_args = dependencies["rule_tools"].calls[0][1]
    assert revise_args["motifs"][0]["sample_sha256"] == _C


@pytest.mark.asyncio
async def test_failed_required_v2_comparison_marks_bridge_partial() -> None:
    comparison = _comparison(
        sample_hashes=(_A, _B, _C),
        positive_hashes=(_C,),
        qualified=False,
        rejection_reasons=(FeatureRejectionReason.INSUFFICIENT_POSITIVE_SUPPORT,),
        pattern="Ty7Kp3Wq",
    )
    registry, dependencies = _bridge_harness(comparison)
    dependencies["rule_tools"].comparison_status = ToolInvocationStatus.FAILED
    registration = registry.get("rule.propose_from_candidates", "1")
    assert registration is not None
    _definition, adapter = registration

    result = await adapter.execute(
        {
            "sample_sha256s": [_A, _B, _C],
            "feature_keys": [_FEATURE_KEY],
            "condition": "any",
            "candidate_id": str(dependencies["rule_tools"].candidate_id),
            "parent_version": 1,
        },
        _bridge_context(),
    )

    assert result.status is ToolInvocationStatus.PARTIAL
    assert result.output["before_after_status"] == ToolInvocationStatus.FAILED.value


class _MemoryCorpus:
    def __init__(self, samples: Mapping[str, bytes]) -> None:
        self.samples = dict(samples)

    async def get_bytes_for_sample(self, sample_sha256: str) -> bytes:
        try:
            return self.samples[sample_sha256]
        except KeyError as exc:
            raise RuleCorpusBytesUnavailable(sample_sha256) from exc

    async def get_artifact_id_for_sample(self, sample_sha256: str) -> UUID:
        if sample_sha256 not in self.samples:
            raise RuleCorpusBytesUnavailable(sample_sha256)
        return uuid4()


class _MemoryCandidateRepository:
    def __init__(self) -> None:
        self.versions: dict[UUID, list[DetectionCandidateVersion]] = {}

    async def get(self, version_id: UUID) -> DetectionCandidateVersion | None:
        return next(
            (
                item
                for versions in self.versions.values()
                for item in versions
                if item.id == version_id
            ),
            None,
        )

    async def list_for_candidate(self, candidate_id: UUID) -> tuple[DetectionCandidateVersion, ...]:
        return tuple(self.versions.get(candidate_id, ()))

    async def append_version(
        self,
        version: DetectionCandidateVersion,
        *,
        expected_previous_id: UUID | None,
    ) -> DetectionCandidateVersion:
        versions = self.versions.setdefault(version.candidate_id, [])
        assert (versions[-1].id if versions else None) == expected_previous_id
        versions.append(version)
        return version


class _MemoryInvariantRepository:
    """Stateful P09 persistence port used with the real registry service."""

    def __init__(
        self,
        *,
        sample_hash_by_id: Mapping[UUID, str],
        positive_hashes_by_value: Mapping[str, set[str]],
        feature_set_ids_by_hash: Mapping[str, str] | None = None,
        feature_offsets_by_hash: Mapping[str, Sequence[int]] | None = None,
    ) -> None:
        self.sample_hash_by_id = dict(sample_hash_by_id)
        self.positive_hashes_by_value = dict(positive_hashes_by_value)
        self.feature_set_ids_by_hash = dict(feature_set_ids_by_hash or {})
        self.feature_offsets_by_hash = {
            sample_hash: set(offsets)
            for sample_hash, offsets in (feature_offsets_by_hash or {}).items()
        }
        self.invariants_by_key: dict[str, CandidateInvariant] = {}

    async def lock_proposal(self, proposal_key: str) -> None:
        del proposal_key

    async def get_proposal_outcome(
        self, proposal_key: str
    ) -> tuple[CandidateInvariant | None, None]:
        return self.invariants_by_key.get(proposal_key), None

    async def resolve_provenance(
        self,
        *,
        provenance: SampleFeatureProvenance,
        invariant_type: Any,
        pattern: str,
    ) -> ResolvedFeature | None:
        del invariant_type
        if provenance.sample_sha256 not in self.positive_hashes_by_value.get(
            pattern.lower(), set()
        ):
            return None
        expected_feature_set_id = self.feature_set_ids_by_hash.get(provenance.sample_sha256)
        if (
            expected_feature_set_id is not None
            and provenance.feature_id != expected_feature_set_id
        ):
            return None
        expected_offsets = self.feature_offsets_by_hash.get(provenance.sample_sha256)
        if expected_offsets is not None and not set(provenance.offsets).issubset(expected_offsets):
            return None
        return ResolvedFeature(
            source_id=provenance.feature_id,
            sample_sha256=provenance.sample_sha256,
            feature_kind="string",
            normalized_value=pattern.lower(),
        )

    async def measure_feature(
        self,
        *,
        feature_kind: str,
        normalized_value: str,
        snapshot_sample_ids: Sequence[UUID],
    ) -> FeatureMeasurements:
        del feature_kind
        present_hashes = self.positive_hashes_by_value.get(normalized_value, set())
        support = sum(
            self.sample_hash_by_id.get(sample_id) in present_hashes
            for sample_id in snapshot_sample_ids
        )
        return FeatureMeasurements(benign_prevalence=0, positive_support=support)

    async def add_invariant(self, invariant: CandidateInvariant) -> CandidateInvariant:
        self.invariants_by_key[invariant.proposal_key] = invariant
        return invariant


class _MemoryRuleAssociations:
    def __init__(self, associations: Sequence[SampleAssociation]) -> None:
        self.associations = tuple(associations)

    async def list_for_investigation(self, investigation_id: UUID) -> tuple[SampleAssociation, ...]:
        return tuple(
            item for item in self.associations if item.investigation_id == investigation_id
        )


class _MemoryRuleCorpusInventory:
    def __init__(self, *, imports: Sequence[RuleCorpusInventoryItem]) -> None:
        self.imports = tuple(imports)

    async def manual_rule_corpus_imports(
        self, investigation_id: UUID
    ) -> Sequence[RuleCorpusInventoryItem]:
        assert investigation_id == _INVESTIGATION_ID
        return self.imports

    async def holdout_sample_sha256s(self, investigation_id: UUID) -> Sequence[str]:
        assert investigation_id == _INVESTIGATION_ID
        return ()


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _case(payload: bytes, role: RuleTestCorpusRole) -> RuleTestCase:
    holdout_roles = {
        RuleTestCorpusRole.HOLDOUT_POSITIVE,
        RuleTestCorpusRole.HOLDOUT_NEGATIVE,
    }
    return RuleTestCase(
        sample_sha256=_digest(payload),
        role=role,
        holdout_designated_at=(datetime(2026, 1, 1, tzinfo=UTC) if role in holdout_roles else None),
    )


def _motif(value: str, *, sample_sha256: str, offset: int, provenance_id: str) -> RuleMotif:
    return RuleMotif(
        kind=RuleMotifKind.STRING,
        value=value,
        provenance_kind=RuleMotifProvenanceKind.BRIDGE,
        provenance_id=provenance_id,
        observation_refs=(uuid4(),),
        sample_sha256=sample_sha256,
        offsets=(offset,),
        rationale="Exact signature candidate linked to its L2 feature and P09 provenance.",
        positive_support=1,
    )


def _output_role(output: Mapping[str, Any], role: RuleTestCorpusRole) -> Mapping[str, Any]:
    report = output.get("report") or output["rule"]["report"]
    return next(item for item in report["roles"] if item["role"] == role.value)


@pytest.mark.asyncio
async def test_real_bridge_uses_p09_and_rule_tools_and_replays_same_candidate() -> None:
    fragment_v1 = b"Qz9Vn5Hs"
    fragment_v2 = b"Ty7Kp3Wq"
    sample_a = b"prefix-a:" + fragment_v1 + b":tail"
    sample_b = b"a-much-longer-prefix:" + fragment_v1 + b":tail"
    sample_c = b"third-sample:" + fragment_v2 + b":tail"
    goodware = b"ordinary synthetic goodware"
    holdout = b"independent holdout:" + fragment_v2
    sample_hashes = tuple(_digest(item) for item in (sample_a, sample_b, sample_c))
    hash_a, hash_b, hash_c = sample_hashes
    goodware_hash, holdout_hash = _digest(goodware), _digest(holdout)
    samples = {_digest(item): item for item in (sample_a, sample_b, sample_c, goodware, holdout)}
    associations = _MemoryRuleAssociations(
        (
            SampleAssociation(
                investigation_id=_INVESTIGATION_ID,
                sample_sha256=hash_a,
                origin=SampleOrigin.SEED,
            ),
            SampleAssociation(
                investigation_id=_INVESTIGATION_ID,
                sample_sha256=hash_b,
                origin=SampleOrigin.SEED,
            ),
            SampleAssociation(
                investigation_id=_INVESTIGATION_ID,
                sample_sha256=hash_c,
                origin=SampleOrigin.RELATIONSHIP,
                qualification=SampleQualification.CANDIDATE,
            ),
        )
    )
    uow_factory = _FakeUowFactory(sample_hashes)
    sample_hash_by_id = {
        sample.id: uow_factory.uow.samples_by_blob[sample.blob_id]
        for sample in uow_factory.uow.sample_rows
    }
    invariant_repository = _MemoryInvariantRepository(
        sample_hash_by_id=sample_hash_by_id,
        positive_hashes_by_value={
            "qz9vn5hs": {hash_a, hash_b},
            "ty7kp3wq": {hash_c},
        },
    )
    uow_factory.uow.invariants = invariant_repository
    invariant_registry = InvariantRegistryService(uow_factory)  # type: ignore[arg-type]
    recorder = _FakeRecorder()
    candidate_repository = _MemoryCandidateRepository()
    corpus_bytes = _MemoryCorpus(samples)
    workbench = RuleWorkbench(
        corpus_bytes=corpus_bytes,  # type: ignore[arg-type]
        yara_engine=IsolatedYaraRunner(),
        detection_candidates=candidate_repository,  # type: ignore[arg-type]
        non_discriminant_patterns=NonDiscriminantPatternRegistry(()),
        legitimate_services=LegitimateServiceRegistry(()),
    )
    inventory = _MemoryRuleCorpusInventory(
        imports=(
            RuleCorpusInventoryItem(
                sample_sha256=goodware_hash,
                role=RuleTestCorpusRole.GOODWARE,
                provenance=RuleSampleProvenance.SYNTHETIC,
                size_bytes=len(goodware),
                source_description="Synthetic benign-like bytes for the local YARA test.",
            ),
            RuleCorpusInventoryItem(
                sample_sha256=holdout_hash,
                role=RuleTestCorpusRole.HOLDOUT_POSITIVE,
                provenance=RuleSampleProvenance.SYNTHETIC,
                size_bytes=len(holdout),
                source_description="Synthetic holdout designated before rule development.",
                designated_at=datetime(2026, 1, 1, tzinfo=UTC),
                observation_id=UUID(int=9901),
            ),
        ),
    )
    rule_registry = InMemoryToolRegistry()
    rule_tools = register_rule_tools(
        rule_registry,
        workbench=workbench,
        candidates=candidate_repository,  # type: ignore[arg-type]
        associations=associations,  # type: ignore[arg-type]
        corpus_bytes=corpus_bytes,  # type: ignore[arg-type]
        recorder=recorder,  # type: ignore[arg-type]
        evidence_observations=recorder,  # type: ignore[arg-type]
        evidence_payloads=recorder,  # type: ignore[arg-type]
        corpus_inventory=inventory,
    )
    initial_comparison = _comparison(
        sample_hashes=sample_hashes[:2],
        positive_hashes=sample_hashes[:2],
        qualified=True,
    )
    similarity = _FakeSimilarity(initial_comparison)
    bridge_registry = InMemoryToolRegistry()
    register_signature_bridge_tools(
        bridge_registry,
        service=similarity,  # type: ignore[arg-type]
        sample_associations=associations,  # type: ignore[arg-type]
        recorder=recorder,  # type: ignore[arg-type]
        uow_factory=uow_factory,  # type: ignore[arg-type]
        invariant_registry=invariant_registry,
        rule_tools=rule_tools,
    )
    registration = bridge_registry.get("rule.propose_from_candidates", "1")
    assert registration is not None
    _definition, adapter = registration
    v1_arguments = {
        "sample_sha256s": list(sample_hashes[:2]),
        "feature_keys": [_FEATURE_KEY],
        "condition": "any",
    }

    v1_result = await adapter.execute(v1_arguments, _bridge_context())
    assert v1_result.status is ToolInvocationStatus.SUCCEEDED
    assert v1_result.output["rule"]["version"] == "v1"
    assert v1_result.output["rule"]["candidate_status"] == DetectionCandidateStatus.CANDIDATE.value
    assert v1_result.output["rule"]["validation_status"] == "untested"
    assert "report" not in v1_result.output["rule"]
    test_output, test_status, _test_refs = await rule_tools.execute(
        "rule.test",
        {
            "candidate_id": v1_result.output["rule"]["candidate_id"],
            "version": 1,
        },
        _bridge_context(),
    )
    assert test_status in {ToolInvocationStatus.SUCCEEDED, ToolInvocationStatus.PARTIAL}
    assert test_output["report"]["validation_status"] == "real_partial"
    assert test_output["report"]["revision_recommendation"] == "none_justified"
    goodware_case = _output_role(test_output, RuleTestCorpusRole.GOODWARE)["test_cases"][0]
    assert goodware_case["provenance"] == RuleSampleProvenance.SYNTHETIC.value
    assert _output_role(test_output, RuleTestCorpusRole.HOLDOUT)["non_matches"] == [holdout_hash]
    assert _output_role(test_output, RuleTestCorpusRole.HOLDOUT)["matches"] == []
    assert _output_role(test_output, RuleTestCorpusRole.GOODWARE)["non_matches"] == [goodware_hash]
    assert (
        len(
            await candidate_repository.list_for_candidate(
                UUID(v1_result.output["rule"]["candidate_id"])
            )
        )
        == 1
    )
    stored_invariant = next(iter(invariant_repository.invariants_by_key.values()))
    assert stored_invariant.positive_sample_confirmed is False
    assert (
        next(
            item for item in associations.associations if item.sample_sha256 == hash_c
        ).qualification
        is SampleQualification.CANDIDATE
    )

    replay = await adapter.execute(v1_arguments, _bridge_context())
    assert replay.status is ToolInvocationStatus.SUCCEEDED
    assert replay.output["rule"]["replayed"] is True
    assert replay.output["rule"]["version_id"] == v1_result.output["rule"]["version_id"]
    assert (
        len(
            await candidate_repository.list_for_candidate(
                UUID(v1_result.output["rule"]["candidate_id"])
            )
        )
        == 1
    )

    similarity.comparison = _comparison(
        sample_hashes=sample_hashes,
        positive_hashes=(hash_c,),
        qualified=False,
        rejection_reasons=(FeatureRejectionReason.INSUFFICIENT_POSITIVE_SUPPORT,),
        pattern=fragment_v2.decode(),
    )
    v2_result = await adapter.execute(
        {
            "sample_sha256s": list(sample_hashes),
            "feature_keys": [_FEATURE_KEY],
            "condition": "any",
            "candidate_id": v1_result.output["rule"]["candidate_id"],
            "parent_version": 1,
        },
        _bridge_context(),
    )
    assert v2_result.status is ToolInvocationStatus.FAILED
    assert v2_result.output["rule"]["error_code"] == "rule_revision_not_justified"
    assert "Aucune révision justifiée" in v2_result.output["rule"]["message"]
    assert (
        len(
            await candidate_repository.list_for_candidate(
                UUID(v1_result.output["rule"]["candidate_id"])
            )
        )
        == 1
    )
    assert (
        next(
            item for item in associations.associations if item.sample_sha256 == hash_c
        ).qualification
        is SampleQualification.CANDIDATE
    )


@pytest.mark.asyncio
async def test_real_workbench_v1_v2_holdout_fp_and_trivial_motif_gate() -> None:
    fragment_v1 = b"Qz9Vn5Hs"
    fragment_v2 = b"Ty7Kp3Wq"
    sample_a = b"prefix-a:" + fragment_v1 + b":tail"
    sample_b = b"a-much-longer-prefix:" + fragment_v1 + b":tail"
    sample_c = b"third-sample:" + fragment_v2 + b":tail"
    goodware = b"ordinary synthetic goodware"
    holdout = b"synthetic holdout without a motif"
    samples = {_digest(item): item for item in (sample_a, sample_b, sample_c, goodware, holdout)}
    repository = _MemoryCandidateRepository()
    workbench = RuleWorkbench(
        corpus_bytes=_MemoryCorpus(samples),  # type: ignore[arg-type]
        yara_engine=IsolatedYaraRunner(),
        detection_candidates=repository,  # type: ignore[arg-type]
        non_discriminant_patterns=NonDiscriminantPatternRegistry(()),
        legitimate_services=LegitimateServiceRegistry(()),
    )
    corpus = (
        _case(sample_a, RuleTestCorpusRole.CONFIRMED_POSITIVE),
        _case(sample_b, RuleTestCorpusRole.CONFIRMED_POSITIVE),
        _case(sample_c, RuleTestCorpusRole.OUT_OF_CLUSTER_CANDIDATE),
        _case(goodware, RuleTestCorpusRole.GOODWARE),
        _case(holdout, RuleTestCorpusRole.HOLDOUT),
    )
    v1_motif = _motif(
        "Qz9Vn5Hs",
        sample_sha256=_digest(sample_a),
        offset=9,
        provenance_id=_FEATURE_KEY,
    )
    v1 = await workbench.revise(
        None,
        new_motifs=(v1_motif,),
        new_condition=RuleConditionStrategy.ANY,
        investigation_id=_INVESTIGATION_ID,
        corpus=corpus,
        selection_bias="Two synthetic samples share one measured fragment.",
        coverage_statement="All positives, goodware, candidate, and holdout bytes were measured.",
    )
    v2_motif = _motif(
        "Ty7Kp3Wq",
        sample_sha256=_digest(sample_c),
        offset=13,
        provenance_id=hashlib.sha256(b"new feature").hexdigest(),
    )
    v2 = await workbench.revise(
        v1,
        new_motifs=(v1_motif, v2_motif),
        new_condition=RuleConditionStrategy.ANY,
        corpus=corpus,
        selection_bias="A new candidate sample escaped v1 and supplied a distinct feature.",
        coverage_statement="All test roles remained measurable in both versions.",
    )
    comparison = await workbench.compare(
        v1,
        v2,
        corpus,
        selection_bias="The same frozen synthetic corpus was retested.",
        coverage_statement="All test roles were measurable before and after.",
    )

    assert v1.version == 1 and v2.version == 2
    assert v2.parent_version_id == v1.id
    assert v1.status is not DetectionCandidateStatus.APPROVED
    assert v2.status is not DetectionCandidateStatus.APPROVED
    report_v1 = await workbench.compile_and_test(
        v1.source,
        corpus,
        selection_bias="measure v1 outcomes",
        coverage_statement="all synthetic corpus roles were measured",
    )
    report_v2 = await workbench.compile_and_test(
        v2.source,
        corpus,
        selection_bias="measure v2 outcomes",
        coverage_statement="all synthetic corpus roles were measured",
    )
    positive_v1 = next(
        role for role in report_v1.roles if role.role is RuleTestCorpusRole.CONFIRMED_POSITIVE
    )
    assert set(positive_v1.matches) == {_digest(sample_a), _digest(sample_b)}
    candidate_v1 = next(
        role for role in report_v1.roles if role.role is RuleTestCorpusRole.OUT_OF_CLUSTER_CANDIDATE
    )
    assert candidate_v1.non_matches == (_digest(sample_c),)
    goodware_v1 = next(role for role in report_v1.roles if role.role is RuleTestCorpusRole.GOODWARE)
    assert goodware_v1.non_matches == (_digest(goodware),)
    out_of_cluster = next(
        role
        for role in comparison.roles
        if role.role is RuleTestCorpusRole.OUT_OF_CLUSTER_CANDIDATE
    )
    assert out_of_cluster.matches_gained == (_digest(sample_c),)
    assert comparison.false_positives_added == ()
    holdout_role = next(role for role in report_v1.roles if role.role is RuleTestCorpusRole.HOLDOUT)
    assert holdout_role.matches == ()
    assert holdout_role.non_matches == (_digest(holdout),)
    holdout_role_v2 = next(
        role for role in report_v2.roles if role.role is RuleTestCorpusRole.HOLDOUT
    )
    assert holdout_role_v2.matches == ()
    assert holdout_role_v2.non_matches == (_digest(holdout),)

    trivial = RuleMotif(
        kind=RuleMotifKind.STRING,
        value="administrator",
        provenance_kind=RuleMotifProvenanceKind.BRIDGE,
        provenance_id="trivial-feature",
        observation_refs=(uuid4(),),
    )
    assert any(
        issue.code is RuleMotifIssueCode.TRIVIAL
        for issue in workbench.validate_motifs((trivial,)).issues
    )

    fp_marker = "FalsePositiveMarker"
    fp_positive = b"positive:" + fp_marker.encode() + b":tail"
    fp_goodware = b"benign:" + fp_marker.encode() + b":tail"
    fp_samples = {_digest(fp_positive): fp_positive, _digest(fp_goodware): fp_goodware}
    fp_workbench = RuleWorkbench(
        corpus_bytes=_MemoryCorpus(fp_samples),  # type: ignore[arg-type]
        yara_engine=IsolatedYaraRunner(),
        detection_candidates=_MemoryCandidateRepository(),  # type: ignore[arg-type]
        non_discriminant_patterns=NonDiscriminantPatternRegistry(()),
        legitimate_services=LegitimateServiceRegistry(()),
    )
    fp_version = await fp_workbench.revise(
        None,
        new_motifs=(
            RuleMotif(
                kind=RuleMotifKind.STRING,
                value=fp_marker,
                provenance_kind=RuleMotifProvenanceKind.BRIDGE,
                provenance_id="fp-feature",
                observation_refs=(uuid4(),),
            ),
        ),
        new_condition=RuleConditionStrategy.ANY,
        investigation_id=uuid4(),
        corpus=(
            _case(fp_positive, RuleTestCorpusRole.CONFIRMED_POSITIVE),
            _case(fp_goodware, RuleTestCorpusRole.GOODWARE),
        ),
        selection_bias="Synthetic false positive regression case.",
        coverage_statement="One positive and one goodware sample were measured.",
    )
    assert fp_version.status is DetectionCandidateStatus.REJECTED


class _OneObservationRepository:
    def __init__(self, observation: Any) -> None:
        self.observation = observation

    async def get(self, observation_id: UUID) -> Any | None:
        return self.observation if observation_id == self.observation.id else None


@pytest.mark.asyncio
async def test_suricata_bridge_candidate_import_persists_source_and_untested_status() -> None:
    invocation_id = uuid4()
    local_invocation_id = uuid4()
    source_observation_id = uuid4()
    source = (
        'alert tls any any -> any any (msg:"Synthetic SNI"; tls.sni; '
        'content:"updates.example.test"; sid:9900001; rev:1;)\n'
    )
    source_sha256 = hashlib.sha256(source.encode()).hexdigest()
    payload = {
        "schema": "operator-advisor-call.v1",
        "consultation_type": "suricata_draft",
        "advisor_status": "partial",
        "dossier": "d" * (MAX_ARTIFACT_BYTES + 1),
        "bridge_invocation_id": str(invocation_id),
        "output_sha256": source_sha256,
        "output": {
            "schema": "advisor-response.v3",
            "usable": True,
            "raw_output": source,
            "raw_output_sha256": source_sha256,
            "rule_source": source,
            "bridge_provenance": {
                "bridge_invocation_id": str(invocation_id),
                "output_sha256": source_sha256,
                "input_refs": [],
            },
        },
    }
    blob_id = uuid4()
    observation = SimpleNamespace(
        id=source_observation_id,
        investigation_id=_INVESTIGATION_ID,
        source="advisor.consult",
        object_type="advisor_call",
        object_id="suricata_draft",
        blob_id=blob_id,
        sha256=hashlib.sha256(ProductionArtifactStore.canonical_json_bytes(payload)).hexdigest(),
        invocation_ref=local_invocation_id,
    )

    class ArtifactReader:
        async def read_json(
            self, requested_blob_id: UUID, *, max_bytes: int | None = MAX_ARTIFACT_BYTES
        ) -> Mapping[str, Any]:
            assert requested_blob_id == blob_id
            payload_bytes = len(ProductionArtifactStore.canonical_json_bytes(dict(payload)))
            if max_bytes is not None and payload_bytes > max_bytes:
                raise ValueError("Blob exceeds the read limit")
            return payload

    recorder = _FakeRecorder()
    registry = InMemoryToolRegistry()
    register_signature_bridge_tools(
        registry,
        service=None,
        sample_associations=None,
        recorder=recorder,  # type: ignore[arg-type]
        uow_factory=None,
        invariant_registry=None,
        rule_tools=None,
        observations=_OneObservationRepository(observation),  # type: ignore[arg-type]
        artifact_store=ArtifactReader(),  # type: ignore[arg-type]
    )
    registration = registry.get("rule.import_suricata_bridge_candidate", "1")
    assert registration is not None
    adapter = registration[1]

    result = await adapter.execute(
        {"bridge_observation_id": str(source_observation_id)}, _bridge_context()
    )
    replay = await adapter.execute(
        {"bridge_observation_id": str(source_observation_id)}, _bridge_context()
    )

    assert result.status is ToolInvocationStatus.SUCCEEDED
    assert replay.output["candidate_observation_id"] == result.output["candidate_observation_id"]
    assert result.output["rule_source_sha256"] == source_sha256
    assert result.output["rule_syntax_validation"] == "valid"
    assert result.output["pcap_test_status"] == "not_tested"
    assert len(recorder.observations) == 1
    stored = recorder.payloads[recorder.observations[0].blob_id]
    assert stored["bridge_observation_id"] == str(source_observation_id)
    assert stored["bridge_invocation_id"] == str(invocation_id)
    assert stored["local_tool_invocation_id"] == str(local_invocation_id)
    assert stored["output"]["rule_source"] == source
    assert stored["output"]["rule_source_sha256"] == source_sha256
    assert stored["output"]["pcap_test_status"] == "not_tested"


@pytest.mark.asyncio
async def test_suricata_bridge_candidate_syntax_failure_is_still_persisted() -> None:
    local_invocation_id = uuid4()
    source_observation_id = uuid4()
    rules = tuple(
        f'alert http any any -> any any (msg:"Candidate {index}"; '
        f'content:"example-{index}.invalid"; sid:{4_200_100 + index}; rev:1;)'
        for index in range(1, 9)
    )
    raw_output = "Eight untested candidates follow:\n\n" + "\n\n".join(rules)
    payload = {
        "schema": "operator-advisor-call.v1",
        "consultation_type": "suricata_draft",
        "advisor_status": "partial",
        "output": {"usable": True, "raw_output": raw_output},
    }
    blob_id = uuid4()
    observation = SimpleNamespace(
        id=source_observation_id,
        investigation_id=_INVESTIGATION_ID,
        source="advisor.consult",
        object_type="advisor_call",
        object_id="suricata_draft",
        blob_id=blob_id,
        sha256=hashlib.sha256(ProductionArtifactStore.canonical_json_bytes(payload)).hexdigest(),
        invocation_ref=local_invocation_id,
    )

    class ArtifactReader:
        async def read_json(
            self, requested_blob_id: UUID, *, max_bytes: int | None = MAX_ARTIFACT_BYTES
        ) -> Mapping[str, Any]:
            assert requested_blob_id == blob_id
            return payload

    recorder = _FakeRecorder()
    registry = InMemoryToolRegistry()
    register_signature_bridge_tools(
        registry,
        service=None,
        sample_associations=None,
        recorder=recorder,  # type: ignore[arg-type]
        uow_factory=None,
        invariant_registry=None,
        rule_tools=None,
        observations=_OneObservationRepository(observation),  # type: ignore[arg-type]
        artifact_store=ArtifactReader(),  # type: ignore[arg-type]
    )
    registration = registry.get("rule.import_suricata_bridge_candidate", "1")
    assert registration is not None
    result = await registration[1].execute(
        {"bridge_observation_id": str(source_observation_id)}, _bridge_context()
    )

    assert result.status is ToolInvocationStatus.PARTIAL
    assert result.output["bridge_invocation_id"] is None
    assert result.output["rule_syntax_validation"] == "failed"
    assert result.output["rule_syntax_validation_error"] == (
        "suricata_rule_sid_outside_reserved_range: expected SID in 9900000-9999999"
    )
    assert "9900000-9999999" in result.message
    assert result.output["candidate_observation_id"]
    stored = recorder.payloads[recorder.observations[0].blob_id]
    assert stored["output"]["rule_source"] == "\n\n".join(rules)
    assert (
        stored["output"]["rule_source_sha256"]
        == hashlib.sha256(("\n\n".join(rules)).encode()).hexdigest()
    )
    assert stored["output"]["pcap_test_status"] == "not_tested"
    assert stored["bridge_invocation_id"] is None
    assert stored["local_tool_invocation_id"] == str(local_invocation_id)
