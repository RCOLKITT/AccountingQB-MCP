import { NextRequest, NextResponse } from "next/server";
import { currentUser } from "@clerk/nextjs/server";
import { getItem, updateItem, addLedger } from "@/lib/content/store";

async function admin() {
  const user = await currentUser();
  if (!user) return { error: "Unauthorized", status: 401 as const };
  if ((user.publicMetadata as { role?: string })?.role !== "admin")
    return { error: "Forbidden", status: 403 as const };
  return { email: user.emailAddresses[0]?.emailAddress || "admin" };
}

// POST /api/admin/content/[id]/publish — take an approved item live.
//   article      -> set published_at (renders at /blog/{slug})
//   linkedin/x   -> mark posted (store the posted URL the admin pastes)
//   email        -> use the Compose/send flow instead (campaign machinery);
//                   this endpoint just records that it was sent.
// Body (optional): { url } for social/email channel_result.
export async function POST(
  req: NextRequest,
  { params }: { params: Promise<{ id: string }> },
) {
  const auth = await admin();
  if ("error" in auth)
    return NextResponse.json({ error: auth.error }, { status: auth.status });
  const { id } = await params;

  const item = await getItem(id);
  if (!item) return NextResponse.json({ error: "Not found" }, { status: 404 });

  let body: { url?: string } = {};
  try {
    body = await req.json();
  } catch {
    /* body optional */
  }

  const now = new Date().toISOString();
  const patch: Record<string, unknown> = {
    status: "published",
    published_at: now,
  };

  if (item.type === "article") {
    if (!item.slug)
      return NextResponse.json(
        { error: "Article needs a slug before publishing" },
        { status: 400 },
      );
    patch.channel_result = { url: `/blog/${item.slug}`, published_at: now };
  } else {
    // social or email: record where/when it went out (admin-supplied).
    patch.channel_result = {
      url: body.url || null,
      posted_at: now,
      by: auth.email,
    };
  }

  try {
    const updated = await updateItem(id, patch);
    await addLedger(
      id,
      "published",
      auth.email,
      patch.channel_result as Record<string, unknown>,
    );
    return NextResponse.json({ item: updated });
  } catch (e) {
    console.error("content publish failed:", e);
    return NextResponse.json({ error: "Publish failed" }, { status: 500 });
  }
}
