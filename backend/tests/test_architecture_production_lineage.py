"""Architectural gates of AW-009: Production depends on Subject lineage only."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from cti_app.infrastructure.database.models import (  # noqa: F401
    collection,
    core,
    production,
)
from cti_app.infrastructure.database.models.base import Base

_BACKEND = Path(__file__).resolve().parents[1]
_REPOSITORY = _BACKEND.parent
_RUNTIME_ROOTS = (_BACKEND / "src", _REPOSITORY / "frontend" / "src")
_SUFFIXES = {".py", ".ts", ".tsx"}

_FORBIDDEN = (
    "LegacyEditorialProjectionService",
    "EditorialGroup",
    "editorial_groups",
    "candidate_references",
    "CandidateReference",
    "brief_auto",
    "major_assisted",
    "SubjectProductionStatus",
    "SubjectProductionStage",
    "subject_production_runs",
)


def _runtime_files() -> list[Path]:
    return [
        path
        for root in _RUNTIME_ROOTS
        if root.is_dir()
        for path in root.rglob("*")
        if path.suffix in _SUFFIXES and "node_modules" not in path.parts
    ]


@pytest.mark.parametrize("token", _FORBIDDEN)
def test_runtime_code_has_no_editorial_group_legacy(token: str) -> None:
    pattern = re.compile(re.escape(token))
    offenders = [
        f"{path.relative_to(_REPOSITORY)}:{number}"
        for path in _runtime_files()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if pattern.search(line)
    ]

    assert offenders == []


def test_schema_has_no_editorial_group_columns() -> None:
    tables = Base.metadata.tables

    assert "editorial_groups" not in tables
    assert not {"editorial_group_id", "editorial_group_version"} & set(
        tables["production_input_snapshots"].columns.keys()
    )
    for table in ("source_collections", "claims", "indicators"):
        assert "group_id" not in tables[table].columns.keys()


def test_production_frontend_never_reads_the_selection_api() -> None:
    frontend = _REPOSITORY / "frontend" / "src"
    if not frontend.is_dir():
        pytest.skip("frontend sources are not part of this checkout")
    production_surfaces = [
        frontend / "api" / "production.ts",
        frontend / "features" / "edition-workflow" / "ProductionConsole.tsx",
        frontend / "features" / "edition-workflow" / "ProductionBatchSelector.tsx",
        frontend / "features" / "edition-workflow" / "productionBatchSelection.ts",
    ]

    for path in production_surfaces:
        source = path.read_text(encoding="utf-8")
        assert "api/selection" not in source, path
        assert "/selection" not in source, path


def test_schema_uses_a_frozen_baseline_and_additive_c2_revision() -> None:
    revisions = sorted(
        path.name
        for path in (_BACKEND / "migrations" / "versions").glob("*.py")
        if path.name != "__init__.py"
    )

    assert revisions == [
        "0001_baseline.py",
        "0002_c2_experiments.py",
        "0003_osint_open_policy.py",
        "0004_external_effect_claims.py",
        "0005_sample_acquisition_dispatch.py",
        "0006_tool_seconds_accounting.py",
        "0007_tool_invocation_vt_retry_trust.py",
        "0008_production_routing.py",
        "0008b_alembic_version_length.py",
        "0009_acquisition_strategy_attempts.py",
        "0010_acquisition_provenance.py",
        "0011_editorial_workspace.py",
        "0012_editorial_threads.py",
        "0013_bridge_generation_slots.py",
        "0014_editorial_proposals.py",
        "0015_editorial_proposal_impacts.py",
        "0016_editorial_drafts.py",
        "0017_editorial_proposal_bar_chart_operation.py",
        "0018_editorial_enrichment_element_operations.py",
        "0019_workspace_bindings.py",
        "0020_investigation_plans.py",
        "0021_investigation_tasks.py",
        "0022_investigation_handoffs.py",
        "0023_agent_sessions.py",
        "0024_work_contributions.py",
        "0025_opinion_note_proposals.py",
        "0026_workspace_note_annotations.py",
        "0027_instruction_delivery.py",
        "0028_task_context_consultations.py",
        "0029_note_anchor_identity.py",
        "0030_editorial_text_style_operation.py",
        "0031_agent_session_termination_summary.py",
        "0032_context_budget_commit_constraint.py",
        "0033_workspace_operator_screenshots.py",
        "0034_investigation_finding_author.py",
    ]


def test_production_reference_modules_do_not_import_malware_reference_corpus() -> None:
    forbidden = {
        "cti_app.domain.reference_corpus",
        "cti_app.application.reference_corpus",
    }
    modules = (
        _BACKEND / "src" / "cti_app" / "domain" / "production_references.py",
        _BACKEND / "src" / "cti_app" / "application" / "production_references.py",
    )

    for path in modules:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                base = node.module or ""
                imports.update(f"{base}.{alias.name}" for alias in node.names)
            elif isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
        assert imports.isdisjoint(forbidden), path


@pytest.mark.parametrize("token", ("references_conversation_id", "repair_source_index"))
def test_runtime_code_has_no_aw010_references_legacy(token: str) -> None:
    """AW-010: REFERENCES is stateless and its corpus replaces the repair index."""
    offenders = [
        f"{path.relative_to(_REPOSITORY)}:{number}"
        for path in _runtime_files()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if token in line
    ]

    assert offenders == []


def test_schema_stores_the_reference_corpus_only_as_an_artifact() -> None:
    tables = Base.metadata.tables

    assert "references_conversation_id" not in tables["production_runs"].columns.keys()
    assert "synthesis_conversation_id" not in tables["production_runs"].columns.keys()
    assert not {
        "production_reference_corpora",
        "production_reference_sources",
        "reference_events",
    } & set(tables)


def test_backend_runtime_has_no_synthesis_conversation_identity() -> None:
    """AW-012: the durable ModelRun owns Synthesis submission recovery."""
    backend_root = _BACKEND / "src"
    offenders = [
        f"{path.relative_to(_REPOSITORY)}:{number}"
        for path in _runtime_files()
        if backend_root in path.parents
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if "synthesis_conversation_id" in line
    ]

    assert offenders == []
