import type { Source } from "./types";

// Anti-fabrication guard. The engine's whole credibility (and the Constitution)
// rests on never publishing a number the sources don't support. This flags
// numeric tokens that appear in generated copy but NOT in the grounding sources,
// so the pipeline can reject/flag the draft instead of shipping an invented stat.

// Ubiquitous numbers that are never "claims" — ignore to avoid false positives.
const BENIGN = new Set([
  "0",
  "1",
  "2",
  "3",
  "4",
  "5",
  "6",
  "7",
  "8",
  "9",
  "10",
  "12",
  "14", // 14-day trial (brand constant)
  "24",
  "100",
  "147", // our tool count (brand constant, always true)
  "2025",
  "2026",
  "2027",
]);

// Pull distinct numeric tokens (integers, decimals, with optional commas/%/$).
export function extractNumbers(text: string): string[] {
  const matches = text.match(/\d[\d,]*(?:\.\d+)?/g) || [];
  const norm = matches.map((m) => m.replace(/,/g, ""));
  return [...new Set(norm)];
}

/**
 * Numbers present in `text` but absent from the concatenated source material.
 * A non-empty result means the draft asserts a figure the sources don't back —
 * the caller should reject or route to manual review, never auto-publish.
 */
export function unsourcedNumbers(text: string, sources: Source[]): string[] {
  const haystack = sources
    .map((s) => s.text)
    .join(" ")
    .replace(/,/g, "");
  return extractNumbers(text).filter(
    (n) => !BENIGN.has(n) && !haystack.includes(n),
  );
}
