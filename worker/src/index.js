// Telegram commands webhook on Cloudflare Workers (free plan).
// The GitHub Actions bot keeps posting news to the channel;
// this Worker only answers commands in a private chat with the bot.

const HELP = [
  "🗞 News Agent commands",
  "",
  "/latest — နောက်ဆုံးသတင်း ၅ ခု",
  "/high — HIGH importance သတင်းများ",
  "/digest — ဒီနေ့ digest",
  "/search <keyword> — သတင်းရှာရန်",
  "/help — ဒီစာရင်း",
].join("\n");

async function supabaseQuery(env, params) {
  // Tolerate a SUPABASE_URL pasted with a trailing slash or /rest/v1 suffix
  // (that exact paste caused a 404 in the GitHub Actions bot on 2026-12-21).
  const base = (env.SUPABASE_URL || "")
    .replace(/\/+$/, "")
    .replace(/\/rest\/v1$/, "");
  const url = `${base}/rest/v1/news_items?${params}`;
  const headers = { apikey: env.SUPABASE_SERVICE_ROLE_KEY };
  // Legacy JWT keys also need the Bearer header; new sb_secret_ keys don't.
  if (env.SUPABASE_SERVICE_ROLE_KEY.startsWith("eyJ")) {
    headers.Authorization = `Bearer ${env.SUPABASE_SERVICE_ROLE_KEY}`;
  }
  const r = await fetch(url, { headers });
  if (!r.ok) throw new Error(`Supabase ${r.status}`);
  return r.json();
}

function formatRows(rows, heading) {
  if (!rows.length) return `${heading}\n\nသတင်း မရှိသေးပါ။`;
  const lines = [heading, ""];
  for (const row of rows) {
    const title = row.burmese_title || row.title || "";
    const badge = row.importance === 3 ? "🔴 " : row.importance === 2 ? "🟠 " : "";
    lines.push(`${badge}${title.slice(0, 200)}`);
    if (row.impact) lines.push(`↳ ${row.impact.slice(0, 200)}`);
    if (row.link && row.link.startsWith("http")) lines.push(row.link);
    lines.push("");
  }
  return lines.join("\n").trim().slice(0, 4000);
}

const SELECT = "select=title,burmese_title,link,importance,impact,created_at";

async function handleCommand(env, text) {
  const [cmd, ...rest] = text.trim().split(/\s+/);
  const arg = rest.join(" ").trim();
  const base = `${SELECT}&telegram_sent=eq.true&source=neq.DAILY%20DIGEST`;
  switch (cmd.toLowerCase()) {
    case "/start":
    case "/help":
      return HELP;
    case "/latest": {
      const rows = await supabaseQuery(
        env, `${base}&order=created_at.desc&limit=5`);
      return formatRows(rows, "📰 နောက်ဆုံးသတင်း");
    }
    case "/high": {
      const rows = await supabaseQuery(
        env, `${base}&importance=eq.3&order=created_at.desc&limit=5`);
      return formatRows(rows, "🔴 HIGH importance");
    }
    case "/digest": {
      const since = new Date(Date.now() - 24 * 3600 * 1000).toISOString();
      const rows = await supabaseQuery(
        env, `${base}&importance=gte.2&created_at=gte.${since}` +
             `&order=importance.desc,created_at.desc&limit=10`);
      return formatRows(rows, "🗞 ဒီနေ့ digest");
    }
    case "/search": {
      if (!arg) return "သုံးနည်း: /search gold";
      const kw = encodeURIComponent(`*${arg.replace(/[%*]/g, "")}*`);
      const rows = await supabaseQuery(
        env, `${base}&or=(title.ilike.${kw},burmese_title.ilike.${kw})` +
             `&order=created_at.desc&limit=5`);
      return formatRows(rows, `🔍 "${arg}"`);
    }
    default:
      return HELP;
  }
}

async function sendMessage(env, chatId, text) {
  await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text }),
  });
}

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "POST") {
      return new Response("News agent webhook", { status: 200 });
    }
    if (env.WEBHOOK_SECRET &&
        request.headers.get("x-telegram-bot-api-secret-token") !==
          env.WEBHOOK_SECRET) {
      return new Response("forbidden", { status: 403 });
    }
    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("bad request", { status: 400 });
    }
    const message = update.message;
    if (message?.text && message?.chat?.id) {
      const chatId = String(message.chat.id);
      if (!env.ALLOWED_CHAT_ID || env.ALLOWED_CHAT_ID === chatId) {
        ctx.waitUntil((async () => {
          try {
            const reply = await handleCommand(env, message.text);
            await sendMessage(env, chatId, reply);
          } catch (e) {
            await sendMessage(env, chatId,
              "ယာယီ အမှားဖြစ်နေပါတယ်၊ ခဏနေမှ ပြန်စမ်းပါ။");
          }
        })());
      }
    }
    return new Response("ok", { status: 200 });
  },
};
