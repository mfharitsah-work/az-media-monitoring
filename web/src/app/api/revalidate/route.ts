import { revalidateTag } from "next/cache";
import { NextResponse, type NextRequest } from "next/server";

import {
  ARTICLES_CACHE_TAG,
  COMPETITORS_CACHE_TAG,
  warmArticleCache,
  warmCompetitorCaches,
} from "@/lib/repositories/bigquery-article-repository";

/**
 * Cache invalidation endpoint. Dipanggil dari GitHub Actions setelah loader
 * BQ sukses. Dua hal yang dilakukan:
 *
 *   1. revalidateTag() — drop cached snapshot yang relevan.
 *   2. warm*Cache()    — langsung re-query BQ supaya cache panas lagi SEBELUM
 *      visitor pertama datang. Jadi biaya cold-rebuild ditanggung cron, bukan
 *      user. (Sebelumnya: user pertama setelah scrape selalu kena full reload.)
 *
 * Scope (query param `?scope=`):
 *   - "articles"    → hanya snapshot artikel (dipakai scrape utama)
 *   - "competitors" → hanya snapshot kompetitor (dipakai competitor workflow)
 *   - "all"         → keduanya (default; aman untuk pemanggil lama tanpa param)
 *
 * Tag dipisah supaya competitor workflow tidak ikut mem-purge snapshot artikel
 * yang jauh lebih sering diakses.
 *
 * Auth: Bearer token di Authorization header. Secret di-set sama persis di:
 *   - .env.local (dev)
 *   - Vercel env vars (prod)
 *   - GitHub Secrets (CI/CD)
 *
 * Usage:
 *   curl -X POST "https://your-app.vercel.app/api/revalidate?scope=articles" \
 *     -H "Authorization: Bearer <REVALIDATE_SECRET>"
 */
export async function POST(req: NextRequest) {
  const secret = process.env.REVALIDATE_SECRET;
  if (!secret) {
    // Misconfig — refuse to operate so prod doesn't accidentally accept any caller.
    return NextResponse.json(
      { error: "REVALIDATE_SECRET not configured" },
      { status: 500 },
    );
  }

  const auth = req.headers.get("authorization");
  if (auth !== `Bearer ${secret}`) {
    return NextResponse.json({ error: "unauthorized" }, { status: 401 });
  }

  const scope = new URL(req.url).searchParams.get("scope") ?? "all";
  const doArticles = scope === "all" || scope === "articles";
  const doCompetitors = scope === "all" || scope === "competitors";

  if (!doArticles && !doCompetitors) {
    return NextResponse.json(
      { error: "invalid_scope", scope, allowed: ["articles", "competitors", "all"] },
      { status: 400 },
    );
  }

  const tags: string[] = [];
  if (doArticles) {
    revalidateTag(ARTICLES_CACHE_TAG, "max");
    tags.push(ARTICLES_CACHE_TAG);
  }
  if (doCompetitors) {
    revalidateTag(COMPETITORS_CACHE_TAG, "max");
    tags.push(COMPETITORS_CACHE_TAG);
  }

  // Warm the just-invalidated caches so the cron (not a user) pays the rebuild.
  // Best-effort: failures are logged but must not fail the revalidate response.
  const warmed: Record<string, number> = {};
  try {
    if (doArticles) warmed.articles = await warmArticleCache();
    if (doCompetitors) warmed.competitors = await warmCompetitorCaches();
  } catch (error) {
    console.error("[revalidate] cache warm failed (cache still invalidated)", error);
  }

  return NextResponse.json({
    revalidated: true,
    scope,
    tags,
    warmed,
    at: new Date().toISOString(),
  });
}
