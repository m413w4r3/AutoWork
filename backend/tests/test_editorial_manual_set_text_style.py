from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from cti_app.application.editorial_proposals import (
    EditorialProposalApplicationError,
)
from cti_app.application.editorial_synthesis.targets import resolve_target
from cti_app.application.editorial_workspace.registry import resolve_workspace_target
from cti_app.domain.editorial_proposal import (
    EditorialProposalOrigin,
    EditorialTextStylePatchError,
    ManualPatch,
    ManualSetTextStylePatch,
)
from cti_app.domain.production_editorial_revision import (
    TargetedEditorialRevisionOperation,
)
from cti_app.domain.semantic_annotation import SemanticRole
from tests.test_editorial_proposal_preparation import (
    _install_real_workspace_resolver,
    _setup,
)


def _style_preparation(role: SemanticRole | None = SemanticRole.ACTOR):
    setup = _setup()
    _initial_preparation, entries, content = _install_real_workspace_resolver(setup)
    entry = next(item for item in entries if item.kind.value == "paragraph")
    resolved = resolve_workspace_target(
        entry=entry,
        canonical_content=content,
        operation=TargetedEditorialRevisionOperation.SET_TEXT_STYLE.value,
    )
    paragraph_target = resolve_target(
        content,
        resolved.target,
        TargetedEditorialRevisionOperation.REWRITE_PARAGRAPH,
    )
    typed_patch = ManualSetTextStylePatch(
        term="paragraphe",
        occurrence_index=0,
        role=role,
    )
    base_sha256 = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    preparation = replace(
        setup.preparation(),
        operation=typed_patch.operation,
        target=resolved.target,
        target_id=resolved.target_id,
        before_hash=resolved.before_hash,
        base_content=content,
        base_canonical_sha256=base_sha256,
        origin=EditorialProposalOrigin.MANUAL_PATCH,
        manual_patch=ManualPatch(typed_patch=typed_patch),
    )
    patch = SimpleNamespace(
        target=paragraph_target.path,
        after=json.dumps(typed_patch.to_json(), sort_keys=True, separators=(",", ":")),
    )
    return setup, preparation, patch


def test_manual_set_text_style_validator_binds_exact_canonical_occurrence() -> None:
    setup, preparation, patch = _style_preparation()

    payload, state, event_kind, diagnostics = setup.service._validate_manual_set_text_style_result(
        preparation, patch
    )

    assert state.value == "proposed"
    assert event_kind.value == "prepared"
    assert diagnostics == {}
    assert payload is not None
    assert payload["operation"] == "set_text_style"
    assert payload["text_style_patch"] == {
        "term": "paragraphe",
        "occurrence_index": 0,
        "role": "actor",
    }
    assert payload["before_hash"] == preparation.before_hash


@pytest.mark.parametrize(
    ("term", "occurrence_index", "expected_code"),
    (
        ("absent", 0, "editorial_text_style_term_missing"),
        ("paragraphe", 1, "editorial_text_style_occurrence_invalid"),
    ),
)
def test_manual_set_text_style_validator_refuses_nonexistent_occurrences(
    term: str,
    occurrence_index: int,
    expected_code: str,
) -> None:
    setup, preparation, _patch = _style_preparation()
    typed_patch = ManualSetTextStylePatch(term=term, occurrence_index=occurrence_index)
    preparation = replace(
        preparation,
        manual_patch=ManualPatch(typed_patch=typed_patch),
    )
    patch = SimpleNamespace(
        target=_patch.target,
        after=json.dumps(typed_patch.to_json(), sort_keys=True, separators=(",", ":")),
    )

    with pytest.raises(EditorialProposalApplicationError) as error:
        setup.service._validate_manual_set_text_style_result(preparation, patch)

    assert error.value.code == expected_code


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    (
        ({"term": ""}, "editorial_text_style_term_missing"),
        ({"term": "\x00hidden"}, "editorial_text_style_term_missing"),
        ({"term": "x" * 201}, "editorial_text_style_term_missing"),
        (
            {"term": "exact", "occurrence_index": -1},
            "editorial_text_style_occurrence_invalid",
        ),
        (
            {"term": "exact", "role": SemanticRole.IOC},
            "editorial_text_style_role_forbidden",
        ),
    ),
)
def test_manual_set_text_style_patch_has_closed_term_index_and_role_validation(
    kwargs: dict[str, object],
    expected_code: str,
) -> None:
    with pytest.raises(EditorialTextStylePatchError) as error:
        ManualSetTextStylePatch(**kwargs)

    assert error.value.code == expected_code


def test_manual_set_text_style_none_role_is_a_typed_removal_value() -> None:
    patch = ManualSetTextStylePatch(term="paragraphe", role=None)

    assert patch.operation is TargetedEditorialRevisionOperation.SET_TEXT_STYLE
    assert patch.to_json() == {
        "term": "paragraphe",
        "occurrence_index": 0,
        "role": None,
    }
