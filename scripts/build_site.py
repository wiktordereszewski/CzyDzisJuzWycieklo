"""Build the static site into dist/ and generate dynamic og.png, SEO metadata, and favicons."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from stats import (
    compute_stats,
    format_date_long_pl,
    format_date_pl,
    format_timestamp_pl,
    now_warsaw,
    plural_days,
    today_warsaw,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SITE_DIR = ROOT / "site"
DEFAULT_DATA_PATH = ROOT / "data" / "leaks.json"
DEFAULT_FEEDS_PATH = Path(__file__).resolve().parent / "feeds.json"
DEFAULT_OUT_DIR = ROOT / "dist"
DEFAULT_CNAME = ROOT / "CNAME"

OG_WIDTH = 1200
OG_HEIGHT = 630
MAX_HISTORY_ITEMS = 10

BOLD_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSansNarrow-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/calibrib.ttf",
]

REGULAR_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/calibri.ttf",
]


def load_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = BOLD_FONT_CANDIDATES if bold else REGULAR_FONT_CANDIDATES
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def fit_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    start_size: int,
    min_size: int = 28,
    bold: bool = True,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    size = start_size
    while size >= min_size:
        font = load_font(size, bold=bold)
        bbox = draw.textbbox((0, 0), text, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            return font
        size -= 6
    return load_font(min_size, bold=bold)


def draw_centered(
    draw: ImageDraw.ImageDraw,
    text: str,
    y_center: float,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: str,
    x_center: float = OG_WIDTH / 2,
) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    h = bbox[3] - bbox[1]
    draw.text((x_center - w / 2 - bbox[0], y_center - h / 2 - bbox[1]), text, font=font, fill=fill)


def render_og_image(stats: dict[str, Any], out_path: Path) -> None:
    leaked = bool(stats["leaked_today"])
    days = int(stats["days_since"])
    day_word = plural_days(days)
    verdict = "TAK" if leaked else "JESZCZE NIE"
    counter_text = f"{days} {day_word} bez wycieku"
    if stats["has_any_leaks"]:
        sub_text = f"Rekord bez wycieku: {stats['best_streak']} {plural_days(stats['best_streak'])}"
    else:
        sub_text = f"Monitorujemy od {format_date_pl(stats['start_iso'])}"

    bg = "#b91c1c" if leaked else "#0e3b2c"
    fg = "#fffdf9" if leaked else "#f3f7f4"
    muted = "#fde2e2" if leaked else "#c2dfd1"

    img = Image.new("RGB", (OG_WIDTH, OG_HEIGHT), bg)
    draw = ImageDraw.Draw(img)

    top_font = load_font(30, bold=True)
    draw_centered(draw, "Czy dziś już wyciekło?", 76, top_font, muted)

    v_font = fit_font(draw, verdict, OG_WIDTH - 140, 236 if leaked else 148, bold=True)
    draw_centered(draw, verdict, 284, v_font, fg)

    c_font = load_font(48, bold=True)
    draw_centered(draw, counter_text, 446, c_font, fg)

    s_font = load_font(28, bold=False)
    draw_centered(draw, sub_text, 514, s_font, muted)

    date_font = load_font(22, bold=False)
    draw_centered(draw, format_date_pl(stats["today_iso"]), 574, date_font, muted)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG", optimize=True)


def render_favicon_png(out_path: Path, size: int) -> None:
    """Render a crisp PNG icon matching site/favicon.svg (for Google SERPs and iOS)."""
    scale = 4
    canvas = size * scale
    unit = canvas / 64.0
    img = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    red = "#B91C1C"
    white = "#FFFDF9"

    draw.rounded_rectangle(
        [(0, 0), (canvas - 1, canvas - 1)],
        radius=round(12 * unit),
        fill=red,
    )
    # White water drop (circle centered at (32,41), r=17, with exact tangent triangle from tip (32,10))
    draw.ellipse(
        [
            (round(15 * unit), round(24 * unit)),
            (round(49 * unit), round(58 * unit)),
        ],
        fill=white,
    )
    draw.polygon(
        [
            (round(32 * unit), round(10 * unit)),
            (round(17.78 * unit), round(31.68 * unit)),
            (round(32 * unit), round(41 * unit)),
            (round(46.22 * unit), round(31.68 * unit)),
        ],
        fill=white,
    )
    # Red exclamation mark inside drop
    draw.rounded_rectangle(
        [
            (round(29.5 * unit), round(27 * unit)),
            (round(34.5 * unit), round(41 * unit)),
        ],
        radius=round(2 * unit),
        fill=red,
    )
    draw.ellipse(
        [
            (round(29.2 * unit), round(44.7 * unit)),
            (round(34.8 * unit), round(50.3 * unit)),
        ],
        fill=red,
    )

    final = img.resize((size, size), resample=Image.Resampling.LANCZOS)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    final.save(out_path, format="PNG", optimize=True)


def build_og_copy(stats: dict[str, Any]) -> tuple[str, str]:
    days = int(stats["days_since"])
    day_word = plural_days(days)
    if stats["leaked_today"]:
        title = "TAK. Dziś już wyciekło (0 dni bez wycieku)"
        primary = stats["today_leaks"][0]
        entity = str(primary.get("entity") or "").strip()
        summary = str(primary.get("summary") or "").strip()
        src = str(primary.get("sourceName") or "").strip()
        parts = []
        if entity:
            parts.append(f"{entity}: {summary}" if summary else entity)
        elif summary:
            parts.append(summary)
        if src:
            parts.append(f"(wg {src})")
        desc = " ".join(parts) or "Potwierdzono dziś nowy wyciek danych."
    else:
        title = f"JESZCZE NIE. {days} {day_word} bez wycieku"
        if stats["has_any_leaks"]:
            desc = (
                f"Rekord bez wycieku: {stats['best_streak']} {plural_days(stats['best_streak'])}. "
                f"Czy dziś już wyciekło?"
            )
        else:
            desc = f"Monitorujemy od {format_date_pl(stats['start_iso'])}. Na razie cisza."
    return title, desc


def build_seo_meta(stats: dict[str, Any], sources_count: int) -> tuple[str, str]:
    """Build search-optimized <title> and <meta name='description'>."""
    days = int(stats["days_since"])
    day_word = plural_days(days)
    if stats["leaked_today"]:
        page_title = "Czy dziś już wyciekło? TAK (0 dni) | Wycieki danych w Polsce"
        names = ", ".join(
            str(item.get("entity") or "").strip()
            for item in stats["today_leaks"][:3]
            if str(item.get("entity") or "").strip()
        )
        suffix = f" Dzisiejsze zgłoszenia: {names}." if names else ""
        meta_desc = (
            f"TAK - dziś potwierdzono nowy wyciek danych.{suffix} "
            f"Sprawdź licznik dni bez wycieku i potwierdzone incydenty z {sources_count} źródeł RSS."
        )
    else:
        page_title = f"Czy dziś już wyciekło? JESZCZE NIE ({days} {day_word}) | Wycieki danych"
        latest = stats.get("latest_leak")
        last_part = ""
        if latest and latest.get("entity") and latest.get("date"):
            last_part = f" Ostatnio: {latest['entity']} ({format_date_pl(str(latest['date']))})."
        meta_desc = (
            f"Sprawdź na żywo, czy dziś potwierdzono nowy wyciek danych w Polsce. "
            f"Aktualnie: JESZCZE NIE ({days} {day_word} bez wycieku).{last_part} "
            f"Automatyczny monitoring {sources_count} źródeł RSS."
        )
    return page_title, meta_desc


def _safe_http_url(raw: Any) -> str:
    url = str(raw or "").strip()
    return url if url.startswith(("https://", "http://")) else ""


def _render_incident_sentence_html(leak: dict[str, Any], prefix: str) -> str:
    parts: list[str] = []
    if prefix:
        parts.append(f"<strong>{html.escape(prefix)}</strong> ")
    summary = str(leak.get("summary") or "").strip()
    if summary and not re.search(r"[.!?]$", summary):
        summary += "."
    if summary:
        parts.append(html.escape(summary) + " ")

    src_name = str(leak.get("sourceName") or "").strip()
    label = f"wg&nbsp;{html.escape(src_name)}" if src_name else "źródło"
    url = _safe_http_url(leak.get("sourceUrl"))
    if url:
        safe_url = html.escape(url, quote=True)
        parts.append(
            f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer nofollow">({label})</a>'
        )
    else:
        parts.append(f"({label})")
    return "".join(parts)


def _render_extra_today_html(items: list[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for item in items:
        name = str(item.get("entity") or "inny incydent").strip()
        src_name = str(item.get("sourceName") or "").strip()
        url = _safe_http_url(item.get("sourceUrl"))
        tooltip = f"{name} (wg {src_name})" if src_name else name
        if url:
            chunk = (
                f'<a href="{html.escape(url, quote=True)}" target="_blank" '
                f'rel="noopener noreferrer nofollow" title="{html.escape(tooltip, quote=True)}">'
                f"{html.escape(name)}</a>"
            )
        else:
            chunk = html.escape(name)
        if len(items) == 1 and src_name:
            chunk += f" (wg&nbsp;{html.escape(src_name)})"
        chunks.append(chunk)
    return "Również dziś:&nbsp;" + ", ".join(chunks)


def build_history_details_html(sorted_leaks: list[dict[str, Any]]) -> str:
    if not sorted_leaks:
        return ""
    items_html: list[str] = []
    for leak in sorted_leaks[:MAX_HISTORY_ITEMS]:
        dt_str = format_date_pl(str(leak.get("date", ""))) if leak.get("date") else ""
        entity = str(leak.get("entity") or "").strip()
        prefix = f"{dt_str}, {entity}:" if dt_str and entity else (f"{entity}:" if entity else dt_str)
        sentence = _render_incident_sentence_html(leak, prefix)
        items_html.append(f"<li>{sentence}</li>")

    total = len(sorted_leaks)
    shown = len(items_html)
    label = (
        f"Ostatnie wycieki ({shown} z {total})"
        if total > MAX_HISTORY_ITEMS
        else f"Ostatnie wycieki ({total})"
    )
    return (
        '<details class="sources-details history-details">\n'
        '        <summary class="sources-summary">\n'
        f'          <span class="sources-summary-label">{label}</span>\n'
        "        </summary>\n"
        f'        <ul class="history-list">{"".join(items_html)}</ul>\n'
        "      </details>"
    )


def build_json_ld(
    base_url: str,
    og_image: str,
    meta_desc: str,
    stats: dict[str, Any],
    date_modified: str,
) -> str:
    canonical = base_url or "https://czydzisjuzwycieklo.pl/"
    graph: list[dict[str, Any]] = [
        {
            "@type": "WebSite",
            "@id": f"{canonical}#website",
            "url": canonical,
            "name": "Czy dziś już wyciekło?",
            "alternateName": [
                "Czy był dziś wyciek?",
                "Co dziś wyciekło?",
                "Licznik dni bez wycieku danych w Polsce",
            ],
            "inLanguage": "pl-PL",
            "description": meta_desc,
        },
        {
            "@type": "WebPage",
            "@id": f"{canonical}#webpage",
            "url": canonical,
            "name": "Czy dziś już wyciekło? - Wycieki danych w Polsce",
            "isPartOf": {"@id": f"{canonical}#website"},
            "inLanguage": "pl-PL",
            "description": meta_desc,
            "dateModified": date_modified,
            "primaryImageOfPage": {
                "@type": "ImageObject",
                "url": og_image,
                "width": OG_WIDTH,
                "height": OG_HEIGHT,
            },
        },
    ]

    sorted_leaks = stats.get("sorted_leaks") or []
    if sorted_leaks:
        list_items = []
        for idx, leak in enumerate(sorted_leaks[:10], start=1):
            entity = str(leak.get("entity") or "").strip()
            dt = str(leak.get("date") or "").strip()
            summary = str(leak.get("summary") or "").strip()
            src_url = _safe_http_url(leak.get("sourceUrl"))
            entry: dict[str, Any] = {
                "@type": "ListItem",
                "position": idx,
                "name": f"{entity} ({dt})" if dt else entity,
                "description": summary,
            }
            if src_url:
                entry["url"] = src_url
            list_items.append(entry)
        graph.append(
            {
                "@type": "ItemList",
                "name": "Ostatnie potwierdzone wycieki danych",
                "numberOfItems": len(list_items),
                "itemListElement": list_items,
            }
        )

    payload = {"@context": "https://schema.org", "@graph": graph}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def write_seo_files(out_dir: Path, base_url: str, lastmod: str) -> None:
    sitemap_url = f"{base_url}sitemap.xml" if base_url else ""
    robots_lines = ["User-agent: *", "Allow: /"]
    if sitemap_url:
        robots_lines.append(f"Sitemap: {sitemap_url}")
    (out_dir / "robots.txt").write_text("\n".join(robots_lines) + "\n", encoding="utf-8")

    loc = html.escape(base_url or "https://czydzisjuzwycieklo.pl/")
    sitemap_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        f"    <loc>{loc}</loc>\n"
        f"    <lastmod>{html.escape(lastmod)}</lastmod>\n"
        "    <changefreq>hourly</changefreq>\n"
        "    <priority>1.0</priority>\n"
        "  </url>\n"
        "</urlset>\n"
    )
    (out_dir / "sitemap.xml").write_text(sitemap_xml, encoding="utf-8")


def fetch_remote_status(url: str, timeout: int = 8) -> dict[str, Any] | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "CzyDzisJuzWyciekloBot/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read(100_000).decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def resolve_base_url(cli_site_url: str, cname_path: Path) -> str:
    if cli_site_url.strip():
        return cli_site_url.strip().rstrip("/") + "/"
    if cname_path.exists():
        domain = cname_path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        if domain:
            return f"https://{domain.rstrip('/')}/"
    return ""


def file_version_hash(path: Path) -> str:
    if not path.exists():
        return "0"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def build_sources_html(feeds_path: Path) -> tuple[str, int]:
    if not feeds_path.exists():
        return "", 0
    feeds = json.loads(feeds_path.read_text(encoding="utf-8"))
    parts: list[str] = []
    for item in feeds:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        safe_name = html.escape(name)
        home = str(item.get("home") or "").strip()
        if home.startswith(("https://", "http://")):
            safe_home = html.escape(home, quote=True)
            parts.append(f'<a href="{safe_home}" target="_blank" rel="noopener noreferrer">{safe_name}</a>')
        else:
            parts.append(safe_name)
    return ", ".join(parts), len(parts)


def build(
    site_dir: Path,
    data_path: Path,
    out_dir: Path,
    feeds_path: Path = DEFAULT_FEEDS_PATH,
    site_url: str = "",
    status_in: Path | None = None,
    preserve_status_url: str = "",
    cname_path: Path = DEFAULT_CNAME,
    today: date | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    ref_now = now or now_warsaw()
    ref_today = today or today_warsaw(ref_now)

    # Read status_in before wiping out_dir in case it lives inside out_dir.
    status_data: dict[str, Any] = {}
    if status_in and status_in.exists():
        status_data = json.loads(status_in.read_text(encoding="utf-8"))
    elif preserve_status_url:
        preserved = fetch_remote_status(preserve_status_url)
        if preserved:
            status_data = preserved

    data = json.loads(data_path.read_text(encoding="utf-8"))

    if out_dir.exists():
        shutil.rmtree(out_dir)
    shutil.copytree(site_dir, out_dir)

    out_data_dir = out_dir / "data"
    out_data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(data_path, out_data_dir / "leaks.json")
    (out_data_dir / "status.json").write_text(
        json.dumps(status_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    if cname_path.exists():
        shutil.copy2(cname_path, out_dir / "CNAME")

    # Disable GitHub Pages Jekyll processing.
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")

    stats = compute_stats(data, today=ref_today)
    render_og_image(stats, out_dir / "og.png")
    render_favicon_png(out_dir / "favicon-48.png", 48)
    render_favicon_png(out_dir / "apple-touch-icon.png", 180)

    base_url = resolve_base_url(site_url, cname_path)
    version = ref_now.strftime("%Y%m%dT%H%M")
    og_image = f"{base_url}og.png?v={version}" if base_url else f"og.png?v={version}"
    og_url = base_url or "./"
    canonical_url = base_url or "https://czydzisjuzwycieklo.pl/"
    og_title, og_desc = build_og_copy(stats)
    sources_html, sources_count = build_sources_html(feeds_path)
    page_title, meta_desc = build_seo_meta(stats, sources_count)

    # Pre-render initial state directly into index.html (SSR for fast paint + Googlebot).
    leaked = bool(stats["leaked_today"])
    days = int(stats["days_since"])
    day_word = plural_days(days)
    initial_state = "yes" if leaked else "no"
    theme_color = "#b91c1c" if leaked else "#0e3b2c"
    verdict_class = "verdict--yes" if leaked else "verdict--no"
    verdict_text = "TAK" if leaked else "JESZCZE NIE"
    today_label = format_date_long_pl(stats["today_iso"])

    if not stats["has_any_leaks"]:
        counter_line = f"{days}&nbsp;{day_word} bez wycieku"
        stats_line = f"Monitorujemy od {format_date_pl(stats['start_iso'])}. Na razie cisza."
    else:
        counter_line = (
            "0&nbsp;dni bez wycieku"
            if days == 0
            else f"{days}&nbsp;{day_word} od ostatniego wycieku"
        )
        stats_line = f"Rekord bez wycieku:&nbsp;{stats['best_streak']}&nbsp;{plural_days(stats['best_streak'])}"

    incident_hidden = " hidden"
    incident_text_html = ""
    incident_extra_hidden = " hidden"
    incident_extra_html = ""
    if leaked:
        primary, *rest = stats["today_leaks"]
        incident_hidden = ""
        entity = str(primary.get("entity") or "").strip()
        incident_text_html = _render_incident_sentence_html(primary, f"{entity}:" if entity else "")
        if rest:
            incident_extra_hidden = ""
            incident_extra_html = _render_extra_today_html(rest)
    elif stats["latest_leak"]:
        last = stats["latest_leak"]
        incident_hidden = ""
        who = f", {last['entity']}" if last.get("entity") else ""
        incident_text_html = _render_incident_sentence_html(
            last, f"Ostatnio ({format_date_pl(str(last['date']))}{who}):"
        )

    formatted_check = format_timestamp_pl(status_data.get("lastChecked"))
    checked_line = (
        f"Ostatnio sprawdzono: {formatted_check}"
        if formatted_check
        else "Ostatnio sprawdzono: oczekuje na pierwszy skan"
    )
    history_details_html = build_history_details_html(stats["sorted_leaks"])
    date_modified = str(status_data.get("lastChecked") or ref_now.isoformat(timespec="seconds"))
    json_ld = build_json_ld(base_url, og_image, meta_desc, stats, date_modified)

    write_seo_files(out_dir, base_url, ref_today.isoformat())

    index_path = out_dir / "index.html"
    index_html = index_path.read_text(encoding="utf-8")
    css_version = file_version_hash(out_dir / "styles.css")
    js_version = file_version_hash(out_dir / "app.js")
    replacements = {
        "__INITIAL_STATE__": initial_state,
        "__THEME_COLOR__": theme_color,
        "__PAGE_TITLE__": html.escape(page_title),
        "__META_DESCRIPTION__": html.escape(meta_desc, quote=True),
        "__CANONICAL_URL__": html.escape(canonical_url, quote=True),
        "__OG_TITLE__": html.escape(og_title, quote=True),
        "__OG_DESCRIPTION__": html.escape(og_desc, quote=True),
        "__OG_IMAGE__": html.escape(og_image, quote=True),
        "__OG_URL__": html.escape(og_url, quote=True),
        "__JSON_LD__": json_ld,
        "__TODAY_LABEL__": html.escape(today_label),
        "__VERDICT_CLASS__": verdict_class,
        "__VERDICT_TEXT__": verdict_text,
        "__COUNTER_LINE__": counter_line,
        "__STATS_LINE__": stats_line,
        "__INCIDENT_HIDDEN__": incident_hidden,
        "__INCIDENT_TEXT_HTML__": incident_text_html,
        "__INCIDENT_EXTRA_HIDDEN__": incident_extra_hidden,
        "__INCIDENT_EXTRA_HTML__": incident_extra_html,
        "__CHECKED_LINE__": html.escape(checked_line),
        "__HISTORY_DETAILS_HTML__": history_details_html,
        "__SOURCES_HTML__": sources_html,
        "__SOURCES_COUNT__": str(sources_count),
        "__CSS_VERSION__": css_version,
        "__JS_VERSION__": js_version,
    }
    for needle, value in replacements.items():
        index_html = index_html.replace(needle, value)
    index_path.write_text(index_html, encoding="utf-8")

    return {"stats": stats, "og_title": og_title, "og_image": og_image}


def main() -> int:
    parser = argparse.ArgumentParser(description="Build static site and dynamic OG image.")
    parser.add_argument("--site-dir", type=Path, default=DEFAULT_SITE_DIR)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA_PATH)
    parser.add_argument("--feeds", type=Path, default=DEFAULT_FEEDS_PATH)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--site-url", default=os.environ.get("SITE_URL", ""))
    parser.add_argument("--status-in", type=Path, default=None)
    parser.add_argument("--preserve-status-url", default="")
    args = parser.parse_args()

    result = build(
        site_dir=args.site_dir,
        data_path=args.data,
        out_dir=args.out,
        feeds_path=args.feeds,
        site_url=args.site_url,
        status_in=args.status_in,
        preserve_status_url=args.preserve_status_url,
    )
    print(f"[info] Built {args.out} | og:title={result['og_title']} | og:image={result['og_image']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
