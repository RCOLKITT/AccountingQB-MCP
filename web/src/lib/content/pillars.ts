// Editorial pillars for AccountingQB (B2B accounting), with a weekly rotation.
// HIGH-RISK pillars carry tax-law / jurisdiction / dollar claims and are held to
// a stricter bar: autopilot may never auto-publish them unless explicitly
// allow-listed (see lib/content/gate.ts).

export interface Pillar {
  id: string;
  label: string;
  brief: string; // steers generation
  highRisk: boolean; // tax-law / jurisdiction / figures → extra review
}

export const PILLARS: Pillar[] = [
  {
    id: "tax",
    label: "Tax deadline & law tip (US + Canada)",
    brief:
      "A timely, accurate tax tip tied to a real deadline or a change we've actually encoded. Must cite the source and keep US and Canadian rules separate. Educational workpaper guidance — never advice.",
    highRisk: true,
  },
  {
    id: "canada",
    label: "Canada corner",
    brief:
      "Canadian-specific bookkeeping/tax (GST/HST, T2125, T2 GIFI, CCA, T4A, CPP). Our genuine differentiator vs US-only tools. Cite real figures only.",
    highRisk: true,
  },
  {
    id: "bookkeeping",
    label: "Bookkeeping how-to",
    brief:
      "A practical how-to a bookkeeper/owner can act on (reconciliation, month-end close, 1099s, categorization). Concrete steps, no invented stats.",
    highRisk: false,
  },
  {
    id: "feature",
    label: "Feature / changelog",
    brief:
      "Announce or explain a real shipped feature from the changelog. Only describe capabilities that exist.",
    highRisk: false,
  },
  {
    id: "use-case",
    label: "Use-case demo",
    brief:
      "Show a real workflow (e.g. 'ask Claude for last quarter's P&L') end to end. Only reference tools that exist.",
    highRisk: false,
  },
  {
    id: "customer-win",
    label: "Customer win",
    brief:
      "A customer outcome or testimonial. Use ONLY provided, consented quotes — never invent or attribute without permission.",
    highRisk: false,
  },
  {
    id: "build-in-public",
    label: "Build in public",
    brief:
      "The 'how we build' story — feedback→feature velocity, the public repo, control-plane rigor. Candid, founder-voice.",
    highRisk: false,
  },
  {
    id: "newsletter",
    label: "Weekly newsletter",
    brief:
      "A weekly roundup for QuickBooks users: one or two practical bookkeeping/tax takeaways tied to the upcoming deadline, what we shipped recently, and a short tip. Useful first, product second. Cron-created; not in the manual generate dropdown.",
    highRisk: false,
  },
];

const BY_ID = new Map(PILLARS.map((p) => [p.id, p]));

export function getPillar(id: string): Pillar | undefined {
  return BY_ID.get(id);
}

export function isHighRisk(pillarId: string): boolean {
  return getPillar(pillarId)?.highRisk ?? true; // unknown → treat as high-risk
}

// Mon..Sun rotation (0 = Monday). Deterministic so the planner is reproducible.
const WEEK_ROTATION = [
  "tax",
  "bookkeeping",
  "feature",
  "canada",
  "use-case",
  "build-in-public",
  "customer-win",
];

export function pillarForDate(d: Date): string {
  const dow = (d.getUTCDay() + 6) % 7; // Monday=0
  return WEEK_ROTATION[dow];
}
