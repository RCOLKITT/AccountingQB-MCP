import { describe, it, expect } from "vitest";
import { canAutopublish, allowKey } from "./gate";
import { unsourcedNumbers, extractNumbers } from "./guard";
import { pillarForDate, isHighRisk } from "./pillars";
import { buildSystemPrompt, buildUserPrompt } from "./generate";
import type { Source } from "./types";

const SRC: Source[] = [
  { ref: "a", text: "AccountingQB has 147 tools.", url: "https://x" },
];

describe("gate — autopilot decisions", () => {
  const base = {
    type: "linkedin" as const,
    pillar: "build-in-public",
    sources: SRC,
  };

  it("stays manual when autopilot is OFF (Phase 1 default)", () => {
    const d = canAutopublish(base, { autopilot: false, autopilot_allow: [] });
    expect(d.auto).toBe(false);
  });

  it("stays manual when the channel:pillar is not allow-listed", () => {
    const d = canAutopublish(base, { autopilot: true, autopilot_allow: [] });
    expect(d.auto).toBe(false);
  });

  it("auto-publishes an allow-listed low-risk item when autopilot is ON", () => {
    const d = canAutopublish(base, {
      autopilot: true,
      autopilot_allow: [allowKey("linkedin", "build-in-public")],
    });
    expect(d.auto).toBe(true);
  });

  it("HIGH-RISK rail: a tax item never auto-publishes without a cited source", () => {
    const uncited = {
      type: "article" as const,
      pillar: "tax",
      sources: [{ ref: "t", text: "2027 bracket note" }], // no url
    };
    const d = canAutopublish(uncited, {
      autopilot: true,
      autopilot_allow: [allowKey("article", "tax")], // even allow-listed
    });
    expect(d.auto).toBe(false);
    expect(d.reason).toMatch(/high-risk/i);
  });

  it("HIGH-RISK with a cited source may auto-publish if allow-listed", () => {
    const cited = {
      type: "article" as const,
      pillar: "tax",
      sources: [{ ref: "t", text: "note", url: "https://irs.gov" }],
    };
    const d = canAutopublish(cited, {
      autopilot: true,
      autopilot_allow: [allowKey("article", "tax")],
    });
    expect(d.auto).toBe(true);
  });

  it("tax and canada are high-risk; bookkeeping is not", () => {
    expect(isHighRisk("tax")).toBe(true);
    expect(isHighRisk("canada")).toBe(true);
    expect(isHighRisk("bookkeeping")).toBe(false);
    expect(isHighRisk("unknown-pillar")).toBe(true); // unknown → treated high-risk
  });
});

describe("guard — anti-fabrication", () => {
  it("flags a figure the sources don't support", () => {
    const out = "Customers save $4,200 a year with our 147 tools.";
    expect(unsourcedNumbers(out, SRC)).toEqual(["4200"]);
  });

  it("passes when every figure is sourced (147 is a brand constant)", () => {
    expect(unsourcedNumbers("We ship 147 tools.", SRC)).toEqual([]);
  });

  it("passes a figure present in the sources", () => {
    const s: Source[] = [{ ref: "p", text: "Business is $99/mo." }];
    expect(unsourcedNumbers("It's $99 a month.", s)).toEqual([]);
  });

  it("extractNumbers normalizes commas and dedupes", () => {
    expect(extractNumbers("1,000 and 1000 and 50%")).toEqual(["1000", "50"]);
  });
});

describe("pillar rotation", () => {
  it("is deterministic Monday→Sunday", () => {
    // 2026-12-07 is a Monday (UTC).
    expect(pillarForDate(new Date("2026-12-07T12:00:00Z"))).toBe("tax");
    expect(pillarForDate(new Date("2026-12-08T12:00:00Z"))).toBe("bookkeeping");
    expect(pillarForDate(new Date("2026-12-13T12:00:00Z"))).toBe(
      "customer-win",
    );
  });
});

describe("prompt builders", () => {
  it("user prompt contains only the provided source text", () => {
    const p = buildUserPrompt(SRC);
    expect(p).toContain("147 tools");
    expect(p).toContain("SOURCES");
  });

  it("system prompt carries the hard anti-fabrication + jurisdiction rules", () => {
    const sys = buildSystemPrompt("article", "tax");
    expect(sys).toMatch(/never invent|do not invent/i);
    expect(sys).toMatch(/jurisdiction/i);
    expect(sys).toMatch(/not tax or accounting advice|not.*advice/i);
  });
});
