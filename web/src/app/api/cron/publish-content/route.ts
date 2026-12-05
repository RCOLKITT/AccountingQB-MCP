import { NextRequest, NextResponse } from "next/server";
import { getSupabase } from "@/lib/supabase";
import { addLedger, getSettings } from "@/lib/content/store";
import { canAutopublish } from "@/lib/content/gate";
import type { Source } from "@/lib/content/types";

// Publishes due content. Two passes:
//  1. SCHEDULED articles whose scheduled_for has arrived → go live.
//  2. AUTOPILOT (default OFF): when the owner has flipped the flag and
//     allow-listed a type:pillar, auto-approve + publish qualifying ARTICLE
//     drafts. Social/email autopilot waits for Phase 1.5 (API posting / cohort).
// Articles are the only channel we can fully publish server-side today.

export async function GET(req: NextRequest) {
  const authHeader = req.headers.get("authorization");
  const cronSecret = process.env.CRON_SECRET;
  if (cronSecret && authHeader !== `Bearer ${cronSecret}`) {
    return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
  }

  const sb = getSupabase();
  const now = new Date().toISOString();
  let publishedScheduled = 0;
  let publishedAuto = 0;

  // Pass 1: due scheduled articles.
  const { data: due } = await sb
    .from("content_items")
    .select("id, slug")
    .eq("type", "article")
    .eq("status", "scheduled")
    .not("scheduled_for", "is", null)
    .lte("scheduled_for", now)
    .limit(50);
  for (const it of due || []) {
    await sb
      .from("content_items")
      .update({
        status: "published",
        published_at: now,
        channel_result: { url: `/blog/${it.slug}`, published_at: now },
      })
      .eq("id", it.id);
    await addLedger(it.id, "published", "system", { via: "scheduled" });
    publishedScheduled++;
  }

  // Pass 2: autopilot (no-op while the flag is OFF).
  const settings = await getSettings();
  if (settings.autopilot) {
    const { data: drafts } = await sb
      .from("content_items")
      .select("id, type, pillar, slug, sources")
      .eq("type", "article")
      .eq("status", "draft")
      .limit(50);
    for (const it of drafts || []) {
      if (!it.slug) continue;
      const decision = canAutopublish(
        {
          type: "article",
          pillar: it.pillar,
          sources: (it.sources as Source[]) || [],
        },
        settings,
      );
      if (!decision.auto) continue;
      await sb
        .from("content_items")
        .update({
          status: "published",
          published_at: now,
          channel_result: { url: `/blog/${it.slug}`, published_at: now },
        })
        .eq("id", it.id);
      await addLedger(it.id, "published", "autopilot", {
        reason: decision.reason,
      });
      publishedAuto++;
    }
  }

  return NextResponse.json({
    ok: true,
    publishedScheduled,
    publishedAuto,
    autopilot: settings.autopilot,
  });
}
