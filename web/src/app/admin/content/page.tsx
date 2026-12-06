"use client";

import { useEffect, useState, useCallback } from "react";
import { RELEASES } from "@/lib/changelog";

const PILLARS = [
  { id: "tax", label: "Tax tip (US+CA)" },
  { id: "canada", label: "Canada corner" },
  { id: "bookkeeping", label: "Bookkeeping how-to" },
  { id: "feature", label: "Feature / changelog" },
  { id: "use-case", label: "Use-case demo" },
  { id: "customer-win", label: "Customer win" },
  { id: "build-in-public", label: "Build in public" },
];
const CHANNELS = ["article", "email", "linkedin", "x"] as const;
// Mirrors lib/content/pillars.ts highRisk — these never auto-publish without a
// cited source even if allow-listed (the rail is enforced server-side).
const HIGH_RISK = new Set(["tax", "canada"]);

interface Item {
  id: string;
  type: string;
  pillar: string;
  status: string;
  title: string | null;
  slug: string | null;
  description: string | null;
  body: string | null;
  structured: Record<string, unknown> | null;
  tags: string[] | null;
  channel_result: { url?: string } | null;
  created_at: string;
}

const STATUS_COLOR: Record<string, string> = {
  draft: "bg-gray-500/20 text-gray-300",
  approved: "bg-amber-500/20 text-amber-300",
  scheduled: "bg-blue-500/20 text-blue-300",
  published: "bg-emerald-500/20 text-emerald-300",
  failed: "bg-red-500/20 text-red-300",
};

export default function ContentStudio() {
  const [pillar, setPillar] = useState("feature");
  const [channels, setChannels] = useState<Set<string>>(new Set(["article"]));
  const [topic, setTopic] = useState("");
  const [changelogVersion, setChangelogVersion] = useState("");
  const [busy, setBusy] = useState(false);
  const [items, setItems] = useState<Item[]>([]);
  const [msg, setMsg] = useState("");
  const [flags, setFlags] = useState<Record<string, string[]>>({});
  const [autopilot, setAutopilot] = useState(false);
  const [allow, setAllow] = useState<Set<string>>(new Set());
  const [showSettings, setShowSettings] = useState(false);

  const load = useCallback(async () => {
    const r = await fetch("/api/admin/content");
    const j = await r.json();
    if (j.items) setItems(j.items);
  }, []);
  const loadSettings = useCallback(async () => {
    const r = await fetch("/api/admin/content/settings");
    const j = await r.json();
    if (j.settings) {
      setAutopilot(!!j.settings.autopilot);
      setAllow(new Set<string>(j.settings.autopilot_allow || []));
    }
  }, []);
  useEffect(() => {
    void load();
    void loadSettings();
  }, [load, loadSettings]);

  const saveSettings = async (nextAuto: boolean, nextAllow: Set<string>) => {
    setAutopilot(nextAuto);
    setAllow(new Set(nextAllow));
    await fetch("/api/admin/content/settings", {
      method: "PATCH",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        autopilot: nextAuto,
        autopilot_allow: [...nextAllow],
      }),
    });
  };
  const toggleAllow = (key: string) => {
    const next = new Set(allow);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    void saveSettings(autopilot, next);
  };

  const toggleChannel = (c: string) => {
    const next = new Set(channels);
    if (next.has(c)) next.delete(c);
    else next.add(c);
    setChannels(next);
  };

  const generate = async () => {
    if (channels.size === 0) return setMsg("Pick at least one channel.");
    setBusy(true);
    setMsg("Generating with Claude…");
    try {
      const r = await fetch("/api/admin/content", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          pillar,
          types: [...channels],
          topic: topic || undefined,
          changelogVersion: changelogVersion || undefined,
        }),
      });
      const j = await r.json();
      if (!r.ok) {
        setMsg(j.error || "Generation failed");
      } else {
        setMsg(`Generated ${j.items.length} draft(s).`);
        const f: Record<string, string[]> = {};
        (j.items as Item[]).forEach((it, i) => {
          if (j.flagged?.[i]?.length) f[it.id] = j.flagged[i];
        });
        setFlags((prev) => ({ ...prev, ...f }));
        await load();
      }
    } finally {
      setBusy(false);
    }
  };

  const act = async (
    id: string,
    kind: "approve" | "publish",
    extra?: Record<string, unknown>,
  ) => {
    const url =
      kind === "publish"
        ? `/api/admin/content/${id}/publish`
        : `/api/admin/content/${id}`;
    const r = await fetch(url, {
      method: kind === "publish" ? "POST" : "PATCH",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ action: kind, ...extra }),
    });
    if (!r.ok) {
      const j = await r.json();
      setMsg(j.error || "Action failed");
    } else {
      await load();
    }
  };

  const copy = (it: Item) => {
    navigator.clipboard.writeText(it.body || "");
    setMsg("Copied to clipboard.");
  };

  const sendNewsletter = async (id: string, mode: "test" | "send") => {
    const call = (m: string) =>
      fetch("/api/admin/newsletter/send", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ contentId: id, mode: m }),
      }).then((r) => r.json());
    if (mode === "test") {
      const j = await call("test");
      setMsg(j.ok ? `Test sent to ${j.to}` : j.error || "Test failed");
      return;
    }
    const dry = await call("dryRun");
    if (dry.error) return setMsg(dry.error);
    if (
      !confirm(
        `Send this issue to ${dry.eligible} recipients ` +
          `(${dry.licenses} licenses + ${dry.subscribers} subscribers, ` +
          `${dry.suppressed} unsubscribed excluded)?`,
      )
    )
      return;
    const j = await call("send");
    setMsg(
      j.sent
        ? `Scheduled ${j.scheduled} over ~${j.approxHours}h.`
        : j.error || "Send failed",
    );
    await load();
  };

  const preview = (it: Item): string => {
    if (it.type === "email" && it.structured) {
      const s = it.structured as {
        subject?: string;
        paragraphs?: string[];
      };
      return `${s.subject || ""}\n\n${(s.paragraphs || []).join("\n\n")}`;
    }
    return it.body || "";
  };

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold text-white">Content Studio</h1>
        <p className="mt-1 text-sm text-gray-400">
          Generate on-brand, source-grounded content across channels. Everything
          is a draft until you approve it — nothing publishes on its own.
        </p>
      </div>

      {/* Generate panel */}
      <div className="rounded-xl border border-white/10 bg-[#131a2e] p-6">
        <div className="grid gap-4 md:grid-cols-2">
          <label className="text-sm text-gray-300">
            Pillar
            <select
              value={pillar}
              onChange={(e) => setPillar(e.target.value)}
              className="mt-1 w-full rounded-lg border border-white/15 bg-[#0d1220] px-3 py-2 text-white"
            >
              {PILLARS.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.label}
                </option>
              ))}
            </select>
          </label>
          <label className="text-sm text-gray-300">
            Seed from a release (optional)
            <select
              value={changelogVersion}
              onChange={(e) => setChangelogVersion(e.target.value)}
              className="mt-1 w-full rounded-lg border border-white/15 bg-[#0d1220] px-3 py-2 text-white"
            >
              <option value="">— none —</option>
              {RELEASES.slice(0, 15).map((r) => (
                <option key={r.version} value={r.version}>
                  v{r.version} — {r.title.slice(0, 48)}
                </option>
              ))}
            </select>
          </label>
        </div>
        <label className="mt-4 block text-sm text-gray-300">
          Real facts / topic (optional — the only extra material the model may
          use)
          <textarea
            value={topic}
            onChange={(e) => setTopic(e.target.value)}
            rows={2}
            placeholder="e.g. 2027 Q1 estimated-tax deadline is Jan 15; or a consented customer quote"
            className="mt-1 w-full rounded-lg border border-white/15 bg-[#0d1220] px-3 py-2 text-white"
          />
        </label>
        <div className="mt-4 flex flex-wrap items-center gap-3">
          <span className="text-sm text-gray-400">Channels:</span>
          {CHANNELS.map((c) => (
            <button
              key={c}
              onClick={() => toggleChannel(c)}
              className={`rounded-full px-3 py-1 text-sm transition ${
                channels.has(c)
                  ? "bg-cyan-500/20 text-cyan-300"
                  : "border border-white/10 text-gray-400"
              }`}
            >
              {c}
            </button>
          ))}
          <button
            onClick={generate}
            disabled={busy}
            className="ml-auto rounded-lg bg-gradient-to-r from-cyan-500 to-blue-600 px-5 py-2 font-semibold text-white disabled:opacity-50"
          >
            {busy ? "Generating…" : "Generate drafts"}
          </button>
        </div>
        {msg && <p className="mt-3 text-sm text-gray-400">{msg}</p>}
      </div>

      {/* Autopilot settings */}
      <div className="rounded-xl border border-white/10 bg-[#131a2e] p-6">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-sm font-semibold text-white">
              Autopilot{" "}
              <span
                className={`ml-2 rounded px-2 py-0.5 text-xs ${autopilot ? "bg-emerald-500/20 text-emerald-300" : "bg-gray-500/20 text-gray-300"}`}
              >
                {autopilot ? "ON" : "OFF"}
              </span>
            </h2>
            <p className="mt-1 text-xs text-gray-500">
              When ON, allow-listed channel+pillar drafts publish on schedule
              without review. Tax &amp; Canada still require a cited source
              (enforced server-side) even if allow-listed.
            </p>
          </div>
          <div className="flex items-center gap-3">
            <button
              onClick={() => void saveSettings(!autopilot, allow)}
              className={`rounded-lg px-4 py-2 text-sm font-semibold ${autopilot ? "bg-red-500/20 text-red-200" : "bg-emerald-500/20 text-emerald-200"}`}
            >
              {autopilot ? "Turn OFF" : "Turn ON"}
            </button>
            <button
              onClick={() => setShowSettings((s) => !s)}
              className="rounded-lg border border-white/10 px-3 py-2 text-sm text-gray-300"
            >
              {showSettings ? "Hide allow-list" : "Edit allow-list"}
            </button>
          </div>
        </div>

        {showSettings && (
          <div className="mt-5 overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs text-gray-400">
                  <th className="py-2 pr-4 font-medium">Pillar</th>
                  {CHANNELS.map((c) => (
                    <th key={c} className="px-2 py-2 text-center font-medium">
                      {c}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {PILLARS.map((p) => (
                  <tr key={p.id} className="border-t border-white/5">
                    <td className="py-2 pr-4 text-gray-300">
                      {p.label}
                      {HIGH_RISK.has(p.id) && (
                        <span
                          className="ml-1 text-amber-400"
                          title="High-risk: needs a cited source to auto-publish"
                        >
                          ⚠️
                        </span>
                      )}
                    </td>
                    {CHANNELS.map((c) => {
                      const key = `${c}:${p.id}`;
                      return (
                        <td key={c} className="px-2 py-2 text-center">
                          <input
                            type="checkbox"
                            checked={allow.has(key)}
                            onChange={() => toggleAllow(key)}
                            className="h-4 w-4 accent-cyan-500"
                          />
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
            <p className="mt-3 text-xs text-gray-500">
              Changes save automatically. Only articles auto-publish today;
              social/email autopilot waits for Phase 1.5 (API posting).
            </p>
          </div>
        )}
      </div>

      {/* Items */}
      <div className="space-y-4">
        {items.map((it) => (
          <div
            key={it.id}
            className="rounded-xl border border-white/10 bg-[#131a2e] p-5"
          >
            <div className="flex flex-wrap items-center gap-3">
              <span className="rounded bg-white/10 px-2 py-0.5 text-xs uppercase text-gray-300">
                {it.type}
              </span>
              <span className="text-xs text-gray-500">{it.pillar}</span>
              <span
                className={`rounded px-2 py-0.5 text-xs ${STATUS_COLOR[it.status] || ""}`}
              >
                {it.status}
              </span>
              {flags[it.id]?.length > 0 && (
                <span className="rounded bg-red-500/20 px-2 py-0.5 text-xs text-red-300">
                  ⚠️ unsourced: {flags[it.id].join(", ")}
                </span>
              )}
              {it.channel_result?.url && (
                <a
                  href={it.channel_result.url}
                  className="text-xs text-cyan-400 hover:underline"
                >
                  {it.channel_result.url}
                </a>
              )}
            </div>
            {it.title && (
              <h3 className="mt-2 font-semibold text-white">{it.title}</h3>
            )}
            <pre className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap text-sm text-gray-300">
              {preview(it)}
            </pre>
            <div className="mt-3 flex flex-wrap gap-2">
              {it.status === "draft" && (
                <button
                  onClick={() => act(it.id, "approve")}
                  className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-1.5 text-sm text-amber-200"
                >
                  Approve
                </button>
              )}
              {(it.status === "approved" || it.status === "scheduled") &&
                it.type === "article" && (
                  <button
                    onClick={() => act(it.id, "publish")}
                    className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 text-sm text-emerald-200"
                  >
                    Publish to /blog
                  </button>
                )}
              {(it.type === "linkedin" || it.type === "x") && (
                <>
                  <button
                    onClick={() => copy(it)}
                    className="rounded-lg border border-white/10 px-3 py-1.5 text-sm text-gray-300"
                  >
                    Copy text
                  </button>
                  {it.status !== "published" && (
                    <button
                      onClick={() => {
                        const url =
                          prompt("Posted URL (optional):") || undefined;
                        void act(it.id, "publish", { url });
                      }}
                      className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 text-sm text-emerald-200"
                    >
                      Mark posted
                    </button>
                  )}
                </>
              )}
              {it.type === "email" && it.pillar === "newsletter" && (
                <>
                  <button
                    onClick={() => void sendNewsletter(it.id, "test")}
                    className="rounded-lg border border-white/10 px-3 py-1.5 text-sm text-gray-300"
                  >
                    Test to me
                  </button>
                  {it.status !== "published" && (
                    <button
                      onClick={() => void sendNewsletter(it.id, "send")}
                      className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 text-sm text-emerald-200"
                    >
                      Send newsletter
                    </button>
                  )}
                </>
              )}
              {it.type === "email" && it.pillar !== "newsletter" && (
                <a
                  href="/admin/compose"
                  className="rounded-lg border border-white/10 px-3 py-1.5 text-sm text-gray-300"
                >
                  Send via Compose →
                </a>
              )}
            </div>
          </div>
        ))}
        {items.length === 0 && (
          <p className="text-sm text-gray-500">
            No content yet — generate your first drafts above.
          </p>
        )}
      </div>
    </div>
  );
}
