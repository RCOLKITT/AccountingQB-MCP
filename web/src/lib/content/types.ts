// Shared types for the content engine (admin Content Studio).

export type ContentType = "article" | "email" | "linkedin" | "x";
export type ContentStatus =
  "draft" | "approved" | "scheduled" | "published" | "failed";

export const CONTENT_TYPES: ContentType[] = [
  "article",
  "email",
  "linkedin",
  "x",
];

// A real, grounding input the content is built from (anti-fabrication audit).
// `text` is what the model may use; `ref` names where it came from.
export interface Source {
  ref: string; // e.g. "changelog:3.32.0", "tax-ledger:FED_BRACKETS:2027", "metric:active_subs"
  text: string; // the real fact(s) the model is allowed to use
  url?: string; // optional citation
}

// Email body shape (matches CampaignContent in emails/templates/campaign.ts).
export interface EmailStructured {
  subject: string;
  preheader?: string;
  headline?: string;
  paragraphs: string[];
  bullets?: string[];
  ctaText?: string;
  ctaUrl?: string;
  signoff?: string;
}

// One generated channel variant (pre-persist).
export interface GeneratedVariant {
  type: ContentType;
  pillar: string;
  title?: string;
  slug?: string; // articles
  description?: string;
  body?: string; // article markdown / social text
  structured?: EmailStructured; // email only
  tags?: string[];
}

export interface ContentItem extends GeneratedVariant {
  id: string;
  status: ContentStatus;
  sources: Source[];
  group_id?: string | null;
  scheduled_for?: string | null;
  published_at?: string | null;
  channel_result?: Record<string, unknown> | null;
  created_by?: string | null;
  created_at: string;
  updated_at: string;
}
