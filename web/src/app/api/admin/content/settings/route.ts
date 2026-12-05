import { NextRequest, NextResponse } from "next/server";
import { currentUser } from "@clerk/nextjs/server";
import { getSettings, setSettings } from "@/lib/content/store";
import { CONTENT_TYPES } from "@/lib/content/types";
import { PILLARS } from "@/lib/content/pillars";

async function admin() {
  const user = await currentUser();
  if (!user) return { error: "Unauthorized", status: 401 as const };
  if ((user.publicMetadata as { role?: string })?.role !== "admin")
    return { error: "Forbidden", status: 403 as const };
  return { ok: true };
}

const VALID_KEYS = new Set(
  PILLARS.flatMap((p) => CONTENT_TYPES.map((t) => `${t}:${p.id}`)),
);

// GET  /api/admin/content/settings — read autopilot flag + allow-list.
export async function GET() {
  const auth = await admin();
  if ("error" in auth)
    return NextResponse.json({ error: auth.error }, { status: auth.status });
  return NextResponse.json({ settings: await getSettings() });
}

// PATCH /api/admin/content/settings — update autopilot flag and/or allow-list.
// Body: { autopilot?: boolean, autopilot_allow?: string[] }
export async function PATCH(req: NextRequest) {
  const auth = await admin();
  if ("error" in auth)
    return NextResponse.json({ error: auth.error }, { status: auth.status });

  let body;
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "Invalid JSON" }, { status: 400 });
  }

  const patch: { autopilot?: boolean; autopilot_allow?: string[] } = {};
  if (typeof body.autopilot === "boolean") patch.autopilot = body.autopilot;
  if (Array.isArray(body.autopilot_allow)) {
    // Only accept known type:pillar keys — reject typos / injection.
    patch.autopilot_allow = body.autopilot_allow.filter(
      (k: string) => typeof k === "string" && VALID_KEYS.has(k),
    );
  }
  if (Object.keys(patch).length === 0)
    return NextResponse.json({ error: "Nothing to update" }, { status: 400 });

  try {
    return NextResponse.json({ settings: await setSettings(patch) });
  } catch (e) {
    console.error("content settings update failed:", e);
    return NextResponse.json({ error: "Update failed" }, { status: 500 });
  }
}
