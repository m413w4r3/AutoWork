import { InvestigationApiError } from "../../api/investigation";

const FINDING_WRITE_REFUSALS: Record<string, string> = {
  verified_human_operator_required:
    "Votre session n’est pas reconnue comme opérateur humain vérifié. Reconnectez-vous avec un compte analyste, puis réessayez.",
  investigation_not_found:
    "Cette enquête n’est plus disponible. Rechargez l’enquête avant de proposer ou réviser un finding.",
  finding_not_found:
    "Le finding à réviser n’existe plus dans cette enquête. Rechargez la liste et choisissez sa version courante.",
  finding_observation_not_found:
    "Une observation citée n’est plus disponible. Rechargez la liste des observations et retirez la référence absente.",
  finding_observation_investigation_mismatch:
    "Une observation citée appartient à une autre enquête. Sélectionnez une observation dans la liste de cette enquête.",
  advisory_observation_not_evidence:
    "Une observation consultative ne constitue pas une preuve canonique. Retirez-la et choisissez une observation admissible.",
  finding_claim_not_found:
    "Une affirmation citée n’appartient pas à cette enquête. Vérifiez les références d’affirmation, puis réessayez.",
  finding_invalid:
    "Le finding ne respecte pas les règles de validation. Vérifiez son texte, son évaluation et ses références d’observation.",
  invalid_request:
    "La demande ne respecte pas le format attendu. Vérifiez les champs du formulaire et réessayez.",
  invalid_idempotency_key:
    "La clé de cette demande est invalide. Relancez l’enregistrement depuis le formulaire.",
  finding_write_not_succeeded:
    "Le serveur n’a pas enregistré le finding. Rechargez l’enquête pour vérifier son état avant de réessayer.",
};

export function isFindingWriteConflict(error: unknown): boolean {
  return (
    error instanceof InvestigationApiError &&
    (error.code === "stale_working_state" ||
      error.code === "stale_finding_version")
  );
}

export function findingWriteErrorMessage(error: unknown): string {
  if (error instanceof InvestigationApiError) {
    if (isFindingWriteConflict(error)) {
      return "Cette enquête ou ce finding a changé depuis son chargement. Rechargez la version courante avant de réessayer.";
    }
    return (
      FINDING_WRITE_REFUSALS[error.code] ??
      `Le serveur a refusé la demande (${error.code}). Vérifiez les références et le texte du finding, puis rechargez l’enquête si le refus persiste.`
    );
  }
  return "La proposition n’a pas pu être envoyée. Vérifiez votre connexion, puis réessayez.";
}
