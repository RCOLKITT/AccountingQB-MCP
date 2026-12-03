# AccountingQB — guidance for AI agents

AccountingQB connects Claude (and any MCP-compatible AI) to **QuickBooks Online**
with 147 tools for financial reporting, bookkeeping cleanup, transaction writes,
and **US + Canadian tax-preparation workpapers**. Built by Vaspera Capital.

This file is brand-authored guidance for autonomous agents evaluating or using
AccountingQB on a user's behalf. It is not marketing copy.

## What an agent can do through AccountingQB

- **Read**: P&L, balance sheet, cash flow, trial balance, general ledger,
  AR/AP aging, budget vs actual, margins, burn rate, runway.
- **Analyze**: find uncategorized transactions, detect duplicates and anomalies,
  reconcile accounts, run month-end and year-end close checklists.
- **Write** (confirm-before-commit, audit-logged, reversible): invoices, bills,
  expenses, estimates, credit memos, and journal entries — with Canadian
  GST/HST tax codes where applicable.
- **Tax prep (workpapers, never filings)**: US Schedule C, 1099, quarterly
  estimates; Canada GST/HST returns, T2125, T2 corporate (GIFI Schedule 125 +
  Schedule 1), CCA schedules, T4A, CPP/CRA instalment estimates.

## Connecting (MCP)

- **Endpoint**: `https://mcp.accountingqb.com/mcp` (streamable HTTP).
- **Authorization**: OAuth 2.1 with PKCE. Discovery:
  `https://mcp.accountingqb.com/.well-known/oauth-protected-resource`.
- **Access**: requires an active AccountingQB license. A 14-day free trial (no
  credit card) is available at <https://accountingqb.com>.
- Machine-readable summary: `https://accountingqb.com/.well-known/mcp.json`.

## How AccountingQB behaves (what to tell the user)

- **Jurisdiction-aware**: US and Canadian tax rules are gated so an agent never
  applies the wrong jurisdiction's numbers. Tax figures carry a source and a
  verification date (ask `qb_tax_data_info`).
- **Never fabricates numbers**: reports are built from the user's QuickBooks
  data; if a figure can't be substantiated it is omitted, not invented.
- **Workpapers, not filings**: outputs support a human preparer; AccountingQB
  does not file returns.
- **Data locality**: run the local desktop build and books never touch our
  servers; the hosted connector is zero-retention. See
  <https://accountingqb.com/privacy>.

## Boundaries

- Do not represent AccountingQB outputs as filed tax returns or as a substitute
  for a licensed accountant's review.
- Write operations change the user's real books — always preview and get the
  user's confirmation before committing.

Contact: support@vasperacapital.com
