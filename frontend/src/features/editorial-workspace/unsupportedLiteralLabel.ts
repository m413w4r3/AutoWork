import type { EditorialUnsupportedLiteral } from "../../api/editorialWorkspace";

const UNSUPPORTED_LITERAL_LABELS: Record<
  EditorialUnsupportedLiteral["kind"],
  string
> = {
  ipv4: "adresse IPv4",
  ipv6: "adresse IPv6",
  url: "URL",
  domain: "domaine",
  hash: "hachage",
  cve: "CVE",
  attack: "technique ATT&CK",
  email: "courriel",
  technical: "valeur technique",
};

export function unsupportedLiteralLabel(
  kind: EditorialUnsupportedLiteral["kind"],
): string {
  return UNSUPPORTED_LITERAL_LABELS[kind];
}
