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

const EDITABLE = [
  "title",
  "slug",
  "description",
  "body",
  "structured",
  "tags",
  "og_image",
];

// PATCH /api/admin/content/[id] — edit fields and/or move status.
// Body: { action?: 'approve'|'edit', scheduled_for?, ...editable fields }
export async function PATCH(
  req: NextRequest,
  { params }: { params: Promise<{ id: string }> },
) {
  const auth = await admin();
  if ("error" in auth)
    return NextResponse.json({ error: auth.error }, { status: auth.status });
  const { id } = await params;

  let body;
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "Invalid JSON" }, { status: 400 });
  }
  const item = await getItem(id);
  if (!item) return NextResponse.json({ error: "Not found" }, { status: 404 });

  const patch: Record<string, unknown> = {};
  for (const k of EDITABLE) if (k in body) patch[k] = body[k];

  const action = String(body.action || "edit");
  if (action === "approve") {
    const scheduledFor = body.scheduled_for
      ? new Date(String(body.scheduled_for)).toISOString()
      : null;
    patch.status = scheduledFor ? "scheduled" : "approved";
    patch.scheduled_for = scheduledFor;
  }

  try {
    const updated = await updateItem(id, patch);
    await addLedger(id, action, auth.email, {
      status: patch.status,
      scheduled_for: patch.scheduled_for,
    });
    return NextResponse.json({ item: updated });
  } catch (e) {
    console.error("content patch failed:", e);
    return NextResponse.json({ error: "Update failed" }, { status: 500 });
  }
}
