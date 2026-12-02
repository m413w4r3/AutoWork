from __future__ import annotations

from uuid import UUID, uuid4

import httpx
import pytest
from httpx import ASGITransport

from cti_app.application.blobs import BlobCatalogService
from cti_app.application.bridge_investigator import ScriptedTurnTransport
from cti_app.application.identity import Identity, IdentityScope
from cti_app.application.production_artifact_store import ProductionArtifactStore
from cti_app.infrastructure.blob_storage.filesystem import FilesystemBlobStore
from tests.workflow_emulator.investigation_support import (
    build_investigation_app,
    composition_factory,
    investigation_settings,
    seed_verified_article,
)

pytestmark = pytest.mark.integration


class _VerifiedHumanIdentityProvider:
    mode = "authenticated"
    verified = True

    async def current(self) -> Identity:
        return Identity(
            "human:integration-analyst",
            frozenset({IdentityScope.HUMAN_OPERATOR}),
        )


@pytest.mark.asyncio
async def test_human_finding_route_persists_verified_author_postgres(
    uow_factory, tmp_path
) -> None:
    artifact_store = ProductionArtifactStore(
        BlobCatalogService(
            FilesystemBlobStore(tmp_path / "human-finding-blobs"), uow_factory
        )
    )
    seeded = await seed_verified_article(
        uow_factory,
        artifact_store,
        suffix=uuid4().hex,
    )
    transport = ScriptedTurnTransport([])
    factory = composition_factory(
        uow_factory=uow_factory,
        artifact_store=artifact_store,
        settings=investigation_settings(providers=False),
        transport=transport,
    )
    app, _registry, _dispatcher = build_investigation_app(
        uow_factory=uow_factory,
        artifact_store=artifact_store,
        composition_factory=factory,
    )
    app.state.identity_provider = _VerifiedHumanIdentityProvider()

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        started = await client.post(
            f"/api/subjects/{seeded.subject.id}/investigations",
            json={
                "production_run_id": str(seeded.run.id),
                "synthesis_artifact_id": str(seeded.synthesis.id),
                "synthesis_sha256": seeded.synthesis.input_hash,
                "execution_mode": "operator_led",
            },
        )
        assert started.status_code == 200, started.text

        async with uow_factory() as uow:
            state = await uow.investigation_states.get(seeded.investigation.id)
        assert state is not None
        assert seeded.seed_observation is not None

        payload = {
            "action": "propose",
            "kind": "capability",
            "expected_version": state.version,
            "expected_sha256": state.sha256,
            "assessment": "inconclusive",
            "statement": "A synthetic human-authored finding cites the seed observation.",
            "subject_ref": None,
            "observation_refs": [str(seeded.seed_observation.id)],
            "claim_refs": [],
            "novelty": None,
            "scope": "synthetic PostgreSQL integration evidence",
            "limitations": ["Synthetic integration evidence only."],
        }
        headers = {"Idempotency-Key": f"human-finding-{uuid4()}"}
        written = await client.post(
            f"/api/investigations/{seeded.investigation.id}/findings",
            json=payload,
            headers=headers,
        )
        assert written.status_code == 200, written.text
        result = written.json()
        assert result["invocation"]["tool_name"] == "finding.propose"
        finding_id = result["output"]["data"]["result"]["finding_id"]

        replay = await client.post(
            f"/api/investigations/{seeded.investigation.id}/findings",
            json=payload,
            headers=headers,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["idempotent_replay"] is True

    async with uow_factory() as uow:
        finding = await uow.investigation_findings.get(UUID(finding_id))
    assert finding is not None
    assert finding.author_actor_id == "human:integration-analyst"
    assert finding.observation_refs == (seeded.seed_observation.id,)
    assert finding.version == 1
    assert transport.submission_count == 0
