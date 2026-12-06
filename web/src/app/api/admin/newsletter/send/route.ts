import { NextRequest, NextResponse } from "next/server";
import { currentUser } from "@clerk/nextjs/server";
import { getSupabase } from "@/lib/supabase";
import { sendEmail } from "@/lib/emails/send-email";
import {
  campaignEmail,
  type CampaignContent,
} from "@/lib/emails/templates/campaign";
import { filterSuppressed } from "@/lib/emails/unsubscribe";
import { mergeAudience } from "@/lib/content/audience";
import { getItem, updateItem, addLedger } from "@/lib/content/store";

// Send a newsletter issue to the full audience: customers + churned leads
// (licenses active/trialing/canceled/expired) UNION public subscribers,
// de-duped, minus unsubscribers. Throttled into email_schedules (email_type
// 'newsletter'); the process-emails cron renders + sends with the compliant
// footer. Subscribers have no license → scheduled with a null license_key and
// the recipient email in metadata.
const NL_STATUSES = ["active", "trialing", "canceled", "expired"];

export async function POST(req: NextRequest) {
  const user = await currentUser();
  if (!user)
    return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
  if ((user.publicMetadata as { role?: string })?.role !== "admin")
    return NextResponse.json({ error: "Forbidden" }, { status: 403 });
  const adminEmail = user.emailAddresses[0]?.emailAddress || "";

  let body;
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "Invalid JSON" }, { status: 400 });
  }
  const contentId = String(body.contentId || "");
  const mode = String(body.mode || "dryRun");
  const perHour = Math.max(1, Math.min(500, Number(body.perHour) || 120));

  const item = await getItem(contentId);
  if (!item || item.type !== "email")
    return NextResponse.json(
      { error: "Newsletter email item not found" },
      { status: 404 },
    );
  const content = item.structured as unknown as CampaignContent;
  if (!content?.subject || !content.paragraphs?.length)
    return NextResponse.json(
      { error: "This issue has no subject/body" },
      { status: 400 },
    );

  const supabase = getSupabase();

  // Test → admin inbox.
  if (mode === "test") {
    if (!adminEmail)
      return NextResponse.json({ error: "No admin email" }, { status: 400 });
    const { subject, html } = campaignEmail(content, adminEmail);
    const r = await sendEmail({
      to: adminEmail,
      subject: `[TEST] ${subject}`,
      html,
    });
    return NextResponse.json({ test: true, to: adminEmail, ok: r.success });
  }

  // Resolve audience.
  const { data: lic } = await supabase
    .from("licenses")
    .select("key, email")
    .eq("is_test", false)
    .in("status", NL_STATUSES)
    .not("email", "is", null)
    .limit(10000);
  const { data: subs } = await supabase
    .from("newsletter_subscribers")
    .select("email")
    .limit(10000);

  const licenseEmails = (lic || []).map((r) => r.email as string);
  const subEmails = (subs || []).map((r) => r.email as string);
  const suppressedSet = await filterSuppressed([
    ...licenseEmails,
    ...subEmails,
  ]);
  const eligible = mergeAudience(licenseEmails, subEmails, suppressedSet);

  // email -> license_key (null for pure subscribers), for the schedule rows.
  const keyByEmail = new Map<string, string>();
  for (const r of lic || []) {
    const e = (r.email as string).trim().toLowerCase();
    if (!keyByEmail.has(e)) keyByEmail.set(e, r.key as string);
  }

  if (mode === "dryRun") {
    return NextResponse.json({
      dryRun: true,
      licenses: licenseEmails.length,
      subscribers: subEmails.length,
      suppressed: suppressedSet.size,
      eligible: eligible.length,
    });
  }
  if (mode !== "send")
    return NextResponse.json({ error: "Invalid mode" }, { status: 400 });
  if (!eligible.length)
    return NextResponse.json(
      { error: "No eligible recipients" },
      { status: 400 },
    );

  const nowMs = Date.now();
  const gapMs = (60 * 60 * 1000) / perHour;
  const rows = eligible.map((email, i) => ({
    license_key: keyByEmail.get(email) ?? null,
    email_type: "newsletter",
    scheduled_for: new Date(nowMs + i * gapMs).toISOString(),
    metadata: { ...content, email, newsletter: true, sentBy: adminEmail },
  }));

  let scheduled = 0;
  for (let i = 0; i < rows.length; i += 200) {
    const { error } = await supabase
      .from("email_schedules")
      .insert(rows.slice(i, i + 200));
    if (error) {
      console.error("Newsletter schedule insert failed:", error);
      return NextResponse.json(
        { error: "Failed to schedule", scheduled },
        { status: 500 },
      );
    }
    scheduled += Math.min(200, rows.length - i);
  }

  await updateItem(contentId, {
    status: "published",
    published_at: new Date().toISOString(),
    channel_result: { scheduled, by: adminEmail },
  });
  await addLedger(contentId, "sent", adminEmail, { scheduled, perHour });

  return NextResponse.json({
    sent: true,
    scheduled,
    perHour,
    approxHours: Math.ceil(scheduled / perHour),
  });
}
