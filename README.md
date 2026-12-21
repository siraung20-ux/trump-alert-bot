# Trump Social & Geopolitics News Tracker Telegram Bot

Donald Trump ၏ Truth Social post များနှင့် Al Jazeera သတင်းများကို track လုပ်ပြီး Telegram Channel သို့ auto-post လုပ်ပေးမည့် Bot ဖြစ်ပါသည်။

## Features
- **Real-time Monitoring**: GitHub Actions ဖြင့် ၅ မိနစ်တစ်ကြိမ် အလိုအလျောက် စစ်ဆေးပေးခြင်း။
- **AI Market Analysis**: Gemini → Groq → OpenRouter → DeepSeek fallback chain ဖြင့် market relevance / category / sentiment / importance ကို JSON အဖြစ် ခွဲခြမ်းစိတ်ဖြာပေးခြင်း။ Provider တစ်ခုကျရင် နောက်တစ်ခုကို အလိုအလျောက် ပြောင်းသုံးသည်။
- **Burmese Translation**: Headline ကို မြန်မာဘာသာ ပြန်ပေးခြင်း (ထို fallback chain ကိုပဲ သုံးသည်)။
- **Auto-Post**: Telegram Channel ထဲသို့ format ကျစွာ ပို့ပေးခြင်း။
- **News History & Duplicate Detection (optional)**: Supabase ချိတ်ထားလျှင် သတင်းတိုင်းကို history အဖြစ် သိမ်းပြီး ပို့ပြီးသား သတင်းကို ထပ်မပို့ပါ။ မချိတ်ထားလျှင် ယခင်အတိုင်း last-link text file များဖြင့်သာ အလုပ်လုပ်သည်။

## How it runs
- `main.py` — bot logic (RSS → AI analysis → Burmese translation → Telegram)
- `.github/workflows/bot.yml` — ၅ မိနစ်တစ်ခါ schedule + manual dispatch
- `last_post.txt` / `last_aljazeera.txt` — source တစ်ခုချင်းစီ၏ နောက်ဆုံး link (workflow က commit ပြန်လုပ်သည်)
- `supabase/schema.sql` — history table schema
- `tests/test_bot.py` — unit tests (`python -m unittest discover -s tests -v`)

## Required GitHub Actions secrets
- `BOT_TOKEN`, `CHANNEL_ID`
- `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `DEEPSEEK_API_KEY` (အနည်းဆုံး တစ်ခု)
- Optional: `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`

## Supabase setup (optional, history + dedup အတွက်)
1. Supabase project တစ်ခု ဆောက်ပါ။
2. SQL editor တွင် `supabase/schema.sql` ကို run ပါ။
3. Project URL နှင့် service-role key ကို GitHub repo secrets ထဲ `SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` အဖြစ် ထည့်ပါ။ Key ကို code ထဲ / chat ထဲ မထည့်ပါနှင့်။
4. နောက် workflow run ကစပြီး history စသိမ်းပါမည်။ Supabase မရလျှင်လည်း bot က ပုံမှန်အတိုင်း ဆက်အလုပ်လုပ်သည် (fail-open)။

## Upgrade roadmap (AI News Agent)
- [x] Backup + audit existing workflow and AI providers
- [x] Supabase schema; connect without changing existing news flow
- [x] Duplicate detection + news history
- [x] Provider failover (timeouts + per-provider timing logs)
- [ ] Agent reasoning and research tools
- [ ] Telegram agent commands (requires an always-on host; GitHub Actions cron cannot listen for commands)
- [ ] Deploy and monitor production workflow
