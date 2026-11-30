import { useMemo, useState } from "react";

import type { ArticleAnchorCatalogViewV1 } from "../api/articleAnchors";
import type {
  NoteProposalStatus,
  NoteProposalViewV1,
} from "../api/opinionProposals";
import { describeApiError, describeErrorCode } from "./errors";
import {
  BLOCK_LABELS,
  CONSULTATION_LABELS,
  PROPOSAL_STATUS_LABELS,
  TARGET_BLOCK_LABELS,
  shortHash,
  truncate,
} from "./labels";

const STATUS_ORDER: NoteProposalStatus[] = [
  "proposed",
  "accepted",
  "rejected",
  "stale",
  "cancelled",
];

export function ProposalList({
  proposals,
  isPending,
  error,
  selectedProposalId,
  onSelect,
  statusFilter,
  onStatusFilterChange,
  anchorCatalog,
}: {
  proposals: NoteProposalViewV1[];
  isPending: boolean;
  error: unknown;
  selectedProposalId: string | null;
  onSelect: (proposalId: string) => void;
  statusFilter: NoteProposalStatus | "";
  onStatusFilterChange: (status: NoteProposalStatus | "") => void;
  anchorCatalog: ArticleAnchorCatalogViewV1 | null;
}) {
  const [anchorFilter, setAnchorFilter] = useState("");
  const filteredProposals = useMemo(
    () =>
      proposals
        .filter(
          (proposal) =>
            anchorFilter === "" || proposal.anchor === anchorFilter,
        )
        .sort((left, right) => {
          const byDate =
            Date.parse(right.created_at) - Date.parse(left.created_at);
          return byDate || right.id.localeCompare(left.id);
        }),
    [anchorFilter, proposals],
  );
  const failedWithoutText = filteredProposals.filter(
    (proposal) =>
      proposal.bridge_reply_status === "failed_before_send" ||
      proposal.bridge_reply_status === "failed" ||
      proposal.bridge_reply_status === "no_note_text",
  );
  const otherProposals = filteredProposals.filter(
    (proposal) => !failedWithoutText.includes(proposal),
  );
  const anchorLabel = (anchor: string) => {
    const item = anchorCatalog?.anchors.find(
      (candidate) => candidate.anchor === anchor,
    );
    if (item === undefined) return anchor;
    const paragraph = (item.paragraph_index ?? 0) + 1;
    const location =
      item.section_index === null
        ? `Chapô · §${paragraph}`
        : `Section ${item.section_index + 1} · §${paragraph}`;
    return `${location} — ${truncate(item.text, 80)}`;
  };
  function replyLabel(proposal: NoteProposalViewV1): string {
    if (proposal.bridge_reply_status === "failed_before_send") {
      return `Échec avant envoi — ${describeErrorCode(proposal.bridge_failure_code ?? "network_error")}`;
    }
    if (proposal.bridge_reply_status === "failed") {
      return `Échec de l’appel Bridge — ${describeErrorCode(proposal.bridge_failure_code ?? "network_error")}`;
    }
    return {
      pending: "En attente de réponse Bridge",
      text_received: "Texte reçu",
      no_note_text: "Réponse Bridge sans texte de Note",
      failed_before_send: "Échec avant envoi",
      failed: "Échec de l’appel Bridge",
    }[proposal.bridge_reply_status];
  }

  return (
    <section className="job-card" aria-labelledby="opinion-proposals-heading">
      <h3 id="opinion-proposals-heading">Propositions Bridge</h3>
      <label htmlFor="opinion-proposal-status">Filtrer par statut</label>
      <select
        id="opinion-proposal-status"
        value={statusFilter}
        onChange={(event) =>
          onStatusFilterChange(
            event.currentTarget.value as NoteProposalStatus | "",
          )
        }
      >
        <option value="">Tous les statuts</option>
        {STATUS_ORDER.map((status) => (
          <option key={status} value={status}>
            {PROPOSAL_STATUS_LABELS[status]}
          </option>
        ))}
      </select>

      <label htmlFor="opinion-proposal-anchor">Filtrer par ancre</label>
      <select
        id="opinion-proposal-anchor"
        value={anchorFilter}
        onChange={(event) => setAnchorFilter(event.currentTarget.value)}
      >
        <option value="">Toutes les ancres</option>
        {[...new Set(proposals.map((proposal) => proposal.anchor))].map(
          (anchor) => (
            <option key={anchor} value={anchor}>
              {anchorLabel(anchor)}
            </option>
          ),
        )}
      </select>

      {isPending ? (
        <p role="status">Chargement des propositions…</p>
      ) : error !== null && error !== undefined ? (
        <p className="error-message" role="alert">
          Impossible de charger les propositions :{" "}
          {describeApiError(error).message} · code :{" "}
          {describeApiError(error).code}
        </p>
      ) : filteredProposals.length === 0 ? (
        <p>Aucune proposition pour ce filtre.</p>
      ) : (
        <>
          {failedWithoutText.length > 0 ? (
            <section aria-labelledby="opinion-proposal-failures-heading">
              <h4 id="opinion-proposal-failures-heading">
                Échecs et réponses sans texte Bridge
              </h4>
              <ul>
                {failedWithoutText.map((proposal) => renderProposal(proposal))}
              </ul>
            </section>
          ) : null}
          {otherProposals.length > 0 ? (
            <ul aria-label="Autres propositions Bridge">
              {otherProposals.map((proposal) => renderProposal(proposal))}
            </ul>
          ) : null}
        </>
      )}
    </section>
  );

  function renderProposal(proposal: NoteProposalViewV1) {
    const replyHasNoText =
      proposal.bridge_reply_status === "failed_before_send" ||
      proposal.bridge_reply_status === "failed" ||
      proposal.bridge_reply_status === "no_note_text";
    return (
      <li key={proposal.id}>
        <p>
          <strong>
            Proposition #{proposal.id} · v{proposal.status_version} ·{" "}
            {replyLabel(proposal)}
          </strong>
          <br />
          {replyHasNoText
            ? proposal.bridge_reply_status === "failed_before_send"
              ? "Échec avant envoi · sans texte Bridge"
              : proposal.bridge_reply_status === "failed"
                ? "Échec de l’appel Bridge · sans texte Bridge"
                : "Réponse sans texte Bridge"
            : PROPOSAL_STATUS_LABELS[proposal.status]} · ancre{" "}
          <code>{proposal.anchor}</code> ·{" "}
          {TARGET_BLOCK_LABELS[proposal.target_block_type]} ·{" "}
          {BLOCK_LABELS[proposal.bridge_block_type]} ·{" "}
          {CONSULTATION_LABELS[proposal.consultation_type] ??
            proposal.consultation_type}
        </p>
        {proposal.materialised ? (
          <p>
            SHA-256 du texte Bridge stocké ·{" "}
            {shortHash(proposal.proposed_text_sha256)}
          </p>
        ) : null}
        <button
          type="button"
          className="button button--secondary"
          aria-pressed={selectedProposalId === proposal.id}
          onClick={() => onSelect(proposal.id)}
        >
          Examiner la proposition
        </button>
      </li>
    );
  }
}
