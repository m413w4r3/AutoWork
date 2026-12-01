import asyncio
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from cti_app.application import bridge_investigator as bridge_module
from cti_app.application.bridge_investigator import (
    BridgeInvestigator,
    BridgeSubmissionPacer,
    ModelConversationTurnTransport,
    ScriptedTurnTransport,
    TurnSubmission,
    TurnSubmissionStatus,
    make_investigation_turn_idempotency_key,
    submit_bridge_consultation_once,
)
from cti_app.application.investigation_advisor_tools import (
    _bridge_turns_consumed,
    _submission_proves_no_execution,
)
from cti_app.application.investigation_contracts import (
    ArticleClaimV1,
    ArticleContextV1,
    AvailablePivotV1,
    ContextInvestigationV1,
    IndicatorInventoryV1,
    InvestigationContextV1,
    InvestigationSourceV1,
)
from cti_app.application.model_conversations import ConversationTurnFailedError
from cti_app.application.model_gateway import (
    ModelSubmissionReconciliationRequiredError,
    mark_bridge_submission_started,
)
from cti_app.domain.investigation import AgentNextAction
from cti_app.domain.model_conversations import ConversationTurnStatus


def test_bridge_reconciliation_detail_fingerprints_idempotency_key() -> None:
    key = "idempotency-key-must-not-appear-in-errors"

    detail = bridge_module._bridge_reconciliation_detail(key, None)

    assert key not in detail
    assert f"sha256:{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}" in detail


class _ManualClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.delays: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.delays.append(seconds)
        self.now += seconds


@pytest.mark.asyncio
async def test_advisor_refuses_pacing_wait_beyond_deadline_before_transport(monkeypatch) -> None:
    class _StuckPacer:
        def __init__(self) -> None:
            self.ready = asyncio.Event()

        async def wait_for_next_submission(self, *, deadline_monotonic=None) -> bool:
            await self.ready.wait()
            return True

    pacer = _StuckPacer()
    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: pacer)
    transport = ScriptedTurnTransport(["unused"])
    investigation_id = uuid4()

    task = asyncio.create_task(
        submit_bridge_consultation_once(
            transport,
            investigation_id=investigation_id,
            subject_id=uuid4(),
            turn_index=0,
            context_sha256="a" * 64,
            prompt="Synthetic pacing wait test.",
            external_llm_allowed=True,
            timeout_seconds=0.001,
            settings=SimpleNamespace(
                openai_bridge_min_submission_interval_seconds=0.05,
                openai_bridge_submission_jitter_fraction=0,
            ),
        )
    )
    await asyncio.sleep(0.02)
    assert transport.submission_count == 0
    result = await task

    assert result.status is TurnSubmissionStatus.UNAVAILABLE
    assert result.error_code == "bridge_execution_budget_exhausted"
    assert result.submission_state == "pre_submission"
    assert result.failure_reason == "pacing_exceeds_execution_deadline"
    assert transport.submission_count == 0


@pytest.mark.asyncio
async def test_main_bridge_fails_closed_when_external_effect_authority_is_missing() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    transport = ScriptedTurnTransport(
        [
            {
                "reasoning_summary": "This response must not be submitted.",
                "goal": "Finish the synthetic investigation.",
                "hypothesis_refs": [],
                "proposed_tool_calls": [],
                "finding_proposals": [],
                "opinion_delta": None,
                "next_action": AgentNextAction.FINISH.value,
            }
        ]
    )
    transport.requires_external_effect_authority = True

    result = await BridgeInvestigator(transport).turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.UNAVAILABLE
    assert result.submission_state == "pre_submission"
    assert result.submissions_made == 0
    assert transport.submission_count == 0


@pytest.mark.asyncio
async def test_bridge_refuses_incomplete_sample_alias_inventory_before_transport() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id).model_copy(
        update={"restricted_sample_inventory_complete": False}
    )
    transport = ScriptedTurnTransport(["unused incomplete-inventory response"])

    result = await BridgeInvestigator(
        transport,
        minimum_submission_interval_seconds=0,
        submission_jitter_fraction=0,
    ).turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.BLOCKED
    assert result.failure_stage == "restricted_sample_inventory_gate"
    assert result.failure_reason == "alias_set_incomplete"
    assert "complete the sample classification and envelope review" in result.detail.casefold()
    assert "retry" in result.detail.casefold()
    assert result.submissions_made == 0
    assert transport.attempt_count == 0
    assert transport.prompts == []


@pytest.mark.asyncio
async def test_bridge_final_prompt_redacts_only_restricted_sample_aliases() -> None:
    investigation_id = uuid4()
    allowed_sample_hash = "a" * 64
    restricted_sample_hash = "b" * 64
    restricted_sample_md5 = "c" * 32
    context = _context(investigation_id).model_copy(
        update={
            "investigation": _context(investigation_id).investigation.model_copy(
                update={
                    "agenda": (
                        f"Review allowed sample {allowed_sample_hash}.",
                        f"Review restricted sample {restricted_sample_hash} ({restricted_sample_md5}).",
                    )
                }
            ),
            "restricted_sample_identifiers": (
                restricted_sample_hash,
                restricted_sample_md5,
            ),
            "restricted_sample_inventory_complete": True,
        }
    )
    transport = ScriptedTurnTransport(
        [
            {
                "reasoning_summary": "The allowed sample remains available.",
                "goal": "Finish the investigation.",
                "hypothesis_refs": [],
                "proposed_tool_calls": [],
                "finding_proposals": [],
                "opinion_delta": None,
                "next_action": AgentNextAction.FINISH.value,
            }
        ]
    )

    result = await BridgeInvestigator(
        transport,
        minimum_submission_interval_seconds=0,
        submission_jitter_fraction=0,
    ).turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    prompt = transport.prompts[0]
    assert allowed_sample_hash in prompt
    assert restricted_sample_hash not in prompt
    assert restricted_sample_md5 not in prompt
    assert "[restricted sample reference redacted]" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("builder_mode", "authority_context", "expected_reason"),
    [
        ("missing", object(), "builder_missing"),
        ("returns_none", object(), "builder_returned_none"),
        ("available", None, "authority_context_missing"),
    ],
)
async def test_advisor_external_effect_refusal_reason_identifies_missing_binding_cause(
    monkeypatch: pytest.MonkeyPatch,
    builder_mode: str,
    authority_context: object | None,
    expected_reason: str,
) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self):
            return True

    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())

    class RequiredAuthorityTransport:
        requires_external_effect_authority = True

        def __init__(self) -> None:
            self.builder_calls = 0
            self.submission_calls = 0

        async def build_external_effect_binding(self, **kwargs):
            self.builder_calls += 1
            if builder_mode == "returns_none" or kwargs.get("authority_context") is None:
                return None
            return object()

        async def submit(self, **_kwargs):
            self.submission_calls += 1
            return TurnSubmission(TurnSubmissionStatus.SUCCEEDED, output_text="synthetic")

    transport = RequiredAuthorityTransport()
    if builder_mode == "missing":
        delattr(RequiredAuthorityTransport, "build_external_effect_binding")

    result = await submit_bridge_consultation_once(
        transport,
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=0,
        context_sha256="d" * 64,
        prompt="Synthetic advisor request.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        external_effect_binding_context={"authority_context": authority_context},
    )

    assert result.status is TurnSubmissionStatus.UNAVAILABLE
    assert result.error_code == "external_effect_authority_required"
    assert result.submission_state == "pre_submission"
    assert result.failure_reason == expected_reason
    assert transport.submission_calls == 0
    if builder_mode == "available" and authority_context is None:
        assert transport.builder_calls == 1


@pytest.mark.asyncio
async def test_advisor_reports_missing_factory_on_model_conversation_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self):
            return True

    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())
    transport = ModelConversationTurnTransport(
        SimpleNamespace(), require_external_effect_authority=True
    )

    result = await submit_bridge_consultation_once(
        transport,
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=0,
        context_sha256="a" * 64,
        prompt="Synthetic advisor request.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        external_effect_binding_context={"authority_context": object()},
    )

    assert result.status is TurnSubmissionStatus.UNAVAILABLE
    assert result.failure_reason == "builder_missing"
    assert result.submission_state == "pre_submission"


def _context(investigation_id, *, claims=()):
    return InvestigationContextV1(
        view="full",
        investigation_id=investigation_id,
        source=InvestigationSourceV1(
            subject_id=uuid4(),
            production_run_id=uuid4(),
            synthesis_artifact_id=uuid4(),
            synthesis_sha256="a" * 64,
        ),
        article=ArticleContextV1(
            short_summary="A bounded source narrative.",
            claims=tuple(claims),
            documented_samples=(),
            known_chain=(),
            open_questions=(),
        ),
        investigation=ContextInvestigationV1(
            agenda=("Question one", "Question two"),
            hypotheses=(),
            new_evidence=(),
            findings=(),
            sample_deltas=(),
            rule_deltas=(),
            previous_actions=(),
            blocked_capabilities=(),
            budget_remaining={},
        ),
        available_tools=(),
    )


@pytest.mark.asyncio
async def test_turn_is_structured_and_replayed_by_deterministic_identity() -> None:
    investigation_id = uuid4()
    response = {
        "reasoning_summary": "The cited chain needs a passive check.",
        "goal": "Check one network relationship.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    transport = ScriptedTurnTransport([response])
    bridge = BridgeInvestigator(transport)
    context = _context(investigation_id)

    first = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )
    replay = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert first.decision is not None
    assert first.decision.next_action is AgentNextAction.FINISH
    assert replay.idempotency_key == first.idempotency_key
    assert transport.submission_count == 1
    assert "@@DECISION@@" in transport.prompts[0]
    assert "AGENT_TURN_DECISION_SCHEMA" not in transport.prompts[0]
    assert "no Markdown, backticks" in transport.prompts[0]
    assert "ARG values are plain scalars" in transport.prompts[0]
    assert "dotted field names" in transport.prompts[0]
    assert "CONTEXTE FACTUEL CANONIQUE — TEXTE" in transport.prompts[0]
    assert "BEGIN_CANONICAL_INVESTIGATION_CONTEXT" not in transport.prompts[0]
    assert len(transport.prompts[0].encode("utf-8")) <= 96_000
    assert "only existing hypothesis IDs listed in the context" in transport.prompts[0]
    assert "do not create hypothesis labels" in transport.prompts[0].lower()


@pytest.mark.asyncio
async def test_turn_redacts_restricted_identifier_before_transport_and_records_safe_audit_note() -> None:
    investigation_id = uuid4()
    restricted_hash = "0123456789abcdef0123456789abcdef"
    response = {
        "reasoning_summary": "The article passage is usable after local redaction.",
        "goal": "Review the article claim.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    transport = ScriptedTurnTransport([response])
    context = _context(
        investigation_id,
        claims=(
            ArticleClaimV1(
                id="C_RESTRICTED",
                statement=f"The article passage mentions {restricted_hash}.",
                source_refs=(),
            ),
        ),
    ).model_copy(update={"restricted_sample_identifiers": (restricted_hash,)})

    result = await BridgeInvestigator(transport).turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.decision is not None
    assert transport.submission_count == 1
    assert restricted_hash not in transport.prompts[0]
    assert "[restricted sample reference redacted]" in transport.prompts[0]
    assert result.prompt_redaction_applied is True
    assert "restricted sample identifier" in result.prompt_redaction_audit_note.casefold()
    assert restricted_hash not in result.prompt_redaction_audit_note


@pytest.mark.asyncio
async def test_long_published_hash_with_restricted_md5_prefix_is_not_redacted() -> None:
    investigation_id = uuid4()
    restricted_md5 = "0123456789abcdef0123456789abcdef"
    published_sha256 = restricted_md5 + "f" * 32
    response = {
        "reasoning_summary": "The published hash is independent context.",
        "goal": "Review the publication.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    transport = ScriptedTurnTransport([response])
    context = _context(
        investigation_id,
        claims=(
            ArticleClaimV1(
                id="C_PUBLISHED",
                statement=f"The published hash is {published_sha256}.",
                source_refs=(),
            ),
        ),
    ).model_copy(update={"restricted_sample_identifiers": (restricted_md5,)})

    result = await BridgeInvestigator(transport).turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.decision is not None
    assert transport.submission_count == 1
    assert published_sha256 in transport.prompts[0]
    assert "[restricted sample reference redacted]" not in transport.prompts[0]


def test_rendered_prompt_has_no_autowork_96000_byte_ceiling() -> None:
    from cti_app.application.bridge_investigator import render_investigation_prompt

    def render_at_size(target: int) -> str:
        investigation_id = uuid4()
        for count in range(1, 40):
            fixed = [
                ArticleClaimV1(id=f"C{index}", statement="x" * 3_999, source_refs=())
                for index in range(count - 1)
            ]

            def render(
                last_size: int,
                *,
                fixed_claims: list[ArticleClaimV1] = fixed,
                claim_index: int = count,
            ) -> str:
                context = _context(
                    investigation_id,
                    claims=(
                        *fixed_claims,
                        ArticleClaimV1(
                            id=f"C{claim_index}", statement="x" * last_size, source_refs=()
                        ),
                    ),
                )
                return render_investigation_prompt(context)

            smallest = render(1)
            largest = render(3_999)
            smallest_bytes = len(smallest.encode("utf-8"))
            largest_bytes = len(largest.encode("utf-8"))
            if smallest_bytes <= target <= largest_bytes:
                low, high = 1, 3_999
                while low <= high:
                    middle = (low + high) // 2
                    rendered = render(middle)
                    size = len(rendered.encode("utf-8"))
                    if size == target:
                        return rendered
                    if size < target:
                        low = middle + 1
                    else:
                        high = middle - 1
        raise AssertionError(f"Could not construct a {target}-byte synthetic prompt")

    for target in (95_999, 96_000, 96_001):
        assert len(render_at_size(target).encode("utf-8")) == target


def test_rendered_prompt_discloses_truncated_ioc_inventory_and_counts() -> None:
    context = _context(uuid4())
    investigation = context.investigation.model_copy(
        update={
            "evidence_index_truncated": True,
            "truncation_counts": {"evidence_index": 3},
        }
    )
    context = context.model_copy(
        update={
            "investigation": investigation,
            "indicator_inventory": IndicatorInventoryV1(truncated=True),
        }
    )

    prompt = bridge_module.render_investigation_prompt(context).casefold()

    assert "indicator inventory" in prompt
    assert "truncated: oui" in prompt
    assert "evidence index truncated: oui" in prompt
    assert "truncation counts" in prompt
    assert "evidence index=3" in prompt


def test_rendered_prompt_selects_pivots_by_open_question_and_allows_recorded_stop() -> None:
    prompt = bridge_module.render_investigation_prompt(_context(uuid4()))

    assert "Select pivots for their ability to distinguish an open question" in prompt
    assert "considering cost, duplication, and coverage already acquired" in prompt
    assert "You may stop a line of inquiry when you record the reason" in prompt
    assert "do not execute the list by default" in prompt
    assert "Do not alter or invent their parameters" in prompt
    assert "Execute relevant listed pivots before finishing" not in prompt


def test_pivot_metadata_participates_in_canonical_context_fingerprint() -> None:
    pivot = AvailablePivotV1(
        tool_name="vt.file_report",
        schema_version="1",
        indicator_type="sha256",
        indicator_value="a" * 64,
        arguments={"file_hash": "a" * 64},
    )
    context = _context(uuid4())
    without_metadata = context.model_copy(update={"available_pivots": (pivot,)})
    with_metadata = context.model_copy(
        update={
            "available_pivots": (
                pivot.model_copy(
                    update={
                        "source_observation_ids": (uuid4(),),
                        "covered_by_tools": ("vt.behaviour",),
                    }
                ),
            )
        }
    )

    assert (
        hashlib.sha256(without_metadata.canonical_bytes()).hexdigest()
        != hashlib.sha256(with_metadata.canonical_bytes()).hexdigest()
    )


@pytest.mark.asyncio
async def test_bridge_pacer_applies_minimum_interval_and_bounded_jitter() -> None:
    clock = _ManualClock()
    random_values = iter((1.0, 0.0))
    pacer = BridgeSubmissionPacer(
        minimum_interval_seconds=20,
        jitter_fraction=0.3,
        clock=clock,
        sleeper=clock.sleep,
        rng=lambda: next(random_values),
    )

    await pacer.wait_for_next_submission()
    await pacer.wait_for_next_submission()
    await pacer.wait_for_next_submission()

    assert clock.delays == [26, 20]


@pytest.mark.asyncio
async def test_bridge_pacer_shares_provider_retry_after_with_later_calls() -> None:
    clock = _ManualClock()
    pacer = BridgeSubmissionPacer(
        minimum_interval_seconds=0,
        jitter_fraction=0,
        clock=clock,
        sleeper=clock.sleep,
    )

    await pacer.wait_for_next_submission()
    await pacer.defer_submissions(19)
    await pacer.wait_for_next_submission()

    assert clock.delays == [19]


@pytest.mark.asyncio
async def test_bridge_pacer_releases_lock_while_waiters_sleep_and_serializes_starts() -> None:
    now = 0.0
    sleeper_entered = asyncio.Event()
    release_sleepers = asyncio.Event()
    sleep_calls = 0
    starts: list[float] = []

    async def sleeper(seconds: float) -> None:
        nonlocal now, sleep_calls
        sleep_calls += 1
        sleeper_entered.set()
        await release_sleepers.wait()
        now += seconds

    pacer = BridgeSubmissionPacer(
        minimum_interval_seconds=10,
        jitter_fraction=0,
        clock=lambda: now,
        sleeper=sleeper,
        rng=lambda: 0,
    )
    assert await pacer.wait_for_next_submission()

    async def wait_and_record() -> bool:
        allowed = await pacer.wait_for_next_submission()
        if allowed:
            starts.append(now)
        return allowed

    first = asyncio.create_task(wait_and_record())
    await asyncio.wait_for(sleeper_entered.wait(), timeout=0.1)
    second = asyncio.create_task(wait_and_record())
    await asyncio.sleep(0)
    defer_completed = False
    try:
        defer_completed = await asyncio.wait_for(pacer.defer_submissions(20), timeout=0.05)
    except TimeoutError:
        pass
    finally:
        release_sleepers.set()

    assert await asyncio.gather(first, second) == [True, True]
    assert defer_completed is True
    assert sleep_calls >= 2
    assert len(starts) == 2
    assert starts[0] >= 20
    assert starts[0] != starts[1]


@pytest.mark.asyncio
async def test_bridge_pacer_deadline_bounds_lock_contention() -> None:
    import time

    pacer = BridgeSubmissionPacer(minimum_interval_seconds=0, jitter_fraction=0)
    deadline = time.monotonic() + 0.02
    async with pacer._lock:
        assert await pacer.wait_for_next_submission(deadline_monotonic=deadline) is False
        assert await pacer.defer_submissions(1, deadline_monotonic=deadline) is False


@pytest.mark.asyncio
async def test_pre_submission_retries_use_bounded_exponential_backoff() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    failure = TurnSubmission(
        TurnSubmissionStatus.UNAVAILABLE,
        detail="composer not ready before submission",
        error_code="bridge_server_error",
        submission_state="pre_submission",
        retryable=True,
    )
    success = {
        "reasoning_summary": "The distinct attempt reached the simulated Bridge.",
        "goal": "Finish the synthetic investigation.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    transport = ScriptedTurnTransport([failure, failure, failure, success])
    clock = _ManualClock()
    bridge = BridgeInvestigator(
        transport,
        minimum_submission_interval_seconds=0,
        submission_jitter_fraction=0,
        pre_submission_retry_base_seconds=2,
        pre_submission_retry_max_seconds=3,
        clock=clock,
        sleeper=clock.sleep,
        rng=lambda: 0.5,
    )

    exhausted = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=6,
        context=context,
        external_llm_allowed=True,
    )
    resumed = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=6,
        context=context,
        external_llm_allowed=True,
        attempt=3,
    )

    assert exhausted.status is TurnSubmissionStatus.PRE_SUBMISSION_RETRY_EXHAUSTED
    assert resumed.status is TurnSubmissionStatus.SUCCEEDED
    assert transport.submission_count == 4
    assert clock.delays == [2, 3]
    assert any(key.endswith(":attempt=3") for key in transport._by_key)


@pytest.mark.asyncio
async def test_rate_limit_retry_honors_retry_after_and_stops_after_one_retry() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    rejected = TurnSubmission(
        TurnSubmissionStatus.UNAVAILABLE,
        error_code="bridge_rate_limited",
        submission_state="pre_submission",
        retryable=True,
        retry_after_seconds=7,
    )
    success = {
        "reasoning_summary": "The synthetic request was accepted after backoff.",
        "goal": "Finish the synthetic investigation.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    transport = ScriptedTurnTransport([rejected] * 5 + [success])
    clock = _ManualClock()
    bridge = BridgeInvestigator(
        transport,
        minimum_submission_interval_seconds=0,
        submission_jitter_fraction=0,
        pre_submission_retry_base_seconds=1,
        pre_submission_retry_max_seconds=2,
        clock=clock,
        sleeper=clock.sleep,
        rng=lambda: 0.5,
    )

    result = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=1,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.PRE_SUBMISSION_RETRY_EXHAUSTED
    assert transport.submission_count == 2
    assert clock.delays == [7]


@pytest.mark.asyncio
async def test_complete_rate_limit_retry_uses_new_occurrence_and_counts_submissions() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    rejected = TurnSubmission(
        TurnSubmissionStatus.UNAVAILABLE,
        error_code="bridge_rate_limited",
        submission_state="post_submission",
        retryable=True,
        retry_after_seconds=4,
        completed_response=True,
    )
    success = {
        "reasoning_summary": "The synthetic retry completed after the server delay.",
        "goal": "Finish the synthetic investigation.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    transport = ScriptedTurnTransport([rejected, success])
    clock = _ManualClock()
    bridge = BridgeInvestigator(
        transport,
        minimum_submission_interval_seconds=0,
        submission_jitter_fraction=0,
        clock=clock,
        sleeper=clock.sleep,
        rng=lambda: 0.5,
    )

    result = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=2,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.submissions_made == 2
    assert transport.submission_count == 2
    assert len(transport._by_key) == 2
    assert result.idempotency_key in transport._by_key
    assert any(not key.endswith(":attempt=1") for key in transport._by_key)
    assert any(key.endswith(":attempt=1") for key in transport._by_key)
    assert clock.delays == [4]


@pytest.mark.asyncio
async def test_retryable_non_rate_limit_completed_response_does_not_resend() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    failure = TurnSubmission(
        TurnSubmissionStatus.UNAVAILABLE,
        error_code="bridge_server_error",
        submission_state="post_submission",
        retryable=True,
        completed_response=True,
    )
    response = {
        "reasoning_summary": "The synthetic investigation is complete.",
        "goal": "Finish the investigation.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    transport = ScriptedTurnTransport([failure, response])

    result = await BridgeInvestigator(
        transport,
        minimum_submission_interval_seconds=0,
        submission_jitter_fraction=0,
    ).turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=9,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.UNAVAILABLE
    assert result.submissions_made == 1
    assert transport.submission_count == 1


@pytest.mark.asyncio
async def test_bridge_rate_limit_retry_and_correction_each_get_a_fresh_binding() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    rejected = TurnSubmission(
        TurnSubmissionStatus.UNAVAILABLE,
        error_code="bridge_rate_limited",
        submission_state="post_submission",
        retryable=True,
        retry_after_seconds=1,
        completed_response=True,
    )
    valid = {
        "reasoning_summary": "The corrected synthetic request is complete.",
        "goal": "Finish the investigation.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }

    class BoundScriptedTransport(ScriptedTurnTransport):
        requires_external_effect_authority = True

        def __init__(self) -> None:
            super().__init__([rejected, "invalid corrective response", valid])
            self.bindings: list[object] = []
            self.submitted_bindings: list[object] = []

        async def build_external_effect_binding(self, **_kwargs):
            binding = object()
            self.bindings.append(binding)
            return binding

        async def submit(self, **kwargs):
            binding = kwargs.pop("bridge_external_effect_binding")
            self.submitted_bindings.append(binding)
            return await super().submit(**kwargs)

        async def submit_with_attempt(self, **kwargs):
            binding = kwargs.pop("bridge_external_effect_binding")
            self.submitted_bindings.append(binding)
            return await super().submit_with_attempt(**kwargs)

    transport = BoundScriptedTransport()
    clock = _ManualClock()
    result = await BridgeInvestigator(
        transport,
        minimum_submission_interval_seconds=0,
        submission_jitter_fraction=0,
        clock=clock,
        sleeper=clock.sleep,
        rng=lambda: 0.5,
    ).turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=3,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.submissions_made == 3
    assert transport.submission_count == 3
    assert len(transport.bindings) == len(transport.submitted_bindings) == 3
    assert len({id(binding) for binding in transport.bindings}) == 3
    assert transport.submitted_bindings == transport.bindings


@pytest.mark.asyncio
async def test_abandoned_attempt_uses_a_distinct_deterministic_submission_key() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    response = {
        "reasoning_summary": "The answer can be processed.",
        "goal": "Finish the investigation.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    transport = ScriptedTurnTransport([TurnSubmission(TurnSubmissionStatus.NEEDS_REVIEW), response])
    bridge = BridgeInvestigator(transport)
    common = {
        "investigation_id": investigation_id,
        "subject_id": context.source.subject_id,
        "turn_index": 0,
        "context": context,
        "external_llm_allowed": True,
    }

    abandoned = await bridge.turn(**common)
    retry = await bridge.turn(**common, attempt=1)

    assert abandoned.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert retry.status is TurnSubmissionStatus.SUCCEEDED
    assert retry.idempotency_key != abandoned.idempotency_key
    assert retry.idempotency_key.endswith(":attempt=1")
    assert transport.submission_count == 2


@pytest.mark.asyncio
async def test_confirmed_pre_submission_failure_retries_with_distinct_attempt_key() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    response = {
        "reasoning_summary": "The requested work can now finish.",
        "goal": "Finish the investigation.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    transport = ScriptedTurnTransport(
        [
            TurnSubmission(
                TurnSubmissionStatus.UNAVAILABLE,
                detail="composer not ready before submission",
                error_code="bridge_server_error",
                submission_state="pre_submission",
                retryable=True,
            ),
            response,
        ]
    )
    bridge = BridgeInvestigator(transport)

    result = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=4,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.decision is not None
    assert transport.submission_count == 2
    assert len(transport._by_key) == 2
    assert any(key.endswith(":attempt=1") for key in transport._by_key)
    assert result.submissions_made == 1


@pytest.mark.asyncio
async def test_conversation_unavailable_uses_bounded_backoff_and_fresh_bridge_run() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    response = {
        "reasoning_summary": "The request can proceed after a fresh Temporary Chat check.",
        "goal": "Finish the investigation.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    transport = ScriptedTurnTransport(
        [
            TurnSubmission(
                TurnSubmissionStatus.UNAVAILABLE,
                error_code="conversation_unavailable",
                submission_state="not_submitted",
                retryable=True,
            ),
            response,
        ]
    )
    clock = _ManualClock()
    bridge = BridgeInvestigator(
        transport,
        minimum_submission_interval_seconds=0,
        submission_jitter_fraction=0,
        pre_submission_retry_base_seconds=1,
        pre_submission_retry_max_seconds=20,
        clock=clock,
        sleeper=clock.sleep,
        rng=lambda: 0.5,
    )

    result = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=5,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.submissions_made == 1
    assert result.attempts_made == 2
    assert len(transport._by_key) == 2
    assert result.idempotency_key.endswith(":attempt=1")
    assert transport.prompts[0] == transport.prompts[1]
    assert clock.delays == [5]


@pytest.mark.asyncio
async def test_ambiguous_bridge_failure_is_never_retried_automatically() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    transport = ScriptedTurnTransport(
        [
            TurnSubmission(
                TurnSubmissionStatus.NEEDS_REVIEW,
                detail="provider may have accepted the request",
                error_code="bridge_timeout",
                submission_state="submission_attempted",
                retryable=True,
            ),
            {"next_action": "finish"},
        ]
    )
    bridge = BridgeInvestigator(transport)

    result = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=4,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert transport.submission_count == 1
    assert len(transport._responses) == 1


@pytest.mark.asyncio
async def test_missing_observation_downgrades_supported_proposal_with_trace() -> None:
    investigation_id = uuid4()
    response = {
        "reasoning_summary": "The source text may be right.",
        "goal": "Record the possible chain.",
        "finding_proposals": [
            {
                "kind": "infection_chain",
                "assessment": "supported",
                "statement": "A loader retrieves the final payload.",
                "observation_refs": [],
                "claim_refs": [],
                "novelty": None,
                "scope": "article claim",
                "limitations": [],
            }
        ],
        "next_action": "continue",
    }
    transport = ScriptedTurnTransport([response])
    bridge = BridgeInvestigator(transport)
    context = _context(investigation_id)

    result = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.decision is not None
    proposal = result.decision.finding_proposals[0]
    assert proposal.assessment.value == "inconclusive"
    assert "downgraded" in result.decision.reasoning_summary


@pytest.mark.asyncio
async def test_external_permission_is_checked_before_transport() -> None:
    investigation_id = uuid4()
    transport = ScriptedTurnTransport([])
    bridge = BridgeInvestigator(transport)
    context = _context(investigation_id)

    result = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=False,
    )

    assert result.status is TurnSubmissionStatus.BLOCKED
    assert transport.attempt_count == 0
    assert (
        len(
            make_investigation_turn_idempotency_key(
                investigation_id=investigation_id,
                turn_index=0,
                context_sha256=hashlib.sha256(context.canonical_bytes()).hexdigest(),
            )
        )
        == 64
    )


@pytest.mark.asyncio
async def test_needs_review_submission_is_cached_without_new_script_submission() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    transport = ScriptedTurnTransport(
        [TurnSubmission(TurnSubmissionStatus.NEEDS_REVIEW, detail="uncertain click"), "never used"]
    )
    bridge = BridgeInvestigator(transport)

    first = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )
    second = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert first.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert second.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert transport.submission_count == 1
    assert len(transport._responses) == 1


@pytest.mark.asyncio
async def test_invalid_compact_output_gets_a_precise_corrective_turn() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    valid = {
        "reasoning_summary": "Continue after the corrected response.",
        "goal": "Finish the investigation.",
        "next_action": "finish",
    }
    # The former malformed-JSON case now checks a malformed compact field instead.
    invalid = (
        "@@DECISION@@\nGOAL: Finish the investigation.\n"
        "SUMMARY: The work is complete.\nNEXT: teleport\n@@END@@"
    )
    transport = ScriptedTurnTransport([invalid, valid])
    bridge = BridgeInvestigator(transport)

    result = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.decision is not None
    assert result.decision.goal == "Finish the investigation."
    assert transport.submission_count == 2
    assert len(transport._by_key) == 2
    assert "schema_rejection" in transport.prompts[1]
    assert "DECISION.NEXT value is unknown" in transport.prompts[1]


@pytest.mark.asyncio
async def test_invalid_opinion_certainty_gets_corrected_before_finish_is_accepted() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    finding_id = uuid4()
    evidence_id = uuid4()
    decision = (
        "@@DECISION@@\nGOAL: Draft an evidence-linked opinion.\n"
        "SUMMARY: State the inference with calibrated certainty.\nNEXT: finish\n@@END@@"
    )
    invalid_opinion = (
        "@@OPINION@@\nTYPE: key_findings\nTEXT: A synthetic qualified finding.\n"
        f"FINDINGS: {finding_id}\nEVIDENCE: {evidence_id}\n"
        "QUALIFICATION: inference\nCERTAINTY: moderate confidence\n@@END@@"
    )
    proposed_tool = (
        "@@TOOL@@\nNAME: article.get_claims\nVERSION: 1\n"
        "PURPOSE: Read one synthetic claim.\nARG claim_ids: C1\n@@END@@"
    )
    corrected_opinion = invalid_opinion.replace("CERTAINTY: moderate confidence", "CERTAINTY: 0.6")
    transport = ScriptedTurnTransport(
        [
            decision + "\n" + proposed_tool + "\n" + invalid_opinion,
            decision + "\n" + corrected_opinion,
        ]
    )

    result = await BridgeInvestigator(transport).turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.decision is not None
    assert result.decision.opinion_delta is not None
    assert result.decision.opinion_delta.blocks[0].certainty == 0.6
    assert result.decision.proposed_tool_calls == ()
    assert transport.submission_count == 2
    assert "OPINION.CERTAINTY must be a number" in transport.prompts[1]


@pytest.mark.asyncio
async def test_invalid_opinion_finding_refs_get_corrected_instead_of_dropped() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    finding_id = uuid4()
    evidence_id = uuid4()
    decision = (
        "@@DECISION@@\nGOAL: Draft a cited synthetic opinion.\n"
        "SUMMARY: Keep every citation valid.\nNEXT: finish\n@@END@@"
    )
    invalid_opinion = (
        "@@OPINION@@\nTYPE: key_findings\nTEXT: A synthetic qualified finding.\n"
        "FINDINGS: not-a-uuid\n"
        f"EVIDENCE: {evidence_id}\n"
        "QUALIFICATION: inference\nCERTAINTY: 0.6\n@@END@@"
    )
    corrected_opinion = invalid_opinion.replace("FINDINGS: not-a-uuid", f"FINDINGS: {finding_id}")
    transport = ScriptedTurnTransport(
        [decision + "\n" + invalid_opinion, decision + "\n" + corrected_opinion]
    )

    result = await BridgeInvestigator(transport).turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.decision is not None
    assert result.decision.opinion_delta is not None
    assert result.decision.opinion_delta.blocks[0].finding_refs == (finding_id,)
    assert transport.submission_count == 2
    assert "OPINION.FINDING_REFS contains an invalid UUID reference" in transport.prompts[1]


@pytest.mark.asyncio
async def test_invalid_output_stops_after_two_corrective_attempts() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    transport = ScriptedTurnTransport(["bad one", "[]", "{}", "valid later"])
    bridge = BridgeInvestigator(transport)

    result = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.INVALID_OUTPUT
    assert result.decision is None
    assert "Corrective attempts exhausted" in result.detail
    assert transport.submission_count == 3
    assert len(transport._by_key) == 3
    assert len(transport._responses) == 1


@pytest.mark.asyncio
async def test_malformed_tool_block_is_corrected_before_any_tool_call_is_returned() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    valid_tool = """@@TOOL@@
NAME: article.get_claims
VERSION: 1
PURPOSE: Read the synthetic claim.
ARG claim_ids: C1
@@END@@"""
    invalid_output = """@@DECISION@@
GOAL: Finish without the malformed tool.
SUMMARY: The tool arguments cannot be parsed safely.
NEXT: finish
@@END@@
@@TOOL@@
NAME: article.get_claims
VERSION: 1
PURPOSE: Read the synthetic claim.
ARG claim_ids: C1
@@END@@
@@TOOL@@
NAME: article.get_claims
PURPOSE: Read claims.
ARG claim_ids: [not valid JSON
@@END@@"""
    corrected_output = (
        "@@DECISION@@\nGOAL: Finish after correcting the tool block.\n"
        "SUMMARY: The complete response has one valid tool call.\nNEXT: finish\n@@END@@\n"
        + valid_tool
    )
    transport = ScriptedTurnTransport([invalid_output, corrected_output])
    bridge = BridgeInvestigator(transport)

    result = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.decision is not None
    assert len(result.decision.proposed_tool_calls) == 1
    assert result.decision.proposed_tool_calls[0].arguments == {"claim_ids": "C1"}
    assert transport.submission_count == 2
    assert "TOOL article.get_claims" in transport.prompts[1]
    assert "line" in transport.prompts[1]


@pytest.mark.parametrize(
    ("invalid_block", "expected_label"),
    [
        (
            "@@FINDING@@\nKIND: capability\nASSESSMENT: qualified\n@@END@@",
            "FINDING",
        ),
        (
            "@@NOTE@@\nANCHOR: lead:0001\nSTATE: observed\nRELATION: confirms\n"
            "TEXT: A synthetic note.\nFINDINGS: not-a-uuid\n@@END@@",
            "NOTE",
        ),
    ],
)
async def test_rejected_finding_or_note_gets_corrected_before_tool_call_is_returned(
    invalid_block, expected_label
) -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    valid_tool = """@@TOOL@@
NAME: article.get_claims
VERSION: 1
PURPOSE: Read the synthetic claim.
ARG claim_ids: C1
@@END@@"""
    first = (
        "@@DECISION@@\nGOAL: Validate all output blocks.\nSUMMARY: Repair the rejected block.\n"
        "NEXT: finish\n@@END@@\n" + valid_tool + "\n" + invalid_block
    )
    corrected = (
        "@@DECISION@@\nGOAL: Return a complete decision.\nSUMMARY: Keep the valid tool call once.\n"
        "NEXT: finish\n@@END@@\n" + valid_tool
    )
    transport = ScriptedTurnTransport([first, corrected])

    result = await BridgeInvestigator(transport).turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.decision is not None
    assert len(result.decision.proposed_tool_calls) == 1
    assert transport.submission_count == 2
    assert expected_label in transport.prompts[1]


class _PersistedConversationService:
    def __init__(self, *, status, output_text=None):
        self.conversation_id = uuid4()
        self.contents = []
        self.status = status
        self.output_text = output_text
        self.add_turn_count = 0
        self.targeted_lookup_count = 0
        self.prompts = []
        self.add_turn_kwargs = []

    async def get_or_create(self, conversation_id, **kwargs):
        return SimpleNamespace(
            id=self.conversation_id,
            subject_id=kwargs["subject_id"],
            purpose=kwargs["purpose"],
        )

    async def turns(self, conversation_id, *, context_subject_id):
        raise AssertionError("Bridge consultation must not load the full conversation history")

    async def turn_content_by_idempotency_key(
        self, conversation_id, idempotency_key, *, context_subject_id
    ):
        self.targeted_lookup_count += 1
        return next(
            (
                content
                for content in self.contents
                if content.turn.idempotency_key == idempotency_key
            ),
            None,
        )

    async def add_turn(self, conversation_id, *, idempotency_key, **kwargs):
        self.add_turn_count += 1
        self.prompts.append(kwargs["message"])
        self.add_turn_kwargs.append(kwargs)
        turn = SimpleNamespace(
            id=uuid4(),
            idempotency_key=idempotency_key,
            status=self.status,
            error_message="uncertain submission" if self.output_text is None else None,
            error_code=None,
        )
        self.contents.append(SimpleNamespace(turn=turn, output_text=self.output_text))
        return turn


@pytest.mark.asyncio
async def test_model_transport_does_not_call_add_turn_for_ambiguous_persisted_retry() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    conversations = _PersistedConversationService(status=ConversationTurnStatus.NEEDS_REVIEW)
    transport = ModelConversationTurnTransport(conversations)
    args = {
        "investigation_id": investigation_id,
        "subject_id": context.source.subject_id,
        "turn_index": 0,
        "context_sha256": hashlib.sha256(context.canonical_bytes()).hexdigest(),
        "prompt": "canonical prompt",
        "external_llm_allowed": True,
    }

    first = await transport.submit(**args)
    second = await transport.submit(**args)

    assert first.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert second.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert conversations.add_turn_count == 1
    assert conversations.targeted_lookup_count >= 3


@pytest.mark.asyncio
async def test_ambiguous_transport_failure_preserves_run_identity_and_blocks_replay() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    bridge_run_id = "resp_ambiguous"
    context_sha256 = hashlib.sha256(context.canonical_bytes()).hexdigest()
    idempotency_key = make_investigation_turn_idempotency_key(
        investigation_id=investigation_id,
        turn_index=0,
        context_sha256=context_sha256,
    )

    class AmbiguousConversationService(_PersistedConversationService):
        def __init__(self) -> None:
            super().__init__(status=ConversationTurnStatus.NEEDS_REVIEW)

        async def add_turn(self, conversation_id, *, idempotency_key, **kwargs):
            self.add_turn_count += 1
            self.prompts.append(kwargs["message"])
            turn = SimpleNamespace(
                id=uuid4(),
                idempotency_key=idempotency_key,
                status=ConversationTurnStatus.NEEDS_REVIEW,
                error_message="Bridge a reçu la soumission; résultat inconnu.",
                error_code="model_submission_reconciliation_required",
            )
            self.contents.append(SimpleNamespace(turn=turn, output_text=None))
            raise ModelSubmissionReconciliationRequiredError(
                "Bridge a reçu la soumission; résultat inconnu.",
                details={
                    "submission_state": "external_state_unknown",
                    "diagnostic_code": "bridge_server_error",
                    "bridge_run_id": bridge_run_id,
                    "bridge_request_id": "model-run:attempt-1",
                },
            )

    conversations = AmbiguousConversationService()
    transport = ModelConversationTurnTransport(conversations)
    args = {
        "investigation_id": investigation_id,
        "subject_id": context.source.subject_id,
        "turn_index": 0,
        "context_sha256": context_sha256,
        "prompt": "canonical prompt",
        "external_llm_allowed": True,
    }

    first = await transport.submit(**args)
    second = await transport.submit(**args)

    assert first.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert first.submission_state == "external_state_unknown"
    assert first.prior_submission_made is True
    assert first.bridge_invocation_id == bridge_run_id
    assert first.idempotency_key == idempotency_key
    assert "reconcile_orphaned_turn" in first.detail
    assert first.failure_reason is not None
    assert "bridge_server_error" in first.failure_reason
    assert "resp_ambiguous" in first.failure_reason
    assert "model-run:attempt-1" not in first.failure_reason
    assert "model-run:attempt-1" not in first.detail
    assert f"sha256:{hashlib.sha256(b'model-run:attempt-1').hexdigest()[:16]}" in (
        first.failure_reason
    )
    assert _bridge_turns_consumed(first) == 1
    assert _submission_proves_no_execution(first) is False
    assert second.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert conversations.add_turn_count == 1


@pytest.mark.asyncio
async def test_model_transport_reuses_successful_persisted_turn_without_add_turn() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    output = '{"schema":"agent-turn-decision.v1"}'
    conversations = _PersistedConversationService(
        status=ConversationTurnStatus.SUCCEEDED,
        output_text=output,
    )
    transport = ModelConversationTurnTransport(conversations)
    args = {
        "investigation_id": investigation_id,
        "subject_id": context.source.subject_id,
        "turn_index": 0,
        "context_sha256": hashlib.sha256(context.canonical_bytes()).hexdigest(),
        "prompt": "canonical prompt",
        "external_llm_allowed": True,
        "timeout_seconds": 321,
    }

    first = await transport.submit(**args)
    second = await transport.submit(**args)

    assert first.status is TurnSubmissionStatus.SUCCEEDED
    assert second.status is TurnSubmissionStatus.SUCCEEDED
    assert second.output_text == output
    assert conversations.add_turn_count == 1
    assert conversations.add_turn_kwargs[0]["timeout_seconds"] == 321
    assert conversations.targeted_lookup_count >= 3


@pytest.mark.asyncio
async def test_model_transport_preserves_output_when_turn_needs_review() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    output = "raw persisted advisor response"
    conversations = _PersistedConversationService(
        status=ConversationTurnStatus.NEEDS_REVIEW,
        output_text=output,
    )
    transport = ModelConversationTurnTransport(conversations)
    args = {
        "investigation_id": investigation_id,
        "subject_id": context.source.subject_id,
        "turn_index": 0,
        "context_sha256": hashlib.sha256(context.canonical_bytes()).hexdigest(),
        "prompt": "canonical prompt",
        "external_llm_allowed": True,
    }

    result = await transport.submit(**args)

    assert result.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert result.output_text == output
    assert result.bridge_invocation_id is not None
    assert result.submission_state == "post_submission"


@pytest.mark.asyncio
async def test_consultation_has_no_short_application_timeout(monkeypatch) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self):
            return None

    class RecoveringTransport:
        async def submit(self, **_kwargs):
            await asyncio.sleep(0.02)
            return TurnSubmission(
                TurnSubmissionStatus.SUCCEEDED,
                output_text="response arrived after the former 240 second cutoff",
            )

        async def recover_persisted_submission(self, **kwargs):
            self.recovery_args = kwargs
            raise AssertionError("a completed transport must not be reconciled as a timeout")

    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())
    transport = RecoveringTransport()
    investigation_id = uuid4()
    subject_id = uuid4()

    result = await bridge_module.submit_bridge_consultation_once(
        transport,
        investigation_id=investigation_id,
        subject_id=subject_id,
        turn_index=3,
        context_sha256="a" * 64,
        prompt="slow synthetic prompt",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.output_text == "response arrived after the former 240 second cutoff"


@pytest.mark.asyncio
async def test_consultation_timeout_after_transport_start_is_ambiguous(monkeypatch) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self, **_kwargs):
            return True

    class SlowTransport:
        async def submit(self, **_kwargs):
            await asyncio.sleep(1)

    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())
    result = await submit_bridge_consultation_once(
        SlowTransport(),
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=1,
        context_sha256="b" * 64,
        prompt="synthetic prompt",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        timeout_seconds=0.001,
    )

    assert result.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert result.submission_state == "external_state_unknown"
    assert result.prior_submission_made is True
    assert result.retryable is False
    assert _bridge_turns_consumed(result) == 1
    assert _submission_proves_no_execution(result) is False


@pytest.mark.asyncio
async def test_deferred_model_transport_marks_timeout_after_emission_ambiguous(monkeypatch) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self, **_kwargs):
            return True

    class SlowConversationService(_PersistedConversationService):
        async def add_turn(self, conversation_id, *, idempotency_key, **kwargs):
            self.add_turn_count += 1
            self.prompts.append(kwargs["message"])
            mark_bridge_submission_started()
            await asyncio.Event().wait()

    conversations = SlowConversationService(status=ConversationTurnStatus.RUNNING)
    started: list[bool] = []
    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())

    result = await submit_bridge_consultation_once(
        ModelConversationTurnTransport(conversations),
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=1,
        context_sha256="d" * 64,
        prompt="synthetic prompt",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        timeout_seconds=0.001,
        on_submission_started=lambda: started.append(True),
    )

    assert result.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert result.submission_state == "external_state_unknown"
    assert result.prior_submission_made is True
    assert started == [True]
    assert conversations.add_turn_count == 1


@pytest.mark.asyncio
async def test_deferred_model_transport_downgrades_false_pre_submission_server_error(
    monkeypatch,
) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self, **_kwargs):
            return True

    class MisclassifiedServerFailureService(_PersistedConversationService):
        async def add_turn(self, conversation_id, *, idempotency_key, **kwargs):
            self.add_turn_count += 1
            self.prompts.append(kwargs["message"])
            mark_bridge_submission_started()
            error = ConversationTurnFailedError(
                "Bridge failed during submission.",
                code="bridge_server_error",
                status=ConversationTurnStatus.FAILED,
                submission_state="pre_submission",
            )
            error.failure_stage = "submission"
            raise error

    conversations = MisclassifiedServerFailureService(status=ConversationTurnStatus.RUNNING)
    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())
    result = await submit_bridge_consultation_once(
        ModelConversationTurnTransport(conversations),
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=1,
        context_sha256="e" * 64,
        prompt="synthetic prompt",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        timeout_seconds=1,
    )

    assert result.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert result.submission_state == "external_state_unknown"
    assert result.prior_submission_made is True
    assert conversations.add_turn_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("submission_state", [None, "pre_submission"])
async def test_persisted_failed_turn_without_submission_proof_stays_ambiguous(
    monkeypatch, submission_state
) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self, **_kwargs):
            return True

    class UnprovenFailedTurnService(_PersistedConversationService):
        async def add_turn(self, conversation_id, *, idempotency_key, **kwargs):
            self.add_turn_count += 1
            self.prompts.append(kwargs["message"])
            raise ConversationTurnFailedError(
                "Persisted Bridge turn has no final result.",
                code="bridge_server_error",
                status=ConversationTurnStatus.FAILED,
                submission_state=submission_state,
            )

    conversations = UnprovenFailedTurnService(status=ConversationTurnStatus.RUNNING)
    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())
    result = await ModelConversationTurnTransport(conversations).submit(
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=1,
        context_sha256="f" * 64,
        prompt="synthetic persisted failure",
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert result.submission_state == "external_state_unknown"
    assert result.prior_submission_made is True
    assert _submission_proves_no_execution(result) is False


@pytest.mark.asyncio
async def test_failed_turn_returned_after_emission_stays_ambiguous(monkeypatch) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self, **_kwargs):
            return True

    class FailedTurnResultService(_PersistedConversationService):
        async def add_turn(self, conversation_id, *, idempotency_key, **kwargs):
            self.add_turn_count += 1
            self.prompts.append(kwargs["message"])
            mark_bridge_submission_started()
            turn = SimpleNamespace(
                id=uuid4(),
                idempotency_key=idempotency_key,
                status=ConversationTurnStatus.FAILED,
                error_message="Bridge may have accepted the turn.",
                error_code="bridge_server_error",
            )
            self.contents.append(SimpleNamespace(turn=turn, output_text=None))
            return turn

    conversations = FailedTurnResultService(status=ConversationTurnStatus.RUNNING)
    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())
    result = await ModelConversationTurnTransport(conversations).submit(
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=2,
        context_sha256="a" * 64,
        prompt="synthetic returned failure",
        external_llm_allowed=True,
    )

    assert result.status is TurnSubmissionStatus.NEEDS_REVIEW
    assert result.submission_state == "external_state_unknown"
    assert result.prior_submission_made is True


@pytest.mark.asyncio
async def test_consultation_timeout_during_pre_submission_check_proves_no_send(monkeypatch) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self, **_kwargs):
            return True

    class NeverCalledTransport:
        async def submit(self, **_kwargs):
            raise AssertionError("transport must not run before the policy check completes")

    async def slow_policy_check() -> bool:
        await asyncio.sleep(1)
        return True

    submission_started: list[bool] = []
    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())
    result = await submit_bridge_consultation_once(
        NeverCalledTransport(),
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=1,
        context_sha256="c" * 64,
        prompt="synthetic prompt",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        timeout_seconds=0.001,
        on_submission_started=lambda: submission_started.append(True),
        pre_submission_policy_check=slow_policy_check,
    )

    assert result.status is TurnSubmissionStatus.UNAVAILABLE
    assert result.submission_state == "pre_submission"
    assert result.prior_submission_made is False
    assert submission_started == []
    assert _bridge_turns_consumed(result) == 0
    assert _submission_proves_no_execution(result) is True


@pytest.mark.asyncio
async def test_advisor_forwards_inherited_open_policy_authority_without_new_approval(
    monkeypatch,
) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self):
            return None

    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())
    invocation_id = uuid4()
    authority_context = SimpleNamespace(
        policy_name="OSINT_OPEN",
        inherited=True,
        invocation_id=invocation_id,
    )
    binding = object()

    class AuthorityAwareTransport:
        requires_external_effect_authority = True

        def __init__(self) -> None:
            self.binding_context = None
            self.submission_kwargs = None

        async def build_external_effect_binding(self, **kwargs):
            self.binding_context = kwargs
            return binding

        async def submit(self, **kwargs):
            self.submission_kwargs = kwargs
            return TurnSubmission(
                TurnSubmissionStatus.SUCCEEDED,
                output_text="synthetic consultation response",
            )

    transport = AuthorityAwareTransport()
    investigation_id = uuid4()
    transmitted_refs = ({"kind": "observation", "id": str(uuid4()), "sha256": "a" * 64},)
    invocation_arguments = {"consultation_type": "review_text", "question": "Synthetic question."}
    reservation_key = "operator:advisor:open-policy-invocation"
    result = await submit_bridge_consultation_once(
        transport,
        investigation_id=investigation_id,
        subject_id=uuid4(),
        turn_index=3,
        context_sha256="b" * 64,
        prompt="Synthetic advisor prompt.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
        external_effect_binding_context={
            "authority_context": authority_context,
            "invocation_arguments": invocation_arguments,
            "transmitted_refs": transmitted_refs,
            "reservation_operation_key": reservation_key,
        },
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert transport.binding_context is not None
    assert transport.binding_context["family"] == "advisor.consultation.v1"
    assert transport.binding_context["authority_context"] is authority_context
    assert transport.binding_context["invocation_arguments"] == invocation_arguments
    assert transport.binding_context["transmitted_refs"] == transmitted_refs
    assert transport.binding_context["reservation_operation_key"] == reservation_key
    assert transport.submission_kwargs is not None
    assert transport.submission_kwargs["bridge_external_effect_binding"] is binding


@pytest.mark.asyncio
async def test_advisor_complete_rate_limit_retry_builds_a_new_bound_attempt(monkeypatch) -> None:
    class NoWaitPacer:
        def __init__(self) -> None:
            self.delays: list[float] = []

        async def wait_for_next_submission(self):
            return True

        async def defer_submissions(self, seconds, *, deadline_monotonic=None):
            del deadline_monotonic
            self.delays.append(seconds)
            return True

    pacer = NoWaitPacer()
    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: pacer)
    bindings = [object(), object()]

    class RateLimitThenSuccessTransport:
        requires_external_effect_authority = True

        def __init__(self) -> None:
            self.binding_attempts: list[int] = []
            self.submit_attempts: list[int] = []

        async def build_external_effect_binding(self, *, attempt, **_kwargs):
            self.binding_attempts.append(attempt)
            return bindings[attempt]

        async def submit(self, **kwargs):
            self.submit_attempts.append(0)
            assert kwargs["bridge_external_effect_binding"] is bindings[0]
            return TurnSubmission(
                TurnSubmissionStatus.UNAVAILABLE,
                error_code="bridge_rate_limited",
                submission_state="post_submission",
                retryable=True,
                retry_after_seconds=2,
                completed_response=True,
                idempotency_key="advisor-attempt-0",
            )

        async def submit_with_attempt(self, *, attempt, **kwargs):
            self.submit_attempts.append(attempt)
            assert attempt == 1
            assert kwargs["bridge_external_effect_binding"] is bindings[1]
            return TurnSubmission(
                TurnSubmissionStatus.SUCCEEDED,
                output_text="synthetic advisor response",
                idempotency_key="advisor-attempt-1",
            )

    transport = RateLimitThenSuccessTransport()
    result = await submit_bridge_consultation_once(
        transport,
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=4,
        context_sha256="c" * 64,
        prompt="Synthetic advisor prompt.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
            openai_bridge_pre_submission_retry_max_seconds=8,
        ),
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.idempotency_key == "advisor-attempt-1"
    assert transport.binding_attempts == [0, 1]
    assert transport.submit_attempts == [0, 1]
    assert pacer.delays == [2]


@pytest.mark.asyncio
async def test_advisor_conversation_unavailable_retries_to_success_as_one_turn(monkeypatch) -> None:
    class NoWaitPacer:
        def __init__(self) -> None:
            self.delays: list[float] = []

        async def wait_for_next_submission(self):
            return True

        async def defer_submissions(self, seconds, *, deadline_monotonic=None):
            del deadline_monotonic
            self.delays.append(seconds)
            return True

    pacer = NoWaitPacer()
    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: pacer)

    class ConversationUnavailableThenSuccess:
        def __init__(self) -> None:
            self.attempts: list[int] = []

        async def submit(self, **_kwargs):
            self.attempts.append(0)
            return TurnSubmission(
                TurnSubmissionStatus.UNAVAILABLE,
                error_code="conversation_unavailable",
                submission_state="pre_submission",
                retryable=True,
                failure_stage="bridge_transport_pre_submission",
                idempotency_key="consultation-attempt-0",
            )

        async def submit_with_attempt(self, *, attempt, **_kwargs):
            self.attempts.append(attempt)
            assert attempt == 1
            return TurnSubmission(
                TurnSubmissionStatus.SUCCEEDED,
                output_text="synthetic consultation response",
                idempotency_key="consultation-attempt-1",
            )

    transport = ConversationUnavailableThenSuccess()
    result = await submit_bridge_consultation_once(
        transport,
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=7,
        context_sha256="e" * 64,
        prompt="Synthetic consultation.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
    )

    assert result.status is TurnSubmissionStatus.SUCCEEDED
    assert result.idempotency_key == "consultation-attempt-1"
    assert transport.attempts == [0, 1]
    assert _bridge_turns_consumed(result) == 1
    assert pacer.delays == [5]


@pytest.mark.asyncio
async def test_advisor_conversation_unavailable_retries_are_bounded_at_three_attempts(
    monkeypatch,
) -> None:
    class NoWaitPacer:
        def __init__(self) -> None:
            self.delays: list[float] = []

        async def wait_for_next_submission(self):
            return True

        async def defer_submissions(self, seconds, *, deadline_monotonic=None):
            del deadline_monotonic
            self.delays.append(seconds)
            return True

    pacer = NoWaitPacer()
    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: pacer)

    class AlwaysUnavailable:
        def __init__(self) -> None:
            self.attempts: list[int] = []

        async def submit(self, **_kwargs):
            self.attempts.append(0)
            return self._failure(0)

        async def submit_with_attempt(self, *, attempt, **_kwargs):
            self.attempts.append(attempt)
            return self._failure(attempt)

        @staticmethod
        def _failure(attempt: int):
            return TurnSubmission(
                TurnSubmissionStatus.UNAVAILABLE,
                error_code="conversation_unavailable",
                submission_state="pre_submission",
                retryable=True,
                failure_stage="bridge_transport_pre_submission",
                idempotency_key=f"consultation-attempt-{attempt}",
            )

    transport = AlwaysUnavailable()
    result = await submit_bridge_consultation_once(
        transport,
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=8,
        context_sha256="f" * 64,
        prompt="Synthetic consultation.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
    )

    assert result.status is TurnSubmissionStatus.PRE_SUBMISSION_RETRY_EXHAUSTED
    assert result.submission_state == "pre_submission"
    assert result.prior_submission_made is False
    assert transport.attempts == [0, 1, 2]
    assert pacer.delays == [5, 10]
    assert _bridge_turns_consumed(result) == 0


@pytest.mark.asyncio
async def test_advisor_without_distinct_attempt_transport_preserves_pre_send_proof(
    monkeypatch,
) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self):
            return True

        async def defer_submissions(self, seconds, *, deadline_monotonic=None):
            del seconds, deadline_monotonic
            return True

    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())

    class NoDistinctAttemptTransport:
        def __init__(self) -> None:
            self.calls = 0

        async def submit(self, **_kwargs):
            self.calls += 1
            return TurnSubmission(
                TurnSubmissionStatus.UNAVAILABLE,
                error_code="conversation_unavailable",
                submission_state="pre_submission",
                retryable=True,
                failure_stage="bridge_transport_pre_submission",
            )

    transport = NoDistinctAttemptTransport()
    result = await submit_bridge_consultation_once(
        transport,
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=10,
        context_sha256="2" * 64,
        prompt="Synthetic consultation.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
    )

    assert result.status is TurnSubmissionStatus.PRE_SUBMISSION_RETRY_EXHAUSTED
    assert result.failure_stage == "bridge_transport_pre_submission"
    assert result.submission_state == "pre_submission"
    assert result.prior_submission_made is False
    assert transport.calls == 1
    assert _bridge_turns_consumed(result) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        TurnSubmission(
            TurnSubmissionStatus.NEEDS_REVIEW,
            error_code="conversation_unavailable",
            submission_state="post_submission",
            retryable=True,
        ),
        TurnSubmission(
            TurnSubmissionStatus.UNAVAILABLE,
            error_code="bridge_extension_disconnected",
            submission_state="pre_submission",
            retryable=True,
        ),
        TurnSubmission(
            TurnSubmissionStatus.UNAVAILABLE,
            error_code="conversation_unavailable",
            submission_state="pre_submission",
            retryable=True,
            prior_submission_made=True,
        ),
    ],
)
async def test_advisor_only_retries_conversation_unavailable_with_pre_submission_proof(
    monkeypatch, failure
) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self):
            return True

        async def defer_submissions(self, seconds, *, deadline_monotonic=None):
            del seconds, deadline_monotonic
            return True

    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())

    class SingleResponseTransport:
        def __init__(self) -> None:
            self.calls = 0

        async def submit(self, **_kwargs):
            self.calls += 1
            return failure

        async def submit_with_attempt(self, **_kwargs):
            raise AssertionError("ineligible Bridge failure must not be retried")

    transport = SingleResponseTransport()
    result = await submit_bridge_consultation_once(
        transport,
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=9,
        context_sha256="1" * 64,
        prompt="Synthetic consultation.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
        ),
    )

    assert result.status is failure.status
    assert transport.calls == 1


@pytest.mark.asyncio
async def test_retry_refusal_cannot_attest_no_execution_after_completed_response(
    monkeypatch,
) -> None:
    class NoWaitPacer:
        async def wait_for_next_submission(self):
            return True

        async def defer_submissions(self, seconds, *, deadline_monotonic=None):
            del seconds, deadline_monotonic
            return True

    monkeypatch.setattr(bridge_module, "_shared_bridge_pacer", lambda **_kwargs: NoWaitPacer())

    class RateLimitThenLocalRefusalTransport:
        requires_external_effect_authority = False

        async def submit(self, **_kwargs):
            return TurnSubmission(
                TurnSubmissionStatus.UNAVAILABLE,
                error_code="bridge_rate_limited",
                submission_state="post_submission",
                retryable=True,
                completed_response=True,
            )

        async def submit_with_attempt(self, *, attempt, **_kwargs):
            assert attempt == 1
            return TurnSubmission(
                TurnSubmissionStatus.UNAVAILABLE,
                error_code="external_effect_authority_required",
                submission_state="pre_submission",
                failure_stage="external_effect_authority",
            )

    result = await submit_bridge_consultation_once(
        RateLimitThenLocalRefusalTransport(),
        investigation_id=uuid4(),
        subject_id=uuid4(),
        turn_index=5,
        context_sha256="d" * 64,
        prompt="Synthetic consultation.",
        external_llm_allowed=True,
        settings=SimpleNamespace(
            openai_bridge_min_submission_interval_seconds=0,
            openai_bridge_submission_jitter_fraction=0,
            openai_bridge_pre_submission_retry_max_seconds=8,
        ),
    )

    assert result.submission_state == "pre_submission"
    assert result.prior_submission_made is True
    assert _submission_proves_no_execution(result) is False


@pytest.mark.asyncio
async def test_adopted_agent_decision_is_consumed_on_resume_without_resubmission() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    valid = {
        "reasoning_summary": "The existing evidence answers the question.",
        "goal": "Finish the investigation.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    output = json.dumps(valid)
    key = make_investigation_turn_idempotency_key(
        investigation_id=investigation_id,
        turn_index=0,
        context_sha256=hashlib.sha256(context.canonical_bytes()).hexdigest(),
    )
    conversations = _PersistedConversationService(
        status=ConversationTurnStatus.SUCCEEDED,
        output_text=output,
    )
    conversations.contents.append(
        SimpleNamespace(
            turn=SimpleNamespace(
                id=uuid4(), idempotency_key=key, status=ConversationTurnStatus.SUCCEEDED
            ),
            output_text=output,
        )
    )
    bridge = BridgeInvestigator(ModelConversationTurnTransport(conversations))

    resumed = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
    )

    assert resumed.status is TurnSubmissionStatus.SUCCEEDED
    assert resumed.decision is not None
    assert resumed.decision.next_action is AgentNextAction.FINISH
    assert conversations.add_turn_count == 0


@pytest.mark.asyncio
async def test_adopted_invalid_output_uses_bounded_schema_correction_on_resume() -> None:
    investigation_id = uuid4()
    context = _context(investigation_id)
    valid = {
        "reasoning_summary": "The corrected decision is valid.",
        "goal": "Finish the investigation.",
        "hypothesis_refs": [],
        "proposed_tool_calls": [],
        "finding_proposals": [],
        "opinion_delta": None,
        "next_action": AgentNextAction.FINISH.value,
    }
    invalid = "not an AgentTurnDecisionV1"
    key = make_investigation_turn_idempotency_key(
        investigation_id=investigation_id,
        turn_index=0,
        context_sha256=hashlib.sha256(context.canonical_bytes()).hexdigest(),
    )
    conversations = _PersistedConversationService(
        status=ConversationTurnStatus.SUCCEEDED,
        output_text=invalid,
    )
    conversations.contents.append(
        SimpleNamespace(
            turn=SimpleNamespace(
                id=uuid4(), idempotency_key=key, status=ConversationTurnStatus.SUCCEEDED
            ),
            output_text=invalid,
        )
    )
    conversations.output_text = json.dumps(valid)
    rejections = []
    bridge = BridgeInvestigator(ModelConversationTurnTransport(conversations))

    resumed = await bridge.turn(
        investigation_id=investigation_id,
        subject_id=context.source.subject_id,
        turn_index=0,
        context=context,
        external_llm_allowed=True,
        on_invalid_output=lambda key, detail: _record_rejection(rejections, key, detail),
    )

    assert resumed.status is TurnSubmissionStatus.SUCCEEDED
    assert resumed.decision is not None
    assert conversations.add_turn_count == 1
    assert len(rejections) == 1
    assert "schema_rejection" in conversations.prompts[0]


async def _record_rejection(rejections, key: str, detail: str) -> None:
    rejections.append((key, detail))
