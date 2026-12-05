import { RELEASES } from "@/lib/changelog";
import type { Source } from "./types";

// Grounding: assemble the REAL inputs a piece of content may use. The generator
// is shown only these; the guard rejects figures that aren't here. This is what
// keeps the engine honest (and is the anti-fabrication audit stored per item).

// Evergreen brand facts that are always true (no per-run fabrication risk).
export function brandFacts(): Source[] {
  return [
    {
      ref: "brand:what-it-is",
      text: "AccountingQB is software that connects QuickBooks Online to Claude and other MCP-compatible AI assistants. It has 147 tools for financial reports, bookkeeping cleanup, transaction entry, and US + Canadian tax-prep workpapers. It produces workpapers to support a human preparer — it does not file returns or replace an accountant. Built by Vaspera Capital.",
      url: "https://accountingqb.com",
    },
    {
      ref: "brand:pricing",
      text: "Plans: Solopreneur $39/mo (CA$49), Business $99/mo (CA$130), Firm $299/mo (CA$399). 14-day free trial, no credit card. All 147 tools and every workflow are included on every paid plan; plans differ by number of QuickBooks companies and support level.",
      url: "https://accountingqb.com/pricing",
    },
    {
      ref: "brand:canada",
      text: "AccountingQB supports Canadian bookkeeping and tax prep (GST/HST returns, T2125, T2 corporate GIFI, CCA schedules, T4A, CPP/CRA instalment estimates) in addition to US (Schedule C, 1099, quarterly estimates). CAD pricing and billing are supported.",
      url: "https://accountingqb.com/canada",
    },
    {
      ref: "brand:safety",
      text: "AccountingQB works only from the user's real QuickBooks data and never invents numbers; it keeps US and Canadian tax rules separate so figures are never from the wrong jurisdiction; every write is previewed before it commits and is reversible; with the local app the user's books never leave their computer.",
      url: "https://accountingqb.com/security",
    },
  ];
}

// A changelog release as a grounding source (latest if no version given).
export function changelogSource(version?: string): Source | null {
  const rel = version
    ? RELEASES.find((r) => r.version === version)
    : RELEASES[0];
  if (!rel) return null;
  return {
    ref: `changelog:${rel.version}`,
    text: `Release v${rel.version} (${rel.date}) — "${rel.title}". ${rel.summary} Highlights: ${rel.highlights.join("; ")}.`,
    url: "https://accountingqb.com/changelog",
  };
}

// Combine grounding for a generation request. `topic`/`facts` let the admin add
// real, specific material (e.g. a pasted tax-deadline note or a consented quote).
export function assembleSources(opts: {
  pillar: string;
  topic?: string;
  changelogVersion?: string;
  extraFacts?: Source[];
}): Source[] {
  const out: Source[] = [...brandFacts()];
  const cl = changelogSource(opts.changelogVersion);
  // Feature/use-case/build pillars benefit from the changelog; always safe to add.
  if (cl && ["feature", "use-case", "build-in-public"].includes(opts.pillar)) {
    out.push(cl);
  } else if (cl && opts.changelogVersion) {
    out.push(cl);
  }
  if (opts.topic && opts.topic.trim()) {
    out.push({ ref: "admin:topic", text: opts.topic.trim() });
  }
  if (opts.extraFacts) out.push(...opts.extraFacts);
  return out;
}
