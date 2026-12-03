/**
 * GET /.well-known/mcp.json
 * Agent-discovery document: tells AI agents that AccountingQB exposes a live
 * MCP tool endpoint and how to reach + authorize it. Honest by design — the
 * endpoint requires OAuth 2.1 (a paid license), so this advertises the real
 * authenticated surface rather than pretending to be an open anonymous tool
 * server. Points at the RFC 9728 protected-resource metadata on the connector
 * host, which in turn references the authorization server.
 */
export const dynamic = "force-static";

export function GET() {
  const body = {
    schema_version: "v1",
    name_for_human: "AccountingQB",
    name_for_model: "accountingqb",
    description_for_model:
      "QuickBooks Online bookkeeping, financial reporting, and US + Canadian tax-prep workpapers over the Model Context Protocol. 147 tools: reports (P&L, balance sheet, cash flow, trial balance, GL, AR/AP aging), bookkeeping cleanup (uncategorized, duplicates, anomalies, reconciliation, month-end close), transaction writes (invoices, bills, expenses, estimates, journal entries with Canadian GST/HST tax codes), and tax prep (US Schedule C / 1099 / quarterly estimates; Canada GST/HST, T2125, T2 GIFI, CCA, T4A, CPP instalments).",
    contact_email: "support@vasperacapital.com",
    legal_info_url: "https://accountingqb.com/terms",
    documentation_url: "https://accountingqb.com/setup-wizard",
    mcp: {
      endpoint: "https://mcp.accountingqb.com/mcp",
      transport: "streamable-http",
      authorization: "oauth2",
      // RFC 9728 — resource metadata references the authorization server.
      protected_resource_metadata:
        "https://mcp.accountingqb.com/.well-known/oauth-protected-resource",
      note: "Requires an active AccountingQB license (14-day free trial). Agents authenticate via OAuth 2.1 (PKCE); tools/list is available after authorization.",
    },
  };
  return new Response(JSON.stringify(body, null, 2), {
    headers: {
      "content-type": "application/json",
      "cache-control": "public, max-age=3600",
    },
  });
}
