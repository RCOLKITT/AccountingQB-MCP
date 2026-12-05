import { isHighRisk } from "./pillars";
import type { ContentType, Source } from "./types";

// The single approval gate. Phase 1 runs with autopilot OFF, so every item
// waits for a human. When the owner later flips autopilot ON (per channel+pillar
// allow-list), THIS function — and only this — decides what may auto-publish.
// Nothing else in the pipeline changes.

export interface ContentSettings {
  autopilot: boolean;
  autopilot_allow: string[]; // "type:pillar" entries, e.g. "linkedin:build-in-public"
}

export interface GateInput {
  type: ContentType;
  pillar: string;
  sources: Source[];
}

export interface GateDecision {
  auto: boolean; // may autopilot approve+publish without a human?
  reason: string;
}

export function allowKey(type: ContentType, pillar: string): string {
  return `${type}:${pillar}`;
}

/**
 * Decide whether autopilot may publish an item without human approval.
 * Rules (all must hold for `auto: true`):
 *  1. autopilot flag is ON,
 *  2. this exact `type:pillar` is on the allow-list (per-channel, per-pillar trust),
 *  3. HIGH-RISK rail: tax/jurisdiction/figure pillars additionally require at
 *     least one CITED source (a source with a url) — a sourced claim, not a
 *     guess. A high-risk item with no citation always waits for a human.
 */
export function canAutopublish(
  item: GateInput,
  settings: ContentSettings,
): GateDecision {
  if (!settings.autopilot) {
    return { auto: false, reason: "autopilot off — manual approval required" };
  }
  if (!settings.autopilot_allow.includes(allowKey(item.type, item.pillar))) {
    return {
      auto: false,
      reason: `${allowKey(item.type, item.pillar)} not on the autopilot allow-list`,
    };
  }
  if (isHighRisk(item.pillar)) {
    const cited = item.sources.some((s) => !!s.url);
    if (!cited) {
      return {
        auto: false,
        reason:
          "high-risk pillar without a cited source — manual review required",
      };
    }
  }
  return { auto: true, reason: "autopilot: allow-listed and sourced" };
}
