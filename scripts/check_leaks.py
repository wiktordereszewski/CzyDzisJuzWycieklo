"""Fetch recent security RSS feeds and ask Gemini to detect confirmed data leaks."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from stats import (
    TZ,
    normalize_entity,
    normalize_url,
    now_warsaw,
    slugify,
    today_warsaw,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FEEDS_PATH = Path(__file__).resolve().parent / "feeds.json"
DEFAULT_DATA_PATH = ROOT / "data" / "leaks.json"
USER_AGENT = "CzyDzisJuzWyciekloBot/1.0 (+https://github.com/)"

DEFAULT_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

TRANSIENT_RETRY_DELAYS = (5, 15)

MIN_CONFIDENCE = 0.75
ENTITY_DEDUP_DAYS = 7
IGNORED_ENTITY_DAYS = 14
MAX_ITEM_SUMMARY_CHARS = 360
MAX_PROMPT_ITEMS = 100
MAX_ARTICLE_CHARS = 4000
MIN_ARTICLE_CHARS = 180
SEEN_URL_TTL_DAYS = 5

_WEEKDAYS_PL_EN = (
    "poniedziałek / Monday",
    "wtorek / Tuesday",
    "środa / Wednesday",
    "czwartek / Thursday",
    "piątek / Friday",
    "sobota / Saturday",
    "niedziela / Sunday",
)


def format_recent_calendar(today: date) -> str:
    """Give the LLM an explicit weekday map so 'on Friday' / 'w piątek' is never misdated."""
    lines = []
    labels = (
        (0, "DZIŚ (DOZWOLONE)"),
        (1, "WCZORAJ (DOZWOLONE)"),
        (2, "PRZEDWCZORAJ (DOZWOLONE)"),
        (3, "3 DNI TEMU — ZA STARE, ODRZUĆ!"),
        (4, "4 DNI TEMU — ZA STARE, ODRZUĆ!"),
    )
    for offset, tag in labels:
        dt = today - timedelta(days=offset)
        lines.append(f"- {dt.isoformat()} ({_WEEKDAYS_PL_EN[dt.weekday()]}) -> {tag}")
    return "\n".join(lines)

UNCONFIRMED_SUMMARY_MARKERS = (
    "twierdzi, że",
    "twierdzą, że",
    "deklaruje, że",
    "deklarują, że",
    "bada sprawę",
    "postępowanie wyjaśniające",
    "weryfikuje doniesienia",
    "trwa weryfikacja",
    "sprawdza, czy",
    "rzekom",
    "domnieman",
    "niepotwierdzony wyciek",
    "niepotwierdzonego wycieku",
    "publicznie dostępn",
    "możliwy wyciek",
    "możliwego wycieku",
    "ryzyko wycieku",
    "ryzyku wycieku",
    "potencjalny wyciek",
    "potencjalnego wycieku",
)

_DATA_LEAK_SUMMARY_RE = re.compile(
    r"\b("
    r"dan(?:e|ych|ymi|ym)|"
    r"wyciek\w*|"
    r"wykrad\w*|"
    r"kradzie[żz]\w*|"
    r"skradzion\w*|"
    r"has[łl]\w*|"
    r"hase[łl]|"
    r"dokument\w*|"
    r"pesel\w*|"
    r"nip\w*|"
    r"kart(?:y|ę|ą|ach|ami|owe|owych)?|"
    r"baz(?:a|y|ę|ą|ie|ach|ami)?|"
    r"poufno[śs]\w*|"
    r"crm|"
    r"e-?mail\w*|"
    r"telefon\w*|"
    r"informacj\w*|"
    r"plik(?:i|ów|ach|ami|u|iem)?|"
    r"kont(?:a|o|ach|ami|em)?|"
    r"rekord\w*|"
    r"skopiow\w*|"
    r"ujawn\w*|"
    r"kod(?:u|em)?\s+źródłow\w*"
    r")\b",
    re.IGNORECASE,
)

# Substrings (lowercase) used only for general tech/business/news feeds with filter_keywords=true.
PREFILTER_KEYWORDS = (
    "wyciek",
    "włamani",
    "cyberatak",
    "ransomware",
    "haker",
    "wykrad",
    "kradzież danych",
    "kradzieży danych",
    "pesel",
    "uodo",
    "hasł",
    "haseł",
    "baz danych",
    "baza danych",
    "bazę danych",
    "bazy danych",
    "dane osobowe",
    "danych osobowych",
    "dane klientów",
    "danych klientów",
    "dane pracowników",
    "danych pracowników",
    "incydent bezpieczeństwa",
    "incydencie bezpieczeństwa",
    "naruszenie ochrony",
    "naruszeniu ochrony",
    "eksfiltracj",
    "okup",
    "breach",
    "data leak",
    "leaked",
)


def matches_leak_keywords(title: str, summary: str) -> bool:
    haystack = f"{title} {summary}".lower()
    return any(kw in haystack for kw in PREFILTER_KEYWORDS)


def url_hash(url: str) -> str:
    norm = normalize_url(url) or (url or "").strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def prune_seen_hashes(raw_seen: Any, today: date) -> dict[str, str]:
    if not isinstance(raw_seen, dict):
        return {}
    cutoff = (today - timedelta(days=SEEN_URL_TTL_DAYS)).isoformat()
    cleaned: dict[str, str] = {}
    for key, day in raw_seen.items():
        k = str(key).strip().lower()
        d = str(day).strip()
        if len(k) == 12 and d >= cutoff:
            cleaned[k] = d
    return cleaned


def filter_unseen_items(feed_items: list[FeedItem], seen_hashes: dict[str, str]) -> list[FeedItem]:
    """Keep only RSS items whose normalized URL has not been evaluated in a previous scan."""
    unseen = [item for item in feed_items if url_hash(item.url) not in seen_hashes]
    for idx, item in enumerate(unseen, start=1):
        item.index = idx
    return unseen


def fetch_prev_seen_hashes(status_url: str, today: date, timeout: int = 8) -> dict[str, str]:
    if not status_url.strip():
        return {}
    try:
        req = urllib.request.Request(status_url.strip(), headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read(200_000).decode("utf-8"))
        if isinstance(parsed, dict):
            return prune_seen_hashes(parsed.get("seenUrlHashes"), today)
    except Exception as exc:
        print(f"[warn] Could not load previous status ({status_url}): {exc}", file=sys.stderr)
    return {}


def _summary_sounds_unconfirmed(summary: str) -> bool:
    low = (summary or "").lower()
    return any(marker in low for marker in UNCONFIRMED_SUMMARY_MARKERS)


def _summary_mentions_data_leak(summary: str) -> bool:
    """Ensure the approved summary actually describes a data leak/breach, not a pure IT outage."""
    return bool(_DATA_LEAK_SUMMARY_RE.search(summary or ""))


@dataclass
class FeedItem:
    index: int
    title: str
    url: str
    summary: str
    published_at: datetime | None
    source_name: str
    scope: str


def strip_html(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", text)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def parse_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    val = raw.strip()
    if not val:
        return None
    try:
        dt = parsedate_to_datetime(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(TZ)
    except (TypeError, ValueError):
        pass

    try:
        iso = val[:-1] + "+00:00" if val.endswith("Z") else val
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(TZ)
    except ValueError:
        return None


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _child_text(elem: ET.Element, *names: str) -> str:
    wanted = {n.lower() for n in names}
    for child in elem:
        if _local_tag(child.tag) in wanted and child.text:
            return child.text.strip()
    return ""


def parse_feed_xml(
    xml_bytes: bytes,
    feed_cfg: dict[str, Any],
    cutoff: datetime,
    start_index: int = 1,
) -> list[FeedItem]:
    """Parse an RSS 2.0 or Atom feed into normalized FeedItem objects."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []

    feed_name = str(feed_cfg.get("name") or "Nieznane źródło")
    scope = str(feed_cfg.get("scope") or "pl")
    filter_kw = bool(feed_cfg.get("filter_keywords", False))
    max_items = int(feed_cfg.get("max_items", 25 if filter_kw else 18))

    root_name = _local_tag(root.tag)
    raw_entries: list[tuple[str, str, str, datetime | None, str]] = []

    if root_name == "rss" or any(_local_tag(c.tag) == "channel" for c in root):
        for item in root.iter():
            if _local_tag(item.tag) != "item":
                continue
            title = strip_html(_child_text(item, "title"))
            link = _child_text(item, "link")
            desc = strip_html(_child_text(item, "description", "encoded", "summary"))
            pub = parse_datetime(_child_text(item, "pubdate", "date", "updated"))
            raw_entries.append((title, link, desc, pub, feed_name))
    elif root_name == "feed":
        for entry in root.iter():
            if _local_tag(entry.tag) != "entry":
                continue
            title = strip_html(_child_text(entry, "title"))
            link = ""
            for child in entry:
                if _local_tag(child.tag) != "link":
                    continue
                href = (child.attrib.get("href") or "").strip()
                rel = (child.attrib.get("rel") or "alternate").lower()
                if href and (rel == "alternate" or not link):
                    link = href
                    if rel == "alternate":
                        break
            desc = strip_html(_child_text(entry, "summary", "content"))
            pub = parse_datetime(_child_text(entry, "published", "updated"))
            raw_entries.append((title, link, desc, pub, feed_name))

    results: list[FeedItem] = []
    idx = start_index
    for pos, (title, link, desc, pub, source_name) in enumerate(raw_entries):
        if not title or not link:
            continue
        if urlparse(link).scheme not in ("http", "https"):
            continue
        if pub is not None and pub < cutoff:
            continue
        if pub is None and pos >= 5:
            continue
        if filter_kw and not matches_leak_keywords(title, desc):
            continue
        results.append(
            FeedItem(
                index=idx,
                title=title,
                url=link,
                summary=desc[:MAX_ITEM_SUMMARY_CHARS],
                published_at=pub,
                source_name=source_name,
                scope=scope,
            )
        )
        idx += 1
        if len(results) >= max_items:
            break
    return results


def fetch_all_feeds(
    feeds_cfg: list[dict[str, Any]],
    lookback_hours: int,
    timeout: int = 12,
) -> tuple[list[FeedItem], int]:
    cutoff = now_warsaw() - timedelta(hours=lookback_hours)
    items: list[FeedItem] = []
    seen_urls: set[str] = set()
    feeds_ok = 0

    for cfg in feeds_cfg:
        url = str(cfg.get("url") or "").strip()
        if not url:
            continue
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                xml_bytes = resp.read(2_000_000)
            parsed = parse_feed_xml(xml_bytes, cfg, cutoff, start_index=len(items) + 1)
            feeds_ok += 1
            for entry in parsed:
                norm = normalize_url(entry.url)
                if norm and norm in seen_urls:
                    continue
                if norm:
                    seen_urls.add(norm)
                entry.index = len(items) + 1
                items.append(entry)
        except Exception as exc:
            print(f"[warn] Feed failed ({cfg.get('name', url)}): {exc}", file=sys.stderr)

    # Sort newest first while keeping undated entries at the end, then re-index.
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    items.sort(key=lambda x: x.published_at or epoch, reverse=True)
    for i, entry in enumerate(items, start=1):
        entry.index = i
    return items, feeds_ok


def resolve_redirect(url: str, timeout: int = 6) -> str:
    """Resolve vertexaisearch or shortener redirects to a direct HTTP(S) URL."""
    if not url or urlparse(url).scheme not in ("http", "https"):
        return ""
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(
                url,
                method=method,
                headers={"User-Agent": USER_AGENT},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                final_url = resp.geturl()
                if urlparse(final_url).scheme in ("http", "https"):
                    return final_url
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                loc = exc.headers.get("Location", "")
                if urlparse(loc).scheme in ("http", "https"):
                    return loc
            if method == "HEAD" and exc.code in (403, 405):
                continue
            break
        except Exception:
            break
    return url


def extract_article_text(raw_html: str, max_chars: int = MAX_ARTICLE_CHARS) -> str:
    """Extract clean article paragraphs from raw HTML for Stage-2 fact-checking."""
    if not raw_html:
        return ""
    cleaned = re.sub(r"<!--.*?-->", " ", raw_html, flags=re.S)
    cleaned = re.sub(
        r"<(script|style|noscript|svg|form|nav|header|footer|aside|iframe)\b[^>]*>.*?</\1>",
        " ",
        cleaned,
        flags=re.S | re.I,
    )

    def _collect_blocks(fragment: str) -> list[str]:
        blocks: list[str] = []
        seen: set[str] = set()
        for match in re.findall(r"<(?:h[1-3]|p|li)\b[^>]*>(.*?)</(?:h[1-3]|p|li)>", fragment, flags=re.S | re.I):
            text = strip_html(match)
            if len(text) < 30:
                continue
            low = text.lower()
            if low in seen:
                continue
            seen.add(low)
            blocks.append(text)
        return blocks

    # Prefer <article>, then <main>, then full document body.
    chosen_blocks: list[str] = []
    for tag in ("article", "main"):
        m = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", cleaned, flags=re.S | re.I)
        if m:
            candidate_blocks = _collect_blocks(m.group(1))
            if sum(len(b) for b in candidate_blocks) >= MIN_ARTICLE_CHARS:
                chosen_blocks = candidate_blocks
                break
    if not chosen_blocks:
        chosen_blocks = _collect_blocks(cleaned)

    out_parts: list[str] = []
    total = 0
    for block in chosen_blocks:
        if total + len(block) + 1 > max_chars:
            remaining = max_chars - total
            if remaining > 80:
                out_parts.append(block[:remaining].rstrip())
            break
        out_parts.append(block)
        total += len(block) + 1
    return "\n".join(out_parts).strip()


def fetch_article_text(
    url: str,
    max_chars: int = MAX_ARTICLE_CHARS,
    timeout: int = 15,
    retries: int = 1,
    retry_delay: int = 3,
) -> str:
    """Download a candidate article URL (retrying once on timeout) and return plain text."""
    if not url or urlparse(url).scheme not in ("http", "https"):
        return ""
    for attempt in range(1 + retries):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": f"Mozilla/5.0 (compatible; {USER_AGENT})",
                    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read(500_000)
            raw_html = raw_bytes.decode("utf-8", errors="replace")
            return extract_article_text(raw_html, max_chars=max_chars)
        except urllib.error.HTTPError as exc:
            # Do not retry hard 403/404/451 blocks.
            print(f"[warn] Article fetch HTTP error ({url}): {exc}", file=sys.stderr)
            return ""
        except Exception as exc:
            if attempt < retries:
                print(
                    f"[warn] Article fetch attempt {attempt + 1} failed ({url}): {exc}; retrying in {retry_delay}s.",
                    file=sys.stderr,
                )
                time.sleep(retry_delay)
                continue
            print(f"[warn] Article fetch failed ({url}): {exc}", file=sys.stderr)
            return ""
    return ""


def build_prompt(
    today: date,
    feed_items: list[FeedItem],
    recent_leaks: list[dict[str, Any]],
    with_search: bool,
) -> str:
    yesterday = (today - timedelta(days=1)).isoformat()
    two_days_ago = (today - timedelta(days=2)).isoformat()

    # Keep all recent Polish items first if the combined list ever exceeds MAX_PROMPT_ITEMS.
    if len(feed_items) > MAX_PROMPT_ITEMS:
        pl_items = [it for it in feed_items if it.scope == "pl"]
        global_items = [it for it in feed_items if it.scope != "pl"]
        selected = (pl_items[:MAX_PROMPT_ITEMS] + global_items)[:MAX_PROMPT_ITEMS]
        selected.sort(key=lambda x: x.index)
    else:
        selected = feed_items

    rss_lines = []
    for item in selected:
        pub_str = item.published_at.strftime("%Y-%m-%d %H:%M") if item.published_at else "brak daty"
        snippet = f" | {item.summary}" if item.summary else ""
        rss_lines.append(
            f"[{item.index}] ({pub_str}, {item.source_name}, {item.scope}) {item.title}{snippet}"
        )
    rss_block = "\n".join(rss_lines) if rss_lines else "(brak artykułów z RSS)"

    existing_lines = [
        f"- {l.get('date')}: {l.get('entity')} ({l.get('sourceName', '')})"
        for l in recent_leaks[:15]
    ]
    existing_block = "\n".join(existing_lines) if existing_lines else "(brak)"

    search_instruction = (
        "Masz włączone Google Search. Oprócz poniższej listy RSS wyszukaj krótko w sieci, "
        f"czy w dniach {yesterday} lub {today.isoformat()} w polskich lub znanych mediach "
        "technologicznych/security pojawiły się potwierdzone doniesienia o nowym wycieku danych "
        "w Polsce lub w bardzo dużym globalnym serwisie używanym przez Polaków."
        if with_search
        else "Analizuj wyłącznie poniższą listę artykułów z RSS. Nie wymyślaj żadnych źródeł ani linków spoza listy."
    )

    return f"""Jesteś bardzo ostrożnym, neutralnym redaktorem monitoringu wycieków danych w Polsce.
Kalendarz ostatnich dni (strefa Europe/Warsaw):
{format_recent_calendar(today)}

{search_instruction}

ZASADY KWALIFIKACJI (OGÓLNE I BEZWZGLĘDNE):
1. POTWIERDZONE NARUSZENIE DANYCH:
   - Zwracaj WYŁĄCZNIE potwierdzone wycieki prywatnych danych (bazy, hasła, PESEL, NIP, e-maile, telefony, dokumenty, rezerwacje, kod źródłowy, ransomware z potwierdzoną eksfiltracją),
   - ORAZ sytuacje, w których sama poszkodowana firma/instytucja oficjalnie potwierdziła nieuprawniony dostęp do systemu CRM / bazy z danymi osobowymi klientów i powiadomiła klientów lub UODO / CSIRT NASK.
   - ODRZUCAJ: DDoS, awarie techniczne i samo ograniczenie dostępności systemów/aplikacji gdy instytucja dopiero weryfikuje czy doszło do wycieku danych („trwa weryfikacja, czy doszło do wycieku”), phishing/scam, same podatności CVE, artykuły oparte wyłącznie na niepotwierdzonym twierdzeniu/groźbie grupy ransomware (gdy firma zaprzecza lub dopiero bada sprawę), oraz scraping danych publicznie widocznych w profilach.
2. ŚWIEŻOŚĆ (PIERWSZE UJAWNIENIE):
   - Liczy się data PIERWSZEGO publicznego ujawnienia lub rozesłania komunikatów do klientów przez tę konkretną poszkodowaną markę (musi mieścić się w ostatnich 2 dniach: {two_days_ago}, {yesterday} lub {today.isoformat()}).
   - UWAGA: NIE myl daty technicznego włamania/zdarzenia (często sprzed 1–4 tygodni lub miesięcy — to normalne!) z datą ujawnienia. Jeśli atak nastąpił u zewnętrznego dostawcy i wcześniej informowała o nim inna firma, ale dziś po raz pierwszy ujawnia go kolejna, odrębna marka dla swoich klientów — jest to ŚWIEŻE ujawnienie (z dzisiejszą datą).
   - ODRZUCAJ: podsumowania, zestawienia i felietony omawiające wcześniejsze incydenty, opóźnione przedruki zagranicznych wycieków ujawnionych 3+ dni temu, wpisy o dodaniu starszej bazy do agregatorów wycieków, kary/rocznice/kulisy starych spraw oraz łączenie wielu firm po przecinku w jednym `entity`.
3. WPŁYW NA POLSKĘ (TEST POLSKI):
   - `scope: "pl"` i `affects_poland: true`: polska firma, sklep, hosting, serwis, urząd, samorząd, szkoła, uczelnia, szpital lub instytucja działająca w Polsce.
   - `scope: "global"` i `affects_poland: true`: WYŁĄCZNIE globalny serwis masowo używany przez dziesiątki tysięcy zwykłych mieszkańców Polski.
   - ODRZUCAJ (`affects_poland: false`): zagraniczne urzędy, szpitale/kliniki, lokalne banki, telekomy, zagraniczne koleje i transport niedziałający w Polsce, zagraniczne marki luksusowe/niszowe bez masowych kont konsumenckich w Polsce oraz wewnętrzne wycieki danych wyłącznie zagranicznych pracowników.
4. TECHNICZNE:
   - Podaj dokładny numer artykułu z listy RSS w `rss_id` (wtedy `source_url` puste).
   - Jeśli kilka źródeł opisuje ten sam wyciek, zwróć go RAZ (preferuj portale security: Niebezpiecznik, Zaufana Trzecia Strona, Sekurak, CERT Polska, CyberDefence24).
   - Nie duplikuj incydentów z listy już zapisanych poniżej.
   - `summary`: jedno krótkie, neutralne zdanie po polsku (maks. 200 znaków), bez wykrzykników i bez pauz (—).
   - Jeśli żaden artykuł nie spełnia wszystkich kryteriów, zwróć pustą tablicę.

JUŻ ZAPISANE OSTATNIE WYCIEKI (nie duplikuj):
{existing_block}

ARTYKUŁY Z RSS (ostatnie godziny):
{rss_block}

Zwróć WYŁĄCZNIE poprawny obiekt JSON w tym dokładnie formacie (bez dodatkowego komentarza):
{{
  "leaks": [
    {{
      "entity": "Krótka nazwa jednego podmiotu",
      "date": "{today.isoformat()}",
      "freshness_check": "Krótkie uzasadnienie, czy to świeżo ujawniony incydent, czy podsumowanie/stary wyciek.",
      "is_new_incident": true,
      "pl_relevance": "Krótkie uzasadnienie, dlaczego dotyczy mieszkańców Polski (lub dlaczego nie).",
      "affects_poland": true,
      "summary": "Jedno krótkie, neutralne zdanie po polsku.",
      "scope": "pl",
      "confirmed": true,
      "confidence": 0.9,
      "rss_id": 1,
      "source_name": "Niebezpiecznik",
      "source_url": ""
    }}
  ]
}}
"""


def extract_json_payload(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        return {"leaks": []}

    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL | re.IGNORECASE)
    if fenced:
        raw = fenced.group(1)
    else:
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end != -1 and end > start:
            raw = raw[start : end + 1]

    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"leaks": []}
    except json.JSONDecodeError:
        return {"leaks": []}


def extract_grounding_urls(response: Any) -> list[tuple[str, str]]:
    """Return list of (uri, title) from Gemini grounding_metadata chunks."""
    out: list[tuple[str, str]] = []
    candidates = getattr(response, "candidates", None) or []
    for cand in candidates:
        meta = getattr(cand, "grounding_metadata", None)
        if not meta:
            continue
        chunks = getattr(meta, "grounding_chunks", None) or []
        for chunk in chunks:
            web = getattr(chunk, "web", None)
            if not web:
                continue
            uri = getattr(web, "uri", None) or ""
            title = getattr(web, "title", None) or ""
            if uri:
                out.append((uri, title))
    return out


def _is_model_not_found(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "404" in msg or "not_found" in msg or "is not found" in msg


def _is_transient_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "503",
            "500",
            "502",
            "504",
            "429",
            "unavailable",
            "overloaded",
            "high demand",
            "resource_exhausted",
            "deadline_exceeded",
            "timed out",
            "timeout",
            "temporarily",
            "connection reset",
        )
    )


def _is_grounding_unavailable(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "429",
            "resource_exhausted",
            "quota",
            "billing",
            "grounding",
            "search tool",
            "permission_denied",
            "not supported",
        )
    )


def _is_multi_entity_roundup(entity: str) -> bool:
    """Detect roundup-style entity lists like 'Deichmann, JYSK, Douglas'."""
    if entity.count(",") >= 2:
        return True
    lower = entity.lower()
    if "," in entity and (" i " in lower or " oraz " in lower or " & " in lower):
        return True
    return False


def _is_thinking_unsupported(exc: Exception) -> bool:
    msg = str(exc).lower()
    return ("400" in msg or "invalid_argument" in msg) and "thinking" in msg


def _make_generate_config(types_mod: Any, thinking_level: str | None = None, **kwargs: Any) -> Any:
    if thinking_level:
        try:
            return types_mod.GenerateContentConfig(
                thinking_config=types_mod.ThinkingConfig(thinking_level=thinking_level),
                **kwargs,
            )
        except Exception:
            pass
    return types_mod.GenerateContentConfig(**kwargs)


def _generate_with_retries(
    client: Any,
    model_name: str,
    prompt: str,
    cfg: Any,
    fallback_cfg: Any = None,
    retry_delays: tuple[int, ...] = TRANSIENT_RETRY_DELAYS,
    sleep_fn: Any = time.sleep,
) -> Any:
    active_cfg = cfg
    total_attempts = 1 + len(retry_delays)
    for attempt in range(total_attempts):
        try:
            return client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=active_cfg,
            )
        except Exception as exc:
            if fallback_cfg is not None and active_cfg is not fallback_cfg and _is_thinking_unsupported(exc):
                print(
                    f"[warn] Thinking config unsupported on {model_name}; retrying without thinking.",
                    file=sys.stderr,
                )
                active_cfg = fallback_cfg
                return client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=active_cfg,
                )
            if _is_transient_error(exc) and attempt < len(retry_delays):
                delay = retry_delays[attempt]
                print(
                    f"[warn] Transient Gemini error on {model_name} "
                    f"(attempt {attempt + 1}/{total_attempts}): {exc}; retrying in {delay}s.",
                    file=sys.stderr,
                )
                sleep_fn(delay)
                continue
            raise


def call_gemini(
    api_key: str,
    models: list[str],
    today: date,
    feed_items: list[FeedItem],
    recent_leaks: list[dict[str, Any]],
    grounding_mode: str,
    client: Any = None,
    retry_delays: tuple[int, ...] = TRANSIENT_RETRY_DELAYS,
    sleep_fn: Any = time.sleep,
) -> tuple[dict[str, Any], list[tuple[str, str]], str, str]:
    """Call Gemini API with retries and model fallback."""
    from google import genai
    from google.genai import types

    if client is None:
        client = genai.Client(api_key=api_key)
    try_grounding = grounding_mode in ("auto", "on")
    last_error: Exception | None = None

    for model_name in models:
        if try_grounding:
            prompt = build_prompt(today, feed_items, recent_leaks, with_search=True)
            cfg = types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.0,
            )
            try:
                resp = _generate_with_retries(
                    client, model_name, prompt, cfg, retry_delays=retry_delays, sleep_fn=sleep_fn
                )
                return (
                    extract_json_payload(resp.text or ""),
                    extract_grounding_urls(resp),
                    model_name,
                    "rss+grounding",
                )
            except Exception as exc:
                last_error = exc
                if _is_model_not_found(exc):
                    print(f"[warn] Model {model_name} unavailable, trying next.", file=sys.stderr)
                    continue
                if grounding_mode == "auto" and _is_grounding_unavailable(exc):
                    print(
                        f"[warn] Search grounding unavailable on {model_name} ({exc}); falling back to RSS-only.",
                        file=sys.stderr,
                    )
                elif _is_transient_error(exc):
                    print(
                        f"[warn] Model {model_name} transiently overloaded ({exc}); trying next model.",
                        file=sys.stderr,
                    )
                    continue
                else:
                    raise

        # RSS-only mode (either requested or automatic fallback when grounding requires billing)
        if not feed_items:
            return {"leaks": []}, [], model_name, "rss-empty"

        prompt = build_prompt(today, feed_items, recent_leaks, with_search=False)
        fallback_cfg = types.GenerateContentConfig(
            temperature=0.0,
            response_mime_type="application/json",
        )
        cfg = _make_generate_config(
            types,
            thinking_level="low",
            temperature=0.0,
            response_mime_type="application/json",
        )
        try:
            resp = _generate_with_retries(
                client,
                model_name,
                prompt,
                cfg,
                fallback_cfg=fallback_cfg,
                retry_delays=retry_delays,
                sleep_fn=sleep_fn,
            )
            return extract_json_payload(resp.text or ""), [], model_name, "rss-only"
        except Exception as exc:
            last_error = exc
            if _is_model_not_found(exc):
                print(f"[warn] Model {model_name} unavailable, trying next.", file=sys.stderr)
                continue
            if _is_transient_error(exc):
                print(
                    f"[warn] Model {model_name} transiently overloaded ({exc}); trying next model.",
                    file=sys.stderr,
                )
                continue
            raise

    if last_error is not None:
        raise last_error
    return {"leaks": []}, [], "", "none"


def build_article_verify_prompt(
    today: date,
    entity: str,
    scope: str,
    source_name: str,
    proposed_date: str,
    article_text: str,
) -> str:
    yesterday = (today - timedelta(days=1)).isoformat()
    two_days_ago = (today - timedelta(days=2)).isoformat()
    return f"""Jesteś bardzo rygorystycznym fact-checkerem strony „Czy dziś już wyciekło?” w Polsce.
Kalendarz ostatnich dni (Europe/Warsaw — użyj go dokładnie do przeliczania określeń typu „on Friday”, „over the weekend”, „w piątek”, „w sobotę”!):
{format_recent_calendar(today)}

Kandydat wykryty wstępnie z nagłówka RSS:
- Podmiot: {entity}
- Wstępny zakres: {scope}
- Źródło: {source_name}
- Wstępna data: {proposed_date}

Przeczytaj uważnie poniższą PEŁNĄ TREŚĆ ARTYKUŁU i zdecyduj, czy incydent NAPRAWDĘ kwalifikuje się do publikacji:

PEŁNA TREŚĆ ARTYKUŁU:
{article_text}

KRYTERIA FACT-CHECKU (WSZYSTKIE MUSZĄ BYĆ SPEŁNIONE):
1. ŚWIEŻOŚĆ UJAWNIENIA (`is_fresh_disclosure`):
   - Sprawdź w kalendarzu dokładną datę PIERWSZEGO publicznego ujawnienia lub rozesłania komunikatów do klientów **przez tę konkretną poszkodowaną markę** (dokładnie przeliczaj dni tygodnia typu „w piątek” / „on Friday” / „w weekend”).
   - WAŻNE: NIE myl daty technicznego włamania/zdarzenia (np. „w dniu 7 grudnia doszło do ataku...” — opóźnienie między atakiem a ujawnieniem rzędu tygodni jest normalne!) z datą UJAWNIENIA! Jeśli atak nastąpił u zewnętrznego dostawcy i wcześniej informowały o nim inne firmy, ale dziś/wczoraj po raz pierwszy ujawnia go i wysyła maile do klientów kolejna, odrębna marka — ustaw `is_fresh_disclosure: true` i w `disclosure_date` wpisz datę ujawnienia przez tę markę (a NIE datę technicznego włamania!).
   - Natomiast jeśli **dla tej samej marki** pierwsze publiczne ujawnienie lub rozesłanie maili nastąpiło **3 lub więcej dni temu**, albo artykuł jest podsumowaniem wcześniejszych spraw lub przedrukiem dodania starszej bazy do agregatora wycieków -> `is_fresh_disclosure: false` i `approve: false`.
   - W `disclosure_date` wpisz faktyczną datę YYYY-MM-DD pierwszego ujawnienia dla tej marki (jeśli wczoraj lub przedwczoraj — wpisz tamtą datę, nie dzisiejszą!).
2. POTWIERDZENIE WYCIEKU (`victim_or_authority_confirmed` + `is_private_nonpublic_data`):
   - `victim_or_authority_confirmed`: `true` jeśli poszkodowana firma, urząd (UODO/CERT/CSIRT/policja) lub wiarygodna redakcja potwierdziła wyciek LUB oficjalnie potwierdziła nieuprawniony dostęp do systemu CRM / bazy z danymi osobowymi klientów i powiadomiła klientów lub organ nadzorczy. Jeśli artykuł opisuje wyłącznie incydent techniczny / wyłączenie systemów i aplikacji z dopiskiem „trwa weryfikacja, czy doszło do wycieku danych osobowych” (brak potwierdzenia naruszenia danych!), ALBO opiera się wyłącznie na niepotwierdzonej groźbie/okupie grupy ransomware -> `false` i `approve: false`.
   - `is_private_nonpublic_data`: `true` WYŁĄCZNIE dla prywatnych, niepublicznych danych (hasła, e-maile, telefony, PESEL, NIP, rezerwacje, dokumenty, prywatne bazy CRM). Jeśli dotyczy wyłącznie publicznie widocznych profili (scraping) -> `false` i `approve: false`.
3. TEST POLSKI (`affects_poland`):
   - TAK (`scope: "pl"`): polska firma, sklep, hosting, serwis, urząd, szkoła, szpital lub instytucja w Polsce.
   - TAK (`scope: "global"`): WYŁĄCZNIE masowy globalny serwis konsumencki używany przez dziesiątki tysięcy zwykłych Polaków.
   - NIE (`affects_poland: false`, `approve: false`): zagraniczne urzędy, szpitale, banki/telekomy lokalne, zagraniczny transport niedziałający w Polsce, zagraniczne marki luksusowe/niszowe bez masowych kont w Polsce oraz wewnętrzne wycieki wyłącznie zagranicznych pracowników.
4. PODSUMOWANIE (`summary`):
   - Jedno krótkie, neutralne zdanie po polsku (maks. 200 znaków) oparte na przeczytanej treści artykułu (np. „Według doniesień mediów...”), bez wykrzykników i bez pauz (—).

Zwróć WYŁĄCZNIE poprawny obiekt JSON:
{{
  "freshness_reason": "Krótkie uzasadnienie daty ujawnienia na podstawie treści artykułu.",
  "is_fresh_disclosure": true,
  "confirmed_reason": "Kto potwierdził wyciek (ofiara/urząd) i jakie prywatne dane wyciekły.",
  "victim_or_authority_confirmed": true,
  "is_private_nonpublic_data": true,
  "poland_reason": "Dlaczego dotyczy (lub nie dotyczy) wielu mieszkańców Polski.",
  "affects_poland": true,
  "approve": true,
  "scope": "pl",
  "disclosure_date": "{today.isoformat()}",
  "summary": "Jedno krótkie, neutralne zdanie po polsku."
}}
"""


def verify_candidate_with_article(
    api_key: str,
    models: list[str],
    today: date,
    entity: str,
    scope: str,
    source_name: str,
    proposed_date: str,
    article_text: str,
    client: Any = None,
    retry_delays: tuple[int, ...] = TRANSIENT_RETRY_DELAYS,
    sleep_fn: Any = time.sleep,
) -> dict[str, Any]:
    """Run Stage-2 Gemini fact-check against the full fetched article body."""
    from google import genai
    from google.genai import types

    if client is None:
        client = genai.Client(api_key=api_key)

    prompt = build_article_verify_prompt(
        today=today,
        entity=entity,
        scope=scope,
        source_name=source_name,
        proposed_date=proposed_date,
        article_text=article_text,
    )
    fallback_cfg = types.GenerateContentConfig(
        temperature=0.0,
        response_mime_type="application/json",
    )
    cfg = _make_generate_config(
        types,
        thinking_level="medium",
        temperature=0.0,
        response_mime_type="application/json",
    )
    last_error: Exception | None = None
    for model_name in models:
        try:
            resp = _generate_with_retries(
                client,
                model_name,
                prompt,
                cfg,
                fallback_cfg=fallback_cfg,
                retry_delays=retry_delays,
                sleep_fn=sleep_fn,
            )
            return extract_json_payload(resp.text or "")
        except Exception as exc:
            last_error = exc
            if _is_model_not_found(exc) or _is_transient_error(exc):
                print(
                    f"[warn] Article verify failed on {model_name} ({exc}); trying next model.",
                    file=sys.stderr,
                )
                continue
            raise
    if last_error is not None:
        raise last_error
    return {}


def validate_and_merge(
    data: dict[str, Any],
    candidates: list[dict[str, Any]],
    feed_items: list[FeedItem],
    grounding_chunks: list[tuple[str, str]],
    now: datetime,
    resolve_redirects: bool = True,
    article_verifier: Any = None,
) -> list[dict[str, Any]]:
    """Verify candidate leaks against fetched RSS items or grounding URLs, then deduplicate."""
    today = today_warsaw(now)
    earliest_allowed = today - timedelta(days=2)

    rss_by_index = {item.index: item for item in feed_items}
    rss_by_norm_url = {normalize_url(item.url): item for item in feed_items if normalize_url(item.url)}

    # Build lookup of verified grounding URLs (lazy-resolve only if needed).
    grounding_resolved: dict[str, tuple[str, str]] | None = None

    def get_grounding_map() -> dict[str, tuple[str, str]]:
        nonlocal grounding_resolved
        if grounding_resolved is not None:
            return grounding_resolved
        mapping: dict[str, tuple[str, str]] = {}
        for uri, title in grounding_chunks:
            norm_raw = normalize_url(uri)
            final_url = resolve_redirect(uri) if resolve_redirects else uri
            norm_final = normalize_url(final_url)
            if norm_raw:
                mapping[norm_raw] = (final_url or uri, title)
            if norm_final:
                mapping[norm_final] = (final_url or uri, title)
        grounding_resolved = mapping
        return mapping

    ignored_raw = data.get("ignored") if isinstance(data.get("ignored"), list) else []
    ignored_tokens = {str(x).strip().lower() for x in ignored_raw if str(x).strip()}
    ignored_urls = {normalize_url(str(x)) for x in ignored_raw if normalize_url(str(x))}
    ignored_entities: set[str] = set()
    ignored_dated_entities: list[tuple[date, str]] = []
    for raw_entry in ignored_raw:
        token = str(raw_entry).strip()
        if not token or token.startswith(("http://", "https://")):
            continue
        m_dated = re.match(r"^(\d{4}-\d{2}-\d{2})-(.+)$", token)
        if m_dated:
            try:
                ign_dt = date.fromisoformat(m_dated.group(1))
                ign_slug = normalize_entity(m_dated.group(2))
                if ign_slug:
                    ignored_dated_entities.append((ign_dt, ign_slug))
                continue
            except ValueError:
                pass
        ent_slug = normalize_entity(token)
        if ent_slug:
            ignored_entities.add(ent_slug)

    def is_ignored_entity(entity_norm: str, leak_dt: date) -> bool:
        if not entity_norm:
            return False
        if entity_norm in ignored_entities:
            return True
        for ign_dt, ign_slug in ignored_dated_entities:
            if abs((leak_dt - ign_dt).days) > IGNORED_ENTITY_DAYS:
                continue
            if ign_slug == entity_norm or (
                len(min(ign_slug, entity_norm, key=len)) >= 5
                and (ign_slug in entity_norm or entity_norm in ign_slug)
            ):
                return True
        return False

    existing: list[dict[str, Any]] = data.setdefault("leaks", [])
    existing_ids = {str(l.get("id", "")).lower() for l in existing}
    existing_urls = {normalize_url(str(l.get("sourceUrl", ""))) for l in existing}

    def is_duplicate_entity(entity_norm: str, leak_dt: date) -> bool:
        if not entity_norm:
            return False
        for item in existing:
            other_norm = normalize_entity(str(item.get("entity", "")))
            if not other_norm:
                continue
            if other_norm == entity_norm or (
                len(min(other_norm, entity_norm, key=len)) >= 5
                and (other_norm in entity_norm or entity_norm in other_norm)
            ):
                try:
                    other_dt = date.fromisoformat(str(item.get("date", "")))
                    if abs((leak_dt - other_dt).days) <= ENTITY_DEDUP_DAYS:
                        return True
                except ValueError:
                    return True
        return False

    added: list[dict[str, Any]] = []

    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        if cand.get("confirmed") is not True:
            continue
        if "is_new_incident" in cand and cand.get("is_new_incident") is not True:
            print(
                f"[skip] Not a fresh incident: {cand.get('entity')} ({cand.get('freshness_check', '')})",
                file=sys.stderr,
            )
            continue
        if "affects_poland" in cand and cand.get("affects_poland") is not True:
            print(
                f"[skip] Not relevant to Poland: {cand.get('entity')} ({cand.get('pl_relevance', '')})",
                file=sys.stderr,
            )
            continue
        try:
            confidence = float(cand.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < MIN_CONFIDENCE:
            continue

        entity = str(cand.get("entity") or "").strip()
        summary = str(cand.get("summary") or "").strip()
        raw_date = str(cand.get("date") or "").strip()
        scope = "global" if str(cand.get("scope") or "").lower() == "global" else "pl"
        if not entity or not summary:
            continue
        if _is_multi_entity_roundup(entity):
            print(f"[skip] Multi-entity roundup rejected: {entity}", file=sys.stderr)
            continue

        try:
            leak_dt = date.fromisoformat(raw_date)
        except ValueError:
            continue
        if leak_dt < earliest_allowed or leak_dt > today:
            continue

        # Verify source against RSS index, RSS URL, or grounding chunk URL.
        verified_url = ""
        verified_source = str(cand.get("source_name") or "").strip()
        rss_id = cand.get("rss_id")
        if isinstance(rss_id, int) and rss_id in rss_by_index:
            rss_item = rss_by_index[rss_id]
            verified_url = rss_item.url
            verified_source = rss_item.source_name or verified_source
            if rss_item.published_at is not None:
                rss_day = rss_item.published_at.date()
                if earliest_allowed <= rss_day <= today and abs((rss_day - leak_dt).days) <= 1:
                    leak_dt = rss_day
        else:
            raw_url = str(cand.get("source_url") or "").strip()
            norm_cand = normalize_url(raw_url)
            if norm_cand and norm_cand in rss_by_norm_url:
                rss_item = rss_by_norm_url[norm_cand]
                verified_url = rss_item.url
                verified_source = rss_item.source_name or verified_source
            elif norm_cand:
                gmap = get_grounding_map()
                if norm_cand in gmap:
                    final_url, gtitle = gmap[norm_cand]
                    verified_url = final_url
                    if not verified_source:
                        verified_source = gtitle or urlparse(final_url).netloc.removeprefix("www.")

        if not verified_url:
            print(f"[skip] Unverified source for candidate: {entity}", file=sys.stderr)
            continue

        if not verified_source:
            verified_source = urlparse(verified_url).netloc.removeprefix("www.")

        # Sanitize summary (avoid em-dashes and excessive length).
        summary = summary.replace("—", "-").replace("–", "-")
        summary = re.sub(r"\s+", " ", summary).strip()
        if len(summary) > 220:
            summary = summary[:217].rstrip(" ,;.") + "..."

        leak_date_iso = leak_dt.isoformat()
        leak_id = f"{leak_date_iso}-{slugify(entity)}"
        norm_url = normalize_url(verified_url)
        entity_norm = normalize_entity(entity)

        if (
            leak_id.lower() in ignored_tokens
            or norm_url in ignored_urls
            or is_ignored_entity(entity_norm, leak_dt)
        ):
            print(f"[skip] Ignored candidate: {leak_id}", file=sys.stderr)
            continue

        if (
            leak_id.lower() in existing_ids
            or norm_url in existing_urls
            or is_duplicate_entity(entity_norm, leak_dt)
        ):
            print(f"[skip] Duplicate candidate: {leak_id}", file=sys.stderr)
            continue

        # Stage-2 fact-check: fetch & read the full article body for brand-new candidates.
        if article_verifier is not None:
            verdict = article_verifier(
                entity=entity,
                scope=scope,
                source_name=verified_source,
                source_url=verified_url,
                proposed_date=leak_date_iso,
            )
            if isinstance(verdict, dict) and verdict:
                approved = (
                    verdict.get("approve") is True
                    and verdict.get("is_fresh_disclosure") is not False
                    and verdict.get("confirmed_data_leak") is not False
                    and verdict.get("victim_or_authority_confirmed") is not False
                    and verdict.get("is_private_nonpublic_data") is not False
                    and verdict.get("affects_poland") is not False
                )
                if not approved:
                    reason = (
                        verdict.get("freshness_reason")
                        or verdict.get("poland_reason")
                        or verdict.get("confirmed_reason")
                        or "rejected by article check"
                    )
                    print(f"[skip] Article fact-check rejected {entity}: {reason}", file=sys.stderr)
                    continue

                disc_raw = str(verdict.get("disclosure_date") or "").strip()
                if disc_raw:
                    try:
                        disc_dt = date.fromisoformat(disc_raw)
                    except ValueError:
                        disc_dt = None
                    if disc_dt is not None:
                        if disc_dt < earliest_allowed:
                            print(
                                f"[skip] Article fact-check found older disclosure date ({disc_raw}) for {entity}",
                                file=sys.stderr,
                            )
                            continue
                        if disc_dt <= today:
                            leak_dt = disc_dt
                            leak_date_iso = leak_dt.isoformat()
                            leak_id = f"{leak_date_iso}-{slugify(entity)}"
                            if (
                                leak_id.lower() in ignored_tokens
                                or leak_id.lower() in existing_ids
                                or is_duplicate_entity(entity_norm, leak_dt)
                            ):
                                print(f"[skip] Post-verify duplicate/ignored: {leak_id}", file=sys.stderr)
                                continue

                if str(verdict.get("scope") or "").lower() in ("pl", "global"):
                    scope = str(verdict["scope"]).lower()

                refined_summary = str(verdict.get("summary") or "").strip()
                if refined_summary:
                    refined_summary = refined_summary.replace("—", "-").replace("–", "-")
                    refined_summary = re.sub(r"\s+", " ", refined_summary).strip()
                    if len(refined_summary) > 220:
                        refined_summary = refined_summary[:217].rstrip(" ,;.") + "..."
                    summary = refined_summary

        if _summary_sounds_unconfirmed(summary):
            print(f"[skip] Unconfirmed wording in summary for {entity}: {summary}", file=sys.stderr)
            continue
        if not _summary_mentions_data_leak(summary):
            print(f"[skip] Summary does not describe a data leak (likely outage) for {entity}: {summary}", file=sys.stderr)
            continue

        record = {
            "id": leak_id,
            "date": leak_date_iso,
            "discoveredAt": now.astimezone(TZ).isoformat(timespec="seconds"),
            "entity": entity,
            "summary": summary,
            "scope": scope,
            "sourceName": verified_source,
            "sourceUrl": verified_url,
        }
        existing.append(record)
        existing_ids.add(leak_id.lower())
        existing_urls.add(norm_url)
        added.append(record)

    existing.sort(
        key=lambda item: (
            str(item.get("date", "")),
            1 if str(item.get("scope", "pl")).lower() == "pl" else 0,
            str(item.get("discoveredAt", "")),
        ),
        reverse=True,
    )
    return added


def write_github_output(key: str, value: str) -> None:
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if not gh_out:
        return
    with open(gh_out, "a", encoding="utf-8") as handle:
        handle.write(f"{key}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Check for confirmed data leaks.")
    parser.add_argument("--feeds", type=Path, default=DEFAULT_FEEDS_PATH)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA_PATH)
    parser.add_argument("--status-out", type=Path, default=None)
    parser.add_argument("--lookback-hours", type=int, default=int(os.environ.get("LOOKBACK_HOURS", "48")))
    parser.add_argument(
        "--grounding",
        choices=("auto", "on", "off"),
        default=os.environ.get("SEARCH_GROUNDING", "off").lower(),
    )
    parser.add_argument("--dry-run", action="store_true", help="Do not modify data/leaks.json.")
    parser.add_argument("--dry-run-rss", action="store_true", help="Only fetch/parse RSS feeds, skip Gemini.")
    parser.add_argument(
        "--soft-fail-transient",
        action="store_true",
        help="Exit 0 with skip_deploy=true if all Gemini models fail transiently (503/429).",
    )
    parser.add_argument(
        "--skip-article-verify",
        action="store_true",
        help="Skip Stage-2 full article fetch and fact-check pass.",
    )
    parser.add_argument(
        "--prev-status-url",
        default="",
        help="URL to live status.json to skip already-evaluated RSS article URLs.",
    )
    parser.add_argument(
        "--rescan-all",
        action="store_true",
        help="Ignore previously seen RSS URL hashes and re-evaluate all recent feed items.",
    )
    args = parser.parse_args()

    now = now_warsaw()
    today = today_warsaw(now)

    feeds_cfg = json.loads(args.feeds.read_text(encoding="utf-8"))
    if args.data.exists():
        data = json.loads(args.data.read_text(encoding="utf-8"))
    else:
        data = {"monitoringStarted": today.isoformat(), "leaks": [], "ignored": []}

    feed_items, feeds_ok = fetch_all_feeds(feeds_cfg, args.lookback_hours)
    print(f"[info] Fetched {len(feed_items)} recent items from {feeds_ok}/{len(feeds_cfg)} feeds.")

    if args.dry_run_rss:
        for item in feed_items[:15]:
            ts = item.published_at.strftime("%Y-%m-%d %H:%M") if item.published_at else "no-date"
            print(f"  [{item.index:02d}] {ts} | {item.source_name} | {item.title}")
        write_github_output("changed", "false")
        return 0

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[error] GEMINI_API_KEY is not set.", file=sys.stderr)
        write_github_output("changed", "false")
        return 1

    seen_hashes = (
        {} if args.rescan_all else fetch_prev_seen_hashes(args.prev_status_url, today)
    )
    unseen_items = filter_unseen_items(feed_items, seen_hashes)
    print(
        f"[info] Unseen RSS items to analyze: {len(unseen_items)}/{len(feed_items)} "
        f"(cached_seen={len(seen_hashes)})"
    )

    env_model = os.environ.get("GEMINI_MODEL", "").strip()
    models = [env_model] + [m for m in DEFAULT_MODELS if m != env_model] if env_model else list(DEFAULT_MODELS)

    if not unseen_items and args.grounding == "off":
        payload, grounding_chunks, model_used, search_mode = (
            {"leaks": []},
            [],
            models[0],
            "rss-cached",
        )
    else:
        recent_leaks = data.get("leaks", [])[:15]
        try:
            payload, grounding_chunks, model_used, search_mode = call_gemini(
                api_key=api_key,
                models=models,
                today=today,
                feed_items=unseen_items,
                recent_leaks=recent_leaks,
                grounding_mode=args.grounding,
            )
        except Exception as exc:
            if args.soft_fail_transient and _is_transient_error(exc):
                print(
                    f"[warn] All Gemini models transiently unavailable ({exc}); skipping this scheduled scan.",
                    file=sys.stderr,
                )
                write_github_output("changed", "false")
                write_github_output("skip_deploy", "true")
                return 0
            raise

    candidates = payload.get("leaks") if isinstance(payload.get("leaks"), list) else []

    def _verify_article(
        *,
        entity: str,
        scope: str,
        source_name: str,
        source_url: str,
        proposed_date: str,
    ) -> dict[str, Any]:
        article_text = fetch_article_text(source_url)
        if len(article_text) < MIN_ARTICLE_CHARS:
            print(
                f"[warn] Article text too short/unavailable for {entity} ({len(article_text)} chars); "
                "keeping Stage-1 verdict.",
                file=sys.stderr,
            )
            return {}
        try:
            verdict = verify_candidate_with_article(
                api_key=api_key,
                models=models,
                today=today,
                entity=entity,
                scope=scope,
                source_name=source_name,
                proposed_date=proposed_date,
                article_text=article_text,
            )
            print(
                f"[info] Article check for {entity}: approve={verdict.get('approve')} "
                f"fresh={verdict.get('is_fresh_disclosure')} "
                f"confirmed={verdict.get('victim_or_authority_confirmed')} "
                f"private={verdict.get('is_private_nonpublic_data')} "
                f"date={verdict.get('disclosure_date')} pl={verdict.get('affects_poland')}"
            )
            return verdict
        except Exception as exc:
            print(
                f"[warn] Article fact-check error for {entity} ({exc}); keeping Stage-1 verdict.",
                file=sys.stderr,
            )
            return {}

    verifier = None if args.skip_article_verify else _verify_article
    added = validate_and_merge(
        data,
        candidates,
        unseen_items,
        grounding_chunks,
        now,
        article_verifier=verifier,
    )
    print(
        f"[info] Model={model_used} mode={search_mode} grounding_chunks={len(grounding_chunks)} "
        f"candidates={len(candidates)} added={len(added)}"
    )
    for item in added:
        print(f"  + {item['date']} | {item['entity']} | {item['sourceName']} | {item['sourceUrl']}")

    changed = len(added) > 0
    if changed and not args.dry_run:
        args.data.parent.mkdir(parents=True, exist_ok=True)
        args.data.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Remember every evaluated RSS article URL so future scans never re-roll the same articles.
    updated_seen = prune_seen_hashes(seen_hashes, today)
    today_iso = today.isoformat()
    for item in unseen_items:
        updated_seen[url_hash(item.url)] = today_iso

    status = {
        "lastChecked": now.isoformat(timespec="seconds"),
        "lastCheckOk": True,
        "searchMode": search_mode,
        "model": model_used,
        "feedsOk": feeds_ok,
        "feedsTotal": len(feeds_cfg),
        "seenUrlHashes": updated_seen,
    }
    if args.status_out is not None:
        args.status_out.parent.mkdir(parents=True, exist_ok=True)
        args.status_out.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    write_github_output("changed", "true" if changed else "false")
    write_github_output("skip_deploy", "false")
    write_github_output("added_count", str(len(added)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
