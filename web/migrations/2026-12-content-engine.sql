-- Content engine: the admin "Content Studio" — generated, approval-gated,
-- multi-channel (article / email / linkedin / x) content with a hash of its
-- real grounding sources (anti-fabrication audit) and an append-only ledger.
-- Autopilot is a settings flag (default OFF); see content_settings.

CREATE TABLE IF NOT EXISTS content_items (
  id             UUID DEFAULT gen_random_uuid() PRIMARY KEY,
  type           TEXT NOT NULL,            -- 'article' | 'email' | 'linkedin' | 'x'
  pillar         TEXT NOT NULL,            -- see lib/content/pillars.ts
  status         TEXT NOT NULL DEFAULT 'draft',
                 -- 'draft' | 'approved' | 'scheduled' | 'published' | 'failed'
  -- Content payload (shape varies by type):
  title          TEXT,
  slug           TEXT,                     -- articles only; URL /blog/{slug}
  description    TEXT,                     -- meta/summary/preheader
  body           TEXT,                     -- markdown/HTML (article) or text (social)
  structured     JSONB,                    -- email: {subject,preheader,paragraphs,bullets,ctaText,ctaUrl,signoff}
  tags           TEXT[],
  og_image       TEXT,
  -- Grounding (anti-fabrication audit): the real inputs this item was built from.
  sources        JSONB NOT NULL DEFAULT '[]'::jsonb,
  -- Lifecycle:
  group_id       UUID,                     -- links channel variants generated together
  scheduled_for  TIMESTAMPTZ,
  published_at   TIMESTAMPTZ,
  channel_result JSONB,                    -- {url, id, posted_at, ...} after publish/mark-posted
  created_by     TEXT,                     -- admin email or 'system'
  created_at     TIMESTAMPTZ DEFAULT now(),
  updated_at     TIMESTAMPTZ DEFAULT now()
);
-- Only one published article per slug; drafts may share a null/duplicate slug.
CREATE UNIQUE INDEX IF NOT EXISTS idx_content_article_slug
  ON content_items (slug) WHERE type = 'article' AND slug IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_content_status ON content_items (status);
CREATE INDEX IF NOT EXISTS idx_content_type_status ON content_items (type, status);
CREATE INDEX IF NOT EXISTS idx_content_published ON content_items (published_at)
  WHERE published_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_content_group ON content_items (group_id);

ALTER TABLE content_items ENABLE ROW LEVEL SECURITY;

CREATE TRIGGER set_content_items_updated_at
  BEFORE UPDATE ON content_items
  FOR EACH ROW
  EXECUTE FUNCTION update_updated_at_column();

-- Append-only audit of every state change (generated/approved/scheduled/
-- published/failed/reverted). actor='autopilot' when the flag auto-approved.
CREATE TABLE IF NOT EXISTS content_ledger (
  id         UUID DEFAULT gen_random_uuid() PRIMARY KEY,
  content_id UUID NOT NULL REFERENCES content_items(id) ON DELETE CASCADE,
  action     TEXT NOT NULL,
  actor      TEXT NOT NULL,                -- admin email | 'system' | 'autopilot'
  detail     JSONB,
  created_at TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_content_ledger_item ON content_ledger (content_id);
ALTER TABLE content_ledger ENABLE ROW LEVEL SECURITY;

-- Single-row settings: autopilot flag + per-(channel,pillar) allow-list.
-- OFF by default — every item waits for a human approve until the owner trusts it.
CREATE TABLE IF NOT EXISTS content_settings (
  id              INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  autopilot       BOOLEAN NOT NULL DEFAULT false,
  -- allow-list of "type:pillar" strings autopilot may auto-publish, e.g.
  -- ["linkedin:build-in-public","email:feature"]. tax/canada pillars are
  -- additionally blocked by the high-risk rail in lib/content/gate.ts.
  autopilot_allow TEXT[] NOT NULL DEFAULT '{}',
  updated_at      TIMESTAMPTZ DEFAULT now()
);
INSERT INTO content_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
ALTER TABLE content_settings ENABLE ROW LEVEL SECURITY;
