"""Unit tests for the news bot. No network, no real secrets.

Run: python -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402


def entry(link, title="Headline", summary="Summary"):
    return SimpleNamespace(link=link, title=title, summary=summary,
                           published="Mon, 21 Dec 2026 00:00:00 GMT")


class FingerprintTests(unittest.TestCase):
    def test_tracking_params_do_not_change_fingerprint(self):
        a = main.news_fingerprint("https://example.com/story?utm=x", "Big News!")
        b = main.news_fingerprint("https://example.com/story", "big news")
        self.assertEqual(a, b)

    def test_different_story_different_fingerprint(self):
        a = main.news_fingerprint("https://example.com/a", "One")
        b = main.news_fingerprint("https://example.com/b", "Two")
        self.assertNotEqual(a, b)


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        main._disabled_providers.clear()

    def tearDown(self):
        main._disabled_providers.clear()

    def test_validate_clamps_and_defaults(self):
        out = main.validate_analysis({
            "market_relevant": "yes", "category": "bogus",
            "sentiment": "bullish", "importance": 99, "impact": "x",
        })
        self.assertTrue(out["market"])
        self.assertEqual(out["category"], "other")
        self.assertEqual(out["importance"], 3)

    def test_not_market_forces_neutral_low(self):
        out = main.validate_analysis({
            "market_relevant": False, "category": "politics",
            "sentiment": "bullish", "importance": 3, "impact": "x",
        })
        self.assertEqual(out["sentiment"], "neutral")
        self.assertEqual(out["importance"], 1)

    def test_parse_json_with_code_fence(self):
        self.assertEqual(main.parse_json('```json\n{"a": 1}\n```'), {"a": 1})

    def test_provider_failover_order(self):
        calls = []

        def fail(prompt):
            calls.append("fail")
            raise RuntimeError("down")

        def ok(prompt):
            calls.append("ok")
            return {"market": False, "category": "other",
                    "sentiment": "neutral", "importance": 1, "impact": "none"}

        with mock.patch.object(main, "analyze_gemini", fail), \
                mock.patch.object(main, "analyze_groq", ok), \
                mock.patch.object(main, "analyze_openrouter", fail):
            result = main.analyze_news("Title", "Summary")
        self.assertEqual(calls, ["fail", "ok"])
        self.assertEqual(result["impact"], "none")

    def test_all_providers_fail_returns_safe_default(self):
        def fail(prompt):
            raise RuntimeError("down")

        with mock.patch.object(main, "analyze_gemini", fail), \
                mock.patch.object(main, "analyze_groq", fail), \
                mock.patch.object(main, "analyze_openrouter", fail):
            result = main.analyze_news("Title", "Summary")
        self.assertFalse(result["market"])
        # Unknown, never LOW: unanalysed news is not unimportant news.
        self.assertEqual(result["importance"], 0)
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("LOW", main.format_analysis(result))
        self.assertIn("Analysis unavailable",
                      main.format_analysis(result))


class SupabaseOffTests(unittest.TestCase):
    def test_disabled_by_default_fails_open(self):
        with mock.patch.object(main, "SUPABASE_URL", ""), \
                mock.patch.object(main, "SUPABASE_KEY", ""):
            self.assertFalse(main.supabase_enabled())
            self.assertFalse(main.is_duplicate("abc"))
            self.assertFalse(main.record_news(
                "SRC", "T", "https://e.com", "", "", {}, True))


class SupabaseHeaderTests(unittest.TestCase):
    def test_new_secret_key_not_sent_as_bearer(self):
        with mock.patch.object(main, "SUPABASE_KEY", "sb_secret_test"):
            headers = main._supabase_headers()
        self.assertEqual(headers["apikey"], "sb_secret_test")
        self.assertNotIn("Authorization", headers)

    def test_legacy_jwt_sent_as_bearer(self):
        with mock.patch.object(main, "SUPABASE_KEY", "eyJhbGciOiJIUzI1NiJ9.x.y"):
            headers = main._supabase_headers()
        self.assertTrue(headers["Authorization"].startswith("Bearer eyJ"))


class ProcessFeedTests(unittest.TestCase):
    def setUp(self):
        fd, self.last_file = tempfile.mkstemp()
        os.close(fd)

    def tearDown(self):
        os.unlink(self.last_file)

    def run_feed(self, entries, last, supabase=False):
        main.save_last(self.last_file, last)
        feed = SimpleNamespace(entries=entries)
        sent = []
        with mock.patch.object(main, "AI_PACE_SECONDS", 0), \
                mock.patch.object(main.feedparser, "parse", return_value=feed), \
                mock.patch.object(main, "supabase_enabled",
                                  return_value=supabase), \
                mock.patch.object(
                    main, "process_news",
                    side_effect=lambda e, s, em: sent.append(e.link) or True):
            main.process_feed("https://feed", self.last_file, "SRC")
        return sent

    def test_only_new_posts_oldest_first(self):
        entries = [entry("https://e/3"), entry("https://e/2"),
                   entry("https://e/1")]
        sent = self.run_feed(entries, "https://e/1")
        self.assertEqual(sent, ["https://e/2", "https://e/3"])
        self.assertEqual(main.get_last(self.last_file), "https://e/3")

    def test_no_new_news(self):
        sent = self.run_feed([entry("https://e/1")], "https://e/1")
        self.assertEqual(sent, [])

    def test_last_link_missing_without_db_resets_baseline_no_flood(self):
        entries = [entry(f"https://e/{i}") for i in range(20, 0, -1)]
        sent = self.run_feed(entries, "https://e/gone", supabase=False)
        self.assertEqual(sent, [])
        self.assertEqual(main.get_last(self.last_file), "https://e/20")

    def test_last_link_missing_with_db_caps_backlog(self):
        entries = [entry(f"https://e/{i}") for i in range(20, 0, -1)]
        sent = self.run_feed(entries, "https://e/gone", supabase=True)
        self.assertEqual(len(sent), main.MAX_BACKLOG_POSTS)
        self.assertEqual(sent[-1], "https://e/20")


class ProcessNewsTests(unittest.TestCase):
    def test_duplicate_is_skipped_without_ai_or_telegram(self):
        with mock.patch.object(main, "is_duplicate", return_value=True), \
                mock.patch.object(main, "analyze_and_translate") as ai, \
                mock.patch.object(main, "send_telegram") as tg:
            handled = main.process_news(entry("https://e/1"), "SRC", "")
        self.assertTrue(handled)
        ai.assert_not_called()
        tg.assert_not_called()



class ForeignScriptGuardTests(unittest.TestCase):

    def test_foreign_script_guard(self):
        self.assertFalse(main.has_foreign_script("မြန်မာခေါင်းစဉ် Trump ၂၀၂၆"))
        self.assertTrue(main.has_foreign_script("မြန်မာ中文"))
        self.assertTrue(main.has_foreign_script("မြန်မာภาษาไทย"))
        with self.assertRaises(ValueError):
            main.validate_analysis({"burmese_title": "ခေါင်းစဉ်中文"})



if __name__ == "__main__":
    unittest.main()


class CombinedCallTests(unittest.TestCase):
    def setUp(self):
        main._disabled_providers.clear()

    def tearDown(self):
        main._disabled_providers.clear()

    def test_burmese_title_from_same_call(self):
        fake = {"market": True, "category": "politics",
                "sentiment": "neutral", "importance": 2,
                "impact": "x", "burmese_title": "မြန်မာခေါင်းစဉ်"}
        with mock.patch.object(main, "analyze_news", return_value=fake):
            analysis, mm = main.analyze_and_translate("Title", "S")
        self.assertEqual(mm, "မြန်မာခေါင်းစဉ်")
        self.assertTrue(analysis["market"])

    def test_hard_failure_disables_provider_for_run(self):
        calls = []

        def quota(prompt):
            calls.append("gemini")
            raise RuntimeError("429 RESOURCE_EXHAUSTED quota")

        def ok(prompt):
            calls.append("groq")
            return {"market": False, "category": "other",
                    "sentiment": "neutral", "importance": 1,
                    "impact": "none", "burmese_title": "ခေါင်းစဉ်"}

        with mock.patch.object(main, "analyze_gemini", quota), \
                mock.patch.object(main, "analyze_groq", ok), \
                mock.patch.object(main, "analyze_openrouter", quota):
            main.analyze_news("T1", "S")
            main.analyze_news("T2", "S")
        # Gemini tried once, then skipped; Groq handled both posts
        self.assertEqual(calls, ["gemini", "groq", "groq"])


class FreshnessCapTests(unittest.TestCase):
    def test_backlog_capped_to_newest(self):
        fd, last_file = tempfile.mkstemp()
        os.close(fd)
        try:
            main.save_last(last_file, "https://e/0")
            entries = [entry(f"https://e/{i}") for i in range(25, 0, -1)]
            entries.append(entry("https://e/0"))
            feed = SimpleNamespace(entries=entries)
            sent = []
            with mock.patch.object(main, "AI_PACE_SECONDS", 0), \
                    mock.patch.object(main, "MAX_POSTS_PER_RUN", 10), \
                    mock.patch.object(main.feedparser, "parse",
                                      return_value=feed), \
                    mock.patch.object(
                        main, "process_news",
                        side_effect=lambda e, s, em: sent.append(e.link) or True):
                main.process_feed("https://feed", last_file, "SRC")
            self.assertEqual(len(sent), 10)
            self.assertEqual(sent[0], "https://e/16")
            self.assertEqual(sent[-1], "https://e/25")
        finally:
            os.unlink(last_file)


class ResearchTests(unittest.TestCase):
    def setUp(self):
        main._disabled_providers.clear()

    def tearDown(self):
        main._disabled_providers.clear()

    def test_extract_article_text_strips_scripts(self):
        html_doc = ("<html><script>evil()</script><style>x{}</style>"
                    "<body><p>Real fact here.</p></body></html>")
        text = main.extract_article_text(html_doc)
        self.assertIn("Real fact here.", text)
        self.assertNotIn("evil", text)

    def test_private_url_blocked(self):
        self.assertFalse(main._is_public_url("http://127.0.0.1/admin"))
        self.assertFalse(main._is_public_url("ftp://example.com/x"))
        self.assertEqual(main.fetch_article_text("http://localhost/x"), "")

    def test_research_notes_formatted(self):
        article = "word " * 100
        data = {"key_facts": ["Fact A", "Fact B"],
                "context": "Some context.", "caution": "Unconfirmed."}
        with mock.patch.object(main, "fetch_article_text",
                               return_value=article), \
                mock.patch.object(main, "gemini_json", return_value=data):
            notes = main.research_news("Title", "https://example.com/a")
        self.assertIn("RESEARCH NOTES", notes)
        self.assertIn("Fact A", notes)
        self.assertIn("Unconfirmed.", notes)

    def test_research_thin_article_skips_ai(self):
        with mock.patch.object(main, "fetch_article_text",
                               return_value="short"), \
                mock.patch.object(main, "gemini_json") as ai:
            self.assertEqual(
                main.research_news("T", "https://example.com/a"), "")
        ai.assert_not_called()

    def test_research_only_for_high_importance(self):
        low = {"market": False, "category": "other",
               "sentiment": "neutral", "importance": 1,
               "impact": "x", "burmese_title": "ခေါင်းစဉ်"}
        with mock.patch.object(main, "is_duplicate", return_value=False), \
                mock.patch.object(main, "analyze_and_translate",
                                  return_value=(low, "ခေါင်းစဉ်")), \
                mock.patch.object(main, "research_news") as research, \
                mock.patch.object(main, "send_telegram",
                                  return_value=True), \
                mock.patch.object(main, "record_news", return_value=True):
            main.process_news(entry("https://e/1"), "SRC", "")
        research.assert_not_called()


class DigestTests(unittest.TestCase):
    def rows(self):
        return [
            {"importance": 3, "burmese_title": "အရေးကြီးသတင်း",
             "title": "Big", "impact": "Oil may rise."},
            {"importance": 2, "burmese_title": "", "title": "Medium one"},
            {"importance": 1, "title": "Small"},
        ]

    def test_format_digest(self):
        text = main.format_digest(self.rows(), "2026-12-21")
        self.assertIn("DAILY DIGEST", text)
        self.assertIn("အရေးကြီးသတင်း", text)
        self.assertIn("Medium one", text)
        self.assertNotIn("Small", text)

    def test_digest_sends_once_and_marks(self):
        from datetime import datetime
        now = datetime(2026, 12, 21, 21, 0, tzinfo=main.DIGEST_TZ)
        with mock.patch.object(main, "supabase_enabled", return_value=True), \
                mock.patch.object(main, "is_duplicate", return_value=False), \
                mock.patch.object(main, "fetch_recent_news",
                                  return_value=self.rows()), \
                mock.patch.object(main, "weather_digest_text",
                                  return_value=""), \
                mock.patch.object(main, "market_digest_text",
                                  return_value=""), \
                mock.patch.object(main, "send_telegram",
                                  return_value=True) as send, \
                mock.patch.object(main, "record_news",
                                  return_value=True) as record:
            self.assertTrue(main.maybe_send_daily_digest(now))
        send.assert_called_once()
        record.assert_called_once()

    def test_digest_skips_before_hour_and_when_sent(self):
        from datetime import datetime
        morning = datetime(2026, 12, 21, 9, 0, tzinfo=main.DIGEST_TZ)
        evening = datetime(2026, 12, 21, 21, 0, tzinfo=main.DIGEST_TZ)
        with mock.patch.object(main, "supabase_enabled", return_value=True), \
                mock.patch.object(main, "send_telegram") as send:
            self.assertFalse(main.maybe_send_daily_digest(morning))
            with mock.patch.object(main, "is_duplicate", return_value=True):
                self.assertFalse(main.maybe_send_daily_digest(evening))
        send.assert_not_called()


class SourcesTests(unittest.TestCase):
    def test_sources_unique_and_complete(self):
        names = [s[0] for s in main.SOURCES]
        urls = [s[1] for s in main.SOURCES]
        files = [s[2] for s in main.SOURCES]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(len(urls), len(set(urls)))
        self.assertEqual(len(files), len(set(files)))
        # 14 RSS sources; Watcher Guru is the 15th, via Bluesky.
        self.assertEqual(len(main.SOURCES), 14)
        self.assertIn("🇲🇲 MYANMAR NOW", names)


class SupabaseUrlTests(unittest.TestCase):
    def test_normalize(self):
        n = main._normalize_supabase_url
        self.assertEqual(n("https://x.supabase.co"),
                         "https://x.supabase.co")
        self.assertEqual(n("https://x.supabase.co/"),
                         "https://x.supabase.co")
        self.assertEqual(n("https://x.supabase.co/rest/v1"),
                         "https://x.supabase.co")
        self.assertEqual(n(" https://x.supabase.co/rest/v1/ "),
                         "https://x.supabase.co")


class EntertainmentWeatherTests(unittest.TestCase):
    def test_free_watch_links_legal(self):
        t = main.free_watch_links("🎬 K-DRAMA / K-POP", "BTS comeback")
        self.assertIn("viki.com", t)
        self.assertIn("BTS Official", t)
        self.assertEqual(main.free_watch_links("BBC WORLD", "x"), "")

    def test_weather_cities_major(self):
        names = " ".join(n for n, _, _ in main.WEATHER_CITIES)
        for city in ("Yangon", "Mandalay", "Naypyidaw"):
            self.assertIn(city, names)
        self.assertGreaterEqual(len(main.WEATHER_CITIES), 10)


class MessageFormatTests(unittest.TestCase):
    def test_clean_html_card_escapes(self):
        m = main.build_message("BBC WORLD", "A <b> & B", "မြန်မာ",
                               "Politics • ⚪ Neutral • 🟢 LOW",
                               "https://example.com/?a=1&b=2")
        self.assertIn("<b>A &lt;b&gt; &amp; B</b>", m)
        self.assertIn("<blockquote>", m)
        self.assertIn('href="https://example.com/?a=1&amp;b=2"', m)


class StabilityFixTests(unittest.TestCase):
    def test_caption_truncate_closes_tags_and_counts_visible(self):
        caption = ("<b>" + "A &amp; " * 400 + "</b>\n"
                   "<blockquote>research</blockquote>")
        out = main.truncate_telegram_html(caption, 1024)
        visible = main.html.unescape(
            main.re.sub(r"<[^>]+>", "", out))
        self.assertLessEqual(len(visible), 1024)
        self.assertTrue(out.endswith("</b>"))
        self.assertNotIn("&am…", out)
        short = "<b>short</b>"
        self.assertEqual(main.truncate_telegram_html(short), short)

    def test_weather_all_cities_one_request(self):
        daily = {"weather_code": [0], "temperature_2m_max": [32],
                 "temperature_2m_min": [22],
                 "precipitation_probability_max": [0],
                 "wind_speed_10m_max": [10], "time": ["2026-12-26"]}
        payload = [{"daily": daily} for _ in main.WEATHER_CITIES]
        response = mock.Mock(status_code=200)
        response.json.return_value = payload
        with mock.patch.object(main.requests, "get",
                               return_value=response) as get:
            data = main.fetch_weather_all(days=1)
        get.assert_called_once()
        params = get.call_args.kwargs["params"]
        self.assertEqual(len(params["latitude"].split(",")),
                         len(main.WEATHER_CITIES))
        self.assertIn("Yangon", data)
        self.assertEqual(len(data), len(main.WEATHER_CITIES))

    def test_weather_alert_check_is_hourly(self):
        from datetime import datetime, timedelta
        now = datetime(2026, 12, 26, 12, 0, tzinfo=main.DIGEST_TZ)
        daily = {"weather_code": [0], "wind_speed_10m_max": [10]}
        data = {name.split()[-1]: daily
                for name, _, _ in main.WEATHER_CITIES}
        with tempfile.TemporaryDirectory() as tmp:
            state = os.path.join(tmp, "last_weather_check.txt")
            with mock.patch.object(main, "WEATHER_CHECK_FILE", state), \
                    mock.patch.object(main, "supabase_enabled",
                                      return_value=True), \
                    mock.patch.object(main, "fetch_weather_all",
                                      return_value=data) as fetch:
                self.assertFalse(main.maybe_send_weather_alerts(now))
                fetch.assert_called_once()
                # 5 minutes later: no new API call.
                self.assertFalse(main.maybe_send_weather_alerts(
                    now + timedelta(minutes=5)))
                fetch.assert_called_once()
                # An hour later: checks again.
                self.assertFalse(main.maybe_send_weather_alerts(
                    now + timedelta(minutes=61)))
                self.assertEqual(fetch.call_count, 2)

    def test_redirect_to_private_url_blocked(self):
        redirect = mock.Mock(status_code=302, ok=False,
                             headers={"Location": "http://127.0.0.1/admin"})
        with mock.patch.object(
                main, "_is_public_url",
                side_effect=lambda u: "127.0.0.1" not in u), \
                mock.patch.object(main.requests, "get",
                                  return_value=redirect) as get:
            self.assertEqual(
                main.fetch_article_text("https://example.com/a"), "")
        get.assert_called_once()

    def test_redirect_to_public_url_followed(self):
        redirect = mock.Mock(
            status_code=301, ok=False,
            headers={"Location": "https://example.com/final"})
        page = mock.Mock(status_code=200, ok=True,
                         headers={"Content-Type": "text/html"},
                         encoding="utf-8")
        page.iter_content.return_value = [
            b"<html><body><p>Real article fact.</p></body></html>"]
        with mock.patch.object(main, "_is_public_url",
                               return_value=True), \
                mock.patch.object(main.requests, "get",
                                  side_effect=[redirect, page]):
            text = main.fetch_article_text("https://example.com/a")
        self.assertIn("Real article fact.", text)
