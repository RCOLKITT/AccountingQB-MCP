import { NextRequest, NextResponse } from "next/server";
import { currentUser } from "@clerk/nextjs/server";
import { randomUUID } from "crypto";
import { generateVariant } from "@/lib/content/generate";
import { assembleSources } from "@/lib/content/sources";
import { insertDrafts, listItems } from "@/lib/content/store";
import { getPillar } from "@/lib/content/pillars";
import { CONTENT_TYPES, type ContentType } from "@/lib/content/types";

async function requireAdmin() {
  const user = await currentUser();
  if (!user) return { error: "Unauthorized", status: 401 as const };
  if ((user.publicMetadata as { role?: string })?.role !== "admin")
    return { error: "Forbidden", status: 403 as const };
  return { email: user.emailAddresses[0]?.emailAddress || "admin" };
}

// GET /api/admin/content?status=&type= — list items for the studio.
export async function GET(req: NextRequest) {
  const auth = await requireAdmin();
  if ("error" in auth)
    return NextResponse.json({ error: auth.error }, { status: auth.status });
  const sp = req.nextUrl.searchParams;
  try {
    const items = await listItems({
      status: sp.get("status") || undefined,
      type: sp.get("type") || undefined,
    });
    return NextResponse.json({ items });
  } catch (e) {
    console.error("content list failed:", e);
    return NextResponse.json({ error: "List failed" }, { status: 500 });
  }
}

// POST /api/admin/content — generate drafts for a pillar across channels.
// Body: { pillar, types?: ContentType[], topic?, changelogVersion? }
export async function POST(req: NextRequest) {
  const auth = await requireAdmin();
  if ("error" in auth)
    return NextResponse.json({ error: auth.error }, { status: auth.status });

  let body;
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "Invalid JSON" }, { status: 400 });
  }
  const pillar = String(body.pillar || "");
  if (!getPillar(pillar))
    return NextResponse.json({ error: "Unknown pillar" }, { status: 400 });
  const types: ContentType[] = Array.isArray(body.types)
    ? body.types.filter((t: string) => CONTENT_TYPES.includes(t as ContentType))
    : ["article"];
  if (types.length === 0)
    return NextResponse.json(
      { error: "No channels selected" },
      { status: 400 },
    );

  const sources = assembleSources({
    pillar,
    topic: body.topic ? String(body.topic) : undefined,
    changelogVersion: body.changelogVersion
      ? String(body.changelogVersion)
      : undefined,
  });

  try {
    // Generate all requested channels from the SAME grounding sources.
    const results = await Promise.all(
      types.map((type) => generateVariant({ type, pillar, sources })),
    );
    const flagged: Record<number, string[]> = {};
    results.forEach((r, i) => {
      if (r.unsourced.length) flagged[i] = r.unsourced;
    });
    const items = await insertDrafts({
      variants: results.map((r) => r.variant),
      sources,
      groupId: randomUUID(),
      createdBy: auth.email,
      flagged,
    });
    return NextResponse.json({ items, flagged });
  } catch (e) {
    console.error("content generate failed:", e);
    return NextResponse.json({ error: "Generation failed" }, { status: 500 });
  }
}
