// Static, sourced US + CA tax-deadline calendar. This is the newsletter's
// "freshness" input (the pinned SDK has no web-search) and, being citable, it
// satisfies the guard's cited-source rail for the high-risk tax content. Dates
// are the STATUTORY dates; when one lands on a weekend/holiday the real due date
// shifts to the next business day — the copy says so rather than asserting a
// specific shifted date.

export interface TaxDeadline {
  jurisdiction: "US" | "CA";
  month: number; // 1-12
  day: number;
  label: string;
  url: string;
}

export const TAX_DEADLINES: TaxDeadline[] = [
  // --- US ---
  {
    jurisdiction: "US",
    month: 1,
    day: 15,
    label: "US Q4 estimated-tax payment (prior year)",
    url: "https://www.irs.gov/businesses/small-businesses-self-employed/estimated-taxes",
  },
  {
    jurisdiction: "US",
    month: 1,
    day: 31,
    label: "US: furnish W-2s and 1099-NEC to recipients; file 1099-NEC",
    url: "https://www.irs.gov/businesses/small-businesses-self-employed/information-returns",
  },
  {
    jurisdiction: "US",
    month: 4,
    day: 15,
    label: "US individual return + Q1 estimated-tax payment",
    url: "https://www.irs.gov/filing",
  },
  {
    jurisdiction: "US",
    month: 6,
    day: 15,
    label: "US Q2 estimated-tax payment",
    url: "https://www.irs.gov/businesses/small-businesses-self-employed/estimated-taxes",
  },
  {
    jurisdiction: "US",
    month: 9,
    day: 15,
    label: "US Q3 estimated-tax payment",
    url: "https://www.irs.gov/businesses/small-businesses-self-employed/estimated-taxes",
  },
  // --- Canada ---
  {
    jurisdiction: "CA",
    month: 2,
    day: 28,
    label: "Canada: furnish T4 / T4A slips and file with CRA",
    url: "https://www.canada.ca/en/revenue-agency/services/tax/businesses/topics/payroll/completing-filing-information-returns.html",
  },
  {
    jurisdiction: "CA",
    month: 3,
    day: 1,
    label: "Canada: RRSP contribution deadline (prior tax year)",
    url: "https://www.canada.ca/en/revenue-agency/services/tax/individuals/topics/rrsps-related-plans.html",
  },
  {
    jurisdiction: "CA",
    month: 3,
    day: 15,
    label: "Canada: first personal tax instalment due",
    url: "https://www.canada.ca/en/revenue-agency/services/tax/individuals/topics/about-your-tax-return/tax-return/making-payments-individuals/paying-your-income-tax-instalments.html",
  },
  {
    jurisdiction: "CA",
    month: 4,
    day: 30,
    label: "Canada individual return + balance owing due",
    url: "https://www.canada.ca/en/revenue-agency/services/tax/individuals/topics/about-your-tax-return/important-dates-individuals.html",
  },
  {
    jurisdiction: "CA",
    month: 6,
    day: 15,
    label: "Canada: self-employed return filing deadline",
    url: "https://www.canada.ca/en/revenue-agency/services/tax/individuals/topics/about-your-tax-return/important-dates-individuals.html",
  },
];

// Upcoming deadlines within `withinDays` of `now` (wraps the year end).
export function nextDeadlines(now: Date, withinDays = 45): TaxDeadline[] {
  const y = now.getUTCFullYear();
  const out: { d: TaxDeadline; when: number }[] = [];
  for (const d of TAX_DEADLINES) {
    for (const year of [y, y + 1]) {
      const when = Date.UTC(year, d.month - 1, d.day);
      const diff = (when - now.getTime()) / 86400000;
      if (diff >= 0 && diff <= withinDays) out.push({ d, when });
    }
  }
  return out.sort((a, b) => a.when - b.when).map((x) => x.d);
}
