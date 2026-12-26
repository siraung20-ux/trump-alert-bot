
import os
import re
import json
import html
import time
import hashlib
import ipaddress
import socket
import unicodedata
from types import SimpleNamespace
from urllib.parse import urljoin, urlparse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests
import feedparser

from google import genai
from openai import OpenAI

# ==================================
# CONFIG
# ==================================

RSS_URL = "https://trumpstruth.org/feed"
ALJAZEERA_RSS = "https://www.aljazeera.com/xml/rss/all.xml"

# (display name, RSS URL, last-post tracking file)
SOURCES = [
    ("TRUMP TRUTH UPDATE", RSS_URL, "state/last_post.txt"),
    ("BREAKING NEWS", ALJAZEERA_RSS, "state/last_aljazeera.txt"),
    ("BBC WORLD", "https://feeds.bbci.co.uk/news/world/rss.xml",
     "state/last_bbc.txt"),
    ("CNBC MARKETS",
     "https://www.cnbc.com/id/20910258/device/rss/rss.html",
     "state/last_cnbc.txt"),
    ("CRYPTO NEWS", "https://cointelegraph.com/rss",
     "state/last_crypto.txt"),
    ("FEDERAL RESERVE",
     "https://www.federalreserve.gov/feeds/press_all.xml",
     "state/last_fed.txt"),
    ("🎬 K-DRAMA / K-POP", "https://www.soompi.com/feed",
     "state/last_soompi.txt"),
    ("🎵 MUSIC / BILLBOARD", "https://www.billboard.com/feed/",
     "state/last_billboard.txt"),
    ("🎤 RAP / HIP-HOP", "https://www.xxlmag.com/feed/",
     "state/last_xxl.txt"),
    ("⚽ FOOTBALL", "https://feeds.bbci.co.uk/sport/football/rss.xml",
     "state/last_football.txt"),
    ("⚽ TRANSFER NEWS", "https://www.skysports.com/rss/11095",
     "state/last_transfer.txt"),
    ("🚀 TECH / TESLA / SPACEX", "https://techcrunch.com/feed/",
     "state/last_tech.txt"),
    ("🤖 AI NEWS", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
     "state/last_ai.txt"),
    # Myanmar Now English feed: headline + summary + link only,
    # Burmese translation/analysis via the normal AI pipeline.
    ("🇲🇲 MYANMAR NOW", "https://myanmar-now.org/en/feed/",
     "state/last_myanmarnow.txt"),
]

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CHANNEL_ID = os.getenv("CHANNEL_ID", "")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")

# Optional Supabase history / duplicate detection.
# When these are not set, the bot behaves exactly as before
# (last-link text files only) — the database is additive.
def _normalize_supabase_url(url):
    """Accept the project URL with or without a /rest/v1 suffix."""
    url = (url or "").strip().rstrip("/")
    for suffix in ("/rest/v1", "/rest"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    return url


SUPABASE_URL = _normalize_supabase_url(os.getenv("SUPABASE_URL", ""))
SUPABASE_KEY = (
    os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    or os.getenv("SUPABASE_KEY", "")
)

# Safety cap when the saved last link has fallen out of the RSS
# window: never flood the channel with the whole feed backlog.
MAX_BACKLOG_POSTS = 10

GEMINI_MODEL = "gemini-2.5-flash"
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openrouter/free")
# Pace posts to respect provider rate limits.
AI_PACE_SECONDS = float(os.getenv("AI_PACE_SECONDS", "3"))
# Freshness cap for large backlogs.
MAX_POSTS_PER_RUN = int(os.getenv("MAX_POSTS_PER_RUN", "10"))
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")

client = (
    genai.Client(api_key=GEMINI_API_KEY)
    if GEMINI_API_KEY else None
)

openrouter_client = (
    OpenAI(
        api_key=OPENROUTER_API_KEY,
        base_url="https://openrouter.ai/api/v1",
        timeout=30,
        max_retries=0
    )
    if OPENROUTER_API_KEY else None
)

groq_client = (
    OpenAI(
        api_key=GROQ_API_KEY,
        base_url="https://api.groq.com/openai/v1",
        timeout=30,
        max_retries=0
    )
    if GROQ_API_KEY else None
)



# ==================================
# LAST POST TRACKING
# ==================================

def get_last(file):
    if os.path.exists(file):
        with open(file, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def save_last(file, value):
    with open(file, "w", encoding="utf-8") as f:
        f.write(value)


# ==================================
# SUPABASE HISTORY / DUPLICATE CHECK
# ==================================
# Additive only: every database error fails open so the existing
# news flow keeps working if Supabase is down or not configured.

def supabase_enabled():
    return bool(SUPABASE_URL and SUPABASE_KEY)


def normalize_title(title):
    title = html.unescape(title or "").lower()
    title = re.sub(r"[^a-z0-9\u1000-\u109f ]+", " ", title)
    return re.sub(r"\s+", " ", title).strip()


def canonical_link(link):
    link = (link or "").strip()
    # Drop query string / fragment so tracking parameters do not
    # make the same story look like a new one.
    return re.split(r"[?#]", link, maxsplit=1)[0].rstrip("/")


def news_fingerprint(link, title):
    raw = f"{canonical_link(link)}\n{normalize_title(title)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _supabase_headers(extra=None):
    # New-style secret keys (sb_secret_...) are only accepted in the
    # apikey header; sending them as a Bearer token returns 401.
    # Legacy service_role JWTs (eyJ...) work in both headers.
    headers = {
        "apikey": SUPABASE_KEY,
        "Content-Type": "application/json",
    }
    if SUPABASE_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {SUPABASE_KEY}"
    if extra:
        headers.update(extra)
    return headers


def is_duplicate(fingerprint):
    """True only if this item was already sent to Telegram."""
    if not supabase_enabled():
        return False
    try:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/news_items",
            params={
                "fingerprint": f"eq.{fingerprint}",
                "telegram_sent": "eq.true",
                "select": "id",
                "limit": "1",
            },
            headers=_supabase_headers(),
            timeout=10,
        )
        if r.ok:
            return len(r.json()) > 0
        print("History check failed:", r.status_code)
    except Exception as e:
        print("History check error:", type(e).__name__)
    return False


def record_news(source_name, title, link, summary, burmese_title,
                analysis, sent, published=""):
    """Upsert one history row. Never raises."""
    if not supabase_enabled():
        return False
    analysis = analysis or {}
    row = {
        "fingerprint": news_fingerprint(link, title),
        "source": source_name,
        "title": title,
        "link": link,
        "summary": (summary or "")[:4000],
        "burmese_title": burmese_title or "",
        "market_relevant": bool(analysis.get("market", False)),
        "category": analysis.get("category", "other"),
        "sentiment": analysis.get("sentiment", "unclear"),
        "importance": int(analysis.get("importance", 1)),
        "impact": analysis.get("impact", ""),
        "telegram_sent": bool(sent),
        "published_at_text": published or "",
    }
    try:
        r = requests.post(
            f"{SUPABASE_URL}/rest/v1/news_items",
            params={"on_conflict": "fingerprint"},
            json=row,
            headers=_supabase_headers({
                "Prefer": "resolution=merge-duplicates,return=minimal"
            }),
            timeout=10,
        )
        if not r.ok:
            print("History record failed:", r.status_code)
        return r.ok
    except Exception as e:
        print("History record error:", type(e).__name__)
        return False


# ==================================
# JSON PARSER
# ==================================

def parse_json(text):

    if not text:
        raise ValueError("Empty AI response")

    text = text.strip()

    # Remove markdown code fences
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Extract JSON object if extra text exists
    match = re.search(r"\{.*\}", text, re.DOTALL)

    if match:
        return json.loads(match.group())

    raise ValueError("Invalid JSON response")


# ==================================
# MARKET ANALYSIS PROMPT
# ==================================

def market_prompt(title, summary):

    return f"""
You are a professional financial news analyst.

Analyze the following news for possible financial market impact.

NEWS HEADLINE:
{title}

NEWS SUMMARY:
{summary[:2500]}

Return ONLY valid JSON with these fields:

{{
  "market_relevant": true,
  "category": "politics",
  "sentiment": "neutral",
  "importance": 1,
  "impact": "Short explanation of possible market impact.",
  "burmese_title": "Natural Burmese translation of the headline."
}}

RULES:

1. market_relevant:
true if the news has a meaningful connection to:
Stocks, Crypto, Forex, Gold, Oil, Commodities,
Interest rates, Inflation, Trade or Global Economy.

false if there is no meaningful direct market connection.

2. category must be exactly one of:
politics
war_conflict
economy_trade
crypto
financial_markets
other

3. sentiment must be exactly one of:
bullish
bearish
neutral
unclear

Sentiment refers to the likely overall market impact,
not whether the news is good or bad politically.

4. importance must be an integer:
1 = LOW
2 = MEDIUM
3 = HIGH

5. impact:
Write one short sentence explaining the potential market impact.
Do not invent facts or price predictions.

6. If there is no direct market impact:
market_relevant = false
sentiment = neutral
importance = 1

7. Do not confuse speculation with confirmed facts.

8. burmese_title:
Translate the NEWS HEADLINE into natural, easy-to-understand
Burmese. Keep names unchanged. Burmese only, no explanations.
"""


# ==================================
# VALIDATE ANALYSIS
# ==================================


def has_foreign_script(text):
    """True if text has letters outside Myanmar/Latin scripts.

    AI translations occasionally leak characters from other scripts
    (e.g. Chinese, Thai, Cyrillic) into the Burmese headline. Latin
    names, digits, punctuation and emoji are fine.
    """
    for ch in text or "":
        if not unicodedata.category(ch).startswith("L"):
            continue
        code = ord(ch)
        if 0x1000 <= code <= 0x109F:  # Myanmar
            continue
        if code < 0x0250:  # Basic Latin + Latin-1 + Latin Extended-A/B
            continue
        return True
    return False

def validate_analysis(data):

    if not isinstance(data, dict):
        raise ValueError("Response is not a JSON object")

    category_options = [
        "politics",
        "war_conflict",
        "economy_trade",
        "crypto",
        "financial_markets",
        "entertainment",
        "weather",
        "other"
    ]

    sentiment_options = [
        "bullish",
        "bearish",
        "neutral",
        "unclear"
    ]

    category = str(data.get("category", "other")).lower()
    sentiment = str(data.get("sentiment", "unclear")).lower()

    if category not in category_options:
        category = "other"

    if sentiment not in sentiment_options:
        sentiment = "unclear"

    market = data.get("market_relevant", False)

    if isinstance(market, str):
        market = market.lower() in ("true", "yes", "1")

    if not isinstance(market, bool):
        market = False

    try:
        importance = int(data.get("importance", 1))
    except (TypeError, ValueError):
        importance = 1

    importance = max(1, min(3, importance))

    impact = str(
        data.get("impact", "No direct market impact identified.")
    ).strip()

    if not market:
        sentiment = "neutral"
        importance = 1

    burmese_title = str(data.get("burmese_title", "") or "").strip()
    if has_foreign_script(burmese_title):
        # Reject so analyze_news retries the next provider.
        raise ValueError("foreign script in Burmese translation")

    return {
        "market": market,
        "category": category,
        "sentiment": sentiment,
        "importance": importance,
        "impact": impact[:400],
        "burmese_title": burmese_title[:500],
        "status": "ok",
    }


# ==================================
# GEMINI MARKET ANALYSIS
# ==================================

def gemini_json(prompt):

    if not client:
        raise ValueError("GEMINI_API_KEY missing")

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config={
            "response_mime_type": "application/json",
            "temperature": 0.1,
            "max_output_tokens": 600
        }
    )

    return parse_json(response.text)


def analyze_gemini(prompt):
    return validate_analysis(gemini_json(prompt))


# ==================================
# OPENAI-COMPATIBLE MARKET ANALYSIS
# ==================================

def openai_compatible_json(client, model, prompt, provider_name):
    if not client:
        raise ValueError(f"{provider_name} API key missing")
    response = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "system",
                "content": (
                    "You are a financial news analyst. "
                    "Return only valid JSON."
                )
            },
            {"role": "user", "content": prompt}
        ],
        response_format={"type": "json_object"},
        temperature=0.1,
        max_tokens=600
    )
    return parse_json(response.choices[0].message.content)


def analyze_openai_compatible(client, model, prompt, provider_name):
    return validate_analysis(
        openai_compatible_json(client, model, prompt, provider_name)
    )


def analyze_groq(prompt):
    return analyze_openai_compatible(
        groq_client, GROQ_MODEL, prompt, "Groq")


# ==================================
# OPENROUTER MARKET ANALYSIS
# ==================================

def analyze_openrouter(prompt):
    return analyze_openai_compatible(
        openrouter_client, OPENROUTER_MODEL, prompt, "OpenRouter")




# ==================================
# MAIN ANALYSIS WITH FALLBACK
# ==================================

# Providers that hard-failed this run are skipped thereafter.
_disabled_providers = set()

_HARD_FAILURE_MARKERS = (
    "429", "402", "404", "RESOURCE_EXHAUSTED",
    "Insufficient Balance", "unavailable for free", "quota",
)


def _is_hard_failure(error):
    text = str(error)
    return any(marker in text for marker in _HARD_FAILURE_MARKERS)


def analyze_news(title, summary=""):

    prompt = market_prompt(title, summary)

    providers = [
        ("Gemini", analyze_gemini),
        ("Groq", analyze_groq),
        ("OpenRouter", analyze_openrouter)
    ]

    for provider_name, provider_function in providers:

        if provider_name in _disabled_providers:
            continue

        started = time.monotonic()
        try:

            result = provider_function(prompt)

            elapsed = time.monotonic() - started
            print(f"Analysis ok ({elapsed:.1f}s)")

            return result

        except Exception as e:

            elapsed = time.monotonic() - started
            print(f"Analysis provider error ({elapsed:.1f}s): {type(e).__name__}")
            if _is_hard_failure(e):
                _disabled_providers.add(provider_name)
                print("Provider disabled for this run")

    print("Analysis unavailable")

    return {
        "market": False,
        "category": "other",
        "sentiment": "unclear",
        # 0 = unknown. Never label unanalysed news as LOW importance:
        # a breaking story must not look unimportant just because
        # every AI provider happened to be down.
        "importance": 0,
        "impact": "Analysis unavailable. All AI providers failed.",
        "burmese_title": "",
        "status": "unavailable",
    }


def analyze_and_translate(title, summary=""):
    """One AI call per post: analysis + Burmese headline."""
    analysis = analyze_news(title, summary)
    burmese_title = analysis.get("burmese_title", "").strip()
    if not burmese_title:
        burmese_title = "ဘာသာပြန်ရန် ယာယီမရရှိနိုင်ပါ။"
    return analysis, burmese_title


# ==================================
# FORMAT MARKET ANALYSIS
# ==================================

def format_analysis(result):

    categories = {
        "politics": "Politics",
        "war_conflict": "War / Conflict",
        "economy_trade": "Economy / Trade",
        "crypto": "Crypto",
        "financial_markets": "Financial Markets",
        "entertainment": "🎬 Entertainment",
        "weather": "🌦 Weather",
        "other": "Other"
    }

    sentiments = {
        "bullish": "🟢 Bullish",
        "bearish": "🔴 Bearish",
        "neutral": "⚪ Neutral",
        "unclear": "❔ Unclear"
    }

    importance_map = {
        0: "⚪ UNKNOWN",
        1: "🟢 LOW",
        2: "🟡 MEDIUM",
        3: "🔴 HIGH"
    }

    if not result or result.get("status") == "unavailable":
        return ("⚪ Analysis unavailable\n"
                "📝 AI analysis could not be completed for this item.")

    category = result["category"]
    sentiment = result["sentiment"]
    importance = result["importance"]

    return (
        f"{categories.get(category, 'Other')}  •  "
        f"{sentiments.get(sentiment, '❔ Unclear')}  •  "
        f"{importance_map.get(importance, '⚪ UNKNOWN')}\n"
        f"📝 {result['impact']}"
    )





# ==================================
# RESEARCH TOOL (HIGH importance only)
# ==================================
# For HIGH-importance items the agent reads the source article
# itself and adds verified key facts. Fail-soft: any error just
# means no research notes, the post still goes out.

RESEARCH_ENABLED = os.getenv("RESEARCH_ENABLED", "1") not in ("0", "false", "")


def _is_public_url(url):
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        infos = socket.getaddrinfo(parsed.hostname, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local \
                    or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def extract_article_text(html_text, limit=6000):
    text = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>",
                  " ", html_text or "")
    text = clean_text(text)
    return text[:limit]


def fetch_article_text(url, max_redirects=3, max_bytes=500_000):
    """Fetch an article, validating every redirect hop.

    requests would otherwise follow a redirect from a public URL to a
    private/internal address without re-checking it (SSRF). Redirects
    are followed manually so each target passes _is_public_url, and
    the body is streamed with a hard size cap instead of downloading
    an unbounded response first.
    """
    current = url
    try:
        for _ in range(max_redirects + 1):
            if not _is_public_url(current):
                print("Research: blocked URL")
                return ""
            r = requests.get(
                current,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; NewsAgent/1.0)"},
                timeout=10,
                allow_redirects=False,
                stream=True,
            )
            try:
                if r.status_code in (301, 302, 303, 307, 308):
                    location = r.headers.get("Location", "")
                    if not location:
                        return ""
                    current = urljoin(current, location)
                    continue
                if not r.ok:
                    print("Research fetch failed:", r.status_code)
                    return ""
                content_type = r.headers.get("Content-Type", "").lower()
                if content_type and not any(
                        kind in content_type for kind in
                        ("text/html", "text/plain", "application/xhtml")):
                    print("Research: unsupported content type")
                    return ""
                chunks = []
                total = 0
                for chunk in r.iter_content(chunk_size=16_384):
                    if not chunk:
                        continue
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= max_bytes:
                        break
                body = b"".join(chunks)[:max_bytes]
                encoding = r.encoding or "utf-8"
                return extract_article_text(
                    body.decode(encoding, errors="replace"))
            finally:
                r.close()
        print("Research: too many redirects")
        return ""
    except Exception as e:
        print("Research fetch error:", type(e).__name__)
        return ""


def research_prompt(title, article_text):
    return f"""
You are a research assistant verifying a high-importance news item
against its source article.

HEADLINE:
{title}

SOURCE ARTICLE TEXT:
{article_text}

Return ONLY valid JSON with these fields:

{{
  "key_facts": ["fact one", "fact two"],
  "context": "One or two sentences of useful context.",
  "caution": "Anything unconfirmed or speculative, or empty string."
}}

RULES:
1. key_facts: at most 3 short facts stated in the article itself.
2. Do not invent facts, numbers or quotes not in the article.
3. If the article text is unrelated or too thin, return empty
   key_facts, empty context and caution "Source text insufficient."
"""


def _json_providers():
    return [
        ("Gemini", gemini_json),
        ("Groq", lambda prompt: openai_compatible_json(
            groq_client, GROQ_MODEL, prompt, "Groq")),
        ("OpenRouter", lambda prompt: openai_compatible_json(
            openrouter_client, OPENROUTER_MODEL, prompt, "OpenRouter")),
    ]


def research_news(title, link):
    """Return formatted research notes, or '' when unavailable."""
    if not RESEARCH_ENABLED:
        return ""
    article_text = fetch_article_text(link)
    if len(article_text) < 200:
        print("Research: article text too thin, skipping")
        return ""
    prompt = research_prompt(title, article_text)
    for provider_name, provider_function in _json_providers():
        if provider_name in _disabled_providers:
            continue
        try:
            data = provider_function(prompt)
            facts = [str(f).strip() for f in data.get("key_facts", [])
                     if str(f).strip()][:3]
            context = str(data.get("context", "") or "").strip()
            caution = str(data.get("caution", "") or "").strip()
            if not facts and not context:
                return ""
            lines = ["\U0001f50e RESEARCH NOTES"]
            lines += [f"• {fact[:300]}" for fact in facts]
            if context:
                lines.append(context[:500])
            if caution:
                lines.append(f"⚠️ {caution[:300]}")
            print("Research ok")
            return "\n".join(lines)
        except Exception as e:
            print("Research provider error:", type(e).__name__)
            if _is_hard_failure(e):
                _disabled_providers.add(provider_name)
    return ""


# ==================================
# TELEGRAM
# ==================================

def send_telegram(message, html_mode=False):
    if html_mode:
        message = truncate_telegram_html(message, 4096)
    elif len(message or "") > 4096:
        message = message[:4095] + "…"

    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={
                "chat_id": CHANNEL_ID,
                "text": message,
                **({"parse_mode": "HTML"} if html_mode else {}),
                "disable_web_page_preview": True
            },
            timeout=30
        )

        print("Telegram:", r.status_code)

        if not r.ok:
            print("Telegram error:", r.status_code)

        return r.ok

    except Exception as e:
        print("Telegram error:", type(e).__name__)
        return False


# ==================================
# CLEAN RSS CONTENT
# ==================================

def clean_text(text):

    if not text:
        return ""

    text = html.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)

    return text.strip()


def valid_title(title):

    if not title:
        return False

    title = title.strip()

    if not title:
        return False

    if "[No Title]" in title:
        return False

    return True


# ==================================
# PROCESS NEWS
# ==================================


_HTML_TOKEN_RE = re.compile(
    r"<(/?)([a-zA-Z][a-zA-Z0-9]*)(?:\s[^>]*)?>|&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);")


def truncate_telegram_html(text, limit=1024):
    """Truncate Telegram HTML to `limit` visible characters.

    Telegram counts caption length after entities are parsed, so tags
    do not count. A plain [:1024] slice can cut through a tag or an
    entity and make Telegram reject the whole photo post. This keeps
    whole tags/entities, adds an ellipsis, and closes any open tags.
    """
    text = text or ""
    visible = len(html.unescape(re.sub(r"<[^>]+>", "", text)))
    if visible <= limit:
        return text
    budget = max(0, limit - 1)  # room for the ellipsis
    out = []
    open_tags = []
    used = 0
    pos = 0
    for match in _HTML_TOKEN_RE.finditer(text):
        plain = text[pos:match.start()]
        if used + len(plain) > budget:
            out.append(plain[:budget - used])
            used = budget
            pos = match.start()
            break
        out.append(plain)
        used += len(plain)
        token = match.group(0)
        if token.startswith("<"):
            closing, tag = match.group(1), match.group(2).lower()
            if closing:
                if tag in open_tags:
                    while open_tags and open_tags[-1] != tag:
                        out.append(f"</{open_tags.pop()}>")
                    if open_tags:
                        open_tags.pop()
                out.append(token)
            else:
                open_tags.append(tag)
                out.append(token)
        else:  # entity counts as one visible character
            if used + 1 > budget:
                pos = match.start()
                break
            out.append(token)
            used += 1
        pos = match.end()
        if used >= budget:
            break
    else:
        plain = text[pos:]
        if used + len(plain) > budget:
            out.append(plain[:budget - used])
        else:
            out.append(plain)
    out.append("…")
    for tag in reversed(open_tags):
        out.append(f"</{tag}>")
    return "".join(out)


def send_telegram_photo(photo_url, caption):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
            json={"chat_id": CHANNEL_ID, "photo": photo_url,
                  "caption": truncate_telegram_html(caption, 1024),
                  "parse_mode": "HTML"},
            timeout=30)
        print("Telegram photo:", r.status_code)
        return r.ok
    except Exception as e:
        print("Telegram photo error:", type(e).__name__)
        return False


def build_message(source_name, title, mm, analysis_text, link,
                  watch_text=""):
    """Clean Telegram HTML card: electric header, bold headline,
    Burmese line, analysis in a quote box, source link."""
    esc = html.escape
    watch = ""
    if watch_text:
        watch = "\n" + esc(watch_text.strip())
    return (
        f"⚡ <b>{esc(source_name)}</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"<b>{esc(title)}</b>\n\n"
        f"🇲🇲 {esc(mm)}\n\n"
        f"<blockquote>{esc(analysis_text)}</blockquote>\n"
        f'🔗 <a href="{esc(link, quote=True)}">Source</a>'
        f"{watch}"
    )


def process_news(entry, source_name, emoji=""):

    title = getattr(entry, "title", "").strip()

    if not valid_title(title):
        print("Skipped: Invalid title")
        return False

    link = getattr(entry, "link", "").strip()

    summary = clean_text(
        getattr(entry, "summary", "")
    )

    print("--------------------------------")
    print("Processing:", title)

    # Duplicate detection (history in Supabase). A duplicate counts
    # as handled so last-link tracking can still advance.
    if is_duplicate(news_fingerprint(link, title)):
        print("Skipped duplicate")
        return True

    # Market analysis + Burmese translation in one AI call
    analysis, mm = analyze_and_translate(title, summary)
    analysis_text = format_analysis(analysis)

    research_text = ""
    if analysis.get("importance") == 3:
        research_text = research_news(title, link)
        if research_text:
            analysis_text = analysis_text + "\n\n" + research_text

    watch_text = free_watch_links(source_name, title)

    message = build_message(source_name, title, mm, analysis_text,
                            link, watch_text)

    photo = ""
    thumbs = getattr(entry, "media_thumbnail", None) or []
    if thumbs:
        photo = thumbs[0].get("url", "")
    sent = (send_telegram_photo(photo, message) if photo
            else send_telegram(message, html_mode=True))

    # News history (additive; failures here never block the flow)
    record_news(
        source_name, title, link, summary, mm, analysis, sent,
        published=getattr(entry, "published", "")
    )

    if sent:
        print(source_name, "sent")
        return True

    print(source_name, "send failed")
    return False


# ==================================
# PROCESS RSS FEED
# ==================================

def process_feed(rss_url, last_file, source_name):

    try:

        feed = feedparser.parse(rss_url)

        if not feed.entries:
            print(source_name, "No RSS entries")
            return

        newest_link = feed.entries[0].link
        last_id = get_last(last_file)

        print(source_name, "Latest:", newest_link)
        print(source_name, "Last Saved:", last_id)

        if not last_id:

            save_last(last_file, newest_link)
            print("First Run:", source_name)
            return

        if newest_link == last_id:
            print("No New News:", source_name)
            return

        new_posts = []
        found_last = False

        for entry in feed.entries:

            if getattr(entry, "link", "") == last_id:
                found_last = True
                break

            new_posts.append(entry)

        if not found_last:
            # Saved link fell out of the RSS window. Posting the
            # whole feed would flood the channel with old news.
            if supabase_enabled():
                # History dedup makes a capped backlog safe:
                # already-sent items are skipped in process_news.
                print(source_name,
                      "Last link not in feed; checking capped backlog")
                new_posts = new_posts[:MAX_BACKLOG_POSTS]
            else:
                print(source_name,
                      "Last link not in feed; resetting baseline, "
                      "not posting backlog")
                save_last(last_file, newest_link)
                return

        new_posts.reverse()

        if len(new_posts) > MAX_POSTS_PER_RUN:
            skipped = len(new_posts) - MAX_POSTS_PER_RUN
            new_posts = new_posts[-MAX_POSTS_PER_RUN:]
            print(source_name,
                  f"Skipping {skipped} stale backlog posts, "
                  f"posting newest {MAX_POSTS_PER_RUN}")

        print(source_name, "New Posts:", len(new_posts))

        all_sent = True

        for index, entry in enumerate(new_posts):

            if index and AI_PACE_SECONDS > 0:
                time.sleep(AI_PACE_SECONDS)

            sent = process_news(
                entry,
                source_name,
                ""
            )

            if not sent:
                all_sent = False

        # Save only when all posts were successfully sent
        if all_sent and new_posts:
            save_last(last_file, newest_link)
            print(source_name, "Tracking Updated")

        elif not new_posts:
            print(source_name, "Previous post not found in RSS feed")

    except Exception as e:

        print(source_name, "RSS Error:", e)


# ==================================
# WATCHER GURU (Bluesky mirror of X)
# ==================================
# Watcher Guru has no official RSS and the X API is paid, but
# their Bluesky account mirrors the same breaking posts and the
# public API needs no key. Fail-soft: any error just skips.

WATCHERGURU_API = (
    "https://public.api.bsky.app/xrpc/"
    "app.bsky.feed.getAuthorFeed?actor=watcher.guru&limit=20"
)
WATCHERGURU_FILE = "state/last_watcherguru.txt"


def _watcherguru_entry(item):
    """Convert one Bluesky feed item to a news entry, or None."""
    if item.get("reason") is not None:  # repost
        return None
    post = item.get("post") or {}
    record = post.get("record") or {}
    if record.get("reply"):
        return None
    text = (record.get("text") or "").strip()
    upper = text.upper()
    if not (upper.startswith("JUST IN") or upper.startswith("BREAKING")):
        return None
    uri = post.get("uri") or ""
    if not uri:
        return None
    rkey = uri.rsplit("/", 1)[-1]
    link = f"https://bsky.app/profile/watcher.guru/post/{rkey}"
    thumbs = []
    embed = post.get("embed") or {}
    for img in embed.get("images") or []:
        url = img.get("fullsize") or img.get("thumb") or ""
        if url:
            thumbs.append({"url": url})
            break
    return SimpleNamespace(
        title=text, link=link, summary=text,
        published=record.get("createdAt", ""),
        media_thumbnail=thumbs, _uri=uri,
    )


def process_watcherguru():
    source_name = "⚡ WATCHER GURU"
    try:
        r = requests.get(WATCHERGURU_API, timeout=20)
        r.raise_for_status()
        items = (r.json() or {}).get("feed") or []
        entries = [e for e in (_watcherguru_entry(i) for i in items) if e]
        if not entries:
            print(source_name, "No entries")
            return
        newest_uri = entries[0]._uri
        last_id = get_last(WATCHERGURU_FILE)
        if not last_id:
            save_last(WATCHERGURU_FILE, newest_uri)
            print("First Run:", source_name, "baseline saved")
            return
        if newest_uri == last_id:
            print("No New News:", source_name)
            return
        new_posts, found_last = [], False
        for entry in entries:
            if entry._uri == last_id:
                found_last = True
                break
            new_posts.append(entry)
        if not found_last:
            if supabase_enabled():
                new_posts = new_posts[:MAX_BACKLOG_POSTS]
            else:
                save_last(WATCHERGURU_FILE, newest_uri)
                print(source_name, "baseline reset, no flood")
                return
        new_posts.reverse()
        if len(new_posts) > MAX_POSTS_PER_RUN:
            new_posts = new_posts[-MAX_POSTS_PER_RUN:]
        all_sent = True
        for index, entry in enumerate(new_posts):
            if index and AI_PACE_SECONDS > 0:
                time.sleep(AI_PACE_SECONDS)
            if not process_news(entry, source_name, ""):
                all_sent = False
        if all_sent and new_posts:
            save_last(WATCHERGURU_FILE, newest_uri)
            print(source_name, "Tracking Updated")
    except Exception as e:
        print(source_name, "Error:", type(e).__name__)

# ==================================
# ENTERTAINMENT: legal free-watch links
# ==================================
# Only official/legal free services are linked (no pirated
# downloads): Viki free K-drama, official YouTube channels,
# Billboard Hot 100 chart.

def free_watch_links(source_name, title):
    links = []
    name = source_name.upper()
    if "K-DRAMA" in name or "K-POP" in name:
        links.append("▶️ Free ကြည့်ရန် (Viki): https://www.viki.com")
        links.append("▶️ Official YouTube: "
                     "https://www.youtube.com/@HYBELABELS")
    if "BTS" in title.upper():
        links.append("💜 BTS Official: "
                     "https://www.youtube.com/@HYBELABELS")
    if "BILLBOARD" in name:
        links.append("🏆 Hot 100: "
                     "https://www.billboard.com/charts/hot-100/")
    if "RAP" in name:
        links.append("▶️ Official videos: https://www.youtube.com")
    if not links:
        return ""
    return "\n\n🎬 Free Watch / Listen:\n" + "\n".join(links)


# ==================================
# WEATHER (Open-Meteo, free, no API key)
# ==================================
# Major Myanmar cities: today in the daily digest, 7-day
# outlook for the big three, and severe-weather alerts on
# every run (once per city per day via a marker row).

WEATHER_CITIES = [
    ("ရန်ကုန် Yangon", 16.84, 96.17),
    ("မန္တလေး Mandalay", 21.98, 96.08),
    ("နေပြည်တော် Naypyidaw", 19.76, 96.07),
    ("ပဲခူး Bago", 17.34, 96.48),
    ("ပုသိမ် Pathein", 16.78, 94.73),
    ("မော်လမြိုင် Mawlamyine", 16.49, 97.63),
    ("တောင်ကြီး Taunggyi", 20.78, 97.04),
    ("မြစ်ကြီးနား Myitkyina", 25.38, 97.40),
    ("စစ်တွေ Sittwe", 20.15, 92.90),
    ("မကွေး Magway", 20.15, 94.92),
    ("မုံရွာ Monywa", 22.11, 95.14),
    ("လားရှိုး Lashio", 22.97, 97.75),
    ("ထားဝယ် Dawei", 14.08, 98.20),
    ("ဘားအံ Hpa-an", 16.89, 97.63),
    ("ပြည် Pyay", 18.82, 95.22),
]

# WMO weather codes -> Burmese label
WEATHER_CODES = {
    0: "☀️ နေသာမည်", 1: "🌤 အနည်းငယ်တိမ်ရှိ", 2: "⛅ တိမ်အသင့်အတင့်",
    3: "☁️ တိမ်ထူမည်", 45: "🌫 မြူဆိုင်းမည်", 48: "🌫 မြူဆိုင်းမည်",
    51: "🌦 မိုးဖွဲဖွဲ", 53: "🌦 မိုးဖွဲဖွဲ", 55: "🌧 မိုးဖွဲ",
    61: "🌧 မိုးအနည်းငယ်", 63: "🌧 မိုးအသင့်အတင့်",
    65: "🌧 မိုးသည်းထန်", 80: "🌦 မိုးရွာသွန်းမည်",
    81: "🌧 မိုးရွာသွန်းမည်", 82: "⛈ မိုးသည်းထန်ရွာသွန်းမည်",
    95: "⛈ မိုးကြိုးမုန်တိုင်း", 96: "⛈ မိုးကြိုးမုန်တိုင်း+မိုးသီး",
    99: "⛈ မိုးကြိုးမုန်တိုင်း+မိုးသီး",
}

SEVERE_CODES = {65, 82, 95, 96, 99}


WEATHER_CHECK_FILE = "state/last_weather_check.txt"
WEATHER_CHECK_INTERVAL_SECONDS = 55 * 60


def fetch_weather_all(days=7):
    """All cities in ONE Open-Meteo request.

    The old per-city loop made 15 requests on every 5-minute run
    (4,320/day). Open-Meteo accepts comma-separated coordinates and
    returns one result per location, in request order.
    Returns {english_city_name: daily_dict}; {} on failure.
    """
    try:
        r = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": ",".join(str(lat) for _, lat, _ in WEATHER_CITIES),
                "longitude": ",".join(str(lon) for _, _, lon in WEATHER_CITIES),
                "daily": "weather_code,temperature_2m_max,"
                         "temperature_2m_min,"
                         "precipitation_probability_max,"
                         "wind_speed_10m_max",
                "timezone": "Asia/Yangon",
                "forecast_days": days,
            },
            timeout=20,
        )
        if r.status_code != 200:
            print("Weather API error:", r.status_code)
            return {}
        payload = r.json()
        if isinstance(payload, dict):
            payload = [payload]
        data = {}
        for (name, _, _), item in zip(WEATHER_CITIES, payload):
            daily = (item or {}).get("daily")
            if daily:
                data[name.split()[-1]] = daily
        return data
    except Exception as e:
        print("Weather fetch error:", type(e).__name__)
        return {}


def _weather_check_due(now):
    """True if the severe-weather check has not run in ~an hour.

    Daily severe-weather codes do not change every 5 minutes, so
    polling on every run only burns API quota. The timestamp lives in
    a state file the workflow already commits (state/last_*.txt).
    """
    try:
        with open(WEATHER_CHECK_FILE, encoding="utf-8") as fh:
            last = datetime.fromisoformat(fh.read().strip())
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        elapsed = (now - last).total_seconds()
        return elapsed >= WEATHER_CHECK_INTERVAL_SECONDS
    except Exception:
        return True


def _mark_weather_checked(now):
    try:
        directory = os.path.dirname(WEATHER_CHECK_FILE)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(WEATHER_CHECK_FILE, "w", encoding="utf-8") as fh:
            fh.write(now.isoformat())
    except Exception as e:
        print("Weather check state error:", type(e).__name__)


def _weather_icon(code):
    label = WEATHER_CODES.get(code, "🌦")
    return label.split()[0]


def weather_digest_text():
    """Compact weather block: big three detailed, the rest in
    two short lines, 7-day outlook for Yangon only."""
    data = fetch_weather_all(days=7)
    if not data:
        return ""
    lines = ["", "🌦 WEATHER — ဒီနေ့", "━━━━━━━━━━━━━━━"]
    for city in ("Yangon", "Mandalay", "Naypyidaw"):
        d = data.get(city)
        if not d:
            continue
        lines.append(
            f"{_weather_icon(d['weather_code'][0])} {city}  "
            f"{d['temperature_2m_min'][0]:.0f}–"
            f"{d['temperature_2m_max'][0]:.0f}°C  "
            f"🌧 {d['precipitation_probability_max'][0] or 0}%")
    others = []
    for name, lat, lon in WEATHER_CITIES[3:]:
        city = name.split()[-1]
        d = data.get(city)
        if d:
            others.append(
                f"{city} {_weather_icon(d['weather_code'][0])}"
                f"{d['temperature_2m_max'][0]:.0f}°")
    if others:
        lines.append("")
        lines.append(" • ".join(others[:6]))
        lines.append(" • ".join(others[6:]))
    d = data.get("Yangon")
    if d:
        week = "  ".join(
            f"{d['time'][i][8:]}/{d['time'][i][5:7]} "
            f"{_weather_icon(d['weather_code'][i])}"
            f"{d['temperature_2m_max'][i]:.0f}°"
            for i in range(min(7, len(d["time"]))))
        lines.append("")
        lines.append(f"📅 Yangon 7-day: {week}")
    return chr(10).join(lines)


def matpe_digest_text():
    """Myanmar black gram (matpe) price per viss. Fail-soft."""
    try:
        r = requests.get("https://imconnect.yangonsolution.com/",
                         timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        text = re.sub(r"<[^>]+>", " ", r.text)
        prices = re.findall(
            r"Black Matpe \(Urad\)\s*(FAQ|SQ)\s*([0-9,]+)", text)
        if not prices:
            return ""
        lines = ["", "🌾 မတ်ပဲဈေး — ရန်ကုန် (Bayintnaung)",
                 "━━━━━━━━━━━━━━━"]
        for grade, price in prices[:2]:
            viss = int(price.replace(",", ""))
            label = "အရည်အသွေးကောင်း" if grade == "SQ" else "ပုံမှန်"
            lines.append(f"• မတ်ပဲဈေး ({label}): {viss:,} ကျပ်/ပိဿာ")
        return chr(10).join(lines)
    except Exception as e:
        print("Matpe fetch error:", type(e).__name__)
        return ""


def maybe_send_weather_alerts(now=None):
    """Severe weather (storm/heavy rain/strong wind) alert,
    at most once per city per day. Checked about hourly, not on
    every 5-minute run."""
    if not supabase_enabled():
        return False
    now = now or datetime.now(DIGEST_TZ)
    if not _weather_check_due(now):
        return False
    data = fetch_weather_all(days=1)
    if not data:
        # Do not mark checked: retry on the next run.
        return False
    _mark_weather_checked(now)
    date_label = now.strftime("%Y-%m-%d")
    alerts = []
    for name, lat, lon in WEATHER_CITIES:
        d = data.get(name.split()[-1])
        if not d:
            continue
        code = d["weather_code"][0]
        wind = d["wind_speed_10m_max"][0] or 0
        if code not in SEVERE_CODES and wind < 50:
            continue
        marker = f"weather://{date_label}/{name.split()[-1]}"
        if is_duplicate(news_fingerprint(marker, f"Weather alert {name} {date_label}")):
            continue
        alerts.append((name, code, wind, marker))
    if not alerts:
        return False
    lines = ["⚠️🌦 မိုးလေဝသ သတိပေးချက် (ဒီနေ့)"]
    for name, code, wind, marker in alerts:
        lines.append(
            f"• {name}: {WEATHER_CODES.get(code, '⛈')} "
            f"လေတိုက်နှုန်း {wind:.0f} km/h")
    lines.append("အပြင်ထွက်ရင် သတိထားပါ။")
    sent = send_telegram("\n".join(lines))
    if sent:
        for name, code, wind, marker in alerts:
            record_news("WEATHER ALERT",
                        f"Weather alert {name} {date_label}",
                        marker, "", "", {"category": "weather"}, True)
    return sent


# ==================================
# DAILY DIGEST
# ==================================
# Once a day (after DIGEST_HOUR Yangon time) the agent posts a
# summary of the day's HIGH/MEDIUM news from Supabase history.
# A marker row in news_items prevents duplicate digests, so no
# extra workflow schedule is needed: the first evening run sends it.

DIGEST_HOUR = int(os.getenv("DIGEST_HOUR", "20"))
DIGEST_TZ = ZoneInfo(os.getenv("DIGEST_TZ", "Asia/Yangon"))


def fetch_recent_news(hours=24, limit=50):
    if not supabase_enabled():
        return []
    since = (datetime.now(timezone.utc)
             - timedelta(hours=hours)).isoformat()
    try:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/news_items",
            headers=_supabase_headers(),
            params={
                "select": "source,title,burmese_title,link,category,"
                          "sentiment,importance,impact,created_at",
                "telegram_sent": "eq.true",
                "source": "neq.DAILY DIGEST",
                "created_at": f"gte.{since}",
                "order": "importance.desc,created_at.desc",
                "limit": str(limit),
            },
            timeout=10,
        )
        if not r.ok:
            print("Digest fetch failed:", r.status_code)
            return []
        return r.json()
    except Exception as e:
        print("Digest fetch error:", type(e).__name__)
        return []


def format_digest(rows, date_label):
    high = [r for r in rows if r.get("importance") == 3][:5]
    medium = [r for r in rows if r.get("importance") == 2][:5]
    lines = [f"🗞 DAILY DIGEST — {date_label}",
             f"ဒီနေ့ သတင်း {len(rows)} ခု ပို့ခဲ့ပါတယ်။", ""]
    if high:
        lines.append("🔴 HIGH importance")
        for r in high:
            title = r.get("burmese_title") or r.get("title", "")
            lines.append(f"• {title[:200]}")
            if r.get("impact"):
                lines.append(f"  ↳ {r['impact'][:200]}")
        lines.append("")
    if medium:
        lines.append("🟠 MEDIUM importance")
        for r in medium:
            title = r.get("burmese_title") or r.get("title", "")
            lines.append(f"• {title[:200]}")
        lines.append("")
    if not high and not medium:
        lines.append("ဒီနေ့ အရေးကြီးသတင်း မရှိခဲ့ပါ။")
    return "\n".join(lines).strip()[:4000]


def maybe_send_daily_digest(now=None):
    if not supabase_enabled():
        return False
    now = now or datetime.now(DIGEST_TZ)
    force = os.getenv("DIGEST_FORCE") == "1"
    if not force and now.hour < DIGEST_HOUR:
        return False
    date_label = now.strftime("%Y-%m-%d")
    marker_link = f"digest://{date_label}"
    if is_duplicate(news_fingerprint(marker_link, f"Daily digest {date_label}")):
        print("Daily digest already sent for", date_label)
        return False
    rows = fetch_recent_news()
    if not rows:
        print("Daily digest: no news in last 24h, skipping")
        return False
    sent = send_telegram(format_digest(rows, date_label))
    if sent:
        record_news("DAILY DIGEST", f"Daily digest {date_label}",
                    marker_link, "", "", {}, True)
        weather = weather_digest_text().strip()
        if weather:
            send_telegram(weather)
        market = market_digest_text().strip()
        if market:
            send_telegram(market)
        print("Daily digest sent for", date_label)
    return sent



def market_digest_text():
    """Categorized market block: matpe, rice, gold. Fail-soft."""
    lines = ["💹 ဈေးကွက် — ဒီနေ့", "━━━━━━━━━━━━━━━"]
    matpe = matpe_digest_text().strip()
    if matpe:
        lines.append(matpe)
    try:
        r = requests.get("https://wisarra.com/en/market-price",
                         timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        text = re.sub(r"<[^>]+>", " ", r.text)
        text = re.sub(r"\s+", " ", text)
        rice = []
        for label, pat in [
                ("ရွှေဘိုပေါ်ဆန်း", r"Rice \(Shwebo Paw San\)[^0-9]*(\d+)\s+(\d+)"),
                ("ဧည့်မထ", r"Rice \(Emata 25%\)[^0-9]*(\d+)\s+(\d+)")]:
            m = re.search(pat, text)
            if m:
                rice.append(f"• {label}: {int(m.group(1)):,}–"
                            f"{int(m.group(2)):,} ကျပ်/အိတ်")
        if rice:
            lines += ["", "🍚 ဆန်ဈေး — ရန်ကုန်", "━━━━━━━━━━━━━━━"] + rice
    except Exception as e:
        print("Rice fetch error:", type(e).__name__)
    try:
        g = requests.get("https://api.gold-api.com/price/XAU",
                         timeout=15).json()
        price = g.get("price")
        if price:
            lines += ["", "🥇 ရွှေဈေး", "━━━━━━━━━━━━━━━",
                      f"• ကမ္ဘာ့ရွှေ: ${price:,.0f} / အောင်စ"]
    except Exception as e:
        print("Gold fetch error:", type(e).__name__)
    try:
        r = requests.get("https://etcurrency.com/usd-to-mmk-black-market",
                         timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        buy = re.search(r'Buy Rate.{0,40}value\\?":([0-9.]+)', r.text)
        sell = re.search(r'Sell Rate.{0,40}value\\?":([0-9.]+)', r.text)
        if buy and sell:
            usd = float(buy.group(1))
            lines += ["", "💵 ငွေလဲနှုန်း (ပြင်ပပေါက်ဈေး)", "━━━━━━━━━━━━━━━",
                      f"• 1 USD ဝယ် {usd:,.0f} / ရောင်း {float(sell.group(1)):,.0f} ကျပ်"]
            fx = requests.get(
                "https://api.exchangerate-api.com/v4/latest/USD",
                timeout=15).json().get("rates", {})
            for code, label in [("THB", "ထိုင်းဘတ်"), ("SGD", "စင်ကာပူဒေါ်လာ"),
                                ("CNY", "တရုတ်ယွမ်")]:
                if fx.get(code):
                    lines.append(f"• 1 {code} ({label}) = "
                                 f"{usd / fx[code]:,.0f} ကျပ်")
    except Exception as e:
        print("FX fetch error:", type(e).__name__)
    lines += ["", "⚠️ မှတ်ချက်: အချိန်နှင့်တပြေးညီ ဈေးပြောင်းလဲနိုင်ပါတယ်။"]
    return chr(10).join(lines) if len(lines) > 2 else ""


def maybe_send_matpe_morning(now=None):
    """Matpe price post once a day, first run at/after 10:00 Yangon."""
    if not supabase_enabled():
        return False
    now = now or datetime.now(DIGEST_TZ)
    if now.hour != 10:
        return False
    date_label = now.strftime("%Y-%m-%d")
    marker_link = f"matpe://{date_label}"
    if is_duplicate(news_fingerprint(marker_link, f"Matpe price {date_label}")):
        return False
    text = market_digest_text().strip()
    if not text:
        return False
    sent = send_telegram(text)
    if sent:
        record_news("MATPE PRICE", f"Matpe price {date_label}",
                    marker_link, "", "", {}, True)
        print("Matpe morning price sent for", date_label)
    return sent


def main():
    if not BOT_TOKEN or not CHANNEL_ID:
        raise SystemExit("BOT_TOKEN and CHANNEL_ID must be set")

    print("=================================")
    print("MYANMAR AI NEWS AGENT STARTING")
    print("History:", "on" if supabase_enabled() else "off")
    print("=================================")

    for source_name, rss_url, last_file in SOURCES:
        try:
            process_feed(rss_url, last_file, source_name)
        except Exception as e:
            # One broken source must not stop the others.
            print(source_name, "feed error:", type(e).__name__)

    try:
        process_watcherguru()
    except Exception as e:
        print("WATCHER GURU error:", type(e).__name__)

    maybe_send_weather_alerts()
    maybe_send_matpe_morning()
    maybe_send_daily_digest()

    print("=================================")
    print("BOT FINISHED")
    print("=================================")


if __name__ == "__main__":
    main()
            
