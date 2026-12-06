import { NextRequest, NextResponse } from "next/server";
import { randomUUID } from "crypto";
import { getSupabase } from "@/lib/supabase";
import { generateNewsletter, issueSlug } from "@/lib/content/newsletter";
import { insertDrafts } from "@/lib/content/store";

// Weekly: auto-DRAFT the newsletter (web issue + email digest) grounded on the
// last 7 days of ships + the upcoming tax deadline. Approval-gated — never sends
// or publishes. Idempotent: skips if this week's issue slug already exists.
export async function GET(req: NextRequest) {
  const authHeader = req.headers.get("authorization");
  const cronSecret = process.env.CRON_SECRET;
  if (cronSecret && authHeader !== `Bearer ${cronSecret}`) {
    return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
  }

  const now = new Date();
  const slug = issueSlug(now);
  const sb = getSupabase();

  const { data: existing } = await sb
    .from("content_items")
    .select("id")
    .eq("type", "article")
    .eq("slug", slug)
    .maybeSingle();
  if (existing) {
    return NextResponse.json({
      ok: true,
      skipped: "issue already exists",
      slug,
    });
  }

  const since = new Date(now.getTime() - 7 * 86400000);
  try {
    const draft = await generateNewsletter(now, since);
    const items = await insertDrafts({
      variants: draft.variants,
      sources: draft.sources,
      groupId: randomUUID(),
      createdBy: "system",
      flagged: draft.unsourced,
    });
    return NextResponse.json({ ok: true, slug, drafted: items.length });
  } catch (e) {
    console.error("newsletter draft failed:", e);
    return NextResponse.json({ error: "Draft failed" }, { status: 500 });
  }
}
