import { NextRequest, NextResponse } from "next/server";
import { getSupabase } from "@/lib/supabase";
import { sendEmail } from "@/lib/emails/send-email";

/**
 * GET /api/cron/tenant-audit
 *
 * Continuous proof of tenant isolation. A customer's QuickBooks books are
 * isolated by license_key: the connector only ever reaches companies connected
 * to the authenticated license, and the dashboard resolves licenses by the
 * owner's email. This cron turns "we checked once" into "we check every hour"
 * by looking for the two shapes that would mean cross-tenant exposure:
 *
 *   1. A single QuickBooks company (realm) connected to licenses owned by
 *      DIFFERENT emails — i.e. one company's books reachable from two
 *      customers. (The SAME owner holding two of their own licenses — a
 *      renewal/churn — is expected and NOT flagged.)
 *   2. An oauth_tokens row whose license_key has no licenses row at all —
 *      an orphaned connection owned by nobody.
 *
 * Findings email ryan@ (alertTo) with a 6h cooldown via watchdog_state, so a
 * clean audit is silent and a real finding pages (and keeps paging until fixed).
 * Protected by CRON_SECRET. Read-only — it never mutates tenant data.
 */

const RE_ALERT_COOLDOWN_MS = 6 * 60 * 60 * 1000;
const PAGE = 1000;

interface TokenRow {
  realm_id: string;
  license_key: string;
  company_name: string | null;
}
interface LicenseRow {
  key: string;
  email: string | null;
}

// Paginated fetch so a >1000-row table is never silently truncated (the kind of
// undercount that would make an audit lie about coverage).
async function fetchAll<T>(
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  table: any,
  columns: string,
): Promise<T[]> {
  const out: T[] = [];
  for (let from = 0; ; from += PAGE) {
    const { data, error } = await table
      .select(columns)
      .range(from, from + PAGE - 1);
    if (error) throw new Error(error.message);
    const rows = (data as T[]) || [];
    out.push(...rows);
    if (rows.length < PAGE) break;
  }
  return out;
}

export async function GET(req: NextRequest) {
  const cronSecret = process.env.CRON_SECRET;
  if (
    cronSecret &&
    req.headers.get("authorization") !== `Bearer ${cronSecret}`
  ) {
    return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
  }

  const alertTo = process.env.WATCHDOG_ALERT_EMAIL || "ryan@vasperacapital.com";
  const supabase = getSupabase();
  const nowIso = new Date().toISOString();
  const nowMs = Date.now();

  const tokens = await fetchAll<TokenRow>(
    supabase.from("oauth_tokens"),
    "realm_id, license_key, company_name",
  );
  const licenses = await fetchAll<LicenseRow>(
    supabase.from("licenses"),
    "key, email",
  );

  const emailByKey = new Map<string, string>();
  for (const l of licenses)
    emailByKey.set(l.key, (l.email || "").trim().toLowerCase());

  // (1) realm → set of distinct owner emails; flag any with >1.
  const ownersByRealm = new Map<string, Set<string>>();
  const nameByRealm = new Map<string, string>();
  // (2) tokens whose license_key has no licenses row.
  const orphans: TokenRow[] = [];

  for (const t of tokens) {
    if (!emailByKey.has(t.license_key)) {
      orphans.push(t);
      continue;
    }
    const owner = emailByKey.get(t.license_key) || "(no-email)";
    if (!ownersByRealm.has(t.realm_id))
      ownersByRealm.set(t.realm_id, new Set());
    ownersByRealm.get(t.realm_id)!.add(owner);
    if (t.company_name) nameByRealm.set(t.realm_id, t.company_name);
  }

  const crossTenant = [...ownersByRealm.entries()]
    .filter(([, owners]) => owners.size > 1)
    .map(([realm, owners]) => ({
      realm,
      company: nameByRealm.get(realm) || "(unknown)",
      distinctOwners: owners.size,
    }));

  const findings = {
    crossTenantRealms: crossTenant.length,
    orphanTokens: orphans.length,
  };
  const clean = crossTenant.length === 0 && orphans.length === 0;

  // Cooldown + state via watchdog_state (no new table). healthy=clean.
  const { data: prevRows } = await supabase
    .from("watchdog_state")
    .select("healthy, last_alert_at")
    .eq("check_name", "tenant_isolation");
  const prev = (prevRows || [])[0] as
    { healthy: boolean; last_alert_at: string | null } | undefined;
  const lastAlertMs = prev?.last_alert_at
    ? new Date(prev.last_alert_at).getTime()
    : 0;

  let alerted = false;
  if (!clean) {
    const shouldAlert =
      prev?.healthy !== false || // first time it goes bad
      !prev?.last_alert_at ||
      nowMs - lastAlertMs >= RE_ALERT_COOLDOWN_MS;
    if (shouldAlert) {
      await sendEmail({
        to: alertTo,
        subject: `🔴 [AccountingQB] Tenant-isolation audit found ${
          crossTenant.length
        } cross-tenant + ${orphans.length} orphan connection(s)`,
        html: auditHtml(crossTenant, orphans, nowIso),
      });
      alerted = true;
      await supabase.from("event_logs").insert({
        event_type: "tenant_audit",
        action: "cross_tenant_detected",
        payload: findings,
        success: false,
        error_message: `cross-tenant realms=${crossTenant.length}, orphan tokens=${orphans.length}`,
        processed_at: nowIso,
      });
    }
  } else if (prev && prev.healthy === false) {
    // Was flagged, now clean → one recovery note.
    await sendEmail({
      to: alertTo,
      subject: `🟢 [AccountingQB] Tenant-isolation audit is clean again`,
      html: `<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;font-size:15px;color:#111"><h2>🟢 Tenant isolation: clean</h2><p>No company is reachable from more than one owner, and there are no orphaned connections.</p><p style="color:#888;font-size:12px">${nowIso}</p></div>`,
    });
    alerted = true;
  }

  await supabase.from("watchdog_state").upsert(
    {
      check_name: "tenant_isolation",
      healthy: clean,
      consecutive_failures: clean
        ? 0
        : (crossTenant.length || 0) + orphans.length,
      last_status: clean
        ? "clean"
        : `${crossTenant.length} cross-tenant, ${orphans.length} orphan`,
      last_change: nowIso,
      last_alert_at: alerted ? nowIso : (prev?.last_alert_at ?? null),
      updated_at: nowIso,
    },
    { onConflict: "check_name" },
  );

  return NextResponse.json({
    ok: clean,
    findings,
    scanned: { tokens: tokens.length, licenses: licenses.length },
    at: nowIso,
  });
}

function auditHtml(
  crossTenant: Array<{
    realm: string;
    company: string;
    distinctOwners: number;
  }>,
  orphans: TokenRow[],
  at: string,
): string {
  const ct = crossTenant.length
    ? `<h3 style="margin:16px 0 4px;color:#b00">Companies reachable from >1 owner (${crossTenant.length})</h3>` +
      crossTenant
        .map(
          (c) =>
            `<div><code>${c.company}</code> — realm …${c.realm.slice(
              -4,
            )} reachable from <b>${c.distinctOwners}</b> different owner emails</div>`,
        )
        .join("")
    : "";
  const orph = orphans.length
    ? `<h3 style="margin:16px 0 4px;color:#b00">Orphaned connections (${orphans.length})</h3>` +
      orphans
        .map(
          (o) =>
            `<div><code>${
              o.company_name || "(unknown)"
            }</code> — license …${o.license_key.slice(
              -4,
            )} has no licenses row</div>`,
        )
        .join("")
    : "";
  return `<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;font-size:15px;color:#111">
    <h2 style="margin:0 0 8px">🔴 Tenant-isolation audit found something</h2>
    <p style="margin:0 0 4px;color:#444">The hourly audit detected a connection shape that could mean cross-tenant exposure. Investigate before it can be acted on.</p>
    ${ct}${orph}
    <p style="margin:16px 0 0;color:#888;font-size:12px">Detected ${at}. Re-alerts at most every 6h while unresolved; a recovery note when clean.</p>
  </div>`;
}
