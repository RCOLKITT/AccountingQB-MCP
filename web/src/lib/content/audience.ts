// Pure newsletter-audience math: union license-holders + public subscribers,
// lower-case + de-dupe by email, drop the suppression list. The send route does
// the DB reads and hands the raw lists here so this stays unit-testable.

export function mergeAudience(
  licenseEmails: string[],
  subscriberEmails: string[],
  suppressed: Set<string>,
): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of [...licenseEmails, ...subscriberEmails]) {
    const e = (raw || "").trim().toLowerCase();
    if (!e || seen.has(e)) continue;
    seen.add(e);
    if (suppressed.has(e)) continue;
    out.push(e);
  }
  return out;
}
