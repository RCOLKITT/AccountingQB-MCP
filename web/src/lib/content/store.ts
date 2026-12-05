import { getSupabase } from "@/lib/supabase";
import type { ContentItem, GeneratedVariant, Source } from "./types";

// Persistence for the content engine. Every status change also writes a
// content_ledger row so the studio has a full audit trail (incl. autopilot).

export async function addLedger(
  contentId: string,
  action: string,
  actor: string,
  detail?: Record<string, unknown>,
): Promise<void> {
  await getSupabase()
    .from("content_ledger")
    .insert({ content_id: contentId, action, actor, detail: detail || {} });
}

// Insert a batch of generated channel variants that were produced together.
export async function insertDrafts(opts: {
  variants: GeneratedVariant[];
  sources: Source[];
  groupId: string;
  createdBy: string;
  flagged?: Record<number, string[]>; // index -> unsourced numbers
}): Promise<ContentItem[]> {
  const sb = getSupabase();
  const rows = opts.variants.map((v) => ({
    type: v.type,
    pillar: v.pillar,
    status: "draft",
    title: v.title ?? null,
    slug: v.slug ?? null,
    description: v.description ?? null,
    body: v.body ?? null,
    structured: v.structured ?? null,
    tags: v.tags ?? null,
    sources: opts.sources,
    group_id: opts.groupId,
    created_by: opts.createdBy,
  }));
  const { data, error } = await sb
    .from("content_items")
    .insert(rows)
    .select("*");
  if (error) throw new Error(error.message);
  const items = (data || []) as ContentItem[];
  await Promise.all(
    items.map((it, i) =>
      addLedger(it.id, "generated", opts.createdBy, {
        unsourced: opts.flagged?.[i] || [],
      }),
    ),
  );
  return items;
}

export async function listItems(filter?: {
  status?: string;
  type?: string;
}): Promise<ContentItem[]> {
  let q = getSupabase()
    .from("content_items")
    .select("*")
    .order("created_at", { ascending: false })
    .limit(200);
  if (filter?.status) q = q.eq("status", filter.status);
  if (filter?.type) q = q.eq("type", filter.type);
  const { data, error } = await q;
  if (error) throw new Error(error.message);
  return (data || []) as ContentItem[];
}

export async function getItem(id: string): Promise<ContentItem | null> {
  const { data } = await getSupabase()
    .from("content_items")
    .select("*")
    .eq("id", id)
    .maybeSingle();
  return (data as ContentItem) || null;
}

export async function updateItem(
  id: string,
  patch: Record<string, unknown>,
): Promise<ContentItem | null> {
  const { data, error } = await getSupabase()
    .from("content_items")
    .update(patch)
    .eq("id", id)
    .select("*")
    .maybeSingle();
  if (error) throw new Error(error.message);
  return (data as ContentItem) || null;
}

export interface ContentSettingsRow {
  autopilot: boolean;
  autopilot_allow: string[];
}

export async function getSettings(): Promise<ContentSettingsRow> {
  const { data } = await getSupabase()
    .from("content_settings")
    .select("autopilot, autopilot_allow")
    .eq("id", 1)
    .maybeSingle();
  return {
    autopilot: data?.autopilot ?? false,
    autopilot_allow: data?.autopilot_allow ?? [],
  };
}

export async function setSettings(
  patch: Partial<ContentSettingsRow>,
): Promise<ContentSettingsRow> {
  const { data, error } = await getSupabase()
    .from("content_settings")
    .update({ ...patch, updated_at: new Date().toISOString() })
    .eq("id", 1)
    .select("autopilot, autopilot_allow")
    .maybeSingle();
  if (error) throw new Error(error.message);
  return {
    autopilot: data?.autopilot ?? false,
    autopilot_allow: data?.autopilot_allow ?? [],
  };
}
