"""Unit tests for stats, RSS parsing, leak verification/deduplication, and site build."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from build_site import build  # noqa: E402
from check_leaks import (  # noqa: E402
    FeedItem,
    call_gemini,
    extract_article_text,
    extract_json_payload,
    filter_unseen_items,
    parse_feed_xml,
    prune_seen_hashes,
    url_hash,
    validate_and_merge,
)
from stats import TZ, compute_stats, normalize_entity, normalize_url, plural_days  # noqa: E402


class TestStats(unittest.TestCase):
    def test_empty_first_day(self) -> None:
        data = {"monitoringStarted": "2026-12-19", "leaks": []}
        s = compute_stats(data, today=date(2026, 12, 19))
        self.assertFalse(s["leaked_today"])
        self.assertFalse(s["has_any_leaks"])
        self.assertEqual(s["days_since"], 0)
        self.assertEqual(s["best_streak"], 0)

    def test_empty_after_three_days(self) -> None:
        data = {"monitoringStarted": "2026-12-19", "leaks": []}
        s = compute_stats(data, today=date(2026, 12, 22))
        self.assertEqual(s["days_since"], 3)
        self.assertEqual(s["best_streak"], 3)

    def test_streak_and_counts(self) -> None:
        data = {
            "monitoringStarted": "2026-12-01",
            "leaks": [
                {"id": "a", "date": "2026-12-02", "entity": "A"},
                {"id": "b", "date": "2026-12-10", "entity": "B"},  # gap: 3..9 -> 7 days
                {"id": "c", "date": "2026-12-10", "entity": "C"},  # same day
                {"id": "d", "date": "2026-12-14", "entity": "D"},  # gap: 11..13 -> 3 days
            ],
        }
        s = compute_stats(data, today=date(2026, 12, 19))
        self.assertFalse(s["leaked_today"])
        self.assertEqual(s["days_since"], 5)
        self.assertEqual(s["best_streak"], 7)

    def test_leaked_today(self) -> None:
        data = {
            "monitoringStarted": "2026-12-01",
            "leaks": [{"id": "x", "date": "2026-12-19", "entity": "X"}],
        }
        s = compute_stats(data, today=date(2026, 12, 19))
        self.assertTrue(s["leaked_today"])
        self.assertEqual(s["days_since"], 0)
        self.assertEqual(s["best_streak"], 18)

    def test_polish_scope_sorted_before_global_same_day(self) -> None:
        data = {
            "monitoringStarted": "2026-12-01",
            "leaks": [
                {"id": "g", "date": "2026-12-18", "scope": "global", "discoveredAt": "2026-12-19T01:05:00+01:00", "entity": "Global"},
                {"id": "p", "date": "2026-12-18", "scope": "pl", "discoveredAt": "2026-12-19T01:00:00+01:00", "entity": "Polski"},
            ],
        }
        s = compute_stats(data, today=date(2026, 12, 19))
        self.assertEqual(s["latest_leak"]["entity"], "Polski")

    def test_helpers(self) -> None:
        self.assertEqual(plural_days(0), "dni")
        self.assertEqual(plural_days(1), "dzień")
        self.assertEqual(plural_days(2), "dni")
        self.assertEqual(normalize_entity("Firma Łódź Sp. z o.o."), "firma-lodz")
        self.assertEqual(
            normalize_url("http://www.Example.pl/post/1/?utm_source=x&a=2#top"),
            "https://example.pl/post/1?a=2",
        )


class TestCheckLeaks(unittest.TestCase):
    def test_parse_rss_and_atom(self) -> None:
        now = datetime(2026, 12, 19, 10, 0, tzinfo=TZ)
        cutoff = datetime(2026, 12, 17, 10, 0, tzinfo=TZ)
        rss = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Wyciek w SklepX</title>
            <link>https://niebezpiecznik.pl/post/sklepx/</link>
            <pubDate>Sat, 19 Dec 2026 08:00:00 +0100</pubDate>
          </item>
          <item>
            <title>Stary wpis</title>
            <link>https://niebezpiecznik.pl/post/old/</link>
            <pubDate>Mon, 01 Dec 2025 08:00:00 +0100</pubDate>
          </item>
        </channel></rss>"""
        items = parse_feed_xml(rss, {"name": "Niebezpiecznik"}, cutoff)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source_name, "Niebezpiecznik")
        self.assertEqual(items[0].title, "Wyciek w SklepX")

        atom = b"""<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>Alert &amp; info</title>
            <link rel="alternate" href="https://example.pl/a1"/>
            <published>2026-12-19T07:30:00Z</published>
            <summary>&lt;p&gt;Opis&lt;/p&gt;</summary>
          </entry>
        </feed>"""
        aitems = parse_feed_xml(atom, {"name": "AtomFeed"}, cutoff)
        self.assertEqual(len(aitems), 1)
        self.assertEqual(aitems[0].title, "Alert & info")
        self.assertEqual(aitems[0].summary, "Opis")
        self.assertLessEqual(aitems[0].published_at, now)

    def test_keyword_prefilter_for_general_feeds(self) -> None:
        cutoff = datetime(2026, 12, 17, 10, 0, tzinfo=TZ)
        rss = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Prognoza pogody na weekend</title>
            <link>https://news.example.pl/pogoda</link>
            <pubDate>Sat, 19 Dec 2026 08:00:00 +0100</pubDate>
          </item>
          <item>
            <title>Atak na portal, zagrozone numery PESEL</title>
            <link>https://news.example.pl/pesel</link>
            <pubDate>Sat, 19 Dec 2026 07:00:00 +0100</pubDate>
          </item>
        </channel></rss>"""
        items = parse_feed_xml(rss, {"name": "News", "filter_keywords": True}, cutoff)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://news.example.pl/pesel")

    def test_extract_json_payload(self) -> None:
        raw = 'Wynik:\n```json\n{"leaks": [{"entity": "Test"}]}\n```\n'
        self.assertEqual(extract_json_payload(raw)["leaks"][0]["entity"], "Test")
        self.assertEqual(extract_json_payload("not json"), {"leaks": []})

    def test_validate_and_merge_guardrails(self) -> None:
        now = datetime(2026, 12, 19, 12, 0, tzinfo=TZ)
        data = {"monitoringStarted": "2026-12-19", "leaks": [], "ignored": ["2026-12-19-ignorowana"]}
        feed_items = [
            FeedItem(
                index=1,
                title="Wyciek danych Alfa",
                url="https://niebezpiecznik.pl/post/alfa/?utm_source=rss",
                summary="Potwierdzono wyciek",
                published_at=datetime(2026, 12, 19, 9, 0, tzinfo=TZ),
                source_name="Niebezpiecznik",
                scope="pl",
            ),
            FeedItem(
                index=2,
                title="Drugi artykuł o Alfa",
                url="https://sekurak.pl/alfa-wyciek/",
                summary="Ten sam wyciek",
                published_at=datetime(2026, 12, 19, 10, 0, tzinfo=TZ),
                source_name="Sekurak",
                scope="pl",
            ),
            FeedItem(
                index=3,
                title="Ignorowana firma",
                url="https://sekurak.pl/ign/",
                summary="Opis",
                published_at=datetime(2026, 12, 19, 10, 0, tzinfo=TZ),
                source_name="Sekurak",
                scope="pl",
            ),
        ]
        grounding = [("https://zaufanatrzeciastrona.pl/post/beta/", "zaufanatrzeciastrona.pl")]
        candidates = [
            # Valid via rss_id
            {
                "entity": "Alfa Sp. z o.o.",
                "date": "2026-12-19",
                "summary": "Według doniesień mediów potwierdzono wyciek bazy klientów.",
                "scope": "pl",
                "confirmed": True,
                "confidence": 0.92,
                "rss_id": 1,
            },
            # Duplicate entity from another feed
            {
                "entity": "Alfa",
                "date": "2026-12-19",
                "summary": "Ten sam incydent.",
                "scope": "pl",
                "confirmed": True,
                "confidence": 0.9,
                "rss_id": 2,
            },
            # Ignored entity
            {
                "entity": "Ignorowana",
                "date": "2026-12-19",
                "summary": "Powinno zostać pominięte.",
                "scope": "pl",
                "confirmed": True,
                "confidence": 0.95,
                "rss_id": 3,
            },
            # Hallucinated URL not in RSS or grounding
            {
                "entity": "Halucynacja",
                "date": "2026-12-19",
                "summary": "Zmyślony link.",
                "scope": "pl",
                "confirmed": True,
                "confidence": 0.99,
                "rss_id": None,
                "source_url": "https://niebezpiecznik.pl/zmyslony/",
            },
            # Unconfirmed
            {
                "entity": "Plotka",
                "date": "2026-12-19",
                "summary": "Niepotwierdzone.",
                "scope": "pl",
                "confirmed": False,
                "confidence": 0.9,
                "rss_id": 2,
            },
            # Too old
            {
                "entity": "Stary",
                "date": "2026-12-10",
                "summary": "Za stare.",
                "scope": "pl",
                "confirmed": True,
                "confidence": 0.95,
                "rss_id": 2,
            },
            # Not relevant to Poland
            {
                "entity": "ZagranicznyUrząd",
                "date": "2026-12-19",
                "pl_relevance": "Zagraniczny urząd podatkowy, nie dotyczy Polski.",
                "affects_poland": False,
                "summary": "Wyciek w urzędzie za granicą.",
                "scope": "global",
                "confirmed": True,
                "confidence": 0.99,
                "rss_id": 2,
            },
            # Old incident / retrospective summary rejected via is_new_incident
            {
                "entity": "StaraBaza",
                "date": "2026-12-19",
                "freshness_check": "Stary wyciek dodany z opóźnieniem do agregatora.",
                "is_new_incident": False,
                "pl_relevance": "Globalna korporacja.",
                "affects_poland": True,
                "summary": "Stary wyciek.",
                "scope": "global",
                "confirmed": True,
                "confidence": 0.95,
                "rss_id": 2,
            },
            # Multi-entity roundup article rejected deterministically
            {
                "entity": "SklepA, SklepB, SklepC",
                "date": "2026-12-19",
                "is_new_incident": True,
                "affects_poland": True,
                "summary": "Trzy sieci handlowe poinformowały wcześniej o naruszeniach.",
                "scope": "pl",
                "confirmed": True,
                "confidence": 0.95,
                "rss_id": 2,
            },
            # Valid via grounding URL
            {
                "entity": "Beta",
                "date": "2026-12-18",
                "summary": "Według doniesień mediów ujawniono dane logowania.",
                "scope": "pl",
                "confirmed": True,
                "confidence": 0.85,
                "rss_id": None,
                "source_name": "Zaufana Trzecia Strona",
                "source_url": "https://www.zaufanatrzeciastrona.pl/post/beta",
            },
        ]

        added = validate_and_merge(data, candidates, feed_items, grounding, now, resolve_redirects=False)
        self.assertEqual([x["entity"] for x in added], ["Alfa Sp. z o.o.", "Beta"])
        self.assertEqual(added[0]["sourceUrl"], "https://niebezpiecznik.pl/post/alfa/?utm_source=rss")
        self.assertEqual(len(data["leaks"]), 2)

    def test_call_gemini_retries_and_model_fallback_on_503(self) -> None:
        calls: list[str] = []

        class FakeResp:
            text = '{"leaks": []}'

        class FakeModels:
            def generate_content(self, model: str, contents: str, config: object) -> FakeResp:
                calls.append(model)
                if model == "gemini-3.5-flash-lite":
                    raise RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand.")
                if len(calls) == 4:
                    raise RuntimeError("503 UNAVAILABLE. Temporary overload.")
                return FakeResp()

        class FakeClient:
            models = FakeModels()

        item = FeedItem(
            index=1,
            title="Test",
            url="https://sekurak.pl/test/",
            summary="Test",
            published_at=datetime(2026, 12, 20, 12, 0, tzinfo=TZ),
            source_name="Sekurak",
            scope="pl",
        )
        sleeps: list[int] = []
        payload, chunks, model_used, mode = call_gemini(
            api_key="dummy",
            models=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
            today=date(2026, 12, 20),
            feed_items=[item],
            recent_leaks=[],
            grounding_mode="off",
            client=FakeClient(),
            retry_delays=(1, 2),
            sleep_fn=sleeps.append,
        )
        self.assertEqual(payload, {"leaks": []})
        self.assertEqual(chunks, [])
        self.assertEqual(model_used, "gemini-3.1-flash-lite")
        self.assertEqual(mode, "rss-only")
        self.assertEqual(
            calls,
            [
                "gemini-3.5-flash-lite",
                "gemini-3.5-flash-lite",
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemini-3.1-flash-lite",
            ],
        )
        self.assertEqual(sleeps, [1, 2, 1])

    def test_extract_article_text_strips_chrome(self) -> None:
        sample_html = """
        <html><body>
          <nav><p>Menu główne i promocje sklepowe dla wszystkich czytelników.</p></nav>
          <article>
            <h1>Incydent w PrzykładowaFirma</h1>
            <p>PrzykładowaFirma potwierdziła incydent bezpieczeństwa danych klientów.</p>
            <p>Rzecznik przekazał, że incydent miał miejsce na początku grudnia 2026 roku.</p>
            <script>console.log("ignore me");</script>
          </article>
          <footer><p>Polityka prywatności i cookies dla całego portalu informacyjnego.</p></footer>
        </body></html>
        """
        text = extract_article_text(sample_html)
        self.assertIn("PrzykładowaFirma potwierdziła", text)
        self.assertIn("na początku grudnia 2026", text)
        self.assertNotIn("Menu główne", text)
        self.assertNotIn("console.log", text)
        self.assertNotIn("Polityka prywatności", text)

    def test_stage2_article_verifier_rejects_old_and_refines_valid(self) -> None:
        now = datetime(2026, 12, 21, 10, 0, tzinfo=TZ)
        data = {"monitoringStarted": "2026-12-17", "leaks": [], "ignored": []}
        feed_items = [
            FeedItem(
                index=1,
                title="MarkaZagraniczna zhakowana",
                url="https://example.pl/artykul-1",
                summary="Zajawka z RSS.",
                published_at=datetime(2026, 12, 21, 6, 49, tzinfo=TZ),
                source_name="PortalA",
                scope="pl",
            ),
            FeedItem(
                index=2,
                title="Wyciek w DużySklep",
                url="https://example.pl/artykul-2",
                summary="Potwierdzono wyciek danych.",
                published_at=datetime(2026, 12, 21, 8, 0, tzinfo=TZ),
                source_name="PortalB",
                scope="pl",
            ),
        ]
        candidates = [
            {
                "entity": "MarkaZagraniczna",
                "date": "2026-12-21",
                "is_new_incident": True,
                "affects_poland": True,
                "summary": "Zajawka z RSS.",
                "scope": "global",
                "confirmed": True,
                "confidence": 0.9,
                "rss_id": 1,
            },
            {
                "entity": "DużySklep",
                "date": "2026-12-21",
                "is_new_incident": True,
                "affects_poland": True,
                "summary": "Zajawka z RSS.",
                "scope": "pl",
                "confirmed": True,
                "confidence": 0.95,
                "rss_id": 2,
            },
        ]

        def fake_verifier(**kwargs: str) -> dict[str, object]:
            if kwargs["entity"] == "MarkaZagraniczna":
                return {
                    "freshness_reason": "Ujawniono 18 grudnia, ponad 2 dni temu.",
                    "is_fresh_disclosure": False,
                    "victim_or_authority_confirmed": True,
                    "is_private_nonpublic_data": True,
                    "affects_poland": False,
                    "approve": False,
                    "disclosure_date": "2026-12-18",
                }
            return {
                "freshness_reason": "Ujawniono wczoraj wieczorem.",
                "is_fresh_disclosure": True,
                "victim_or_authority_confirmed": True,
                "is_private_nonpublic_data": True,
                "affects_poland": True,
                "approve": True,
                "scope": "pl",
                "disclosure_date": "2026-12-20",
                "summary": "Według doniesień mediów DużySklep potwierdził wyciek 50 tys. adresów e-mail.",
            }

        added = validate_and_merge(
            data,
            candidates,
            feed_items,
            [],
            now,
            resolve_redirects=False,
            article_verifier=fake_verifier,
        )
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["entity"], "DużySklep")
        self.assertEqual(added[0]["date"], "2026-12-20")
        self.assertEqual(added[0]["id"], "2026-12-20-duzysklep")
        self.assertIn("50 tys. adresów e-mail", added[0]["summary"])

    def test_unconfirmed_summary_and_seen_url_cache(self) -> None:
        now = datetime(2026, 12, 21, 14, 0, tzinfo=TZ)
        data = {"monitoringStarted": "2026-12-17", "leaks": [], "ignored": []}
        item = FeedItem(
            index=1,
            title="Okup za dane kont SerwisX",
            url="https://example.pl/serwisx?utm_source=rss",
            summary="Grupa twierdzi, że ma dane.",
            published_at=datetime(2026, 12, 21, 10, 19, tzinfo=TZ),
            source_name="PortalA",
            scope="pl",
        )
        # Even if LLM approves, deterministic unconfirmed-phrase guardrail rejects it.
        added = validate_and_merge(
            data,
            [
                {
                    "entity": "SerwisX",
                    "date": "2026-12-21",
                    "is_new_incident": True,
                    "affects_poland": True,
                    "summary": "Grupa ransomware twierdzi, że zdobyła dane SerwisX, a platforma bada sprawę.",
                    "scope": "global",
                    "confirmed": True,
                    "confidence": 0.9,
                    "rss_id": 1,
                }
            ],
            [item],
            [],
            now,
            resolve_redirects=False,
        )
        self.assertEqual(added, [])

        # Pure IT outage summary that mentions no data/leak is also rejected deterministically.
        outage_added = validate_and_merge(
            data,
            [
                {
                    "entity": "Urząd Miasta",
                    "date": "2026-12-21",
                    "is_new_incident": True,
                    "affects_poland": True,
                    "summary": "Urząd poinformował o incydencie cyberbezpieczeństwa, który wpłynął na działanie części systemów i aplikacji.",
                    "scope": "pl",
                    "confirmed": True,
                    "confidence": 0.95,
                    "rss_id": 1,
                }
            ],
            [item],
            [],
            now,
            resolve_redirects=False,
        )
        self.assertEqual(outage_added, [])

        # Seen URL hash cache skips already-evaluated articles and prunes old entries.
        seen = prune_seen_hashes(
            {
                url_hash("https://example.pl/serwisx"): "2026-12-21",
                "000000000000": "2026-12-10",
            },
            today=date(2026, 12, 21),
        )
        self.assertEqual(len(seen), 1)
        self.assertEqual(filter_unseen_items([item], seen), [])

    def test_dated_ignored_id_blocks_same_entity_next_day(self) -> None:
        now = datetime(2026, 12, 21, 18, 0, tzinfo=TZ)
        data = {
            "monitoringStarted": "2026-12-17",
            "leaks": [],
            "ignored": ["2026-12-20-firmazignorowana"],
        }
        item = FeedItem(
            index=1,
            title="Wyciek w FirmaZignorowana",
            url="https://example.pl/firmazignorowana-reprint/",
            summary="Kolejny portal pisze o tym samym.",
            published_at=datetime(2026, 12, 21, 13, 56, tzinfo=TZ),
            source_name="PortalB",
            scope="global",
        )
        added = validate_and_merge(
            data,
            [
                {
                    "entity": "FirmaZignorowana",
                    "date": "2026-12-21",
                    "is_new_incident": True,
                    "affects_poland": True,
                    "summary": "Według mediów naruszenie w FirmaZignorowana objęło dane kont.",
                    "scope": "global",
                    "confirmed": True,
                    "confidence": 0.95,
                    "rss_id": 1,
                }
            ],
            [item],
            [],
            now,
            resolve_redirects=False,
        )
        self.assertEqual(added, [])


class TestBuildSite(unittest.TestCase):
    def test_build_site_and_preserve_status_inside_out_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_path = tmp_path / "leaks.json"
            data_path.write_text(
                json.dumps(
                    {
                        "monitoringStarted": "2026-12-01",
                        "leaks": [
                            {
                                "id": "2026-12-19-test",
                                "date": "2026-12-19",
                                "entity": "Sklep Łódź",
                                "summary": "Według mediów wyciekły dane.",
                                "sourceName": "Niebezpiecznik",
                                "sourceUrl": "https://niebezpiecznik.pl/",
                            }
                        ],
                        "ignored": [],
                    }
                ),
                encoding="utf-8",
            )
            out_dir = tmp_path / "dist"
            in_place_status = out_dir / "data" / "status.json"
            in_place_status.parent.mkdir(parents=True, exist_ok=True)
            in_place_status.write_text(
                json.dumps({"lastChecked": "2026-12-19T00:24:32+01:00"}),
                encoding="utf-8",
            )

            res = build(
                site_dir=ROOT_DIR / "site",
                data_path=data_path,
                out_dir=out_dir,
                site_url="https://user.github.io/CzyDzisJuzWycieklo/",
                status_in=in_place_status,
                today=date(2026, 12, 19),
            )
            self.assertTrue((out_dir / "og.png").exists())
            self.assertGreater((out_dir / "og.png").stat().st_size, 1000)
            self.assertTrue((out_dir / "favicon-48.png").exists())
            self.assertTrue((out_dir / "apple-touch-icon.png").exists())
            self.assertTrue((out_dir / "robots.txt").exists())
            self.assertTrue((out_dir / "sitemap.xml").exists())
            self.assertIn("Sitemap: https://user.github.io/CzyDzisJuzWycieklo/sitemap.xml", (out_dir / "robots.txt").read_text(encoding="utf-8"))
            self.assertIn("<loc>https://user.github.io/CzyDzisJuzWycieklo/</loc>", (out_dir / "sitemap.xml").read_text(encoding="utf-8"))
            self.assertTrue((out_dir / "data" / "leaks.json").exists())
            saved_status = json.loads((out_dir / "data" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_status["lastChecked"], "2026-12-19T00:24:32+01:00")
            index_html = (out_dir / "index.html").read_text(encoding="utf-8")
            self.assertNotRegex(index_html, r"__[A-Z0-9_]+__")
            self.assertNotIn("Ładowanie danych", index_html)
            self.assertRegex(index_html, r'styles\.css\?v=[0-9a-f]{8}')
            self.assertRegex(index_html, r'app\.js\?v=[0-9a-f]{8}')
            self.assertNotIn("preview-dock", index_html)
            self.assertNotIn("fonts.googleapis.com", index_html)
            self.assertIn('data-state="yes"', index_html)
            self.assertIn('<link rel="canonical" href="https://user.github.io/CzyDzisJuzWycieklo/">', index_html)
            self.assertIn("application/ld+json", index_html)
            self.assertIn("Sklep Łódź", index_html)
            self.assertIn("Ostatnie wycieki (1)", index_html)
            self.assertIn("sources-details", index_html)
            self.assertIn("Monitorowane źródła RSS (15)", index_html)
            self.assertIn("Niebezpiecznik", index_html)
            self.assertIn("https://user.github.io/CzyDzisJuzWycieklo/og.png?v=", index_html)
            self.assertIn("TAK", res["og_title"])

    def test_history_capped_at_ten_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            leaks = [
                {
                    "id": f"2026-12-{day:02d}-firma-{day}",
                    "date": f"2026-12-{day:02d}",
                    "entity": f"Firma {day}",
                    "summary": f"Wyciek numer {day}.",
                    "sourceName": "Sekurak",
                    "sourceUrl": f"https://sekurak.pl/p/{day}/",
                }
                for day in range(1, 16)
            ]
            data_path = tmp_path / "leaks.json"
            data_path.write_text(
                json.dumps({"monitoringStarted": "2026-12-01", "leaks": leaks, "ignored": []}),
                encoding="utf-8",
            )
            out_dir = tmp_path / "dist"
            build(
                site_dir=ROOT_DIR / "site",
                data_path=data_path,
                out_dir=out_dir,
                site_url="https://czydzisjuzwycieklo.pl/",
                today=date(2026, 12, 20),
            )
            index_html = (out_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("Ostatnie wycieki (10 z 15)", index_html)
            self.assertEqual(index_html.count("<li>"), 10)
            self.assertIn("Firma 15", index_html)
            self.assertNotIn("Firma 5:", index_html)


if __name__ == "__main__":
    unittest.main()
