import type { Metadata } from "next";
import Link from "next/link";
import { getSupabase } from "@/lib/supabase";
import { NewsletterSignup } from "@/components/NewsletterSignup";

export const revalidate = 300;

const siteUrl = process.env.NEXT_PUBLIC_BASE_URL || "https://accountingqb.com";

export const metadata: Metadata = {
  title: "Blog — AccountingQB",
  description:
    "Practical guides on QuickBooks bookkeeping, month-end close, and US & Canadian tax prep — from the team building AccountingQB.",
  alternates: { canonical: `${siteUrl}/blog` },
};

interface Listed {
  slug: string;
  title: string;
  description: string | null;
  published_at: string | null;
  tags: string[] | null;
}

async function getArticles(): Promise<Listed[]> {
  const { data } = await getSupabase()
    .from("content_items")
    .select("slug, title, description, published_at, tags")
    .eq("type", "article")
    .not("published_at", "is", null)
    .order("published_at", { ascending: false })
    .limit(200);
  return (data as Listed[]) || [];
}

export default async function BlogIndex() {
  const articles = await getArticles();
  return (
    <main className="min-h-screen bg-[#0a0e1a] px-6 py-16 text-gray-100">
      <div className="mx-auto max-w-3xl">
        <Link href="/" className="text-sm text-cyan-400 hover:text-cyan-300">
          ← Home
        </Link>
        <h1 className="mt-4 text-3xl font-bold text-white">Blog</h1>
        <p className="mt-2 text-gray-400">
          Guides on QuickBooks bookkeeping, close, and US &amp; Canadian tax
          prep.
        </p>

        <div className="mt-6 rounded-xl border border-cyan-500/20 bg-cyan-500/[0.06] p-5">
          <p className="text-sm font-medium text-white">
            Get the weekly newsletter
          </p>
          <p className="mb-3 mt-1 text-sm text-gray-400">
            One short email a week: an upcoming tax deadline, a practical
            bookkeeping tip, and what we shipped. No spam, unsubscribe anytime.
          </p>
          <NewsletterSignup source="blog" />
        </div>
        {articles.length === 0 ? (
          <p className="mt-10 text-gray-500">
            No articles yet — check back soon.
          </p>
        ) : (
          <div className="mt-10 space-y-8">
            {articles.map((a) => (
              <div key={a.slug} className="border-b border-white/10 pb-6">
                <Link href={`/blog/${a.slug}`}>
                  <h2 className="text-xl font-semibold text-white hover:text-cyan-300">
                    {a.title}
                  </h2>
                </Link>
                {a.published_at && (
                  <p className="mt-1 text-xs text-gray-500">
                    {new Date(a.published_at).toLocaleDateString("en-US", {
                      year: "numeric",
                      month: "long",
                      day: "numeric",
                    })}
                  </p>
                )}
                {a.description && (
                  <p className="mt-2 text-gray-400">{a.description}</p>
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </main>
  );
}
