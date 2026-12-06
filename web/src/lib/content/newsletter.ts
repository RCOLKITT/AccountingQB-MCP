import { RELEASES } from "@/lib/changelog";
import { brandFacts } from "./sources";
import { generateVariant } from "./generate";
import { nextDeadlines } from "./tax-calendar";
import type { GeneratedVariant, Source } from "./types";

// Weekly newsletter generation. Grounds ONLY on internal, citable sources
// (recent changelog ships + the sourced tax calendar + brand facts), produces a
// long-form web issue (article) + a short email digest that links to it. Both
// run through the same anti-fabrication guard in generateVariant.

export function issueSlug(d: Date): string {
  return `newsletter-${d.toISOString().slice(0, 10)}`;
}

// Gather the real material for an issue dated `now`, covering ships since `since`.
export function assembleNewsletterSources(now: Date, since: Date): Source[] {
  const out: Source[] = [...brandFacts()];

  const recent = RELEASES.filter((r) => new Date(r.date) >= since).slice(0, 4);
  if (recent.length) {
    out.push({
      ref: "changelog:recent",
      text:
        "Recently shipped: " +
        recent
          .map((r) => `v${r.version} (${r.date}) ${r.title} — ${r.summary}`)
          .join(" | "),
      url: "https://accountingqb.com/changelog",
    });
  }

  for (const d of nextDeadlines(now, 45)) {
    out.push({
      ref: `deadline:${d.jurisdiction}:${d.month}-${d.day}`,
      text: `Upcoming deadline (${d.jurisdiction}): ${d.label} — statutory date ${d.month}/${d.day}. If it lands on a weekend or holiday the real due date shifts to the next business day.`,
      url: d.url,
    });
  }
  return out;
}

export interface NewsletterDraft {
  slug: string;
  sources: Source[];
  variants: GeneratedVariant[]; // [article, email]
  unsourced: Record<number, string[]>;
}

// Generate the paired web issue + email digest for the given issue date.
export async function generateNewsletter(
  now: Date,
  since: Date,
): Promise<NewsletterDraft> {
  const slug = issueSlug(now);
  const sources = assembleNewsletterSources(now, since);
  const issueUrl = `https://accountingqb.com/blog/${slug}`;

  const [article, email] = await Promise.all([
    generateVariant({ type: "article", pillar: "newsletter", sources }),
    generateVariant({ type: "email", pillar: "newsletter", sources }),
  ]);

  // Pin the article slug so the digest's CTA can link to it deterministically.
  article.variant.slug = slug;

  // The email is a DIGEST — its primary CTA links to the full web issue, so the
  // button text and URL must agree (override whatever the model chose).
  if (email.variant.structured) {
    email.variant.structured.ctaUrl = issueUrl;
    email.variant.structured.ctaText = "Read the full issue";
  }

  const unsourced: Record<number, string[]> = {};
  if (article.unsourced.length) unsourced[0] = article.unsourced;
  if (email.unsourced.length) unsourced[1] = email.unsourced;

  return {
    slug,
    sources,
    variants: [article.variant, email.variant],
    unsourced,
  };
}
