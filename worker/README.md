# Telegram commands (Cloudflare Workers, free)

Answers bot commands (/latest, /high, /digest, /search) from the
Supabase news history. The GitHub Actions news posting is unchanged.

## Deploy (from a computer, one time)

1. Create a free Cloudflare account: https://dash.cloudflare.com/sign-up
2. Install Wrangler and log in:
   `npm install -g wrangler && wrangler login`
3. From this `worker/` folder: `wrangler deploy`
4. Set secrets (same values as the GitHub secrets):
   `wrangler secret put BOT_TOKEN`
   `wrangler secret put SUPABASE_URL`
   `wrangler secret put SUPABASE_SERVICE_ROLE_KEY`
   `wrangler secret put WEBHOOK_SECRET`  (any long random text)
5. Point Telegram at the Worker (replace TOKEN, URL, SECRET):
   `https://api.telegram.org/botTOKEN/setWebhook?url=https://trump-news-agent-commands.<your-subdomain>.workers.dev&secret_token=SECRET`
6. Open a private chat with the bot and send /help.

Optional: `wrangler secret put ALLOWED_CHAT_ID` to only answer
your own chat (send /start first, check `wrangler tail` logs, or
ask @userinfobot for your chat id).
