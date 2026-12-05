import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { getSupabase } from "@/lib/supabase";
import { renderMarkdown } from "@/lib/content/markdown";

export const revalidate = 300; // ISR: published posts appear within ~5 min

const siteUrl = process.env.NEXT_PUBLIC_BASE_URL || "https://accountingqb.com";

interface Article {
  slug: string;
  title: string;
  description: string | null;
  body: string | null;
  tags: string[] | null;
  og_image: string | null;
  published_at: string | null;
  updated_at: string;
}

async function getArticle(slug: string): Promise<Article | null> {
  const { data } = await getSupabase()
    .from("content_items")
    .select(
      "slug, title, description, body, tags, og_image, published_at, updated_at",
    )
    .eq("type", "article")
    .eq("slug", slug)
    .not("published_at", "is", null)
    .maybeSingle();
  return (data as Article) || null;
}

export async function generateMetadata({
  params,
}: {
  params: Promise<{ slug: string }>;
}): Promise<Metadata> {
  const { slug } = await params;
  const a = await getArticle(slug);
  if (!a) return { title: "Not found — AccountingQB" };
  return {
    title: `${a.title} — AccountingQB`,
    description: a.description || undefined,
    alternates: { canonical: `${siteUrl}/blog/${a.slug}` },
    openGraph: {
      type: "article",
      url: `${siteUrl}/blog/${a.slug}`,
      title: a.title,
      description: a.description || undefined,
      images: a.og_image ? [{ url: a.og_image }] : undefined,
      publishedTime: a.published_at || undefined,
      tags: a.tags || undefined,
    },
  };
}

export default async function BlogPost({
  params,
}: {
  params: Promise<{ slug: string }>;
}) {
  const { slug } = await params;
  const a = await getArticle(slug);
  if (!a) notFound();

  const jsonLd = {
    "@context": "https://schema.org",
    "@type": "BlogPosting",
    headline: a.title,
    description: a.description || undefined,
    datePublished: a.published_at,
    dateModified: a.updated_at,
    author: { "@type": "Organization", name: "AccountingQB" },
    publisher: {
      "@type": "Organization",
      name: "AccountingQB",
      logo: { "@type": "ImageObject", url: `${siteUrl}/og-image.png` },
    },
    mainEntityOfPage: `${siteUrl}/blog/${a.slug}`,
    keywords: a.tags?.join(", "),
  };

  return (
    <main className="min-h-screen bg-[#0a0e1a] px-6 py-16 text-gray-100">
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
      />
      <article className="mx-auto max-w-3xl">
        <Link
          href="/blog"
          className="text-sm text-cyan-400 hover:text-cyan-300"
        >
          ← All articles
        </Link>
        <h1 className="mt-4 text-3xl font-bold text-white">{a.title}</h1>
        {a.published_at && (
          <p className="mt-2 text-sm text-gray-500">
            {new Date(a.published_at).toLocaleDateString("en-US", {
              year: "numeric",
              month: "long",
              day: "numeric",
            })}
          </p>
        )}
        <div
          className="mt-8"
          dangerouslySetInnerHTML={{ __html: renderMarkdown(a.body || "") }}
        />
        <div className="mt-12 rounded-xl border border-cyan-500/20 bg-cyan-500/[0.06] p-6">
          <p className="text-gray-300">
            AccountingQB connects QuickBooks Online to Claude — 147 tools for
            reports, bookkeeping, and US &amp; Canadian tax-prep workpapers.
          </p>
          <Link
            href="/"
            className="mt-3 inline-block text-cyan-400 hover:text-cyan-300"
          >
            Start a free trial →
          </Link>
        </div>
      </article>
    </main>
  );
}
