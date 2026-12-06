import { describe, it, expect } from "vitest";
import { nextDeadlines } from "./tax-calendar";
import { mergeAudience } from "./audience";

describe("tax-calendar — nextDeadlines", () => {
  it("returns upcoming deadlines within the window, soonest first", () => {
    // Jan 5 → Q4 estimated (Jan 15) and 1099/W-2 (Jan 31) are within 45 days.
    const r = nextDeadlines(new Date("2027-01-05T00:00:00Z"), 45);
    expect(r.length).toBeGreaterThanOrEqual(2);
    expect(r[0].label).toMatch(/Q4 estimated/);
    expect(r.some((d) => d.month === 1 && d.day === 31)).toBe(true);
  });

  it("wraps the year end (Dec → Jan)", () => {
    const r = nextDeadlines(new Date("2026-12-20T00:00:00Z"), 45);
    expect(r.some((d) => d.month === 1)).toBe(true); // next Jan deadlines surface
  });

  it("excludes deadlines outside the window", () => {
    // Early March → the April 15 US deadline is >45 days out.
    const r = nextDeadlines(new Date("2027-03-01T00:00:00Z"), 20);
    expect(r.every((d) => !(d.month === 4 && d.day === 15))).toBe(true);
  });
});

describe("mergeAudience", () => {
  it("unions licenses + subscribers, de-dupes, and drops suppressed", () => {
    const out = mergeAudience(
      ["A@example.com", "b@example.com"],
      ["B@example.com", "c@example.com"], // B dupes license b (case-insensitive)
      new Set(["c@example.com"]), // c is suppressed
    );
    expect(out).toEqual(["a@example.com", "b@example.com"]);
  });

  it("ignores blanks and whitespace", () => {
    expect(mergeAudience([" ", "", "  d@example.com "], [], new Set())).toEqual(
      ["d@example.com"],
    );
  });

  it("returns empty for no input", () => {
    expect(mergeAudience([], [], new Set())).toEqual([]);
  });
});
