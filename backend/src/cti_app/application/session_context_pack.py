"""Compact, bounded task context pack for an operator session (M25-F7b).

A live Codex CLI operator received the F6 handoff and correctly reported that
the MCP inventory had no tool to read the workspace files or their revisions,
and that ``vt.intelligence_search`` requires evidence references that the
handoff summary did not provide.  The CLI can read its own working directory
(Codex's shell runs inside the bwrap profile; Claude's ``--restricted`` file
tools stay inside cwd), so the fix is not a new MCP tool: the backend renders a
small, provenance-labelled pack that the session supervisor materializes under
``<cwd>/context/``.

The pack contains only what the task already authorizes:

* ``context/notes/<workspace path>`` -- verbatim (bounded) copies of workspace
  notes linked to the task by a ``link_task`` annotation or by the
  ``notes/agents/<task_id>/`` convention, with a provenance header (path,
  revision, SHA-256, origin/nature/author) and an explicit "working context,
  never canonical evidence" line;
* ``context/evidence/index.md`` -- a compact, non-blob summary of the
  observations cited by the handoff and the task, exposing their ids as usable
  ``evidence_refs``;
* the investigation inventory appended to ``context/evidence/index.md`` -- a
  bounded, deterministic view of the investigation itself: the known sample
  SHA-256 with availability metadata, every collected VirusTotal observation
  id grouped by object, and the MD5 -> SHA-256 mappings the file reports
  establish.  A handoff that cites no resolvable observation (M25-F15 repro)
  still leaves the operator with usable ids and sample hashes;
* ``context/INDEX.md`` -- the manifest and the pack SHA-256.

Nothing here creates evidence, widens disclosure, or contacts a provider.  The
pack is built only after the same G2/TLP/``external_llm_allowed`` gate F6 uses
(``CanonicalHostSessionContextProvider._require_external_model``), reads only
canonical rows plus exact workspace bytes, never copies an observation blob,
and omits any note that looks like it carries an operational credential.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

from cti_app.application.workspace_agent import (
    WorkspaceContentV1,
    WorkspaceFileRevisionV1,
    workspace_revision_id,
)
from cti_app.domain.investigation import (
    EvidenceKind,
    EvidenceObservation,
    is_advisory_observation,
)
from cti_app.domain.investigation_handoff import (
    InvestigationHandoffV1,
    contains_credential_material,
)
from cti_app.domain.investigation_task import InvestigationTaskV1
from cti_app.domain.workspace_note_annotation import (
    NoteAnnotationKind,
    WorkspaceNoteAnnotationV1,
    is_note_path,
)

# Bounds of the delivered pack.  They are also enforced by the host wire
# contract (``agentic_host_sessions.HOST_MAX_CONTEXT_*``) and by the supervisor
# before anything is written into the session working directory.
SESSION_CONTEXT_MAX_NOTES = 16
SESSION_CONTEXT_MAX_NOTE_BYTES = 64 * 1024
# A note larger than this is not read at all: the copy would be truncated far
# below the file and a 16 MiB workspace read per candidate is not warranted.
SESSION_CONTEXT_MAX_NOTE_READ_BYTES = 1024 * 1024
SESSION_CONTEXT_MAX_OBSERVATIONS = 64
SESSION_CONTEXT_MAX_EVIDENCE_INDEX_BYTES = 128 * 1024
SESSION_CONTEXT_MAX_INDEX_BYTES = 64 * 1024
SESSION_CONTEXT_MAX_PACK_BYTES = 1536 * 1024
SESSION_CONTEXT_OBSERVATION_PAYLOAD_MAX_BYTES = 512 * 1024
# Bounds of the investigation inventory appended to ``evidence/index.md``
# (M25-F15).  Observations are listed by object with their canonical UUIDs,
# samples by SHA-256 with availability metadata.  Section byte budgets keep
# every part visible inside the total bound.
SESSION_CONTEXT_MAX_INVENTORY_BYTES = 24 * 1024
SESSION_CONTEXT_MAX_INVENTORY_OBSERVATIONS = 150
SESSION_CONTEXT_MAX_INVENTORY_SAMPLES = 64
SESSION_CONTEXT_MAX_INVENTORY_HASH_ROWS = 100
# Payload reads are only needed to resolve an MD5-keyed file report into its
# SHA-256; cap them independently of how many such reports the ledger holds.
SESSION_CONTEXT_MAX_INVENTORY_HASH_LOOKUPS = 64
SESSION_CONTEXT_INDEX_PATH = "INDEX.md"
SESSION_CONTEXT_EVIDENCE_PATH = "evidence/index.md"
_INVENTORY_OBSERVATION_SECTION_BYTES = 14 * 1024
_INVENTORY_SAMPLE_SECTION_BYTES = 5 * 1024
_INVENTORY_HASH_SECTION_BYTES = 2 * 1024
_SAMPLE_QUARANTINE_BUCKETS = frozenset({"samples-quarantine", "network-captures-quarantine"})
_GENERIC_MIME_TYPES = frozenset({"application/octet-stream", "binary/octet-stream"})
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MD5 = re.compile(r"^[0-9a-f]{32}$")
_SHA1 = re.compile(r"^[0-9a-f]{40}$")
_UUID_TEXT = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_REVISION = re.compile(r"^rev-[0-9a-f]{32}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MAX_SUMMARY_TEXT = 256
_MAX_LIMITATION_TEXT = 512
_MAX_SUMMARY_STAT_KEYS = 16
_MAX_SUMMARY_TAGS = 12
_MAX_TASK_SAMPLE_REFS = 32
_MAX_RESOLUTION_OMISSIONS = 32
_AUTHORITY_NOTE = (
    "This file is working context delivered with an operator session. It is not "
    "canonical evidence, not a finding and not an observation; the canonical "
    "stores named in it remain the only authority."
)
_DATE_FIELDS = (
    "first_submission_date",
    "last_submission_date",
    "last_analysis_date",
    "last_modification_date",
)
_SUMMARY_TEXT_FIELDS = ("meaningful_name", "name", "type_description")
_SUMMARY_INT_FIELDS = ("size",)


class WorkspaceContentReader(Protocol):
    """The one host read the pack needs: exact bytes for a relative path."""

    async def read_content(self, workspace_id: str, *, path: str) -> WorkspaceContentV1: ...


class ObservationPayloadReader(Protocol):
    """Reads one canonical observation blob as JSON, bounded by the caller."""

    async def read_json(self, blob_id: UUID, *, max_bytes: int) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class NoteSelection:
    """The linked notes chosen for the pack and every explicit omission."""

    candidates: tuple[ContextNoteCandidate, ...] = ()
    omitted: tuple[ContextNoteOmission, ...] = ()


@dataclass(frozen=True, slots=True)
class ContextNoteCandidate:
    """One latest workspace revision of a note linked to the task."""

    path: str
    revision_id: str
    sha256: str
    size: int
    observed_at: datetime
    origin: str
    nature: str
    linked_by: str
    author: str | None = None


@dataclass(frozen=True, slots=True)
class ContextNoteOmission:
    """A note that was linked but deliberately not copied, with its reason."""

    path: str
    reason: str
    revision_id: str | None = None


@dataclass(frozen=True, slots=True)
class CitedObservation:
    """One observation id cited by the handoff and/or the task."""

    observation: EvidenceObservation
    cited_by: tuple[str, ...]
    referenced_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class ContextObservationOmission:
    """A cited reference that could not be resolved for the index."""

    reference: str
    reason: str


@dataclass(frozen=True, slots=True)
class ContextSampleInventoryRow:
    """One known sample of the investigation: metadata only, never bytes.

    ``bytes_state`` is ``available`` when the quarantine blob row verifies the
    SHA-256, ``not confirmed`` when the store cannot confirm it, ``not
    acquired`` when no canonical sample row matches the association, and
    ``unconfirmed`` when the deployment exposes no blob metadata reader.
    """

    sha256: str
    origin: str
    bytes_state: str
    association_id: str | None = None
    qualification: str | None = None
    state: str | None = None
    byte_size: int | None = None
    mime_type: str | None = None
    source: str | None = None

    def __post_init__(self) -> None:
        if _SHA256.fullmatch(self.sha256) is None:
            raise ValueError("sample inventory sha256 must be a lowercase SHA-256")
        if not self.origin.strip():
            raise ValueError("sample inventory origin must not be empty")
        if not self.bytes_state.strip():
            raise ValueError("sample inventory bytes_state must not be empty")


@dataclass(frozen=True, slots=True)
class ContextPackDocument:
    """One text file of the pack, with the SHA-256 of its exact UTF-8 bytes."""

    path: str
    content: str = field(repr=False)
    sha256: str = ""

    def with_digest(self) -> ContextPackDocument:
        return ContextPackDocument(
            path=self.path,
            content=self.content,
            sha256=hashlib.sha256(self.content.encode("utf-8")).hexdigest(),
        )


@dataclass(frozen=True, slots=True)
class SessionContextPack:
    """The materialized pack: documents ordered deterministically + its digest."""

    documents: tuple[ContextPackDocument, ...]
    pack_sha256: str


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def select_linked_notes(
    *,
    task_id: UUID,
    revisions: Sequence[WorkspaceFileRevisionV1],
    annotations: Sequence[WorkspaceNoteAnnotationV1],
) -> NoteSelection:
    """Select notes linked to ``task_id`` by annotation or by agent convention.

    * a ``link_task`` annotation whose target is this task links the note path;
    * every latest revision under ``notes/agents/<task_id>/`` is task-scoped;
    * a ``dismiss`` annotation on the path removes it (human intent wins).

    The selection is deterministic: newest observed revision first, then path.
    At most ``SESSION_CONTEXT_MAX_NOTES`` notes are included; the remainder is
    reported as an explicit omission, never silently dropped.
    """
    latest: dict[str, WorkspaceFileRevisionV1] = {}
    for revision in revisions:
        if not is_note_path(revision.path):
            continue
        current = latest.get(revision.path)
        if current is None or (revision.observed_at, revision.revision_id) > (
            current.observed_at,
            current.revision_id,
        ):
            latest[revision.path] = revision
    if not latest:
        return NoteSelection()

    task_link_paths: set[str] = set()
    dismissed: set[str] = set()
    authors: dict[str, tuple[tuple[datetime, str], str]] = {}
    for annotation in sorted(annotations, key=lambda item: (item.created_at, str(item.id))):
        if annotation.file_relpath not in latest:
            continue
        if annotation.kind is NoteAnnotationKind.LINK_TASK:
            if annotation.target_task_id == task_id:
                task_link_paths.add(annotation.file_relpath)
        elif annotation.kind is NoteAnnotationKind.DISMISS:
            dismissed.add(annotation.file_relpath)
        elif (
            annotation.kind is NoteAnnotationKind.ATTRIBUTE_AUTHOR and annotation.detail is not None
        ):
            authors[annotation.file_relpath] = (
                (annotation.created_at, str(annotation.id)),
                annotation.detail,
            )

    agent_prefix = f"notes/agents/{task_id}/"
    linked: list[tuple[str, WorkspaceFileRevisionV1, str]] = []
    for path, revision in latest.items():
        if path in dismissed:
            continue
        if path in task_link_paths:
            linked.append((path, revision, "task_link"))
        elif path.startswith(agent_prefix):
            linked.append((path, revision, "agent_task_path"))
    if not linked:
        return NoteSelection()

    linked.sort(key=lambda item: (-item[1].observed_at.timestamp(), item[0]))
    candidates: list[ContextNoteCandidate] = []
    omitted: list[ContextNoteOmission] = []
    for path, revision, linked_by in linked[:SESSION_CONTEXT_MAX_NOTES]:
        attributed = authors.get(path)
        candidates.append(
            ContextNoteCandidate(
                path=path,
                revision_id=revision.revision_id,
                sha256=revision.sha256,
                size=revision.size,
                observed_at=revision.observed_at,
                origin=str(revision.origin),
                nature=_note_nature(path, task_id, str(revision.origin)),
                linked_by=linked_by,
                author=attributed[1] if attributed is not None else None,
            )
        )
    for path, revision, _linked_by in linked[SESSION_CONTEXT_MAX_NOTES:]:
        omitted.append(
            ContextNoteOmission(
                path=path, reason="over_note_limit", revision_id=revision.revision_id
            )
        )
    return NoteSelection(candidates=tuple(candidates), omitted=tuple(omitted))


def cited_observation_ids(
    *,
    handoff: InvestigationHandoffV1,
    task: InvestigationTaskV1,
) -> tuple[tuple[str, tuple[str, ...], str | None], ...]:
    """Reference order: handoff observations, then task ``evidence_refs``.

    Each row is ``(reference, cited_by, handoff_sha256)``.  Non-UUID references
    (for example a bare file hash in a plan's ``start_evidence_refs``) are kept
    so the index can say why they were not resolved, instead of inventing an
    observation.
    """
    rows: list[tuple[str, list[str], str | None]] = []
    positions: dict[str, int] = {}
    for ref in handoff.refs.observations:
        key = ref.id.strip().casefold()
        if key not in positions:
            positions[key] = len(rows)
            rows.append((ref.id.strip(), ["handoff"], ref.sha256))
        else:
            index = positions[key]
            cited_by, expected = rows[index][1], rows[index][2]
            if "handoff" not in cited_by:
                cited_by.append("handoff")
            if expected is None and ref.sha256 is not None:
                rows[index] = (rows[index][0], cited_by, ref.sha256)
    for raw in task.evidence_refs:
        reference = raw.strip()
        key = reference.casefold()
        for prefix in ("observation:", "obs:"):
            if key.startswith(prefix):
                reference = reference[len(prefix) :].strip()
                key = reference.casefold()
                break
        if key not in positions:
            positions[key] = len(rows)
            rows.append((reference, ["task"], None))
        elif "task" not in rows[positions[key]][1]:
            rows[positions[key]][1].append("task")
    return tuple((reference, tuple(cited_by), expected) for reference, cited_by, expected in rows)


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


async def build_session_context_pack(
    *,
    workspace_id: str,
    task: InvestigationTaskV1,
    handoff: InvestigationHandoffV1,
    selection: NoteSelection,
    citations: Sequence[tuple[str, Sequence[str], str | None]],
    observations: Sequence[EvidenceObservation],
    observation_omissions: Sequence[ContextObservationOmission] = (),
    inventory_observations: Sequence[EvidenceObservation] = (),
    sample_inventory: Sequence[ContextSampleInventoryRow] = (),
    sample_inventory_note: str | None = None,
    workspace_content: WorkspaceContentReader | None,
    artifact_reader: ObservationPayloadReader | None,
) -> SessionContextPack:
    """Render the pack; host reads happen only here, after the disclosure gate."""
    note_documents: list[ContextPackDocument] = []
    omitted: list[ContextNoteOmission] = list(selection.omitted)
    if workspace_content is None and selection.candidates:
        omitted.extend(
            ContextNoteOmission(
                path=candidate.path,
                reason="workspace_content_reader_unavailable",
                revision_id=candidate.revision_id,
            )
            for candidate in selection.candidates
        )
    elif workspace_content is not None and selection.candidates:
        loaded = await _gather_bounded(
            [
                _load_note(workspace_content, workspace_id, candidate)
                for candidate in selection.candidates
            ],
            limit=8,
        )
        for _candidate, item in zip(selection.candidates, loaded, strict=True):
            if isinstance(item, ContextNoteOmission):
                omitted.append(item)
            else:
                note_documents.append(item)

    observations_by_id = {observation.id: observation for observation in observations}
    inventory_by_id = {observation.id: observation for observation in inventory_observations}
    inventory_by_id.update(observations_by_id)
    inventory_candidates = _inventory_candidates(inventory_by_id.values())
    mapping_candidates = _md5_mapping_candidates(inventory_candidates)
    lookup_targets, mapping_lookup_omitted = _payload_lookup_targets(
        observations_by_id.values(), mapping_candidates
    )
    payloads = await _read_observation_payloads(artifact_reader, lookup_targets)
    inventory_section = _render_inventory_section(
        observations=inventory_candidates,
        samples=sample_inventory,
        sample_note=sample_inventory_note,
        payloads=payloads,
        mapping_candidates=mapping_candidates,
        mapping_lookup_omitted=mapping_lookup_omitted,
    )
    evidence_document = _render_evidence_index(
        task=task,
        citations=citations,
        observations=observations_by_id,
        omissions=observation_omissions,
        payloads=payloads,
        inventory_section=inventory_section,
    )
    evidence_document = evidence_document.with_digest()
    documents = [*note_documents, evidence_document]
    pack_sha256 = context_pack_digest(documents)
    index_document = _render_index(
        task=task,
        handoff=handoff,
        pack_sha256=pack_sha256,
        notes=[document for document in note_documents],
        note_omissions=omitted,
        evidence_document=evidence_document,
        observation_count=len(observations_by_id),
        citation_count=len(citations),
        inventory_observation_count=len(inventory_candidates),
        inventory_sample_count=len(sample_inventory),
    ).with_digest()
    total = sum(len(document.content.encode("utf-8")) for document in (*documents, index_document))
    if total > SESSION_CONTEXT_MAX_PACK_BYTES:  # defensive: every part is bounded
        raise ValueError("the session context pack exceeds its total bound")
    return SessionContextPack(
        documents=(*(document.with_digest() for document in documents), index_document),
        pack_sha256=pack_sha256,
    )


def context_pack_digest(documents: Iterable[ContextPackDocument]) -> str:
    """Deterministic pack digest over every document except ``INDEX.md``.

    Both the backend and the host supervisor compute this exact canonical form,
    so a receiver can prove the list it wrote is the list the backend signed.
    """
    manifest = sorted(
        (
            {"path": document.path, "sha256": document.sha256 or _document_sha256(document)}
            for document in documents
            if document.path != SESSION_CONTEXT_INDEX_PATH
        ),
        key=lambda item: item["path"],
    )
    canonical = json.dumps(
        manifest,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


# ---------------------------------------------------------------------------
# Note loading and rendering
# ---------------------------------------------------------------------------


async def _load_note(
    reader: WorkspaceContentReader,
    workspace_id: str,
    candidate: ContextNoteCandidate,
) -> ContextPackDocument | ContextNoteOmission:
    if candidate.size > SESSION_CONTEXT_MAX_NOTE_READ_BYTES:
        return ContextNoteOmission(
            path=candidate.path,
            reason="note_exceeds_copy_bound",
            revision_id=candidate.revision_id,
        )
    try:
        content = await reader.read_content(workspace_id, path=candidate.path)
    except Exception:
        # The agent's typed error text never carries content; the note is
        # omitted with a stable reason and the session can still start.
        return ContextNoteOmission(
            path=candidate.path,
            reason="workspace_content_unavailable",
            revision_id=candidate.revision_id,
        )
    raw = content.content
    if len(raw) != candidate.size or hashlib.sha256(raw).hexdigest() != candidate.sha256:
        return ContextNoteOmission(
            path=candidate.path, reason="revision_changed", revision_id=candidate.revision_id
        )
    if (
        workspace_revision_id(
            workspace_id=workspace_id, path=candidate.path, sha256=candidate.sha256
        )
        != candidate.revision_id
    ):
        return ContextNoteOmission(
            path=candidate.path,
            reason="revision_identity_mismatch",
            revision_id=candidate.revision_id,
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ContextNoteOmission(
            path=candidate.path, reason="note_is_not_utf8", revision_id=candidate.revision_id
        )
    if "\x00" in text or _CONTROL.search(text):
        return ContextNoteOmission(
            path=candidate.path, reason="note_is_not_text", revision_id=candidate.revision_id
        )
    if contains_credential_material(text):
        return ContextNoteOmission(
            path=candidate.path,
            reason="credential_like_content_refused",
            revision_id=candidate.revision_id,
        )
    body, truncated = _bounded_note_body(text)
    header = _note_header(candidate, truncated=truncated)
    document = ContextPackDocument(
        path="notes/" + candidate.path,
        content=header + body,
    ).with_digest()
    return document


def _bounded_note_body(text: str) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= SESSION_CONTEXT_MAX_NOTE_BYTES:
        return text, False
    head = encoded[:SESSION_CONTEXT_MAX_NOTE_BYTES].decode("utf-8", errors="ignore")
    marker = (
        "\n\n[Note truncated at "
        f"{SESSION_CONTEXT_MAX_NOTE_BYTES} bytes; the full revision stays in the "
        "workspace.]\n"
    )
    return head.rstrip() + marker, True


def _note_header(candidate: ContextNoteCandidate, *, truncated: bool) -> str:
    lines = [
        "<!-- autowork-session-context-note.v1",
        f"workspace_path: {_header_value(candidate.path, 1024)}",
        f"revision_id: {candidate.revision_id}",
        f"sha256: {candidate.sha256}",
        f"size: {candidate.size}",
        f"observed_at: {candidate.observed_at.isoformat()}",
        f"origin: {_header_value(candidate.origin, 64)}",
        f"nature: {_header_value(candidate.nature, 64)}",
        f"linked_by: {_header_value(candidate.linked_by, 64)}",
        "attributed_author: "
        + (_header_value(candidate.author, 255) if candidate.author else "not recorded"),
        f"truncated: {'true' if truncated else 'false'}",
        "authority: working context, never canonical evidence",
        "-->",
        "",
    ]
    return "\n".join(lines)


def _header_value(value: str, maximum: int) -> str:
    """One comment-safe header value: no newline and no ``-->`` terminator."""
    return (
        _safe_text(value, maximum).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


def _note_nature(path: str, task_id: UUID, origin: str) -> str:
    if path.startswith(f"notes/agents/{task_id}/"):
        return "agent working note"
    if path.startswith("notes/bridge/"):
        return "bridge consultation note"
    if path.startswith("notes/humaines/"):
        return "human working note"
    if origin == "agent":
        return "agent working note"
    if origin == "system":
        return "generated note"
    return "human working note"


# ---------------------------------------------------------------------------
# Evidence index
# ---------------------------------------------------------------------------


async def _read_observation_payloads(
    reader: ObservationPayloadReader | None,
    observations: Sequence[EvidenceObservation],
) -> dict[UUID, dict[str, Any] | None]:
    if reader is None:
        return {observation.id: None for observation in observations}

    async def load(observation: EvidenceObservation) -> tuple[UUID, dict[str, Any] | None]:
        try:
            payload = await reader.read_json(
                observation.blob_id, max_bytes=SESSION_CONTEXT_OBSERVATION_PAYLOAD_MAX_BYTES
            )
        except Exception:
            return observation.id, None
        return observation.id, payload if isinstance(payload, dict) else None

    loaded = await _gather_bounded([load(observation) for observation in observations], limit=8)
    return dict(loaded)


def _render_evidence_index(
    *,
    task: InvestigationTaskV1,
    citations: Sequence[tuple[str, Sequence[str], str | None]],
    observations: Mapping[UUID, EvidenceObservation],
    omissions: Sequence[ContextObservationOmission],
    payloads: Mapping[UUID, dict[str, Any] | None],
    inventory_section: str = "",
) -> ContextPackDocument:
    lines = [
        "# Evidence index",
        "",
        f"> {_AUTHORITY_NOTE}",
        ">",
        "> The ids below can be passed as `evidence_refs` to the VT tools "
        "(`autowork_vt_intelligence_search`, `autowork_sample_analyze`, "
        "`autowork_vt_download_sample`). An observation id is not a sample "
        "association id; a sample analysis still needs its `association_id`.",
        "",
    ]
    if task.sample_refs:
        lines.extend(
            [
                "## Task sample references",
                "",
                "These are the task's own sample references (possibly association ids).",
                "",
                *[
                    f"- `{_safe_text(value, _MAX_SUMMARY_TEXT)}`"
                    for value in task.sample_refs[:_MAX_TASK_SAMPLE_REFS]
                ],
                "",
            ]
        )
    if not observations:
        lines.extend(["No observation is cited by the handoff or the task.", ""])
    # The investigation inventory is reserved inside this same document: it is
    # the part that still gives the operator usable ids when the handoff cites
    # nothing resolvable.  Cited entries never crowd it out.
    cited_limit = (
        SESSION_CONTEXT_MAX_EVIDENCE_INDEX_BYTES
        - len(inventory_section.encode("utf-8"))
        - 8 * 1024
    )
    rendered = 0
    seen: set[UUID] = set()
    for reference, cited_by, expected_sha256 in citations:
        try:
            observation_id = UUID(reference)
        except ValueError:
            continue
        observation = observations.get(observation_id)
        if observation is None or observation_id in seen:
            continue
        entry = _render_observation(
            observation,
            cited_by=tuple(cited_by),
            referenced_sha256=expected_sha256,
            payload=payloads.get(observation.id),
        )
        if len(("\n".join(lines) + entry).encode("utf-8")) > cited_limit:
            break
        lines.append(entry)
        seen.add(observation.id)
        rendered += 1
    remaining = len(
        {
            observation_id
            for observation_id in (
                UUID(reference) for reference, _, _ in citations if _is_uuid(reference)
            )
            if observation_id in observations
        }
        - seen
    )
    if remaining > 0:
        lines.append(
            f"{remaining} further cited observation(s) omitted from this index to keep it "
            "bounded; query the timeline or the handoff for their ids."
        )
        lines.append("")
    for omitted, omission in enumerate(omissions):
        if omitted >= _MAX_RESOLUTION_OMISSIONS:
            lines.append(
                f"{len(omissions) - _MAX_RESOLUTION_OMISSIONS} further unresolved "
                "reference(s) are omitted from this index."
            )
            break
        lines.append(
            f"- unresolved reference `{_safe_text(omission.reference, 128)}`: {omission.reason}"
        )
    if omissions:
        lines.append("")
    if inventory_section:
        lines.extend(["", inventory_section, ""])
    content = "\n".join(lines)
    encoded = content.encode("utf-8")
    if len(encoded) > SESSION_CONTEXT_MAX_EVIDENCE_INDEX_BYTES:
        marker = "\n[Evidence index truncated; see the handoff and the canonical ledger.]\n"
        head = encoded[: SESSION_CONTEXT_MAX_EVIDENCE_INDEX_BYTES - len(marker)].decode(
            "utf-8", errors="ignore"
        )
        content = head + marker
    return ContextPackDocument(path=SESSION_CONTEXT_EVIDENCE_PATH, content=content)


def _render_observation(
    observation: EvidenceObservation,
    *,
    cited_by: tuple[str, ...],
    referenced_sha256: str | None,
    payload: dict[str, Any] | None,
) -> str:
    summary = _observation_summary(payload)
    lines = [
        f"## `{observation.kind.value}` observation `{observation.id}`",
        "",
        f"- tool_type: `{_tool_type(observation)}`",
        f"- source: `{_safe_text(observation.source, _MAX_SUMMARY_TEXT)}` "
        f"(`{_safe_text(observation.source_version, _MAX_SUMMARY_TEXT)}`)",
        f"- object: `{_safe_text(observation.object_type, _MAX_SUMMARY_TEXT)}` "
        f"`{_safe_text(observation.object_id, _MAX_SUMMARY_TEXT)}`",
        f"- object_sha256: `{_object_sha256(observation, summary)}`",
        f"- observation_sha256: `{observation.sha256}`",
        f"- observed_at: `{observation.observed_at.isoformat()}`",
        f"- cited_by: {', '.join(cited_by)}",
        f"- evidence_ref: `{observation.id}`",
    ]
    if referenced_sha256 is not None:
        state = "match" if referenced_sha256 == observation.sha256 else "MISMATCH"
        lines.append(f"- handoff_reference_sha256: `{referenced_sha256}` ({state})")
    if is_advisory_observation(observation):
        lines.append("- advisory: Bridge advice, never evidence")
    if observation.limitations:
        lines.append("- limitations:")
        lines.extend(
            f"  - {_safe_text(item, _MAX_LIMITATION_TEXT)}" for item in observation.limitations[:8]
        )
    lines.append("- summary:")
    if summary:
        lines.extend(f"  - {key}: {value}" for key, value in summary.items())
    else:
        lines.append("  - unavailable; the persisted observation row is the authority")
    lines.append("")
    return "\n".join(lines)


def _observation_summary(payload: Mapping[str, Any] | None) -> dict[str, str]:
    """Whitelisted, bounded scalar view of a VT-style payload (never raw bytes)."""
    if not isinstance(payload, Mapping):
        return {}
    attributes = payload.get("attributes")
    if not isinstance(attributes, Mapping):
        data = payload.get("data")
        attributes = data.get("attributes") if isinstance(data, Mapping) else None
    source: Mapping[str, Any] = attributes if isinstance(attributes, Mapping) else payload
    summary: dict[str, str] = {}
    for name in _SUMMARY_TEXT_FIELDS:
        value = source.get(name)
        if isinstance(value, str) and value.strip():
            summary[name] = _safe_text(value, _MAX_SUMMARY_TEXT)
    for name in _SUMMARY_INT_FIELDS:
        value = source.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            summary[name] = str(value)
    stats = source.get("last_analysis_stats")
    if isinstance(stats, Mapping):
        rendered = {
            str(key): value
            for key, value in list(stats.items())[:_MAX_SUMMARY_STAT_KEYS]
            if isinstance(value, int) and not isinstance(value, bool)
        }
        if rendered:
            summary["detections"] = json.dumps(rendered, sort_keys=True, separators=(",", ":"))
    for name in _DATE_FIELDS:
        value = source.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            summary[name] = _format_epoch(value)
    tags = source.get("tags")
    if isinstance(tags, (list, tuple)):
        rendered_tags = [
            _safe_text(tag, 80) for tag in tags[:_MAX_SUMMARY_TAGS] if isinstance(tag, str)
        ]
        if rendered_tags:
            summary["tags"] = ", ".join(rendered_tags)
    for name in ("sha256", "sha1", "md5"):
        value = source.get(name)
        if isinstance(value, str) and re.fullmatch(
            r"[0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", value
        ):
            summary[name] = value.casefold()
    return summary


# ---------------------------------------------------------------------------
# Investigation inventory (M25-F15)
# ---------------------------------------------------------------------------


def _inventory_candidates(
    observations: Iterable[EvidenceObservation],
) -> list[EvidenceObservation]:
    """VT observations of the investigation, grouped by object, stably sorted.

    A handoff that cites nothing resolvable still leaves the operator with the
    canonical observation ids of the investigation; this is exactly the
    metadata the VT tools accept as ``evidence_refs``.  Advisory Bridge rows
    are never part of the evidence inventory.
    """
    eligible = [
        observation
        for observation in observations
        if _inventory_eligible(observation)
    ]
    return sorted(
        eligible,
        key=lambda observation: (
            observation.object_type.casefold(),
            observation.object_id.casefold(),
            observation.observed_at,
            str(observation.id),
        ),
    )


def _inventory_eligible(observation: EvidenceObservation) -> bool:
    if is_advisory_observation(observation):
        return False
    return observation.kind.value.startswith("vt_") or observation.source.casefold().startswith(
        "virustotal"
    )


def _md5_mapping_candidates(
    observations: Sequence[EvidenceObservation],
) -> list[EvidenceObservation]:
    """File reports keyed by an MD5, candidates for the MD5 -> SHA-256 table."""
    return [
        observation
        for observation in observations
        if observation.kind is EvidenceKind.VT_FILE_REPORT
        and _MD5.fullmatch(observation.object_id.strip().casefold()) is not None
    ]


def _payload_lookup_targets(
    cited: Iterable[EvidenceObservation],
    mapping_candidates: Sequence[EvidenceObservation],
) -> tuple[list[EvidenceObservation], int]:
    """Cited observations plus bounded MD5-report reads, in a stable order."""
    targets = {observation.id: observation for observation in cited}
    extra = [observation for observation in mapping_candidates if observation.id not in targets]
    readable = extra[:SESSION_CONTEXT_MAX_INVENTORY_HASH_LOOKUPS]
    targets.update({observation.id: observation for observation in readable})
    ordered = sorted(targets.values(), key=lambda item: (item.observed_at, str(item.id)))
    return ordered, len(extra) - len(readable)


def _inventory_tool_type(observation: EvidenceObservation) -> str:
    kind_value = observation.kind.value
    if kind_value.startswith("vt_"):
        return "vt." + kind_value[len("vt_") :]
    source = observation.source.casefold()
    if source == "virustotal.sample_download":
        return "vt.download_sample"
    if source == "investigation.subject_sample_reuse":
        return "sample.subject_reuse"
    return kind_value


def _inventory_object_label(observation: EvidenceObservation) -> str:
    value = observation.object_id.strip()
    folded = value.casefold()
    if _MD5.fullmatch(folded):
        return "md5:" + folded
    if _SHA1.fullmatch(folded):
        return "sha1:" + folded
    if _SHA256.fullmatch(folded):
        return "sha256:" + folded
    text = _safe_text(value, 160)
    if text.casefold().startswith(("http://", "https://")):
        # A VT URL object id can carry a query string; only the address part is
        # working metadata, never a signed URL or a query-borne token.
        for separator in ("#", "?"):
            text = text.split(separator, 1)[0]
    return text


def _render_inventory_section(
    *,
    observations: Sequence[EvidenceObservation],
    samples: Sequence[ContextSampleInventoryRow],
    sample_note: str | None,
    payloads: Mapping[UUID, dict[str, Any] | None],
    mapping_candidates: Sequence[EvidenceObservation],
    mapping_lookup_omitted: int,
) -> str:
    """Render the bounded investigation inventory; metadata and ids only."""
    lines = [
        "## Investigation inventory",
        "",
        f"> {_AUTHORITY_NOTE}",
        ">",
        "> The evidence is the canonical observations cited by id; this inventory only "
        "makes their ids and metadata addressable for the VT tools. Observation UUIDs "
        "below are usable as `evidence_refs`; the known sample SHA-256 and availability "
        "are metadata only. No payload, sample byte or operational credential is copied.",
        "",
    ]
    lines.extend(_inventory_observation_section(observations))
    lines.extend(_inventory_sample_section(samples, sample_note))
    lines.extend(_inventory_hash_section(mapping_candidates, payloads, mapping_lookup_omitted))
    content = "\n".join(lines)
    encoded = content.encode("utf-8")
    if len(encoded) > SESSION_CONTEXT_MAX_INVENTORY_BYTES:
        marker = "\n[Inventory truncated; the canonical ledger remains authoritative.]\n"
        head = encoded[: SESSION_CONTEXT_MAX_INVENTORY_BYTES - len(marker)].decode(
            "utf-8", errors="ignore"
        )
        content = head + marker
    return content


def _inventory_observation_section(
    observations: Sequence[EvidenceObservation],
) -> list[str]:
    lines = ["### VirusTotal observations", ""]
    if not observations:
        return [*lines, "No VirusTotal observation is recorded for this investigation.", ""]
    groups: dict[tuple[str, str], list[EvidenceObservation]] = {}
    for observation in observations:
        key = (
            _safe_text(observation.object_type, 64),
            _inventory_object_label(observation),
        )
        groups.setdefault(key, []).append(observation)
    kept: list[str] = []
    rendered = 0
    first_omitted: EvidenceObservation | None = None
    for (object_type, object_label), group in groups.items():
        heading = [f"#### `{object_type}` `{object_label}`", ""]
        group_rows: list[str] = []
        for observation in group:
            if rendered + len(group_rows) >= SESSION_CONTEXT_MAX_INVENTORY_OBSERVATIONS:
                first_omitted = observation
                break
            row = (
                f"- `{observation.id}` `{_inventory_tool_type(observation)}` observed "
                f"`{observation.observed_at.isoformat()}` observation_sha256 "
                f"`{observation.sha256}`"
            )
            candidate = "\n".join([*kept, *heading, *group_rows, row])
            if len(candidate.encode("utf-8")) > _INVENTORY_OBSERVATION_SECTION_BYTES:
                first_omitted = observation
                break
            group_rows.append(row)
        if group_rows:
            kept.extend([*heading, *group_rows, ""])
            rendered += len(group_rows)
        if first_omitted is not None:
            break
    lines.extend(kept)
    omitted = len(observations) - rendered
    if omitted > 0:
        tail = (
            f"object `{_safe_text(first_omitted.object_type, 64)}` "
            f"`{_inventory_object_label(first_omitted)}`"
            if first_omitted is not None
            else "the end of the ordered ledger"
        )
        lines.extend(
            [
                f"Truncated: {omitted} further VirusTotal observation(s) are omitted from "
                f"this bounded inventory (limits: {SESSION_CONTEXT_MAX_INVENTORY_OBSERVATIONS} "
                f"rows / {_INVENTORY_OBSERVATION_SECTION_BYTES} bytes). The omitted tail "
                f"starts at {tail}. The full ledger stays canonical; cited observations "
                "remain summarized above in this file, and one object at a time can be "
                "queried through the VT tools from an inventory id.",
                "",
            ]
        )
    return lines


def _inventory_sample_section(
    samples: Sequence[ContextSampleInventoryRow],
    note: str | None,
) -> list[str]:
    lines = ["## Samples of the investigation", ""]
    if note is not None:
        lines.extend([_safe_text(note, _MAX_LIMITATION_TEXT), ""])
    if not samples:
        if note is None:
            lines.extend(["No sample association is recorded for this investigation.", ""])
        return lines
    kept: list[str] = []
    for row in samples[:SESSION_CONTEXT_MAX_INVENTORY_SAMPLES]:
        entry = _render_sample_row(row)
        candidate = "\n".join([*kept, entry])
        if len(candidate.encode("utf-8")) > _INVENTORY_SAMPLE_SECTION_BYTES:
            break
        kept.append(entry)
    lines.extend(kept)
    omitted = len(samples) - len(kept)
    if omitted > 0:
        lines.extend(
            [
                f"Truncated: {omitted} further sample(s) are omitted from this bounded "
                f"inventory (limits: {SESSION_CONTEXT_MAX_INVENTORY_SAMPLES} rows / "
                f"{_INVENTORY_SAMPLE_SECTION_BYTES} bytes). The canonical sample "
                "association ledger remains authoritative.",
                "",
            ]
        )
    else:
        lines.append("")
    return lines


def _render_sample_row(row: ContextSampleInventoryRow) -> str:
    parts = [f"- `sha256:{row.sha256}`"]
    if row.association_id is not None:
        parts.append(f"association `{_safe_text(row.association_id, 64)}`")
    parts.append(f"origin `{_safe_text(row.origin, 48)}`")
    if row.qualification is not None:
        parts.append(f"qualification `{_safe_text(row.qualification, 32)}`")
    parts.append(f"state `{_safe_text(row.state, 32) if row.state else 'unknown'}`")
    parts.append(f"bytes `{_safe_text(row.bytes_state, 32)}`")
    parts.append(f"size `{row.byte_size if row.byte_size is not None else 'unknown'}`")
    parts.append(
        f"type `{_safe_text(row.mime_type, 96) if row.mime_type else 'unknown'}`"
    )
    if row.source is not None:
        parts.append(f"source `{_safe_text(row.source, 48)}`")
    return " ".join(parts)


def _inventory_hash_section(
    mapping_candidates: Sequence[EvidenceObservation],
    payloads: Mapping[UUID, dict[str, Any] | None],
    lookup_omitted: int,
) -> list[str]:
    lines = ["## MD5 to SHA-256", ""]
    resolved: list[tuple[str, str, UUID]] = []
    for observation in mapping_candidates:
        md5 = observation.object_id.strip().casefold()
        sha256 = _observation_summary(payloads.get(observation.id)).get("sha256", "")
        if _SHA256.fullmatch(sha256) is not None:
            resolved.append((md5, sha256, observation.id))
    rows: list[str] = []
    for md5, sha256, observation_id in resolved:
        row = (
            f"- `md5:{md5}` -> `sha256:{sha256}` from `vt.file_report` "
            f"`{observation_id}`"
        )
        if len(rows) >= SESSION_CONTEXT_MAX_INVENTORY_HASH_ROWS:
            break
        if len("\n".join([*rows, row]).encode("utf-8")) > _INVENTORY_HASH_SECTION_BYTES:
            break
        rows.append(row)
    if rows:
        lines.extend(rows)
    else:
        lines.append("No MD5-keyed file report in this inventory establishes a SHA-256 mapping.")
    omitted = len(resolved) - len(rows)
    if omitted > 0:
        lines.append(
            f"{omitted} further MD5 -> SHA-256 row(s) are omitted by the mapping bound "
            f"({SESSION_CONTEXT_MAX_INVENTORY_HASH_ROWS} rows / "
            f"{_INVENTORY_HASH_SECTION_BYTES} bytes)."
        )
    if lookup_omitted > 0:
        lines.append(
            f"{lookup_omitted} further MD5-keyed file report(s) were not resolved "
            f"(lookup bound: {SESSION_CONTEXT_MAX_INVENTORY_HASH_LOOKUPS})."
        )
    lines.append("")
    return lines


# ---------------------------------------------------------------------------
# INDEX.md
# ---------------------------------------------------------------------------


def _render_index(
    *,
    task: InvestigationTaskV1,
    handoff: InvestigationHandoffV1,
    pack_sha256: str,
    notes: Sequence[ContextPackDocument],
    note_omissions: Sequence[ContextNoteOmission],
    evidence_document: ContextPackDocument,
    observation_count: int,
    citation_count: int,
    inventory_observation_count: int,
    inventory_sample_count: int,
) -> ContextPackDocument:
    lines = [
        "# Session context pack",
        "",
        f"> {_AUTHORITY_NOTE}",
        "",
        f"- Pack SHA-256: `{pack_sha256}`",
        f"- Investigation: `{task.investigation_id}`",
        f"- Task: `{task.id}` (`{_safe_text(task.task_key, 80)}`)",
        f"- Handoff: `{handoff.handoff_id}` version {handoff.version} "
        f"sha256 `{handoff.content_sha256}`",
        "",
        "## How to use this pack",
        "",
        "- Read these files from your working directory with your CLI's own file "
        "tools; they are inside the confined cwd.",
        "- Pass the observation ids from `evidence/index.md` as `evidence_refs` "
        "to the VT tools instead of inventing references.",
        "- The same file ends with the bounded inventory of the investigation: it "
        "also lists collected VT observation ids the handoff did not cite, the "
        "known sample SHA-256 and their availability, and the established "
        "MD5 -> SHA-256 mappings.",
        "- The pack is read-only working context. Never copy a note into a "
        "finding or an observation as if it were evidence.",
        "",
        "## Notes (verbatim working context)",
        "",
    ]
    if notes:
        for document in notes:
            workspace_path = document.path[len("notes/") :]
            lines.append(f"- `{workspace_path}` -> `{document.path}` sha256 `{document.sha256}`")
    else:
        lines.append("- No workspace note is linked to this task.")
    if note_omissions:
        lines.extend(["", "### Notes not copied", ""])
        for omission in note_omissions:
            suffix = f" revision `{omission.revision_id}`" if omission.revision_id else ""
            lines.append(f"- `{omission.path}`{suffix}: {omission.reason}")
    lines.extend(
        [
            "",
            "## Evidence",
            "",
            f"- `{SESSION_CONTEXT_EVIDENCE_PATH}` sha256 `{evidence_document.sha256}`",
            f"- {observation_count} cited observation(s) summarized from "
            f"{citation_count} reference(s); no raw observation blob is copied.",
            f"- Inventory: {inventory_observation_count} VirusTotal observation(s) and "
            f"{inventory_sample_count} known sample(s); metadata only.",
            "",
        ]
    )
    document = ContextPackDocument(path=SESSION_CONTEXT_INDEX_PATH, content="\n".join(lines))
    encoded = document.content.encode("utf-8")
    if len(encoded) > SESSION_CONTEXT_MAX_INDEX_BYTES:
        marker = "\n[Index truncated; see evidence/index.md and the handoff.]\n"
        head = encoded[: SESSION_CONTEXT_MAX_INDEX_BYTES - len(marker)].decode(
            "utf-8", errors="ignore"
        )
        document = ContextPackDocument(path=SESSION_CONTEXT_INDEX_PATH, content=head + marker)
    return document


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _gather_bounded[T](calls: Sequence[Awaitable[T]], *, limit: int) -> list[T]:
    semaphore = asyncio.Semaphore(limit)

    async def run(call: Awaitable[T]) -> T:
        async with semaphore:
            return await call

    return list(await asyncio.gather(*(run(call) for call in calls)))


def _document_sha256(document: ContextPackDocument) -> str:
    return hashlib.sha256(document.content.encode("utf-8")).hexdigest()


def _is_uuid(value: str) -> bool:
    return _UUID_TEXT.fullmatch(value) is not None


def _tool_type(observation: EvidenceObservation) -> str:
    value = observation.kind.value
    return "vt." + value[len("vt_") :] if value.startswith("vt_") else value


def _object_sha256(observation: EvidenceObservation, summary: Mapping[str, str]) -> str:
    value = observation.object_id.strip()
    if _SHA256.fullmatch(value.casefold()):
        return value.casefold()
    resolved = summary.get("sha256", "")
    if _SHA256.fullmatch(resolved):
        return f"{resolved} (resolved from the report; object id {_safe_text(value, 128)})"
    if re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{40}", value):
        return f"not a SHA-256 (provider object id: {value})"
    return f"not a SHA-256 (object id: {_safe_text(value, 128)})"


def _safe_text(value: str, maximum: int) -> str:
    text = _CONTROL.sub("", value).replace("\r", " ").replace("\n", " ")
    return text[:maximum]


def _format_epoch(value: int) -> str:
    try:
        return datetime.fromtimestamp(value, tz=UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return str(value)


__all__ = [
    "SESSION_CONTEXT_EVIDENCE_PATH",
    "SESSION_CONTEXT_INDEX_PATH",
    "SESSION_CONTEXT_MAX_EVIDENCE_INDEX_BYTES",
    "SESSION_CONTEXT_MAX_INDEX_BYTES",
    "SESSION_CONTEXT_MAX_INVENTORY_BYTES",
    "SESSION_CONTEXT_MAX_INVENTORY_HASH_LOOKUPS",
    "SESSION_CONTEXT_MAX_INVENTORY_HASH_ROWS",
    "SESSION_CONTEXT_MAX_INVENTORY_OBSERVATIONS",
    "SESSION_CONTEXT_MAX_INVENTORY_SAMPLES",
    "SESSION_CONTEXT_MAX_NOTES",
    "SESSION_CONTEXT_MAX_NOTE_BYTES",
    "SESSION_CONTEXT_MAX_NOTE_READ_BYTES",
    "SESSION_CONTEXT_MAX_OBSERVATIONS",
    "SESSION_CONTEXT_MAX_PACK_BYTES",
    "ContextNoteCandidate",
    "ContextNoteOmission",
    "ContextObservationOmission",
    "ContextPackDocument",
    "ContextSampleInventoryRow",
    "NoteSelection",
    "ObservationPayloadReader",
    "SessionContextPack",
    "WorkspaceContentReader",
    "build_session_context_pack",
    "cited_observation_ids",
    "context_pack_digest",
    "select_linked_notes",
]
