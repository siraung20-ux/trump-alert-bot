# AI News Agent

A Telegram news agent that monitors global sources around the clock,
analyses each story with AI, and publishes concise Burmese reports
with market context.

## Coverage

- World politics and breaking news
- Financial markets and cryptocurrency
- Entertainment: K-drama, K-pop, music charts, hip-hop
- Myanmar weather: daily outlook and severe-weather alerts
- Football and transfer news
- Technology and AI: Tesla, SpaceX and the AI industry
- Myanmar market prices: matpe, rice, gold and exchange rates

## Features

- **AI analysis** — category, sentiment, importance and market
  impact for every story, with automatic provider failover
- **Burmese reports** — natural-language translation in every post
- **Research notes** — high-importance stories verified against
  the source article before publishing
- **Duplicate detection** — persistent news history, no repeats
- **Daily digest** — an evening summary of the day's key stories
  with the weather outlook
- **Agent commands** — query the news archive from Telegram
  (`/latest`, `/high`, `/digest`, `/search`)

## Architecture

```
RSS sources ──► AI analysis ──► Telegram channel
                     │
              news history (Postgres)
                     │
              commands webhook (serverless)
```

Built with Python, GitHub Actions, Supabase and Vercel.
