-- Weekly newsletter: public subscriber list (customers live in `licenses`; this
-- is for future-customers who opt in without a trial). Suppression is honored
-- via email_unsubscribes at send time, same as campaigns.
CREATE TABLE IF NOT EXISTS newsletter_subscribers (
  email      TEXT PRIMARY KEY,
  source     TEXT,                          -- 'blog' | 'footer' | 'admin' | ...
  confirmed  BOOLEAN NOT NULL DEFAULT true,  -- single opt-in; unsubscribe honored
  created_at TIMESTAMPTZ DEFAULT now()
);
ALTER TABLE newsletter_subscribers ENABLE ROW LEVEL SECURITY;

-- Newsletter sends to public subscribers have no license — allow a null
-- license_key on email_schedules (the recipient email then lives in metadata).
-- Existing rows all have a license_key; this only relaxes the constraint.
ALTER TABLE email_schedules ALTER COLUMN license_key DROP NOT NULL;
