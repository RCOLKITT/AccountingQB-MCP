import Anthropic from "@anthropic-ai/sdk";
import { getPillar } from "./pillars";
import { unsourcedNumbers } from "./guard";
import type { ContentType, GeneratedVariant, Source } from "./types";

// Claude generator for the content engine. Mirrors the admin compose/draft
// pattern (Anthropic SDK, COMPOSE_MODEL default claude-opus-4-8). The model is
// shown ONLY the grounding sources and is told to cite-or-omit; the guard then
// flags any figure that slipped through unsourced.

const BRAND_VOICE =
  "Brand voice: clear, confident, practical, a little warm — never hypey, no exclamation-point overload, no manufactured urgency. Audience: small-business owners, bookkeepers, and CPAs (US and Canada).";

const HARD_RULES = `HARD RULES:
- Use ONLY facts contained in the SOURCES below. Do NOT invent statistics, figures, dates, customer names, or quotes.
- If you lack a fact, omit the claim — never guess a number.
- This is educational / workpaper guidance, NOT tax or accounting advice; never tell the reader what to file.
- Keep US and Canadian tax rules clearly separate; never mix jurisdictions.
- Describe only capabilities that the sources say exist.`;

function shapeFor(type: ContentType): string {
  switch (type) {
    case "article":
      return `Return ONLY a JSON object: {
  "title": "specific, <70 chars",
  "slug": "kebab-case-url-slug",
  "description": "meta description, <155 chars",
  "body": "the article in Markdown (## headings, short paragraphs, a list where useful). 400-900 words. End with a soft line pointing to accountingqb.com. Include a one-line 'Educational information, not tax advice.' note.",
  "tags": ["2-5 lowercase tags"]
}`;
    case "email":
      return `Return ONLY a JSON object: {
  "subject": "<60 chars, no emoji",
  "preheader": "<100 chars",
  "headline": "short in-email H1",
  "paragraphs": ["2-4 short paragraphs"],
  "bullets": ["0-4 optional benefit bullets"],
  "ctaText": "short button label",
  "ctaUrl": "https://accountingqb.com relevant path",
  "signoff": "— Ryan, AccountingQB"
}
Do not include an unsubscribe line — the system adds a compliant footer.`;
    case "linkedin":
      return `Return ONLY a JSON object: {
  "body": "a LinkedIn post, 600-1100 chars, 1-2 short line-broken paragraphs, professional, 2-4 relevant hashtags at the end",
  "tags": ["2-4 hashtags without the # sign"]
}`;
    case "x":
      return `Return ONLY a JSON object: {
  "body": "a single post, 280 characters MAX including spaces, punchy, 0-2 hashtags",
  "tags": ["0-2 hashtags without the # sign"]
}`;
  }
}

export function buildSystemPrompt(type: ContentType, pillarId: string): string {
  const pillar = getPillar(pillarId);
  return `You write marketing/educational content for AccountingQB, software that connects QuickBooks Online to Claude (147 tools; US & Canadian tax-prep workpapers; runs locally or via a zero-retention connector).
${BRAND_VOICE}
Content pillar: ${pillar?.label ?? pillarId} — ${pillar?.brief ?? ""}
You are producing a ${type.toUpperCase()}.
${HARD_RULES}
${shapeFor(type)}`;
}

export function buildUserPrompt(sources: Source[]): string {
  const lines = sources.map((s, i) => `[${i + 1}] (${s.ref}) ${s.text}`);
  return `SOURCES (the only facts you may use):\n${lines.join("\n")}`;
}

function parseJson<T>(text: string): T | null {
  const cleaned = text
    .replace(/^```(?:json)?/i, "")
    .replace(/```$/i, "")
    .trim();
  try {
    return JSON.parse(cleaned) as T;
  } catch {
    return null;
  }
}

export interface GenResult {
  variant: GeneratedVariant;
  unsourced: string[]; // figures not backed by sources (empty = clean)
  raw: string;
}

// Generate one channel variant. The Anthropic call is the only side effect;
// prompt building + parsing + guarding are pure and unit-tested.
export async function generateVariant(opts: {
  type: ContentType;
  pillar: string;
  sources: Source[];
}): Promise<GenResult> {
  const { type, pillar, sources } = opts;
  const anthropic = new Anthropic({ apiKey: process.env.ANTHROPIC_API_KEY });
  const response = await anthropic.messages.create({
    model: process.env.COMPOSE_MODEL || "claude-opus-4-8",
    max_tokens: 2048,
    system: buildSystemPrompt(type, pillar),
    messages: [{ role: "user", content: buildUserPrompt(sources) }],
  });
  const raw =
    response.content[0]?.type === "text" ? response.content[0].text : "";
  const parsed = parseJson<Record<string, unknown>>(raw) || {};

  const variant: GeneratedVariant = { type, pillar };
  if (type === "email") {
    variant.structured = {
      subject: String(parsed.subject || ""),
      preheader: parsed.preheader ? String(parsed.preheader) : undefined,
      headline: parsed.headline ? String(parsed.headline) : undefined,
      paragraphs: Array.isArray(parsed.paragraphs)
        ? (parsed.paragraphs as string[])
        : [],
      bullets: Array.isArray(parsed.bullets)
        ? (parsed.bullets as string[])
        : undefined,
      ctaText: parsed.ctaText ? String(parsed.ctaText) : undefined,
      ctaUrl: parsed.ctaUrl ? String(parsed.ctaUrl) : undefined,
      signoff: parsed.signoff ? String(parsed.signoff) : "— Ryan, AccountingQB",
    };
    variant.title = variant.structured.subject;
  } else {
    variant.title = parsed.title ? String(parsed.title) : undefined;
    variant.slug = parsed.slug ? String(parsed.slug) : undefined;
    variant.description = parsed.description
      ? String(parsed.description)
      : undefined;
    variant.body = parsed.body ? String(parsed.body) : raw;
    variant.tags = Array.isArray(parsed.tags)
      ? (parsed.tags as string[])
      : undefined;
  }

  // Guard every bit of generated prose against the sources.
  const prose = [
    variant.title,
    variant.description,
    variant.body,
    ...(variant.structured?.paragraphs || []),
    ...(variant.structured?.bullets || []),
    variant.structured?.subject,
    variant.structured?.headline,
  ]
    .filter(Boolean)
    .join(" ");
  const unsourced = unsourcedNumbers(prose, sources);

  return { variant, unsourced, raw };
}
