"""accountingqb.tax_tables — the tax-data registry (L2 grounding layer).

Every jurisdiction-specific tax value the server ships lives here, with
provenance in TABLES and full history in tax_ledger.jsonl (L4 — append-only,
hash-chained). No value ships without a ledger row; deterministic policy
rules in tests/test_tax_data_policy.py (L3) gate every commit. A scheduled
research agent (L1) may PROPOSE changes via draft PR but never merges.
Constitution: "Every Encoded Rate Has a Source and a Review Date."
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re

TAX_DATA_VERSION = "2026.13"  # bumped by every approved rates PR
TAX_DATA_VERIFIED = "2026-12-01"  # newest per-table verification date (L3-enforced)


class TaxDataError(ValueError):
    """A requested tax value is unavailable for the year. The message is
    user-facing and safe to return directly from a tool."""


# =========================================================================
# US federal — quarterly estimator (moved from qb_estimate_quarterly_tax)
# =========================================================================

# Social Security wage base (OASDI cap). SSA COLA announcements.
# 2027: SSA announcement 2026-10-14 (3.6% COLA).
_SS_WAGE_BASE = {2025: 176_100, 2026: 184_500, 2027: 192_300}

# Federal bracket thresholds per Rev. Proc. 2024-40 (2025),
# Rev. Proc. 2025-32 (2026, post-OBBBA), and Rev. Proc. 2026-35 (2027).
# Review annually.
_FED_BRACKETS = {
    2025: {
        "single": [11_925, 48_475, 103_350, 197_300, 250_525, 626_350],
        "married_joint": [23_850, 96_950, 206_700, 394_600, 501_050, 752_600],
        "std_single": 15_750,
        "std_married": 31_500,  # OBBBA amounts
    },
    2026: {
        "single": [12_400, 50_400, 105_700, 201_775, 256_225, 640_600],
        "married_joint": [24_800, 100_800, 211_400, 403_550, 512_450, 768_700],
        "std_single": 16_100,
        "std_married": 32_200,
    },
    2027: {  # Rev. Proc. 2026-35
        "single": [12_800, 52_025, 109_125, 208_325, 264_550, 661_375],
        "married_joint": [25_600, 104_050, 218_250, 416_650, 529_100, 793_650],
        "std_single": 16_600,
        "std_married": 33_200,
    },
}
_RATES = [0.10, 0.12, 0.22, 0.24, 0.32, 0.35, 0.37]

# Self-employment tax formula (IRC 1401/1402, stable statute)
_SE_NET_EARNINGS_FACTOR = 0.9235
_SE_SS_RATE = 0.124
_SE_MEDICARE_RATE = 0.029

# =========================================================================
# US federal — depreciation (moved from qb_vehicle_depreciation_calculator)
# =========================================================================

# TCJA bonus phase-down: applies ONLY to property acquired on/before
# Jan 19, 2025 (OBBBA made 100% permanent for later acquisitions).
# Statutory terminal value 0.0 for 2027+ (see TABLES terminal_value).
_TCJA_PHASE_DOWN = {2023: 0.80, 2024: 0.60, 2025: 0.40, 2026: 0.20}

# Heavy SUV (GVWR 6,001-14,000 lbs) Section 179 cap. Rev. Proc. annual.
_SUV_179_CAP = {2025: 31_300.0, 2026: 32_000.0, 2027: 33_100.0}

# §280F luxury-auto caps (Rev. Proc. 2025-16 for 2025; 2026-15 for 2026)
_280F_LIMITS = {
    2025: {1: 20_200, 2: 19_600, 3: 11_800, 4: 7_060, "no_bonus_1": 12_200},
    2026: {1: 20_300, 2: 19_800, 3: 11_900, 4: 7_160, "no_bonus_1": 12_300},
}

# MACRS 5-year property (200% DB, half-year convention; Pub. 946)
_MACRS_5YR = [0.20, 0.32, 0.192, 0.1152, 0.1152, 0.0576]

# Section 179 general limits (OBBBA base $2.5M/$4M from 2025, indexed)
_SEC_179_LIMITS = {
    2025: {"limit": 2_500_000, "phaseout": 4_000_000},
    2026: {"limit": 2_560_000, "phaseout": 4_090_000},
    2027: {"limit": 2_640_000, "phaseout": 4_230_000},
}

# §195 startup costs (stable statute)
_SEC_195 = {"immediate": 5_000.0, "phaseout_start": 50_000.0, "months": 180}

# Home office simplified method (Rev. Proc. 2013-13, stable)
_HOME_OFFICE_SIMPLIFIED = {"rate_per_sqft": 5.0, "max_sqft": 300}

# IRS standard business mileage, cents/mile. 2026 is split: Notice 2026-10
# set 72.5c for Jan 1–Jun 30; Announcement 2026-11 (IRB 2026-29, Jul 13, 2026)
# raised it to 76.0c effective Jul 1 due to fuel-price increases. Table stores
# the currently applicable rate (76.0c) for mid-year onward planning; tools
# should note the H1 rate when computing full-year mileage costs.
_STD_MILEAGE_CENTS = {2025: 70.0, 2026: 76.0}

# Retirement plan limits (IRS COLA announcements). sep_max is the §415(c)(1)(A)
# defined-contribution annual-additions limit; solo_401k_deferral is the §402(g)
# elective deferral. 2027 per Notice 2026-66.
_RETIREMENT_LIMITS = {
    2025: {"sep_max": 70_000, "solo_401k_deferral": 23_500},
    2026: {"sep_max": 72_000, "solo_401k_deferral": 24_500},
    2027: {"sep_max": 75_000, "solo_401k_deferral": 25_500},
}

# 1099-NEC/MISC reporting threshold per payee (OBBBA: $2,000 for payments
# made on/after Jan 1 2026, inflation-indexed after; $600 before)
_1099_NEC_THRESHOLD = {2025: 600.0, 2026: 2_000.0}

# 1099-MISC box 2 (royalties) reports at $10 — IRC §6050N, a DIFFERENT statute
# from the §6041 general threshold; OBBBA §70433 did not amend §6050N.
_1099_ROYALTY_THRESHOLD = {2025: 10.0, 2026: 10.0}


# =========================================================================
# US state income tax (moved from module level)
# =========================================================================

# APPROXIMATE state income tax on pass-through/self-employment income, for
# quarterly planning only. (rate, kind): kind "none" = no tax on earned
# income, "flat" = statutory flat rate, "progressive_approx" = rough
# effective rate for a bracketed state. 2026 tax-year values — review
# annually (several flat states step their rate down each January).
# Source: Tax Foundation, "2026 State Income Tax Rates and Brackets".
_US_STATE_TAX = {
    "TX": (0.0, "none"),
    "FL": (0.0, "none"),
    "WA": (0.0, "none"),
    "NV": (0.0, "none"),
    "TN": (0.0, "none"),
    "SD": (0.0, "none"),
    "WY": (0.0, "none"),
    "AK": (0.0, "none"),
    "NH": (
        0.0,
        "none",
    ),  # no tax on earned income (interest/dividends tax repealed 2025)
    "AZ": (0.025, "flat"),
    "CO": (0.044, "flat"),
    "GA": (0.0499, "flat"),  # HB 463 signed 2026-05-11; 4.99% retroactive Jan 1, 2026
    "ID": (0.053, "flat"),
    "IL": (0.0495, "flat"),
    "IN": (0.0295, "flat"),  # 2.95% flat effective Jan 1, 2026 (was 3.0%)
    "IA": (0.038, "flat"),
    "KY": (0.035, "flat"),  # 3.5% flat effective Jan 1, 2026 (was 4.0%)
    "LA": (0.03, "flat"),  # 3.0% flat since Jan 1, 2025 (Constitutional Amendment 2)
    "MA": (0.05, "flat"),
    "MI": (0.0425, "flat"),
    "MS": (0.04, "flat"),  # 4.0% flat effective Jan 1, 2026 (was 4.4%)
    "NC": (0.0399, "flat"),  # 3.99% flat effective Jan 1, 2026 (was 4.25%)
    "OH": (0.0275, "flat"),  # 2.75% flat effective Jan 1, 2026 (was progressive ~3.5%)
    "PA": (0.0307, "flat"),
    "UT": (0.045, "flat"),
    "AL": (0.05, "progressive_approx"),
    "AR": (0.039, "progressive_approx"),
    "CA": (0.093, "progressive_approx"),
    "CT": (0.055, "progressive_approx"),
    "DE": (0.055, "progressive_approx"),
    "DC": (0.065, "progressive_approx"),
    "HI": (0.079, "progressive_approx"),
    "KS": (0.0558, "progressive_approx"),
    "MD": (0.0475, "progressive_approx"),
    "ME": (0.0715, "progressive_approx"),
    "MN": (0.0785, "progressive_approx"),
    "MO": (0.047, "progressive_approx"),
    "MT": (
        0.0565,
        "progressive_approx",
    ),  # top rate 5.65% effective Jan 1, 2026 (was 5.9%)
    "ND": (0.025, "progressive_approx"),
    "NE": (
        0.0455,
        "progressive_approx",
    ),  # top rate 4.55% effective Jan 1, 2026 (was 5.2%)
    "NJ": (0.0637, "progressive_approx"),
    "NM": (0.049, "progressive_approx"),
    "NY": (0.065, "progressive_approx"),
    "OK": (
        0.045,
        "progressive_approx",
    ),  # top rate 4.5% effective Jan 1, 2026 (was 4.75%)
    "OR": (0.0875, "progressive_approx"),
    "RI": (0.0475, "progressive_approx"),
    "SC": (0.062, "progressive_approx"),
    "VA": (0.0575, "progressive_approx"),
    "VT": (0.066, "progressive_approx"),
    "WI": (0.053, "progressive_approx"),
    "WV": (
        0.0458,
        "progressive_approx",
    ),  # all rates reduced; top 4.58% effective Jan 1, 2026 (was 4.82%)
}

# Economic-nexus thresholds for STATE SALES TAX (post-Wayfair). Per state:
#   sales = gross/retail sales-dollar threshold; txns = transaction-count
#   threshold or None (many states dropped it in 2023-26); basis = "or" (either
#   trips nexus) | "and" (both required) | "only" (sales only). The measurement
#   window varies by state (prior/current calendar year or trailing 12 months) —
#   this is a SCREENING indicator; verify the exact window per state. NH/OR/MT/DE
#   have NO sales tax; AK has no *state* sales tax but local jurisdictions adopt
#   economic nexus ($100k) via the ARSSTC. Source: Sales Tax Institute Economic
#   Nexus State Guide (chart as of 2026-05-04), cross-checked to state DOR pages.
_US_SALES_TAX_NEXUS = {
    "AL": {"sales": 250_000, "txns": None, "basis": "only"},
    "AK": {"sales": 100_000, "txns": None, "basis": "only"},  # local only (ARSSTC)
    "AZ": {"sales": 100_000, "txns": None, "basis": "only"},
    "AR": {"sales": 100_000, "txns": 200, "basis": "or"},
    "CA": {"sales": 500_000, "txns": None, "basis": "only"},
    "CO": {"sales": 100_000, "txns": None, "basis": "only"},
    "CT": {"sales": 100_000, "txns": 200, "basis": "and"},
    "DC": {"sales": 100_000, "txns": 200, "basis": "or"},
    "FL": {"sales": 100_000, "txns": None, "basis": "only"},
    "GA": {"sales": 100_000, "txns": 200, "basis": "or"},
    "HI": {"sales": 100_000, "txns": 200, "basis": "or"},
    "ID": {"sales": 100_000, "txns": None, "basis": "only"},
    "IL": {"sales": 100_000, "txns": None, "basis": "only"},  # txns removed 2026-01-01
    "IN": {"sales": 100_000, "txns": None, "basis": "only"},
    "IA": {"sales": 100_000, "txns": None, "basis": "only"},
    "KS": {"sales": 100_000, "txns": None, "basis": "only"},
    "KY": {"sales": 100_000, "txns": None, "basis": "only"},  # txns removed 2026-08-01
    "LA": {"sales": 100_000, "txns": None, "basis": "only"},
    "ME": {"sales": 100_000, "txns": None, "basis": "only"},
    "MD": {"sales": 100_000, "txns": 200, "basis": "or"},
    "MA": {"sales": 100_000, "txns": None, "basis": "only"},
    "MI": {"sales": 100_000, "txns": 200, "basis": "or"},
    "MN": {"sales": 100_000, "txns": 200, "basis": "or"},
    "MS": {"sales": 250_000, "txns": None, "basis": "only"},
    "MO": {"sales": 100_000, "txns": None, "basis": "only"},
    "NE": {"sales": 100_000, "txns": 200, "basis": "or"},
    "NV": {"sales": 100_000, "txns": 200, "basis": "or"},
    "NJ": {"sales": 100_000, "txns": 200, "basis": "or"},
    "NM": {"sales": 100_000, "txns": None, "basis": "only"},
    "NY": {"sales": 500_000, "txns": 100, "basis": "and"},
    "NC": {"sales": 100_000, "txns": None, "basis": "only"},  # txns removed 2024-07-01
    "ND": {"sales": 100_000, "txns": None, "basis": "only"},
    "OH": {"sales": 100_000, "txns": 200, "basis": "or"},
    "OK": {"sales": 100_000, "txns": None, "basis": "only"},
    "PA": {"sales": 100_000, "txns": None, "basis": "only"},
    "RI": {"sales": 100_000, "txns": 200, "basis": "or"},
    "SC": {"sales": 100_000, "txns": None, "basis": "only"},
    "SD": {"sales": 100_000, "txns": None, "basis": "only"},  # txns removed 2023-07-01
    "TN": {"sales": 100_000, "txns": None, "basis": "only"},
    "TX": {"sales": 500_000, "txns": None, "basis": "only"},
    "UT": {"sales": 100_000, "txns": None, "basis": "only"},  # txns removed 2025-07-01
    "VT": {"sales": 100_000, "txns": 200, "basis": "or"},
    "VA": {"sales": 100_000, "txns": 200, "basis": "or"},
    "WA": {"sales": 100_000, "txns": None, "basis": "only"},
    "WV": {"sales": 100_000, "txns": 200, "basis": "or"},
    "WI": {"sales": 100_000, "txns": None, "basis": "only"},
    "WY": {"sales": 100_000, "txns": None, "basis": "only"},  # txns removed 2024-07-01
}
_NO_SALES_TAX_STATES = ("DE", "MT", "NH", "OR")  # AK: no state tax, local nexus applies


# =========================================================================
# Canada (moved from module level)
# =========================================================================

_GST_QUICK_METHOD_LIMIT = 400_000.0  # taxable supplies (tax incl.), prior 4 quarters
_GST_QUICK_METHOD_CREDIT_BASE = 30_000.0  # 1% credit on first $30k of supplies
_MEALS_ITC_FACTOR = 0.5  # ITA s.67.1 — 50% of GST/HST on meals claimable

_GST_WORKPAPER_FOOTER = (
    "This is a workpaper, not a filing. Verify against QuickBooks' "
    "Sales Tax Centre before filing with CRA."
)

# Provincial sales-tax regimes — rates in effect 2026. Review annually
# (CRA "GST/HST rates" table; NS dropped 15% -> 14% effective Apr 1, 2025).
# HST provinces file one GST34 with CRA; GST+PST/QST provinces file the
# provincial tax separately (QC files GST *and* QST with Revenu Québec).
_CA_SALES_TAX_REGIME = {
    "ON": {"regime": "HST", "hst": 0.13},
    "NB": {"regime": "HST", "hst": 0.15},
    "NL": {"regime": "HST", "hst": 0.15},
    "PE": {"regime": "HST", "hst": 0.15},
    "NS": {"regime": "HST", "hst": 0.14},
    "BC": {
        "regime": "GST_PST",
        "gst": 0.05,
        "pst": 0.07,
        "pst_name": "PST",
        "pst_agency": "BC Ministry of Finance",
    },
    "SK": {
        "regime": "GST_PST",
        "gst": 0.05,
        "pst": 0.06,
        "pst_name": "PST",
        "pst_agency": "Saskatchewan Ministry of Finance",
    },
    "MB": {
        "regime": "GST_PST",
        "gst": 0.05,
        "pst": 0.07,
        "pst_name": "RST",
        "pst_agency": "Manitoba Finance",
    },
    "QC": {
        "regime": "GST_QST",
        "gst": 0.05,
        "pst": 0.09975,
        "pst_name": "QST",
        "pst_agency": "Revenu Québec",
    },
    "AB": {"regime": "GST_ONLY", "gst": 0.05},
    "YT": {"regime": "GST_ONLY", "gst": 0.05},
    "NT": {"regime": "GST_ONLY", "gst": 0.05},
    "NU": {"regime": "GST_ONLY", "gst": 0.05},
}

# Keywords identifying provincial (non-GST34) tax agencies in TaxAgency
# DisplayNames, matched lowercased. " pst"/" qst"/" rst" keep the leading
# space so agency names like "BC PST" match without hitting substrings.
_CA_PROVINCIAL_AGENCY_HINTS = (
    "revenu québec",
    "revenu quebec",
    "ministère du revenu",
    "ministry of finance",
    "minister of finance",
    "manitoba finance",
    " pst",
    " qst",
    " rst",
)


def _ca_regime(prov: str) -> dict | None:
    return _CA_SALES_TAX_REGIME.get((prov or "").strip().upper())


def _ca_regime_describe(prov: str) -> str:
    """One-line description of a province's sales-tax regime, or ""."""
    r = _ca_regime(prov)
    if not r:
        return ""
    if r["regime"] == "HST":
        return f"{prov} — HST {r['hst'] * 100:g}% (single CRA GST34 filing)"
    if r["regime"] in ("GST_PST", "GST_QST"):
        return (
            f"{prov} — GST {r['gst'] * 100:g}% + {r['pst_name']} "
            f"{r['pst'] * 100:g}% ({r['pst_name']} filed separately with "
            f"{r['pst_agency']})"
        )
    return f"{prov} — GST {r['gst'] * 100:g}% only (no provincial sales tax)"


def _ca_agency_is_provincial(display_name: str) -> bool:
    name = f" {(display_name or '').lower()}"
    return any(hint in name for hint in _CA_PROVINCIAL_AGENCY_HINTS)


# (The former _T2125_LINE_MAP keyword table was folded into the canonical
# taxonomy below: subtype mappings in _ACCOUNT_TAXONOMY, the CA name fallback in
# _NAME_FALLBACK_CA, and the line catalog in _T2125_CATALOG.)

# ===================================================================
# CANONICAL ACCOUNT-CLASSIFICATION TAXONOMY (US Schedule C + CA T2125)
# ===================================================================
# Keyed on the QuickBooks AccountSubType enum — authoritative, stable, and
# locale-independent — so classification does not depend on free-text account
# names. Each entry names the destination line per jurisdiction; a line of
# None means "no mapping for that jurisdiction" (falls through to the name
# rules), and the special US line "NONDED" marks a book expense that is NOT
# deductible on Schedule C (e.g. entertainment, IRC §274(a)). Names remain a
# fallback for accounts with a blank/custom subtype (see _NAME_FALLBACK_*).

_ACCOUNT_TAXONOMY = {
    # Keys per subtype: "us" = Schedule C line, "ca" = T2125/GIFI line,
    # "us_1120s" = Form 1120-S line (page-1 number; "Kn" = separately-stated
    # Schedule K item; "20_meals" = the 50%-limited meals slice of line 20).
    # 1120-S numbers verified against the current IRS i1120s instructions
    # (2022 renumbering: §179D at line 19, Other deductions 20, ordinary 22).
    # --- Income (AccountType Income) --------------------------------
    "SalesOfProductIncome": {
        "us": "1",
        "ca": "8000",
        "us_1120s": "1a",
        "us_1065": "1a",
    },
    "ServiceFeeIncome": {"us": "1", "ca": "8000", "us_1120s": "1a", "us_1065": "1a"},
    "OtherPrimaryIncome": {"us": "1", "ca": "8000", "us_1120s": "1a", "us_1065": "1a"},
    "UnappliedCashPaymentIncome": {
        "us": "1",
        "ca": "8000",
        "us_1120s": "1a",
        "us_1065": "1a",
    },
    "DiscountsRefundsGiven": {
        "us": "2",
        "ca": "8000a",
        "us_1120s": "1b",
        "us_1065": "1b",
    },  # returns & allowances
    # --- Other Income: separately stated on an 1120-S (Sch K), NOT page 1 ---
    "InterestEarned": {"us": "6", "ca": "8230", "us_1120s": "K4", "us_1065": "K5"},
    "DividendIncome": {"us": "6", "ca": "8230", "us_1120s": "K5a", "us_1065": "K6a"},
    "TaxExemptInterest": {
        "us": "6",
        "ca": "8230",
        "us_1120s": "K16a",
        "us_1065": "K18a",
    },
    "OtherMiscellaneousIncome": {
        "us": "6",
        "ca": "8230",
        "us_1120s": "5",
        "us_1065": "7",
    },
    # --- Cost of goods sold (QBO Cost of Goods Sold subtypes) --------
    # 1120-S line 2 (Form 1125-A, summarized). No "us"/"ca" keys on purpose:
    # Schedule C / T2125 classification is intentionally unchanged (these
    # subtypes fall through to the name fallback exactly as before).
    "SuppliesMaterialsCogs": {"us_1120s": "2", "us_1065": "2"},
    "CostOfLaborCos": {"us_1120s": "2", "us_1065": "2"},
    "EquipmentRentalCos": {"us_1120s": "2", "us_1065": "2"},
    "ShippingFreightDeliveryCos": {"us_1120s": "2", "us_1065": "2"},
    "OtherCostsOfServiceCos": {"us_1120s": "2", "us_1065": "2"},
    # --- Expenses (AccountType Expense) -----------------------------
    "AdvertisingPromotional": {
        "us": "8",
        "ca": "8521",
        "us_1120s": "16",
        "us_1065": "21",
    },
    "Auto": {"us": "9", "ca": "9281", "us_1120s": "20", "us_1065": "21"},
    "CommissionsAndFees": {"us": "10", "ca": "9270", "us_1120s": "20", "us_1065": "21"},
    "PayrollExpenses": {"us": "26", "ca": "9060", "us_1120s": "8", "us_1065": "9"},
    "PayrollWageExpenses": {"us_1120s": "8", "us_1065": "9"},
    "PayrollTaxExpenses": {
        "us_1120s": "12",
        "us_1065": "14",
    },  # employer share → taxes & licenses
    "TaxesPaid": {"us_1120s": "12", "us_1065": "14"},
    "Insurance": {"us": "15", "ca": "8690", "us_1120s": "20", "us_1065": "21"},
    "InterestPaid": {"us": "16b", "ca": "8710", "us_1120s": "13", "us_1065": "15"},
    "FinanceCosts": {"us": "16b", "ca": "8710", "us_1120s": "13", "us_1065": "15"},
    "BankCharges": {"us": "27a", "ca": "8710", "us_1120s": "20", "us_1065": "21"},
    "BadDebts": {"us": "27a", "ca": "8590", "us_1120s": "10", "us_1065": "12"},
    "LegalProfessionalFees": {
        "us": "17",
        "ca": "8860",
        "us_1120s": "20",
        "us_1065": "21",
    },
    "OfficeExpenses": {"us": "18", "ca": "8810", "us_1120s": "20", "us_1065": "21"},
    "OfficeGeneralAdministrativeExpenses": {
        "us": "18",
        "ca": "8810",
        "us_1120s": "20",
        "us_1065": "21",
    },
    "DuesSubscriptions": {"us": "27a", "ca": "8760", "us_1120s": "20", "us_1065": "21"},
    "SuppliesMaterials": {"us": "22", "ca": "8811", "us_1120s": "20", "us_1065": "21"},
    "RentOrLeaseOfBuildings": {
        "us": "20b",
        "ca": "8910",
        "us_1120s": "11",
        "us_1065": "13",
    },
    "EquipmentRental": {"us": "20a", "ca": "8910", "us_1120s": "11", "us_1065": "13"},
    "RepairMaintenance": {"us": "21", "ca": "8960", "us_1120s": "9", "us_1065": "11"},
    "Travel": {"us": "24a", "ca": "9200", "us_1120s": "20", "us_1065": "21"},
    "TravelMeals": {
        "us": "24b",
        "ca": "8523",
        "us_1120s": "20_meals",
        "us_1065": "21_meals",
    },
    "PromotionalMeals": {
        "us": "24b",
        "ca": "8523",
        "us_1120s": "20_meals",
        "us_1065": "21_meals",
    },
    "EntertainmentMeals": {
        "us": "24b",
        "ca": "8523",
        "us_1120s": "20_meals",
        "us_1065": "21_meals",
    },
    "Entertainment": {
        "us": "NONDED_274",
        "ca": "8523",
        "us_1120s": "NONDED_274",  # entity-level nondeductible → Sch K item 16c
        "us_1065": "NONDED_274",  # 1065: Sch K item 18c
    },  # §274: not deductible (US)
    "CharitableContributions": {
        "us": "NONDED_170",
        "ca": "NONDED",
        # S-corp difference: charitable is NOT nondeductible at the entity —
        # it's a separately-stated Sch K item that flows to shareholders (12a).
        "us_1120s": "K12a",
        "us_1065": "K13a",  # partnership: separately stated, flows to partners
    },  # sole-prop: Sch A / T1, not the business
    "Utilities": {"us": "25", "ca": "9220", "us_1120s": "20", "us_1065": "21"},
    "ShippingFreightDelivery": {
        "us": "27a",
        "ca": "9275",
        "us_1120s": "20",
        "us_1065": "21",
    },
    "OtherMiscellaneousServiceCost": {
        "us": "27a",
        "ca": "9270",
        "us_1120s": "20",
        "us_1065": "21",
    },
    "OtherBusinessExpenses": {
        "us": "27a",
        "ca": "9270",
        "us_1120s": "20",
        "us_1065": "21",
    },
}

# Authoritative line catalog per jurisdiction: the canonical ID + citation.
# The optional US "mef" slot is reserved for a later, verified population of
# IRS MeF XML element names (left None until each is checked against the
# schema). The taxonomy may only target lines that exist here (gate-enforced).
_IRS_SCHED_C = "https://www.irs.gov/instructions/i1040sc"
_CRA_T2125 = "https://www.canada.ca/en/revenue-agency/services/forms-publications/forms/t2125.html"

_SCHEDULE_C_CATALOG = {
    "1": {"desc": "Gross receipts or sales", "mef": None},
    "2": {"desc": "Returns and allowances", "mef": None},
    "6": {"desc": "Other income", "mef": None},
    "8": {"desc": "Advertising", "mef": None},
    "9": {"desc": "Car and truck expenses", "mef": None},
    "10": {"desc": "Commissions and fees", "mef": None},
    "11": {"desc": "Contract labor", "mef": None},
    "12": {"desc": "Depletion", "mef": None},
    "13": {"desc": "Depreciation and section 179", "mef": None},
    "14": {"desc": "Employee benefit programs", "mef": None},
    "15": {"desc": "Insurance (other than health)", "mef": None},
    "16a": {"desc": "Mortgage interest", "mef": None},
    "16b": {"desc": "Other interest", "mef": None},
    "17": {"desc": "Legal and professional services", "mef": None},
    "18": {"desc": "Office expense", "mef": None},
    "19": {"desc": "Pension and profit-sharing plans", "mef": None},
    "20a": {"desc": "Rent or lease (vehicles, machinery, equipment)", "mef": None},
    "20b": {"desc": "Rent or lease (other business property)", "mef": None},
    "21": {"desc": "Repairs and maintenance", "mef": None},
    "22": {"desc": "Supplies", "mef": None},
    "23": {"desc": "Taxes and licenses", "mef": None},
    "24a": {"desc": "Travel", "mef": None},
    "24b": {"desc": "Deductible meals", "mef": None},
    "25": {"desc": "Utilities", "mef": None},
    "26": {"desc": "Wages", "mef": None},
    "27a": {"desc": "Other expenses", "mef": None},
    "NONDED_274": {
        "desc": "Entertainment — not deductible on Schedule C (IRC §274(a))",
        "mef": None,
    },
    "NONDED_170": {
        "desc": "Charitable contributions — not a Schedule C deduction; a sole proprietor claims them on Schedule A (IRC §170)",
        "mef": None,
    },
    "NONDED_162E": {
        "desc": "Political contributions & lobbying — not deductible (IRC §162(e))",
        "mef": None,
    },
}
# authority + cite are uniform for the form, attach them once
for _k, _v in _SCHEDULE_C_CATALOG.items():
    _v["authority"], _v["cite"] = "IRS-Sch-C", _IRS_SCHED_C

# Form 1120-S (S corporation) — page-1 lines + the separately-stated Schedule K
# items the taxonomy may target. Line numbers verified against the current IRS
# Instructions for Form 1120-S (i1120s), 2026-09-01: the 2022 form renumbering
# put the §179D energy-efficient-buildings deduction at line 19, Other
# deductions at 20, Total deductions 21, Ordinary business income (loss) 22.
_IRS_1120S = "https://www.irs.gov/instructions/i1120s"

_1120S_CATALOG = {
    "1a": {"desc": "Gross receipts or sales", "mef": None},
    "1b": {"desc": "Returns and allowances", "mef": None},
    "2": {"desc": "Cost of goods sold (Form 1125-A)", "mef": None},
    "4": {"desc": "Net gain (loss) from Form 4797", "mef": None},
    "5": {"desc": "Other income (loss)", "mef": None},
    "7": {"desc": "Compensation of officers", "mef": None},
    "8": {"desc": "Salaries and wages", "mef": None},
    "9": {"desc": "Repairs and maintenance", "mef": None},
    "10": {"desc": "Bad debts", "mef": None},
    "11": {"desc": "Rents", "mef": None},
    "12": {"desc": "Taxes and licenses", "mef": None},
    "13": {"desc": "Interest", "mef": None},
    "14": {"desc": "Depreciation (Form 4562)", "mef": None},
    "15": {"desc": "Depletion", "mef": None},
    "16": {"desc": "Advertising", "mef": None},
    "17": {"desc": "Pension, profit-sharing, etc., plans", "mef": None},
    "18": {"desc": "Employee benefit programs", "mef": None},
    "19": {
        "desc": "Energy efficient commercial buildings deduction (Form 7205)",
        "mef": None,
    },
    "20": {"desc": "Other deductions", "mef": None},
    "20_meals": {
        "desc": "Meals within Other deductions — 50% deductible (IRC §274(n)); "
        "the disallowed half is a Schedule K item 16c nondeductible expense",
        "mef": None,
    },
    "22": {"desc": "Ordinary business income (loss)", "mef": None},
    # Separately-stated Schedule K items (never in page-1 ordinary income).
    "K4": {"desc": "Schedule K — Interest income (separately stated)", "mef": None},
    "K5a": {"desc": "Schedule K — Ordinary dividends (separately stated)", "mef": None},
    "K12a": {
        "desc": "Schedule K — Charitable contributions (separately stated; "
        "flows to shareholders, not an entity deduction)",
        "mef": None,
    },
    "K16a": {"desc": "Schedule K — Tax-exempt interest income", "mef": None},
    "K16c": {"desc": "Schedule K — Nondeductible expenses", "mef": None},
    "K16d": {"desc": "Schedule K — Distributions", "mef": None},
    "NONDED_274": {
        "desc": "Entertainment — not deductible (IRC §274(a)); reported as a "
        "Schedule K item 16c nondeductible expense",
        "mef": None,
    },
    "NONDED_162E": {
        "desc": "Political contributions & lobbying — not deductible (IRC §162(e)); "
        "a Schedule K item 16c nondeductible expense",
        "mef": None,
    },
}
for _k, _v in _1120S_CATALOG.items():
    _v["authority"], _v["cite"] = "IRS-1120S", _IRS_1120S

# Form 1065 (partnership) — page-1 lines + separately-stated Schedule K items.
# Line numbers verified against the current IRS Instructions for Form 1065
# (i1065), 2026-09-01: guaranteed payments to partners at line 10 (the
# partnership-specific deduction), §179D at 20, Other deductions 21, ordinary
# business income 23. Sch K: interest 5, dividends 6a, charitable 13a,
# tax-exempt 18a, nondeductible 18c, distributions 19a.
_IRS_1065 = "https://www.irs.gov/instructions/i1065"

_1065_CATALOG = {
    "1a": {"desc": "Gross receipts or sales", "mef": None},
    "1b": {"desc": "Returns and allowances", "mef": None},
    "2": {"desc": "Cost of goods sold (Form 1125-A)", "mef": None},
    "4": {
        "desc": "Ordinary income (loss) from other partnerships/estates/trusts",
        "mef": None,
    },
    "5": {"desc": "Net farm profit (loss)", "mef": None},
    "6": {"desc": "Net gain (loss) from Form 4797", "mef": None},
    "7": {"desc": "Other income (loss)", "mef": None},
    "9": {"desc": "Salaries and wages (other than to partners)", "mef": None},
    "10": {"desc": "Guaranteed payments to partners", "mef": None},
    "11": {"desc": "Repairs and maintenance", "mef": None},
    "12": {"desc": "Bad debts", "mef": None},
    "13": {"desc": "Rent", "mef": None},
    "14": {"desc": "Taxes and licenses", "mef": None},
    "15": {"desc": "Interest", "mef": None},
    "16": {"desc": "Depreciation (Form 4562)", "mef": None},
    "17": {"desc": "Depletion", "mef": None},
    "18": {"desc": "Retirement plans, etc.", "mef": None},
    "19": {"desc": "Employee benefit programs", "mef": None},
    "20": {
        "desc": "Energy efficient commercial buildings deduction (Form 7205)",
        "mef": None,
    },
    "21": {"desc": "Other deductions", "mef": None},
    "21_meals": {
        "desc": "Meals within Other deductions — 50% deductible (IRC §274(n)); "
        "the disallowed half is a Schedule K line 18c nondeductible expense",
        "mef": None,
    },
    "23": {"desc": "Ordinary business income (loss)", "mef": None},
    "K5": {"desc": "Schedule K — Interest income (separately stated)", "mef": None},
    "K6a": {"desc": "Schedule K — Ordinary dividends (separately stated)", "mef": None},
    "K13a": {
        "desc": "Schedule K — Charitable contributions (separately stated; "
        "flows to partners, not an entity deduction)",
        "mef": None,
    },
    "K18a": {"desc": "Schedule K — Tax-exempt interest income", "mef": None},
    "K18c": {"desc": "Schedule K — Nondeductible expenses", "mef": None},
    "K19a": {"desc": "Schedule K — Distributions", "mef": None},
    "NONDED_274": {
        "desc": "Entertainment — not deductible (IRC §274(a)); a Schedule K "
        "line 18c nondeductible expense",
        "mef": None,
    },
    "NONDED_162E": {
        "desc": "Political contributions & lobbying — not deductible (IRC §162(e)); "
        "a Schedule K line 18c nondeductible expense",
        "mef": None,
    },
}
for _k, _v in _1065_CATALOG.items():
    _v["authority"], _v["cite"] = "IRS-1065", _IRS_1065

_T2125_CATALOG = {
    "8000": "Gross sales, commissions or fees",
    "8000a": "Returns, allowances & discounts",
    "8230": "Other income (interest, etc.)",
    "8340": "Subcontracts (Part 3)",
    "8521": "Advertising",
    "8523": "Meals & entertainment (50%)",
    "8590": "Bad debts",
    "8690": "Insurance",
    "8710": "Interest & bank charges",
    "8760": "Business taxes, licences, dues & memberships",
    "8810": "Office expenses",
    "8811": "Office stationery & supplies",
    "8860": "Professional fees (incl. legal & accounting)",
    "8871": "Management & administration fees",
    "8910": "Rent",
    "8960": "Repairs & maintenance",
    "9060": "Salaries, wages & benefits",
    "9180": "Property taxes",
    "9200": "Travel expenses",
    "9220": "Utilities",
    "9224": "Fuel costs (except motor vehicles)",
    "9270": "Other expenses",
    "9275": "Delivery, freight & express",
    "9281": "Motor vehicle expenses",
    "NONDED": "Not deductible on T2125 — personal/non-business (e.g. charitable donations claim a T1 credit)",
}
_T2125_CATALOG = {
    k: {"desc": v, "authority": "CRA-GIFI", "cite": _CRA_T2125}
    for k, v in _T2125_CATALOG.items()
}

# Form T2 (Canadian corporation) — the corporate workpaper line catalog. The
# Schedule 125 income-statement DETAIL lines are the SAME GIFI codes as T2125
# (reused, not duplicated — see classify_account/qb_t2_summary); this catalog
# holds only the pieces T2125 does NOT have: the GIFI income-statement SUMMARY
# lines and the Schedule 1 (T2SCH1) book-to-tax RECONCILIATION lines. The key
# corporate difference vs. T2125: meals and book amortization are reported in
# FULL on Schedule 125 (the financial statements), and their tax restrictions
# are Schedule 1 ADD-BACKS (line 121 = 50% meals, ITA s.67.1; line 104 = book
# amortization added back, replaced by CCA deducted on line 403 from Schedule
# 8). Line numbers verified against CRA Schedule 1 (T2SCH1) and the T2 guide
# (T4012), 2026-09-01.
_CRA_T2 = "https://www.canada.ca/en/revenue-agency/services/forms-publications/forms/t2sch1.html"
_CRA_GIFI = (
    "https://www.canada.ca/en/revenue-agency/services/forms-publications/"
    "publications/rc4088.html"
)
_T2_CATALOG = {
    # GIFI income-statement summary lines (Schedule 125 totals).
    "8299": {
        "desc": "Total revenue (GIFI)",
        "authority": "CRA-GIFI",
        "cite": _CRA_GIFI,
    },
    "8670": {
        "desc": "Amortization of tangible assets (book, GIFI)",
        "authority": "CRA-GIFI",
        "cite": _CRA_GIFI,
    },
    "8523": {
        # Overrides the T2125 "(50%)" label: on Schedule 125 (financial
        # statements) meals are reported in FULL; the 50% restriction is the
        # Schedule 1 line 121 add-back, not applied on the income statement.
        "desc": "Meals & entertainment (book, full amount; 50% restricted on "
        "Schedule 1 line 121)",
        "authority": "CRA-GIFI",
        "cite": _CRA_GIFI,
    },
    "9368": {
        "desc": "Total operating expenses (GIFI)",
        "authority": "CRA-GIFI",
        "cite": _CRA_GIFI,
    },
    "9999": {
        "desc": "Net income/(loss) per financial statements (GIFI 9999)",
        "authority": "CRA-GIFI",
        "cite": _CRA_GIFI,
    },
    # Schedule 1 (T2SCH1) reconciliation — net income per F/S → net income for
    # income tax purposes. Additions are added back to book income; deductions
    # are subtracted; the result goes to line 300 of the T2 return.
    "S1_104": {
        "desc": "Schedule 1 line 104 — Amortization of tangible assets "
        "(book depreciation added back; tax relief is CCA on line 403)",
        "authority": "CRA-T2-S1",
        "cite": _CRA_T2,
    },
    "S1_106": {
        "desc": "Schedule 1 line 106 — Amortization of intangible assets "
        "(book amortization added back)",
        "authority": "CRA-T2-S1",
        "cite": _CRA_T2,
    },
    "S1_121": {
        "desc": "Schedule 1 line 121 — Non-deductible meals & entertainment "
        "(the 50% restricted portion, ITA s.67.1)",
        "authority": "CRA-T2-S1",
        "cite": _CRA_T2,
    },
    "S1_403": {
        "desc": "Schedule 1 line 403 — Capital cost allowance (deducted; the "
        "class-by-class total from Schedule 8 / qb_cca_schedule)",
        "authority": "CRA-T2-S1",
        "cite": _CRA_T2,
    },
    "S1_300": {
        "desc": "Net income/(loss) for income tax purposes (to T2 return line 300)",
        "authority": "CRA-T2-S1",
        "cite": _CRA_T2,
    },
}

# Name-based FALLBACK rules (used only when AccountSubType is blank/custom).
# BOTH jurisdictions compile with a leading word boundary so "Credit Card"
# never hits Line 9 and "overdue" never hits CA "due". First match wins;
# order = specific before generic.
_NAME_FALLBACK_US = [
    (r"mortgage", "16a"),
    (r"advertis|marketing", "8"),
    (r"cars?\b|truck|vehicle|automobile|mileage", "9"),
    (r"commission", "10"),
    (r"contract labou?r|subcontractor|contractor|freelancer", "11"),
    (
        r"pension|profit[- ]?sharing|401\(?k\)?|retirement plan|sep[- ]?ira|simple ira",
        "19",
    ),
    (r"employee benefit|health benefit|group insurance", "14"),
    (r"depreciation|amortization", "13"),
    (r"insurance", "15"),
    (r"interest|finance charge", "16b"),
    (r"legal|professional|accounting|bookkeep|consult", "17"),
    (
        r"equipment (rent|lease)|vehicle (rent|lease)|machinery (rent|lease)|"
        r"(rent|lease).{0,12}(equipment|vehicle|machinery)",
        "20a",
    ),
    (r"rent|lease", "20b"),
    (r"repair|maintenance", "21"),
    (r"office", "18"),
    (r"supplies|stationery", "22"),
    (r"tax(?:es)?\b|licen[cs]e|permit", "23"),
    (
        r"travel|hotel|lodging|airfare|airline|flight|taxi|rideshare|ride ?share|"
        r"uber|lyft",
        "24a",
    ),
    # meals BEFORE entertainment: a combined "Meals & Entertainment" account maps
    # to deductible meals (50%); only a PURE entertainment account is §274 nondeductible
    (r"meals?|restaurant|dining", "24b"),
    (r"entertainment", "NONDED_274"),
    (r"charit|donation|contribution to", "NONDED_170"),
    (r"political contribution|lobbying", "NONDED_162E"),
    (r"utilit(y|ies)|electric|water|internet|phone|telephone|cell|communication", "25"),
    (r"wages?|salar|payroll", "26"),
    (
        r"software|subscription|hosting|cloud|saas|education|training|"
        r"bank (charge|fee)|processing|merchant|dues|shipping|postage|freight",
        "27a",
    ),
]
_NAME_FALLBACK_CA = [
    (r"advertis|marketing", "8521"),
    (r"subcontract|contract labou?r", "8340"),
    (r"charit|donation", "NONDED"),
    (r"meal|entertain", "8523"),
    (r"bad debt", "8590"),
    (r"insurance", "8690"),
    (r"interest|bank", "8710"),
    (r"property tax", "9180"),
    (r"business tax|licen[cs]e|permit|membership|dues?", "8760"),
    (r"stationery|supplies", "8811"),
    (r"office", "8810"),
    (r"legal|accounting|bookkeep|professional", "8860"),
    (r"management fee|admin", "8871"),
    (r"rent|lease", "8910"),
    (r"repair|maintenance", "8960"),
    (r"salar|wages?|payroll", "9060"),
    (r"travel", "9200"),
    (r"utilit|phone|telephone|internet", "9220"),
    (r"fuel", "9224"),
    (r"delivery|freight|shipping", "9275"),
    (r"vehicle|automobile|auto\b|mileage|motor", "9281"),
    (r"software|subscription|hosting|education|training|tax(?:es)?\b", "9270"),
]
# 1120-S name fallback: the SAME word-boundary patterns as Schedule C, with each
# target translated to its 1120-S line — one pattern list, two forms, so the two
# fallbacks can never drift apart. Lines with no 1120-S analogue go to line 20.
_SCHC_TO_1120S_LINE = {
    "1": "1a",
    "2": "1b",
    "6": "5",
    "8": "16",
    "9": "20",  # no vehicle line on the 1120-S
    "10": "20",
    "11": "20",  # contract labor → other deductions
    "12": "15",  # depletion
    "13": "14",  # depreciation
    "14": "18",  # employee benefits
    "15": "20",  # insurance → other deductions
    "16a": "13",
    "16b": "13",
    "17": "20",  # legal/professional → other deductions
    "18": "20",  # office → other deductions
    "19": "17",  # pension/profit-sharing
    "20a": "11",
    "20b": "11",
    "21": "9",
    "22": "20",  # supplies → other deductions
    "23": "12",
    "24a": "20",  # travel → other deductions
    "24b": "20_meals",
    "25": "20",  # utilities → other deductions
    "26": "8",
    "27a": "20",
    "NONDED_274": "NONDED_274",
    "NONDED_170": "K12a",  # S-corp: charitable is separately stated, not nonded
    "NONDED_162E": "NONDED_162E",
}
_NAME_FALLBACK_1120S = [
    (p, _SCHC_TO_1120S_LINE.get(line, "20")) for p, line in _NAME_FALLBACK_US
]

# 1065: the same translation trick — one Schedule C pattern list, translated per
# form, so the fallbacks can never drift. Lines with no 1065 analogue go to 21.
_SCHC_TO_1065_LINE = {
    "1": "1a",
    "2": "1b",
    "6": "7",
    "8": "21",  # no advertising line on the 1065
    "9": "21",
    "10": "21",
    "11": "21",
    "12": "17",  # depletion
    "13": "16",  # depreciation
    "14": "19",  # employee benefits
    "15": "21",
    "16a": "15",
    "16b": "15",
    "17": "21",
    "18": "21",
    "19": "18",  # retirement plans
    "20a": "13",
    "20b": "13",
    "21": "11",
    "22": "21",
    "23": "14",
    "24a": "21",
    "24b": "21_meals",
    "25": "21",
    "26": "9",
    "27a": "21",
    "NONDED_274": "NONDED_274",
    "NONDED_170": "K13a",  # partnership: charitable is separately stated
    "NONDED_162E": "NONDED_162E",
}
_NAME_FALLBACK_1065 = [
    (p, _SCHC_TO_1065_LINE.get(line, "21")) for p, line in _NAME_FALLBACK_US
]

_NAME_FALLBACK_COMPILED = {
    "us": [
        (re.compile(r"\b(?:" + p + r")", re.I), line) for p, line in _NAME_FALLBACK_US
    ],
    "ca": [
        (re.compile(r"\b(?:" + p + r")", re.I), line) for p, line in _NAME_FALLBACK_CA
    ],
    "us_1120s": [
        (re.compile(r"\b(?:" + p + r")", re.I), line)
        for p, line in _NAME_FALLBACK_1120S
    ],
    "us_1065": [
        (re.compile(r"\b(?:" + p + r")", re.I), line) for p, line in _NAME_FALLBACK_1065
    ],
}
_CATCH_ALL = {"us": "27a", "ca": "9270", "us_1120s": "20", "us_1065": "21"}
_CATALOG = {
    "us": _SCHEDULE_C_CATALOG,
    "ca": _T2125_CATALOG,
    "us_1120s": _1120S_CATALOG,
    "us_1065": _1065_CATALOG,
}
_HOME_8829 = re.compile(
    r"\b(home office|home-office|homeowner|home util\w*|home insurance)\b", re.I
)


def is_home_office_account(name: str) -> bool:
    """True if an account name (or FullyQualifiedName, e.g. 'Home office:Property
    taxes') indicates a home-office indirect expense — checked against the FQN so
    sub-accounts under a 'Home office' parent are caught even when their own leaf
    name ('Property taxes') doesn't contain 'home'."""
    return bool(_HOME_8829.search(name or ""))


# QuickBooks' own home-office AccountSubTypes (note QB's misspelling 'Maintaince').
# The authoritative signal — a subtype in this family is unambiguously a
# home-office indirect cost regardless of the leaf name (v3.14 taxonomy principle:
# subtype first). 'HomeownerRentalInsurance' has no HomeOffice suffix but is one.
_HOME_OFFICE_SUBTYPES = {
    "UtilitiesHomeOffice",
    "PropertyTaxHomeOffice",
    "RentAndLeaseHomeOffice",
    "RepairsAndMaintainceHomeOffice",
    "InsuranceHomeOffice",
    "MortgageInterestHomeOffice",
    "HomeownerRentalInsurance",
}


def is_home_office_subtype(subtype: str) -> bool:
    """True for QuickBooks' home-office AccountSubType family — the authoritative,
    leaf-name-independent signal that an account is a home-office indirect cost."""
    st = subtype or ""
    return st in _HOME_OFFICE_SUBTYPES or st.endswith("HomeOffice")


# Non-owner EQUITY subtypes that QuickBooks maintains automatically — they are
# NOT owner draws or contributions and must be excluded from qb_owner_draws.
# OpeningBalanceEquity in particular carries QB's deletion-adjustment journal
# entries, which would otherwise read as enormous phantom draws.
_SYSTEM_EQUITY_SUBTYPES = {
    "OpeningBalanceEquity",
    "RetainedEarnings",
    "AccumulatedAdjustment",
}


def classify_account(name: str, subtype: str, jurisdiction: str, form: str = ""):
    """Map one account to its tax line. jurisdiction: 'US' or 'CA'.
    form: '' (default — Schedule C / T2125 by jurisdiction) or '1120s' (US S-corp;
    Form 1120-S page-1 lines + separately-stated Schedule K items).
    Returns (line, desc, flags). Prefers the authoritative AccountSubType;
    falls back to word-boundary name rules; else the form's catch-all.
    flags may include 'home_8829' (US sole-prop, review on Form 8829),
    'nondeductible' (a NONDED_* line), and 'separately_stated' (a Schedule K
    item on the 1120-S — never part of page-1 ordinary income)."""
    juris = "us" if str(jurisdiction).upper() == "US" else "ca"
    form_key = str(form or "").lower().replace("-", "").replace("form", "").strip()
    if juris == "us" and form_key == "1120s":
        juris = "us_1120s"
    elif juris == "us" and form_key == "1065":
        juris = "us_1065"
    catalog = _CATALOG[juris]
    name = name or ""
    line = None
    tax = _ACCOUNT_TAXONOMY.get(subtype or "")
    if tax and tax.get(juris):
        line = tax[juris]
    else:
        for pat, cand in _NAME_FALLBACK_COMPILED[juris]:
            if pat.search(name):
                line = cand
                break
    if not line:
        line = _CATCH_ALL[juris]
    desc = catalog.get(line, {}).get("desc", "Other expenses")
    flags = []
    if line.startswith("NONDED"):
        flags.append("nondeductible")
    if line.startswith("K"):
        flags.append("separately_stated")
    if juris == "us" and _HOME_8829.search(name):
        flags.append("home_8829")
    return line, desc, flags


# ===================================================================
# STATUTORY DEDUCTION LIMITS — percentage caps SET BY LAW (same for every
# taxpayer), so they belong in this ledgered control plane. This is distinct
# from a taxpayer's own ALLOCATION percentage (home-office %, vehicle %,
# internet %), which is per-realm taxpayer data and must NEVER live here.
# ===================================================================
_STATUTORY_LIMITS = {
    "meals_us": {
        "factor": 0.50,
        "line": "24b",
        "jurisdiction": "US",
        "cite": "IRC §274(n)",
        "since": "2023-01-01",
        "desc": "Business meals — 50% deductible",
    },
    "meals_ca": {
        "factor": 0.50,
        "line": "8523",
        "jurisdiction": "CA",
        "cite": "ITA s.67.1",
        "since": None,
        "desc": "Meals & entertainment — 50% deductible",
    },
    "meals_us_1120s": {
        "factor": 0.50,
        "line": "20_meals",  # 1120-S-only line id, so the (juris, line) index can't clash
        "jurisdiction": "US",
        "cite": "IRC §274(n)",
        "since": "2023-01-01",
        "desc": "Business meals (1120-S) — 50% deductible; disallowed half → Sch K 16c",
    },
    "meals_us_1065": {
        "factor": 0.50,
        "line": "21_meals",  # 1065-only line id — no index clash
        "jurisdiction": "US",
        "cite": "IRC §274(n)",
        "since": "2023-01-01",
        "desc": "Business meals (1065) — 50% deductible; disallowed half → Sch K 18c",
    },
    # NONDED_* lines are the degenerate case (factor 0.0); they are handled
    # separately (segregated + cited) rather than reduced in place.
}
_LINE_LIMIT_INDEX = {
    (v["jurisdiction"].lower(), v["line"]): v for v in _STATUTORY_LIMITS.values()
}


def line_limitation(line: str, jurisdiction: str):
    """Statutory deduction factor for a tax line: ``(factor, citation)``.
    Returns ``(1.0, "")`` when the line is fully deductible. LAW-set (same for
    every taxpayer) — NOT a taxpayer allocation percentage."""
    juris = "us" if str(jurisdiction).upper() == "US" else "ca"
    lim = _LINE_LIMIT_INDEX.get((juris, line))
    return (lim["factor"], lim["cite"]) if lim else (1.0, "")


# CCA declining-balance classes (Schedule II, Income Tax Regulations)
_CCA_CLASSES = {
    "8": (0.20, "Furniture, appliances, tools >= $500, misc. equipment"),
    "10": (0.30, "Motor vehicles / passenger vehicles within the cost ceiling"),
    "10.1": (
        0.30,
        "Passenger vehicles over the cost ceiling (one per class; "
        "no terminal loss; half-year CCA allowed in year of sale)",
    ),
    "12": (1.00, "Tools < $500, application software"),
    "14.1": (0.05, "Goodwill & intangibles"),
    "50": (0.55, "Computer hardware & systems software"),
    "53": (0.50, "Manufacturing & processing machinery"),
    "54": (0.30, "Zero-emission vehicles (ceiling $61,000 + tax)"),
}
# Class 10.1 passenger-vehicle cost ceiling by acquisition year (plus sales tax)
# Full acquisition-year history (CRA prescribed amounts): $30,000 for
# 2001-2021, then annual increases from 2022.
_CLASS_10_1_CEILING = {
    **{y: 30_000.0 for y in range(2001, 2022)},
    2022: 34_000.0,
    2023: 36_000.0,
    2024: 37_000.0,
    2025: 38_000.0,
    2026: 39_000.0,
}
_CLASS_54_ZEV_CEILING = 61_000.0
_AII_START_YEAR = 2025  # Budget 2025 / Bill C-15 reinstatement
_AII_FIRST_YEAR_FACTOR = 1.5  # 1.5x first-year rate, half-year rule suspended

# T4A administrative practice: CRA commonly expects slips for service fees
# >= $500/vendor (box 048 has no legislated minimum).
_T4A_ADMIN_THRESHOLD = 500.0

# CPP self-employed parameters by year (CRA payroll tables)
# YMPE/YAMPE by year, plus the self-employed first-tier rate (both halves).
# 2027: CRA cut the CPP BASE rate from 4.95% to 4.75% (T4127 124th ed., eff.
# Jan 1 2027), so the first-tier employee rate falls 5.95%→5.75% and the
# self-employed rate 11.9%→11.5%. The CPP2 rate (4%/4%) is unchanged.
_CPP_PARAMS = {
    2025: {"ympe": 71_300.0, "yampe": 81_200.0, "rate_self": 0.119},
    2026: {"ympe": 74_600.0, "yampe": 85_000.0, "rate_self": 0.119},
    2027: {"ympe": 76_700.0, "yampe": 87_400.0, "rate_self": 0.115},
}
_CPP_BASIC_EXEMPTION = 3_500.0
_CPP_RATE_SELF = 0.119  # default/pre-2027 (5.95%×2); per-year rate in _CPP_PARAMS
_CPP2_RATE_SELF = 0.08  # 4% employee + 4% employer

# APPROXIMATE federal brackets (2025 threshold values; Bill C-4 lowered the
# first rate — 14.5% blended for 2025, 14% for 2026; labelled approximate).
_CA_FED_BRACKETS_APPROX = [
    (57_375.0, 0.145),
    (114_750.0, 0.205),
    (177_882.0, 0.26),
    (253_414.0, 0.29),
    (float("inf"), 0.33),
]
_CA_BPA_APPROX = 16_000.0  # federal basic personal amount, rough

# APPROXIMATE flat provincial effective rates for planning only
_CA_PROV_FLAT_APPROX = {
    "ON": 0.07,
    "BC": 0.07,
    "AB": 0.10,
    "QC": 0.15,
    "MB": 0.12,
    "SK": 0.10,
    "NS": 0.13,
    "NB": 0.12,
    "PE": 0.13,
    "NL": 0.12,
    "YT": 0.07,
    "NT": 0.08,
    "NU": 0.06,
}

_CRA_INSTALMENT_DATES = ["Mar 15", "Jun 15", "Sep 15", "Dec 15"]
_CRA_INSTALMENT_THRESHOLD = 3_000.0  # net tax owing (QC: $1,800 federal)

# GST/HST Quick Method remittance rates for service businesses (CRA
# RC4058; rates depend on province of supply — planning figures only)
_QUICK_METHOD_REMITTANCE = {"gst_5pct_services": 0.036, "on_13pct_services": 0.088}


# =========================================================================
# TABLES — metadata registry (provenance layer). Every constant above has
# an entry; tests/test_tax_data_policy.py enforces completeness, freshness,
# ledger coverage, and sanity bounds.
# kind: exact (published figure) | approximation (planning estimate)
#       | stable_statute (formula/threshold set by statute, rarely moves)
# review: annual-december | annual-january | legislative-watch
# =========================================================================

TABLES: dict = {
    "SS_WAGE_BASE": dict(
        values=_SS_WAGE_BASE,
        year_keyed=True,
        jurisdiction="US-federal",
        kind="exact",
        description="Social Security wage base (SE tax OASDI cap)",
        source=(
            "SSA COLA fact sheet; Rev. Proc. 2025-32 context; "
            "2027: SSA 2027 COLA announcement (2026-10-14, 3.6% COLA, "
            "wage base $192,300)"
        ),
        source_url="https://www.ssa.gov/oact/cola/cbb.html",
        verified="2026-10-29",
        review="annual-december",
        sanity={"min": 100_000, "max": 500_000, "max_yoy_pct": 0.10},
    ),
    "FED_BRACKETS": dict(
        values=_FED_BRACKETS,
        year_keyed=True,
        jurisdiction="US-federal",
        kind="exact",
        description="Federal income tax bracket thresholds + standard deduction",
        source="Rev. Proc. 2024-40 (2025); 2025-32 (2026, post-OBBBA); 2026-35 (2027)",
        source_url="https://www.irs.gov/pub/irs-drop/rp-26-35.pdf",
        verified="2026-11-25",
        review="annual-december",
        sanity={},
    ),
    "FED_RATES": dict(
        values=_RATES,
        year_keyed=False,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="Federal bracket rates (OBBBA made TCJA rates permanent)",
        source="IRC §1 as amended by OBBBA (2025)",
        source_url="https://www.congress.gov/bill/119th-congress/house-bill/1",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={"min": 0.0, "max": 1.0},
    ),
    "SE_TAX": dict(
        values={
            "net_earnings_factor": _SE_NET_EARNINGS_FACTOR,
            "ss_rate": _SE_SS_RATE,
            "medicare_rate": _SE_MEDICARE_RATE,
        },
        year_keyed=False,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="Self-employment tax formula (IRC 1401/1402)",
        source="IRC §1401, §1402(a)(12)",
        source_url="https://www.irs.gov/businesses/small-businesses-self-employed/self-employment-tax-social-security-and-medicare-taxes",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={"min": 0.0, "max": 1.0},
    ),
    "US_STATE_TAX": dict(
        values=_US_STATE_TAX,
        year_keyed=False,
        jurisdiction="US-state",
        kind="approximation",
        description="State income tax on SE income (flat statutory or effective approx)",
        source="Tax Foundation, State Individual Income Tax Rates and Brackets, 2026; GA HB 463 (signed 2026-05-11, retroactive 2026-01-01)",
        source_url="https://taxfoundation.org/data/all/state/state-income-tax-rates-2026/",
        verified="2026-07-13",
        review="annual-january",
        sanity={"min": 0.0, "max": 1.0},
    ),
    "US_SALES_TAX_NEXUS": dict(
        values=_US_SALES_TAX_NEXUS,
        year_keyed=False,
        jurisdiction="US-state",
        kind="exact",
        description="State sales-tax economic-nexus thresholds (post-Wayfair)",
        source="Sales Tax Institute Economic Nexus State Guide (chart as of 2026-05-04), cross-checked to state DOR pages",
        source_url="https://www.salestaxinstitute.com/resources/economic-nexus-state-guide",
        verified="2026-08-01",
        review="legislative-watch",
        sanity={"min": 0, "max": 1_000_000},
    ),
    "TCJA_PHASE_DOWN": dict(
        values=_TCJA_PHASE_DOWN,
        year_keyed=True,
        terminal_value=0.0,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="Bonus depreciation phase-down (property acquired on/before 2025-01-19)",
        source="IRC 168(k) (TCJA); OBBBA preserved phase-down for pre-1/19/25 acquisitions",
        source_url="https://www.irs.gov/newsroom/one-big-beautiful-bill-act-tax-provisions",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={"min": 0.0, "max": 1.0},
    ),
    "SUV_179_CAP": dict(
        values=_SUV_179_CAP,
        year_keyed=True,
        jurisdiction="US-federal",
        kind="exact",
        description="Heavy SUV (6,001-14,000 lbs GVWR) Section 179 cap",
        source="Rev. Proc. 2025-32 (2026); Rev. Proc. 2026-35 §3.21 (2027: $33,100)",
        source_url="https://www.irs.gov/pub/irs-drop/rp-26-35.pdf",
        verified="2026-12-01",
        review="annual-december",
        sanity={"min": 20_000, "max": 60_000, "max_yoy_pct": 0.10},
    ),
    "280F_LIMITS": dict(
        values=_280F_LIMITS,
        year_keyed=True,
        jurisdiction="US-federal",
        kind="exact",
        description="Luxury-auto (§280F) annual depreciation caps",
        source="Rev. Proc. 2025-16 (2025); Rev. Proc. 2026-15 (2026)",
        source_url="https://www.irs.gov/pub/irs-drop/rp-26-15.pdf",
        verified="2026-07-12",
        review="annual-january",
        sanity={},
    ),
    "MACRS_5YR": dict(
        values=_MACRS_5YR,
        year_keyed=False,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="MACRS 5-year property rates (200% DB, half-year)",
        source="IRS Publication 946, Table A-1",
        source_url="https://www.irs.gov/publications/p946",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={"min": 0.0, "max": 1.0},
    ),
    "SEC_179_LIMITS": dict(
        values=_SEC_179_LIMITS,
        year_keyed=True,
        jurisdiction="US-federal",
        kind="exact",
        description="Section 179 expensing limit + phase-out threshold",
        source="OBBBA (base $2.5M/$4M from 2025); Rev. Proc. 2025-32 (2026); Rev. Proc. 2026-35 §3.19 (2027: $2,640,000/$4,230,000)",
        source_url="https://www.irs.gov/pub/irs-drop/rp-26-35.pdf",
        verified="2026-12-01",
        review="annual-december",
        sanity={"min": 1_000_000, "max": 10_000_000, "max_yoy_pct": 0.10},
    ),
    "SEC_195": dict(
        values=_SEC_195,
        year_keyed=False,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="Startup cost immediate deduction / phase-out / amortization",
        source="IRC §195(b)",
        source_url="https://www.law.cornell.edu/uscode/text/26/195",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={},
    ),
    "HOME_OFFICE_SIMPLIFIED": dict(
        values=_HOME_OFFICE_SIMPLIFIED,
        year_keyed=False,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="Home office simplified method ($/sqft and cap)",
        source="Rev. Proc. 2013-13",
        source_url="https://www.irs.gov/businesses/small-businesses-self-employed/simplified-option-for-home-office-deduction",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={},
    ),
    "STD_MILEAGE_CENTS": dict(
        values=_STD_MILEAGE_CENTS,
        year_keyed=True,
        jurisdiction="US-federal",
        kind="exact",
        description="IRS standard business mileage rate (cents/mile); 2026 value is H2 rate (76.0c Jul 1+)",
        source="Notice 2025-5 (2025: 70c); Notice 2026-10 (H1 2026: 72.5c); Announcement 2026-11 in IRB 2026-29 (H2 2026: 76.0c, effective Jul 1)",
        source_url="https://www.irs.gov/pub/irs-irbs/irb26-29.pdf",
        verified="2026-07-13",
        review="annual-december",
        sanity={"min": 30.0, "max": 150.0, "max_yoy_pct": 0.15},
    ),
    "RETIREMENT_LIMITS": dict(
        values=_RETIREMENT_LIMITS,
        year_keyed=True,
        jurisdiction="US-federal",
        kind="exact",
        description="SEP-IRA max and Solo 401(k) employee deferral",
        source="IRS COLA notice (2026: SEP $72k/deferral $24.5k; 2027: SEP $75k/deferral $25.5k, Notice 2026-66)",
        source_url="https://www.irs.gov/pub/irs-drop/n-26-66.pdf",
        verified="2026-11-25",
        review="annual-december",
        sanity={"min": 10_000, "max": 200_000, "max_yoy_pct": 0.15},
    ),
    "NEC_1099_THRESHOLD": dict(
        values=_1099_NEC_THRESHOLD,
        year_keyed=True,
        jurisdiction="US-federal",
        kind="exact",
        description="1099-NEC/MISC reporting threshold per payee",
        source="OBBBA §70433: $2,000 for payments on/after 2026-01-01, indexed after",
        source_url="https://www.irs.gov/newsroom/one-big-beautiful-bill-act-tax-provisions",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={"min": 0, "max": 10_000},
    ),
    "ROYALTY_1099_THRESHOLD": dict(
        values=_1099_ROYALTY_THRESHOLD,
        year_keyed=True,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="1099-MISC box 2 (royalties) reporting threshold per payee",
        source="IRC §6050N ($10); Instructions for Forms 1099-MISC/NEC. OBBBA §70433 amended §6041, not §6050N",
        source_url="https://www.irs.gov/instructions/i1099mec",
        verified="2026-08-31",
        review="legislative-watch",
        sanity={"min": 0, "max": 1_000},
    ),
    "CA_SALES_TAX_REGIME": dict(
        values=_CA_SALES_TAX_REGIME,
        year_keyed=False,
        jurisdiction="CA-provincial",
        kind="exact",
        description="Per-province sales tax regime (HST/GST+PST/GST+QST/GST)",
        source="CRA GST/HST rates table (NS 15%->14% effective 2025-04-01)",
        source_url="https://www.canada.ca/en/revenue-agency/services/tax/businesses/topics/gst-hst-businesses/charge-collect-which-rate.html",
        verified="2026-07-12",
        review="annual-january",
        sanity={"min": 0.0, "max": 1.0},
    ),
    "GST_QUICK_METHOD": dict(
        values={
            "limit": _GST_QUICK_METHOD_LIMIT,
            "credit_base": _GST_QUICK_METHOD_CREDIT_BASE,
            **_QUICK_METHOD_REMITTANCE,
        },
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="stable_statute",
        description="GST/HST Quick Method eligibility limit, 1% credit base, remittance rates",
        source="CRA RC4058 Quick Method of Accounting",
        source_url="https://www.canada.ca/en/revenue-agency/services/forms-publications/publications/rc4058.html",
        verified="2026-07-12",
        review="annual-january",
        sanity={},
    ),
    "MEALS_ITC_FACTOR": dict(
        values=_MEALS_ITC_FACTOR,
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="stable_statute",
        description="ITC restriction on meals & entertainment",
        source="Income Tax Act s.67.1",
        source_url="https://laws-lois.justice.gc.ca/eng/acts/i-3.3/section-67.1.html",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={"min": 0.0, "max": 1.0},
    ),
    "ACCOUNT_TAXONOMY": dict(
        values=_ACCOUNT_TAXONOMY,
        year_keyed=False,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="QuickBooks AccountSubType -> IRS Schedule C line + CRA T2125/GIFI line + Form 1120-S line + Form 1065 line",
        source="IRS Schedule C instructions (i1040sc) + CRA Form T2125 + IRS 1120-S instructions (i1120s)",
        source_url="https://www.irs.gov/instructions/i1040sc",
        verified="2026-09-01",
        review="annual-january",
        sanity={},
    ),
    "SCHEDULE_C_CATALOG": dict(
        values=_SCHEDULE_C_CATALOG,
        year_keyed=False,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="Authoritative Schedule C line catalog (line -> desc + IRS citation)",
        source="IRS Schedule C instructions (i1040sc)",
        source_url="https://www.irs.gov/instructions/i1040sc",
        verified="2026-08-03",
        review="annual-january",
        sanity={},
    ),
    "FORM_1120S_CATALOG": dict(
        values=_1120S_CATALOG,
        year_keyed=False,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="Authoritative Form 1120-S line catalog (page-1 lines + separately-stated Schedule K items)",
        source="IRS Instructions for Form 1120-S (i1120s); line numbering per the 2022 form renumbering (§179D line 19, Other deductions 20, ordinary income 22)",
        source_url="https://www.irs.gov/instructions/i1120s",
        verified="2026-09-01",
        review="annual-january",
        sanity={},
    ),
    "FORM_1065_CATALOG": dict(
        values=_1065_CATALOG,
        year_keyed=False,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="Authoritative Form 1065 line catalog (page-1 lines + separately-stated Schedule K items)",
        source="IRS Instructions for Form 1065 (i1065); guaranteed payments line 10, §179D line 20, Other deductions 21, ordinary income 23",
        source_url="https://www.irs.gov/instructions/i1065",
        verified="2026-09-01",
        review="annual-january",
        sanity={},
    ),
    "T2125_CATALOG": dict(
        values=_T2125_CATALOG,
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="stable_statute",
        description="Authoritative T2125/GIFI line catalog (line -> desc + CRA citation)",
        source="CRA Form T2125 (Statement of Business or Professional Activities)",
        source_url="https://www.canada.ca/en/revenue-agency/services/forms-publications/forms/t2125.html",
        verified="2026-08-03",
        review="annual-january",
        sanity={},
    ),
    "T2_CATALOG": dict(
        values=_T2_CATALOG,
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="stable_statute",
        description="Authoritative T2 corporate catalog — GIFI income-statement summary lines (Schedule 125) + Schedule 1 book-to-tax reconciliation lines (104 amortization, 121 50% meals ITA s.67.1, 403 CCA from Schedule 8)",
        source="CRA Schedule 1 (T2SCH1) Net Income (Loss) for Income Tax Purposes; CRA T2 guide (T4012); GIFI guide (RC4088)",
        source_url="https://www.canada.ca/en/revenue-agency/services/forms-publications/forms/t2sch1.html",
        verified="2026-09-01",
        review="annual-january",
        sanity={},
    ),
    "STATUTORY_LIMITS": dict(
        values=_STATUTORY_LIMITS,
        year_keyed=False,
        jurisdiction="US-federal",
        kind="stable_statute",
        description="Statutory deduction caps by tax line (e.g. meals 50%) — law-set, not taxpayer allocation",
        source="IRC §274(n) (US meals 50%); ITA s.67.1 (CA meals & entertainment 50%)",
        source_url="https://www.irs.gov/publications/p463",
        verified="2026-08-03",
        review="legislative-watch",
        sanity={"min": 0.0, "max": 1.0},
    ),
    "CCA_CLASSES": dict(
        values=_CCA_CLASSES,
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="stable_statute",
        description="CCA declining-balance classes and rates",
        source="Income Tax Regulations Schedule II",
        source_url="https://www.canada.ca/en/revenue-agency/services/tax/businesses/topics/sole-proprietorships-partnerships/report-business-income-expenses/claiming-capital-cost-allowance/classes-depreciable-property.html",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={"min": 0.0, "max": 1.0},
    ),
    "CLASS_10_1_CEILING": dict(
        values=_CLASS_10_1_CEILING,
        year_keyed=True,
        jurisdiction="CA-federal",
        kind="exact",
        description="Class 10.1 passenger-vehicle cost ceiling by acquisition year",
        source="CRA prescribed automobile amounts (announced each December)",
        source_url="https://www.canada.ca/en/department-finance/news/2025/12/automobile-deduction-limits.html",
        verified="2026-07-12",
        review="annual-december",
        sanity={"min": 20_000, "max": 100_000, "max_yoy_pct": 0.15},
    ),
    "CLASS_54_ZEV_CEILING": dict(
        values=_CLASS_54_ZEV_CEILING,
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="exact",
        description="Class 54 zero-emission vehicle cost ceiling",
        source="CRA prescribed amounts",
        source_url="https://www.canada.ca/en/revenue-agency/services/tax/businesses/topics/sole-proprietorships-partnerships/report-business-income-expenses/claiming-capital-cost-allowance/zero-emission-vehicles.html",
        verified="2026-07-12",
        review="annual-december",
        sanity={"min": 30_000, "max": 150_000},
    ),
    "AII": dict(
        values={
            "start_year": _AII_START_YEAR,
            "first_year_factor": _AII_FIRST_YEAR_FACTOR,
        },
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="stable_statute",
        description="Accelerated Investment Incentive (Budget 2025 / Bill C-15)",
        source="Bill C-15 (2025); phase-out 2030-2033",
        source_url="https://www.canada.ca/en/department-finance/news/2025/11/accelerated-investment-incentive.html",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={},
    ),
    "T4A_ADMIN_THRESHOLD": dict(
        values=_T4A_ADMIN_THRESHOLD,
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="approximation",
        description="T4A box 048 administrative reporting threshold (no legislated minimum)",
        source="CRA administrative practice",
        source_url="https://www.canada.ca/en/revenue-agency/services/tax/businesses/topics/payroll/completing-filing-information-returns/t4a-information-payers/t4a-slip.html",
        verified="2026-07-12",
        review="annual-january",
        sanity={"min": 0, "max": 10_000},
    ),
    "CPP": dict(
        values={
            "params": _CPP_PARAMS,
            "basic_exemption": _CPP_BASIC_EXEMPTION,
            "rate_self": _CPP_RATE_SELF,
            "cpp2_rate_self": _CPP2_RATE_SELF,
        },
        year_keyed=True,
        jurisdiction="CA-federal",
        kind="exact",
        description="CPP/CPP2 self-employed parameters (YMPE/YAMPE + first-tier rate by year)",
        source="CRA (2026: YMPE $74,600/YAMPE $85,000; 2027: YMPE $76,700/YAMPE $87,400, base rate cut 4.95%→4.75% → self 11.9%→11.5%, T4127 124th ed.)",
        source_url="https://www.canada.ca/en/revenue-agency/services/tax/businesses/topics/payroll/payroll-deductions-contributions/canada-pension-plan-cpp/cpp-contribution-rates-maximums-exemptions.html",
        verified="2026-11-25",
        review="annual-december",
        sanity={"max_yoy_pct": 0.10},
    ),  # values mix rates and dollar ceilings
    "CA_FED_BRACKETS_APPROX": dict(
        values=_CA_FED_BRACKETS_APPROX,
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="approximation",
        description="Approximate federal brackets for instalment planning (Bill C-4 blended first rate)",
        source="CRA 2025 thresholds; Bill C-4 (2025) rate cut",
        source_url="https://www.canada.ca/en/revenue-agency/services/tax/individuals/frequently-asked-questions-individuals/canadian-income-tax-rates-individuals-current-previous-years.html",
        verified="2026-07-12",
        review="annual-december",
        sanity={},
    ),  # values mix bracket thresholds (dollars) and rates
    "CA_BPA_APPROX": dict(
        values=_CA_BPA_APPROX,
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="approximation",
        description="Federal basic personal amount (rough, indexed annually)",
        source="CRA indexation adjustment",
        source_url="https://www.canada.ca/en/revenue-agency/services/tax/individuals/frequently-asked-questions-individuals/adjustment-personal-income-tax-benefit-amounts.html",
        verified="2026-07-12",
        review="annual-december",
        sanity={"min": 10_000, "max": 30_000},
    ),
    "CA_PROV_FLAT_APPROX": dict(
        values=_CA_PROV_FLAT_APPROX,
        year_keyed=False,
        jurisdiction="CA-provincial",
        kind="approximation",
        description="Flat provincial effective income tax rates for planning",
        source="Provincial rate tables, blended estimate",
        source_url="https://www.canada.ca/en/revenue-agency/services/tax/individuals/frequently-asked-questions-individuals/canadian-income-tax-rates-individuals-current-previous-years.html",
        verified="2026-07-12",
        review="annual-december",
        sanity={"min": 0.0, "max": 1.0},
    ),
    "CRA_INSTALMENTS": dict(
        values={"dates": _CRA_INSTALMENT_DATES, "threshold": _CRA_INSTALMENT_THRESHOLD},
        year_keyed=False,
        jurisdiction="CA-federal",
        kind="stable_statute",
        description="CRA instalment due dates and $3,000 threshold ($1,800 QC)",
        source="Income Tax Act s.156.1",
        source_url="https://www.canada.ca/en/revenue-agency/services/tax/individuals/topics/about-your-tax-return/making-payments-individuals/paying-your-income-tax-instalments.html",
        verified="2026-07-12",
        review="legislative-watch",
        sanity={},
    ),
}


# =========================================================================
# Access helpers (L2 — fail-closed)
# =========================================================================


def tax_value(table: str, year: int):
    """Exact-year lookup. Missing year -> TaxDataError (fail-closed)."""
    entry = TABLES[table]
    values = entry["values"]
    if year in values:
        return values[year]
    if "terminal_value" in entry and year > max(values):
        return entry["terminal_value"]
    known = sorted(k for k in values if isinstance(k, int))
    raise TaxDataError(
        f"{entry['description']}: no figures loaded for {year} "
        f"(tables cover {known[0]}-{known[-1]}, verified {entry['verified']}, "
        f"TAX_DATA v{TAX_DATA_VERSION}). For future years, tables load once "
        f"official figures publish."
    )


def tax_value_or_latest(table: str, year: int):
    """(value, note). Known year -> (value, ""). Future year -> latest
    year's value plus a mandatory user-facing note (Constitution: never
    silently reuse stale rates — always say which year's figures were
    used). Past years below coverage -> TaxDataError (later-year figures
    are never applied backward)."""
    entry = TABLES[table]
    values = entry["values"]
    if year in values:
        return values[year], ""
    if "terminal_value" in entry and year > max(values):
        return entry["terminal_value"], ""
    years = sorted(k for k in values if isinstance(k, int))
    if year > years[-1]:
        return values[years[-1]], (
            f"Note: using {years[-1]} figures — {year} tables not yet loaded "
            f"(verified through {years[-1]}, TAX_DATA v{TAX_DATA_VERSION})."
        )
    raise TaxDataError(
        f"{entry['description']}: no figures for {year} — tables begin at "
        f"{years[0]} and later-year figures are never applied backward."
    )


def tax_data_footer(vintage_year=None) -> str:
    """Provenance + point-of-use liability footer for tax tool outputs."""
    vintage = f"{vintage_year} tables" if vintage_year else "current tables"
    return (
        "\n\n---\n"
        f"*Rates: {vintage} · verified {TAX_DATA_VERIFIED} · "
        f"TAX_DATA v{TAX_DATA_VERSION} · details: qb_tax_data_info*\n"
        "*Informational workpaper only — not tax, legal, or accounting "
        "advice. Rates and rules change and may not fit your situation. "
        "Verify against official IRS/CRA/state sources and confirm with a "
        "qualified tax professional before filing or relying on these "
        "figures; you are responsible for the accuracy and compliance of "
        "your filings.*"
    )


# =========================================================================
# L4 ledger access
# =========================================================================

_LEDGER_GENESIS_SEED = "accountingqb-tax-ledger-genesis-v1"


def iter_table_rows(name: str, entry: dict):
    """Yield (key, value) ledger-row pairs for one TABLES entry — the same
    decomposition the genesis seeder used, shared so tests can't drift."""
    v = entry["values"]
    if (
        entry.get("year_keyed")
        and isinstance(v, dict)
        and all(isinstance(k, int) for k in v)
    ):
        for year in sorted(v):
            yield str(year), v[year]
    elif name == "CPP":
        for year in sorted(v["params"]):
            yield f"{year}:params", v["params"][year]
        for k in ("basic_exemption", "rate_self", "cpp2_rate_self"):
            yield k, v[k]
    else:
        yield "-", v


def table_year_keys(entry: dict) -> list:
    """Year keys covered by a year_keyed table (handles CPP-style nesting)."""
    v = entry["values"]
    if isinstance(v, dict) and all(isinstance(k, int) for k in v):
        return sorted(v)
    if isinstance(v, dict) and isinstance(v.get("params"), dict):
        return sorted(v["params"])
    return []


def canonical_value(value):
    """JSON-normalize a registry value for ledger storage/comparison:
    dict keys become strings (JSON has no int keys), tuples become lists."""
    if isinstance(value, dict):
        return {str(k): canonical_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [canonical_value(v) for v in value]
    return value


def ledger_path() -> pathlib.Path:
    return pathlib.Path(__file__).parent / "tax_ledger.jsonl"


def load_ledger() -> list:
    """Parse the ledger. Returns [] if the file is missing (pre-genesis)."""
    p = ledger_path()
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def verify_ledger_chain(rows=None) -> bool:
    """Append-only by math: each row's prev_hash must equal the SHA-256 of
    the previous row's canonical line (genesis hashes the fixed seed)."""
    if rows is None:
        rows = load_ledger()
    prev = hashlib.sha256(_LEDGER_GENESIS_SEED.encode()).hexdigest()
    for row in rows:
        if row.get("prev_hash") != f"sha256:{prev}":
            return False
        canonical = json.dumps(row, sort_keys=True, separators=(",", ":"))
        prev = hashlib.sha256(canonical.encode()).hexdigest()
    return True


def public_tax_data() -> dict:
    """A PUBLIC, JSON-serializable summary of the tax-data registry — version,
    ledger status, per-table sources, and a few concrete highlight values.

    Built ENTIRELY from the live registry (TABLES / _STATUTORY_LIMITS /
    _STD_MILEAGE_CENTS / the ledger), so it can never drift from what the tools
    actually use — if a rate changes in the tables, this changes with it. Public
    statutory facts only; no taxpayer data. Powers the marketing site's
    provenance card so it's always accurate, and is safe to serve unauthenticated."""
    rows = load_ledger()
    superseded = {r["supersedes"] for r in rows if r.get("supersedes")}

    # Concrete highlight rows, computed from the real tables (never hand-typed).
    highlights = []
    m = _STATUTORY_LIMITS.get("meals_us")
    if m:
        highlights.append(
            {
                "label": f"Business meals — {int(round(m['factor'] * 100))}% deductible",
                "source": m["cite"],
                "jurisdiction": "US",
            }
        )
    if _STD_MILEAGE_CENTS:
        # Prefer the latest CLEAN full-year rate. Some years (e.g. 2026) are a
        # mid-year split with no single rate/citation — showing one number for
        # those would be inaccurate, so fall back to the most recent whole-year
        # value and cite the source segment that actually mentions that year.
        segs = [s.strip() for s in TABLES["STD_MILEAGE_CENTS"]["source"].split(";")]
        clean_years = [
            y
            for y in sorted(_STD_MILEAGE_CENTS, reverse=True)
            if sum(str(y) in s for s in segs) == 1
        ]
        yr = clean_years[0] if clean_years else max(_STD_MILEAGE_CENTS)
        cents = _STD_MILEAGE_CENTS[yr]
        seg = next((s for s in segs if str(yr) in s), segs[0])
        notice = seg.split("(")[0].strip()
        highlights.append(
            {
                "label": f"Standard mileage — {cents:g}¢/mi ({yr})",
                "source": f"IRS {notice}",
                "jurisdiction": "US",
            }
        )
    try:
        on = dict(TABLES["CA_SALES_TAX_REGIME"]["values"]).get("ON") or {}
        if on.get("hst"):
            highlights.append(
                {
                    "label": f"GST/HST (Ontario) — {int(round(on['hst'] * 100))}%",
                    "source": "CRA",
                    "jurisdiction": "CA",
                }
            )
    except Exception:
        pass

    tables = sorted(
        (
            {
                "key": k,
                "description": e["description"],
                "jurisdiction": e["jurisdiction"],
                "source": e["source"],
                "verified": e["verified"],
                "kind": e["kind"],
            }
            for k, e in TABLES.items()
        ),
        key=lambda x: (x["jurisdiction"], x["key"]),
    )

    return {
        "version": TAX_DATA_VERSION,
        "verified": TAX_DATA_VERIFIED,
        "table_count": len(TABLES),
        "jurisdictions": sorted({e["jurisdiction"] for e in TABLES.values()}),
        "ledger": {
            "rows": len(rows),
            "live": len(rows) - len(superseded),
            "superseded": len(superseded),
            "chain_ok": bool(verify_ledger_chain(rows)),
            "latest": max((r.get("verified_date") for r in rows), default=None),
        },
        "highlights": highlights,
        "tables": tables,
    }
