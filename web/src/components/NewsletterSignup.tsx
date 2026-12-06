"use client";

import { useState } from "react";

// Public newsletter opt-in. Posts to the rate-limited /api/newsletter/subscribe.
export function NewsletterSignup({ source = "blog" }: { source?: string }) {
  const [email, setEmail] = useState("");
  const [state, setState] = useState<"idle" | "busy" | "done" | "error">(
    "idle",
  );
  const [msg, setMsg] = useState("");

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setState("busy");
    try {
      const r = await fetch("/api/newsletter/subscribe", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ email, source }),
      });
      const j = await r.json();
      if (!r.ok) {
        setState("error");
        setMsg(j.error || "Something went wrong");
      } else {
        setState("done");
        setMsg(j.note || "You're in. Talk soon.");
      }
    } catch {
      setState("error");
      setMsg("Network error — try again");
    }
  };

  if (state === "done")
    return (
      <p className="rounded-xl border border-emerald-400/20 bg-emerald-400/5 p-4 text-sm text-emerald-300">
        {msg}
      </p>
    );

  return (
    <form onSubmit={submit} className="flex flex-col gap-2 sm:flex-row">
      <input
        type="email"
        required
        value={email}
        onChange={(e) => setEmail(e.target.value)}
        placeholder="you@company.com"
        className="flex-1 rounded-lg border border-white/15 bg-[#0d1220] px-3 py-2 text-white placeholder:text-gray-500"
      />
      <button
        type="submit"
        disabled={state === "busy"}
        className="rounded-lg bg-gradient-to-r from-cyan-500 to-blue-600 px-5 py-2 font-semibold text-white disabled:opacity-50"
      >
        {state === "busy" ? "…" : "Subscribe"}
      </button>
      {state === "error" && (
        <p className="text-sm text-red-300 sm:w-full">{msg}</p>
      )}
    </form>
  );
}
