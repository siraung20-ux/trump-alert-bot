// News API for the Telegram Mini App.
// Reads the Supabase news history server-side so keys never
// reach the browser. Supports ?category= and ?q= filters.

function normalizeSupabaseUrl(url) {
  let u = (url || "").trim().replace(/\/+$/, "");
  for (const suffix of ["/rest/v1", "/rest"]) {
    if (u.endsWith(suffix)) u = u.slice(0, -suffix.length).replace(/\/+$/, "");
  }
  return u;
}

const SUPABASE_URL = normalizeSupabaseUrl(process.env.SUPABASE_URL);
const SUPABASE_KEY =
  process.env.SUPABASE_SERVICE_ROLE_KEY || process.env.SUPABASE_KEY || "";

function headers() {
  const h = { apikey: SUPABASE_KEY };
  if (SUPABASE_KEY.startsWith("eyJ")) {
    h.Authorization = `Bearer ${SUPABASE_KEY}`;
  }
  return h;
}

module.exports = async (req, res) => {
  res.setHeader("Access-Control-Allow-Origin", "*");
  if (!SUPABASE_URL || !SUPABASE_KEY) {
    return res.status(503).json({ error: "not_configured", items: [] });
  }
  const url = new URL(req.url, "http://localhost");
  const category = url.searchParams.get("category") || "";
  const q = (url.searchParams.get("q") || "").trim();

  const params = new URLSearchParams({
    select:
      "source,title,burmese_title,link,category,sentiment,importance,impact,created_at",
    order: "created_at.desc",
    limit: "60",
    telegram_sent: "eq.true",
  });
  if (category && category !== "all") {
    params.set("category", `eq.${category}`);
  }
  if (q) {
    params.set("title", `ilike.*${q.replace(/[%*]/g, "")}*`);
  }

  try {
    const r = await fetch(
      `${SUPABASE_URL}/rest/v1/news_items?${params}`,
      { headers: headers() }
    );
    if (!r.ok) {
      return res.status(502).json({ error: "upstream", items: [] });
    }
    const items = await r.json();
    res.setHeader("Cache-Control", "s-maxage=60, stale-while-revalidate=120");
    return res.status(200).json({ items });
  } catch (e) {
    return res.status(502).json({ error: "fetch_failed", items: [] });
  }
};
