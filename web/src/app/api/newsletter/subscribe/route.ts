import { NextRequest, NextResponse } from "next/server";
import { getSupabase } from "@/lib/supabase";
import { isSuppressed } from "@/lib/emails/unsubscribe";
import {
  getNewsletterLimiter,
  getClientIP,
  rateLimitResponse,
  isRateLimitingEnabled,
} from "@/lib/ratelimit";

// Public newsletter signup. Rate-limited per IP; validates the email; honors the
// suppression list; single opt-in (we always include a compliant unsubscribe at
// send time). Idempotent upsert.
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const SOURCES = new Set(["blog", "footer", "home", "unknown"]);

export async function POST(req: NextRequest) {
  if (isRateLimitingEnabled()) {
    const ip = getClientIP(req);
    const { success, reset } = await getNewsletterLimiter().limit(ip);
    if (!success) return rateLimitResponse(reset);
  }

  let body;
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "Invalid request" }, { status: 400 });
  }
  const email = String(body.email || "")
    .trim()
    .toLowerCase();
  const source = SOURCES.has(String(body.source))
    ? String(body.source)
    : "unknown";

  if (!EMAIL_RE.test(email))
    return NextResponse.json(
      { error: "Enter a valid email address" },
      { status: 400 },
    );

  // Respect prior unsubscribes — don't silently re-add someone who opted out.
  if (await isSuppressed(email))
    return NextResponse.json({
      ok: true,
      note: "already unsubscribed — not re-added",
    });

  const { error } = await getSupabase()
    .from("newsletter_subscribers")
    .upsert({ email, source }, { onConflict: "email", ignoreDuplicates: true });
  if (error) {
    console.error("newsletter subscribe failed:", error);
    return NextResponse.json({ error: "Could not subscribe" }, { status: 500 });
  }
  return NextResponse.json({ ok: true });
}
